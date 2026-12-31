#!/usr/bin/env python3
"""Repeatable auction-house patterns tested on WoW CLASSIC (Era / Hardcore / SoD) daily history, then checked on Forever.

Data: data/classic_cache.json.gz from scripts/classic_fetch.py (public wowauctions.net API, no key). The open history only
starts 2026-11-10, so every calendar event (one Darkmoon Faire, Winter Veil) has ONE instance in time; what repeats is the
market: ~60 independent Classic auction houses (30 busiest Era/HC/SoD realms x Alliance/Horde) plus 16 Forever ones.

PRE-REGISTERED RULES (fixed before grading; nothing tuned on the validate half):
  dmf_prefaire_d7   buy one of each Darkmoon card 7 days before the faire opens, sell at the WORST daily low of the
                    faire's listing days (opening+1 .. end)
  dmf_prefaire_d2   same, bought 2 days before
  dmf_postfaire     buy right after the previous faire ended (end+2 days), sell as above at the next faire
  dmf_decks_d7      the four decks, bought 7 days before
  dmf_turnins_d7    turn-in goods (paws, pelts, plumes, gizmos, armor kits ...), bought 7 days before
  raid_open_d7/eve  raid consumables bought 7 days / 1 day before a raid opening, sold at the worst low of open..open+2
                    (Forever only: no raid opened on Classic in the data window)
  dow               consumables/materials: buy on the weekday that was cheapest on TRAIN weeks, sell on the dearest
                    weekday in the following 7 days
  winter_veil       consumables/materials bought the day before Winter Veil, sold at the median low of its 2nd week
  crash_recovery    a >=40% crash vs the prior 14-day median that persists a 2nd day: buy on day 2, sell on the first day
                    within 14 days back at >=90% of the pre-crash median, else at day 14
  meanrev_X         liquid items (data on >=85% of days, median >= 20s): buy when the low is X% (20/30/40) under the prior
                    14-day median, sell at the first day within 7 back at >=97% of that median, else at day 7
FEES: 5% AH cut on the sale, one lost 24h deposit per unit (60% of vendor price; 25%-of-buy proxy when unknown),
sell = that day's lowest listing - 1c (you must be the cheapest). Buy = that day's lowest listing.
SPLIT: Alliance houses = TRAIN, Horde houses = VALIDATE for single-event rules (no EU Classic realm has real data); for repeating rules, signals before 2026-12-14 =
TRAIN, from 2026-12-14 = VALIDATE. Stats: honest_grade.class_stats (n, wins, Wilson LB, mean net, ex-best) + a 95%
bootstrap CI of the mean net (clustered by auction house so one realm's quirks cannot fake an edge).
VERDICT: holds on Classic when BOTH halves have mean net > 0, the clustered CI low > 0 and win rate > 50%.
"""
from __future__ import annotations

import gzip
import html
import json
import random
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import honest_grade as hg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CACHE = DATA / "classic_cache.json.gz"
OUT = DATA / "classic_patterns.json"
MY_HOUSE = "pve-forever-us|alliance"  # us-111: US PvE Alliance

FAIRES = {"nov": ("2026-11-09", "2026-11-15"), "dec": ("2026-12-07", "2026-12-13"), "jan": ("2027-01-04", "2027-01-10")}
FOREVER_TURNINS = {"dec": "2026-12-09"}  # Forever: deck turn-ins went live Dec 9 (Classic: from opening day)
RAID_OPEN = "2026-12-09"  # Forever's first raids (Classic Era: none in the window)
WV = ("2026-12-15", "2027-01-02")
SPLIT_DAY = "2026-12-14"
RAID_CONSUMABLES = {13444, 13446, 13512, 13510, 13511, 13452, 13457, 13454, 9206, 20007, 5634, 3387, 13459, 13458, 12820,
                    9264, 21546, 12404, 20749, 20748, 13445, 9187, 3825, 13447, 20004, 13442, 18253, 13456}
SEED = 72


def D(s: str) -> date:
    return date.fromisoformat(s)


def sh(s: str, n: int) -> str:
    return (D(s) + timedelta(days=n)).isoformat()


def days_between(a: str, b: str) -> list[str]:
    return [sh(a, i) for i in range((D(b) - D(a)).days + 1)]


# ------------------------------------------------------------------ data


