#!/usr/bin/env python3
"""Fetch national player and team statistics from NCAA.com and write them to
site/stats.json for the stats page.

What it reads: the NCAA's Division I statistic lists (skaters, goalies, teams).
Every row from a conference team is flagged, so the page can show either the
national leaders or only the conference's players and teams.

Safe by design: if one list cannot be read, the last good copy of that list
stays in the file and is marked "stale". The poll and standings are written by
scrape.py, a separate script, so a problem here never touches them.

Usage:
    python scraper/scrape_stats.py --out site/stats.json
"""
import argparse
import datetime as dt
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup

# ---- league settings (the only part that differs between the men's and women's sites) ----
SPORT = "icehockey-women"
SEED_STAT_ID = 359          # any individual-stats page works for finding the statistic menu
CONFERENCE = "WCHA"
# Team name as you want it shown, and any extra spellings NCAA.com might use for it.
CONF_TEAMS = {
    "Ohio State": [],
    "Wisconsin": [],
    "Minnesota": [],
    "St. Cloud State": [],
    "Minnesota Duluth": ["minn duluth"],
    "St. Thomas": [],
    "Bemidji State": [],
    "Minnesota State": [],
}
# ---- end of league settings ----

BASE = "https://www.ncaa.com"
UA = "Mozilla/5.0 (compatible; HockeyBoard/1.0; personal project)"
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"

TOP_N = 25          # national leaders kept per player list
CONF_CAP = 25       # conference players kept per player list
PLAYER_PAGES = 4    # how many pages of each player list to read looking for conference players
TEAM_PAGES = 3      # team lists are short; this is only a safety limit

# (section, kind, name in the NCAA statistic menu, short name for the matrix)
WANTED = [
    ("skaters", "individual", "Points per Game", "Pts/G"),
    ("skaters", "individual", "Goals per Game", "G/G"),
    ("skaters", "individual", "Assists per Game", "A/G"),
    ("skaters", "individual", "Power Play Goals", "PPG"),
    ("skaters", "individual", "Game Winning Goals", "GWG"),
    ("goalies", "individual", "Save Percentage", "SV%"),
    ("goalies", "individual", "Goals Against Average", "GAA"),
    ("goalies", "individual", "Shutouts", "SO"),
    ("goalies", "individual", "Goalie Winning Pct.", "Win%"),
    ("teams", "team", "Scoring Offense", "Offense"),
    ("teams", "team", "Scoring Defense", "Defense"),
    ("teams", "team", "Scoring Margin", "Margin"),
    ("teams", "team", "Power-Play Percentage", "PP%"),
    ("teams", "team", "Penalty Killing Percentage", "PK%"),
    ("teams", "team", "Team Penalty Minutes Per Game", "PIM/G"),
    ("teams", "team", "Faceoff win percentage", "FO%"),
    ("teams", "team", "Winning Percentage", "Win%"),
]


# ---------------------------------------------------------------- helpers
def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def norm_label(text):
    s = re.sub(r"\(current\)", "", text or "", flags=re.I).lower()
    s = s.replace("percentage", "pct")
    return re.sub(r"[^a-z0-9]", "", s)


def norm_team(name):
    s = re.sub(r"\(.*?\)", " ", (name or "").lower())      # "Miami (OH)" -> "miami"
    s = s.replace("&", " and ").replace("-", " ").replace(".", " ")
    s = re.sub(r"\bstate\b", "st", s)
    s = re.sub(r"\bsaint\b", "st", s)
    return " ".join(re.sub(r"[^a-z0-9 ]", "", s).split())


CONF_LOOKUP = {}
for _display, _aliases in CONF_TEAMS.items():
    CONF_LOOKUP[norm_team(_display)] = _display
    for _alias in _aliases:
        CONF_LOOKUP[norm_team(_alias)] = _display

MATCHED = set()      # conference teams seen anywhere in this run
UNMATCHED = set()    # every other team name seen, to help spot spelling differences


def conference_team(name):
    """Return the conference team's display name, or None for any other team."""
    hit = CONF_LOOKUP.get(norm_team(name))
    if hit:
        MATCHED.add(hit)
    else:
        UNMATCHED.add(name)
    return hit


