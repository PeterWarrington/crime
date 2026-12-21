"""
Scottish crime per capita by multi-member ward, for build_crime_map.py.

Police Scotland doesn't publish to police.uk and Scotland has no LSOAs, so
Scotland is mapped at electoral ward level (355 wards, ~15,000 residents each)
from:
  - Police Scotland recorded crime by multi-member ward (monthly, by offence)
  - NRS electoral ward population estimates (2022 wards)
  - ONS ward boundaries (Scottish wards, December 2024)

Wards are much bigger than LSOAs, so ward rates are averages over larger
areas and can't be compared like-for-like with LSOA rates.
"""
import json
import os
import re
import sys
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from datetime import date

from crime_per_capita import CACHE_DIR, fetch_json, make_population_lookup

PS_CRIME_PAGE = "https://www.scotland.police.uk/about-us/how-we-do-it/crime-data/"
PS_BASE = "https://www.scotland.police.uk"
NRS_WARD_POP_URL = (
    "https://nrscotland.gov.uk/media/g4ym15ob/"
    "special-area-population-tables-mid-2011-to-mid-2024.xlsx"
)
WARD_BOUNDARY_SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "Wards_December_2024_Boundaries_UK_BGC/FeatureServer/0/query"
)
UA = {"User-Agent": "Mozilla/5.0 (crime-per-capita-script)"}

# Police Scotland offence groups. Road traffic offences (group 8) are left out:
# police.uk's street-level data doesn't include them either.
INCLUDED_GROUPS = {1, 2, 3, 4, 5, 6, 7}

# Police Scotland ward names that differ from the official 2022 ward names
WARD_ALIASES = {
    ("Dundee City", "North East - Tayside"): "North East",
    ("Glasgow City", "North East - Glasgow"): "North East",
    ("East Lothian", "Preston/Seton/Gosford"): "Preston, Seton and Gosford",
    ("Highland", "Ft William and Ardnamurchan"): "Fort William and Ardnamurchan",
    ("North Lanarkshire", "Glenboig and Moodiesburn"): "Gartcosh, Glenboig and Moodiesburn",
    ("Renfrewshire", "Paisley North East and Ralston"): "Paisley Northeast and Ralston",
    ("Renfrewshire", "Paisley North West"): "Paisley Northwest",
    ("Renfrewshire", "Paisley South East"): "Paisley Southeast",
    ("Renfrewshire", "Paisley South West"): "Paisley Southwest",
    ("Orkney Islands", "North Isles - Orkney"): "North Isles",
    ("Shetland Islands", "North Isles - Shetland"): "North Isles",
    ("Shetland Islands", "Lerwick North"): "Lerwick North and Bressay",
}
COUNCIL_ALIASES = {"Western Isles - Eilean Siar": "Na h-Eileanan Siar"}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def norm(s):
    s = s.replace("\u2019", "").replace("'", "")  # Bo'ness / Bo\u2019ness
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def download(url, name):
    path = os.path.join(CACHE_DIR, name)
    if not os.path.exists(path):
        log(f"Downloading {url}")
        os.makedirs(CACHE_DIR, exist_ok=True)
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
            data = r.read()
        with open(path, "wb") as f:
            f.write(data)
    return path


def latest_crime_files(n=2):
    """URLs of the n most recent 'mmw_recorded' spreadsheets on the Police Scotland site."""
    with urllib.request.urlopen(urllib.request.Request(PS_CRIME_PAGE, headers=UA), timeout=60) as r:
        html = r.read().decode("utf-8", "replace")
    links = sorted(set(re.findall(r'href="(/spa-media/[^"]*/mmw_recorded_(\d{4})_(\d{2})[^"]*\.xlsx)"', html)),
                   key=lambda m: (m[1], m[0]))
    if not links:
        sys.exit("No Police Scotland ward crime files found on " + PS_CRIME_PAGE)
    return [PS_BASE + path for path, _, _ in links[-n:]]


def read_crime(n_months):
    """{(council, ward): {month: Counter(group -> n)}}, months, group names, unknown count."""
    import openpyxl

    rows = defaultdict(lambda: defaultdict(Counter))
    groups = {}
    for url in latest_crime_files():
        path = download(url, "ps_" + url.rsplit("/", 1)[1])
        ws = openpyxl.load_workbook(path, read_only=True).worksheets[0]
        header = None
        for r in ws.iter_rows(values_only=True):
            if header is None:
                header = {name: i for i, name in enumerate(r)}
                continue
            ward, council = r[header["PSOS_MMW_Name"]], r[header["Council_Name"]]
            if not ward:
                continue
            month = f"{int(r[header['cal_year']]):04d}-{int(r[header['cal_mnth']]):02d}"
            g = int(r[header["Group"]])
            groups[g] = r[header["Group_Description"]]
            rows[(council, ward)][month][g] += r[header["Recorded_Crime"]] or 0
    all_months = sorted({m for v in rows.values() for m in v})
    months = all_months[-n_months:]
    unknown = sum(sum(c.values()) for (council, ward), v in rows.items()
                  if ward.lstrip(".").startswith("Other") for m, c in v.items() if m in months)
    return rows, months, groups, unknown