def load(path: Path = CACHE) -> dict:
    return json.loads(gzip.decompress(path.read_bytes()))


def lows(rows: list) -> dict[str, int]:
    """day -> lowest listing (copper); rows [day, min_buyout, avg, qty, scans]. Drops zero/absent lows."""
    return {r[0]: int(r[1]) for r in rows if r and isinstance(r[1], (int, float)) and r[1] > 0}


def is_real(lo: dict[str, int]) -> bool:
    """False for carried-forward placeholder series: most wowauctions.net Classic realms repeat one identical value every
    day (the same number on unrelated realms), which would grade every trade as buy == sell. A real series changes on at
    least 30% of its days."""
    if len(lo) < 10:
        return False
    v = [lo[d] for d in sorted(lo)]
    changes = sum(1 for a, b in zip(v, v[1:]) if a != b)
    return changes >= 0.3 * (len(v) - 1)


def vendor_prices() -> dict[str, int]:
    out = {}
    try:
        cat = json.loads((DATA / "item_catalog.json").read_text())
        for k, v in cat.items():
            vs = (v or {}).get("vendor_sell")
            if isinstance(vs, (int, float)) and vs > 0:
                out[str(k)] = int(vs)
    except Exception:  # noqa: BLE001
        pass
    for it in (json.loads((DATA / "darkmoon_baseline.json").read_text()).get("items") or []) if (DATA / "darkmoon_baseline.json").exists() else []:
        if it.get("vendor_c"):
            out[str(it["item_id"])] = int(it["vendor_c"])
    return out


VENDOR: dict[str, int] = {}


def net(buy: int, sell_low: int, iid: str) -> int:
    """Fair net copper of one unit: sold 1c under the sell day's lowest listing, 5% cut, one lost 24h deposit."""
    dep = hg.deposit_24h(buy, VENDOR.get(str(iid)))
    return int(round((sell_low - 1) * hg.AH_KEEP - buy - dep))


def region(ah: str) -> str:
    """Split key for single-event rules: TRAIN = Alliance houses, VALIDATE = Horde houses. (The plan was US = train,
    EU = validate, but no EU Classic realm has real data in the open source, so the split moved to faction, fixed before
    grading.)"""
    return "us" if ah.endswith("|alliance") else "eu"


# ------------------------------------------------------------------ stats


def boot_ci(groups: dict[str, list[int]], reps: int = 2000) -> tuple[float | None, float | None]:
    """95% CI of the mean net (gold), resampling whole auction houses (cluster bootstrap)."""
    keys = [k for k, v in groups.items() if v]
    if len(keys) < 3:
        return None, None
    rnd = random.Random(SEED)
    means = []
    for _ in range(reps):
        s = c = 0
        for _k in range(len(keys)):
            v = groups[keys[rnd.randrange(len(keys))]]
            s += sum(v)
            c += len(v)
        means.append(s / c / 1e4 if c else 0)
    means.sort()
    return round(means[int(0.025 * reps)], 2), round(means[int(0.975 * reps)], 2)


def summarize(trades: list[tuple[str, int]]) -> dict:
    """trades: (auction house, net copper)."""
    st = hg.class_stats([t[1] for t in trades])
    g = defaultdict(list)
    for ah, v in trades:
        g[ah].append(v)
    lo, hi = boot_ci(g)
    st.update(ci_lo=lo, ci_hi=hi, houses=len(g), median_g=round(statistics.median([t[1] for t in trades]) / 1e4, 2) if trades else None,
              proven=hg.is_proven(st))
    return st


def holds(st: dict | None) -> bool:
    return bool(st and st.get("n", 0) >= 8 and (st.get("mean_g") or 0) > 0 and (st.get("ci_lo") or -1) > 0 and (st.get("wr") or 0) > 0.5)


# ------------------------------------------------------------------ rules


def rule_event(series: dict, ahs: list[str], ids: list[str], buy_day: str, sell_days: list[str], worst: bool = True) -> list[tuple[str, int]]:
    out = []
    for ah in ahs:
        for iid in ids:
            lo = series.get(ah, {}).get(iid)
            if not lo or buy_day not in lo:
                continue
            sl = [lo[d] for d in sell_days if d in lo]
            if not sl:
                continue
            sell = min(sl) if worst else int(statistics.median(sl))
            out.append((ah, net(lo[buy_day], sell, iid)))
    return out