def parse_through(soup):
    """'Through games Sunday, November 22, 2026' -> '2026-11-22' (None if absent)."""
    text = clean(soup.get_text(" "))
    m = re.search(r"Through games\s+(?:\w+,\s+)?((?:%s)\s+\d{1,2},\s+\d{4})" % MONTHS, text)
    if not m:
        return None
    try:
        return dt.datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def parse_table(html):
    """Return (column names, rows). The first column is the NCAA rank."""
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        head = table.select_one("thead tr") or table.find("tr")
        if not head:
            continue
        heads = [clean(c.get_text(" ")) for c in head.find_all(["th", "td"])]
        lowered = [h.lower() for h in heads]
        if lowered and lowered[0] in ("rank", "rk", "#") and ("team" in lowered):
            rows = []
            for tr in (table.select("tbody tr") or table.find_all("tr")[1:]):
                cells = [clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
                if len(cells) == len(heads):
                    rows.append(cells)
            return heads, rows
    return None, []


# -------------------------------------------------------------- fetching
class Fetcher:
    """Plain web requests first. If NCAA.com refuses them, switch to a real browser."""

    def __init__(self, base, delay):
        self.base, self.delay = base, delay
        self.use_browser = False
        self._last = 0.0
        self._pw = self._browser = None

    def _pause(self):
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def get(self, path):
        url = path if path.startswith("http") else self.base + path
        self._pause()
        if not self.use_browser:
            try:
                import requests
                r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html"}, timeout=30)
                if r.status_code == 404:
                    raise FileNotFoundError(url)
                if r.ok:
                    return r.text
                print(f"  plain request got HTTP {r.status_code}; switching to a real browser", file=sys.stderr)
            except FileNotFoundError:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"  plain request failed ({str(exc)[:80]}); switching to a real browser", file=sys.stderr)
            self.use_browser = True
        return self._browser_get(url)

    def _browser_get(self, url):
        if self._browser is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch()
        last = None
        for _ in range(2):
            page = self._browser.new_page()
            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "media", "font")
                else route.continue_(),
            )
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                if resp is not None and resp.status == 404:
                    raise FileNotFoundError(url)
                try:
                    page.wait_for_selector("table", timeout=20000)
                except Exception:  # noqa: BLE001 - a page with no table is returned as it is
                    pass
                return page.content()
            except FileNotFoundError:
                raise
            except Exception as exc:  # noqa: BLE001
                last = exc
                print(f"  browser load failed: {str(exc).splitlines()[0]}", file=sys.stderr)
            finally:
                page.close()
        raise last

    def close(self):
        if self._browser is not None:
            self._browser.close()
            self._pw.stop()


# ------------------------------------------------------------ the menu
def discover_menu(fetcher):
    """Find every statistic on NCAA.com, as {(kind, name): path}, from the statistic menu."""
    pat = re.compile(r"/stats/%s/d1/current/(individual|team)/(\d+)" % re.escape(SPORT))
    entries = [f"/stats/{SPORT}/d1/current/individual/{SEED_STAT_ID}", f"/stats/{SPORT}/d1"]
    last = None
    for entry in entries:
        try:
            html = fetcher.get(entry)
        except Exception as exc:  # noqa: BLE001
            last = exc
            continue
        soup = BeautifulSoup(html, "html.parser")
        menu = {}
        for el in soup.find_all(["option", "a"]):
            m = pat.search(el.get("value") or el.get("href") or "")
            label = clean(re.sub(r"\(current\)", "", el.get_text(), flags=re.I))
            if m and label:
                menu[(m.group(1), norm_label(label))] = (
                    f"/stats/{SPORT}/d1/current/{m.group(1)}/{m.group(2)}", label)
        if len(menu) >= 5:
            return menu, parse_through(soup)
        last = ValueError(f"found only {len(menu)} statistics in the menu on {entry}")
    raise ValueError(f"could not find NCAA.com's statistic menu ({last})")


