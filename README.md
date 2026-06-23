# LoftScraper

## TL;DR

On a Mac with Python 3.9+? Then it's basically:

```bash
./loft
```

The first run builds its own virtualenv and drops you into a terminal browser of
loft listings. Arrow keys to move, `Enter` to open the highlighted one in
**Dia**, `r` to pull fresh listings, `q` to quit. **Green** rows are new since
you last looked; a `$` means the rent is a temporary concession deal.

Just want the data? `./loft scrape` writes `listings.csv` + `listings.json`.

To change what it hunts for — neighborhoods, price ceiling, which sources —
either pass flags
(`./loft scrape --areas arts-district --max-price 3500 --sources craigslist`)
or edit the `AREAS` dict and defaults at the top of `loftscraper.py`. Everything
below is the long version.

---

Finds **loft rentals** at or under **$4,000/mo**, **1–2 bedrooms** (open/loft
layouts with unspecified bedrooms included too), across a set of artsy/loft-heavy
neighborhoods and nearby cities — from two sources, with a terminal UI for
browsing and opening listings in the **Dia** browser.

- **Areas:** Arts District, Pasadena, Silver Lake / Echo Park, Highland Park,
  Claremont, Montclair.
- **Sources:** `theloftcompanyla.com` (IDX Broker MLS feed, **primary**) and
  **Craigslist** (**secondary**, surfaces by-owner lofts not on the MLS). Zillow
  and Apartments.com are intentionally not scraped — they sit behind aggressive
  bot protection.
- **Flags:** listings advertising **rent concessions** (a temporary promo /
  "net effective" rate that later jumps) are marked, and listings **new since
  the last scrape** are highlighted in green.

## How it works

No headless browser is needed for either source:

- **Loft Company / IDX** — the marketing site is a Squarespace shell; the real
  listings live on `idx.theloftcompanyla.com`, whose `/idx/results/listings`
  endpoint returns fully server-rendered HTML for query parameters
  (`pt=11` Residential Lease, `a_propStatus[]=Active`, `hp` max price,
  `zipcode[]`, sorted cheapest-first, paginated by `per`/`start`).
- **Craigslist** — the public site is now JS-only, but its JSON search API
  (`sapi.craigslist.org`) returns results, which are then enriched by fetching
  each post's (still server-rendered) HTML page for beds/baths/sqft/description.
  Best-effort: a Craigslist outage never breaks the overall run.

### How an area is defined

The IDX exposes the **entire California MLS** and its city-name filter doesn't
work, so location is filtered by **zip code** — but a zip is coarser than a
neighborhood (e.g. the Arts District shares zips with Downtown LA proper). Each
area in the `AREAS` config (top of `loftscraper.py`) specifies:

- **`zips`** / **`core_zips`** — zips to query; the subset that lies *entirely*
  within the area (keep everything from those).
- **`streets`** — for *shared* zips, an allowlist of the area's real streets.
  The Arts District uses its named loft-building streets (Mateo, Santa Fe,
  Traction, Hewitt, Molino, Industrial, Mill, …); none collide with DTLA-proper
  streets (5th, Broadway, Spring, Olive), so matching is precise. (`90014` is
  excluded — all DTLA proper.)
- **`require_loft_keyword`** — whether to also require the word **loft** in the
  text. The Arts District doesn't (it's wall-to-wall lofts and the street
  allowlist already guarantees it); every other area does, to screen out
  ordinary apartments.
- **`cl_postal` / `cl_radius` / `cl_sub` / `cl_deny`** — Craigslist hints: a
  representative zip + search radius, plus an allowed CL **subregion**
  (`lac`, `sgv`, …) and a neighborhood denylist. Because Craigslist only gives
  an *approximate* location (no exact address), these keep its results honestly
  close to the area; each listing still shows its CL neighborhood so you can
  judge. Craigslist repost spam (the same unit re-posted under new ids) is
  collapsed automatically.

## Terminal UI (recommended)

```bash
cd /path/to/LoftScraper
./loft
```

`./loft` launches an interactive viewer (it bootstraps the virtualenv on first
run, so no setup needed). Browse listings, then open the one you want in **Dia**.

| Key | Action |
|-----|--------|
| `↑`/`↓` or `j`/`k` | move selection |
| `PgUp`/`PgDn`, `g`/`G` | page / jump to top/bottom |
| `Enter` or `o` | open selected listing in Dia |
| `c` | copy the listing URL to the clipboard |
| `r` | re-scrape and refresh (respects the current area filter) |
| `a` | cycle the area filter (all → each area) |
| `q` | quit |

In the list, **green** rows are new since the last scrape, a `*` marks new and a
`$` marks a concession; the right-hand tag shows area + source (e.g. `AD·IDX`,
`SLEP·CL`). The detail panel shows beds/baths/sqft, source, the concession note,
description, and link. Refreshing rewrites `listings.csv` / `listings.json`
(`listings.json` is also the state file used to detect what's new next time).

To run the scraper directly through the launcher:
`./loft scrape --areas arts-district --sources craigslist`.

## Command-line usage

```bash
# Default: all areas + both sources, ≤ $4k, 1-2BR/open lofts
./.venv/bin/python loftscraper.py

# One area, IDX only, under $3,000
./.venv/bin/python loftscraper.py --areas arts-district --sources loftcompany-idx --max-price 3000

# Craigslist only, every rental (no loft filter), any bedroom count
./.venv/bin/python loftscraper.py --sources craigslist --no-loft-filter --any-bedrooms
```

### Options

- `--max-price N` — max monthly rent (default `4000`)
- `--areas {arts-district,pasadena,silverlake-echopark,highland-park,claremont,montclair,all}`
- `--sources {loftcompany-idx,craigslist,all}` — which sources to use (default `all`)
- `--no-loft-filter` — include all rentals, not just ones mentioning "loft"
- `--any-bedrooms` — don't restrict to 1–2 bedroom / open-loft layouts
- `--out PATH` — output path without extension (default `listings`)
- `--format {csv,json,both}` — export format (default `both`; JSON is always
  written as the new-listing state file)
- `--quiet` — suppress progress output

## Notes

- The IDX scraper honors the site's `robots.txt` 5-second crawl-delay; the
  Craigslist source uses a short polite delay between post fetches and caps how
  many it enriches per area, so a full multi-area refresh takes a couple minutes.
- Concession detection is heuristic (it scans descriptions for "net effective",
  "X weeks/months free", "move-in special", etc.) and tries to surface the
  reverted/"real" rent when stated.
- Lofts in inland cities (Claremont, Montclair) and Pasadena are rare; those
  areas often return **0** matches, which is the honest result rather than a bug.