def faire_sell_days(key: str, forever: bool) -> list[str]:
    start, end = FAIRES[key]
    first = sh(FOREVER_TURNINS.get(key, start), 1) if forever else sh(start, 1)
    return days_between(first, end)


def timing_curve(series: dict, ahs: list[str], ids: list[str], key: str = "dec") -> list[dict]:
    """Median (across house x card) price index by day relative to the faire start; index = low / that series' median
    low over Nov 16 .. Dec 20 (everything after the November faire through a week after December's)."""
    start, _ = FAIRES[key]
    byday = defaultdict(list)
    for ah in ahs:
        for iid in ids:
            lo = series.get(ah, {}).get(iid)
            if not lo:
                continue
            base = [v for d, v in lo.items() if "2026-11-16" <= d <= "2026-12-20"]
            if len(base) < 10:
                continue
            m = statistics.median(base)
            for d, v in lo.items():
                off = (D(d) - D(start)).days
                if -24 <= off <= 14:
                    byday[off].append(v / m)
    return [{"offset": o, "index": round(statistics.median(v), 3), "n": len(v)} for o, v in sorted(byday.items()) if len(v) >= 10]


def rule_dow(series: dict, ahs: list[str], ids: list[str], buy_wd: int | None = None, sell_wd: int | None = None):
    """Returns (profile by weekday on TRAIN, chosen buy/sell weekday, trades train, trades validate)."""
    prof = defaultdict(list)
    for ah in ahs:
        for iid in ids:
            lo = series.get(ah, {}).get(iid)
            if not lo or len(lo) < 20:
                continue
            ds = sorted(lo)
            for d in ds:
                if d >= SPLIT_DAY:
                    continue
                win = [lo[x] for x in days_between(sh(d, -3), sh(d, 3)) if x in lo]
                if len(win) >= 5:
                    prof[D(d).weekday()].append(lo[d] / statistics.median(win) - 1)
    profile = {wd: round(statistics.mean(v) * 100, 2) for wd, v in sorted(prof.items()) if v}
    if buy_wd is None and profile:
        buy_wd = min(profile, key=profile.get)
        sell_wd = max(profile, key=profile.get)
    tr, va = [], []
    for ah in ahs:
        for iid in ids:
            lo = series.get(ah, {}).get(iid)
            if not lo:
                continue
            for d in sorted(lo):
                if D(d).weekday() != buy_wd:
                    continue
                gap = (sell_wd - buy_wd) % 7 or 7
                sd = sh(d, gap)
                if sd not in lo:
                    continue
                (va if d >= SPLIT_DAY else tr).append((ah, net(lo[d], lo[sd], iid)))
    return profile, buy_wd, sell_wd, tr, va


def rule_crash(series: dict, ahs: list[str], ids: list[str]):
    tr, va = [], []
    for ah in ahs:
        for iid in ids:
            lo = series.get(ah, {}).get(iid)
            if not lo:
                continue
            ds = sorted(lo)
            skip_until = ""
            for i, d in enumerate(ds):
                if d <= skip_until:
                    continue
                prior = [lo[x] for x in days_between(sh(d, -14), sh(d, -1)) if x in lo]
                if len(prior) < 8:
                    continue
                m = statistics.median(prior)
                d2 = sh(d, 1)
                if not (lo[d] <= 0.6 * m and d2 in lo and lo[d2] <= 0.7 * m):
                    continue
                buy = lo[d2]
                exit_low = None
                for k in range(1, 15):
                    x = sh(d2, k)
                    if x in lo and lo[x] >= 0.9 * m:
                        exit_low = lo[x]
                        break
                if exit_low is None:
                    later = [lo[x] for x in days_between(sh(d2, 12), sh(d2, 14)) if x in lo]
                    if not later:
                        continue
                    exit_low = later[-1]
                (va if d >= SPLIT_DAY else tr).append((ah, net(buy, exit_low, iid)))
                skip_until = sh(d2, 14)
    return tr, va


def liquid(lo: dict[str, int], first: str, last: str) -> bool:
    span = (D(last) - D(first)).days + 1
    return len([d for d in lo if first <= d <= last]) >= 0.85 * span and statistics.median(lo.values()) >= 2000


