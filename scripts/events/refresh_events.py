#!/usr/bin/env python3
"""
Coordinator for stage 1 of the event pipeline: fetches upcoming events from
all three scraped sources (town, library, school) plus the computed
holidays source (federal and Massachusetts state, merged -- see
fetch_holidays.py), partitions each into the shared events/by-month/*.json
shards, regenerates events/filters.json from those shards, then scans the
shards for likely cross-source duplicates.

Each scraped source's fetch+partition pair is exactly fetch_<source>_events.py
followed by partition_<source>_events.py, run with their own defaults (see
those scripts' docstrings for source-specific details) and forwarding
--months/--start. fetch_holidays.py/partition_holidays.py don't take those:
a year's holidays are a fixed, computed list rather than a scraped window,
so fetch_holidays.py just takes its own --years (default: this year through
9 years out) -- see its docstring.
After all four, extract_filters.py rebuilds events/filters.json (see that
script's docstring for why the calendar sidebar needs it) and
find_cross_source_duplicates.py scans for likely duplicates, never
modifying the shards -- it just (re)writes
staging/cross_source_duplicate_candidates.jsonl for a human to review.

This script does not merge anything. Once a human has reviewed the
candidates file and appended verdicts to
staging/cross_source_duplicate_resolutions.jsonl, run
merge_cross_source_duplicates.py directly -- that's stage 2 of the pipeline,
and it needs no coordinator of its own.

Stops at the first failing step, leaving earlier steps' output in place.
"""
import argparse
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent

SOURCES = ["town", "library", "school"]


def run(script, *args):
    cmd = [sys.executable, str(SCRIPTS_DIR / script), *args]
    print(f"$ {' '.join(cmd)}", file=sys.stderr)
    subprocess.run(cmd, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, help="number of months to fetch, forwarded to each fetch_*_events.py (default: each script's own default)")
    parser.add_argument("--start", help="first month to fetch, as YYYY-MM, forwarded to each fetch_*_events.py (default: each script's own default)")
    parser.add_argument("--min-ratio", type=float, help="minimum title-similarity score (0-1), forwarded to find_cross_source_duplicates.py")
    args = parser.parse_args()

    fetch_extra = []
    if args.months is not None:
        fetch_extra += ["--months", str(args.months)]
    if args.start:
        fetch_extra += ["--start", args.start]

    for source in SOURCES:
        run(f"fetch_{source}_events.py", *fetch_extra)
        run(f"partition_{source}_events.py")

    run("fetch_holidays.py")
    run("partition_holidays.py")

    run("extract_filters.py")

    find_extra = []
    if args.min_ratio is not None:
        find_extra += ["--min-ratio", str(args.min_ratio)]
    run("find_cross_source_duplicates.py", *find_extra)


if __name__ == "__main__":
    main()
