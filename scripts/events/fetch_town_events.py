#!/usr/bin/env python3
"""Fetch upcoming events from the Town of Needham's own calendar
(needhamma.gov, a CivicPlus/CivicEngage site -- separate from the library's
Assabet-hosted calendar) and write one JSON object per event to a JSONL
file.

The site has no public JSON API, so this scrapes its "list" calendar view,
one request per month:
    https://www.needhamma.gov/calendar.aspx?view=list&year=<year>&month=<month>&CID=0
CID=0 means "all calendars"; the page groups events into one
<div id="CID<n>" class="calendar"> block per category (e.g. "Community
Events", "Public Meetings Calendar"), each containing an <li> per event with
a hidden schema.org/Event microdata block (name/startDate/description/
location) plus a human-readable "<div class="date">" string used only to
recover the end time (schema.org/Event has no endDate here). A whole month's
events -- across every category -- come back on this single page; there's
no per-day pagination.

Unlike the library source, each event occurrence already has its own unique
id ("EID", read off the title link's id="eventTitle_<EID>" rather than its
href -- externally-organized events link offsite instead of to the town's
own detail page), even for recurring meetings, so no (id, date)
disambiguation is needed. Multi-day all-day events (e.g. a weekly sign
posting) appear as a single <li> carrying their real start date, which can
fall in an earlier month than the one requested; they end up keyed by that
earlier date, same as the library source's dedupe-by-id handles (benign)
re-fetches of the same event across overlapping month windows. Their span
isn't captured beyond that start date, since the JSONL schema (shared with
the library source, see partition_library_events.py) has no end-date field.

Respects the site's robots.txt (Crawl-delay: 10) via --delay. Separately,
robots.txt disallows /calendar.aspx for a named group of AI crawlers
(including ClaudeBot) specifically -- not for generic/unnamed bots -- so
this script is only meant to be run by someone authorized to scrape this
page on the town's behalf despite that block.
"""
import argparse
import json
import re
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.needhamma.gov"
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-town-events-fetch/1.0)"

TIME_RE = re.compile(r"\d{1,2}:\d{2}\s*(?:AM|PM)")
TIME_RANGE_RE = re.compile(
    r"(\d{1,2}):(\d{2})\s*(AM|PM)\s*-\s*(\d{1,2}):(\d{2})\s*(AM|PM)"
)


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def parse_end(date_text, event_date):
    """Recover the end instant from the "<div class="date">" human string
    (e.g. "December 1, 2026, 6:30 PM - 8:00 PM"), assuming -- as every
    observed case has it -- that a time range stays within the same day as
    the schema.org startDate. Returns None if the text has no time range
    (a single time, or an all-day/multi-day event with no time at all)."""
    match = TIME_RANGE_RE.search(date_text)
    if not match:
        return None
    _, _, _, end_hour, end_minute, end_ampm = match.groups()
    end_hour = int(end_hour) % 12
    if end_ampm == "PM":
        end_hour += 12
    return f"{event_date}T{end_hour:02d}:{int(end_minute):02d}:00"


def month_url(year, month):
    return f"{BASE_URL}/calendar.aspx?view=list&year={year}&month={month}&CID=0"


def add_months(year, month, offset):
    total = (year * 12 + (month - 1)) + offset
    return total // 12, total % 12 + 1


def parse_event(li, category_tag):
    event_div = li.find("div", itemtype="http://schema.org/Event")
    if event_div is None:
        return None

    link = li.find("h3").find("a")
    # The "More Details" link's href is usually the town's own
    # /Calendar.aspx?EID=... detail page, but for externally-organized
    # events (e.g. a concert society's own show) it points off-site
    # instead -- so pull the EID from the link's own id="eventTitle_<EID>"
    # attribute, which is always present, rather than from href.
    eid_match = re.search(r"eventTitle_(\d+)", link.get("id", ""))
    eid = eid_match.group(1) if eid_match else None

    title = event_div.find("span", itemprop="name").get_text(strip=True)

    start_raw = event_div.find("span", itemprop="startDate").get_text(strip=True)
    event_date = start_raw[:10]

    date_div = li.find("div", class_="date")
    date_text = re.sub(r"\s+", " ", date_div.get_text()).strip() if date_div else ""
    has_time = bool(TIME_RE.search(date_text))
    start = start_raw if has_time else None
    end = parse_end(date_text, event_date) if has_time else None

    location = None
    location_name = event_div.find("span", itemprop="location")
    if location_name is not None:
        location_name = location_name.find("span", itemprop="name")
    if location_name is not None:
        location = " ".join(location_name.get_text(" ", strip=True).split()) or None
    # The site fills in this literal string as a placeholder when no real
    # location was entered for the event -- treat it the same as missing.
    if location == "Event Location":
        location = None

    description = None
    description_p = event_div.find("p", itemprop="description")
    if description_p is not None:
        for extra in description_p.find_all(["img", "a"]):
            extra.decompose()
        description = " ".join(description_p.get_text(" ", strip=True).split()) or None

    year, month, day = event_date.split("-")
    url = f"{BASE_URL}/Calendar.aspx?EID={eid}&month={int(month)}&year={year}&day={int(day)}&calType=0"

    return {
        "id": eid,
        "title": title,
        "date": event_date,
        "start": start,
        "end": end,
        "location": location,
        "url": url,
        "tags": [category_tag],
        "description": description,
    }


def fetch_month(session, year, month):
    url = month_url(year, month)
    r = session.get(url, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    events = []
    for category_div in soup.find_all("div", id=re.compile(r"^CID\d+$")):
        heading = category_div.find("h2", class_="title")
        category_tag = slugify(heading.get_text(strip=True)) if heading else None
        ol = category_div.find("ol")
        if ol is None:
            continue
        for li in ol.find_all("li", recursive=False):
            event = parse_event(li, category_tag)
            if event is not None and event["id"]:
                events.append(event)
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, default=8, help="number of months to fetch (default: 1 month behind through 6 months ahead)")
    parser.add_argument("--start", help="first month to fetch, as YYYY-MM (default: 1 month before the current month)")
    parser.add_argument("--out", default="staging/needham_town_events.jsonl")
    parser.add_argument("--delay", type=float, default=10.0, help="seconds between requests (site's robots.txt asks for 10)")
    args = parser.parse_args()

    if args.start:
        start_year, start_month = (int(p) for p in args.start.split("-"))
    else:
        today = date.today()
        start_year, start_month = add_months(today.year, today.month, -1)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    events = {}
    for i in range(args.months):
        year, month = add_months(start_year, start_month, i)
        print(f"Fetching {year}-{month:02d}...", file=sys.stderr)
        for event in fetch_month(session, year, month):
            events[event["id"]] = event
        if i < args.months - 1:
            time.sleep(args.delay)

    ordered = sorted(events.values(), key=lambda e: (e["date"] or "", e["start"] or ""))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for event in ordered:
            f.write(json.dumps(event) + "\n")

    print(f"Wrote {len(ordered)} events to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
