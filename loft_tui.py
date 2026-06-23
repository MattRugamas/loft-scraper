#!/usr/bin/env python3
"""Terminal UI for browsing Loft Company rental listings.

Run it from the project directory (e.g. via the ./loft launcher). It loads the
last scraped listings, lets you browse them with the keyboard, and opens the
selected listing in the Dia browser. Press 'r' to re-scrape on demand.

Keys:
  up/down, j/k   move selection        enter / o   open listing in Dia
  pgup/pgdn      page                  r           re-scrape (refresh)
  g / G          top / bottom          a           cycle area filter
  c              copy URL to clipboard q           quit
"""

from __future__ import annotations

import curses
import os
import subprocess
import sys
import textwrap
import threading
from dataclasses import asdict
from typing import List, Optional

# Make sure we can import the scraper regardless of the current directory.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import loftscraper as ls  # noqa: E402

DATA_PATH = os.path.join(BASE_DIR, "listings.json")
DIA_BUNDLE_ID = "company.thebrowser.dia"
AREA_FILTERS = ["all"] + sorted(ls.AREAS)

# Short tags for the list view.
AREA_CODES = {
    "arts-district": "AD", "pasadena": "PAS", "silverlake-echopark": "SLEP",
    "highland-park": "HP", "claremont": "CLA", "montclair": "MON",
}


def area_code(area: str) -> str:
    return AREA_CODES.get(area, area[:4].upper())


