#!/usr/bin/env python3
"""Compute US federal and Massachusetts state holidays and write one JSON
object per *observed* holiday-date to a JSONL file, tagged "federal" and/or
"massachusetts" -- the two render as one "Holidays" source in the events
calendar sidebar (see partition_holidays.py), with those tags as its
sub-filter chips.

Every Massachusetts state holiday (M.G.L. c.4 s.7 cl.18) is also a federal
holiday (5 U.S.C. 6103) except Patriots' Day, which Massachusetts alone
observes -- so for most of the year the two would otherwise show up as two
redundant entries on the same day. This computes both jurisdictions' dates
for each of the 12 underlying holidays and merges them into a single event
tagged with both jurisdictions when the dates agree, splitting into two
differently-tagged events only in the years they don't: federal law shifts
a Saturday-falling fixed-date holiday back to the preceding Friday, while
Massachusetts law leaves a Saturday holiday on Saturday (both shift a
Sunday holiday to the following Monday) -- so e.g. July 4th lands on two
different dates, federal and state, whenever it falls on a Saturday.

Confirmed against the Secretary of the Commonwealth's list
(https://www.sec.state.ma.us/divisions/cis/legal-holidays.htm) and OPM's
(https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/).
Evacuation Day and Bunker Hill Day are Suffolk-County-only observances --
per that same Commonwealth page, state/municipal offices (including
Suffolk's own) stay open on them -- so they're left out here.

All 12 dates are statutory, computable rules (a fixed date or an "Nth
weekday of month"), so -- unlike the scraped sources (town/library/school)
-- there's no month-window fetch or external API call: this just computes
whole calendar years, 10 of them by default.
"""
import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

MONDAY = 0
THURSDAY = 3


def nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + 7 * (n - 1))


def last_weekday(year, month, weekday):
    next_month_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    delta = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=delta)


def federal_observed(d):
    """Federal rule: a holiday falling on Saturday is observed the
    preceding Friday; on Sunday, the following Monday."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def ma_observed(d):
    """Massachusetts rule: a holiday falling on Sunday is observed the
    following Monday; on Saturday, Saturday itself (no shift)."""
    return d + timedelta(days=1) if d.weekday() == 6 else d


# Each holiday's un-shifted calendar date, which jurisdiction(s) recognize
# it (Patriots' Day is the one Massachusetts-only entry), and a Wikipedia
# article about that specific holiday -- actually explains what it is,
# unlike the OPM/Commonwealth pages this used to link to, which are just
# dense per-jurisdiction policy listings of every holiday at once.
HOLIDAYS = [
    ("new-years-day", "New Year's Day", lambda year: date(year, 1, 1), True, True, "https://en.wikipedia.org/wiki/New_Year%27s_Day"),
    ("mlk-day", "Martin Luther King, Jr. Day", lambda year: nth_weekday(year, 1, MONDAY, 3), True, True, "https://en.wikipedia.org/wiki/Martin_Luther_King_Jr._Day"),
    ("washingtons-birthday", "Washington's Birthday", lambda year: nth_weekday(year, 2, MONDAY, 3), True, True, "https://en.wikipedia.org/wiki/Washington%27s_Birthday"),
    ("patriots-day", "Patriots' Day", lambda year: nth_weekday(year, 4, MONDAY, 3), False, True, "https://en.wikipedia.org/wiki/Patriots%27_Day"),
    ("memorial-day", "Memorial Day", lambda year: last_weekday(year, 5, MONDAY), True, True, "https://en.wikipedia.org/wiki/Memorial_Day"),
    ("juneteenth", "Juneteenth", lambda year: date(year, 6, 19), True, True, "https://en.wikipedia.org/wiki/Juneteenth"),
    ("independence-day", "Independence Day", lambda year: date(year, 7, 4), True, True, "https://en.wikipedia.org/wiki/Independence_Day_(United_States)"),
    ("labor-day", "Labor Day", lambda year: nth_weekday(year, 9, MONDAY, 1), True, True, "https://en.wikipedia.org/wiki/Labor_Day_(United_States)"),
    ("columbus-day", "Columbus Day", lambda year: nth_weekday(year, 10, MONDAY, 2), True, True, "https://en.wikipedia.org/wiki/Columbus_Day"),
    ("veterans-day", "Veterans Day", lambda year: date(year, 11, 11), True, True, "https://en.wikipedia.org/wiki/Veterans_Day"),
    ("thanksgiving-day", "Thanksgiving Day", lambda year: nth_weekday(year, 11, THURSDAY, 4), True, True, "https://en.wikipedia.org/wiki/Thanksgiving_(United_States)"),
    ("christmas-day", "Christmas Day", lambda year: date(year, 12, 25), True, True, "https://en.wikipedia.org/wiki/Christmas"),
]


def describe(tags):
    if "federal" in tags and "massachusetts" in tags:
        return "Federal and Massachusetts state holiday -- government offices closed."
    if "federal" in tags:
        return "Federal holiday -- US government offices closed."
    return "Massachusetts state holiday -- state, county, and municipal offices closed."


def make_event(slug, title, d, tags, url):
    return {
        "id": f"holiday-{slug}-{d.isoformat()}",
        "title": title,
        "date": d.isoformat(),
        "start": None,
        "end": None,
        "location": None,
        "url": url,
        "tags": tags,
        "description": describe(tags),
    }


def fetch_year(year):
    events = []
    for slug, title, rule, is_federal, is_massachusetts, url in HOLIDAYS:
        raw = rule(year)
        federal_date = federal_observed(raw) if is_federal else None
        ma_date = ma_observed(raw) if is_massachusetts else None

        if federal_date is not None and ma_date is not None and federal_date == ma_date:
            events.append(make_event(slug, title, federal_date, ["federal", "massachusetts"], url))
        else:
            if federal_date is not None:
                events.append(make_event(slug, title, federal_date, ["federal"], url))
            if ma_date is not None:
                events.append(make_event(slug, title, ma_date, ["massachusetts"], url))
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    default_years = ",".join(str(date.today().year + i) for i in range(10))
    parser.add_argument("--years", default=default_years, help="comma-separated calendar years to compute (default: this year through 9 years out)")
    parser.add_argument("--out", default="staging/holidays.jsonl")
    args = parser.parse_args()

    years = [int(y) for y in args.years.split(",")]

    holidays = {}
    for year in years:
        for holiday in fetch_year(year):
            holidays[holiday["id"]] = holiday

    ordered = sorted(holidays.values(), key=lambda h: h["date"])

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for holiday in ordered:
            f.write(json.dumps(holiday) + "\n")

    print(f"Wrote {len(ordered)} holidays to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
