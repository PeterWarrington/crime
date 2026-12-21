#!/usr/bin/env python3
"""
Build a monthly crime-per-capita CSV timeseries for a given LSOA using the
police.uk API (crime counts) and ONS mid-year population estimates.

Usage:
    python3 crime_per_capita.py <LSOA_CODE> [output.csv]
"""
import sys
import os
import csv
import json
import time
import urllib.request
import urllib.parse
from datetime import date


LSOA_BOUNDARY_SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "Lower_layer_Super_Output_Areas_December_2021_Boundaries_EW_BFC_V10/"
    "FeatureServer/0/query"
)
POLICE_DATES_URL = "https://data.police.uk/api/crimes-street-dates"
POLICE_CRIME_URL = "https://data.police.uk/api/crimes-street/all-crime"
ONS_POP_URL = (
    "https://www.ons.gov.uk/file?uri=/peoplepopulationandcommunity/"
    "populationandmigration/populationestimates/datasets/"
    "lowersuperoutputareamidyearpopulationestimates/"
    "mid2022revisednov2025tomid2024/sapelsoasyoa20222024.xlsx"
)
CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".cache")
ONS_POP_CACHE = os.path.join(CACHE_DIR, "sape_lsoa_2021_mid2022_mid2024.xlsx")


def fetch_json(url, params=None, method="GET"):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "crime-per-capita-script"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def get_lsoa_boundary_poly(lsoa_code, tolerance=0.00005):
    try:
        from shapely.geometry import shape
    except ImportError:
        sys.exit("Missing dependency: run `pip3 install shapely openpyxl` first")

    params = {
        "where": f"LSOA21CD='{lsoa_code}'",
        "outFields": "LSOA21CD,LSOA21NM",
        "outSR": "4326",
        "f": "geojson",
    }
    data = fetch_json(LSOA_BOUNDARY_SERVICE, params)
    features = data.get("features", [])
    if not features:
        sys.exit(f"No boundary found for LSOA code {lsoa_code}")
    name = features[0]["properties"].get("LSOA21NM", lsoa_code)
    geom = shape(features[0]["geometry"])
    simplified = geom.simplify(tolerance, preserve_topology=True)
    coords = list(simplified.exterior.coords)
    poly_str = ":".join(f"{lat:.6f},{lng:.6f}" for lng, lat in coords)
    if len(poly_str) > 4000:
        # fall back to a coarser simplification if still too long for the API
        simplified = geom.simplify(tolerance * 4, preserve_topology=True)
        coords = list(simplified.exterior.coords)
        poly_str = ":".join(f"{lat:.6f},{lng:.6f}" for lng, lat in coords)
    return name, poly_str


def get_available_months():
    data = fetch_json(POLICE_DATES_URL)
    months = sorted(entry["date"] for entry in data)
    return months


def get_monthly_crime_counts(poly_str, months):
    results = []
    for month in months:
        for attempt in range(3):
            try:
                crimes = fetch_json(POLICE_CRIME_URL, {"poly": poly_str, "date": month})
                break
            except Exception as e:
                print(f"{month}: error {e}, retrying", file=sys.stderr)
                time.sleep(2)
        else:
            crimes = []
        results.append((month, len(crimes)))
        print(f"{month}: {len(crimes)} crimes", file=sys.stderr)
        time.sleep(0.3)
    return results


def download_ons_population_file():
    os.makedirs(CACHE_DIR, exist_ok=True)
    if os.path.exists(ONS_POP_CACHE):
        return ONS_POP_CACHE
    print("Downloading ONS mid-year LSOA population estimates (~85MB, one-time)...", file=sys.stderr)
    req = urllib.request.Request(ONS_POP_URL, headers={"User-Agent": "Mozilla/5.0 (crime-per-capita-script)"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(ONS_POP_CACHE, "wb") as f:
        f.write(resp.read())
    return ONS_POP_CACHE


def get_population_anchors(lsoa_code):
    import openpyxl

    path = download_ons_population_file()
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheet_dates = {
        "Mid-2022 LSOA 2021": date(2022, 6, 30),
        "Mid-2023 LSOA 2021": date(2023, 6, 30),
        "Mid-2024 LSOA 2021": date(2024, 6, 30),
    }
    anchors = []
    for sheet_name, anchor_date in sheet_dates.items():
        ws = wb[sheet_name]
        for row in ws.iter_rows(min_row=5, values_only=True):
            if row[2] == lsoa_code:
                anchors.append((anchor_date, row[4]))
                break
    if not anchors:
        sys.exit(f"No population data found for LSOA code {lsoa_code}")
    anchors.sort(key=lambda a: a[0])
    return anchors


def month_mid(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, 15)


def make_population_lookup(anchors):
    extra_rate = 0.0
    if len(anchors) >= 2:
        d0, p0 = anchors[-2]
        d1, p1 = anchors[-1]
        extra_rate = (p1 - p0) / ((d1.year - d0.year) * 12 + (d1.month - d0.month))

    def population_for(ym):
        d = month_mid(ym)
        if d <= anchors[0][0]:
            return anchors[0][1]
        for i in range(len(anchors) - 1):
            d0, p0 = anchors[i]
            d1, p1 = anchors[i + 1]
            if d0 <= d <= d1:
                frac = (d - d0).days / (d1 - d0).days
                return p0 + frac * (p1 - p0)
        d_last, p_last = anchors[-1]
        months_after = (d.year - d_last.year) * 12 + (d.month - d_last.month)
        return p_last + months_after * extra_rate

    return population_for


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    lsoa_code = sys.argv[1]
    output_path = sys.argv[2] if len(sys.argv) > 2 else f"{lsoa_code}_crime_per_capita.csv"

    print(f"Fetching boundary for {lsoa_code}...", file=sys.stderr)
    name, poly_str = get_lsoa_boundary_poly(lsoa_code)
    print(f"Resolved to: {name}", file=sys.stderr)

    months = get_available_months()
    print(f"{len(months)} months available ({months[0]} to {months[-1]})", file=sys.stderr)

    counts = get_monthly_crime_counts(poly_str, months)

    anchors = get_population_anchors(lsoa_code)
    population_for = make_population_lookup(anchors)

    with open(output_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["month", "crime_count", "estimated_population", "crimes_per_1000_population"])
        for month, count in counts:
            pop = population_for(month)
            rate = count / pop * 1000
            w.writerow([month, count, round(pop), round(rate, 3)])

    print(f"Wrote {output_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
