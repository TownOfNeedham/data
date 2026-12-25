#!/usr/bin/env python3
"""Compute Massachusetts legal (state) holidays and write one JSON object
per holiday to a JSONL file.

There's no free API for these (Nager.Date -- used by fetch_federal_holidays.py
-- only tracks the holidays it recognizes as federal or as belonging to a
specific state/county subdivision, and doesn't carry Massachusetts-only
holidays like Patriots' Day at all). Unlike the scraped sources, though, the
dates are statutory and computable: M.G.L. c.4 s.7 cl.18 fixes each holiday
to either a specific date or an "Nth weekday of month" rule, confirmed
against the Secretary of the Commonwealth's own list
(https://www.sec.state.ma.us/divisions/cis/legal-holidays.htm,
"Legal Holidays and Statistics"). Suffolk County also observes Evacuation
Day (Mar 17) and Bunker Hill Day (June 17), but per that same page state and
municipal agencies -- including Suffolk County's own -- stay open on them,
since they aren't actual state holidays; they're left out here.

Massachusetts' weekend-observance rule differs from the federal one used by
fetch_federal_holidays.py: a holiday falling on Sunday is observed the
following Monday, but one falling on Saturday is simply observed on
Saturday itself (no Friday shift). The Nth-weekday holidays (always a
Monday or Thursday) never need any shift.
"""
import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

MONDAY = 0
THURSDAY = 3

SOURCE_URL = "https://www.sec.state.ma.us/divisions/cis/legal-holidays.htm"


def nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + 7 * (n - 1))


def last_weekday(year, month, weekday):
    next_month_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    delta = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=delta)


def observed(d):
    """Massachusetts observes a Sunday holiday on the following Monday, and
    a Saturday holiday on that same Saturday (no shift)."""
    return d + timedelta(days=1) if d.weekday() == 6 else d


def ma_holidays(year):
    return {
        "New Year's Day": observed(date(year, 1, 1)),
        "Martin Luther King, Jr. Day": nth_weekday(year, 1, MONDAY, 3),
        "Washington's Birthday": nth_weekday(year, 2, MONDAY, 3),
        "Patriots' Day": nth_weekday(year, 4, MONDAY, 3),
        "Memorial Day": last_weekday(year, 5, MONDAY),
        "Juneteenth": observed(date(year, 6, 19)),
        "Independence Day": observed(date(year, 7, 4)),
        "Labor Day": nth_weekday(year, 9, MONDAY, 1),
        "Columbus Day": nth_weekday(year, 10, MONDAY, 2),
        "Veterans Day": observed(date(year, 11, 11)),
        "Thanksgiving Day": nth_weekday(year, 11, THURSDAY, 4),
        "Christmas Day": observed(date(year, 12, 25)),
    }


def fetch_year(year):
    holidays = []
    for title, d in ma_holidays(year).items():
        holidays.append(
            {
                "id": f"ma-{d.isoformat()}",
                "title": title,
                "date": d.isoformat(),
                "start": None,
                "end": None,
                "location": None,
                "url": SOURCE_URL,
                "tags": [],
                "description": "Massachusetts state holiday -- state, county, and municipal offices closed.",
            }
        )
    return holidays


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--years", default=f"{date.today().year},{date.today().year + 1}", help="comma-separated calendar years to compute (default: this year and next)")
    parser.add_argument("--out", default="staging/ma_holidays.jsonl")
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
