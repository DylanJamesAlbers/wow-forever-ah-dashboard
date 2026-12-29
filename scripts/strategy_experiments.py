#!/usr/bin/env python3
"""Flip strategy experiments (pure Python 3.12 stdlib, offline, deterministic): Dylan's three ideas tested on the same
walk-forward replay and the same FAIR / STRICT grades as scripts/flip_backtest.py (honest_grade.grade_fair / grade).

  1. RELIST AT PRICES THAT ACTUALLY SELL: the relist comes from what the market cleared at (recent snapshot-low
     quantiles, the low on days the listed quantity fell = sell-through, the recent floor undercut 1%, a step-down
     ladder) instead of a fixed target.
  2. HOLD CONSUMABLES LONGER: 2 / 4 / 7-day windows for consumables, with or without one price step-down.
  3. BUY BEFORE RAID NIGHTS, SELL DURING THEM: the weekday effect on raid consumables (UTC days Wed / Thu / Fri hold the
     Tue / Wed / Thu 6-11 PM CT raid evenings; Tue holds the 9 AM CT reset) measured with date-clustered bootstrap
     intervals, then a buy-on-the-cheap-weekdays / sell-into-raid-days strategy (cheap days picked on TRAIN only).
  + combinations and simple filters (min sold/day, min discount vs the 7-day p10, deposit cap, price bands), chosen by
    greedy forward selection on TRAIN, judged on VALIDATE.

Method (no look-ahead): a candidate on day D reads only Market data up to D (the decision snapshot is D's latest scan
or Forever AH day; every reference level reads days < D); see test_strategy_experiments.py, which truncates the data
after D and checks the picks do not change. Entry = the decision snapshot low (the cheapest listing). Positions: at most
POS_CAP_G gold each and MAX_NEW_PER_DAY new positions a day, one open position per item; the 250g bankroll path is
honest_grade.simulate_bankroll. Grading reuses honest_grade unchanged; a repricing ladder is graded stage by stage with
the same functions (grade_staged: the unsold units of a stage carry into the next at the new price instead of being
marked to market; one stage = exactly flip_backtest.grade_pick).

Run: python3 scripts/strategy_experiments.py   (writes data/strategy_experiments.json, prints a summary)
"""

from __future__ import annotations

import json
import math
import random
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bnet_ah  # noqa: E402
import fah_history  # noqa: E402
import flip_backtest as fb  # noqa: E402
import flip_setups  # noqa: E402
import honest_grade as hg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "strategy_experiments.json"
VERSION = 1
BANKROLL_G = fb.BANKROLL_G
POS_CAP_G = 50  # gold per position: ~5 concurrent positions on 250g
MAX_NEW_PER_DAY = 3
BASE_HOLD_H = fb.DEFAULT_HOLD_H  # 48h
BASE_MIN_DISC = 0.10  # entry: the decision snapshot low >= 10% under the item's 14-day snapshot-low median
MAX_DISC = 0.60  # ... and not more than 60% under it: deeper "dips" are lone mispriced listings / data glitches (first pass)
RAID_UTC_DAYS = (2, 3, 4)  # Wed / Thu / Fri UTC = Tue / Wed / Thu evenings CT (6-11 PM CT = 00-05 UTC the next day)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
RAID_RE = re.compile(r"flask|elixir|potion|\boil\b|scroll|juju", re.I)
BOOT_N = 2000
CT_OFFSET_H = -6

RELISTS = ("ref_median", "p25_14", "p50_7", "sell_through", "undercut", "ladder")
RELIST_TEXT = {
    "ref_median": "fixed: the 14-day snapshot-low median (the dip's reference)",
    "p25_14": "the 25th percentile of the last 14 daily lows",
    "p50_7": "the median of the last 7 daily lows",
    "sell_through": "the median low on days the listed quantity fell (sell-through), last 14 days",
    "undercut": "the lowest of the last 3 daily lows, undercut 1%",
    "ladder": "ladder: 7-day median for 1 day, then the 14-day p25 for 1 day, then the 14-day p10",
    "raid_level": "the median raid-day (Wed/Thu/Fri UTC) low of the last 21 days",
}


def _g(c) -> float:
    return round((c or 0) / 10000.0, 2)


