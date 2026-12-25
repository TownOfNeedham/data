#!/usr/bin/env python3
"""
Partitions staging/holidays.jsonl (one JSON object per observed US federal
and/or Massachusetts state holiday-date, written by scripts/fetch_holidays.py)
into events/by-month/<YYYY-MM>.json, one shard per calendar month -- the
same shared shards the other sources partition into (see
partition_town_events.py for the shard format and why each source only
ever replaces its own "source"-tagged entries within a shard).

Also strips any leftover "federal-holidays"/"massachusetts-holidays"
entries -- the two separate sources this single "holidays" source (with
"federal"/"massachusetts" as its tags) replaced -- so re-running this
finishes migrating old shards instead of leaving orphaned duplicates
alongside the new entries.
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

SOURCE = "holidays"
RETIRED_SOURCES = {"federal-holidays", "massachusetts-holidays"}


def sort_key(event):
    return (event.get("date") or "", event.get("start") or "")


def month_key(event):
    return (event.get("date") or "")[:7]


def load_events(in_path):
    events = []
    with open(in_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            events.append(json.loads(line))
    return events


def load_shard(path):
    if not path.exists():
        return []
    with open(path) as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--in", dest="in_path", default="staging/holidays.jsonl")
    parser.add_argument("--out-dir", default="events/by-month")
    args = parser.parse_args()

    events = load_events(args.in_path)

    by_month = defaultdict(list)
    for event in events:
        key = month_key(event)
        if key:
            by_month[key].append({**event, "source": SOURCE})

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for key, month_events in by_month.items():
        path = out_dir / f"{key}.json"
        other_sources = [e for e in load_shard(path) if e.get("source") != SOURCE and e.get("source") not in RETIRED_SOURCES]
        merged = sorted(other_sources + month_events, key=sort_key)
        with open(path, "w") as f:
            json.dump(merged, f, indent=2)
            f.write("\n")

    print(f"Wrote {SOURCE} events ({len(events)}) into {len(by_month)} shard(s) under {out_dir}", file=sys.stderr)


if __name__ == "__main__":
    main()
