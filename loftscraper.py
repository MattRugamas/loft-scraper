#!/usr/bin/env python3
"""Scrape rental loft listings from multiple sources.

Primary source is theloftcompanyla.com. Its marketing site is a Squarespace
shell; the actual listings live on its IDX Broker subdomain
(idx.theloftcompanyla.com), whose /idx/results/listings endpoint returns fully
server-rendered HTML for query parameters -- no headless browser needed.

Secondary source is Craigslist (losangeles.craigslist.org), reached via its
JSON search API plus per-post HTML enrichment. It surfaces by-owner lofts that
never hit the MLS. Other big portals (Zillow, Apartments.com) are intentionally
not scraped -- they sit behind aggressive bot protection.

Default search: active rentals at or under $4,000/mo, 1-2 bedrooms (open/loft
layouts with unspecified bedrooms kept too), across a set of artsy/loft-heavy
neighborhoods (Arts District, Pasadena, Silver Lake / Echo Park, Highland Park)
and nearby cities (Claremont, Montclair). Listings advertising rent
concessions (a temporary promo rate that later jumps) are flagged.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://idx.theloftcompanyla.com/idx/results/listings"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Residential Lease (rentals). pt=3 is Commercial Lease; pt=11 is what we want.
PROPERTY_TYPE_LEASE = 11
PER_PAGE = 100  # IDX caps page size at 100.
CRAWL_DELAY = 5  # robots.txt requests a 5s crawl-delay; be a good citizen.

# Craigslist secondary source.
CL_REGION = "losangeles"
CL_SAPI = "https://sapi.craigslist.org/web/v8/postings/search/full"
CL_MAX_PER_AREA = 18     # cap detail-page enrichment fetches per area
CL_DELAY = 0.6           # polite delay between CL post-page fetches (seconds)

SOURCES = ["loftcompany-idx", "craigslist"]

# Canonical residential-loft streets of the Arts District. Used to distinguish
# genuine Arts District listings from Downtown LA proper (Historic Core, Fashion
# District, etc.), which share zip codes with the Arts District but are NOT it.
# None of these collide with DTLA-proper streets (5th, Broadway, Spring, Olive,
# Hill, Main, Grand, 7th, 8th, Los Angeles), so matching on them is precise.
ARTS_DISTRICT_STREETS = {
    "santa fe", "mateo", "molino", "traction", "hewitt", "industrial", "mill",
    "palmetto", "colyton", "garey", "willow", "seaton", "rose", "vignes",
    "violet", "bay", "merrick", "imperial", "jesse", "mesquit", "banning",
    "center", "lawrence", "decatur", "anderson", "myers", "sacramento",
    "hunter", "ceres", "stanford", "joboco", "kohler",
}

# Street-name suffixes to strip before matching against ARTS_DISTRICT_STREETS.
STREET_SUFFIXES = {
    "street", "st", "avenue", "ave", "place", "pl", "road", "rd", "boulevard",
    "blvd", "drive", "dr", "way", "court", "ct", "lane", "ln", "terrace",
    "walk", "n", "s", "e", "w", "north", "south", "east", "west",
}

# Location is filtered by zip because IDX's city-name filter is non-functional.
# But a zip is coarser than a neighborhood: the Arts District shares zips with
# DTLA proper. So each area lists the zips to query, the `core_zips` that lie
# entirely within the area (accept everything), and an optional `streets`
# allowlist used to keep only in-area listings from the remaining (shared) zips.
#   - 90021 is wholly Arts District.
#   - 90013 is mostly Historic Core; only its Arts District streets count.
#   - 90014 is entirely DTLA proper and is intentionally excluded.
# Each area also carries Craigslist hints: `cl_postal` (a representative zip)
# and `cl_radius` (search radius in miles) used to geo-bound the CL search.
AREAS: Dict[str, dict] = {
    "arts-district": {
        "zips": ["90021", "90013"],
        "core_zips": {"90021"},
        "streets": ARTS_DISTRICT_STREETS,
        # The Arts District is wall-to-wall converted lofts and we already match
        # on named loft-building streets, so don't require the literal word
        # "loft" (results-page descriptions are truncated and often omit it).
        "require_loft_keyword": False,
        "cl_postal": "90021", "cl_radius": 0.8, "cl_sub": {"lac"},
        # Craigslist hides exact addresses, so a tight radius still bleeds into
        # neighboring DTLA. Drop posts whose CL neighborhood names a clearly
        # different sub-area (Little Tokyo borders the Arts District -> kept).
        "cl_deny": {"pershing", "fashion district", "historic core",
                    "financial district", "jewelry", "south park", "westlake",
                    "macarthur", "koreatown", "skid row", "chinatown"},
    },
    "pasadena": {
        "zips": ["91101", "91103", "91104", "91105", "91106", "91107"],
        "core_zips": {"91101", "91103", "91104", "91105", "91106", "91107"},
        "streets": None,
        # Pasadena is not a loft neighborhood, so require the word "loft" to
        # screen out ordinary apartments.
        "require_loft_keyword": True,
        "cl_postal": "91103", "cl_radius": 2.5, "cl_sub": {"sgv"},
    },
    # Hip eastside neighborhoods. Silver Lake and Echo Park share zip 90026 with
    # no clean split, so they're combined. Not pure loft districts, so require
    # the loft keyword to keep only actual lofts/live-work conversions.
    "silverlake-echopark": {
        "zips": ["90026", "90039"],
        "core_zips": {"90026", "90039"},
        "streets": None,
        "require_loft_keyword": True,
        "cl_postal": "90026", "cl_radius": 1.4, "cl_sub": {"lac"},
        # 90026 borders Westlake/DTLA/Hollywood; drop clearly-other hoods.
        "cl_deny": {"westlake", "hollywood", "downtown", "dtla",
                    "historic core", "koreatown", "chinatown", "arts district",
                    "macarthur", "west adams", "mid city", "mid-city",
                    "pico", "boyle", "melrose", "normandie", "virgil",
                    "western", "vermont"},
    },
    "highland-park": {
        "zips": ["90042"],
        "core_zips": {"90042"},
        "streets": None,
        "require_loft_keyword": True,
        "cl_postal": "90042", "cl_radius": 1.6, "cl_sub": {"lac"},
    },
    # Nearby inland cities (whole-city by zip). Few true lofts, so keyword-gated.
    "claremont": {
        "zips": ["91711"],
        "core_zips": {"91711"},
        "streets": None,
        "require_loft_keyword": True,
        "cl_postal": "91711", "cl_radius": 2.5, "cl_sub": {"sgv"},
    },
    "montclair": {
        "zips": ["91763"],
        "core_zips": {"91763"},
        "streets": None,
        "require_loft_keyword": True,
        "cl_postal": "91763", "cl_radius": 2.5, "cl_sub": {"sgv"},
    },
}

# Maps IDX-field-* class suffixes to friendly field names we care about.
FIELD_CLASS_MAP = {
    "rntLsePrice": "price_raw",
    "propStatus": "status",
    "bedrooms": "beds",
    "totalBaths": "baths",
    "fullBaths": "full_baths",
    "sqFt": "sqft_raw",
    "acres": "acres",
    "listingID": "listing_id",
}


@dataclass
class Listing:
    area: str = ""
    source: str = "loftcompany-idx"  # or "craigslist"
    address: str = ""
    street: str = ""
    city: str = ""
    state: str = ""
    zip: str = ""
    neighborhood: str = ""  # mainly from Craigslist (e.g. "ARTS DISTRICT")
    price: Optional[int] = None
    price_raw: str = ""
    beds: str = ""
    baths: str = ""
    sqft: Optional[int] = None
    sqft_raw: str = ""
    status: str = ""
    listing_id: str = ""
    market: str = ""
    url: str = ""
    description: str = ""
    is_loft: bool = False
    is_new: bool = False          # appeared since the previous scrape
    has_concession: bool = False  # advertised rent is a temporary promo rate
    concession_note: str = ""     # short excerpt explaining the concession


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _to_int(text: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


# Phrases that signal the advertised price is a limited-time concession/promo
# (a "net effective" rate) that reverts to a higher rent. Ordered roughly by
# specificity; the first match supplies the human-readable note.
CONCESSION_PATTERNS = [
    r"\bnet[\s-]*effective\b",
    r"\b\d+\s*(?:weeks?|months?)\s+free\b",
    r"\b(?:one|two|three|1|2|3)\s+months?\s+free\b",
    r"\bfree\s+(?:rent|month|months|weeks?)\b",
    r"\bmove[\s-]*in\s+special\b",
    r"\b(?:rent|lease|leasing|holiday)\s+special\b",
    r"\bconcessions?\b",
    r"\b(?:limited[\s-]*time|for a limited time)\b",
    r"\bpromotional?\b|\bpromo\b",
    r"\b(?:gross|effective|asking|street|regular)\s+rent\b",
    r"\bspecial\s+pricing\b",
]
_CONCESSION_RE = re.compile("|".join(CONCESSION_PATTERNS), re.IGNORECASE)
# Try to surface the "real" rent the price reverts to.
_REVERT_RE = re.compile(
    r"(?:gross|regular|street|actual|gross\s+rent|then|reverts?\s+to|after"
    r"(?:\s+(?:the\s+)?(?:promo|special|concession|first\s+\w+))?)\D{0,12}"
    r"\$\s?([\d,]{3,6})", re.IGNORECASE)


def detect_concession(text: str):
    """Return (has_concession, note). The note is a short excerpt around the
    first concession phrase, plus any detectable reverted/'real' rent."""
    if not text:
        return False, ""
    m = _CONCESSION_RE.search(text)
    if not m:
        return False, ""
    start = max(0, m.start() - 45)
    end = min(len(text), m.end() + 60)
    excerpt = _clean(text[start:end])
    if start > 0:
        excerpt = "…" + excerpt
    if end < len(text):
        excerpt = excerpt + "…"
    revert = _REVERT_RE.search(text)
    if revert:
        excerpt += f"  (reverts to ~${revert.group(1)})"
    return True, excerpt[:160]


def bedroom_ok(beds: str) -> bool:
    """Keep 1 or 2 bedrooms, plus open/unspecified-bedroom lofts (blank or 0);
    exclude 3+."""
    b = (beds or "").strip()
    if b in ("", "0"):
        return True  # open / studio loft layout
    return b in ("1", "2")


def listing_key(item: "Listing") -> str:
    """Stable identity for dedup and new-listing detection."""
    return f"{item.source}|{item.listing_id or item.url}"


def mark_new(fresh: List["Listing"], previous: List["Listing"]) -> None:
    """Flag listings in `fresh` that were absent from `previous`. No-op (all
    False) when there is no previous data, to avoid an all-new first run."""
    prev_keys = {listing_key(it) for it in previous}
    for it in fresh:
        it.is_new = bool(prev_keys) and listing_key(it) not in prev_keys


def street_token(street: str) -> str:
    """Normalize an address street name to its core token(s) for matching,
    e.g. 'S Santa Fe Avenue' -> 'santa fe', 'Mateo Street' -> 'mateo'."""
    parts = [p for p in re.split(r"\s+", street.lower().strip())
             if p and p not in STREET_SUFFIXES]
    return " ".join(parts)


def in_area(item: "Listing", cfg: dict) -> bool:
    """Whether a listing genuinely belongs to the area (not just its zip)."""
    if item.zip in cfg["core_zips"]:
        return True
    streets = cfg.get("streets")
    if streets and street_token(item.street) in streets:
        return True
    return False


def build_params(zips: List[str], max_price: int, start: int) -> List[tuple]:
    """IDX uses repeated array params (zipcode[], a_propStatus[]), so we build
    a list of tuples rather than a dict."""
    params: List[tuple] = [
        ("pt", PROPERTY_TYPE_LEASE),
        ("a_propStatus[]", "Active"),
        ("hp", max_price),
        ("srt", "pra"),  # cheapest first
        ("per", PER_PAGE),
        ("start", start),
    ]
    params += [("zipcode[]", z) for z in zips]
    return params


def parse_listings(html: str) -> List[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    listings: List[Listing] = []

    for cell in soup.select("div.IDX-resultsCell"):
        item = Listing()

        # Address pieces.
        def sel(cls: str) -> str:
            el = cell.select_one(f"span.{cls}")
            return _clean(el.get_text()) if el else ""

        number = sel("IDX-resultsAddressNumber")
        name = sel("IDX-resultsAddressName")
        unit = sel("IDX-resultsAddressUnitNumber")
        item.address = _clean(" ".join(p for p in [number, name, unit] if p))
        item.street = name
        item.city = sel("IDX-resultsAddressCity")
        item.state = sel("IDX-resultsAddressStateAbrv")
        item.zip = sel("IDX-resultsAddressZip")

        # Label/value fields (price, beds, baths, sqft, status, listing id...).
        for fld in cell.select('div[class*="IDX-field-"]'):
            classes = fld.get("class", [])
            suffix = next(
                (c.split("IDX-field-", 1)[1] for c in classes
                 if c.startswith("IDX-field-")),
                None,
            )
            key = FIELD_CLASS_MAP.get(suffix)
            if not key:
                continue
            value_el = fld.select_one("span.IDX-text, span.IDX-resultsText")
            if value_el is not None:
                setattr(item, key, _clean(value_el.get_text()))

        item.price = _to_int(item.price_raw)
        item.sqft = _to_int(item.sqft_raw)

        market_el = cell.select_one(".IDX-market")
        if market_el:
            item.market = _clean(market_el.get_text())

        desc_el = cell.select_one(".IDX-resultsDescription")
        if desc_el:
            item.description = _clean(desc_el.get_text())

        link = cell.select_one("a.IDX-resultsDetailsLink, a.IDX-resultsPhotoLink, a[href*='/idx/details/']")
        if link and link.get("href"):
            href = link["href"]
            item.url = href if href.startswith("http") else "https://idx.theloftcompanyla.com" + href

        listings.append(item)

    return listings


def result_count(html: str) -> Optional[int]:
    soup = BeautifulSoup(html, "html.parser")
    el = soup.select_one(".IDX-resultsCount")
    return _to_int(el.get_text()) if el else None


def scrape_area(session: requests.Session, area: str, cfg: dict,
                max_price: int, progress=None) -> List[Listing]:
    def emit(msg: str) -> None:
        if progress:
            progress(msg)

    raw: List[Listing] = []
    start = 1
    while True:
        params = build_params(cfg["zips"], max_price, start)
        resp = session.get(BASE_URL, params=params, timeout=30)
        resp.raise_for_status()
        page = parse_listings(resp.text)
        for it in page:
            it.area = area
        raw.extend(page)

        total = result_count(resp.text)
        emit(f"  [{area}] start={start}: +{len(page)} "
             f"(total so far {len(raw)}"
             f"{f', reported {total}' if total else ''})")

        # Stop when we got a short page or have collected the reported total.
        if len(page) < PER_PAGE:
            break
        if total is not None and len(raw) >= total:
            break
        start += PER_PAGE
        time.sleep(CRAWL_DELAY)

    # Keep only listings that genuinely belong to the neighborhood, not just its
    # shared zip code.
    in_area_listings = [it for it in raw if in_area(it, cfg)]
    dropped = len(raw) - len(in_area_listings)
    emit(f"  [{area}] kept {len(in_area_listings)} in-area "
         f"(dropped {dropped} that only share a zip)")
    return in_area_listings


def _cl_decode_items(data: dict):
    """Decode Craigslist's compact sapi item arrays into dicts.

    Each item is roughly: [postIdDelta, dateDelta, cat, price, "L:N~lat~lon",
    shortId, *tagged_fields, title]. Tagged fields are [tag, *values]; the
    bare longest string is the title; tag 6 is the URL slug. The leading
    'L:N' indexes decode.locations / decode.locationDescriptions."""
    dec = data.get("decode", {})
    min_pid = dec.get("minPostingId", 0)
    locations = dec.get("locations", [])
    loc_desc = dec.get("locationDescriptions", [])
    out = []
    for it in data.get("items", []):
        if not isinstance(it, list) or len(it) < 6:
            continue
        try:
            post_id = min_pid + it[0]
            price = it[3] if isinstance(it[3], int) else _to_int(str(it[3]))
            loc_field = it[4] if isinstance(it[4], str) else ""
            head = loc_field.split("~")[0]
            sub, nbhd = "", ""
            if ":" in head:
                a, b = head.split(":", 1)
                ai, bi = int(a), int(b)
                if 0 <= ai < len(locations) and len(locations[ai]) >= 3:
                    sub = locations[ai][2]
                if 0 <= bi < len(loc_desc):
                    nbhd = str(loc_desc[bi])
            slug = ""
            strings = []
            for el in it[5:]:
                if isinstance(el, list) and el and el[0] == 6 and len(el) > 1:
                    slug = el[1]
                elif isinstance(el, str):
                    strings.append(el)
            # Title: the longest bare string that isn't the location token.
            title = max((s for s in strings if "~" not in s),
                        key=len, default="")
            out.append({"post_id": post_id, "price": price, "sub": sub,
                        "neighborhood": nbhd, "slug": slug, "title": title})
        except (ValueError, IndexError, TypeError):
            continue
    return out


def _cl_enrich(session: requests.Session, item: Listing) -> None:
    """Fetch a Craigslist post page to fill beds/baths/sqft/description."""
    try:
        resp = session.get(item.url, timeout=20)
        if resp.status_code != 200:
            return
    except requests.RequestException:
        return
    html = resp.text
    attrs = [re.sub("<[^>]+>", "", x).strip()
             for x in re.findall(r'class="attr[^"]*">(.*?)</', html, re.S)]
    for a in attrs:
        m = re.search(r"(\d+)\s*BR", a, re.I)
        if m:
            item.beds = m.group(1)
        m = re.search(r"(\d+(?:\.\d+)?)\s*Ba", a, re.I)
        if m:
            item.baths = m.group(1)
        m = re.search(r"([\d,]+)\s*ft2", a, re.I)
        if m:
            item.sqft = _to_int(m.group(1))
            item.sqft_raw = m.group(1)
    body = re.search(r'id="postingbody">(.*?)</section>', html, re.S)
    if body:
        text = _clean(re.sub("<[^>]+>", " ", body.group(1)))
        text = re.sub(r"^\s*QR Code Link to This Post\s*", "", text)
        item.description = text


def scrape_craigslist(session: requests.Session, area: str, cfg: dict,
                      max_price: int, progress=None) -> List[Listing]:
    """Search Craigslist near an area for lofts and enrich the top hits.

    Best-effort: any failure returns what was gathered so far so a Craigslist
    outage never breaks the overall run."""
    def emit(msg: str) -> None:
        if progress:
            progress(msg)

    postal = cfg.get("cl_postal")
    if not postal:
        return []
    params = {
        "batch": "1-0-360-1-0", "cc": "US", "lang": "en", "searchPath": "apa",
        "query": "loft", "max_price": max_price, "max_bedrooms": 2,
        "postal": postal, "search_distance": cfg.get("cl_radius", 2),
        "sort": "date",
    }
    try:
        resp = session.get(CL_SAPI, params=params, timeout=25,
                           headers={"Accept": "application/json"})
        resp.raise_for_status()
        data = resp.json().get("data", {})
    except (requests.RequestException, ValueError) as exc:
        emit(f"  [craigslist:{area}] search failed ({exc}); skipping")
        return []

    decoded = _cl_decode_items(data)
    # Craigslist subregion (lac/sgv/sfv/wst...) is a strong geo signal; keep
    # only the subregion(s) that actually correspond to this area.
    sub_allow = cfg.get("cl_sub")
    if sub_allow:
        decoded = [d for d in decoded if d["sub"] in sub_allow]
    deny = cfg.get("cl_deny") or set()
    if deny:
        decoded = [d for d in decoded
                   if not any(term in d["neighborhood"].lower()
                              for term in deny)]
    emit(f"  [craigslist:{area}] {len(decoded)} candidate(s); "
         f"enriching up to {CL_MAX_PER_AREA}")

    listings: List[Listing] = []
    for d in decoded[:CL_MAX_PER_AREA]:
        if d["price"] and d["price"] > max_price:
            continue
        url = (f"https://{CL_REGION}.craigslist.org/{d['sub'] or 'lac'}/apa/d/"
               f"{d['slug'] or 'listing'}/{d['post_id']}.html")
        it = Listing(
            area=area, source="craigslist", city="Los Angeles",
            neighborhood=d["neighborhood"], price=d["price"],
            price_raw=f"${d['price']:,}" if d["price"] else "",
            listing_id=str(d["post_id"]), market="Craigslist",
            url=url, description=d["title"],
        )
        _cl_enrich(session, it)
        listings.append(it)
        time.sleep(CL_DELAY)

    emit(f"  [craigslist:{area}] kept {len(listings)}")
    return listings


def looks_like_loft(item: Listing) -> bool:
    haystack = f"{item.address} {item.neighborhood} {item.description}".lower()
    return "loft" in haystack


def collect_listings(areas: Optional[List[str]] = None, max_price: int = 4000,
                     no_loft_filter: bool = False,
                     sources: Optional[List[str]] = None,
                     any_bedrooms: bool = False,
                     session: Optional[requests.Session] = None,
                     progress=None) -> List[Listing]:
    """Scrape every source/area, then loft-flag, filter (loft keyword,
    bedrooms), detect concessions, dedupe, and sort. Shared by CLI and TUI.

    `progress` is an optional callable(str) for status messages."""
    chosen = sorted(AREAS) if not areas or "all" in areas else areas
    sources = sources or SOURCES

    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})

    all_listings: List[Listing] = []
    for i, area in enumerate(chosen):
        cfg = AREAS[area]
        if "loftcompany-idx" in sources:
            if progress:
                progress(f"[idx] {area} (zips {', '.join(cfg['zips'])})...")
            all_listings.extend(
                scrape_area(session, area, cfg, max_price, progress=progress))
            time.sleep(CRAWL_DELAY)
        if "craigslist" in sources:
            if progress:
                progress(f"[craigslist] {area} (near {cfg.get('cl_postal')})...")
            all_listings.extend(
                scrape_craigslist(session, area, cfg, max_price,
                                  progress=progress))
        if i < len(chosen) - 1:
            time.sleep(CRAWL_DELAY)

    for it in all_listings:
        it.is_loft = looks_like_loft(it)
        it.has_concession, it.concession_note = detect_concession(
            f"{it.description} {it.address}")

    # Loft keyword: required only for areas flagged require_loft_keyword
    # (loft-dense areas like the Arts District rely on the geo/street filter).
    if not no_loft_filter:
        all_listings = [it for it in all_listings
                        if it.is_loft
                        or not AREAS[it.area]["require_loft_keyword"]]

    # Bedrooms: 1, 2, or open/unspecified; never 3+.
    if not any_bedrooms:
        all_listings = [it for it in all_listings if bedroom_ok(it.beds)]

    # Dedupe by stable key, and additionally collapse Craigslist repost spam
    # (the same unit posted repeatedly under new ids -> identical price, beds,
    # sqft, and neighborhood).
    seen_keys = set()
    seen_cl_content = set()
    results = []
    for it in all_listings:
        k = listing_key(it)
        if k in seen_keys:
            continue
        if it.source == "craigslist":
            content = (it.area, it.price, it.beds, it.sqft, it.neighborhood)
            if content in seen_cl_content:
                continue
            seen_cl_content.add(content)
        seen_keys.add(k)
        results.append(it)

    # Sort: cheapest first, then area, then source (IDX before CL).
    results.sort(key=lambda it: (it.price is None, it.price or 0, it.area,
                                 it.source))
    return results




def load_listings(path: str) -> List[Listing]:
    """Load previously-exported listings from a JSON file."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    fields = set(asdict(Listing()).keys())
    return [Listing(**{k: v for k, v in row.items() if k in fields})
            for row in data]