def band(c: float) -> str:
    return "under 1g" if c < 1e4 else ("1-10g" if c < 1e5 else "10g+")


def rule_meanrev(series: dict, ahs: list[str], items: dict, x: float, hold: int = 7):
    tr, va = [], []
    by_cat = defaultdict(list)
    by_band = defaultdict(list)
    for ah in ahs:
        for iid, meta in items.items():
            lo = series.get(ah, {}).get(iid)
            if not lo or len(lo) < 20:
                continue
            ds = sorted(lo)
            if not liquid(lo, ds[0], ds[-1]):
                continue
            skip_until = ""
            for d in ds:
                if d <= skip_until:
                    continue
                prior = [lo[k] for k in days_between(sh(d, -14), sh(d, -1)) if k in lo]
                if len(prior) < 10:
                    continue
                m = statistics.median(prior)
                if lo[d] > (1 - x) * m:
                    continue
                exit_low = None
                for k in range(1, hold + 1):
                    y = sh(d, k)
                    if y in lo and lo[y] >= 0.97 * m:
                        exit_low = lo[y]
                        break
                if exit_low is None:
                    y = sh(d, hold)
                    if y not in lo:
                        cands = [lo[z] for z in days_between(sh(d, hold - 2), sh(d, hold)) if z in lo]
                        if not cands:
                            continue
                        exit_low = cands[-1]
                    else:
                        exit_low = lo[y]
                t = (ah, net(lo[d], exit_low, iid))
                (va if d >= SPLIT_DAY else tr).append(t)
                by_cat[meta["group"]].append(t)
                by_band[band(m)].append(t)
                skip_until = sh(d, hold)
    return tr, va, by_cat, by_band


# ------------------------------------------------------------------ run


def split_halves(trades_us_eu: list[tuple[str, int]]):
    return [t for t in trades_us_eu if region(t[0]) == "us"], [t for t in trades_us_eu if region(t[0]) == "eu"]


def pattern_row(pid: str, name: str, family: str, tr, va, forever, mine, note: str = "", rule: str = "") -> dict:
    s_tr, s_va = summarize(tr), summarize(va)
    s_all = summarize(tr + va)
    s_fv, s_me = summarize(forever), summarize(mine)
    classic_ok = holds(s_tr) and holds(s_va)
    if not tr and not va:
        verdict = "untestable on Classic (no instance in the open data)"
    elif classic_ok:
        verdict = "holds on Classic"
    elif (s_all.get("mean_g") or 0) > 0 and (s_all.get("wr") or 0) > 0.5:
        verdict = "positive on Classic but not reliable (fails one half or the confidence check)"
    else:
        verdict = "fails on Classic"
    if s_fv.get("n", 0) < 8:
        fv = "too few Forever trades"
    elif (s_fv.get("mean_g") or 0) > 0 and (s_fv.get("wr") or 0) > 0.5 and (s_fv.get("ci_lo") or -1) > 0:
        fv = "agrees"
    elif (s_fv.get("mean_g") or 0) > 0:
        fv = "weakly agrees (positive, not reliable)"
    else:
        fv = "disagrees"
    return {"id": pid, "name": name, "family": family, "rule": rule, "classic": {"train": s_tr, "validate": s_va, "all": s_all},
            "forever": s_fv, "my_house": s_me, "verdict": verdict, "classic_holds": classic_ok, "forever_agrees": fv, "note": note}


