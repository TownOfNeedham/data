#!/usr/bin/env python3
"""
Fetch per-parcel assessor detail (Profile, Sales, Owner History, Land,
Residential, Commercial, OBY-Detached Structures, Permits, Values) from the
Massachusetts public access assessor database, for every parcel in
staging/needham_parcels.geojson, and write one JSON object per parcel to a
JSONL file.

Source: https://mapublicaccess.tylerhost.net/search/commonsearch.aspx?mode=parid
(a Tyler Technologies "MA Public Access" instance; Needham's assessor data
happens to live on this shared-hosting domain under its own session once you
search a Needham parcel ID — there's no separate per-town subdomain).

We deliberately ignore these sidebar sections, which are images/maps rather
than structured data: Entrances, Map, Sketch, Photos, Pictometry.

How a parcel lookup works (reverse-engineered from the site, not an
intentional public API):
  1. GET the search page once per session to obtain a valid ASP.NET
     __VIEWSTATE/__EVENTVALIDATION pair tied to that response.
  2. POST the same hidden fields plus inpParid=<MAP_PAR_ID> to
     search/CommonSearch.aspx?mode=PARID. This redirects to
     Datalets/Datalet.aspx?sIndex=N&idx=1 — sIndex increments with each
     search *in the same session*, so the viewstate from step 1 can be
     reused for every subsequent parcel without re-fetching it (confirmed:
     re-POSTing with a stale viewstate after a FRESH GET works fine and
     increments sIndex each time; this cuts the request count roughly in
     half versus re-fetching the search page per parcel).
  3. Each sidebar section is its own GET to
     datalets/datalet.aspx?mode=<MODE>&sIndex=<n>&idx=1&LMparent=20, where
     <MODE> is a fixed string per section (see SECTION_MODES below).
  4. Each section's actual data lives in a <table id="..."> whose id is the
     section's human-readable title (e.g. id="Owner History"), with two
     possible row shapes:
       - "fields": rows of <td class="DataletSideHeading">label</td>
         <td class="DataletData">value</td> pairs (e.g. Property Information).
       - "table": one <td class="DataletTopHeading"> header row followed by
         one <td class="DataletData"> row per record (e.g. Sales, Land).
     Boilerplate tables (record navigator, print/export widgets) always have
     id="Table1"/"Table2" and are skipped.
  5. A handful of sections (confirmed: Owner History) don't list every
     record in one table — they page through one record ("card") at a time
     via a "next page" arrow, with a "N of TOTAL" counter. We follow that
     arrow until it disappears, merging each page's single-record dict into
     a list, so e.g. 25 historical owners come back as a 25-element list
     instead of just the current one.

This is a slow crawl against a government-hosted, publicly-funded system —
be polite. Defaults are deliberately conservative (--workers 4, each with
its own session, each pacing itself with --delay between its own parcels);
raise --delay or lower --workers if you see errors, and consider running in
smaller batches with --limit rather than all ~10,900 parcels (per PROP_ID,
so condo units count separately) in one sitting.

The server occasionally redirects a request to its rate-limit page
(datalets/OverLimit.aspx); a fresh session clears this immediately, so each
worker thread detects it and reinitializes its own session rather than
giving up. A parcel that still fails after that (or for any other reason)
is logged and left out of --out, so it's picked up automatically as "to
go" on the next run rather than being retried forever in this one.
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = "https://mapublicaccess.tylerhost.net"
SEARCH_PAGE_URL = f"{BASE}/search/commonsearch.aspx?mode=parid"
SEARCH_POST_URL = f"{BASE}/search/CommonSearch.aspx?mode=PARID"
DATALET_URL = f"{BASE}/datalets/datalet.aspx"

# friendly key -> Tyler "mode" query param, in sidebar order.
SECTION_MODES = {
    "profile": "profileall",
    "sales": "sales",
    "owner_history": "ownersall",
    "land": "land",
    "residential": "residential",
    "commercial": "commercial",
    "oby": "oby",
    "permits": "permits",
    "values": "valuesall",
}

# Sidebar sections that exist but we intentionally don't fetch: these are
# images/map viewers, not structured data.
IGNORED_SIDEBAR_SECTIONS = ["Entrances", "Map", "Sketch", "Photos", "Pictometry"]

BOILERPLATE_TABLE_ID_RE = re.compile(r"^Table\d+$")
PAGE_COUNTER_RE = re.compile(r"\b(\d+)\s+of\s+(\d+)\b")
MAX_PAGES_PER_SECTION = 200  # safety cap against a runaway pagination loop
USER_AGENT = "Mozilla/5.0 (compatible; townofneedham-parcel-fetch/1.0)"


class OverLimitError(Exception):
    """Raised when the server redirects a request to its rate-limit page
    (datalets/OverLimit.aspx) instead of serving the page we asked for.
    A brand-new session (fresh GET of the search page, new viewstate/
    cookies) clears this immediately, so the fix is to reinitialize and
    redo the current parcel from scratch — retrying with the same stale
    session just gets OverLimit.aspx again every time."""


def check_overlimit(response):
    if "overlimit" in response.url.lower():
        raise OverLimitError(f"server redirected to rate-limit page: {response.url}")


def init_session():
    """One GET of the search page per run of the script (not per parcel) —
    its hidden ASP.NET fields can be reused across many subsequent parcel
    searches in the same session; the server tracks each search by
    incrementing sIndex rather than invalidating the viewstate."""
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    r = s.get(SEARCH_PAGE_URL, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form", {"name": "frmMain"})
    fields = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
    return s, fields


def search_parcel(session, search_fields, parid):
    """Returns (sIndex, idx) on a match, or None if the parcel ID wasn't found."""
    fields = dict(search_fields)
    fields["inpParid"] = parid
    fields["hdAction"] = "Search"
    fields["mode"] = "PARID"
    r = session.post(SEARCH_POST_URL, data=fields, timeout=30)
    check_overlimit(r)
    r.raise_for_status()
    parsed = urlparse(r.url)
    if "Datalet.aspx" not in parsed.path:
        return None  # stayed on the search page -> no match
    qs = parse_qs(parsed.query)
    sindex = qs.get("sIndex", [None])[0]
    idx = qs.get("idx", [None])[0]
    if sindex is None or idx is None:
        return None
    return sindex, idx