def export_csv(listings: List[Listing], path: str) -> None:
    fields = list(asdict(Listing()).keys())
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for it in listings:
            writer.writerow(asdict(it))


def export_json(listings: List[Listing], path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump([asdict(it) for it in listings], fh, indent=2)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scrape loft rentals from theloftcompanyla.com + Craigslist.")
    parser.add_argument("--max-price", type=int, default=4000,
                        help="Max monthly rent (default: 4000).")
    parser.add_argument("--areas", nargs="+", choices=sorted(AREAS) + ["all"],
                        default=["all"],
                        help="Which areas to search (default: all).")
    parser.add_argument("--sources", nargs="+",
                        choices=SOURCES + ["all"], default=["all"],
                        help="Which sources to use (default: all).")
    parser.add_argument("--no-loft-filter", action="store_true",
                        help="Include every in-area rental, even where the "
                             "loft keyword would otherwise be required.")
    parser.add_argument("--any-bedrooms", action="store_true",
                        help="Don't restrict to 1-2 bedroom / open-loft layouts.")
    parser.add_argument("--out", default="listings",
                        help="Output file path without extension (default: listings).")
    parser.add_argument("--format", choices=["csv", "json", "both"], default="both",
                        help="Export format (default: both).")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output.")
    args = parser.parse_args(argv)

    sources = SOURCES if "all" in args.sources else args.sources
    progress = None if args.quiet else (lambda m: print(m, file=sys.stderr))
    results = collect_listings(
        areas=args.areas, max_price=args.max_price,
        no_loft_filter=args.no_loft_filter, sources=sources,
        any_bedrooms=args.any_bedrooms, progress=progress)

    # JSON is always written: it is the state file used to detect new listings
    # on the next run. CSV is written too unless the user asked for JSON only.
    mark_new(results, _prev_for(args.out))
    export_json(results, f"{args.out}.json")
    if args.format != "json":
        export_csv(results, f"{args.out}.csv")

    new_count = sum(it.is_new for it in results)
    conc_count = sum(it.has_concession for it in results)
    print(f"\nFound {len(results)} matching listing(s) "
          f"(≤ ${args.max_price:,}/mo, 1-2BR/open"
          f"{'' if args.no_loft_filter else ', lofts'}; "
          f"{new_count} new, {conc_count} with concessions):\n")
    for it in results:
        price = f"${it.price:,}" if it.price else it.price_raw or "?"
        beds = f"{it.beds}bd" if it.beds else "openbd"
        baths = f"{it.baths}ba" if it.baths else "?ba"
        sqft = f"{it.sqft:,}sqft" if it.sqft else ""
        src = "CL" if it.source == "craigslist" else "IDX"
        flags = ("  *NEW*" if it.is_new else "") + (
            "  CONCESSION" if it.has_concession else "")
        loc = it.address or it.neighborhood or it.city
        print(f"  {price:>7}/mo  {beds:>6} {baths:>4} {sqft:>9}  "
              f"{loc}, {it.city} {it.zip}  [{it.area}/{src}]{flags}")
        if it.has_concession and it.concession_note:
            print(f"           ⚑ {it.concession_note}")
        print(f"           {it.url}")

    if args.format != "json":
        print(f"\nWrote {args.out}.csv", file=sys.stderr)
    if args.format != "csv":
        print(f"Wrote {args.out}.json", file=sys.stderr)
    return 0


def _prev_for(out_base: str) -> List[Listing]:
    path = f"{out_base}.json"
    if os.path.exists(path):
        try:
            return load_listings(path)
        except Exception:
            return []
    return []


if __name__ == "__main__":
    raise SystemExit(main())
