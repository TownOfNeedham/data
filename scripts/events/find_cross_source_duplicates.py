#!/usr/bin/env python3
"""
Scans events/by-month/*.json (the shared, already-partitioned shards every
source writes into -- see partition_library_events.py) for events from two
*different* sources (school/town/library) that look like they describe the
same real-world happening, and writes the candidate groups to
staging/cross_source_duplicate_candidates.jsonl for a human to review.

This is deliberately a reporting-only script. Unlike the within-source
merge in fetch_school_events.py (safe to auto-apply, since both of that
source's calendars are mirrors of the same underlying database), two
independent organizations describe the same event in their own words, so a
title-similarity match here is only ever a hint, not proof. Silently
auto-merging on a false positive would drop a real, distinct event from
the site; a human looking at a flagged group and dismissing it is the
much cheaper mistake. Nothing in this script modifies by-month shards.

Matching heuristic: group events by exact calendar date, then for every
cross-source pair landing on the same date, score title similarity with
difflib.SequenceMatcher over a normalized (lowercased, punctuation-
stripped, stopword-filtered) word sequence. Each pair scoring at or above
MIN_RATIO is written out as its own candidate (today always two events,
since matching is pairwise, but the schema below doesn't assume exactly
two -- a future version could union overlapping pairs so a third source's
matching copy lands in the same group), carrying the full event records
plus the score, so a reviewer can judge from title/description/location
whether they're really the same event.

Once a human has looked at a flagged group -- either confirming it's the
same real event, or dismissing it as a coincidence (e.g. a school closure
notice and an unrelated library program that just happens to land on the
same day) -- that verdict belongs in staging/
cross_source_duplicate_resolutions.jsonl, one line per decision:
    {"events": ["town:1234", "school:5678"], "verdict": "duplicate"}
For a "duplicate" verdict, list the event to keep as canonical *first* --
merge_cross_source_duplicates.py reads that ordering to decide which event
survives (tags from the rest are unioned onto it, the others are dropped
from events/by-month/*.json). This script never writes the resolutions
file; a person appends to it after reading
cross_source_duplicate_candidates.jsonl. Every run re-derives candidates
from scratch (ids are stable per source -- town/school use the site's own
numeric EID, library uses its slug(+date) -- so the same real group keeps
the same key across re-fetches), then drops any group already present in
the resolutions ledger, regardless of verdict, so a resolved group doesn't
clutter the candidates file again on the next run.
"""
import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path

MIN_RATIO = 0.6

STOPWORDS = {
    "the", "a", "an", "of", "at", "in", "on", "to", "for", "and", "with",
    "by", "from", "presents", "presented", "needham",
}


def normalize(title):
    words = re.sub(r"[^a-z0-9\s]", " ", title.lower()).split()
    words = [w for w in words if w not in STOPWORDS]
    return " ".join(words)


def title_similarity(a, b):
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def load_shards(shard_dir):
    events = []
    for path in sorted(Path(shard_dir).glob("*.json")):
        with open(path) as f:
            events.extend(json.load(f))
    return events


def load_resolutions(path):
    """A resolved group's key, regardless of verdict -- "duplicate" or
    "distinct" both mean a human has already made the call on this group."""
    if not Path(path).exists():
        return set()
    resolved = set()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                resolved.add(group_key_from_refs(json.loads(line)["events"]))
    return resolved


def event_ref(event):
    return f"{event['source']}:{event['id']}"


def group_key(events):
    return group_key_from_refs(event_ref(e) for e in events)


def group_key_from_refs(refs):
    return tuple(sorted(refs))


def find_candidates(events, min_ratio, resolved):
    by_date = {}
    for event in events:
        if event.get("date"):
            by_date.setdefault(event["date"], []).append(event)

    candidates = []
    for day_events in by_date.values():
        if len(day_events) < 2:
            continue
        for a, b in combinations(day_events, 2):
            if a.get("source") == b.get("source"):
                continue
            if group_key([a, b]) in resolved:
                continue
            ratio = title_similarity(a.get("title", ""), b.get("title", ""))
            if ratio >= min_ratio:
                candidates.append({"score": round(ratio, 3), "date": a["date"], "events": [a, b]})

    candidates.sort(key=lambda c: -c["score"])
    return candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shard-dir", default="events/by-month")
    parser.add_argument("--out", default="staging/cross_source_duplicate_candidates.jsonl")
    parser.add_argument("--resolutions", default="staging/cross_source_duplicate_resolutions.jsonl", help="human-maintained ledger of already-decided groups; see module docstring")
    parser.add_argument("--min-ratio", type=float, default=MIN_RATIO, help="minimum title-similarity score (0-1) to flag a group")
    args = parser.parse_args()

    events = load_shards(args.shard_dir)
    resolved = load_resolutions(args.resolutions)
    candidates = find_candidates(events, args.min_ratio, resolved)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for candidate in candidates:
            f.write(json.dumps(candidate) + "\n")

    print(f"Scanned {len(events)} events ({len(resolved)} group(s) already resolved); flagged {len(candidates)} candidate group(s) for review in {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