def read_population():
    """{ward code: (name, council, [(date, pop), ...])} from NRS mid-year ward estimates."""
    import openpyxl

    path = download(NRS_WARD_POP_URL, "nrs_special_areas_mid2011_mid2024.xlsx")
    ws = openpyxl.load_workbook(path, read_only=True)["EW"]
    out = {}
    header = None
    for r in ws.iter_rows(values_only=True):
        if header is None:
            if r[0] and str(r[0]).startswith("Electoral Ward"):
                header = r
            continue
        if r[4] != "Persons" or not isinstance(r[5], int) or r[5] < 2022:
            continue
        name, code, council = r[0], r[1], r[2]
        out.setdefault(code, (name, council, []))[2].append((date(r[5], 6, 30), r[6]))
    for v in out.values():
        v[2].sort()
    return out


def read_boundaries():
    path = os.path.join(CACHE_DIR, "scotland_wards_2024_bgc.geojson")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    log("Downloading Scottish ward boundaries...")
    gj = fetch_json(WARD_BOUNDARY_SERVICE, {
        "where": "WD24CD LIKE 'S%'",
        "outFields": "WD24CD,WD24NM,LAD24NM",
        "outSR": "4326",
        "f": "geojson",
        "geometryPrecision": "4",
        "resultRecordCount": 2000,
    })
    with open(path, "w") as f:
        json.dump(gj, f)
    return gj


def build(n_months=12):
    """GeoJSON features for Scottish wards, plus metadata for the page."""
    crime, months, group_names, unknown = read_crime(n_months)
    pops = read_population()
    gj = read_boundaries()
    log(f"Scotland: {months[0]} to {months[-1]}, {len(pops)} wards with population, "
        f"{len(gj['features'])} ward boundaries")

    by_name = {(norm(c), norm(n)): code for code, (n, c, _) in pops.items()}
    ward_crime = defaultdict(lambda: defaultdict(Counter))  # ward code -> month -> group
    council_crime = defaultdict(lambda: defaultdict(Counter))
    unmatched = defaultdict(list)
    for (council, ward), per_month in crime.items():
        if ward.lstrip(".").startswith("Other"):
            continue
        council_std = COUNCIL_ALIASES.get(council, council)
        name = WARD_ALIASES.get((council, ward), ward)
        code = by_name.get((norm(council_std), norm(name)))
        for m in months:
            for g, n in per_month.get(m, {}).items():
                if g in INCLUDED_GROUPS:
                    council_crime[council_std][m][g] += n
                    if code:
                        ward_crime[code][m][g] += n
        if not code:
            unmatched[council_std].append(ward)

    # Where Police Scotland still reports old ward boundaries (e.g. after the 2022
    # islands review) the wards can't be matched, so show the whole council's rate.
    council_level = set(unmatched)
    for c in sorted(council_level):
        log(f"  {c}: police wards {unmatched[c]} don't match current wards; using council total")

    group_ids = sorted(INCLUDED_GROUPS)
    council_pop = defaultdict(lambda: defaultdict(float))
    for code, (n, c, anchors) in pops.items():
        pop_for = make_population_lookup(anchors)
        for m in months:
            council_pop[c][m] += pop_for(m)

    features = []
    for feat in gj["features"]:
        code = feat["properties"]["WD24CD"]
        if code not in pops:
            log(f"  warning: no population for ward {code} {feat['properties']['WD24NM']}")
            continue
        name, council, anchors = pops[code]
        if council in council_level:
            per_month, pop = council_crime[council], sum(council_pop[council].values()) / len(months)
            label, kind = f"{council} (council total)", "Scottish council area (ward figures not available)"
        else:
            pop_for = make_population_lookup(anchors)
            per_month, pop = ward_crime.get(code, {}), sum(pop_for(m) for m in months) / len(months)
            label, kind = f"{name}, {council}", "Scottish ward"
        totals = Counter()
        for m in months:
            totals.update(per_month.get(m, {}))
        props = {
            "c": code,
            "n": label,
            "u": kind,
            "s": 1,
            "p": round(pop),
            "f": len(months),
            "a": sum(totals.values()),
            "m": ",".join(str(sum(per_month.get(m, {}).values())) for m in months),
        }
        for i, g in enumerate(group_ids):
            if totals[g]:
                props[f"g{i}"] = totals[g]
        features.append({"type": "Feature", "geometry": feat["geometry"], "properties": props})

    meta = {
        "months": months,
        "groups": [group_names[g] for g in group_ids],
        "council_level": sorted(council_level),
        "crimes_unknown_ward": unknown,
    }
    return features, meta