def find_next_page_url(soup, current_url):
    link = soup.find("a", class_="NavArrows", title=re.compile("next page", re.I))
    if link is None or not link.get("href"):
        return None
    return urljoin(current_url, link["href"])


def parse_datalet_tables(soup):
    """Extracts every non-boilerplate <table id="..."> on a Datalet page,
    keyed by that id (which is always the section's human-readable title),
    auto-detecting whether it's a "fields" (label/value) or "table"
    (header + one row per record) layout."""
    sections = {}
    for table in soup.find_all("table", id=True):
        tid = table.get("id")
        if BOILERPLATE_TABLE_ID_RE.match(tid):
            continue
        rows = table.find_all("tr", recursive=False)
        if not rows:
            continue

        header_cells = rows[0].find_all("td", class_="DataletTopHeading", recursive=False)
        if header_cells:
            headers = [c.get_text(strip=True) for c in header_cells]
            records = []
            for row in rows[1:]:
                data_cells = row.find_all("td", class_="DataletData", recursive=False)
                if not data_cells:
                    continue
                values = [c.get_text(strip=True) for c in data_cells]
                if not any(values):
                    continue
                records.append(dict(zip(headers, values)))
            if records:
                sections[tid] = records
            continue

        fields = {}
        for row in rows:
            cells = row.find_all("td", recursive=False)
            if len(cells) < 2:
                continue
            label_cell, value_cell = cells[0], cells[1]
            if "DataletSideHeading" not in (label_cell.get("class") or []):
                continue
            label = label_cell.get_text(strip=True).rstrip(":")
            if not label:
                continue
            fields[label] = value_cell.get_text(strip=True)
        if fields:
            sections[tid] = fields
    return sections


