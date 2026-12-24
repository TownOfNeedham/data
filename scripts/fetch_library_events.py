#!/usr/bin/env python3
"""Fetch upcoming events from the Needham Free Public Library's calendar and
write one JSON object per event to a JSONL file.

Source chain: https://needhamlibrary.org/events/ embeds the actual calendar
in an iframe pointed at a third-party vendor, Assabet Interactive
(https://needhamma.assabetinteractive.com/calendar/) -- the library's own
page has no event data of its own, it's just a wrapper.

The calendar has no public JSON API, so this scrapes its "event-listing"
HTML view, one request per month:
    https://needhamma.assabetinteractive.com/calendar/<year>-<month-name>/event-listing/
(e.g. .../calendar/2026-december/event-listing/). Each event is rendered as
a <div class="listing-event event event-<slug> ... category-<category>
branch-<branch> location-<location> cf"> containing the title, an
already-localized date/time string, room/branch/address, and a description
excerpt -- so no timezone math or separate geocoding is needed. The raw
"H:MM AM/PM-H:MM AM/PM" string is parsed into "start"/"end" ISO instants
(naive, local time) for the calendar's hour-grid views and then discarded;
events whose time doesn't match that shape (e.g. "All Day") keep
"start"/"end" as null and render as all-day.

The same markup also includes meeting-room bookings by outside groups (e.g.
"Needham Art Association" reserving the Community Room) mixed in with actual
library-run programs. Those have category-none and link to
/meeting-and-study-rooms/<slug>/ instead of /calendar/<slug>/ -- we filter
them out by that URL path, since they aren't library events.

A multi-day listing (e.g. a take-and-make kit available for pickup all
week) is rendered by the source as one <div class="listing-event"> per
pickup day, all sharing the same data-slug -- see merge_multiday_listings,
which collapses an unbroken run of those back into a single event with
"end" set (same spanning-bar treatment as a multi-day school closure; see
fetch_school_events.py), rather than leaving it as several single-day
rows. A slug whose days have a gap is left split, each occurrence getting
a date-suffixed id instead, since collapsing it would misrepresent the
gap days as also available.

Respects the site's robots.txt (Crawl-delay: 20) via --delay.
"""
import argparse
import calendar
import json
import re
import sys
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://needhamma.assabetinteractive.com"
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-library-events-fetch/1.0)"

# The source site's own category slugs aren't all used as-is: shorten them to
# match the site's other tags (e.g. "adult", "childrens").
TAG_RENAMES = {
    "young-adult-programs": "young-adult",
    "childrens": "children",
}

DAY_DATE_RE = re.compile(r"day-(\d{4}-\d{2}-\d{2})")
TIME_RANGE_RE = re.compile(r"^(\d{1,2}:\d{2})\s*(AM|PM)?[–—](\d{1,2}:\d{2})\s*(AM|PM)$")


def parse_time_range(event_date, time_str):
    """Turn the scraped "H:MM[ AM/PM]-H:MM AM/PM" range plus the event's own
    date into real start/end ISO instants, so the site's calendar can place
    events on an hour grid instead of treating everything as all-day. Mirrors
    start_time_sort_key's AM/PM-inheritance rule for the start time. Returns
    (None, None) for anything that doesn't match (e.g. "All Day"), which the
    calendar then falls back to rendering as an all-day event."""
    match = TIME_RANGE_RE.match(time_str or "")
    if not match or not event_date:
        return None, None
    start, start_ampm, end, end_ampm = match.groups()
    ampm = start_ampm or end_ampm

    start_hour, start_minute = (int(p) for p in start.split(":"))
    start_hour %= 12
    if ampm == "PM":
        start_hour += 12

    end_hour, end_minute = (int(p) for p in end.split(":"))
    end_hour %= 12
    if end_ampm == "PM":
        end_hour += 12

    start_iso = f"{event_date}T{start_hour:02d}:{start_minute:02d}:00"
    end_iso = f"{event_date}T{end_hour:02d}:{end_minute:02d}:00"
    return start_iso, end_iso


def month_url(year, month):
    month_name = calendar.month_name[month].lower()
    return f"{BASE_URL}/calendar/{year}-{month_name}/event-listing/"


def add_months(year, month, offset):
    total = (year * 12 + (month - 1)) + offset
    return total // 12, total % 12 + 1


