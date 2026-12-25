#!/usr/bin/env python3
"""
Fetch recently-recorded Needham deeds from the Norfolk County Registry of
Deeds' public search system (norfolkresearch.org), and write one JSON object
per recorded document to a JSONL file.

Why: aggregate_recent_sales.py's other two inputs both lag badly --
assessor.sales.Sales (scraped from the Tyler "MA Public Access" site by
fetch_parcel_details.py) hasn't recorded a new Needham sale since
2026-02-13, confirmed stale by a live re-fetch; gis.LS_DATE/LS_PRICE
(MassGIS's parcel feed) does better but is still ~4 months behind. The
Registry of Deeds publishes a recorded document "within minutes" per its
own documentation, and -- unlike those other two sources -- the sale price
(the deed's "consideration") is a plain field in its search results, not
something that has to be read off a scanned document image.

By default this only fetches back to shortly before that GIS staleness
cutoff (see gis_staleness_cutoff() and --start-date below) rather than some
fixed window -- GIS and the Tyler scrape already cover everything before
it, so asking the Registry for more than that is both redundant and
needlessly slow/impolite against a government-hosted system. Pass an
explicit --start-date (or --days) to pull a longer range on purpose, e.g.
for an initial backfill before any of this pipeline's other data existed.

Source: https://www.norfolkresearch.org/ALIS/WW400R.HTM (an "ALIS" land
records system; same backend also serves masslandrecords.com's Norfolk
County option). Reverse-engineered the same way fetch_parcel_details.py
reverse-engineered the Tyler site -- there's no public API, just a
GET-based search form:

  1. The "Entry Date" search (WSIQTP=LR13AP&WSKYCD=E) takes a date range
     (W9FDTA/W9TDTA, MMDDYYYY), a town code (W9TOWN=NDHM for Needham), a
     document-type filter (W9ABR -- "*DD" is the whole "deed document
     group"), and a consideration range (W9FC$/W9TC$, in dollars -- the
     server validates TO >= FROM, so both must be given even when FROM is
     the only one that matters to us).
  2. Passing W9ABR="*DD" bare on the first request is enough -- the server
     expands it server-side into the full group (confirmed:
     "DEED FCDD GRNT M.DD NDEEDOCNC ORGD RQST S.DD TR/BIUDEED") and echoes
     that expansion back as a hidden form field for subsequent requests.
  3. Pagination ("Next") is just a form resubmit with WSIQTP changed to
     "LR13N", carrying forward every other hidden field from the current
     page verbatim -- including W9RCCY/W9RCMM/W9RCDD/W9CTLN, an opaque
     server-side cursor into the result set. Confirmed by capturing a real
     two-page sequence: the cursor fields change between pages and resending
     them (plus WSIQTP=LR13N) returns the next page's results, not the same
     page again. We don't try to interpret the cursor -- just round-trip
     whatever hidden fields the page gives us. Page size is small (~3
     results/page in testing), so a multi-month pull is many requests.
  4. Each result is one ad-hoc-formatted HTML blob per document inside the
     results list (not a clean table), with Bk-Pg, "Recorded: MM-DD-YYYY @
     HH:MM:SSam/pm", Type, "Doc$" (the consideration/price), Desc, Town,
     Addr (street address, sometimes missing a house number), and one row
     per Grantor ("Gtor")/Grantee ("Gtee"). Parsed with regex over the
     entity-decoded text rather than a strict HTML parser -- the markup has
     unclosed <tr>/<td> pairs (e.g. "<tr><td>Grp: 1<tr><td>Type:...") that
     trip up parsers expecting valid nesting, but entity-decode + split on
     "Bk-Pg:" + regex per chunk handles it fine since the field labels
     themselves are unambiguous anchors.
  5. "No (more) matches found" in the page body means the result set (or
     page) is exhausted.

"*DD" includes document types well beyond ordinary arm's-length sales
(Master Deed just establishes a condominium; Sheriff's/Tax/Foreclosure
Deeds are forced sales; Grant and Transfer-of-Beneficial-Interest aren't
typical resales either) -- this script keeps all of them in its raw output
and leaves the DEED/UDEED filtering to aggregate_recent_sales.py, so that
script's filtering logic (and any future changes to it) doesn't require a
re-fetch.

This is a slow crawl against a government-hosted, publicly-funded system --
be polite (single session, conservative --delay). Unlike
fetch_parcel_details.py's ~10,900-parcel crawl, a single town's trailing
window is a modest number of pages, so no worker pool here.

Run this periodically by hand (like fetch_parcel_details.py and the
fetch_*_events.py scripts) and recommit its output; there's no scheduled
automation for it.
"""
import argparse
import html as html_module
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

BASE_URL = "https://www.norfolkresearch.org/ALIS/WW400R.HTM"
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-registry-fetch/1.0)"