def merge_section_pages(page_dicts):
    """Merges parse_datalet_tables() output across however many pages a
    section took (almost always 1). A key seen on only one page keeps its
    original shape; a key seen on multiple pages (e.g. Owner History's
    one-record-per-card layout) becomes a list — one entry per page for a
    "fields" table, or a flattened, concatenated list for a "table" one."""
    by_key = {}
    for page in page_dicts:
        for key, value in page.items():
            by_key.setdefault(key, []).append(value)

    merged = {}
    for key, values in by_key.items():
        if len(values) == 1:
            merged[key] = values[0]
        elif isinstance(values[0], dict):
            merged[key] = values
        else:
            flat = []
            for v in values:
                flat.extend(v)
            merged[key] = flat
    return merged


def fetch_section(session, sindex, idx, mode):
    params = {"mode": mode, "sIndex": sindex, "idx": idx, "LMparent": 20}
    r = session.get(DATALET_URL, params=params, timeout=30)
    check_overlimit(r)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    pages = [parse_datalet_tables(soup)]
    current_url = r.url
    seen_urls = {current_url}
    counter_match = PAGE_COUNTER_RE.search(soup.get_text())
    total_pages = int(counter_match.group(2)) if counter_match else 1

    while len(pages) < total_pages and len(pages) < MAX_PAGES_PER_SECTION:
        next_url = find_next_page_url(soup, current_url)
        if not next_url or next_url in seen_urls:
            break
        r = session.get(next_url, timeout=30)
        check_overlimit(r)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        current_url = r.url
        seen_urls.add(current_url)
        pages.append(parse_datalet_tables(soup))

    return merge_section_pages(pages)


def fetch_with_retry(fn, *args, retries=4, **kwargs):
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except (requests.exceptions.RequestException,) as e:
            if attempt == retries - 1:
                raise
            wait = 3 + attempt * 4
            print(f"    retry {attempt + 1}/{retries} after error: {e} (sleeping {wait}s)", file=sys.stderr)
            time.sleep(wait)


_thread_local = threading.local()


def get_thread_ctx():
    """Each worker thread gets its own {"session": ..., "fields": ...},
    created lazily on that thread's first call and reused for every parcel
    it subsequently handles (same one-GET-of-the-search-page-per-session
    optimization as before, just scoped per thread instead of globally)."""
    if not hasattr(_thread_local, "ctx"):
        session, fields = init_session()
        _thread_local.ctx = {"session": session, "fields": fields}
    return _thread_local.ctx


def fetch_parcel(parid, retries=4):
    """Runs entirely against the calling thread's own session (via
    get_thread_ctx()), so concurrent calls from a ThreadPoolExecutor never
    share a session. On OverLimitError (hit mid-parcel, possibly after some
    sections already succeeded) this swaps in a freshly initialized
    session/fields pair for the thread and redoes the parcel from scratch —
    old sIndex/idx values are tied to the session that produced them and
    don't carry over."""
    ctx = get_thread_ctx()
    for attempt in range(retries):
        try:
            result = fetch_with_retry(search_parcel, ctx["session"], ctx["fields"], parid)
            if result is None:
                return {"parcel_id": parid, "error": "not found", "fetched_at": now_iso()}

            sindex, idx = result
            record = {"parcel_id": parid, "fetched_at": now_iso()}
            for key, mode in SECTION_MODES.items():
                record[key] = fetch_with_retry(fetch_section, ctx["session"], sindex, idx, mode)
            return record
        except OverLimitError as e:
            if attempt == retries - 1:
                raise
            wait = 5 + attempt * 5
            name = threading.current_thread().name
            print(f"    [{name}] hit rate limit, refreshing session and retrying parcel "
                  f"({attempt + 1}/{retries}) after {wait}s: {e}", file=sys.stderr)
            time.sleep(wait)
            ctx["session"], ctx["fields"] = init_session()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_parcel_ids(geojson_path):
    """Derives each feature's search ID from PROP_ID (e.g.
    "199/014.0-0054-0015.0" -> "1990140005400150") rather than using
    MAP_PAR_ID directly. MAP_PAR_ID zeroes out the unit suffix, so every
    unit in a condo building shares the same MAP_PAR_ID and searching that
    truncated ID returns only the condo association's common-land record,
    not any individual unit. PROP_ID keeps the unit suffix, and the
    assessor site's PARID search accepts the digits-only form directly; for
    non-condo parcels this is identical to MAP_PAR_ID, so only condo units
    are affected."""
    with open(geojson_path) as f:
        data = json.load(f)
    ids = []
    seen = set()
    for feature in data["features"]:
        prop_id = feature["properties"].get("PROP_ID")
        if not prop_id:
            continue
        parid = re.sub(r"\D", "", prop_id)
        if parid and parid not in seen:
            seen.add(parid)
            ids.append(parid)
    return ids