def _dt(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _day(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _q(xs, q):
    return flip_setups.quantile(list(xs), q)


def is_consumable(facts, iid) -> bool:
    return flip_setups.cat_group(facts.category(iid)) == "consumables"


def is_raid_consumable(facts, iid) -> bool:
    return is_consumable(facts, iid) and bool(RAID_RE.search(facts.name(iid) or ""))


# --------------------------------------------------------------------------- candidates (data up to day D only)


def candidates_for_day(ctx: dict, day: str) -> list[dict]:
    """Every item with a decision snapshot on the day and >= 7 reference days before it, with the decision-time levels.
    Reads only m.obs(day) and days before it (rate: the units decline up to the day, as flip_backtest does)."""
    m, facts, vf = ctx["market"], ctx["facts"], ctx["vendor_frac"]
    prev = _day(_dt(day) - timedelta(days=1))
    out = []
    for iid in sorted(m.fah):
        o = m.obs(iid, day, "snapshot")
        if not o:
            continue
        now = o["lows"][-1]  # the latest snapshot at the decision (end of the UTC day)
        pts = m.fah[iid]
        past = sorted(d for d in pts if d <= prev and pts[d][0])
        lows14 = [hg.snap_min(pts[d]) for d in past[-flip_setups.REF_DAYS:]]
        if len(lows14) < flip_setups.MIN_REF_DAYS or now <= 0:
            continue
        lows7 = lows14[-7:]
        ref = statistics.median(lows14)
        st = [hg.snap_min(pts[b]) for a, b in zip(past[-15:], past[-14:]) if pts[b][3] < pts[a][3]]
        raid = [hg.snap_min(pts[d]) for d in past[-21:] if _dt(d).weekday() in RAID_UTC_DAYS]
        cat = facts.category(iid)
        vend = facts.vendor.get(iid)
        out.append({
            "iid": iid, "day": day, "cat": cat, "name": facts.name(iid), "now": int(now), "src": o["src"],
            "ref": int(round(ref)), "disc": round(1 - now / ref, 4), "p10_7": _q(lows7, 0.10),
            "levels": {"ref_median": ref, "p25_14": _q(lows14, 0.25), "p50_7": _q(lows7, 0.50), "p10_14": _q(lows14, 0.10),
                       "sell_through": statistics.median(st) if len(st) >= 3 else None,
                       "undercut": min(lows14[-3:]) * 0.99, "raid_level": statistics.median(raid) if len(raid) >= 3 else None},
            "rate": round(m.rate(iid, day) or 0.0, 2),
            "dep24": hg.deposit_24h(now, vend, vf.get(cat, vf[""])), "vendor_known": vend is not None,
            "cons": is_consumable(facts, iid), "raid": is_raid_consumable(facts, iid),
        })
    return out


def stages_for(c: dict, cfg: dict, hold_days: int) -> list[tuple[int, int]] | None:
    """[(relist copper, days at that price), ...] (the last stage runs to the end of the window)."""
    lv = c["levels"]
    method = cfg.get("relist", "ref_median")
    if method == "ladder":
        a, b, z = lv["p50_7"], lv["p25_14"], lv["p10_14"]
        if not (a and b and z):
            return None
        st = [(int(a), 1), (int(b), 1), (int(z), max(1, hold_days - 2))]
    else:
        p = lv.get(method)
        if not p:
            return None
        st = [(int(p), hold_days)]
        step = cfg.get("step_after")
        if step and hold_days > step:
            st = [(int(p), step), (int(p * (1 - cfg.get("step_pct", 0.07))), hold_days - step)]
    return st[:hold_days] if len(st) > hold_days else st


def hold_hours(cfg: dict, day: str) -> int:
    if cfg.get("raid_timing"):  # hold until the end of the next Friday UTC (covers the Tue-Thu CT raid evenings)
        wd = (_dt(day) + timedelta(days=1)).weekday()
        return 24 * ((4 - wd) % 7 + 1)
    return int(cfg.get("hold_h") or BASE_HOLD_H)


def select(c: dict, cfg: dict) -> dict | None:
    """The pick a config makes from one candidate (None = skip): entry, relist stages, hold, size, filters."""
    if c["disc"] < cfg.get("min_disc", BASE_MIN_DISC) - 1e-9 or c["disc"] > cfg.get("max_disc", MAX_DISC) + 1e-9:
        return None
    if cfg.get("cats") == "consumables" and not c["cons"] or cfg.get("cats") == "raid" and not c["raid"]:
        return None
    if cfg.get("raid_timing") and _dt(c["day"]).weekday() not in (cfg.get("buy_days") or ()):
        return None
    if cfg.get("min_rate") and c["rate"] < cfg["min_rate"]:
        return None
    if cfg.get("below_p10_7") and not (c["p10_7"] and c["now"] <= c["p10_7"]):
        return None
    lo, hi = cfg.get("band_g") or (0, None)
    if c["now"] < lo * 10000 or (hi is not None and c["now"] >= hi * 10000):
        return None
    hold_h = hold_hours(cfg, c["day"])
    hold_days = max(1, hold_h // 24)
    st = stages_for(c, cfg, hold_days)
    if not st:
        return None
    buy, first = c["now"], st[0][0]
    gross = first * hg.AH_KEEP - buy
    if cfg.get("dep_cap") and (gross <= 0 or c["dep24"] > cfg["dep_cap"] * gross):
        return None
    net_u = gross - c["dep24"]
    cap_units = int(POS_CAP_G * 10000 // buy)
    qty = min(cap_units, max(1, int(math.ceil(c["rate"] * hold_days))))
    if qty < 1 or net_u < flip_setups.MIN_ROI * buy or net_u * qty < flip_setups.NET_GATE_C:
        return None
    t = _dt(c["day"]) + timedelta(days=1)
    return {"iid": c["iid"], "name": c["name"], "cat": c["cat"], "day": c["day"], "t": fb._iso(t), "strategy": "exp",
            "buy_c": buy, "sell_c": first, "stages": st, "qty": qty, "hold_h": hold_h, "disc": c["disc"],
            "exp_c": net_u * min(qty, max(1.0, c["rate"] * hold_days)),
            "key": flip_setups.class_key(c["cat"], c["disc"]), "src": c["src"]}


# --------------------------------------------------------------------------- grading (honest_grade, staged)


def grade_staged(ctx: dict, p: dict) -> dict:
    """FAIR + STRICT grades of a (possibly multi-stage) pick with honest_grade.grade_fair / grade. Stage k > 1 regrades
    the units left unsold at the next price over the remaining window days (their deposits so far stay charged; the
    mark-to-market of the earlier stage is replaced by the later stage's outcome)."""
    m, facts, vf = ctx["market"], ctx["facts"], ctx["vendor_frac"]
    iid, day = p["iid"], p["day"]
    days = fb.window_days(p)
    complete = bool(days) and days[-1] <= m.last_full_day
    vend = facts.vendor.get(iid)
    vfrac = vf.get(p["cat"], vf[""])
    rate = m.rate(iid, day)
    res = {"t_close": fb._iso(_dt(days[-1]) + timedelta(days=1)) if days else p["t"]}
    for mode, G, low in (("fair", hg.grade_fair, "snapshot"), ("strict", hg.grade, "lowest")):
        fill = m.obs(iid, day, low)
        win = [m.obs(iid, x, low) for x in days]
        stages = p["stages"]
        g0 = G(p["buy_c"], stages[0][0], p["qty"], fill, win[:stages[0][1]] if len(stages) > 1 else win, rate, vend,
               complete=complete, vendor_frac=vfrac)
        if g0["status"] != "graded":
            res[mode] = {"status": g0["status"], "filled": g0.get("filled", 0)}
            continue
        filled, sold, dep, net = g0["filled"], g0["sold"], g0["dep_c"], g0["net_c"]
        idx, prev_price, prev_last = stages[0][1], stages[0][0], g0["last_low"]
        for k, (price, n) in enumerate(stages[1:], 1):
            rem = filled - sold
            seg = win[idx:idx + n] if k < len(stages) - 1 else win[idx:]
            if rem < 1 or not any(seg):
                break
            syn = hg.day_obs(day, [1], qty=2 * rem, listings=1, src=fill["src"])  # the units already held
            g = G(p["buy_c"], price, rem, syn, seg, rate, vend, complete=True, vendor_frac=vfrac)
            if g["status"] != "graded":
                break
            net -= int(round(rem * (min(prev_last, prev_price) * hg.AH_KEEP - p["buy_c"])))  # undo the earlier mark
            net += g["net_c"]
            sold += g["sold"]
            dep += g["dep_c"]
            idx, prev_price, prev_last = idx + n, price, g["last_low"]
        mark = (filled - sold) * (min(prev_last, prev_price) * hg.AH_KEEP - p["buy_c"])  # the unsold units' mark
        real = net - max(0.0, mark)  # unrealized gains removed (unsold stock at a higher mark is not gold yet)
        res[mode] = {"status": "graded", "filled": filled, "sold": sold, "net_c": int(net), "dep_c": int(dep),
                     "win": net > 0, "real_c": int(round(real))}
    return res


def run_config(ctx: dict, cands: dict[str, list[dict]], cfg: dict, cache: dict) -> list[dict]:
    """Walk forward: each day the config's picks (largest expected net = unit net after one deposit x the units the
    sell rate can move in the window, first), skipping items still held, at most MAX_NEW_PER_DAY new positions; each
    pick graded."""
    held: dict[int, str] = {}
    picks = []
    for day in sorted(cands):
        n = 0
        rows = []
        for c in cands[day]:
            if held.get(c["iid"], "") > fb._iso(_dt(day) + timedelta(days=1)):
                continue
            p = select(c, cfg)
            if p is not None:
                rows.append(p)
        for p in sorted(rows, key=lambda p: (-p["exp_c"], p["iid"])):
            if n >= MAX_NEW_PER_DAY:
                break
            k = (p["iid"], p["day"], p["buy_c"], tuple(p["stages"]), p["qty"], p["hold_h"])
            if k not in cache:
                cache[k] = grade_staged(ctx, p)
            p.update(cache[k])
            held[p["iid"]] = fb._iso(_dt(day) + timedelta(days=1) + timedelta(hours=p["hold_h"]))
            picks.append(p)
            n += 1
    return picks


# --------------------------------------------------------------------------- scoring


def _sel(picks, days, embargo=None):
    ds = set(days)
    return [p for p in picks if p["day"] in ds and (embargo is None or p.get("t_close", p["t"]) <= embargo)]


def metrics(picks: list[dict]) -> dict:
    out = {}
    for mode in ("fair", "strict"):
        gr = [p for p in picks if (p.get(mode) or {}).get("status") == "graded"]
        nets = [p[mode]["net_c"] for p in gr]
        w = sum(1 for v in nets if v > 0)
        out[mode] = {"n": len(gr), "wins": w, "win_pct": round(100 * w / len(gr), 1) if gr else None,
                     "lb_pct": round(100 * hg.wilson_lower(w, len(gr)), 1) if gr else None,
                     "mean_g": _g(statistics.mean(nets)) if nets else None, "total_g": _g(sum(nets))}
    gr = [p for p in picks if (p.get("fair") or {}).get("status") == "graded"]
    rn = [p["fair"]["real_c"] for p in gr]
    rw = sum(1 for v in rn if v > 0)
    rst = hg.class_stats(rn)
    out["realized"] = {"n": len(gr), "wins": rw, "win_pct": round(100 * rw / len(gr), 1) if gr else None,
                       "lb_pct": round(100 * hg.wilson_lower(rw, len(gr)), 1) if gr else None,
                       "mean_g": _g(statistics.mean(rn)) if rn else None, "total_g": _g(sum(rn)), "proven": hg.is_proven(rst),
                       "sell_through_pct": round(100 * sum(p["fair"]["sold"] for p in gr) / max(1, sum(p["fair"]["filled"] for p in gr)), 1)}
    trades = [{"t_open": p["t"], "t_close": p["t_close"], "key": p["iid"], "cost_c": p["fair"]["filled"] * p["buy_c"],
               "net_c": p["fair"]["net_c"]} for p in gr]
    b = hg.simulate_bankroll(trades, BANKROLL_G * 10000)
    st = hg.class_stats([p["fair"]["net_c"] for p in gr])
    out.update(picks=len(picks), bankroll={"final_g": _g(b["final_c"]), "net_g": _g(b["total_net_c"]), "taken": b["taken"],
                                           "max_dd_g": _g(b["max_drawdown_c"]), "max_locked_g": _g(b["max_locked_c"])},
               class_stats=st, proven=hg.is_proven(st))
    return out


def evaluate(picks: list[dict], train: list[str], validate: list[str], emb: str) -> dict:
    return {"train": metrics(_sel(picks, train, emb)), "validate": metrics(_sel(picks, validate)),
            "all": metrics(_sel(picks, train + validate))}


def _tmean(ev: dict, min_n: int = 15) -> float:
    f = ev["train"]["fair"]
    return f["mean_g"] if f["n"] >= min_n and f["mean_g"] is not None else -math.inf


def class_gate(picks: list[dict], validate: list[str]) -> list[dict]:
    """Setup classes (flip_setups.class_key) of a strategy that pass honest_grade.is_proven on VALIDATE picks only."""
    by: dict[str, list] = {}
    for p in _sel(picks, validate):
        if (p.get("fair") or {}).get("status") == "graded":
            by.setdefault(p["key"], []).append(p["fair"]["net_c"])
    out = []
    for k, nets in sorted(by.items()):
        st = hg.class_stats(nets)
        out.append({"key": k, **st, "proven": hg.is_proven(st)})
    return out


# --------------------------------------------------------------------------- weekday / raid-night effect


def _boot_ci(vals: list[float], rng: random.Random) -> tuple[float, float]:
    if len(vals) < 2:
        return (math.nan, math.nan)
    ms = sorted(statistics.mean(rng.choices(vals, k=len(vals))) for _ in range(BOOT_N))
    return ms[int(0.025 * BOOT_N)], ms[int(0.975 * BOOT_N) - 1]


def weekday_effect(m, facts, days: list[str], field: str = "snap", subset=is_raid_consumable) -> dict:
    """Per UTC weekday: the mean % deviation of an item's daily price from its own centred 7-day geometric mean (d-3..d+3),
    averaged over the subset's items per date (one value per date = date-clustered), with 95% bootstrap intervals over
    dates. Raid = Wed/Thu/Fri UTC vs the other days (difference of means, bootstrap over dates). This is a descriptive
    statistic (the centred mean reads 3 days ahead); the strategy itself only uses TRAIN dates' table."""
    dayset = set(days)
    allds = sorted({d for pts in m.fah.values() for d in pts})
    per_date: dict[str, list[float]] = {}
    items = [i for i in sorted(m.fah) if subset(facts, i)]
    for iid in items:
        pts = m.fah[iid]
        val = {d: (hg.snap_min(r) if field == "snap" else r[1]) for d, r in pts.items() if r[0] and r[1]}
        for i, d in enumerate(allds):
            if d not in dayset or d not in val or i < 3 or i + 3 >= len(allds):
                continue
            win = [val.get(x) for x in allds[i - 3:i + 4]]
            if any(v is None or v <= 0 for v in win):
                continue
            per_date.setdefault(d, []).append(math.log(val[d]) - statistics.mean(math.log(v) for v in win))
    date_mean = {d: statistics.mean(v) for d, v in per_date.items() if len(v) >= 5}
    rng = random.Random(7)
    rows = []
    for wd in range(7):
        vals = [v for d, v in date_mean.items() if _dt(d).weekday() == wd]
        lo, hi = _boot_ci(vals, rng)
        rows.append({"wd": WEEKDAYS[wd], "dates": len(vals), "mean_pct": round(100 * (math.exp(statistics.mean(vals)) - 1), 2) if vals else None,
                     "ci_pct": [round(100 * (math.exp(lo) - 1), 2), round(100 * (math.exp(hi) - 1), 2)] if vals and not math.isnan(lo) else None})
    raid = [v for d, v in date_mean.items() if _dt(d).weekday() in RAID_UTC_DAYS]
    other = [v for d, v in date_mean.items() if _dt(d).weekday() not in RAID_UTC_DAYS]
    diffs = sorted(statistics.mean(rng.choices(raid, k=len(raid))) - statistics.mean(rng.choices(other, k=len(other)))
                   for _ in range(BOOT_N)) if len(raid) > 1 and len(other) > 1 else []
    d0 = statistics.mean(raid) - statistics.mean(other) if raid and other else None
    return {"field": field, "items": len(items), "dates": len(date_mean), "by_weekday": rows,
            "raid_vs_other_pct": round(100 * (math.exp(d0) - 1), 2) if d0 is not None else None,
            "raid_vs_other_ci_pct": [round(100 * (math.exp(diffs[int(0.025 * BOOT_N)]) - 1), 2),
                                     round(100 * (math.exp(diffs[int(0.975 * BOOT_N) - 1]) - 1), 2)] if diffs else None,
            "p_raid_higher": round(sum(1 for x in diffs if x > 0) / len(diffs), 3) if diffs else None}


def scan_evening_effect(m, facts) -> dict:
    """Battle.net per-run scans: raid consumables' scan min vs the item's median over all runs, raid evenings
    (Tue-Thu 6-11 PM CT) vs every other scan. Few runs are kept, so this is a hint only."""
    ev, other, runs = [], [], set()
    for iid, per in m.bnet.items():
        if iid not in m.fah or not is_raid_consumable(facts, iid):
            continue
        scans = [s for d in per.values() for s in d if s[0] is not None and s[1] > 0]
        if len(scans) < 6:
            continue
        med = statistics.median(s[1] for s in scans)
        for s in scans:
            ct = s[0] + timedelta(hours=CT_OFFSET_H)
            runs.add(s[0])
            x = math.log(s[1] / med)
            (ev if ct.weekday() in (1, 2, 3) and 18 <= ct.hour <= 23 else other).append(x)
    out = {"runs": len(runs), "evening_obs": len(ev), "other_obs": len(other)}
    if runs:
        out["first"], out["last"] = min(runs).strftime("%Y-%m-%dT%H:%MZ"), max(runs).strftime("%Y-%m-%dT%H:%MZ")
    if ev and other:
        out["evening_vs_other_pct"] = round(100 * (math.exp(statistics.mean(ev) - statistics.mean(other)) - 1), 2)
    return out


def cheap_weekdays(eff: dict, k: int = 2) -> list[int]:
    """The k cheapest non-raid UTC weekdays of a (TRAIN) weekday table."""
    rows = [(r["mean_pct"], WEEKDAYS.index(r["wd"])) for r in eff["by_weekday"]
            if r["mean_pct"] is not None and WEEKDAYS.index(r["wd"]) not in RAID_UTC_DAYS]
    return sorted(wd for _m, wd in sorted(rows)[:k])


# --------------------------------------------------------------------------- the experiment


def cfg_text(cfg: dict) -> str:
    parts = [f'relist={cfg.get("relist", "ref_median")}']
    if cfg.get("cats"):
        parts.append(f'cats={cfg["cats"]}')
    if cfg.get("min_disc") is not None:
        parts.append("any price" if cfg["min_disc"] < 0 else f'min_disc={cfg["min_disc"]}')
    if cfg.get("raid_timing"):
        parts.append("buy " + "/".join(WEEKDAYS[d] for d in cfg.get("buy_days") or ()) + " UTC, hold to Fri UTC")
    elif cfg.get("hold_h", BASE_HOLD_H) != BASE_HOLD_H:
        parts.append(f'hold={cfg["hold_h"] // 24}d')
    if cfg.get("step_after"):
        parts.append(f'step -{int(100 * cfg.get("step_pct", 0.07))}% after {cfg["step_after"]}d')
    for k in ("min_rate", "below_p10_7", "dep_cap", "band_g"):
        if cfg.get(k):
            parts.append(f"{k}={cfg[k]}")
    return ", ".join(parts)


def experiment(ctx: dict, wf_days: list[str]) -> dict:
    m, facts = ctx["market"], ctx["facts"]
    train, validate = fb.split_days(wf_days)
    emb = _dt(validate[0]).strftime("%Y-%m-%dT00:00:00Z") if validate else None
    cands = {d: candidates_for_day(ctx, d) for d in wf_days}
    cache: dict = {}
    tried: list[dict] = []

    seen: dict[str, dict] = {}

    def ev(name: str, cfg: dict, group: str) -> dict:
        ck = json.dumps(cfg, sort_keys=True)
        if ck in seen:  # a config is run (and counted) once
            return seen[ck]
        picks = run_config(ctx, cands, cfg, cache)
        e = evaluate(picks, train, validate, emb)
        row = {"name": name, "group": group, "cfg": cfg, "text": cfg_text(cfg), **e,
               "classes_validate": class_gate(picks, validate)}
        row["passes_gate_oos"] = bool(e["validate"]["proven"]) or any(c["proven"] for c in row["classes_validate"])
        # shipping also needs the gate to hold on realized net (unsold stock marked up is not profit) and TRAIN > 0
        row["ships"] = (row["passes_gate_oos"] and bool(e["validate"]["realized"]["proven"]) and _tmean(e) > 0
                        and (e["train"]["realized"]["mean_g"] or 0) > 0)
        row["_picks"] = picks
        tried.append(row)
        seen[ck] = row
        return row

    base = ev("baseline: 10% dip, fixed relist, 48h", {}, "baseline")
    # 1. relist at prices that actually sell (all categories, 48h)
    s1 = [base] + [ev(f"relist: {r}", {"relist": r}, "relist") for r in RELISTS if r != "ref_median"]
    best1 = max(s1, key=_tmean)
    relist = best1["cfg"].get("relist", "ref_median")
    # 2. hold consumables longer (with the TRAIN-best relist)
    s2 = []
    for h in (48, 96, 168):
        for step in (None, 2):
            if step and h <= 48:
                continue
            cfg = {"relist": relist, "cats": "consumables", "hold_h": h, **({"step_after": step} if step else {})}
            s2.append(ev(f"consumables {h // 24}d" + (" + step-down" if step else ""), cfg, "hold"))
    best2 = max(s2, key=_tmean)
    # 3. raid nights: weekday effect on TRAIN dates picks the buy days
    eff_train = weekday_effect(m, facts, train)
    buy_days = cheap_weekdays(eff_train)
    s3 = [ev("raid consumables, any day, 48h (control)", {"relist": relist, "cats": "raid"}, "raid")]
    for rl in ("raid_level", relist):
        s3.append(ev(f"raid consumables, buy {'/'.join(WEEKDAYS[d] for d in buy_days)} → sell Wed-Fri UTC, relist {rl}",
                     {"relist": rl, "cats": "raid", "raid_timing": True, "buy_days": buy_days}, "raid"))
    s3.append(ev(f"raid calendar: buy {'/'.join(WEEKDAYS[d] for d in buy_days)} at any price → sell Wed-Fri UTC at the raid-day level",
                 {"relist": "raid_level", "cats": "raid", "raid_timing": True, "buy_days": buy_days, "min_disc": -1.0}, "raid"))
    best3 = max(s3[1:], key=_tmean)  # the best TIMED variant (the control only shows what timing adds)
    # combinations + filters: greedy forward selection on TRAIN from consumables + best relist + 4d hold (+ raid timing)
    combo_base = {"relist": relist, "cats": "consumables", "hold_h": 96}
    starts = [ev("combo start: consumables, best relist, 4d", combo_base, "combo"),
              ev("combo start: + buy before raid nights", {**combo_base, "cats": "raid", "raid_timing": True, "buy_days": buy_days}, "combo")]
    cur = max(starts, key=_tmean)
    filters = {"min_rate": (10,), "below_p10_7": (True,), "dep_cap": (0.25,), "band_g": ((0, 1), (1, 10))}
    used: set = set()
    while True:
        best, best_row = None, None
        for k, vals in filters.items():
            if k in used:
                continue
            for v in vals:
                cfg = {**cur["cfg"], k: v}
                row = ev(f"combo: {cfg_text(cfg)}", cfg, "combo")
                if _tmean(row) > _tmean(cur) + 0.05 and (best_row is None or _tmean(row) > _tmean(best_row)):
                    best, best_row = k, row
        if best is None:
            break
        used.add(best)
        cur = best_row
    best_combo = cur
    eff_all = {"snap": weekday_effect(m, facts, wf_days, "snap"), "median": weekday_effect(m, facts, wf_days, "median"),
               "all_consumables_snap": weekday_effect(m, facts, wf_days, "snap", is_consumable)}
    passed = [r for r in tried if r["ships"]]
    return {"train": train, "validate": validate, "embargo": emb, "tried": tried, "best": {
        "relist": best1["name"], "hold": best2["name"], "raid": best3["name"], "combo": best_combo["name"]},
        "weekday": eff_all, "weekday_train": eff_train, "buy_days": [WEEKDAYS[d] for d in buy_days],
        "scan_evening": scan_evening_effect(m, facts), "passed": [r["name"] for r in passed],
        "candidates": sum(len(v) for v in cands.values())}


def pick_row(p: dict) -> dict:
    f = p.get("fair") or {}
    return {"day": p["day"], "name": p["name"], "buy_g": _g(p["buy_c"]), "relist_g": [_g(s[0]) for s in p["stages"]],
            "qty": p["qty"], "hold_d": p["hold_h"] // 24, "filled": f.get("filled"), "sold": f.get("sold"),
            "net_g": _g(f.get("net_c")) if f.get("status") == "graded" else None,
            "real_g": _g(f.get("real_c")) if f.get("status") == "graded" else None}


def _slim(m: dict) -> dict:
    f, s = m["fair"], m["strict"]
    return {"n": f["n"], "wins": f["wins"], "win_pct": f["win_pct"], "lb_pct": f["lb_pct"], "mean_g": f["mean_g"],
            "total_g": f["total_g"], "strict_win_pct": s["win_pct"], "strict_mean_g": s["mean_g"], "picks": m["picks"],
            "bankroll_final_g": m["bankroll"]["final_g"], "bankroll_taken": m["bankroll"]["taken"],
            "max_dd_g": m["bankroll"]["max_dd_g"], "proven": m["proven"], "breakeven": m["class_stats"].get("breakeven"),
            "real_win_pct": m["realized"]["win_pct"], "real_lb_pct": m["realized"]["lb_pct"], "real_mean_g": m["realized"]["mean_g"],
            "real_proven": m["realized"]["proven"], "sell_through_pct": m["realized"]["sell_through_pct"]}


def report(res: dict, old: dict | None, data_through: str) -> dict:
    tried = res["tried"]
    rows = []
    for r in tried:
        rows.append({"name": r["name"], "group": r["group"], "text": r["text"], "train": _slim(r["train"]),
                     "validate": _slim(r["validate"]), "all": _slim(r["all"]), "passes_gate_oos": r["passes_gate_oos"], "ships": r["ships"],
                     "proven_classes_validate": [c["key"] for c in r["classes_validate"] if c["proven"]]})
    by = {r["name"]: r for r in tried}
    best = res["best"]
    return {
        "version": VERSION, "data_through": data_through,
        "split": {"train": [res["train"][0], res["train"][-1]], "validate": [res["validate"][0], res["validate"][-1]],
                  "embargo": res["embargo"]},
        "method": {"entry": f"buy at the decision snapshot low when >= {int(BASE_MIN_DISC * 100)}% under the 14-day snapshot-low median",
                   "positions": f"<= {POS_CAP_G}g each, <= {MAX_NEW_PER_DAY} new a day, one per item, {BANKROLL_G}g bankroll",
                   "grade": "fair (primary) and strict (harsh) from honest_grade; ladders graded stage by stage",
                   "gate": "honest_grade.is_proven on VALIDATE picks only (strategy-wide and per setup class)",
                   "relist_text": RELIST_TEXT, "candidates": res["candidates"]},
        "variants_tried": len(tried), "rows": rows, "best": best,
        "best_picks_validate": {k: [pick_row(p) for p in _sel(by[v]["_picks"], res["validate"])][:12] for k, v in best.items()},
        "passed": res["passed"], "old_baseline": old,
        "weekday": res["weekday"], "weekday_train": res["weekday_train"], "buy_days_train": res["buy_days"],
        "scan_evening": res["scan_evening"],
    }


def old_baseline() -> dict | None:
    """The current logic's honest numbers from data/flip_backtest.json (written by scripts/flip_backtest.py)."""
    try:
        rc = json.loads(fb.OUT_PATH.read_text(encoding="utf-8")).get("recalibration") or {}
    except (OSError, json.JSONDecodeError):
        return None
    tun = rc.get("tuning") or {}
    return {"all": (rc.get("before") or {}).get("all"), "bankroll_all": (rc.get("before") or {}).get("bankroll_all"),
            "train": (tun.get("baseline") or {}).get("train"), "validate": (tun.get("baseline") or {}).get("validate"),
            "final_rules": rc.get("final_train_validate")}


def make_ctx(fah: dict, bnet: dict, catalog: dict) -> dict:
    ctx = fb.make_ctx(fah, bnet, catalog, {}, None, [])
    ctx["vendor_frac"] = ctx["facts"].vendor_fracs(ctx["market"])
    return ctx


def summary_text(rep: dict) -> str:
    L = [f"Strategy experiments (data through {rep['data_through']}; {rep['variants_tried']} variants; "
         f"TRAIN {rep['split']['train'][0]}→{rep['split']['train'][1]}, VALIDATE {rep['split']['validate'][0]}→{rep['split']['validate'][1]})"]
    for r in rep["rows"]:
        t, v = r["train"], r["validate"]
        L.append(f"  {r['name'][:62]:<62} T n={t['n']:>3} w={t['win_pct']}% lb={t['lb_pct']} m={t['mean_g']} s={t['strict_mean_g']} →{t['bankroll_final_g']}"
                 f" | V n={v['n']:>3} w={v['win_pct']}% lb={v['lb_pct']} m={v['mean_g']} s={v['strict_mean_g']} →{v['bankroll_final_g']}"
                 + f" | real T {t['real_mean_g']} V {v['real_mean_g']} sold% {t['sell_through_pct']}/{v['sell_through_pct']}"
                 + ("  GATE" if r["passes_gate_oos"] else "") + ("  SHIPS" if r["ships"] else ""))
    L.append(f"best: {rep['best']}")
    for key in ("snap", "median", "all_consumables_snap"):
        w = rep["weekday"][key]
        L.append(f"weekday {key} ({w['items']} items, {w['dates']} dates): " + ", ".join(f"{x['wd']} {x['mean_pct']}% {x['ci_pct']}" for x in w["by_weekday"])
                 + f"; raid days vs other {w['raid_vs_other_pct']}% CI {w['raid_vs_other_ci_pct']} P(higher)={w['p_raid_higher']}")
    L.append(f"scan evenings: {rep['scan_evening']}; train buy days {rep['buy_days_train']}; passed: {rep['passed']}")
    return "\n".join(L)


def main(argv: list[str]) -> int:
    fah = fah_history.load(fb.DATA_DIR / fah_history.HISTORY_NAME)
    if not fah:
        print("data/fah_history.json.gz missing", file=sys.stderr)
        return 1
    bnet = bnet_ah.load_full_ah_history()
    ctx = make_ctx(fah, bnet, bnet_ah.load_item_catalog())
    m = ctx["market"]
    wf_days = [d for d in m.fah_days[fb.WARMUP_DAYS:] if d <= m.last_full_day]
    res = experiment(ctx, wf_days)
    rep = report(res, old_baseline(), m.last_full_day)
    if "--dry-run" not in argv:
        OUT_PATH.write_text(json.dumps(rep, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    print(summary_text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
