#!/usr/bin/env python3
"""
Partitions staging/needham_library_events.jsonl (one JSON object per
upcoming library event, written by scripts/fetch_library_events.py) into
events/by-month/<YYYY-MM>.json, one shard per calendar month,
so the site's FullCalendar widgets (assets/js/calendar.js, on the home page
and /events/) can fetch just the month(s) currently in view instead of the
whole feed.

The by-month shards are a *shared* store, not library-specific: other
sources (other town calendars, manually-authored events, ...) are expected
to partition their own events into the same directory later, each tagged
with its own "source". To make that safe, this script never blindly
overwrites a shard -- for each month it touches, it only replaces entries
whose "source" is "library" (adding that tag itself) and leaves any
other-sourced entries in that shard untouched. That also makes re-running
this script idempotent: the same jsonl input always produces the same
"library" entries in a shard, however many times it's run, regardless of
what's in the file already.

Partition key: the event's "date" field's "YYYY-MM" prefix (e.g.
"2026-12-01" -> "2026-12"). Within a shard, entries are sorted by (date,
start time) across all sources so a multi-source month still renders in
chronological order.
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

SOURCE = "library"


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
    parser.add_argument("--in", dest="in_path", default="staging/needham_library_events.jsonl")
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
        other_sources = [e for e in load_shard(path) if e.get("source") != SOURCE]
        merged = sorted(other_sources + month_events, key=sort_key)
        with open(path, "w") as f:
            json.dump(merged, f, indent=2)
            f.write("\n")

    print(f"Wrote {SOURCE} events ({len(events)}) into {len(by_month)} shard(s) under {out_dir}", file=sys.stderr)


if __name__ == "__main__":
    main()