def parse_event(div):
    h3 = div.find("h3")
    if h3 is None:
        return None  # a branch-closed notice, not an event
    link = h3.find("a")
    href = link["href"]
    if urlparse(href).path.split("/")[1] != "calendar":
        return None  # a meeting-room booking, not a library event

    day_div = div.parent
    date_match = DAY_DATE_RE.search(" ".join(day_div.get("class", [])))
    event_date = date_match.group(1) if date_match else None

    title = link.get_text(strip=True)

    time_span = div.find("span", class_="event-time")
    location_span = div.find("span", class_="event-location")
    location_parts = [
        s.get_text(strip=True)
        for s in (location_span.find_all("span") if location_span else [])
    ]

    description_div = div.find("div", class_="event-description-excerpt")
    description = None
    if description_div:
        for extra in description_div.find_all(["img", "a"]):
            extra.decompose()
        description = description_div.get_text(" ", strip=True) or None

    tags = sorted(
        {
            TAG_RENAMES.get(c[len("category-") :], c[len("category-") :])
            for c in div.get("class", [])
            if c.startswith("category-") and c != "category-none"
        }
    )

    time_str = time_span.get_text(strip=True) if time_span else None
    start, end = parse_time_range(event_date, time_str)

    return {
        "id": link.get("data-slug"),
        "title": title,
        "date": event_date,
        "start": start,
        "end": end,
        "location": ", ".join(location_parts) if location_parts else None,
        "url": href,
        "tags": tags,
        "description": description,
    }


def is_contiguous(dates):
    """True if sorted ISO date strings form an unbroken run of calendar
    days, e.g. a take-and-make kit available for pickup every day of its
    run (see merge_multiday_listings)."""
    days = sorted(date.fromisoformat(d) for d in dates)
    return all((b - a).days == 1 for a, b in zip(days, days[1:]))


def merge_multiday_listings(events_by_id_date):
    """Collapses a multi-day listing's one-row-per-pickup-day rows (see the
    module docstring) back into a single event spanning the whole run,
    same spanning-bar treatment as a multi-day school closure (see
    fetch_school_events.py's parse_event) -- rather than leaving it as
    several separate single-day rows, each only disambiguated by a
    date-suffixed id. Only merges a run with no gaps: a kit offered on
    scattered, non-consecutive days would misrepresent the days in between
    as also available if shown as one unbroken bar."""
    occurrences_by_id = defaultdict(list)
    for (event_id, _event_date), event in events_by_id_date.items():
        occurrences_by_id[event_id].append(event)

    merged = []
    for event_id, occurrences in occurrences_by_id.items():
        occurrences.sort(key=lambda e: e["date"])
        if len(occurrences) == 1:
            merged.append(occurrences[0])
            continue
        dates = [e["date"] for e in occurrences]
        if is_contiguous(dates):
            event = dict(occurrences[0])
            last_day = date.fromisoformat(dates[-1])
            event["end"] = (last_day + timedelta(days=1)).isoformat()
            merged.append(event)
        else:
            # Disambiguate the output "id" for each occurrence so it still
            # gets a unique id (used for deep-linking to a specific
            # occurrence in the calendar UI).
            for event in occurrences:
                event = dict(event)
                event["id"] = f"{event['id']}-{event['date']}"
                merged.append(event)
    return merged


def fetch_month(session, year, month):
    url = month_url(year, month)
    r = session.get(url, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    events = []
    for div in soup.find_all("div", class_="listing-event"):
        event = parse_event(div)
        if event is not None:
            events.append(event)
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, default=8, help="number of months to fetch (default: 1 month behind through 6 months ahead)")
    parser.add_argument("--start", help="first month to fetch, as YYYY-MM (default: 1 month before the current month)")
    parser.add_argument("--out", default="staging/needham_library_events.jsonl")
    parser.add_argument("--delay", type=float, default=20.0, help="seconds between requests (site's robots.txt asks for 20)")
    args = parser.parse_args()

    if args.start:
        start_year, start_month = (int(p) for p in args.start.split("-"))
    else:
        today = date.today()
        start_year, start_month = add_months(today.year, today.month, -1)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    # Multi-day "take and make" kits etc. are listed once per day they can be
    # picked up, each day as its own <div class="listing-event">, but every
    # day shares the same data-slug since they all link to the same detail
    # page. Dedupe on (id, date) rather than id alone, or only the
    # last-fetched day would survive.
    events = {}
    for i in range(args.months):
        year, month = add_months(start_year, start_month, i)
        print(f"Fetching {calendar.month_name[month]} {year}...", file=sys.stderr)
        for event in fetch_month(session, year, month):
            if event["id"]:
                events[(event["id"], event["date"])] = event
        if i < args.months - 1:
            time.sleep(args.delay)

    ordered = sorted(merge_multiday_listings(events), key=lambda e: (e["date"] or "", e["start"] or ""))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for event in ordered:
            f.write(json.dumps(event) + "\n")

    print(f"Wrote {len(ordered)} events to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