def analyze(cache: dict) -> dict:
    global VENDOR
    VENDOR = vendor_prices()
    series, dropped = {}, 0
    for ah, its in cache["series"].items():
        for iid, rows in its.items():
            lo = lows(rows)
            if is_real(lo):
                series.setdefault(ah, {})[iid] = lo
            else:
                dropped += 1
    kinds = cache["realms"]
    items = cache["items"]
    classic = [ah for ah, k in kinds.items() if k != "forever" and ah in series]
    forever = [ah for ah, k in kinds.items() if k == "forever" and ah in series]
    ids = lambda grp: [k for k, v in items.items() if v["group"] == grp]  # noqa: E731
    cards = [k for k, v in items.items() if v["group"] == "card" and "Deck" not in v["name"]]
    decks = [k for k, v in items.items() if v["group"] == "card" and "Deck" in v["name"]]
    cons, mats, turn = ids("consumable"), ids("material"), ids("turnin")
    raid = [k for k in cons if int(k) in RAID_CONSUMABLES]
    mine = [MY_HOUSE] if MY_HOUSE in series else []
    pats = []

    def ev(ahs, idl, buy, key, forever_flag, worst=True):
        return rule_event(series, ahs, idl, buy, faire_sell_days(key, forever_flag), worst)

    start = FAIRES["dec"][0]
    for pid, label, idl, buy in (("dmf_prefaire_d7", "Darkmoon cards, buy 7 days before the faire", cards, sh(start, -7)),
                                 ("dmf_prefaire_d2", "Darkmoon cards, buy 2 days before the faire", cards, sh(start, -2)),
                                 ("dmf_postfaire", "Darkmoon cards, buy right after the previous faire ends", cards, sh(FAIRES["nov"][1], 2)),
                                 ("dmf_decks_d7", "Darkmoon decks, buy 7 days before", decks, sh(start, -7)),
                                 ("dmf_turnins_d7", "Faire turn-in goods, buy 7 days before", turn, sh(start, -7))):
        tr, va = split_halves(ev(classic, idl, buy, "dec", False))
        fv = ev(forever, idl, buy, "dec", True)
        me = ev(mine, idl, buy, "dec", True)
        pats.append(pattern_row(pid, label, "darkmoon", tr, va, fv, me, rule=f"buy {buy}, sell at the worst daily low of the faire's listing days"))
    for pid, label, off in (("dmf_d7_spread", "Darkmoon cards, buy 7 days before, sell across the faire (typical day)", 7),
                            ("dmf_d2_spread", "Darkmoon cards, buy 2 days before, sell across the faire (typical day)", 2)):
        buy = sh(start, -off)
        tr, va = split_halves(ev(classic, cards, buy, "dec", False, worst=False))
        fv = ev(forever, cards, buy, "dec", True, worst=False)
        me = ev(mine, cards, buy, "dec", True, worst=False)
        pats.append(pattern_row(pid, label, "darkmoon", tr, va, fv, me, rule=f"buy {buy}, sell at the MEDIAN daily low of the faire's listing days (list a few at a time over several days)"))
    curve_c = timing_curve(series, classic, cards)
    curve_f = timing_curve(series, forever, cards)

    # raid opening: Forever only (cross-realm); Classic Era had no raid release in the window
    for pid, label, buy in (("raid_open_d7", "Raid consumables, buy a week before a raid opens", sh(RAID_OPEN, -7)),
                            ("raid_open_eve", "Raid consumables, buy the night before a raid opens", sh(RAID_OPEN, -1))):
        sell = days_between(RAID_OPEN, sh(RAID_OPEN, 2))
        fv = rule_event(series, forever, raid, buy, sell)
        me = rule_event(series, mine, raid, buy, sell)
        pats.append(pattern_row(pid, label, "raid", [], [], fv, me, note="No raid or phase opened on Classic Era/HC/SoD in the open data window; tested across the 16 Forever auction houses instead.",
                                rule=f"buy {buy}, sell at the worst daily low of {sell[0]}..{sell[-1]}"))

    prof, bwd, swd, tr, va = rule_dow(series, classic, cons + mats)
    _, _, _, ftr, fva = rule_dow(series, forever, cons + mats, bwd, swd)
    _, _, _, mtr, mva = rule_dow(series, mine, cons + mats, bwd, swd)
    wdn = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    pats.append(pattern_row("dow", f"Consumables & materials: buy {wdn[bwd] if bwd is not None else '?'}, sell {wdn[swd] if swd is not None else '?'}", "weekly",
                            tr, va, ftr + fva, mtr + mva, rule="weekdays picked on Classic TRAIN weeks (before Dec 14)",
                            note="Weekday price index on Classic (avg % vs the surrounding week): " + ", ".join(f"{wdn[k]} {v:+.1f}%" for k, v in prof.items())))
    wv_sell = days_between(sh(WV[0], 7), sh(WV[0], 13))
    tr, va = split_halves(rule_event(series, classic, cons + mats, sh(WV[0], -1), wv_sell, worst=False))
    fv = rule_event(series, forever, cons + mats, sh(WV[0], -1), wv_sell, worst=False)
    me = rule_event(series, mine, cons + mats, sh(WV[0], -1), wv_sell, worst=False)
    pats.append(pattern_row("winter_veil", "Holiday (Winter Veil): buy consumables & mats the day before, sell in week 2", "holiday", tr, va, fv, me,
                            note="Only Winter Veil falls in the data; Lunar Festival and Love is in the Air have no instance to test.",
                            rule=f"buy {sh(WV[0], -1)}, sell at the median low of {wv_sell[0]}..{wv_sell[-1]}"))
    tr, va = rule_crash(series, classic, cons + mats + turn + cards)
    ftr, fva = rule_crash(series, forever, cons + mats + turn + cards)
    mtr, mva = rule_crash(series, mine, cons + mats + turn + cards)
    cx_tr, cx_va = rule_crash(series, forever, cons + mats + turn)
    sx = summarize(cx_tr + cx_va)
    row = pattern_row("crash_recovery", "Buy after a 40%+ crash, sell on recovery", "shock", tr, va, ftr + fva, mtr + mva,
                      rule="crash on 2 days in a row vs the prior 14-day median; buy day 2; exit back at 90% of that median or on day 14",
                      note=(f"Classic: only {len(tr) + len(va)} crashes on the 3 real Classic houses. Forever without Darkmoon cards: {sx.get('n')} trades, "
                            f"{(sx.get('wr') or 0) * 100:.0f}% won, {sx.get('mean_g') or 0:+.2f}g avg, median {sx.get('median_g') or 0:+.2f}g."))
    row["forever_ex_cards"] = sx
    if (sx.get("mean_g") or 0) <= 0.05:
        row["forever_agrees"] = "only through Darkmoon cards (the faire effect); fails without them"
    pats.append(row)
    mr_detail = {}
    for x in (0.2, 0.3, 0.4):
        tr, va, bc, bb = rule_meanrev(series, classic, items, x)
        ftr, fva, _, _ = rule_meanrev(series, forever, items, x)
        mtr, mva, _, _ = rule_meanrev(series, mine, items, x)
        pid = f"meanrev_{int(x * 100)}"
        pats.append(pattern_row(pid, f"Liquid items {int(x * 100)}% under their 14-day median, sell at the median within 7 days", "meanrev", tr, va, ftr + fva, mtr + mva,
                                rule=f"buy when the low <= {1 - x:.0%} of the prior 14-day median; exit at >= 97% of it or on day 7"))
        _, _, fbc, _ = rule_meanrev(series, forever, items, x)
        mr_detail[pid] = {"classic_by_group": {k: summarize(v) for k, v in bc.items()}, "forever_by_group": {k: summarize(v) for k, v in fbc.items()}}
        fx = [t for k, v in fbc.items() if k != "card" for t in v]
        sx = summarize(fx)
        pats[-1]["forever_ex_cards"] = sx
        pats[-1]["note"] = (f"On Forever the profit is Darkmoon cards rising into the December faire; without cards: {sx.get('n')} trades, "
                            f"{(sx.get('wr') or 0) * 100:.0f}% won, {sx.get('mean_g') or 0:+.2f}g avg (consumables and materials lose after fees). "
                            f"Forever daily lows are the cheapest of ~23 scans, so the buy side is optimistic.")
        if (sx.get("mean_g") or 0) <= 0.05:
            pats[-1]["forever_agrees"] = "only through Darkmoon cards (the faire effect); fails without them"

    survivors = [p["id"] for p in pats if p["classic_holds"]]
    return {"version": 1, "source": cache.get("source"), "fetched": cache.get("fetched"),
            "coverage": {"placeholder_series_dropped": dropped, "classic_houses": len(classic), "forever_houses": len(forever), "items": len(items),
                         "kinds": dict(sorted({k: sum(1 for a in classic if kinds[a] == k) for k in set(kinds[a] for a in classic)}.items())),
                         "first_day": min((d for s in series.values() for lo in s.values() for d in lo), default=None),
                         "last_day": max((d for s in series.values() for lo in s.values() for d in lo), default=None)},
            "patterns": pats, "survivors": survivors, "dmf_timing": {"classic": curve_c, "forever": curve_f}, "meanrev_detail": mr_detail}


