#!/usr/bin/env python3
"""Crafting & recovery edge research for Dylan's Alchemy 300 / Tailoring ~240 on us-111 (run by hand).

  python3 scripts/craft_research.py --fetch [--recipes PATH/AuctionTrendsChar.lua]   # refresh the cache (Forever AH)
  python3 scripts/craft_research.py                                                  # analyze -> data/craft_research.json

Inputs
  data/fah_history.json.gz           daily lo / med / p10 / qty per item (Forever AH, us-111, from Nov 13)
  data/craft_research_cache.json.gz  recipe book (the recipes the character KNOWS, from the AuctionTrends addon capture:
                                     product, yield, cooldown flag, reagents -- game data only, no names), item info
                                     (vendor sell / buy price, class) and daily history for items not in fah_history
  data/darkmoon_baseline.json        Darkmoon card ids

Honest pricing (copper)
  reagent cost    walk the day's listing ladder: needed units <= 10% of the listed quantity -> every unit at the day's
                  p10 (the 10th-percentile unit price, at or above what the cheapest 10% cost); <= 50% -> every unit at
                  the day's median; more -> not buyable that day. A single unit costs the day's lowest. Vendor-sold
                  reagents (thread, vials, dyes...) at the vendor price. A reagent the character can craft itself
                  (bolts...) costs min(buy, craft).
  sale            just under the cheapest listing: the day's lowest - 1c (capped by the day's median), x 0.95 AH cut
  deposit         one lost 24h deposit (60% of the vendor sell price) charged on every unit: conservative, as if each
                  listing expires once before it sells
  sold/day        the dashboard's honest estimate (honest_grade, commit c02cbdc): the turnover rate (Forever AH's
                  removals/day minus units listed, as a share of listed units, x the listed units in the window),
                  never below the units-decline floor (mean positive day-over-day drop of the listed quantity).

Walk-forward test
  The recipe book is the post-change one (Dec 11 flask/elixir recipe cut; the Dec 17 herb doubling changed prices).
  So the test runs inside the new regime: TRAIN Dec 12-20 picks recipes (profitable on >= 60% of days, median ROI >=
  5%), VALIDATE Dec 21 -> last full day buys reagents at day d's ladder and sells at the NEXT day's lowest - 1c, crafts
  per day capped by the train-window sold/day. Pre-Dec-11 days are context only (the old recipes used more herbs).
"""
from __future__ import annotations

import gzip
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html import escape as _esc
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
sys.path.insert(0, str(ROOT / "scripts"))

OUT_PATH = DATA / "craft_research.json"
CACHE_PATH = DATA / "craft_research_cache.json.gz"
HIST_PATH = DATA / "fah_history.json.gz"
LATEST_PATH = DATA / "latest.json"  # today's Forever AH sold/day + listed units -> turnover ratio per item
CATALOG_PATH = DATA / "item_catalog.json"  # names for items whose history came from fah_history
DARKMOON_PATH = DATA / "darkmoon_baseline.json"
BASE_URL = "https://forever-ah.com/v1"
HOUSE_KEY = 3  # us-111 Alliance (PvE)
USER_AGENT = "wow-forever-ah-dashboard/3.0 (craft research)"
MIN_GAP_S = 2.0
VERSION = 1

AH_KEEP = 0.95
DEP_24H = 0.60  # 24h deposit as a share of the vendor sell price
LADDER_P10_SHARE = 0.10
LADDER_MED_SHARE = 0.50
BANKROLL_G = 250

TRAIN = ("2026-12-12", "2026-12-20")
CUT_DAY = "2026-12-11"   # flask / elixir recipe cut (live that evening)
HERB_DAY = "2026-12-17"  # double herbs per node
FAIRE_END = "2026-12-13"
RAID_PEAK = ("2026-12-09", "2026-12-11")
PASS_DAY_SHARE = 0.60
PASS_MIN_ROI = 0.05
MAX_CRAFTS_PER_DAY = 20
PROFS = ("Alchemy", "Tailoring")

HERB_IDS = {13468: "Black Lotus", 13463: "Dreamfoil", 13464: "Golden Sansam", 13465: "Mountain Silversage",
            13466: "Plaguebloom", 13467: "Icecap", 8838: "Sungrass", 8839: "Blindweed", 8845: "Ghost Mushroom",
            8846: "Gromsblood", 8836: "Arthas' Tears", 8831: "Purple Lotus", 4625: "Firebloom", 3358: "Khadgar's Whisker",
            3821: "Goldthorn", 3818: "Fadeleaf", 3819: "Wintersbite", 3357: "Liferoot", 3356: "Kingsblood", 3355: "Wild Steelbloom"}

# Reagents trade-supply vendors sell without limit (vials, threads, dyes, bleach, salt): priced at their vendor price
VENDOR_SOLD = {3371, 3372, 8925, 18256, 2320, 2321, 4291, 8343, 14341, 2324, 2604, 2605, 4340, 4341, 4342, 6260,
               6261, 10290, 6217, 2678, 2692, 3713, 159, 1179}

