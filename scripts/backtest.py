#!/usr/bin/env python3
"""Deterministic historical backtester for the WoW: Forever AH dashboard (Wave 5).

Replays ONLY recorded data -- nothing is estimated or simulated:
  (a) scorecard replay: realized outcomes of the recommendations recorded in data/scorecard.json, grouped by
      strategy (scorecard.CATEGORY_TO_STRATEGY) and by the call's confidence tier;
  (b) snapshot replay: simple deterministic rules that mirror the quant signals are applied to every historical
      snapshot in data/full_ah_history.json.gz (Battle.net daily closes + per-run snapshots) using only data
      up to that snapshot, and graded against the prices observed in LATER snapshots inside the hold window,
      after the 5% AH cut. Outcomes that later snapshots cannot show yet are reported as "pending".

Every rate carries its sample count; groups with fewer than LOW_SAMPLE_N resolved outcomes are flagged
low_sample. Output (stable ordering, no wall-clock timestamps, byte-identical for identical inputs):
data/backtest.json. Runs inside scripts/build_dashboard.py (well under a second) or standalone:

    python3 scripts/backtest.py
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bnet_ah  # noqa: E402
import quant_engine  # noqa: E402
import scorecard  # noqa: E402

DATA_DIR = ROOT / "data"
OUT_PATH = DATA_DIR / "backtest.json"
SCORECARD_PATH = DATA_DIR / "scorecard.json"

BACKTEST_VERSION = 1
AH_CUT = 0.95
LOW_SAMPLE_N = 10
STOP_LOSS_FACTOR = scorecard.STOP_LOSS_FACTOR  # forward floor >25% under the entry = stopped out (miss)
CONFIDENCE_TIERS = ("high", "medium", "low")

# Snapshot universe: the same liquidity floor as the per-run snapshot universe / overnight screener
MIN_PRICE_COPPER = 100
MIN_QTY = 20
MIN_AUCTIONS = 5
LIQUID_QTY = 50
LIQUID_AUCTIONS = 10

# Rule "value_dip" (Flips; mirrors quant vs_med%): today's min buyout >= VALUE_DIP_MIN_PCT below the median of
# the prior daily listing medians (>= REF_MIN_DAYS of the last REF_MAX_DAYS). Sell target = min(ref median,
# today's median) like the quant sell target. Graded on daily closes over DAILY_HOLD_DAYS (most common flip hold).
VALUE_DIP_MIN_PCT = 10.0
VALUE_DIP_OUTLIER_PCT = 35.0  # deeper "discounts" are usually single odd listings
REF_MIN_DAYS = 3
REF_MAX_DAYS = 7
DAILY_HOLD_DAYS = 2
DIP_BANDS = ((10.0, 20.0, "10-20%"), (20.0, 35.0, "20-35%"), (35.0, math.inf, "35%+"))

# Rule "overnight_late_night" (Overnight; mirrors the screener): a per-run snapshot taken 10 PM-2 AM CT whose min
# buyout is >= OVERNIGHT_MIN_DIP_PCT under the item's prime-time (5-10 PM CT) min-buyout median from earlier runs
# (last 14 days, >= OVERNIGHT_REF_MIN_RUNS runs). Target = that prime-time median; graded on later runs taken
# 8 AM-10 PM CT within RUN_HOLD_HOURS.
OVERNIGHT_MIN_DIP_PCT = 5.0
OVERNIGHT_REF_MIN_RUNS = 2
RUN_HOLD_HOURS = 24
RUN_REF_DAYS = 14
SELL_HOURS_CT = frozenset(range(8, 22))


# --------------------------------------------------------------------------- small helpers


def _r(v, nd: int = 1):
    return round(float(v), nd) if isinstance(v, (int, float)) and math.isfinite(v) else None


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    k = (len(s) - 1) * q
    f = int(math.floor(k))
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def pct_below(price: float, ref: float) -> float:
    """Discount of `price` under `ref` in percent, rounded to 6 decimals so that a threshold/band boundary is decided
    on the real ratio, not float noise ((1 - 800/1000) * 100 == 19.999999999999996 must land in the 20% band).
    Used for every rule threshold, discount band and tier cut-off."""
    return round((1.0 - price / ref) * 100.0, 6)


def net_roi_pct(entry: float, exit_price: float) -> float:
    """Net ROI of buying at `entry` and selling at `exit_price` after the 5% AH cut."""
    return (exit_price * AH_CUT - entry) / entry * 100.0


def outcome_stats(outcomes: list[dict]) -> dict:
    """Aggregate per-signal outcomes ({"status": hit|miss|pending|unobserved, "roi": float|None,
    "median_touch": bool|None}) into rates with sample counts."""
    hits = sum(1 for o in outcomes if o["status"] == "hit")
    misses = sum(1 for o in outcomes if o["status"] == "miss")
    pending = sum(1 for o in outcomes if o["status"] == "pending")
    unobserved = sum(1 for o in outcomes if o["status"] == "unobserved")
    resolved = hits + misses
    rois = [o["roi"] for o in outcomes if o["status"] in ("hit", "miss") and isinstance(o.get("roi"), (int, float))]
    touch = [o for o in outcomes if o["status"] in ("hit", "miss") and o.get("median_touch") is not None]
    return {
        "n_signals": len(outcomes),
        "resolved": resolved,
        "hits": hits,
        "misses": misses,
        "pending": pending,
        "unobserved": unobserved,
        "hit_rate_pct": _r(hits / resolved * 100.0) if resolved else None,
        "hit_rate_wilson_low_pct": _r(quant_engine.wilson_lower(hits, resolved) * 100.0) if resolved else None,
        "median_touch_rate_pct": _r(sum(1 for o in touch if o["median_touch"]) / len(touch) * 100.0) if touch else None,
        "median_net_roi_pct": _r(_quantile(rois, 0.5)),
        "p25_net_roi_pct": _r(_quantile(rois, 0.25)),
        "p75_net_roi_pct": _r(_quantile(rois, 0.75)),
        "roi_n": len(rois),
        "low_sample": resolved < LOW_SAMPLE_N,
    }


# --------------------------------------------------------------------------- (a) scorecard replay


def _call_stats(group: list[dict]) -> dict:
    hits = [c for c in group if c.get("status") == "hit"]
    misses = [c for c in group if c.get("status") == "miss"]
    resolved = len(hits) + len(misses)
    clean, excluded = scorecard._clean_rois(hits + misses)
    buy_side = [c for c in group if c.get("status") in ("hit", "miss", "expired")]
    filled = sum(1 for c in buy_side if c.get("status") in ("hit", "miss"))  # honest fill: bought at the max buy
    return {
        "calls": len(group),
        "resolved": resolved,
        "hits": len(hits),
        "misses": len(misses),
        "expired": sum(1 for c in group if c.get("status") == "expired"),
        "open": sum(1 for c in group if c.get("status") == "open"),
        "hit_rate_pct": _r(len(hits) / resolved * 100.0) if resolved else None,
        "hit_rate_wilson_low_pct": _r(quant_engine.wilson_lower(len(hits), resolved) * 100.0) if resolved else None,
        "fill_rate_pct": _r(filled / len(buy_side) * 100.0) if buy_side else None,
        "median_net_roi_pct": _r(_quantile(clean, 0.5)),
        "p25_net_roi_pct": _r(_quantile(clean, 0.25)),
        "p75_net_roi_pct": _r(_quantile(clean, 0.75)),
        "roi_n": len(clean),
        "roi_excluded": excluded,
        "median_touch_suspect_hits": sum(1 for c in group if (c.get("legacy_touch") or {}).get("median_touch_suspect")
                                         or (c.get("status") == "hit" and c.get("median_touch_suspect"))),
        "low_sample": resolved < LOW_SAMPLE_N,
    }


def _conf(call: dict) -> str:
    c = str(call.get("confidence") or "").strip().lower()
    return c if c in CONFIDENCE_TIERS else "unrated"


def scorecard_replay(sc: dict | None) -> dict:
    calls = [c for c in ((sc or {}).get("calls") or []) if isinstance(c, dict)]
    tiers = list(CONFIDENCE_TIERS) + (["unrated"] if any(_conf(c) == "unrated" for c in calls) else [])
    by_strategy = []
    for strat in scorecard.STRATEGIES:
        group = [c for c in calls if scorecard.strategy_for_call(c) == strat]
        if group:
            by_strategy.append({"strategy": strat, **_call_stats(group)})
    by_confidence = []
    for tier in tiers:
        group = [c for c in calls if _conf(c) == tier]
        if group:
            by_confidence.append({"confidence": tier, **_call_stats(group)})
    by_both = []
    for strat in scorecard.STRATEGIES:
        for tier in tiers:
            group = [c for c in calls if scorecard.strategy_for_call(c) == strat and _conf(c) == tier]
            if group:
                by_both.append({"strategy": strat, "confidence": tier, **_call_stats(group)})
    created = sorted(c["created_at_utc"] for c in calls if isinstance(c.get("created_at_utc"), str))
    graded = sorted(c["graded_at_utc"] for c in calls if isinstance(c.get("graded_at_utc"), str))
    return {
        "window": {
            "first_call_utc": created[0] if created else None,
            "last_call_utc": created[-1] if created else None,
            "last_graded_utc": graded[-1] if graded else None,
            "scorecard_updated_at_utc": (sc or {}).get("updated_at_utc"),
        },
        "totals": _call_stats(calls),
        "by_strategy": by_strategy,
        "by_confidence": by_confidence,
        "by_strategy_confidence": by_both,
        "strict_wins": sum(1 for c in calls if c.get("status") in ("hit", "miss")
                           and (((c.get("honest") or {}).get("strict") or {}).get("win"))),
        "legacy_touch": scorecard._legacy_summary(calls),
        "method": (
            "Recorded calls as graded HONESTLY by scripts/scorecard.py (scripts/honest_grade.py, the flip backtest's FAIR grade, "
            "1 unit per call): hit = filled at the max buy on the creation day and net > 0 after the 5% AH cut and deposits, "
            "selling only while the relist was the cheapest listing on 2+ scans/days; miss = filled, net <= 0; expired = never "
            "fillable at the buy (no trade) or no market data; open = window not yet covered by complete data days. "
            "hit_rate = hits/(hits+misses). Net ROI = the fair net / buy (theoretical_net_roi_pct), values outside "
            f"{scorecard.ROI_CLEAN_RANGE} excluded (roi_excluded). strict_wins = hits that also win the STRICT grade. "
            "legacy_touch = the old touch-based grade of the same calls (a price observation reached the target), for "
            "comparison only; median_touch_suspect_hits counts legacy hits graded on a listing-median touch."
        ),
    }


# --------------------------------------------------------------------------- (b) snapshot replay


def _day_offsets(dates: list[str]) -> dict[str, int]:
    """Calendar-day offset of every daily close from the first one (== list index when no UTC day is missing, so
    hold and reference windows stay in real days if a day ever has no scan)."""
    parsed = []
    for d in dates:
        try:
            parsed.append((d, datetime.strptime(str(d), "%Y-%m-%d").date()))
        except ValueError:
            continue
    return {d: (dt - parsed[0][1]).days for d, dt in parsed} if parsed else {}


def day_span(dates: list[str]) -> int:
    """Number of calendar days covered by the daily closes (first..last inclusive)."""
    offs = _day_offsets(dates)
    return max(offs.values()) + 1 if offs else 0


def _daily_points(hist: dict) -> dict[int, dict[int, dict]]:
    """{item_id: {day_offset: {"min", "median", "qty", "auctions"}}} from the daily closes."""
    idx = _day_offsets(hist.get("dates") or [])
    out: dict[int, dict[int, dict]] = {}
    for key in sorted((k for k in (hist.get("items") or {}) if str(k).isdigit()), key=int):
        pts = {}
        for p in bnet_ah.get_item_history(hist, key):
            i = idx.get(p["date"])
            if i is not None and p["min"] > 0:
                pts[i] = p
        if pts:
            out[int(key)] = pts
    return out


def _tradeable(p: dict) -> bool:
    return p["min"] >= MIN_PRICE_COPPER and p["qty"] >= MIN_QTY and p["auctions"] >= MIN_AUCTIONS


def _dip_band(disc: float) -> str:
    return next(lbl for lo, hi, lbl in DIP_BANDS if lo <= disc < hi)


def _value_dip_tier(p: dict, disc: float, slope: float | None) -> str:
    """Replay confidence from the quant engine's ingredients: depth/liquidity, trend agreement (not a falling
    knife) and a plausible (non-outlier) discount. 3 of 3 = high, 2 = medium, else low."""
    score = int(p["auctions"] >= LIQUID_AUCTIONS and p["qty"] >= LIQUID_QTY)
    score += int(slope is not None and slope >= quant_engine.FALLING_KNIFE_SLOPE)
    score += int(disc < VALUE_DIP_OUTLIER_PCT)
    return "high" if score == 3 else ("medium" if score == 2 else "low")


def _grade_forward(entry: float, target: float, forward: list[dict], complete: bool) -> dict:
    """Walk later observations in order: floor (min buyout) >= target -> hit at the target; floor < 75% of the
    entry -> stopped out at that floor; otherwise at window end a miss marked to the last observed floor.
    Undecided while the window is still open -> pending; window over with no later observation -> unobserved.
    median_touch = some later listing median reached the target (the scorecard grader's looser test)."""
    touch = any(p["median"] >= target for p in forward) if forward else None
    for p in forward:
        if p["min"] >= target:
            return {"status": "hit", "roi": net_roi_pct(entry, target), "median_touch": touch}
        if p["min"] < entry * STOP_LOSS_FACTOR:
            return {"status": "miss", "roi": net_roi_pct(entry, p["min"]), "median_touch": touch}
    if not complete:
        return {"status": "pending", "roi": None, "median_touch": None}
    if not forward:
        return {"status": "unobserved", "roi": None, "median_touch": None}
    return {"status": "miss", "roi": net_roi_pct(entry, forward[-1]["min"]), "median_touch": touch}


def replay_value_dip(points: dict[int, dict[int, dict]], n_days: int) -> list[dict]:
    """One signal per (item, day) under the value-dip rule; at most one open position per item. Days are calendar
    offsets (see _day_offsets); n_days = day_span(dates)."""
    signals = []
    last = n_days - 1
    for iid in sorted(points):
        pts = points[iid]
        busy_until = -1
        for t in sorted(pts):
            if t <= busy_until:
                continue
            p = pts[t]
            prior = [pts[i] for i in range(max(0, t - REF_MAX_DAYS), t) if i in pts]
            if len(prior) < REF_MIN_DAYS or not _tradeable(p):
                continue
            ref = quant_engine.median([q["median"] for q in prior])
            if not ref or ref <= 0:
                continue
            disc = pct_below(p["min"], ref)
            if disc < VALUE_DIP_MIN_PCT:
                continue
            target = min(ref, p["median"])
            if target * AH_CUT <= p["min"]:
                continue  # no edge after the cut: not a tradeable signal
            slope, _r2 = quant_engine.linear_trend([(float(i - t), pts[i]["median"]) for i in range(max(0, t - REF_MAX_DAYS), t) if i in pts])
            end = t + DAILY_HOLD_DAYS
            forward = [pts[j] for j in range(t + 1, min(end, last) + 1) if j in pts]
            res = _grade_forward(float(p["min"]), float(target), forward, complete=end <= last)
            busy_until = end  # one position per item per hold window
            signals.append({
                "item_id": iid, "t": t, "tier": _value_dip_tier(p, disc, slope), "band": _dip_band(disc), **res,
            })
    return signals


def _run_snapshots(hist: dict) -> list[tuple[datetime, int, dict[int, tuple]]]:
    out = []
    for run in bnet_ah.get_runs(hist):
        dt = bnet_ah._parse_iso(run.get("ts"))
        if dt is None:
            continue
        dt = dt.astimezone(timezone.utc)
        out.append((dt, dt.astimezone(quant_engine.CT).hour, bnet_ah.decode_run(run)))
    out.sort(key=lambda x: x[0])
    return out


def replay_overnight(runs: list[tuple[datetime, int, dict[int, tuple]]]) -> list[dict]:
    """Late-night entries vs earlier prime-time floors, graded on later morning/prime runs within 24h."""
    signals = []
    if not runs:
        return signals
    newest = runs[-1][0]
    busy_until: dict[int, datetime] = {}
    for k, (dt, hr, rows) in enumerate(runs):
        if hr not in quant_engine.LATE_NIGHT_HOURS_CT:
            continue
        prime_runs = [r for r in runs[:k] if r[1] in quant_engine.PRIME_TIME_HOURS_CT and r[0] >= dt - timedelta(days=RUN_REF_DAYS)]
        for iid in sorted(rows):
            if busy_until.get(iid) and dt <= busy_until[iid]:
                continue
            mn, med, qty, auc = rows[iid]
            if not _tradeable({"min": mn, "qty": qty, "auctions": auc}):
                continue
            ref_vals = [r[2][iid][0] for r in prime_runs if iid in r[2] and r[2][iid][0] > 0]
            if len(ref_vals) < OVERNIGHT_REF_MIN_RUNS:
                continue
            target = quant_engine.median(ref_vals)
            if not target or pct_below(mn, target) < OVERNIGHT_MIN_DIP_PCT or target * AH_CUT <= mn:
                continue
            end = dt + timedelta(hours=RUN_HOLD_HOURS)
            forward = [
                {"min": r[2][iid][0], "median": r[2][iid][1]}
                for r in runs[k + 1:] if r[0] <= end and r[1] in SELL_HOURS_CT and iid in r[2]
            ]
            res = _grade_forward(float(mn), float(target), forward, complete=newest >= end)
            busy_until[iid] = end
            signals.append({"item_id": iid, "t": dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "tier": "medium", **res})
    return signals


def _rule_block(rule: str, strategy: str, description: str, signals: list[dict], tiered: bool, bands: bool) -> dict:
    block = {"rule": rule, "strategy": strategy, "description": description, "all": outcome_stats(signals)}
    if tiered:
        block["by_tier"] = [{"tier": t, **outcome_stats([s for s in signals if s["tier"] == t])} for t in CONFIDENCE_TIERS]
    if bands:
        block["by_discount_band"] = [{"band": lbl, **outcome_stats([s for s in signals if s.get("band") == lbl])} for _lo, _hi, lbl in DIP_BANDS]
    return block


def snapshot_replay(hist: dict | None) -> dict:
    hist = hist if isinstance(hist, dict) else {}
    dates = [d for d in (hist.get("dates") or []) if isinstance(d, str)]
    points = _daily_points(hist)
    runs = _run_snapshots(hist)
    dip = replay_value_dip(points, day_span(dates))
    night = replay_overnight(runs)
    late_runs = sum(1 for _dt, hr, _rows in runs if hr in quant_engine.LATE_NIGHT_HOURS_CT)
    prime_runs = sum(1 for _dt, hr, _rows in runs if hr in quant_engine.PRIME_TIME_HOURS_CT)
    return {
        "window": {
            "daily_first": dates[0] if dates else None,
            "daily_last": dates[-1] if dates else None,
            "daily_closes": len(dates),
            "runs": len(runs),
            "runs_first_utc": runs[0][0].strftime("%Y-%m-%dT%H:%M:%SZ") if runs else None,
            "runs_last_utc": runs[-1][0].strftime("%Y-%m-%dT%H:%M:%SZ") if runs else None,
            "late_night_runs": late_runs,
            "prime_time_runs": prime_runs,
            "items_with_daily_history": len(points),
            "history_updated_at_utc": hist.get("updated_at_utc"),
        },
        "rules": [
            _rule_block(
                "value_dip_daily", "Flips",
                f"Daily close min buyout >= {VALUE_DIP_MIN_PCT:g}% under the median of the prior {REF_MIN_DAYS}-{REF_MAX_DAYS} "
                f"daily listing medians (qty >= {MIN_QTY}, auctions >= {MIN_AUCTIONS}, min >= {MIN_PRICE_COPPER}c); buy at that "
                f"min, sell target min(ref median, that day's median); hit when a later daily close's floor reaches the "
                f"target within {DAILY_HOLD_DAYS}d, stop-loss at a floor < {STOP_LOSS_FACTOR:g}x entry, else marked to the "
                f"last floor in the window. Tiers: high = liquid (auc >= {LIQUID_AUCTIONS}, qty >= {LIQUID_QTY}) + trend "
                f">= {quant_engine.FALLING_KNIFE_SLOPE:g}%/d + discount < {VALUE_DIP_OUTLIER_PCT:g}%; medium = 2 of 3; low = rest.",
                dip, tiered=True, bands=True,
            ),
            _rule_block(
                "overnight_late_night_runs", "Overnight",
                f"Per-run snapshot taken 10 PM-2 AM CT with min buyout >= {OVERNIGHT_MIN_DIP_PCT:g}% under the median of the "
                f"item's earlier prime-time (5-10 PM CT) run floors (>= {OVERNIGHT_REF_MIN_RUNS} runs, {RUN_REF_DAYS}d); "
                f"hit when a later 8 AM-10 PM CT run floor reaches that median within {RUN_HOLD_HOURS}h.",
                night, tiered=False, bands=False,
            ),
        ],
        "method": (
            "Signals use only data recorded up to the entry snapshot; outcomes use only later recorded snapshots inside "
            "the hold window. Net ROI after the 5% AH cut. pending = hold window not over and no decisive later "
            "snapshot yet; unobserved = window over but the item was absent from every later snapshot. One open "
            "position per item and rule. median_touch_rate = share of resolved signals where a later listing median "
            "reached the target (the scorecard grader's looser test). Daily closes are the last scan of each UTC day."
        ),
    }


# --------------------------------------------------------------------------- entry points


def run(history: dict | None, sc: dict | None) -> dict:
    return {
        "version": BACKTEST_VERSION,
        "low_sample_n": LOW_SAMPLE_N,
        "ah_cut": round(1 - AH_CUT, 2),
        "scorecard_replay": scorecard_replay(sc),
        "snapshot_replay": snapshot_replay(history),
    }


def dumps(result: dict) -> str:
    return json.dumps(result, indent=1, sort_keys=True, allow_nan=False) + "\n"


def write(result: dict, path: Path = OUT_PATH) -> bool:
    """Write atomically; returns True when the content changed."""
    text = dumps(result)
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def main() -> int:
    try:
        hist = bnet_ah.load_full_ah_history()
    except Exception as e:  # noqa: BLE001
        print(f"[backtest] WARN full-AH history unavailable ({e})", file=sys.stderr)
        hist = {}
    sc = scorecard.load_json(SCORECARD_PATH, {})
    res = run(hist, sc)
    write(res)
    sr, sn = res["scorecard_replay"]["totals"], res["snapshot_replay"]["rules"][0]["all"]
    print(
        f"[backtest] scorecard {sr['calls']} calls ({sr['resolved']} resolved, hit {sr['hit_rate_pct']}%) | "
        f"value_dip {sn['n_signals']} signals ({sn['resolved']} resolved, {sn['pending']} pending, hit {sn['hit_rate_pct']}%)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
