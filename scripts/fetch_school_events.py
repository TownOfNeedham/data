#!/usr/bin/env python3
"""Fetch upcoming events from Needham Public Schools' calendars
(needham.k12.ma.us, a SharpSchool/Finalsite site) and write one JSON object
per event to a JSONL file.

Each calendar page (e.g. a department's "Calendar of Events", or the
district-wide "Online School Calendar") embeds a React widget
(<div class="modernCalendarComponent">) that renders nothing server-side --
the actual events come from a client-side POST, once the page has loaded,
to a JSON web service:
    POST https://www.needham.k12.ma.us/Common/controls/WorkspaceCalendar/ws/WorkspaceCalendarWS.asmx/Modern_Events
    body: {"portletInstanceId": <int>, "primaryCalendarId": "<id>",
           "calendarIds": ["<id>"], "localFromDate": "<ISO>",
           "localToDate": "<ISO>", "filterFieldValue": null,
           "searchText": "", "categoryFieldValue": null,
           "filterOptions": null}
    response: {"d": {"error": "", "events": [...]}}  -- classic ASMX
    ScriptService envelope. This request/response shape isn't documented
    anywhere public; it was reverse-engineered from the widget's own JS
    bundle (calendar.js) and a live call made with the browser's devtools.

Each event in the response already carries machine-readable
localStartDate/localEndDate (and an isAllDay flag), so -- unlike the town
and library sources -- no human-text time parsing is needed at all. It also
carries its own numeric "eventID", which (confirmed by comparing a live
fetch across both calendars below) is unique site-wide, not just within one
calendar -- same scheme as the town source's EID -- so that alone is used
as "id", with no per-calendar prefix needed.

Multi-day all-day events (e.g. "No School (Winter Recess)") keep one JSON
object per event rather than being split into one per day -- the real
localEndDate is kept in "end" (bumped a day past is own inclusive date,
since FullCalendar's all-day "end" is exclusive; see parse_event) so the
site's calendar renders it as a single spanning bar. A month-spanning
instance of this (e.g. Dec 24 - Jan 1) only gets written into its start
month's by-month shard (see partition_school_events.py) -- dayGridMonth's
view-padding into the adjacent month covers the common case, but a direct
deep link into a bare listMonth view of the tail month alone (no padding)
would miss it.

The district calendar aggregates entries from every department calendar
(e.g. a district-wide closure also gets posted individually to the
fine/performing-arts calendar), so the same real event can show up twice
across CALENDARS below under two different eventIDs. Since both calendars
come from the same underlying database, title+start matching between them
is reliable enough to auto-merge (unlike matching across independent
organizations -- town vs. library -- which only ever gets flagged for
human review, see find_cross_source_duplicates.py): see merge_duplicates.

<div class="modernCalendarComponent"> also carries the calendar's own
data-calendar-id and data-portlet-instance-id as HTML attributes, read off
the (static, server-rendered) page shell before the POST -- so adding
another department's calendar later only means adding its page URL to
CALENDARS below; everything else (discovery, fetch, parsing) is generic.

IMPORTANT: robots.txt for this site disallows WorkspaceCalendarWS.asmx (and
sibling /WebApi/, /WebServices/, /portal/svc/ paths) under the plain
"User-agent: *" group -- i.e. for every bot, not just a named AI-crawler
group the way needhamma.gov's robots.txt singles out ClaudeBot for
/calendar.aspx (see fetch_town_events.py). This script is only meant to be
run by someone authorized to call that endpoint on the district's behalf
despite the general disallow.
"""
import argparse
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.needham.k12.ma.us"
API_URL = f"{BASE_URL}/Common/controls/WorkspaceCalendar/ws/WorkspaceCalendarWS.asmx/Modern_Events"
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-school-events-fetch/1.0)"

# (page url, tag) -- one entry per department/district calendar on the
# site. The page's own calendar-id/portlet-instance-id are discovered from
# its HTML (see discover_calendar), so adding a new department here is the
# only step needed to pull in its calendar too.
CALENDARS = [
    ("https://www.needham.k12.ma.us/cms/One.aspx?portalId=64513&pageId=3723866", "fine-performing-arts"),
    ("https://www.needham.k12.ma.us/calendars/online_school_calendar", "district"),
]


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def add_months(year, month, offset):
    total = (year * 12 + (month - 1)) + offset
    return total // 12, total % 12 + 1


