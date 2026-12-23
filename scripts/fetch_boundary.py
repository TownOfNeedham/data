#!/usr/bin/env python3
"""
Fetch the Needham town boundary polygon and write it as a shrunk, web-ready
GeoJSON file (needham_boundary.geojson, repo root — not staging/, since
unlike the parcels/assessor data this carries no owner info and needs no
anonymization pass before being published).

Used by the live site's /map/ (dining/sports pins) and /map/parcels/ to grey
out everything outside town limits -- see assets/js/map.js and
assets/js/map-parcels.js in the townofneedham/website repo, which fetch this
file straight from this repo on GitHub.

Source: MassGIS's statewide "Massachusetts Municipalities" ArcGIS
FeatureServer (Areas layer), filtered to TOWN='NEEDHAM'. A single feature --
no pagination needed, unlike the parcels pull.
  Service: https://services1.arcgis.com/hGdibHYSPO59RG1h/arcgis/rest/services/Massachusetts_Municipalities/FeatureServer/1
  Reference: https://www.mass.gov/info-details/massgis-data-municipalities

The raw pull comes back at ~24KB; rounding coordinates to 6 decimal places
(~11cm precision -- far finer than a town boundary warrants) and minifying
brings it to ~15KB. At only ~655 vertices for the one feature, this is
already negligible for map pan/zoom performance, so unlike the parcels file
there's no mapshaper simplification step.
"""
import argparse
import json
from pathlib import Path

import requests

BASE = "https://services1.arcgis.com/hGdibHYSPO59RG1h/arcgis/rest/services/Massachusetts_Municipalities/FeatureServer/1/query"


def round_coords(coords, precision=6):
    if isinstance(coords[0], (int, float)):
        return [round(c, precision) for c in coords]
    return [round_coords(c, precision) for c in coords]


def fetch_raw():
    params = {
        "where": "TOWN='NEEDHAM'",
        "outFields": "TOWN,AREA_SQMI",
        "outSR": 4326,
        "f": "geojson",
    }
    resp = requests.get(BASE, params=params, timeout=60)
    resp.raise_for_status()
    return resp.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="needham_boundary.geojson")
    parser.add_argument("--precision", type=int, default=6, help="decimal places to round coordinates to")
    args = parser.parse_args()

    data = fetch_raw()
    for feature in data["features"]:
        feature["geometry"]["coordinates"] = round_coords(feature["geometry"]["coordinates"], args.precision)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(data, f, separators=(",", ":"))

    print(f"Wrote {len(data['features'])} feature(s) to {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