def open_in_dia(url: str) -> str:
    """Open a URL in Dia, falling back to the default browser. Returns a status
    string describing what happened."""
    if not url:
        return "no URL for this listing"
    try:
        r = subprocess.run(["open", "-b", DIA_BUNDLE_ID, url],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return "opened in Dia"
        subprocess.run(["open", url], check=False)
        return "Dia not found — opened in default browser"
    except Exception as exc:  # pragma: no cover - defensive
        return f"could not open: {exc}"


def copy_to_clipboard(text: str) -> str:
    try:
        p = subprocess.run(["pbcopy"], input=text, text=True)
        return "URL copied" if p.returncode == 0 else "copy failed"
    except Exception:
        return "copy failed"


class App:
    def __init__(self, stdscr):
        self.scr = stdscr
        self.listings: List[ls.Listing] = []
        self.view: List[ls.Listing] = []
        self.selected = 0
        self.offset = 0
        self.area_filter = "all"
        self.max_price = 4000
        self.no_loft_filter = False
        self.status = ""
        self.scraping = False
        self._scrape_lines: List[str] = []

    # ---- data ----------------------------------------------------------
    def load(self) -> None:
        if os.path.exists(DATA_PATH):
            try:
                self.listings = ls.load_listings(DATA_PATH)
                self.status = (f"Loaded {len(self.listings)} saved listing(s). "
                               "Press 'r' to refresh.")
            except Exception as exc:
                self.status = f"Could not read saved listings: {exc}"
        else:
            self.status = "No saved data yet — press 'r' to scrape."
        self.apply_filter()

    def apply_filter(self) -> None:
        if self.area_filter == "all":
            self.view = list(self.listings)
        else:
            self.view = [it for it in self.listings if it.area == self.area_filter]
        self.selected = min(self.selected, max(0, len(self.view) - 1))
        self.clamp()

    def scrape(self) -> None:
        """Re-scrape on a background thread, streaming progress to the screen."""
        self.scraping = True
        self._scrape_lines = []
        areas = None if self.area_filter == "all" else [self.area_filter]
        error: List[Exception] = []

        def progress(msg: str) -> None:
            self._scrape_lines.append(msg)

        def worker() -> None:
            try:
                prev = list(self.listings)  # state before this scrape
                fresh = ls.collect_listings(
                    areas=areas, max_price=self.max_price,
                    no_loft_filter=self.no_loft_filter, progress=progress)
                # Flag listings new since the previous scrape.
                ls.mark_new(fresh, prev)
                # When scraping a single area, keep the other areas' saved data
                # (and their existing new flags).
                if areas is not None:
                    kept = [it for it in prev if it.area not in areas]
                    results = kept + fresh
                else:
                    results = fresh
                results.sort(key=lambda it: (it.price is None, it.price or 0,
                                             it.area, it.source))
                self.listings = results
                ls.export_csv(results, os.path.join(BASE_DIR, "listings.csv"))
                ls.export_json(results, DATA_PATH)
            except Exception as exc:  # pragma: no cover - network/runtime
                error.append(exc)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        while t.is_alive():
            self.draw_scrape_overlay()
            curses.napms(120)
        t.join()
        self.scraping = False
        if error:
            self.status = f"Scrape failed: {error[0]}"
        else:
            self.status = f"Refreshed — {len(self.listings)} listing(s) saved."
        self.apply_filter()

    # ---- navigation ----------------------------------------------------
    def clamp(self) -> None:
        h = self.list_height()
        if self.selected < 0:
            self.selected = 0
        if self.view and self.selected >= len(self.view):
            self.selected = len(self.view) - 1
        if self.selected < self.offset:
            self.offset = self.selected
        elif self.selected >= self.offset + h:
            self.offset = self.selected - h + 1
        if self.offset < 0:
            self.offset = 0

    def move(self, delta: int) -> None:
        self.selected += delta
        self.clamp()

    # ---- colors --------------------------------------------------------
    def init_colors(self) -> None:
        self.has_color = False
        try:
            if curses.has_colors():
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_GREEN, -1)   # new
                curses.init_pair(2, curses.COLOR_YELLOW, -1)  # concession
                curses.init_pair(3, curses.COLOR_CYAN, -1)    # source/meta
                self.has_color = True
        except curses.error:
            self.has_color = False

    def cpair(self, n: int) -> int:
        return curses.color_pair(n) if getattr(self, "has_color", False) else 0

    # ---- layout helpers ------------------------------------------------
    def list_height(self) -> int:
        h, _ = self.scr.getmaxyx()
        return max(1, h - 1 - 1 - 7)  # header + help + detail panel(7)

    @property
    def current(self) -> Optional[ls.Listing]:
        return self.view[self.selected] if self.view else None

    # ---- drawing -------------------------------------------------------
    def draw(self) -> None:
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        self.draw_header(w)
        self.draw_list(w)
        self.draw_detail(h, w)
        self.draw_help(h, w)
        self.scr.noutrefresh()
        curses.doupdate()

    def _addstr(self, y: int, x: int, text: str, attr=0) -> None:
        h, w = self.scr.getmaxyx()
        if 0 <= y < h:
            try:
                self.scr.addnstr(y, x, text, max(0, w - x - 1), attr)
            except curses.error:
                pass

    def draw_header(self, w: int) -> None:
        # Area filter goes early so it survives a narrow terminal.
        new_n = sum(it.is_new for it in self.view)
        new_s = f" ({new_n} new)" if new_n else ""
        title = (f" LoftScraper · {self.area_filter} · "
                 f"{len(self.view)} listings{new_s} · ≤${self.max_price:,} · 1-2BR ")
        self._addstr(0, 0, title.ljust(w), curses.A_REVERSE | curses.A_BOLD)

    def draw_list(self, w: int) -> None:
        top = 1
        h = self.list_height()
        if not self.view:
            self._addstr(top + 1, 2, "No listings to show. Press 'r' to scrape.",
                         curses.A_DIM)
            return
        for row in range(h):
            idx = self.offset + row
            if idx >= len(self.view):
                break
            it = self.view[idx]
            price = f"${it.price:,}" if it.price else (it.price_raw or "?")
            beds = f"{it.beds}bd" if it.beds else "open"
            baths = f"{it.baths}ba" if it.baths else " - "
            sqft = f"{it.sqft:,}sf" if it.sqft else ""
            src = "CL" if it.source == "craigslist" else "IDX"
            tag = f"{area_code(it.area)}·{src}"
            mark = ("*" if it.is_new else " ") + ("$" if it.has_concession else " ")
            loc = it.address or it.neighborhood or it.city
            line = (f"{mark}{price:>7}/mo  {beds:>4} {baths:>4} {sqft:>7}  "
                    f"{loc}, {it.city} {it.zip}".rstrip())
            line = f"{line:<{max(0, w - 9)}}[{tag:>6}]"
            if idx == self.selected:
                attr = curses.A_REVERSE | (curses.A_BOLD if it.is_new else 0)
            elif it.is_new:
                attr = self.cpair(1) | curses.A_BOLD
            else:
                attr = 0
            self._addstr(top + row, 0, line.ljust(w), attr)

    def draw_detail(self, h: int, w: int) -> None:
        top = h - 8
        self._addstr(top, 0, "─" * w, curses.A_DIM)
        it = self.current
        if not it:
            return
        src = "Craigslist" if it.source == "craigslist" else "Loft Co / IDX"
        bits = []
        bits.append(f"{it.beds} bd" if it.beds else "open/loft")
        if it.baths:
            bits.append(f"{it.baths} ba")
        if it.sqft:
            bits.append(f"{it.sqft:,} sqft")
        if it.status:
            bits.append(it.status)
        bits.append(src + (f" #{it.listing_id}" if it.listing_id else ""))
        price = f"${it.price:,}/mo" if it.price else (it.price_raw or "?")
        loc = it.address or it.neighborhood or it.city
        head = f"{price}   {loc}"
        if it.zip:
            head += f", {it.city} {it.state} {it.zip}"
        elif it.neighborhood:
            head += f"  ({it.neighborhood})"
        self._addstr(top + 1, 1, head, curses.A_BOLD)
        if it.is_new:
            self._addstr(top + 1, min(w - 7, len(head) + 3), "* NEW",
                         self.cpair(1) | curses.A_BOLD)
        self._addstr(top + 2, 1, "   ".join(bits), curses.A_DIM)
        if it.has_concession:
            note = "⚑ concession: " + (it.concession_note or "see listing")
            for i, ln in enumerate(textwrap.wrap(note, max(10, w - 2))[:2]):
                self._addstr(top + 3 + i, 1, ln, self.cpair(2))
            desc_top = top + 5
        else:
            desc_top = top + 3
        desc = it.description or "(no description)"
        for i, ln in enumerate(textwrap.wrap(desc, max(10, w - 2))
                               [:max(0, (top + 6) - desc_top)]):
            self._addstr(desc_top + i, 1, ln)
        self._addstr(top + 7, 1, it.url or "(no link)",
                     self.cpair(3) | curses.A_UNDERLINE)

    def draw_help(self, h: int, w: int) -> None:
        keys = ("⏎/o Dia · r refresh · a area · c copy · q quit · "
                "green=new $=conc")
        left = f" {keys}"
        right = f"{self.status} "
        line = left.ljust(max(0, w - len(right))) + right
        self._addstr(h - 1, 0, line[:w], curses.A_REVERSE)

    def draw_scrape_overlay(self) -> None:
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        self._addstr(0, 0, " Scraping… (this honors a 5s crawl delay) ".ljust(w),
                     curses.A_REVERSE | curses.A_BOLD)
        for i, ln in enumerate(self._scrape_lines[-(h - 3):]):
            self._addstr(2 + i, 1, ln)
        self.scr.noutrefresh()
        curses.doupdate()

    # ---- main loop -----------------------------------------------------
    def run(self) -> None:
        curses.curs_set(0)
        self.scr.keypad(True)
        self.init_colors()
        self.load()
        while True:
            self.draw()
            ch = self.scr.getch()
            if ch in (ord("q"), 27):  # q or Esc
                return
            elif ch in (curses.KEY_DOWN, ord("j")):
                self.move(1)
            elif ch in (curses.KEY_UP, ord("k")):
                self.move(-1)
            elif ch in (curses.KEY_NPAGE,):
                self.move(self.list_height())
            elif ch in (curses.KEY_PPAGE,):
                self.move(-self.list_height())
            elif ch == ord("g"):
                self.selected = 0
                self.clamp()
            elif ch == ord("G"):
                self.selected = len(self.view) - 1
                self.clamp()
            elif ch in (curses.KEY_ENTER, 10, 13, ord("o")):
                if self.current:
                    self.status = open_in_dia(self.current.url)
            elif ch == ord("c"):
                if self.current:
                    self.status = copy_to_clipboard(self.current.url)
            elif ch == ord("a"):
                i = (AREA_FILTERS.index(self.area_filter) + 1) % len(AREA_FILTERS)
                self.area_filter = AREA_FILTERS[i]
                self.selected = 0
                self.offset = 0
                self.apply_filter()
            elif ch == ord("r"):
                self.scrape()
            elif ch == curses.KEY_RESIZE:
                self.clamp()


def main() -> int:
    if not sys.stdout.isatty():
        print("loft_tui needs an interactive terminal. "
              "Use loftscraper.py for non-interactive runs.", file=sys.stderr)
        return 1
    curses.wrapper(lambda scr: App(scr).run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
