#!/usr/bin/env python3
"""
Build an interactive map of crime per capita for every LSOA in England and
Wales, using police.uk street-level crime data and ONS mid-year population
estimates (the same sources as crime_per_capita.py), plus Scotland by
multi-member ward from Police Scotland and NRS data (see scotland.py).

Querying the police.uk API per LSOA would take ~35,000 x 12 requests, so this
script reads the police.uk bulk archive instead. It uses HTTP range requests to
pull only the street-crime CSVs for the months it needs from the ~1.7GB zip.

Usage:
    python3 build_crime_map.py [--months N] [--out DIR]

Writes DIR/lsoa_data.js next to DIR/index.html (the map page), plus
DIR/lsoa_crime_per_capita.csv. DIR defaults to the script's own directory. Everything in it is
static, so it can be hosted as-is (e.g. GitHub Pages deploying the repo root).

Forces that did not publish every month (e.g. Greater Manchester Police has
gaps) are handled per LSOA: rates are annualised over the months its force
published, and LSOAs whose force published nothing are shown as "no data".
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import date

from crime_per_capita import (
    CACHE_DIR,
    download_ons_population_file,
    fetch_json,
    make_population_lookup,
)

ARCHIVE_URL = "https://policeuk-data.s3.amazonaws.com/archive/{month}.zip"
BOUNDARY_SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "LSOA_2021_EW_BSC_V4_RUC/FeatureServer/0/query"
)
PFA_LOOKUP_SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "LAD22_CSP22_PFA22_EW_LU/FeatureServer/0/query"
)
WARD_LOOKUP_SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "LSOA21_WD22_LAD22_EW_LU_v3/FeatureServer/0/query"
)
# police.uk archive file slugs that don't follow the slugified PFA name
FORCE_SLUG_OVERRIDES = {"London, City of": "city-of-london", "Metropolitan Police": "metropolitan"}
POP_SHEETS = {
    "Mid-2022 LSOA 2021": date(2022, 6, 30),
    "Mid-2023 LSOA 2021": date(2023, 6, 30),
    "Mid-2024 LSOA 2021": date(2024, 6, 30),
}
HERE = os.path.dirname(os.path.abspath(__file__))


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class HTTPRangeFile(io.RawIOBase):
    """Read-only, seekable view of a remote file, fetched with Range requests."""

    def __init__(self, url):
        self.url = url
        self.pos = 0
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.size = int(resp.headers["Content-Length"])

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.size}[whence]
        self.pos = base + offset
        return self.pos

    def readinto(self, buf):
        n = min(len(buf), self.size - self.pos)
        if n <= 0:
            return 0
        headers = {"Range": f"bytes={self.pos}-{self.pos + n - 1}"}
        for attempt in range(5):
            try:
                req = urllib.request.Request(self.url, headers=headers)
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = resp.read()
                break
            except Exception as e:
                log(f"  range read failed ({e}), retrying")
                time.sleep(2 * (attempt + 1))
        else:
            raise IOError(f"could not read {self.url} at {self.pos}")
        buf[: len(data)] = data
        self.pos += len(data)
        return len(data)


def find_latest_archive(max_back=12):
    """Most recent monthly archive on S3 (data.police.uk itself needs TLS 1.3,
    which some Python builds lack, so probe the S3 bucket directly)."""
    y, m = date.today().year, date.today().month
    for _ in range(max_back):
        month = f"{y:04d}-{m:02d}"
        try:
            req = urllib.request.Request(ARCHIVE_URL.format(month=month), method="HEAD")
            with urllib.request.urlopen(req, timeout=30):
                return month
        except urllib.error.HTTPError:
            pass
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    sys.exit("Could not find a recent police.uk archive")


def open_archive(month):
    url = ARCHIVE_URL.format(month=month)
    log(f"Opening police.uk archive {url}")
    raw = HTTPRangeFile(url)
    return zipfile.ZipFile(io.BufferedReader(raw, buffer_size=8 * 1024 * 1024))


def shift_month(ym, delta):
    y, m = map(int, ym.split("-"))
    n = y * 12 + (m - 1) + delta
    return f"{n // 12:04d}-{n % 12 + 1:02d}"


def street_files(zf):
    """[(month, force slug, ZipInfo)] for every street-crime CSV in an archive."""
    out = []
    for info in zf.infolist():
        month, _, fname = info.filename.partition("/")
        if fname.endswith("-street.csv"):
            out.append((month, fname[len(month) + 1:-len("-street.csv")], info))
    return out


def find_fallback(force, latest_archive, n_months):
    """For a force with nothing in the current archive, find the latest months it
    did publish by stepping back through older archives (each holds 36 months)."""
    for k in range(1, 5):
        archive = shift_month(latest_archive, -36 * k)
        try:
            zf = open_archive(archive)
        except Exception as e:
            log(f"  could not open archive {archive}: {e}")
            continue
        # Skip near-empty files (e.g. Greater Manchester's Aug 2022 file has 14 crimes)
        months = sorted({m for m, f, i in street_files(zf) if f == force and i.file_size > 100_000})
        if months:
            return zf, months[-n_months:]
    return None, []


def count_crimes(zf, months, forces=None, tag="all"):
    """Return ({lsoa: Counter(type -> n)}, {lsoa: Counter(month -> n)}, stats),
    reading the given months, optionally only files from the given forces."""
    cache_path = os.path.join(CACHE_DIR, f"crime_counts_{tag}_{months[0]}_{months[-1]}.json")
    if os.path.exists(cache_path):
        log(f"Using cached crime counts {cache_path}")
        with open(cache_path) as f:
            d = json.load(f)
        return (
            {k: Counter(v) for k, v in d["by_type"].items()},
            {k: Counter(v) for k, v in d["by_month"].items()},
            d["stats"],
        )

    wanted = set(months)
    members = [i for m, f, i in street_files(zf) if m in wanted and (forces is None or f in forces)]
    total_mb = sum(i.compress_size for i in members) / 1e6
    log(f"{len(members)} street-crime files to read ({total_mb:.0f} MB compressed)")

    by_type = defaultdict(Counter)
    by_month = defaultdict(Counter)
    stats = Counter()
    for idx, info in enumerate(members, 1):
        with zf.open(info) as fh:
            reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig"))
            for row in reader:
                stats["rows"] += 1
                code = row["LSOA code"].strip()
                if not code:
                    stats["no_lsoa"] += 1
                    continue
                by_type[code][row["Crime type"]] += 1
                by_month[code][row["Month"]] += 1
        if idx % 25 == 0 or idx == len(members):
            log(f"  {idx}/{len(members)} files, {stats['rows']:,} crimes")

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump({"by_type": by_type, "by_month": by_month, "stats": stats}, f)
    return by_type, by_month, dict(stats)


def load_all_population_anchors():
    """{lsoa: [(date, population), ...]} for every LSOA in the ONS workbook."""
    cache_path = os.path.join(CACHE_DIR, "population_anchors.json")
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            d = json.load(f)
        return {k: [(date.fromisoformat(a), p) for a, p in v] for k, v in d.items()}

    import openpyxl

    path = download_ons_population_file()
    log("Reading ONS population workbook (takes a minute or two)...")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    anchors = defaultdict(list)
    for sheet_name, anchor_date in POP_SHEETS.items():
        ws = wb[sheet_name]
        for row in ws.iter_rows(min_row=5, values_only=True):
            code, pop = row[2], row[4]
            if isinstance(code, str) and code[:1] in "EW" and isinstance(pop, (int, float)):
                anchors[code].append((anchor_date, pop))
        log(f"  {sheet_name}: {len(anchors):,} LSOAs")
    for v in anchors.values():
        v.sort()
    with open(cache_path, "w") as f:
        json.dump({k: [(a.isoformat(), p) for a, p in v] for k, v in anchors.items()}, f)
    return dict(anchors)


def load_boundaries():
    """Super-generalised (200m) LSOA 2021 boundaries as a GeoJSON dict."""
    cache_path = os.path.join(CACHE_DIR, "lsoa21_bsc.geojson")
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            return json.load(f)
    log("Downloading LSOA 2021 boundaries...")
    features, offset = [], 0
    while True:
        page = fetch_json(BOUNDARY_SERVICE, {
            "where": "1=1",
            "outFields": "LSOA21CD,LSOA21NM,RUC21NM",
            "outSR": "4326",
            "f": "geojson",
            "geometryPrecision": "4",
            "orderByFields": "FID",
            "resultOffset": offset,
            "resultRecordCount": 2000,
        })
        feats = page.get("features", [])
        features.extend(feats)
        offset += len(feats)
        log(f"  {offset:,} boundaries")
        if not feats or not page.get("properties", {}).get("exceededTransferLimit"):
            break
    gj = {"type": "FeatureCollection", "features": features}
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(gj, f)
    return gj


def load_ward_names():
    """{LSOA 2021 code: May 2022 ward name} from the ONS best-fit lookup."""
    cache_path = os.path.join(CACHE_DIR, "lsoa21_wd22.json")
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            return json.load(f)
    log("Downloading LSOA 2021 to ward lookup...")
    wards, offset = {}, 0
    while True:
        page = fetch_json(WARD_LOOKUP_SERVICE, {
            "where": "1=1",
            "outFields": "LSOA21CD,WD22NM",
            "f": "json",
            "orderByFields": "ObjectId",
            "resultOffset": offset,
            "resultRecordCount": 1000,
        })
        feats = page.get("features", [])
        wards.update((f["attributes"]["LSOA21CD"], f["attributes"]["WD22NM"]) for f in feats)
        offset += len(feats)
        if not feats or not page.get("exceededTransferLimit"):
            break
    log(f"  {len(wards):,} LSOAs")
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(wards, f)
    return wards


def force_slug(pfa_name):
    if pfa_name in FORCE_SLUG_OVERRIDES:
        return FORCE_SLUG_OVERRIDES[pfa_name]
    return pfa_name.lower().replace(" & ", " and ").replace(" ", "-")


def load_lad_to_force():
    """{local authority name: police.uk force slug}. LSOA 2021 names start with
    the name of their 2021/22 local authority, e.g. "Leeds 111B"."""
    data = fetch_json(PFA_LOOKUP_SERVICE, {"where": "1=1", "outFields": "LAD22NM,PFA22NM", "f": "json"})
    # LSOA names drop the ", City of" / ", County of" suffixes ("Bristol 001A")
    return {re.sub(r", (City|County) of$", "", f["attributes"]["LAD22NM"]): force_slug(f["attributes"]["PFA22NM"])
            for f in data["features"]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--months", type=int, default=12, help="number of most recent months to include (default 12)")
    ap.add_argument("--no-scotland", action="store_true", help="leave out Scottish wards")
    ap.add_argument("--out", default=HERE, help="output directory (default: this script's directory)")
    args = ap.parse_args()

    archive_month = find_latest_archive()
    zf = open_archive(archive_month)
    available = sorted({i.filename.split("/")[0] for i in zf.infolist() if i.filename.endswith("-street.csv")})
    months = available[-args.months:]
    log(f"Months: {months[0]} to {months[-1]} ({len(months)})")
    force_months = defaultdict(set)  # force slug -> months it published
    for month, force, _ in street_files(zf):
        if month in months:
            force_months[force].add(month)
    lad_to_force = load_lad_to_force()
    missing = {f for f in set(lad_to_force.values()) if len(force_months.get(f, ())) < len(months)}
    for f in sorted(missing):
        log(f"  note: {f} published {len(force_months.get(f, ()))}/{len(months)} months")

    by_type, by_month, stats = count_crimes(zf, months)

    # Forces with nothing in the window fall back to the latest months they did publish
    # (with British Transport Police crimes from the same months, as in the main window)
    fallback = {}  # force -> (months, by_type, by_month)
    for force in sorted(f for f in missing if not force_months.get(f)):
        fzf, fmonths = find_fallback(force, archive_month, args.months)
        if not fmonths:
            log(f"  {force}: no published data found in older archives")
            continue
        log(f"  {force}: using older data, {fmonths[0]} to {fmonths[-1]} ({len(fmonths)} months)")
        fb_type, fb_month, _ = count_crimes(fzf, fmonths, forces={force, "btp"}, tag=force)
        fallback[force] = (fmonths, fb_type, fb_month)
    anchors = load_all_population_anchors()
    boundaries = load_boundaries()
    wards = load_ward_names()

    type_totals = Counter()
    for c in by_type.values():
        type_totals.update(c)
    types = [t for t, _ in type_totals.most_common()]
    type_idx = {t: i for i, t in enumerate(types)}

    boundary_codes = {f["properties"]["LSOA21CD"] for f in boundaries["features"]}
    unmatched = {k: sum(v.values()) for k, v in by_type.items() if k not in boundary_codes}
    matched_crimes = sum(sum(v.values()) for k, v in by_type.items() if k in boundary_codes)

    rows, no_force = [], set()
    for feat in boundaries["features"]:
        props = feat["properties"]
        code = props["LSOA21CD"]
        lad = props["LSOA21NM"].rsplit(" ", 1)[0]
        force = lad_to_force.get(lad)
        if force is None:
            no_force.add(lad)
        if force in fallback:
            covered, src_type, src_month = fallback[force]
            period = covered
            if code not in src_month:
                # Older data uses 2011 LSOA codes; LSOAs new in 2021 have no counts
                covered = []
        else:
            covered = sorted(force_months.get(force, ())) if force else months
            src_type, src_month, period = by_type, by_month, months
        # Count only months the home force published, so partial forces stay comparable
        counts = Counter()
        if covered:
            share = sum(src_month.get(code, {}).get(m, 0) for m in covered)
            full = sum(src_month.get(code, {}).values())
            scale = share / full if full else 0
            counts = Counter({t: n * scale for t, n in src_type.get(code, Counter()).items()})
        total = round(sum(counts.values()))
        pop = None
        if code in anchors and covered:
            pop_for = make_population_lookup(anchors[code])
            pop = sum(pop_for(m) for m in covered) / len(covered)
        new = {
            "c": code,
            # e.g. "South Cambridgeshire 006F (Histon & Impington)"
            "n": f"{props['LSOA21NM']} ({wards[code]})" if code in wards else props["LSOA21NM"],
            "u": (props.get("RUC21NM") or "").split(":")[0],
            "p": round(pop) if pop else 0,
            "f": len(covered),  # months of data; 0 = force published nothing
            "a": total,
            # monthly totals; blank where the force did not publish
            "m": ",".join(str(src_month.get(code, {}).get(m, 0)) if m in covered else "" for m in period),
        }
        if period is not months:
            new["mm"] = ",".join(period)  # this LSOA's own months (older fallback data)
        for t, n in counts.items():
            if round(n):
                new[f"t{type_idx[t]}"] = round(n)
        feat["properties"] = new
        rate = total / pop * 1000 * 12 / len(covered) if pop else None
        rows.append((code, new["n"], new["u"], force or "", len(covered), total, new["p"], rate))
    if no_force:
        log(f"  warning: no police force found for local authorities {sorted(no_force)}")

    scot_features, scot_meta = [], None
    if not args.no_scotland:
        import scotland
        scot_features, scot_meta = scotland.build(args.months)
        boundaries["features"].extend(scot_features)
        for f in scot_features:
            p = f["properties"]
            rate = p["a"] / p["p"] * 1000 * 12 / p["f"] if p["p"] else None
            rows.append((p["c"], p["n"], p["u"], "police-scotland", p["f"], p["a"], p["p"], rate))

    os.makedirs(args.out, exist_ok=True)
    meta = {
        "months": months,
        "types": types,
        "forces_partial": {f: len(force_months.get(f, ())) for f in sorted(missing) if f not in fallback},
        "forces_fallback": {f: v[0] for f, v in fallback.items()},
        "scotland": scot_meta,
        "generated": date.today().isoformat(),
        "crimes_total": stats.get("rows", 0),
        "crimes_mapped": matched_crimes,
        "crimes_no_lsoa": stats.get("no_lsoa", 0),
        "crimes_unmatched_lsoa": sum(unmatched.values()),
    }
    data_path = os.path.join(args.out, "lsoa_data.js")
    with open(data_path, "w") as f:
        f.write("window.LSOA_META=")
        json.dump(meta, f, separators=(",", ":"))
        f.write(";\nwindow.LSOA_GEOJSON=")
        json.dump(boundaries, f, separators=(",", ":"))
        f.write(";\n")

    csv_path = os.path.join(args.out, "lsoa_crime_per_capita.csv")
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["area_code", "area_name", "urban_rural", "police_force", "months_of_data",
                    "crime_count", "mean_estimated_population", "crimes_per_1000_population_per_year"])
        for *cols, rate in sorted(rows, key=lambda r: -(r[-1] or 0)):
            w.writerow([*cols, "" if rate is None else round(rate, 2)])

    log(f"{meta['crimes_total']:,} crimes read; {matched_crimes:,} mapped to an LSOA, "
        f"{meta['crimes_no_lsoa']:,} had no LSOA, {meta['crimes_unmatched_lsoa']:,} "
        f"had a code not in the 2021 boundaries ({len(unmatched)} codes)")
    log(f"Wrote {data_path} ({os.path.getsize(data_path) / 1e6:.1f} MB) and {csv_path}")
    log(f"Open {os.path.join(args.out, 'index.html')} in a browser")


if __name__ == "__main__":
    main()