TOWN_CODE = "NDHM"  # Needham
DOC_TYPE_GROUP = "*DD"  # "Deed document group" -- server expands this; see docstring

RESIDENTIAL_USE_CODES = {"101", "102", "104", "105"}
GIS_LS_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")

RECORD_RE = re.compile(r"(?=Bk-Pg:)")
BK_PG_RE = re.compile(r"Bk-Pg:(\d+-\d+)")
RECORDED_RE = re.compile(r"Recorded:\s*(\d{2}-\d{2}-\d{4})\s*@\s*([\d:]+(?:am|pm))")
TYPE_PRICE_RE = re.compile(r"Type:\s*(\S+)\s*Doc\$:\s*([\d,]+\.\d{2})")
DESC_RE = re.compile(r"Desc:\s*([^<]*)")
TOWN_ADDR_RE = re.compile(r"Town:\s*([^<]*?)\s*Addr:\s*([^<]*?)(?:\s*Map Book-Page:)?\s*(?=<)")
PARTY_RE = re.compile(r">([^<]+?)\s*\((Gtor|Gtee)\)</a>")
NO_MORE_MATCHES = "No (more) matches found"
DATE_RANGE_ERROR_RE = re.compile(r"Only 01-01-1793 through (\d{2}-\d{2}-\d{4}) avail")


def parse_recorded(date_str):
    """"Recorded:" date is MM-DD-YYYY, unlike the assessor site's D-M-Y."""
    month, day, year = (int(p) for p in date_str.split("-"))
    return date(year, month, day)


def parse_records(html_text):
    """Yields one dict per recorded document in a results page."""
    text = html_module.unescape(html_text).replace("\xa0", " ")
    chunks = RECORD_RE.split(text)
    for chunk in chunks:
        if not chunk.startswith("Bk-Pg:"):
            continue
        bk_pg_m = BK_PG_RE.match(chunk)
        recorded_m = RECORDED_RE.search(chunk)
        type_price_m = TYPE_PRICE_RE.search(chunk)
        if not (bk_pg_m and recorded_m and type_price_m):
            print(f"warning: couldn't parse a result block (Bk-Pg {bk_pg_m.group(1) if bk_pg_m else '?'})", file=sys.stderr)
            continue

        desc_m = DESC_RE.search(chunk)
        town_addr_m = TOWN_ADDR_RE.search(chunk)
        parties = PARTY_RE.findall(chunk)

        yield {
            "book_page": bk_pg_m.group(1),
            "recorded_date": parse_recorded(recorded_m.group(1)).isoformat(),
            "recorded_time": recorded_m.group(2),
            "doc_type": type_price_m.group(1),
            "consideration": float(type_price_m.group(2).replace(",", "")),
            "desc": desc_m.group(1).strip() if desc_m else None,
            "town": town_addr_m.group(1).strip() if town_addr_m else None,
            "addr": town_addr_m.group(2).strip() if town_addr_m else None,
            "grantors": [name.strip() for name, role in parties if role == "Gtor"],
            "grantees": [name.strip() for name, role in parties if role == "Gtee"],
        }


def extract_hidden_fields(html_text):
    """Reads back every hidden <input> on the page as {name: value}, so the
    next page request can round-trip the server's own state (including the
    opaque W9RC*/W9CTLN cursor fields) without needing to parse or
    understand it. Attribute order/spelling is inconsistent in the wild
    (most inputs are `name="X" id="X" value="Y"`, but at least one is
    `name="W9TC$" is="W9TC$" value="Y"` -- a typo'd `id`), so this reads
    name/value generically by attribute rather than assuming a fixed order."""
    text = html_module.unescape(html_text)
    fields = {}
    for m in re.finditer(r'<input\s+type="hidden"([^>]*)>', text):
        attrs = dict(re.findall(r'([\w$]+)="([^"]*)"', m.group(1)))
        name = attrs.get("name")
        if name:
            fields[name] = attrs.get("value", "")
    return fields


def fetch_page(session, params):
    resp = session.get(BASE_URL, params=params, timeout=30)
    resp.raise_for_status()
    return resp.text