# ------------------------------------------------------------------ card


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _st(st: dict | None) -> str:
    if not st or not st.get("n"):
        return "—"
    ci = f' <span class="muted">[{st["ci_lo"]:+.2f}, {st["ci_hi"]:+.2f}]</span>' if st.get("ci_lo") is not None else ""
    return f'{st["n"]} · {st["wr"] * 100:.0f}% · {st["mean_g"]:+.2f}g{ci}'


def render_card(res: dict | None) -> str:
    """Stats tab "Proven on Classic" card ('' when missing)."""
    if not isinstance(res, dict) or not isinstance(res.get("patterns"), list):
        return ""
    rows = ""
    for p in res["patterns"]:
        c = p["classic"]["all"] if p["classic"]["all"].get("n") else None
        tag = "✔" if p["classic_holds"] else ("·" if c else "—")
        rows += (f'<tr><td>{tag} {_e(p["name"])}</td><td>{_e(_st(c)) if False else _st(c)}</td><td>{_e(p["verdict"])}</td>'
                 f'<td>{_st(p["forever"])}<br><span class="muted small">{_e(p["forever_agrees"])}</span></td></tr>')
    cov = res.get("coverage") or {}
    rules = "".join(f"<li>{_e(r)}</li>" for r in res.get("rules") or [])
    surv = res.get("survivors") or []
    badge = f'<span class="prof-tag">{len(surv)} hold</span>' if surv else '<span class="muted">none proven: too little real Classic data</span>'
    return (f'<div class="card" id="classic-patterns"><h3 class="card-h">Proven on Classic {badge}</h3>'
            f'<p class="small">Pre-registered rules graded on the {cov.get("classic_houses", 0)} Classic auction houses with real open history '
            f'(Classic evidence; {cov.get("placeholder_series_dropped", 0)} flat placeholder series dropped), then across {cov.get("forever_houses", 0)} Forever houses '
            f'(US+EU, Alliance+Horde; yours is one of them). Cells: trades · win rate · avg net per unit '
            f'[95% range, resampled by auction house]. Fees: 5% cut, one lost 24h deposit, sell 1c under the lowest listing.</p>'
            f'<div class="tbl-wrap"><table class="data"><thead><tr><th>Pattern</th><th>Classic</th><th>Verdict</th><th>Forever so far</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            + (f'<p class="small"><b>Rules for the next 6 weeks:</b></p><ul class="small">{rules}</ul>' if rules else "")
            + f'<p class="muted small">Open Classic history (wowauctions.net) starts {_e(cov.get("first_day") or "?")}, so each calendar event is one '
            f'instance in time repeated across many separate markets, not years of repeats. Classic evidence never reaches Tonight\'s plan on its own; '
            f'the setup gate still needs Forever trades to pass.</p></div>')