_last = [0.0]


# --------------------------------------------------------------------------- fetch (by hand, polite)

def fah_get(path: str, timeout: int = 90, tries: int = 4):
    for a in range(tries):
        wait = _last[0] + MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()
        req = urllib.request.Request(BASE_URL + path, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504):
                return None
            time.sleep(min(30, 4 * (a + 1)))
        except (OSError, ValueError):
            time.sleep(4 * (a + 1))
    return None


def parse_recipe_book(lua: str) -> dict:
    """AuctionTrendsCharDB.recipes (addon Core/Crafts.lua): list = {[recipeID] = {product, min yield, max yield,
    cooldown 0/1, reagent, qty, ...}} -> {prof: {"level": n, "recipes": {spell: {...}}}}. Alchemy and Tailoring only."""
    out: dict = {}
    for prof in PROFS:
        m = re.search(r'\["%s"\] = \{' % prof, lua)
        if not m:
            continue
        seg = lua[m.end():]
        nxt = re.search(r'\n\["(?:Alchemy|Tailoring|Cooking|First Aid|Enchanting|Blacksmithing|Leatherworking|Engineering|Mining|Herbalism|Skinning|Fishing|Jewelcrafting|Inscription|version)"\] = ', seg)
        seg = seg[:nxt.start()] if nxt else seg
        lv = re.search(r'\["level"\] = (\d+)', seg)
        li = seg.find('["list"] = {')
        if li < 0:
            continue
        body = seg[li + len('["list"] = {'):]
        recs: dict = {}
        for rm in re.finditer(r'\[(\d+)\] = \{([^{}]*)\}', body):
            nums = [int(x) for x in re.findall(r'-?\d+', rm.group(2))]
            if len(nums) < 4:
                continue
            recs[rm.group(1)] = {"product": nums[0], "ymin": nums[1], "ymax": nums[2], "cd": nums[3],
                                 "reagents": [[nums[i], nums[i + 1]] for i in range(4, len(nums) - 1, 2)]}
        out[prof] = {"level": int(lv.group(1)) if lv else None, "recipes": recs}
    return out


def point_row(p: dict) -> list | None:
    lo = p.get("min_unit")
    if not lo:
        return None
    return [p.get("ts", "")[:10], int(lo), int(p.get("median_unit") or lo), int(p.get("p10_unit") or lo), int(p.get("quantity") or 0)]


def slim_item(it: dict) -> dict:
    return {"name": it.get("name"), "cls": it.get("item_class"), "sub": it.get("item_subclass"),
            "sell": int(it.get("sell_price") or 0), "buy": int(it.get("purchase_price") or 0), "q": it.get("quality")}