def fetch_all(session, start_date, end_date, min_consideration, delay):
    params = {
        "WSHTNM": "WW413R00",
        "WSIQTP": "LR13AP",
        "WSKYCD": "E",
        "WSWVER": "2",
        "W9ABR": DOC_TYPE_GROUP,
        "W9TOWN": TOWN_CODE,
        "W9FDTA": start_date.strftime("%m%d%Y"),
        "W9TDTA": end_date.strftime("%m%d%Y"),
        "W9FC$": str(min_consideration),
        "W9TC$": "99999999",
    }

    all_records = []
    page = 0
    clamped_date = False
    while True:
        html_text = fetch_page(session, params)

        # The site's own index can lag the requested --end-date (e.g. it
        # was last refreshed yesterday) and responds with a JS alert page
        # rather than empty results in that case. Clamp to what it reports
        # as actually available and retry once rather than erroring out.
        date_error = DATE_RANGE_ERROR_RE.search(html_text)
        if date_error and not clamped_date:
            clamped_date = True
            available_end = datetime.strptime(date_error.group(1), "%m-%d-%Y").date()
            print(f"requested end date unavailable; clamping to {available_end}", file=sys.stderr)
            params["W9TDTA"] = available_end.strftime("%m%d%Y")
            continue

        if NO_MORE_MATCHES in html_text:
            break
        page_records = list(parse_records(html_text))
        if not page_records:
            # Got a page back but couldn't parse anything from it -- stop
            # rather than loop forever on a page we don't understand.
            print("warning: page had no parseable records and no "
                  "'no more matches' marker; stopping", file=sys.stderr)
            break
        all_records.extend(page_records)
        page += 1
        print(f"page {page}: {len(page_records)} record(s), {len(all_records)} total", file=sys.stderr)

        hidden = extract_hidden_fields(html_text)
        hidden["WSIQTP"] = "LR13N"
        params = hidden
        time.sleep(delay)

    return all_records


def gis_staleness_cutoff(shards_dir):
    """The latest gis.LS_DATE seen across every residential parcel in
    parcels/by-map-no -- MassGIS's feed is only as fresh as this date (see
    aggregate_recent_sales.py's docstring), so there's no point asking the
    Registry for anything from before it: GIS/the Tyler assessor scrape
    already covers that range. Returns None if no shard has a parseable
    LS_DATE at all (e.g. --shards-dir doesn't exist)."""
    cutoff = None
    shards_path = Path(shards_dir)
    if not shards_path.exists():
        return None
    for shard_path in shards_path.glob("*.json"):
        shard = json.loads(shard_path.read_text())
        for parcel_id, rec in shard.items():
            gis = rec.get("gis") or {}
            if gis.get("USE_CODE") not in RESIDENTIAL_USE_CODES:
                continue
            m = GIS_LS_DATE_RE.match(str(gis.get("LS_DATE") or ""))
            if not m:
                continue
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if cutoff is None or d > cutoff:
                cutoff = d
    return cutoff


class HelpFormatter(argparse.RawDescriptionHelpFormatter, argparse.ArgumentDefaultsHelpFormatter):
    """Combines both so --help shows the module docstring as-is while
    also appending each argument's default to its --help text."""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=HelpFormatter)
    parser.add_argument("--out", default="staging/needham_registry_sales.jsonl", help="JSONL file to write fetched records to.")
    parser.add_argument("--shards-dir", default="parcels/by-map-no", help="Used only to auto-detect how far back to search -- see --start-date.")
    parser.add_argument("--start-date", default=None, help="Start of search range, YYYY-MM-DD. Default: auto-detected as --buffer-days before the freshest gis.LS_DATE in --shards-dir, since GIS/the Tyler assessor scrape already cover everything before that -- see gis_staleness_cutoff(). Falls back to --days if given, or 2026-01-01 if staleness can't be detected (e.g. --shards-dir missing).")
    parser.add_argument("--buffer-days", type=int, default=14, help="Safety margin subtracted from the auto-detected GIS staleness cutoff, in case it varies slightly by parcel.")
    parser.add_argument("--days", type=int, default=None, help="Alternative to --start-date: how many days back from --end-date to search. Ignored if --start-date is given.")
    parser.add_argument("--end-date", default=None, help="End of search range, YYYY-MM-DD (default: today).")
    parser.add_argument("--min-consideration", type=int, default=1001, help="Lower bound on Doc$ (consideration) to search for -- filters out nominal/non-arm's-length transfers server-side.")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds to sleep between page requests.")
    args = parser.parse_args()

    end_date = datetime.strptime(args.end_date, "%Y-%m-%d").date() if args.end_date else date.today()

    if args.start_date:
        start_date = datetime.strptime(args.start_date, "%Y-%m-%d").date()
    elif args.days is not None:
        start_date = end_date - timedelta(days=args.days)
    else:
        cutoff = gis_staleness_cutoff(args.shards_dir)
        if cutoff is not None:
            start_date = cutoff - timedelta(days=args.buffer_days)
            print(f"auto-detected GIS staleness cutoff {cutoff}; starting {args.buffer_days} day(s) before it", file=sys.stderr)
        else:
            fallback_days = 400
            start_date = end_date - timedelta(days=fallback_days)
            print(f"couldn't auto-detect GIS staleness ({args.shards_dir} missing?); "
                  f"falling back to {fallback_days} days back ({start_date})", file=sys.stderr)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    print(f"Fetching Needham deed-group records, {start_date} through {end_date}, Doc$ >= {args.min_consideration}...", file=sys.stderr)
    records = fetch_all(session, start_date, end_date, args.min_consideration, args.delay)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")

    print(f"Wrote {len(records)} record(s) to {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