def main() -> int:
    if not CACHE.exists():
        print("no cache: run scripts/classic_fetch.py first")
        return 1
    res = analyze(load())
    res["rules"] = RULES_TEXT
    OUT.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    for p in res["patterns"]:
        a = p["classic"]
        print(f'{p["id"]:18s} tr {_st(a["train"]):40s} va {_st(a["validate"]):40s} fv {_st(p["forever"]):38s} me {_st(p["my_house"]):30s} {p["verdict"]} | {p["forever_agrees"]}')
    print("survivors", res["survivors"])
    return 0


RULES_TEXT: list[str] = [
    "Jan 4-10 faire (turn-ins expected Jan 6): do not buy cards now, they already cost more than December's faire lows. Cards you hold: list from Jan 7 a few at a time over several days; across 16 Forever houses one sale day was break-even, the typical faire day was +4.8g per card.",
    "Feb faire (expected Feb 8-14, check the calendar): buy single cards Jan 31-Feb 1 (7-8 days before; the cheapest point on all 16 Forever houses), only at or under the card's Jan 11-30 median low; sell Feb 10-14, spread over the days.",
    "Lunar Festival Feb 2-16 and Love is in the Air Feb 11-16: no stocking up. Winter Veil buy-and-hold lost on all 16 Forever houses (10% of trades won).",
    "Hardcore Feb 4, patch 1.60.2 and the next major update: no rule. No raid or phase release is dated, and buying the night before the Dec 9 raid opening lost (11% won).",
    "No weekday timing, dip buying or crash buying on consumables and materials: all lose after the cut and deposits.",
]

if __name__ == "__main__":
    sys.exit(main())
