#!/usr/bin/env python3
"""
Partitions staging/needham_parcel_details.jsonl (one JSON object per
parcel, ~11-12KB each — ~130MB for all ~10,900 Needham parcels once fully
fetched) into shards the map page and the standalone parcel-detail page
(/map/parcel/?id=<parcel_id>) can fetch on demand, one per clicked parcel,
instead of shipping the whole dataset to every visitor.

Partition key: the assessor's tax MAP_NO, which is embedded verbatim in each
16-digit parcel_id at characters [3:6] (confirmed against MAP_NO/PROP_ID in
needham_parcels.geojson — zero mismatches across all 10,900 parcels, e.g.
parcel_id "1990110005400000" -> map_no "011" -> PROP_ID "199/011.0-0054-0000.0").
Needham has 184 tax maps, so this yields 184 shards averaging ~59 parcels
each (max 219) — small enough to fetch per click, and the frontend can
compute a parcel's shard straight from its ID with no separate index file.

Each shard covers every parcel on that tax map, not just ones already
scraped into the jsonl: GIS quick-facts (address, owner, assessed value,
etc.) come from needham_parcels.geojson, which already covers all ~10,900
parcels, so a shard entry exists — and the standalone detail page has
something to show — even before scripts/fetch_parcel_details.py reaches
that parcel.

Output:
- parcels/by-map-no/<map_no>.json, each a JSON object of
  {parcel_id: {"gis": <geojson properties>, "assessor": <jsonl record, or
  null if not yet fetched>}}.
- parcels/needham_parcels.geojson, a copy of --parcels-file with OWNER1
  anonymized the same way, in place of the manual "anonymize OWNER1"
  step map-parcels.js's fetch of that file used to depend on (see
  website repo's docs/gis-data.md) — this script is now that step.

Owner/grantor/grantee names (GIS OWNER1; profile Owner/Co-Owner; sales
Grantee/Grantor; owner_history Owner/Co-Owner/Sale Care Of) are replaced
with a short token derived from a salted hash of the name before writing
a shard — see anonymize_name() — so this published output never carries a
resident's name, while the same name still always maps to the same token
(e.g. to notice one owner across several parcels). The salt lives in this
file, so this is pseudonymization against casual reading/search, not a
defense against someone deliberately brute-forcing it against a name
list; that's an intentionally different threat model than the source
data's names being legally public record in the first place.
"""
import argparse
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path

ANON_SALT = "needham-parcel-anon-v1"

OWNER_LIST_NAME_KEYS = {
    "profile": ("Owner", {"Owner", "Co-Owner"}),
    "sales": ("Sales", {"Grantee:", "Grantor:"}),
    "owner_history": ("Owner History", {"Owner", "Co-Owner", "Sale Care Of"}),
}


def map_no(parcel_id):
    return parcel_id[3:6]


def anonymize_name(value):
    if not value:
        return value
    normalized = value.strip().upper()
    if not normalized:
        return value
    digest = hashlib.sha256(f"{ANON_SALT}:{normalized}".encode()).hexdigest()
    return f"anon:{digest[:12]}"


def anonymize_record(record, name_keys):
    return {k: (anonymize_name(v) if k in name_keys else v) for k, v in record.items()}


def anonymize_assessor(assessor):
    """A handful of parcels have a single historical owner, in which case
    fetch_parcel_details.py's merge_section_pages() leaves "Owner History"
    as one fields dict rather than a one-element list (its usual shape for
    this section) — handle both."""
    if not assessor:
        return assessor
    anon = dict(assessor)
    for section_key, (list_key, name_keys) in OWNER_LIST_NAME_KEYS.items():
        section = anon.get(section_key)
        if not section or not section.get(list_key):
            continue
        section = dict(section)
        records = section[list_key]
        if isinstance(records, dict):
            section[list_key] = anonymize_record(records, name_keys)
        else:
            section[list_key] = [anonymize_record(r, name_keys) for r in records]
        anon[section_key] = section
    return anon


def load_assessor_records(in_path):
    records = {}
    with open(in_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            records[record["parcel_id"]] = record
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--parcels-file", default="staging/needham_parcels.geojson")
    parser.add_argument("--in", dest="in_path", default="staging/needham_parcel_details.jsonl")
    parser.add_argument("--out-dir", default="parcels/by-map-no")
    parser.add_argument("--geojson-out", default="parcels/needham_parcels.geojson")
    args = parser.parse_args()

    assessor_records = load_assessor_records(args.in_path)

    with open(args.parcels_file) as f:
        parcels_geojson = json.load(f)

    shards = defaultdict(dict)
    anon_features = []
    for feature in parcels_geojson["features"]:
        parcel_id = feature["properties"].get("MAP_PAR_ID")
        if not parcel_id:
            continue
        gis = dict(feature["properties"])
        gis["OWNER1"] = anonymize_name(gis.get("OWNER1"))
        shards[map_no(parcel_id)][parcel_id] = {
            "gis": gis,
            "assessor": anonymize_assessor(assessor_records.get(parcel_id)),
        }
        anon_features.append({**feature, "properties": gis})

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.json"):
        stale.unlink()

    for key, records in shards.items():
        with open(out_dir / f"{key}.json", "w") as f:
            json.dump(records, f, separators=(",", ":"))

    geojson_out = Path(args.geojson_out)
    geojson_out.parent.mkdir(parents=True, exist_ok=True)
    with open(geojson_out, "w") as f:
        json.dump({**parcels_geojson, "features": anon_features}, f, separators=(",", ":"))

    total_parcels = sum(len(r) for r in shards.values())
    print(f"Wrote {len(shards)} shards ({total_parcels} parcels, {len(assessor_records)} with assessor detail) to {out_dir}, "
          f"and {len(anon_features)} anonymized features to {geojson_out}", file=sys.stderr)


if __name__ == "__main__":
    main()