def fetch(cache: dict, recipes_path: str | None) -> None:
    if recipes_path:
        cache["recipes"] = parse_recipe_book(Path(recipes_path).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n"))
        cache["recipes_captured"] = "addon capture " + datetime.fromtimestamp(Path(recipes_path).stat().st_mtime).strftime("%Y-%m-%d")
    book = cache.get("recipes") or {}
    ids: set[int] = set()
    for prof in book.values():
        for r in prof["recipes"].values():
            ids.add(r["product"])
            ids.update(x[0] for x in r["reagents"])
    try:
        ids.update(int(x["item_id"]) for x in json.load(open(DARKMOON_PATH)).get("items", []))
    except (OSError, ValueError):
        pass
    ids.update(HERB_IDS)
    vend = cache.setdefault("vendor_reagents", {})  # vendor-sold reagents as Forever AH's crafting endpoint prices them
    for pid in (() if vend else (171, 197)):
        off = 0
        while True:
            d = fah_get(f"/houses/{HOUSE_KEY}/crafting?profession={pid}&limit=200&offset={off}", timeout=120)
            rows = (d or {}).get("rows") or []
            for row in rows:
                for rg in row.get("reagents") or []:
                    if rg.get("source") == "vendor" and rg.get("unit_price"):
                        vend[str(rg["item_id"])] = int(rg["unit_price"])
            off += len(rows)
            if not rows or off >= int((d or {}).get("total") or 0):
                break
    print("vendor reagents:", len(vend), flush=True)
    save_cache(cache)
    info = cache.setdefault("items", {})
    hist = cache.setdefault("hist", {})
    known = set((json.load(gzip.open(HIST_PATH)).get("items") or {}).keys())
    try:
        catalog = json.load(open(DATA / "item_catalog.json"))
    except (OSError, ValueError):
        catalog = {}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
    for n, iid in enumerate(sorted(ids)):
        k = str(iid)
        if n % 20 == 0:
            save_cache(cache)
            print("fetch", n, "of", len(ids), flush=True)
        if k in hist or (k in known and k in info and (iid not in VENDOR_SOLD or info[k].get("buy"))):
            continue
        if k not in known:
            d = fah_get(f"/houses/{HOUSE_KEY}/items/{iid}/history?resolution=day&from=2026-11-13T00:00:00Z&to={now}", timeout=60, tries=4)
            if d and isinstance(d.get("item"), dict):
                info[k] = slim_item(d["item"])
                hist[k] = [r for r in (point_row(p) for p in d.get("points") or []) if r]
                continue
        if k not in info and k in catalog:
            c = catalog[k]
            info[k] = {"name": c.get("name"), "cls": None, "sub": c.get("category"), "sell": int(c.get("vendor_sell") or 0),
                       "buy": 0, "q": c.get("quality")}
        if (k not in info or iid in VENDOR_SOLD) and not (info.get(k) or {}).get("buy"):
            d = fah_get(f"/items/{iid}", timeout=30, tries=3)
            if isinstance(d, dict) and d.get("item_id"):
                info[k] = slim_item(d)
    cache["fetched"] = now


def load_cache(path: Path = CACHE_PATH) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cache(c: dict, path: Path = CACHE_PATH) -> None:
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(c, f, separators=(",", ":"))


# --------------------------------------------------------------------------- series

class Market:
    """{item: {day: (lo, med, p10, qty)}} from fah_history plus the cache's extra histories."""

    def __init__(self, fah: dict | None, cache: dict):
        self.s: dict[int, dict[str, tuple]] = {}
        if isinstance(fah, dict):
            import fah_history  # noqa: PLC0415
            for k in (fah.get("items") or {}):
                try:
                    iid = int(k)
                except ValueError:
                    continue
                pts = {d: (p[0], p[1] or p[0], p[2] or p[0], p[3] or 0) for d, p in fah_history.series(fah, iid) if p and p[0]}
                if pts:
                    self.s[iid] = pts
        for k, rows in (cache.get("hist") or {}).items():
            iid = int(k)
            if iid not in self.s:
                self.s[iid] = {r[0]: (r[1], r[2], r[3], r[4]) for r in rows if r and r[1]}
        self.info = {int(k): v for k, v in (cache.get("items") or {}).items()}
        self.vendor = {int(k): v for k, v in (cache.get("vendor_reagents") or {}).items()}
        for iid in VENDOR_SOLD:  # sold by trade-supply vendors: the item's vendor buy price (Forever AH item data)
            buy = int((self.info.get(iid) or {}).get("buy") or 0)
            if buy and iid not in self.vendor:
                self.vendor[iid] = buy
        self.days = sorted({d for s in self.s.values() for d in s})

    def name(self, iid: int) -> str:
        return (self.info.get(iid) or {}).get("name") or str(iid)

    def sell_price(self, iid: int) -> int:
        return int((self.info.get(iid) or {}).get("sell") or 0)

    def buy_cost(self, iid: int, day: str, units: float) -> float | None:
        """Per-unit cost of buying units on day (ladder rule in the module doc); vendor items at vendor price."""
        if iid in self.vendor:
            return float(self.vendor[iid])
        p = (self.s.get(iid) or {}).get(day)
        if not p:
            return None
        lo, med, p10, q = p
        if units <= 1:
            return float(lo)
        if q and units <= max(1.0, LADDER_P10_SHARE * q):
            return float(max(p10, lo))
        if q and units <= LADDER_MED_SHARE * q:
            return float(max(med, lo))
        return None

    def sale(self, iid: int, day: str) -> float | None:
        p = (self.s.get(iid) or {}).get(day)
        if not p:
            return None
        return float(min(p[0] - 1, p[1]))

    tau: dict = {}  # item -> turnover sold/day per listed unit (honest_grade.turnover_ratios(latest.json))

    def qty_series(self, iid: int, d0: str, d1: str) -> list:
        s = self.s.get(iid) or {}
        return [s[d][3] if d in s else None for d in self.days if d0 <= d <= d1]


def decline_rate(m: Market, iid: int, d0: str, d1: str) -> float | None:
    """Units-decline sold/day over [d0, d1] (consecutive days only; None with fewer than 3 pairs)."""
    q = m.qty_series(iid, d0, d1)
    drops = [max(0.0, a - b) for a, b in zip(q, q[1:]) if a is not None and b is not None]
    return sum(drops) / len(drops) if len(drops) >= 3 else None


# --------------------------------------------------------------------------- crafting

def sold_rate(m: Market, iid: int, d0: str, d1: str) -> float | None:
    """Sold/day estimate over [d0, d1]: turnover ratio x median listed units in the window, never below the
    units-decline floor (honest_grade.sold_estimate). The floor alone when the item has no turnover ratio."""
    fl = decline_rate(m, iid, d0, d1)
    tau = m.tau.get(iid)
    qs = [q for q in m.qty_series(iid, d0, d1) if q is not None]
    turn = tau * statistics.median(qs) if tau is not None and qs else None
    vals = [v for v in (fl, turn) if v is not None]
    return max(vals) if vals else None  # honest_grade.sold_estimate: turnover, never below the floor


def craftable_map(book: dict) -> dict[int, dict]:
    """product -> its cooldown-free recipe (own intermediates such as bolts)."""
    out: dict[int, dict] = {}
    for prof in book.values():
        for r in prof["recipes"].values():
            if not r.get("cd") and r["reagents"]:
                out.setdefault(r["product"], r)
    return out


def recipe_cost(m: Market, r: dict, day: str, crafts: float, inter: dict, depth: int = 0) -> tuple[float | None, list]:
    """Reagent cost per craft when making 'crafts' crafts on day, and where each reagent came from."""
    total, used = 0.0, []
    for iid, qty in r["reagents"]:
        units = qty * crafts
        buy = m.buy_cost(iid, day, units)
        own = None
        if depth == 0 and iid in inter and iid not in m.vendor:
            sub = inter[iid]
            yld = (sub["ymin"] + sub["ymax"]) / 2 or 1
            c, _ = recipe_cost(m, sub, day, units / yld, inter, depth + 1)
            own = c / yld if c is not None else None
        opts = [x for x in (buy, own) if x is not None]
        if not opts:
            return None, []
        u = min(opts)
        src = "vendor" if iid in m.vendor else ("craft" if own is not None and (buy is None or own < buy) else "ah")
        used.append([iid, qty, src])
        total += u * qty
    return total, used


def craft_net(m: Market, r: dict, buy_day: str, sell_day: str, crafts: float, inter: dict) -> dict | None:
    cost, used = recipe_cost(m, r, buy_day, crafts, inter)
    sale = m.sale(r["product"], sell_day)
    if cost is None or sale is None or cost <= 0:
        return None
    yld = (r["ymin"] + r["ymax"]) / 2 or 1
    dep = DEP_24H * m.sell_price(r["product"])
    value = yld * (sale * AH_KEEP - dep)
    return {"cost": cost, "sale": sale, "net": value - cost, "roi": (value - cost) / cost, "used": used, "yield": yld}


def day_range(m: Market, d0: str, d1: str) -> list[str]:
    return [d for d in m.days if d0 <= d <= d1]


def next_day(m: Market, iid: int, day: str, max_gap: int = 2) -> str | None:
    s = m.s.get(iid) or {}
    d = date.fromisoformat(day)
    for k in range(1, max_gap + 1):
        x = (d + timedelta(days=k)).isoformat()
        if x in s:
            return x
    return None


def validate_window(last_full: str) -> tuple[str, str]:
    return (date.fromisoformat(TRAIN[1]) + timedelta(days=1)).isoformat(), last_full


def survives(x: dict) -> bool:
    v = x["validate"]
    return (x["train"]["pass"] and not x["cooldown"] and v["days"] >= 4 and v["pos"] / v["days"] >= 0.6
            and (v["mean_net_c"] or 0) > 0 and (x["sold_per_day_train"] or 0) > 0)


def analyze_recipes(m: Market, book: dict, last_full: str) -> list[dict]:
    inter = craftable_map(book)
    vwin = validate_window(last_full)
    rows = []
    for prof, pb in book.items():
        for spell, r in pb["recipes"].items():
            pid = r["product"]
            if not r["reagents"] or pid not in m.s:
                continue
            spd_train = sold_rate(m, pid, TRAIN[0], TRAIN[1])
            spd_recent = sold_rate(m, pid, (date.fromisoformat(last_full) - timedelta(days=14)).isoformat(), last_full)
            n_craft = max(1, min(MAX_CRAFTS_PER_DAY, round(spd_train or 1)))

            def same_day(d0, d1):
                return [(d, x) for d in day_range(m, d0, d1) if (x := craft_net(m, r, d, d, n_craft, inter))]

            pre = same_day("2026-11-13", "2026-12-10")
            tr = same_day(*TRAIN)
            post = same_day(TRAIN[0], last_full)
            herb = [(d, x) for d, x in post if d > HERB_DAY]
            if not tr and not post:
                continue
            tr_pos = sum(1 for _, x in tr if x["net"] > 0)
            tr_roi = statistics.median([x["roi"] for _, x in tr]) if tr else None
            passed = len(tr) >= 4 and tr_pos / len(tr) >= PASS_DAY_SHARE and (tr_roi or 0) >= PASS_MIN_ROI
            wf = []
            for d in day_range(m, *vwin):
                sd = next_day(m, pid, d)
                if not sd or sd > last_full:
                    continue
                x = craft_net(m, r, d, sd, n_craft, inter)
                if x:
                    wf.append((d, x))
            v_pos = sum(1 for _, x in wf if x["net"] > 0)
            v_net = statistics.mean([x["net"] for _, x in wf]) if wf else None
            cap = min(n_craft, spd_train) if spd_train else 0.0
            last = post[-1][1] if post else None
            gap_run = 0
            for _, x in reversed(post):
                if x["roi"] >= 0.20:
                    gap_run += 1
                else:
                    break
            rows.append({
                "prof": prof, "spell": int(spell), "item_id": pid, "name": m.name(pid), "cooldown": bool(r.get("cd")),
                "yield": (r["ymin"] + r["ymax"]) / 2,
                "reagents": [[iid, q, m.name(iid), src] for iid, q, src in (last["used"] if last else [[i, q, "?"] for i, q in r["reagents"]])],
                "sold_per_day": round(spd_recent, 1) if spd_recent is not None else None,
                "sold_per_day_train": round(spd_train, 1) if spd_train is not None else None,
                "crafts_per_day": n_craft,
                "pre_cut": {"days": len(pre), "pos": sum(1 for _, x in pre if x["net"] > 0)},
                "post_cut": {"days": len(post), "pos": sum(1 for _, x in post if x["net"] > 0),
                             "median_net_c": int(statistics.median([x["net"] for _, x in post])) if post else None},
                "post_herb": {"days": len(herb), "pos": sum(1 for _, x in herb if x["net"] > 0),
                              "median_net_c": int(statistics.median([x["net"] for _, x in herb])) if herb else None},
                "train": {"days": len(tr), "pos": tr_pos, "median_roi": round(tr_roi, 3) if tr_roi is not None else None, "pass": passed},
                "validate": {"days": len(wf), "pos": v_pos, "mean_net_c": int(v_net) if v_net is not None else None,
                             "gold_per_day": round((v_net or 0) * cap / 1e4, 2) if wf and cap else 0.0,
                             "total_g": round(sum(x["net"] for _, x in wf) * (cap or 0) / 1e4, 2)},
                "now": {"day": post[-1][0], "cost_c": int(last["cost"]), "sale_c": int(last["sale"]), "net_c": int(last["net"]),
                        "roi": round(last["roi"], 3)} if last else None,
                "gap_run_days": gap_run,
            })
    rows.sort(key=lambda x: (-(x["validate"]["gold_per_day"] or 0), -(x["post_cut"]["median_net_c"] or -10**9)))
    return rows


# --------------------------------------------------------------------------- recovery after shocks / events

def med_window(m: Market, iid: int, d0: str, d1: str, k: int = 1) -> float | None:
    s = m.s.get(iid) or {}
    xs = [s[d][k] for d in day_range(m, d0, d1) if d in s]
    return statistics.median(xs) if xs else None


def recovery_item(m: Market, iid: int, ref: tuple[str, str], after: str, last_full: str) -> dict | None:
    """ref-window median (daily median listing) vs the post-event low (and its day) vs the last 3 days."""
    s = m.s.get(iid) or {}
    base = med_window(m, iid, *ref)
    post = [(d, s[d][1]) for d in day_range(m, after, last_full) if d in s]
    if not base or len(post) < 4:
        return None
    lo_d, lo_v = min(post, key=lambda x: x[1])
    cur = statistics.median([v for _, v in post[-3:]])
    return {"item_id": iid, "name": m.name(iid), "base_c": int(base), "low_c": int(lo_v), "low_day": lo_d,
            "now_c": int(cur), "fall_pct": round(100 * (lo_v / base - 1), 1), "now_vs_base_pct": round(100 * (cur / base - 1), 1),
            "rebound_from_low_pct": round(100 * (cur / lo_v - 1), 1),
            "days_to_low": (date.fromisoformat(lo_d) - date.fromisoformat(after)).days}


def buy_after_test(m: Market, ids: list[int], event_day: str, last_full: str, xs=(1, 3, 5, 7), hs=(5, 10)) -> list[dict]:
    """'Buy X days after the event at that day's p10, sell H days later at that day's lowest - 1c (capped by median),
    x0.95, minus one lost 24h deposit' -- a fixed exit, no hindsight peak. One row per (X, H)."""
    out = []
    for x in xs:
        for h in hs:
            res = []
            for iid in ids:
                s = m.s.get(iid) or {}
                bd = (date.fromisoformat(event_day) + timedelta(days=x)).isoformat()
                sd = (date.fromisoformat(bd) + timedelta(days=h)).isoformat()
                if sd > last_full or bd not in s or sd not in s:
                    continue
                buy = max(s[bd][2], s[bd][0])
                sell = min(s[sd][0] - 1, s[sd][1]) * AH_KEEP - DEP_24H * m.sell_price(iid)
                res.append((sell - buy) / buy)
            if res:
                out.append({"x": x, "h": h, "n": len(res), "wins": sum(1 for r in res if r > 0),
                            "mean_net_pct": round(100 * statistics.mean(res), 1), "median_net_pct": round(100 * statistics.median(res), 1)})
    return out


def hold_to_last(m: Market, ids: list[int], event_day: str, last_full: str, xs=(1, 3, 5, 7)) -> list[dict]:
    """Like buy_after_test, but sold on the last full day (just under that day's cheapest listing, x0.95, minus one
    lost 24h deposit): did buying after the event pay if held into the run-up to the next one?"""
    out = []
    for x in xs:
        bd = (date.fromisoformat(event_day) + timedelta(days=x)).isoformat()
        h = (date.fromisoformat(last_full) - date.fromisoformat(bd)).days
        if h > 0:
            out += [dict(r, x=x) for r in buy_after_test(m, ids, event_day, last_full, xs=(x,), hs=(h,))]
    return out


def recovery_summary(rows: list[dict]) -> dict:
    if not rows:
        return {}
    return {"items": len(rows), "median_fall_pct": round(statistics.median([r["fall_pct"] for r in rows]), 1),
            "median_now_vs_base_pct": round(statistics.median([r["now_vs_base_pct"] for r in rows]), 1),
            "median_rebound_pct": round(statistics.median([r["rebound_from_low_pct"] for r in rows]), 1),
            "median_days_to_low": statistics.median([r["days_to_low"] for r in rows]),
            "recovered_to_base": sum(1 for r in rows if r["now_vs_base_pct"] >= -5)}


CONSUMABLE_WORDS = ("Flask", "Elixir", "Potion", "Oil", "Draught", "Philter", "Juju", "Restorative")


def is_consumable(m: Market, iid: int) -> bool:
    it = m.info.get(iid) or {}
    if it.get("cls"):
        return it["cls"] == "Consumable"
    return any(w in (it.get("name") or "") for w in CONSUMABLE_WORDS)


def analyze_recovery(m: Market, book: dict, last_full: str) -> dict:
    herbs = [i for i in HERB_IDS if i in m.s]
    try:
        cards = [int(x["item_id"]) for x in json.load(open(DARKMOON_PATH)).get("items", []) if x.get("kind") == "card"]
    except (OSError, ValueError):
        cards = []
    cards = [c for c in cards if c in m.s]
    alch = book.get("Alchemy", {}).get("recipes", {})
    cons = sorted({r["product"] for r in alch.values() if not r.get("cd") and r["product"] in m.s and is_consumable(m, r["product"])})
    hr = [x for x in (recovery_item(m, i, ("2026-12-10", "2026-12-16"), HERB_DAY, last_full) for i in herbs) if x]
    cr = [x for x in (recovery_item(m, i, ("2026-12-07", "2026-12-13"), "2026-12-14", last_full) for i in cards) if x]
    rr = [x for x in (recovery_item(m, i, RAID_PEAK, "2026-12-12", last_full) for i in cons) if x]
    return {
        "herb_crash": {"event": "Dec 17 double herbs", "ref": "median listing Dec 10-16", "instances": 1,
                       "summary": recovery_summary(hr), "items": sorted(hr, key=lambda r: r["fall_pct"]),
                       "buy_after": buy_after_test(m, herbs, HERB_DAY, last_full)},
        "darkmoon_after": {"event": "December faire ended Dec 13", "ref": "median listing Dec 7-13", "instances": 1,
                           "summary": recovery_summary(cr), "items": sorted(cr, key=lambda r: r["fall_pct"]),
                           "buy_after": buy_after_test(m, cards, FAIRE_END, last_full),
                           # held until the last full day (the run-up to the next faire), same pricing
                           "hold_to_last": hold_to_last(m, cards, FAIRE_END, last_full, xs=(1, 3, 5, 7))},
        "raid_peak": {"event": "raid-opening peak Dec 9-11", "ref": "median listing Dec 9-11", "instances": 1,
                      "summary": recovery_summary(rr), "items": sorted(rr, key=lambda r: r["fall_pct"]),
                      "buy_after": buy_after_test(m, cons, "2026-12-11", last_full)},
    }


# --------------------------------------------------------------------------- verdicts / card

def g(c) -> str:
    if c is None:
        return "—"
    v = c / 1e4
    if 0 < abs(v) < 0.01:
        return f"{c / 100:.1f}s"  # copper margins: show silver, not 0.00g
    return f"{v:.2f}g" if abs(v) < 10 else f"{v:.1f}g"


def verdicts(r: dict) -> list[dict]:
    rows, surv = r["recipes"], r["survivors"]
    gpd = round(sum(x["validate"]["gold_per_day"] for x in surv), 2)
    vw = r["split"]["validate"]
    out = [{"title": "Craft-to-sell (buy mats, craft, list next day)",
            "edge": (f"yes, small: {len(surv)} recipe{'s' if len(surv) != 1 else ''}" if surv else "no"),
            "text": (f"{len(surv)} of {sum(1 for x in rows if not x['cooldown'])} known cooldown-free recipes picked on Dec 12-20 also paid on "
                     f"{vw[0][5:]}→{vw[1][5:]} (next-day sale, fees, one lost deposit per unit), about {gpd:g}g/day in total "
                     "when capped by the sold/day estimate." if surv else
                     "No known cooldown-free recipe passed both the train and validate windows after fees.")}]
    for key, title in (("herb_crash", "Herbs after the Dec 17 crash"), ("darkmoon_after", "Darkmoon cards after the faire"),
                       ("raid_peak", "Raid consumables after the Dec 9-11 peak")):
        rec = r["recovery"][key]
        s = rec["summary"] or {}
        ba = rec["buy_after"]
        best = max(ba, key=lambda b: b["mean_net_pct"]) if ba else None
        paid = bool(best and best["mean_net_pct"] > 0 and best["wins"] / best["n"] > 0.5)
        hl = next((b for b in rec.get("hold_to_last") or [] if b["x"] == 3), None)
        held = bool(hl and hl["median_net_pct"] > 0 and hl["wins"] / hl["n"] > 0.5)
        edge = "paid once, unproven" if paid else ("paid once if held, unproven" if held else "no")
        out.append({"title": title, "edge": edge,
                    "text": (f"{s.get('items', 0)} items: low {s.get('median_fall_pct', 0)}% vs before, about {s.get('median_days_to_low', 0):g} days after; "
                             f"now {s.get('median_now_vs_base_pct', 0)}% vs before ({s.get('recovered_to_base', 0)} back within 5%). "
                             + (f"Best fixed rule: buy day +{best['x']}, sell {best['h']} days later: {best['wins']}/{best['n']} won, mean {best['mean_net_pct']}% net. " if best else "")
                             + (f"Held to {r['data_through'][5:]}: buy day +{hl['x']}, {hl['wins']}/{hl['n']} won, median {hl['median_net_pct']}%, mean {hl['mean_net_pct']}% net. "
                                if (hl := next((b for b in rec.get("hold_to_last") or [] if b["x"] == 3), None)) else "")
                             + "One event only, so not a trusted rule.")})
    return out


def render_card(cr: dict | None) -> str:
    """Stats tab: compact "Crafting edges" card (data/craft_research.json). '' when missing."""
    if not isinstance(cr, dict) or not isinstance(cr.get("verdicts"), list):
        return ""
    surv = [x for x in cr.get("survivors") or [] if x.get("now")]
    body = "".join(
        f'<tr><td>{_esc(x["name"])}</td><td>{g(x["now"]["cost_c"])}</td><td>{g(x["now"]["sale_c"])}</td><td>{g(x["validate"]["mean_net_c"])}</td>'
        f'<td>{round(x["sold_per_day"]) if x["sold_per_day"] is not None else "—"}</td><td>{x["validate"]["pos"]}/{x["validate"]["days"]}</td>'
        f'<td>{x["validate"]["gold_per_day"]:g}g</td></tr>' for x in surv[:8])
    tbl = (f'<div class="tbl-wrap"><table class="data static-sort" id="cr-table"><thead><tr><th>Recipe</th><th>Mats now</th><th>Sells ~</th>'
           f'<th>Net/craft</th><th>Sold/day</th><th>Days +</th><th>g/day</th></tr></thead><tbody>{body}</tbody></table></div>'
           if body else '<p class="empty">No recipe you know passed both windows after fees.</p>')
    vs = "".join(f'<li><b>{_esc(v["title"])}:</b> <span class="{"prof-tag" if v["edge"].startswith(("yes", "paid")) else "muted"}">{_esc(v["edge"])}</span> '
                 f'<span class="small">{_esc(v["text"])}</span></li>' for v in cr["verdicts"])
    sp, sk = cr.get("split") or {}, cr.get("skill") or {}
    tr, va = sp.get("train") or ["", ""], sp.get("validate") or ["", ""]
    return (f'<div class="card" id="craft-edges"><h3 class="card-h">Crafting edges</h3>{tbl}<ul class="small">{vs}</ul>'
            f'<p class="muted small">Recipes you know (Alchemy {_esc(str(sk.get("Alchemy", "?")))}, Tailoring {_esc(str(sk.get("Tailoring", "?")))}), no cooldowns. '
            f'Mats bought off the day\'s listings (p10 or median by depth, vendor items at vendor price), sold the next day just under the '
            f'cheapest listing, 5% cut and one lost 24h deposit per unit. Picked on {_esc(str(tr[0])[5:])}→{_esc(str(tr[1])[5:])}, '
            f'checked on {_esc(str(va[0])[5:])}→{_esc(str(va[1])[5:])}. Net/craft and Days + are the check window; g/day is capped by '
            f'sold/day (Forever AH removals minus units listed, never below the drop in listed units) and at {MAX_CRAFTS_PER_DAY} crafts/day. '
            f'Cooldown recipes (Mooncloth, Arcanite Bar, Essence of Earth) are left out. '
            f'Some crafted gear has no vendor price on record, so its lost deposit may be understated. Data through {_esc(cr.get("data_through") or "—")}.</p></div>')


def analyze(cache: dict, fah: dict | None, today: str | None = None) -> dict:
    m = Market(fah, cache)
    try:
        import honest_grade  # noqa: PLC0415
        latest = json.loads(LATEST_PATH.read_text(encoding="utf-8")) if LATEST_PATH.exists() else {}
        m.tau = honest_grade.turnover_ratios(latest)
        # Crafted items are often missing from the market rows (or lack quantity / sold/day there); the crafting
        # rows carry Forever AH's sold/day, and the listed units come from the daily history's last day.
        spd: dict[int, float] = {}
        for rows in ((latest.get("crafting") or {}).values() if isinstance(latest.get("crafting"), dict) else []):
            for row in rows or []:
                iid = ((row or {}).get("item") or {}).get("item_id")
                if isinstance(iid, int) and isinstance(row.get("sold_per_day"), (int, float)):
                    spd.setdefault(iid, float(row["sold_per_day"]))
        for row in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
            if isinstance(row, dict) and isinstance(row.get("item_id"), int) and isinstance(row.get("sold_per_day"), (int, float)): 
                spd.setdefault(row["item_id"], float(row["sold_per_day"]))
        for iid, v in spd.items():
            if iid in m.tau or iid not in m.s or not m.s[iid]:
                continue
            listed = m.s[iid][max(m.s[iid])][3]
            t = honest_grade.turnover_ratio(v, listed)
            if t is not None:
                m.tau[iid] = t
    except Exception:  # noqa: BLE001  (no latest.json or older honest_grade: floor only)
        m.tau = {}
    try:  # names: the catalog fills items whose history came from fah_history (no item info fetched)
        cat = json.loads(CATALOG_PATH.read_text(encoding="utf-8")) if CATALOG_PATH.exists() else {}
        for k, c in (cat.items() if isinstance(cat, dict) else []):
            if isinstance(c, dict) and c.get("name") and str(k).isdigit() and not (m.info.get(int(k)) or {}).get("name"):
                m.info.setdefault(int(k), {}).update(name=c["name"])
                if not m.info[int(k)].get("sell") and c.get("vendor_sell"):
                    m.info[int(k)]["sell"] = int(c["vendor_sell"])
    except (OSError, ValueError):
        pass
    book = cache.get("recipes") or {}
    today = today or datetime.now(timezone.utc).date().isoformat()
    last_full = max((d for d in m.days if d < today), default=m.days[-1] if m.days else TRAIN[1])
    recipes = analyze_recipes(m, book, last_full)
    surv = [x for x in recipes if survives(x)]
    gaps = [{"name": x["name"], "item_id": x["item_id"], "days": x["gap_run_days"], "roi": x["now"]["roi"] if x["now"] else None,
             "sold_per_day": x["sold_per_day"]} for x in recipes if x["gap_run_days"] >= 5 and not x["cooldown"]]
    r = {"version": VERSION, "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "data_through": last_full,
         "house": "us-111", "skill": {p: (book.get(p) or {}).get("level") for p in PROFS},
         "recipes_source": cache.get("recipes_captured", "addon capture"),
         "split": {"train": list(TRAIN), "validate": list(validate_window(last_full))},
         "method": {"cost": "ladder: <=10% of listed units at p10, <=50% at median, vendor reagents at vendor price, own bolts at craft cost",
                    "sale": "next day's lowest - 1c (capped by median) x 0.95", "deposit": "one lost 24h deposit (60% of vendor sell) per unit",
                    "sold_per_day": "turnover estimate (Forever AH removals/day minus units listed, x listed units), never below the units-decline floor"},
         "recipes": recipes, "survivors": surv, "persistent_gaps": gaps,
         "recovery": analyze_recovery(m, book, last_full)}
    r["verdicts"] = verdicts(r)
    return r


def main(argv: list[str]) -> int:
    cache = load_cache()
    if "--fetch" in argv:
        rp = argv[argv.index("--recipes") + 1] if "--recipes" in argv else None
        fetch(cache, rp)
        save_cache(cache)
        print("cache:", len(cache.get("items", {})), "items,", len(cache.get("hist", {})), "extra histories,",
              {p: len(v["recipes"]) for p, v in (cache.get("recipes") or {}).items()}, "recipes")
    fah = json.load(gzip.open(HIST_PATH)) if HIST_PATH.exists() else None
    r = analyze(cache, fah)
    OUT_PATH.write_text(json.dumps(r, indent=1), encoding="utf-8")
    for v in r["verdicts"]:
        print("-", v["title"], "|", v["edge"], "|", v["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
