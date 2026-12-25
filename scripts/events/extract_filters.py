#!/usr/bin/env python3
"""
Scans every events/by-month/<YYYY-MM>.json shard and extracts the set of
event sources and, within each, the tags seen on at least one event, writing
the result to events/filters.json.

The events-calendar sidebar (website/jekyll/assets/js/calendar.js) used to
discover its filter checkboxes/chips only from whatever shard the visible
month loaded -- a month with no events at all meant no sources, so no
sidebar rendered. filters.json gives it a fixed list to render immediately
on page load, independent of which month is in view; the shards still drive
which events actually show once a filter is applied.

Source/tag combinations accumulate across the whole shard history and are
never removed just because the currently-fetched shards don't happen to
contain them -- a tag that's unused this month may still return later, and
dropping it would make the filter flicker in and out as data is refreshed.
Run this after any partition_*_events.py step (refresh_events.py does so
automatically).
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


def load_shard(path):
    with open(path) as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shards-dir", default="events/by-month")
    parser.add_argument("--out", default="events/filters.json")
    args = parser.parse_args()

    shards_dir = Path(args.shards_dir)
    tags_by_source = defaultdict(set)
    for shard_path in sorted(shards_dir.glob("*.json")):
        for event in load_shard(shard_path):
            source = event.get("source") or "unknown"
            tags_by_source[source].update(event.get("tags") or [])

    filters = {source: sorted(tags) for source, tags in sorted(tags_by_source.items())}

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(filters, f, indent=2)
        f.write("\n")

    print(f"Wrote {len(filters)} source(s) to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
