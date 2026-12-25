#!/usr/bin/env python3
"""
Fetch FEMA flood hazard zone polygons for Needham and write them as a
shrunk, web-ready GeoJSON file (needham_flood_zones.geojson, repo root --
no owner info here either, so no anonymization pass needed, same as
needham_boundary.geojson).

Used by the live site's /map/parcels/ as a toggle-able overlay -- see
assets/js/map-parcels.js in the townofneedham/website repo, which fetches
this file straight from this repo on GitHub.

Source: MassGIS's mirror of FEMA's National Flood Hazard Layer (NFHL),
served from MassGIS's own ArcGIS Server rather than ArcGIS Online (unlike
the parcels/boundary pulls) -- the mass.gov info-details page and the
hosted ArcGIS Online feature service both sit behind bot protection that
blocked scripted fetches, but this mirror answers directly:
  Service: https://arcgisserver.digital.mass.gov/arcgisserver/rest/services/FEMA/FEMA_National_Flood_Hazard_Layer/MapServer/0
  Reference: https://www.mass.gov/info-details/massgis-data-fema-national-flood-hazard-layer

Unlike the parcels/boundary services, this layer has no CITY/TOWN
attribute to filter on, so it's queried spatially: Needham's own boundary
polygon (needham_boundary.geojson) is sent as the query geometry with
esriSpatialRelIntersects. That geometry is large enough to blow past the
server's GET URL-length limit (a plain GET 414s), so the query goes out as
a POST. Needham has ~100 intersecting flood-zone polygons -- small enough
that, unlike parcels, no pagination or mapshaper simplification is needed.

FLD_ZONE/ZONE_SUBTY/SFHA_TF are the only attributes kept (see FLOOD_ZONE
styling in map-parcels.js for what's actually used) -- everything else
FEMA ships (study IDs, BFEs, velocity, source citations) is Needham-wide
noise for a reference map.
"""
import argparse
import json
from pathlib import Path

import requests

BASE = "https://arcgisserver.digital.mass.gov/arcgisserver/rest/services/FEMA/FEMA_National_Flood_Hazard_Layer/MapServer/0/query"
OUT_FIELDS = "FLD_ZONE,ZONE_SUBTY,SFHA_TF"


def round_coords(coords, precision=6):
    if isinstance(coords[0], (int, float)):
        return [round(c, precision) for c in coords]
    return [round_coords(c, precision) for c in coords]


def boundary_rings(boundary_path):
    boundary = json.loads(Path(boundary_path).read_text())
    geometry = boundary["features"][0]["geometry"]
    if geometry["type"] == "Polygon":
        return geometry["coordinates"]
    rings = []
    for polygon in geometry["coordinates"]:
        rings.extend(polygon)
    return rings


def fetch_raw(boundary_path):
    esri_geometry = {
        "rings": boundary_rings(boundary_path),
        "spatialReference": {"wkid": 4326},
    }
    params = {
        "geometry": json.dumps(esri_geometry),
        "geometryType": "esriGeometryPolygon",
        "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": OUT_FIELDS,
        "outSR": 4326,
        "f": "geojson",
        "resultRecordCount": 2000,
    }
    # A browser-like User-Agent matters here: MassGIS's edge has blocked
    # plain scripted requests (no UA) with a 403 during development.
    resp = requests.post(BASE, data=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--boundary", default="needham_boundary.geojson", help="town boundary GeoJSON used as the spatial filter")
    parser.add_argument("--out", default="needham_flood_zones.geojson")
    parser.add_argument("--precision", type=int, default=6, help="decimal places to round coordinates to")
    args = parser.parse_args()

    data = fetch_raw(args.boundary)
    for feature in data["features"]:
        feature["geometry"]["coordinates"] = round_coords(feature["geometry"]["coordinates"], args.precision)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(data, f, separators=(",", ":"))

    print(f"Wrote {len(data['features'])} feature(s) to {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