def load_existing_records(out_path):
    """Loads out_path's JSONL into an ordered {parcel_id: record} dict, so a
    re-fetch of a parcel already in the file can replace its line in place
    (keeping its original position) instead of appending a duplicate."""
    records = {}
    if not Path(out_path).exists():
        return records
    with open(out_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                records[rec["parcel_id"]] = rec
            except (json.JSONDecodeError, KeyError):
                continue
    return records


def write_records(out_path, records):
    """Rewrites out_path from scratch with one JSON line per record, in
    `records` dict order. Writes to a temp file and renames over the
    original so a crash mid-write can't corrupt/truncate existing data."""
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w") as f:
        for rec in records.values():
            f.write(json.dumps(rec) + "\n")
    os.replace(tmp_path, out_path)


class HelpFormatter(argparse.RawDescriptionHelpFormatter, argparse.ArgumentDefaultsHelpFormatter):
    """Preserves the module docstring's formatting (RawDescription) while
    also appending each argument's default to its --help text
    (ArgumentDefaults) -- neither formatter alone does both."""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=HelpFormatter)
    parser.add_argument("--parcels-file", default="staging/needham_parcels.geojson", help="GeoJSON file to read parcel features from.")
    parser.add_argument("--out", default="staging/needham_parcel_details.jsonl", help="JSONL file to read/write fetched parcel records.")
    parser.add_argument("--limit", type=int, default=None, help="Fetch at most N parcels this run.")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds each worker sleeps between the parcels it handles.")
    parser.add_argument("--workers", type=int, default=4, help="Number of concurrent sessions/threads to fetch with.")
    parser.add_argument("--parcel-id", default=None, help="Fetch only these MAP_PAR_IDs (comma-separated) instead of every parcel in --parcels-file.")
    parser.add_argument("--refetch-all", action="store_true", help="Re-fetch every parcel in --parcels-file even if already present in --out.")
    args = parser.parse_args()

    records = load_existing_records(args.out)

    if args.parcel_id:
        # Explicitly-named parcels are always (re-)fetched, even if already
        # in --out — this is how you refresh/replace specific entries.
        todo = [p.strip() for p in args.parcel_id.split(",") if p.strip()]
    else:
        parcel_ids = load_parcel_ids(args.parcels_file)
        todo = parcel_ids if args.refetch_all else [p for p in parcel_ids if p not in records]
        if args.limit:
            todo = todo[: args.limit]

    print(f"{len(records)} already in {args.out}, {len(todo)} to go this run "
          f"with {args.workers} worker(s)", file=sys.stderr)

    def fetch_one(parid):
        record = fetch_parcel(parid)
        time.sleep(args.delay)
        return record

    failed_ids = []
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        # Submitting every id up front, rather than pre-splitting todo into
        # one chunk per worker, lets the pool's shared internal queue hand
        # each idle thread whatever's next -- so a thread that lands a run
        # of slow parcels (e.g. ones with long Owner History pagination)
        # doesn't leave other threads idle waiting on a fixed chunk.
        futures = {pool.submit(fetch_one, parid): parid for parid in todo}
        for future in as_completed(futures):
            parid = futures[future]
            done += 1
            try:
                record = future.result()
            except Exception as e:
                # Not persisted -- leaving it out of `records` means the
                # next run's default (skip-already-fetched) todo list picks
                # it back up automatically.
                failed_ids.append(parid)
                print(f"[{done}/{len(todo)}] {parid} -> FAILED, will retry next run: {e}", file=sys.stderr)
                continue
            records[parid] = record
            write_records(args.out, records)
            print(f"[{done}/{len(todo)}] {parid} -> {record.get('error', 'ok')}", file=sys.stderr)

    if failed_ids:
        print(f"{len(failed_ids)} parcel(s) failed this run and were not written: {failed_ids}", file=sys.stderr)


if __name__ == "__main__":
    main()