# --------------------------------------------------------- one stat list
def build_list(fetcher, section, kind, path, label, short):
    is_team = kind == "team"
    max_pages = TEAM_PAGES if is_team else PLAYER_PAGES
    columns, team_i = None, None
    scanned, seen, prev = [], set(), None
    conf_seen = 0
    for page in range(1, max_pages + 1):
        try:
            html = fetcher.get(path if page == 1 else f"{path}/p{page}")
        except FileNotFoundError:
            if page == 1:
                raise
            break
        heads, rows = parse_table(html)
        if not rows:
            if page == 1:
                raise ValueError("no statistics table on the page")
            break
        if columns is None:
            columns = heads
            team_i = [h.lower() for h in heads].index("team")
        fresh = 0
        for cells in rows:
            if tuple(cells) in seen:
                continue
            seen.add(tuple(cells))
            fresh += 1
            num = int(cells[0]) if cells[0].isdigit() else prev   # "-" means tied with the row above
            num = 1 if num is None else num
            prev = num
            team = cells[team_i]
            conf = conference_team(team)
            conf_seen += bool(conf)
            scanned.append({"num": num, "cells": cells[1:], "team": team, "conf": conf})
        if fresh == 0:
            break
        if not is_team and len(scanned) >= TOP_N and conf_seen >= 15:
            break

    ties = Counter(r["num"] for r in scanned)
    conf_rows = [r for r in scanned if r["conf"]]
    last_num, conf_rank = None, 0
    for i, r in enumerate(conf_rows, start=1):
        if r["num"] != last_num:
            conf_rank, last_num = i, r["num"]
        r["conf_rank_num"] = conf_rank
    conf_ties = Counter(r["conf_rank_num"] for r in conf_rows)

    out_rows, conf_kept = [], 0
    for i, r in enumerate(scanned):
        top = True if is_team else i < TOP_N
        keep_conf = bool(r["conf"]) and (is_team or conf_kept < CONF_CAP)
        if not (top or keep_conf):
            continue
        if r["conf"]:
            conf_kept += 1
        row = {
            "rank": f"T{r['num']}" if ties[r["num"]] > 1 else str(r["num"]),
            "n": r["num"],
            "team": r["team"],
            "conf": r["conf"],
            "top": top,
            "cells": r["cells"],
        }
        if r["conf"]:
            n = r["conf_rank_num"]
            row["conf_rank"] = f"T{n}" if conf_ties[n] > 1 else str(n)
        out_rows.append(row)

    return {
        "key": re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-"),
        "label": label,
        "short": short,
        "section": section,
        "source": BASE + path,
        "status": "ok",
        "total": len(scanned),
        "columns": columns[1:],
        "team_col": team_i - 1,
        "rows": out_rows,
    }


# ------------------------------------------------------------------ main
def strip_times(doc):
    return {k: v for k, v in (doc or {}).items() if k != "generated_at"}


def main():
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site/stats.json")
    ap.add_argument("--base", default=BASE, help="web address to read from (changed only for testing)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds to wait between requests")
    args = ap.parse_args()

    BASE = args.base.rstrip("/")
    out = Path(args.out)
    old = json.loads(out.read_text()) if out.exists() else {}
    old_lists = {l["key"]: l for sec in old.get("sections", {}).values() for l in sec}

    fetcher = Fetcher(BASE, args.delay)
    try:
        try:
            menu, through = discover_menu(fetcher)
        except Exception as exc:  # noqa: BLE001
            print(f"[stats] FAILED: {exc}", file=sys.stderr)
            if old:
                new = {**old, "status": "stale", "error": str(exc)[:300]}
                if strip_times(new) != strip_times(old):
                    new["generated_at"] = now_iso()
                    out.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n")
            return 1

        sections = {"skaters": [], "goalies": [], "teams": []}
        ok_count = 0
        for section, kind, label, short in WANTED:
            key = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
            hit = menu.get((kind, norm_label(label)))
            try:
                if not hit:
                    raise ValueError("not in NCAA.com's statistic menu")
                lst = build_list(fetcher, section, kind, hit[0], label, short)
                ok_count += 1
                print(f"[stats] {label}: {len(lst['rows'])} rows kept ({lst['total']} read)")
            except Exception as exc:  # noqa: BLE001
                print(f"[stats] {label}: FAILED: {exc}", file=sys.stderr)
                if key in old_lists and old_lists[key].get("rows"):
                    lst = {**old_lists[key], "status": "stale", "error": str(exc)[:300]}
                else:
                    lst = {"key": key, "label": label, "short": short, "section": section,
                           "status": "error", "error": str(exc)[:300], "columns": [], "rows": [],
                           "team_col": 0, "total": 0}
                if not hit:
                    avail = sorted({v[1] for k, v in menu.items() if k[0] == kind})
                    print(f"  statistics NCAA.com offers for {kind}: {avail}", file=sys.stderr)
            sections[section].append(lst)
    finally:
        fetcher.close()

    missing = [t for t in CONF_TEAMS if t not in MATCHED]
    print(f"[stats] {CONFERENCE} teams found: {len(MATCHED)} of {len(CONF_TEAMS)}")
    if missing:
        print(f"[stats] WARNING: no match for {missing}. Other team names seen: {sorted(UNMATCHED)[:40]}",
              file=sys.stderr)

    new = {
        "league": CONFERENCE,
        "sport": SPORT,
        "source": f"{BASE}/stats/{SPORT}/d1/current/individual",
        "through": through,
        "status": "ok",
        "conference": {"name": CONFERENCE, "teams": list(CONF_TEAMS)},
        "sections": sections,
    }
    if strip_times(new) != strip_times(old):
        new["generated_at"] = now_iso()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n")
        print(f"wrote {out}")
    else:
        print("stats.json unchanged")
    return 0 if ok_count else 1


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


if __name__ == "__main__":
    sys.exit(main())
