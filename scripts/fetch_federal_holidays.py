#!/usr/bin/env python3
"""Fetch US federal holidays from the Nager.Date public API
(https://date.nager.at), a free, keyless, open-data service of statutory
holidays by country, and write one JSON object per holiday to a JSONL file.

Unlike the scraped sources (town/library/school), there's no month-window
fetch here: a year's federal holidays are fixed in advance by law (5 U.S.C.
6103), so this just pulls whole calendar years -- 10 of them by default,
since there's no reason not to have the date-shift-adjusted dates on hand
well ahead of time.

Nager's response for US includes both the 11 holidays recognized nationwide
("global": true -- these are exactly the federal holidays) and a long tail
of state/county-specific observances (e.g. "Lincoln's Birthday" in a handful
of states, "Indigenous Peoples' Day" in others) it also tracks for the US --
only the "global": true entries are kept. Nager already returns the
*observed* date (e.g. a July 4th that falls on a Saturday comes back dated
the preceding Friday, per the federal Saturday-observance rule), which is
what matters for an "is the government closed today" calendar.
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

import requests

API_URL = "https://date.nager.at/api/v3/PublicHolidays/{year}/US"
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-federal-holidays-fetch/1.0)"


def fetch_year(session, year):
    r = session.get(API_URL.format(year=year), timeout=30)
    r.raise_for_status()
    holidays = []
    for entry in r.json():
        if not entry.get("global"):
            continue
        holidays.append(
            {
                "id": f"federal-{entry['date']}",
                "title": entry["name"],
                "date": entry["date"],
                "start": None,
                "end": None,
                "location": None,
                "url": "https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/",
                "tags": [],
                "description": "Federal holiday -- US government offices closed.",
            }
        )
    return holidays


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    default_years = ",".join(str(date.today().year + i) for i in range(10))
    parser.add_argument("--years", default=default_years, help="comma-separated calendar years to fetch (default: this year through 9 years out)")
    parser.add_argument("--out", default="staging/federal_holidays.jsonl")
    args = parser.parse_args()

    years = [int(y) for y in args.years.split(",")]

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    holidays = {}
    for year in years:
        print(f"Fetching {year}...", file=sys.stderr)
        for holiday in fetch_year(session, year):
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