def discover_calendar(session, page_url):
    """Read the widget's own calendar-id/portlet-instance-id off its
    (static) container div, rather than hardcoding them -- so the same
    code works for any page in CALENDARS without per-page special-casing."""
    r = session.get(page_url, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    widget = soup.find("div", class_="modernCalendarComponent")
    return widget["data-calendar-id"], widget["data-portlet-instance-id"]


def fetch_month(session, calendar_id, portlet_instance_id, year, month):
    to_year, to_month = add_months(year, month, 1)
    payload = {
        "portletInstanceId": int(portlet_instance_id),
        "primaryCalendarId": calendar_id,
        "calendarIds": [calendar_id],
        "localFromDate": f"{year:04d}-{month:02d}-01T00:00:00",
        "localToDate": f"{to_year:04d}-{to_month:02d}-01T00:00:00",
        "filterFieldValue": None,
        "searchText": "",
        "categoryFieldValue": None,
        "filterOptions": None,
    }
    r = session.post(API_URL, json=payload, timeout=30)
    r.raise_for_status()
    body = r.json()["d"]
    if body["error"]:
        raise RuntimeError(f"Modern_Events error: {body['error']}")
    return body["events"]


def parse_event(raw, page_url, tag):
    is_all_day = raw["isAllDay"]
    start_date = raw["localStartDate"][:10]
    end_date = raw["localEndDate"][:10]

    if is_all_day:
        start = None
        # calendar.js's toCalendarEvent feeds "end" straight to FullCalendar,
        # whose all-day "end" is exclusive -- so a closure that really runs
        # through end_date (inclusive) needs end_date+1 here to render
        # through that last day. Single-day all-day events keep "end" null,
        # same as before (FullCalendar needs no end at all for those).
        end = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat() if end_date != start_date else None
    else:
        start = raw["localStartDate"].replace(" ", "T")
        end = raw["localEndDate"].replace(" ", "T")

    location = raw["location"] or None

    description = None
    if raw["description"]:
        description = " ".join(BeautifulSoup(raw["description"], "html.parser").get_text(" ", strip=True).split()) or None

    # "category" is a free-text field on the event; every event observed so
    # far across both calendars leaves it blank, so in practice tags is
    # just [tag] -- but fold it in too, in case some future event sets it.
    tags = sorted({tag} | ({slugify(raw["category"])} if raw["category"] else set()))

    return {
        "id": str(raw["eventID"]),
        "title": raw["name"],
        "date": start_date,
        "start": start,
        "end": end,
        "location": location,
        "url": page_url,
        "tags": tags,
        "description": description,
    }


def merge_duplicates(events):
    """Collapse the same real event posted to two different calendars (see
    module docstring) into one entry, keyed on (slugified title, start-or-
    date) rather than id, since each calendar assigns it its own eventID.
    The later-processed calendar's event -- i.e. whichever is later in
    CALENDARS, "district" as of this writing -- wins as the canonical
    record (id/url/location/etc.), but keeps the union of both entries'
    tags so the merged event still carries e.g. "fine-performing-arts"."""
    merged = {}
    for event in events:
        key = (slugify(event["title"]), event["start"] or event["date"])
        existing = merged.get(key)
        if existing is not None:
            event["tags"] = sorted(set(event["tags"]) | set(existing["tags"]))
        merged[key] = event
    return list(merged.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, default=8, help="number of months to fetch (default: 1 month behind through 6 months ahead)")
    parser.add_argument("--start", help="first month to fetch, as YYYY-MM (default: 1 month before the current month)")
    parser.add_argument("--out", default="staging/needham_school_events.jsonl")
    parser.add_argument("--delay", type=float, default=5.0, help="seconds between requests (site's robots.txt sets no Crawl-delay; this is just politeness)")
    args = parser.parse_args()

    if args.start:
        start_year, start_month = (int(p) for p in args.start.split("-"))
    else:
        today = date.today()
        start_year, start_month = add_months(today.year, today.month, -1)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    events = {}
    first_request = True

    def throttle():
        nonlocal first_request
        if not first_request:
            time.sleep(args.delay)
        first_request = False

    for page_url, tag in CALENDARS:
        throttle()
        calendar_id, portlet_instance_id = discover_calendar(session, page_url)
        for i in range(args.months):
            year, month = add_months(start_year, start_month, i)
            throttle()
            print(f"Fetching {tag} {year}-{month:02d}...", file=sys.stderr)
            for raw in fetch_month(session, calendar_id, portlet_instance_id, year, month):
                event = parse_event(raw, page_url, tag)
                events[event["id"]] = event

    deduped = merge_duplicates(events.values())
    ordered = sorted(deduped, key=lambda e: (e["date"] or "", e["start"] or ""))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for event in ordered:
            f.write(json.dumps(event) + "\n")

    print(f"Wrote {len(ordered)} events to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
