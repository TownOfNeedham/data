#!/usr/bin/env python3
"""
Applies human-reviewed "duplicate" verdicts from staging/
cross_source_duplicate_resolutions.jsonl (see find_cross_source_duplicates.py
for how that ledger is produced) to the shared events/by-month/*.json
shards every source partitions into.

For each "duplicate" group, e.g.
    {"events": ["town:1234", "school:5678"], "verdict": "duplicate"}
the *first* listed event is kept as the canonical record (id/url/location/
description/etc. all come from it) -- that's the convention a human encodes
by ordering the "events" list when appending to the ledger -- and every
other event in the group is dropped from its shard. Before dropping them,
their tags are unioned onto the kept event, so e.g. a library program that
turns out to be the same real event as a town posting doesn't lose the
library's tags just because the town copy was kept. This mirrors the
within-source merge in fetch_school_events.py's merge_duplicates, which
uses the same "keep one record, union all tags" rule for the same-source
case (district vs. department calendar).

"distinct" verdicts are ignored -- a human already decided those pairs
just coincidentally share a date and aren't the same event, so there's
nothing to merge.

Safe to re-run: once a duplicate group's losing event(s) are gone from the
shards, re-running this script just finds nothing left to drop for that
group. Run it any time after partitioning (fetch_*.py + partition_*.py)
has refreshed events/by-month/, whenever the resolutions ledger has grown
a new "duplicate" line.
"""
import argparse
import json
import sys
from pathlib import Path


def event_ref(event):
    return f"{event['source']}:{event['id']}"


def load_shard(path):
    with open(path) as f:
        return json.load(f)


def save_shard(path, events):
    with open(path, "w") as f:
        json.dump(events, f, indent=2)
        f.write("\n")


def load_duplicate_groups(path):
    groups = []
    if not Path(path).exists():
        return groups
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            resolution = json.loads(line)
            if resolution["verdict"] == "duplicate":
                groups.append(resolution["events"])
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shard-dir", default="events/by-month")
    parser.add_argument("--resolutions", default="staging/cross_source_duplicate_resolutions.jsonl")
    args = parser.parse_args()

    groups = load_duplicate_groups(args.resolutions)
    if not groups:
        print("No duplicate verdicts to apply", file=sys.stderr)
        return

    shard_paths = sorted(Path(args.shard_dir).glob("*.json"))
    shards = {path: load_shard(path) for path in shard_paths}

    by_ref = {}
    for path, events in shards.items():
        for event in events:
            by_ref[event_ref(event)] = (path, event)

    dropped_count = 0
    touched = set()
    for refs in groups:
        keep_ref, drop_refs = refs[0], refs[1:]
        if keep_ref not in by_ref:
            print(f"warning: {keep_ref} (kept side of duplicate group {refs}) not found in any shard, skipping", file=sys.stderr)
            continue
        keep_path, keep_event = by_ref[keep_ref]
        tags = set(keep_event.get("tags", []))
        for drop_ref in drop_refs:
            if drop_ref not in by_ref:
                continue
            drop_path, drop_event = by_ref[drop_ref]
            tags |= set(drop_event.get("tags", []))
            shards[drop_path].remove(drop_event)
            touched.add(drop_path)
            dropped_count += 1
        keep_event["tags"] = sorted(tags)
        touched.add(keep_path)

    for path in touched:
        save_shard(path, shards[path])

    print(f"Applied {len(groups)} duplicate group(s), dropped {dropped_count} event(s), touched {len(touched)} shard(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
