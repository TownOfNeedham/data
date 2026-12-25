#!/usr/bin/env python3
"""
Scans parcels/by-map-no/<map_no>.json (written by partition_parcel_details.py,
owner names already anonymized) and merges in
staging/needham_registry_sales.jsonl (written by fetch_registry_sales.py) to
produce parcels/sales/<year>.json -- one file per calendar year, every
qualifying individual home sale on record for it (address, date, price,
property type), plus parcels/sales/index.json, a small manifest of which
years exist and how many sales each has. Partitioned by year (same idea as
events/by-month/<YYYY-MM>.json) rather than one giant file, since the full
history runs from 1900 to the present -- fetched the same way map-parcels.js
fetches parcels/needham_parcels.geojson from this repo over
raw.githubusercontent.com, one year at a time instead of shipping the whole
~18,600-sale history to every visitor.

"Qualifying" sales are USE_CODE in RESIDENTIAL_USE_CODES (single/two/three-
family and condos) and Sale Price > NOMINAL_PRICE_FLOOR, which drops deed
transfers for $0/$1/etc. that are gifts, trusts, or other non-arm's-length
transfers rather than market sales. This is a blunt filter, not a true
arm's-length classifier -- unusual but genuine low-price sales would also be
dropped, and unusually-high non-market transfers would not be caught.

Three sources are merged, by freshness:

- staging/needham_registry_sales.jsonl (the Norfolk County Registry of
  Deeds' public search, which publishes a recorded document "within
  minutes") is current within a day or two, and is the highest-priority
  layer: see load_registry_sales() below. The Registry has no use code or
  parcel ID of its own -- each record is matched to a parcel by normalizing
  and comparing its street address against gis.SITE_ADDR (see
  normalize_address()), which is also how a residential/non-residential
  determination gets made for it. A registry record that doesn't match
  exactly one residential parcel (no match, ambiguous match, or a bare
  street name with no house number -- seen for brand-new-construction lots
  not yet assessed under a final address) is dropped rather than guessed
  at, and counts are logged so that's visible rather than silent.
  fetch_registry_sales.py only pulls back to shortly before the GIS
  staleness cutoff below (not all the way back), so it only ever covers a
  trailing window -- everything older comes from the other two sources.
- gis.LS_DATE/LS_PRICE (a single "most recent sale" field MassGIS
  republishes from the assessor CAMA system) backfills whatever the
  Registry pull doesn't cover, whenever it's newer than everything in that
  parcel's Sales array -- confirmed worth doing: it recovered 223
  residential parcels with a last-sale date after 2026-02-13 (the most
  recent being 2026-08-28) that assessor.sales.Sales had missed entirely.
- assessor.sales.Sales (scraped from the Tyler "MA Public Access" site by
  fetch_parcel_details.py) is the base layer -- the fullest history (back
  to 1900 in what's been scraped so far), but it lags badly for *recent*
  sales: a live re-fetch on 2026-12-25 still showed nothing past
  2026-02-13 for a parcel known to have sold since.

Dedup is by (normalized address, date): a registry-sourced sale suppresses
a Sales-array/GIS-backfill sale that shares its address and date (keeping
the registry's price, since it's the primary record), but a Sales-array/
GIS-backfill sale with no registry match at that address+date is kept --
the registry pull only ever covers a trailing window and the occasional
address-match miss, so treating it as wholesale-authoritative for its whole
date range would silently drop real sales it simply didn't match, rather
than genuinely doesn't know about.

Still worth rerunning all three fetch scripts periodically, in case the
Tyler site's Sales tables themselves eventually catch up.

No further anonymization is needed here: assessor Sale Price, Sale Date,
Site Address, and the Registry of Deeds' recorded consideration/address are
all public record on their own (see the Assessor's and Registry's own
public lookups), and these output files never carry owner/grantor/grantee
names -- only address, date, price, and property type.
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

RESIDENTIAL_USE_CODES = {
    "101": "Single Family",
    "102": "Condominium",
    "104": "Two-Family",
    "105": "Three-Family",
}

NOMINAL_PRICE_FLOOR = 1000

SALE_DATE_RE = re.compile(r"^(\d{2})-(\d{2})-(\d{4})$")

# Street-suffix spelling varies between the two address sources even for the
# same parcel (GIS SITE_ADDR is inconsistently abbreviated -- e.g. "RD" is
# far more common than "ROAD" in that data, but both appear -- while the
# Registry of Deeds spells suffixes out in full, e.g. "61 WARREN STREET" for
# a parcel whose SITE_ADDR is "61 WARREN ST"). normalize_address() maps the
# last word of an address through this table so both sides land on the same
# (abbreviated) spelling before comparison. Built from the suffixes actually
# observed in parcels/by-map-no's SITE_ADDR values.
STREET_SUFFIX_MAP = {
    "ROAD": "RD", "STREET": "ST", "AVENUE": "AVE", "CIRCLE": "CIR",
    "DRIVE": "DR", "LANE": "LN", "PARK": "PK", "TERRACE": "TERR",
    "PLACE": "PL", "COURT": "CT", "EXTENSION": "EXT", "SQUARE": "SQ",
    "HIGHWAY": "HWY", "BOULEVARD": "BLVD", "TRAIL": "TRL",
    "PARKWAY": "PKWY", "CROSSING": "XING",
}

ADDR_SUFFIX_RE = re.compile(r",\s*NEEDHAM(,\s*MA)?(\s+\d{5}(-\d{4})?)?\s*\Z")


def normalize_address(addr):
    """Canonicalizes a street address for cross-source matching: uppercase,
    collapsed whitespace, no trailing town/state/zip, and the last word
    mapped through STREET_SUFFIX_MAP so e.g. "61 WARREN STREET" and
    "61 WARREN ST" compare equal."""
    s = re.sub(r"\s+", " ", str(addr or "").strip().upper())
    s = ADDR_SUFFIX_RE.sub("", s).strip()
    if not s:
        return s
    words = s.split(" ")
    words[-1] = STREET_SUFFIX_MAP.get(words[-1], words[-1])
    return " ".join(words)


MUNICIPAL_GRANTEE_RE = re.compile(
    r"\b(TOWN OF|CITY OF|COMMONWEALTH|HOUSING AUTHORITY|WATER (RESOURCES )?AUTHORITY|CONSERVATION COMM)\b"
)


# The Tyler assessor system uses 01-01-1900 as a sentinel for "date
# unknown" rather than leaving the field blank -- confirmed by inspecting
# the entries themselves: their book/page numbers and dollar prices (e.g.
# $225,000-$629,000, on book numbers in the range recent 2000s-2020s sales
# use, not 1900-era ones) make clear these are modern sales whose real date
# didn't make it into this field, not genuine 1900 transactions. Treated as
# unparseable so they're dropped rather than badly misdating a real sale by
# 100+ years.
SENTINEL_SALE_DATE = date(1900, 1, 1)


def parse_sale_date(raw):
    """"Sale Date (D/M/Y)" -> datetime.date, or None if unparseable or the
    1900 sentinel (see SENTINEL_SALE_DATE)."""
    m = SALE_DATE_RE.match(raw or "")
    if not m:
        return None
    day, month, year = (int(g) for g in m.groups())
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    return None if d == SENTINEL_SALE_DATE else d


def parse_sale_price(raw):
    digits = re.sub(r"[^0-9]", "", raw or "")
    return int(digits) if digits else None


def parse_gis_ls_date(raw):
    """GIS LS_DATE is YYYYMMDD (e.g. 20260828), unlike the D-M-Y assessor format."""
    raw = str(raw or "")
    if len(raw) != 8 or not raw.isdigit():
        return None
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None


def build_address_index(shards_dir):
    """normalize_address(SITE_ADDR) -> (use_code, site_addr), residential
    parcels only, skipping any normalized address shared by more than one
    parcel (a handful of addresses -- mostly unaddressed/shared lots -- map
    to several MAP_PAR_IDs town-wide; safer to drop them than guess)."""
    index = {}
    ambiguous = set()
    for shard_path in sorted(shards_dir.glob("*.json")):
        shard = json.loads(shard_path.read_text())
        for parcel_id, rec in shard.items():
            gis = rec.get("gis") or {}
            use_code = gis.get("USE_CODE")
            if use_code not in RESIDENTIAL_USE_CODES:
                continue
            site_addr = gis.get("SITE_ADDR")
            if not site_addr:
                continue
            key = normalize_address(site_addr)
            if not key:
                continue
            if key in index and index[key][1] != site_addr:
                ambiguous.add(key)
                continue
            index[key] = (use_code, site_addr)
    for key in ambiguous:
        index.pop(key, None)
    return index


def load_registry_sales(registry_path, address_index):
    """Loads fetch_registry_sales.py's output, matches each qualifying
    record to a residential parcel via address_index, and returns
    (sales, skip_keys): sales is the usual (date, price, use_code,
    site_addr) tuple list; skip_keys is {(normalized_addr, date)} for every
    successfully matched sale, so the Sales-array/GIS-backfill loop below
    can avoid double-counting the same closing from an older source."""
    if not registry_path.exists():
        return [], set()

    sales = []
    skip_keys = set()
    unmatched = wrong_type = municipal = nominal = 0

    with open(registry_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)

            if rec.get("doc_type") not in ("DEED", "UDEED"):
                wrong_type += 1
                continue

            price = rec.get("consideration")
            if not isinstance(price, (int, float)) or price <= NOMINAL_PRICE_FLOOR:
                nominal += 1
                continue

            if any(MUNICIPAL_GRANTEE_RE.search(g.upper()) for g in rec.get("grantees") or []):
                municipal += 1
                continue

            addr = rec.get("addr")
            # A bare street name with no house number (seen for brand-new
            # subdivision lots not yet assessed under a final address) can't
            # match a single parcel in address_index -- skip rather than guess.
            if not addr or not addr[:1].isdigit():
                unmatched += 1
                continue

            key = normalize_address(addr)
            match = address_index.get(key)
            if match is None:
                # Multi-unit buildings are sometimes recorded under a
                # street-number range (e.g. "447-449 HILLSIDE AVENUE") where
                # GIS only lists the lower number's parcel as the
                # standalone address -- retry with just that number before
                # giving up.
                range_m = re.match(r"^(\d+)-\d+ (.*)$", key)
                if range_m:
                    match = address_index.get(f"{range_m.group(1)} {range_m.group(2)}")
            if match is None:
                unmatched += 1
                continue

            use_code, site_addr = match
            d = date.fromisoformat(rec["recorded_date"])
            sales.append((d, int(price), use_code, site_addr))
            # Use the matched parcel's own address for the dedup key, not
            # the registry's (possibly range-form) one, so this lines up
            # with the addr_key iter_qualifying_sales computes from the
            # same parcel's SITE_ADDR.
            skip_keys.add((normalize_address(site_addr), d))

    print(
        f"registry: {len(sales)} matched, {unmatched} unmatched address, "
        f"{wrong_type} non-sale doc type, {municipal} municipal grantee, "
        f"{nominal} below price floor",
        file=sys.stderr,
    )
    return sales, skip_keys


def iter_qualifying_sales(shards_dir, skip_keys=frozenset()):
    """Yields (date, price, use_code, site_addr) for every qualifying sale
    not already covered by a registry-sourced sale at the same normalized
    address and date (see load_registry_sales)."""
    for shard_path in sorted(shards_dir.glob("*.json")):
        shard = json.loads(shard_path.read_text())
        for parcel_id, rec in shard.items():
            gis = rec.get("gis") or {}
            use_code = gis.get("USE_CODE")
            if use_code not in RESIDENTIAL_USE_CODES:
                continue
            site_addr = gis.get("SITE_ADDR")
            addr_key = normalize_address(site_addr) if site_addr else None
            assessor = rec.get("assessor")
            sales = (assessor.get("sales") or {}).get("Sales") or [] if assessor else []

            latest_from_history = None
            for sale in sales:
                d = parse_sale_date(sale.get("Sale Date (D/M/Y)"))
                price = parse_sale_price(sale.get("Sale Price"))
                if d is None or price is None or price <= NOMINAL_PRICE_FLOOR:
                    continue
                if latest_from_history is None or d > latest_from_history:
                    latest_from_history = d
                if (addr_key, d) in skip_keys:
                    continue
                yield d, price, use_code, site_addr

            # See module docstring: gis.LS_DATE/LS_PRICE tracks a different,
            # fresher pipeline than the scraped Sales array, so a newer
            # LS_DATE means a real sale the Sales array hasn't caught up to.
            ls_date = parse_gis_ls_date(gis.get("LS_DATE"))
            ls_price = gis.get("LS_PRICE")
            if (
                ls_date is not None
                and isinstance(ls_price, (int, float))
                and ls_price > NOMINAL_PRICE_FLOOR
                and (latest_from_history is None or ls_date > latest_from_history)
                and (addr_key, ls_date) not in skip_keys
            ):
                yield ls_date, int(ls_price), use_code, site_addr


def partition_by_year(sales):
    """{year: [sale dict, ...]}, each year's list sorted most-recent-first."""
    by_year = defaultdict(list)
    for d, price, use_code, addr in sales:
        by_year[d.year].append((d, price, use_code, addr))

    partitioned = {}
    for year, year_sales in by_year.items():
        year_sales.sort(key=lambda s: s[0], reverse=True)
        partitioned[year] = [
            {
                "date": d.isoformat(),
                "price": price,
                "property_type": RESIDENTIAL_USE_CODES[use_code],
                "address": addr,
            }
            for d, price, use_code, addr in year_sales
        ]
    return partitioned


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shards-dir", default="parcels/by-map-no")
    parser.add_argument("--registry-sales-file", default="staging/needham_registry_sales.jsonl", help="Output of fetch_registry_sales.py; skipped (with a warning) if missing.")
    parser.add_argument("--out-dir", default="parcels/sales")
    args = parser.parse_args()

    shards_dir = Path(args.shards_dir)
    registry_path = Path(args.registry_sales_file)
    if not registry_path.exists():
        print(f"warning: {registry_path} not found -- skipping Registry of Deeds layer "
              f"(run fetch_registry_sales.py first for current data)", file=sys.stderr)

    address_index = build_address_index(shards_dir)
    registry_sales, skip_keys = load_registry_sales(registry_path, address_index)
    sales = registry_sales + list(iter_qualifying_sales(shards_dir, skip_keys))
    if not sales:
        print("no qualifying sales found", file=sys.stderr)
        sys.exit(1)

    by_year = partition_by_year(sales)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Remove any previously-written <year>.json this run didn't regenerate
    # (e.g. a year that lost its only sale to a filtering change, like the
    # 1900-sentinel fix below once did) -- otherwise a stale file lingers
    # and the index/file set drift out of sync.
    current_year_files = {f"{year}.json" for year in by_year}
    for existing in out_dir.glob("*.json"):
        if existing.name != "index.json" and existing.name not in current_year_files:
            existing.unlink()

    for year, year_sales in by_year.items():
        with open(out_dir / f"{year}.json", "w") as f:
            json.dump(year_sales, f, indent=2)
            f.write("\n")

    index = {
        "years": [
            {"year": year, "count": len(by_year[year])}
            for year in sorted(by_year, reverse=True)
        ],
    }
    with open(out_dir / "index.json", "w") as f:
        json.dump(index, f, indent=2)
        f.write("\n")

    years_sorted = sorted(by_year)
    print(f"Wrote {len(by_year)} year file(s) + index.json to {out_dir} "
          f"({len(sales)} qualifying sales total, {years_sorted[0]}-{years_sorted[-1]})",
          file=sys.stderr)


if __name__ == "__main__":
    main()
