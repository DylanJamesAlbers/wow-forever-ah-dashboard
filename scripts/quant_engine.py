#!/usr/bin/env python3
"""Deterministic quantitative engine (Wave 3) for the WoW: Forever AH dashboard.

Every number here is computed from observed data only:
  - data/full_ah_history.json.gz  daily rollups (30d, one row per UTC day) + per-run snapshots (v4, ~14d)
  - the current Battle.net aggregate row (min buyout, median, qty, auctions, qty within 5%/15% of min)
  - Forever AH 14-day hourly cycle metrics (latest.json cycle_metrics) and Forever AH sold/day
  - data/scorecard.json graded calls (strategy hit rates)
When a metric lacks the minimum number of samples it is None and the sample count is reported next to it,
so the dashboard can show "insufficient data (n=…)". Nothing is guessed, interpolated or filled in.

Per item (`compute_item_quant`):
  price series       one value per UTC day = median of that day's per-run listing medians, or the daily
                     rollup median when no run snapshot exists for the day (v3 history / older days)
  med7 / med14       median of the daily values in the last 7 / 14 days (needs >= 4 / >= 7 days)
  sma7 / sma14       arithmetic mean over the same windows (same minimums)
  ema7 / ema14       exponential moving average, alpha = 2 / (span + 1), seeded with the first value of
                     the last 30 days (needs >= 4 / >= 7 daily values)
  trend              OLS fit of ln(price) on day offset over 14 days -> slope % per day = (e^b - 1) * 100,
                     fit quality R^2 (needs >= 5 days spanning >= 4 days)
  vol                sample stdev of daily log returns (%), 14 days (needs >= 5 daily values)
  bb                 Bollinger-style bands: SMA +/- 2 sigma (population stdev of the daily values) over
                     14 days, else 7 days (needs >= 5 values in the window)
  z                  (current min buyout - median) / sigma, median/sigma from the same window as bb
  liq                0-100 liquidity/buyout-wall score from the live auction distribution:
                       35 * min(1, log10(1 + auctions) / 2)            (100 auctions = full)
                     + 25 * min(1, log10(1 + total_qty) / 3)           (1,000 units = full)
                     + 40 * min(1, log10(1 + sold/day) / log10(501))   (500 sold/day = full; 0 if unknown)
                     x wall factor: share of supply within 5% of min above 50% scales the score down
                       linearly to x0.5 at 100% (a buyout wall caps resale price)
  intraday           CT windows late night 10 PM-2 AM, prime time 5-10 PM, morning 8 AM-12 PM:
                     source "runs" = mean min buyout of our own per-run snapshots (>= 3 runs per window,
                     14 days), else "fah_hourly" = Forever AH 14d hourly averages (>= 6 hourly samples).
                     Older cycle metrics only have "day 10 AM-9 PM" instead of prime time: labelled as such.
  reset              Tue 9:00 AM CT reset momentum: per reset, mean price in the 24h after vs the 24h before
                     (%), median across resets; runs need >= 2 snapshots per side, hourly >= 6 per side
  targets            sell = min(med7, med14, current listing median) (observed, conservative)
                     buy cap = floor(sell * 0.95 / 1.10)  (>= 10% net ROI after the 5% AH cut)
                     buy = min(current min buyout, buy cap); net/unit = round(round(sell) * 0.95) - round(buy)
  confidence         0-100, see `confidence_score` (formula documented there and in README)

Pure Python 3.12 standard library.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bnet_ah  # noqa: E402
import scorecard  # noqa: E402

DATA_DIR = ROOT / "data"
LATEST_PATH = DATA_DIR / "latest.json"
SCORECARD_PATH = DATA_DIR / "scorecard.json"
CT = ZoneInfo("America/Chicago")
AH_CUT = 0.95
QUANT_VERSION = 1

LATE_NIGHT_HOURS_CT = frozenset({22, 23, 0, 1})  # 10 PM - 2 AM CT
PRIME_TIME_HOURS_CT = frozenset({17, 18, 19, 20, 21})  # 5 PM - 10 PM CT
MORNING_HOURS_CT = frozenset({8, 9, 10, 11})  # 8 AM - 12 PM CT
RESET_WEEKDAY = 1  # Tuesday
RESET_HOUR_CT = 9  # 9:00 AM CT NA weekly reset

WINDOW_MIN_POINTS = {7: 4, 14: 7}
EMA_LOOKBACK_DAYS = 30
TREND_MIN_POINTS = 5
TREND_MIN_SPAN_DAYS = 4.0
VOL_MIN_POINTS = 5
BAND_MIN_POINTS = 5
RUNS_MIN_PER_WINDOW = 3
HOURLY_MIN_PER_WINDOW = 6
RESET_MIN_RUNS_PER_SIDE = 2
RESET_MIN_HOURLY_PER_SIDE = 6
TARGET_NET_ROI = 0.10
VALUE_EDGE_PCT = 5.0  # "below median" signal threshold
FALLING_KNIFE_SLOPE = -1.0  # % per day

# Confidence score weights (sum = 100). Each component is a 0..1 sub-score multiplied by its weight.
CONF_WEIGHTS = {
    "sample": 15,  # observations in 14d (run snapshots + daily rollup days without runs) / 28
    "depth": 10,  # history span in days / 14
    "liquidity": 20,  # liquidity score / 100
    "volatility": 15,  # 1 - daily return vol % / 30 (unknown vol = 0)
    "agreement": 25,  # agreeing signals / available signals (none available = 0)
    "track_record": 15,  # Wilson 95% lower bound of the strategy's scorecard hit rate (no graded calls = 0)
}
CONF_FULL_OBS = 28
CONF_FULL_DAYS = 14.0
CONF_VOL_CEIL_PCT = 30.0
CONF_BANDS = ((70, "high"), (45, "medium"), (0, "low"))

# Which items get a quant record (keeps latest.json small: ~150 items, not the whole AH)
CRAFT_CORE_LIMITS = {"alchemy": 100, "tailoring": 100}  # = rows shown in the craft table
CRAFT_OTHER_LIMIT = 8  # top profitable cross-market recipes per other profession
FLIP_BUCKETS = ("underpriced_snipes", "thin_supply_resets", "high_velocity_flips")
BUY_SIDE_STRATEGIES = frozenset({"Flips", "Overnight"})
# Shadow Priest / caster raid-night consumables (Classic item ids; only those observed on the AH get a record)
RAID_CONSUMABLES = (
    (13512, "Flask of Supreme Power", "Flask"),
    (13511, "Flask of Distilled Wisdom", "Flask"),
    (13454, "Greater Arcane Elixir", "Elixir"),
    (9264, "Elixir of Shadow Power", "Elixir"),
    (9179, "Elixir of Greater Intellect", "Elixir"),
    (9155, "Arcane Elixir", "Elixir"),
    (13444, "Major Mana Potion", "Potion"),
    (13443, "Superior Mana Potion", "Potion"),
    (20520, "Dark Rune", "Rune"),
    (12662, "Demonic Rune", "Rune"),
    (20749, "Brilliant Wizard Oil", "Oil"),
    (20750, "Wizard Oil", "Oil"),
    (20748, "Brilliant Mana Oil", "Oil"),
    (13931, "Nightfin Soup", "Food"),
    (18254, "Runn Tum Tuber Surprise", "Food"),
)


# --------------------------------------------------------------------------- small stats helpers


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def mean(vals: list[float]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def pstdev(vals: list[float]) -> float | None:
    if len(vals) < 2:
        return None
    m = sum(vals) / len(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))


def ema(vals: list[float], span: int) -> float | None:
    if not vals:
        return None
    alpha = 2.0 / (span + 1.0)
    e = vals[0]
    for v in vals[1:]:
        e = alpha * v + (1.0 - alpha) * e
    return e


def linear_trend(points: list[tuple[float, float]]) -> tuple[float | None, float | None]:
    """OLS of ln(price) on x (days). Returns (slope % per day, R^2)."""
    pts = [(x, math.log(p)) for x, p in points if p and p > 0]
    n = len(pts)
    if n < 2:
        return None, None
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    if sxx <= 0:
        return None, None
    b = sum((x - mx) * (y - my) for x, y in pts) / sxx
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for _, y in pts)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in pts)
    r2 = 1.0 if ss_tot <= 1e-12 else max(0.0, 1.0 - ss_res / ss_tot)
    return (math.exp(b) - 1.0) * 100.0, r2


def log_return_vol(vals: list[float]) -> float | None:
    rets = [math.log(b / a) for a, b in zip(vals, vals[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return None
    m = sum(rets) / len(rets)
    return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1)) * 100.0


def wilson_lower(hits: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = hits / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def _ri(v) -> int | None:
    return int(round(v)) if isinstance(v, (int, float)) and math.isfinite(v) else None


def _r(v, nd: int = 1) -> float | None:
    return round(v, nd) if isinstance(v, (int, float)) and math.isfinite(v) else None


def _pct(a, b) -> float | None:
    a, b = _num(a), _num(b)
    return (a / b - 1.0) * 100.0 if (a is not None and b) else None


# --------------------------------------------------------------------------- CT windows & reset momentum


def ct_window_stats(obs: list[tuple[datetime, float]]) -> dict:
    """Mean price and sample count per CT window for (utc datetime, price) observations."""
    buckets: dict[str, list[float]] = {"late_night": [], "prime_time": [], "morning": []}
    for dt, price in obs:
        if not price or price <= 0:
            continue
        hr = dt.astimezone(CT).hour
        if hr in LATE_NIGHT_HOURS_CT:
            buckets["late_night"].append(price)
        if hr in PRIME_TIME_HOURS_CT:
            buckets["prime_time"].append(price)
        if hr in MORNING_HOURS_CT:
            buckets["morning"].append(price)
    return {k: {"avg_copper": _ri(mean(v)), "samples": len(v)} for k, v in buckets.items()}


def reset_momentum(obs: list[tuple[datetime, float]], min_per_side: int) -> dict:
    """Tue 9:00 AM CT reset: mean price in the 24h after vs the 24h before each reset in the data.

    pct = median over resets with >= min_per_side samples on both sides; n_pre/n_post = samples used."""
    pts = sorted((dt.astimezone(timezone.utc), p) for dt, p in obs if p and p > 0)
    res = {"pct": None, "weeks": 0, "n_pre": 0, "n_post": 0}
    if not pts:
        return res
    first_ct = pts[0][0].astimezone(CT).date()
    last_ct = pts[-1][0].astimezone(CT).date()
    pcts: list[float] = []
    day = first_ct
    while day <= last_ct:
        if day.weekday() == RESET_WEEKDAY:
            reset = datetime(day.year, day.month, day.day, RESET_HOUR_CT, tzinfo=CT).astimezone(timezone.utc)
            pre = [p for dt, p in pts if reset - timedelta(hours=24) <= dt < reset]
            post = [p for dt, p in pts if reset <= dt < reset + timedelta(hours=24)]
            if len(pre) >= min_per_side and len(post) >= min_per_side:
                pcts.append((mean(post) / mean(pre) - 1.0) * 100.0)
                res["n_pre"] += len(pre)
                res["n_post"] += len(post)
        day += timedelta(days=1)
    if pcts:
        res["pct"] = _r(median(pcts))
        res["weeks"] = len(pcts)
    return res


# --------------------------------------------------------------------------- series from history


def daily_series(history: dict, item_id: int, run_metas: list[dict], run_rows: list[tuple]) -> list[dict]:
    """One point per UTC day: median of that day's run medians/mins, else the daily rollup row."""
    by_day_runs: dict[str, list[tuple]] = {}
    for idx, mn, med, qty, auc in run_rows:
        ts = run_metas[idx].get("ts") or ""
        by_day_runs.setdefault(ts[:10], []).append((mn, med, qty, auc))
    out: dict[str, dict] = {}
    for p in bnet_ah.get_item_history(history, item_id):
        if p["median"] > 0:
            out[p["date"]] = {"date": p["date"], "median": float(p["median"]), "min": float(p["min"]), "runs": 0}
    for day, rows in by_day_runs.items():
        out[day] = {
            "date": day,
            "median": float(median([r[1] for r in rows])),
            "min": float(median([r[0] for r in rows])),
            "runs": len(rows),
        }
    return [out[d] for d in sorted(out)]


def _day_offset(day: str, anchor: datetime) -> float:
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (d - anchor).total_seconds() / 86400.0


def _window(series: list[dict], anchor: datetime, days: int) -> list[dict]:
    cutoff = (anchor - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    end = anchor.strftime("%Y-%m-%d")
    return [p for p in series if cutoff <= p["date"] <= end]


# --------------------------------------------------------------------------- liquidity


def liquidity(row: dict | None, sold_per_day: float | None) -> dict:
    """Liquidity / buyout-wall depth from the live auction distribution (formula in module docstring)."""
    row = row or {}
    auc = _num(row.get("auction_count"))
    qty = _num(row.get("total_qty"))
    q5 = _num(row.get("qty_within_5pct"))
    q15 = _num(row.get("qty_within_15pct"))
    spd = _num(sold_per_day)
    wall = (q5 / qty) if (q5 is not None and qty) else None
    score = None
    if auc is not None or qty is not None:
        depth = 35.0 * min(1.0, math.log10(1 + max(0.0, auc or 0)) / 2.0)
        units = 25.0 * min(1.0, math.log10(1 + max(0.0, qty or 0)) / 3.0)
        vel = 40.0 * min(1.0, math.log10(1 + max(0.0, spd)) / math.log10(501)) if spd is not None else 0.0
        factor = 1.0 - 0.5 * max(0.0, (wall - 0.5) / 0.5) if wall is not None else 1.0
        score = max(0.0, min(100.0, (depth + units + vel) * factor))
    return {
        "score": _ri(score),
        "auctions": _ri(auc),
        "qty": _ri(qty),
        "q5": _ri(q5),
        "q15": _ri(q15),
        "wall_pct": _r(wall * 100.0) if wall is not None else None,
        "sold_per_day": _r(spd),
    }


# --------------------------------------------------------------------------- intraday / reset sources


def _blend_windows(parts: list[tuple[str, dict, dict, dict, int]]) -> dict:
    """Blend per-source CT window averages. Each part = (src, late, prime, morning, weight) with
    {"avg_copper", "samples"} windows. Every source gets the SAME weight in the late and prime averages
    (w = min(late n, prime n) of that source), so the late-vs-prime ratio always compares the same source
    mix (Forever AH p10 hourly prices vs our Battle.net min buyouts never bias the spread)."""
    tot_w = sum(w for *_x, w in parts)
    late = sum(p[1]["avg_copper"] * p[4] for p in parts) / tot_w
    prime = sum(p[2]["avg_copper"] * p[4] for p in parts) / tot_w
    morn_parts = [p for p in parts if p[3].get("avg_copper") and (p[3].get("samples") or 0) >= p[3].get("min", 1)]
    morn = (sum(p[3]["avg_copper"] * p[4] for p in morn_parts) / sum(p[4] for p in morn_parts)) if len(morn_parts) == len(parts) else None
    return {
        "src": "+".join(p[0] for p in parts),
        "late": {"avg": _ri(late), "n": sum(int(p[1]["samples"]) for p in parts)},
        "prime": {"avg": _ri(prime), "n": sum(int(p[2]["samples"]) for p in parts), "label": "5–10 PM"},
        "morning": {"avg": _ri(morn), "n": sum(int(p[3].get("samples") or 0) for p in parts)},
        "late_vs_prime_pct": _r(_pct(late, prime)),
        "blend": [
            {"src": p[0], "late": {"avg": _ri(p[1]["avg_copper"]), "n": int(p[1]["samples"])},
             "prime": {"avg": _ri(p[2]["avg_copper"]), "n": int(p[2]["samples"])}, "w": p[4],
             "late_vs_prime_pct": _r(_pct(p[1]["avg_copper"], p[2]["avg_copper"]))}
            for p in parts
        ],
    }


def intraday_evidence(run_obs: list[tuple[datetime, float]], cycle: dict | None) -> dict:
    """Late night vs prime time (and morning): Forever AH 14d hourly CT windows and our per-run scans.

    Both sufficient -> sample-weighted blend (src "fah_hourly+runs", per-source numbers in "blend"), so the
    Forever AH hourly spread is usable from the first run and our own snapshots gain weight as they
    accumulate; only one sufficient -> that source alone."""
    runs = ct_window_stats(run_obs)
    runs_ok = runs["late_night"]["samples"] >= RUNS_MIN_PER_WINDOW and runs["prime_time"]["samples"] >= RUNS_MIN_PER_WINDOW
    cyc = cycle if isinstance(cycle, dict) and cycle.get("resolution") == "hour" else {}
    ctw = cyc.get("ct_windows") if isinstance(cyc.get("ct_windows"), dict) else None
    if runs_ok and ctw:
        h_late, h_prime, h_morn = ctw.get("late_night") or {}, ctw.get("prime_time") or {}, ctw.get("morning") or {}
        h_ok = (min(int(h_late.get("samples") or 0), int(h_prime.get("samples") or 0)) >= HOURLY_MIN_PER_WINDOW
                and _num(h_late.get("avg_copper")) and _num(h_prime.get("avg_copper")))
        if h_ok:
            r_late, r_prime, r_morn = runs["late_night"], runs["prime_time"], runs["morning"]
            return _blend_windows([
                ("fah_hourly", h_late, h_prime, dict(h_morn, min=HOURLY_MIN_PER_WINDOW),
                 min(int(h_late["samples"]), int(h_prime["samples"]))),
                ("runs", r_late, r_prime, dict(r_morn, min=RUNS_MIN_PER_WINDOW),
                 min(int(r_late["samples"]), int(r_prime["samples"]))),
            ])
    if runs_ok:
        late, prime, morn = runs["late_night"], runs["prime_time"], runs["morning"]
        return {
            "src": "runs",
            "late": {"avg": late["avg_copper"], "n": late["samples"]},
            "prime": {"avg": prime["avg_copper"], "n": prime["samples"], "label": "5–10 PM"},
            "morning": {"avg": morn["avg_copper"] if morn["samples"] >= RUNS_MIN_PER_WINDOW else None, "n": morn["samples"]},
            "late_vs_prime_pct": _r(_pct(late["avg_copper"], prime["avg_copper"])),
        }
    ow = cyc.get("overnight_window") if isinstance(cyc.get("overnight_window"), dict) else None
    late = prime = morn = None
    label = "5–10 PM"
    if ctw:
        late, prime, morn = ctw.get("late_night") or {}, ctw.get("prime_time") or {}, ctw.get("morning") or {}
    elif ow:
        smp = ow.get("samples") or {}
        late = {"avg_copper": ow.get("late_night_avg_copper"), "samples": smp.get("late_night") or 0}
        prime = {"avg_copper": ow.get("daytime_avg_copper"), "samples": smp.get("daytime") or 0}
        morn = {"avg_copper": ow.get("morning_avg_copper"), "samples": smp.get("morning") or 0}
        label = "day 10 AM–9 PM"
    if late and prime and (late.get("samples") or 0) >= HOURLY_MIN_PER_WINDOW and (prime.get("samples") or 0) >= HOURLY_MIN_PER_WINDOW:
        m_ok = (morn or {}).get("samples", 0) >= HOURLY_MIN_PER_WINDOW
        return {
            "src": "fah_hourly",
            "late": {"avg": _ri(late.get("avg_copper")), "n": int(late.get("samples") or 0)},
            "prime": {"avg": _ri(prime.get("avg_copper")), "n": int(prime.get("samples") or 0), "label": label},
            "morning": {"avg": _ri((morn or {}).get("avg_copper")) if m_ok else None, "n": int((morn or {}).get("samples") or 0)},
            "late_vs_prime_pct": _r(_pct(late.get("avg_copper"), prime.get("avg_copper"))),
        }
    # Insufficient data: report the best sample counts we have, no averages
    n_late = max(runs["late_night"]["samples"], int((late or {}).get("samples") or 0))
    n_prime = max(runs["prime_time"]["samples"], int((prime or {}).get("samples") or 0))
    n_morn = max(runs["morning"]["samples"], int((morn or {}).get("samples") or 0))
    return {
        "src": None,
        "late": {"avg": None, "n": n_late},
        "prime": {"avg": None, "n": n_prime, "label": label},
        "morning": {"avg": None, "n": n_morn},
        "late_vs_prime_pct": None,
    }


def reset_evidence(run_obs: list[tuple[datetime, float]], cycle: dict | None) -> dict:
    by_runs = reset_momentum(run_obs, RESET_MIN_RUNS_PER_SIDE)
    if by_runs["weeks"]:
        return {**by_runs, "src": "runs"}
    rm = (cycle or {}).get("reset_momentum") if isinstance(cycle, dict) else None
    if isinstance(rm, dict) and rm.get("weeks") and _num(rm.get("pct")) is not None:
        return {
            "pct": _r(rm.get("pct")),
            "weeks": int(rm.get("weeks") or 0),
            "n_pre": int(rm.get("n_pre") or 0),
            "n_post": int(rm.get("n_post") or 0),
            "src": "fah_hourly",
        }
    n_pre = max(by_runs["n_pre"], int((rm or {}).get("n_pre") or 0))
    n_post = max(by_runs["n_post"], int((rm or {}).get("n_post") or 0))
    return {"pct": None, "weeks": 0, "n_pre": n_pre, "n_post": n_post, "src": None}


# --------------------------------------------------------------------------- confidence


def confidence_score(
    obs: int,
    span_days: float,
    liq_score: int | None,
    vol_pct: float | None,
    agree: int,
    available: int,
    strat_hits: int,
    strat_graded: int,
) -> tuple[int, str, dict]:
    """Confidence 0-100 = sum(weight_i * s_i), each s_i clamped to [0, 1]:

      sample       s = min(1, obs / 28)                 obs = run snapshots + daily-only days in 14d
      depth        s = min(1, span_days / 14)
      liquidity    s = liq_score / 100                  (unknown = 0)
      volatility   s = max(0, 1 - vol_pct / 30)         (unknown = 0)
      agreement    s = agree / available                (no signals available = 0)
      track_record s = Wilson 95% lower bound of the strategy hit rate hits / (hits + misses) from
                       scorecard.json (no graded calls = 0, small samples are shrunk towards 0)
    Weights: sample 15, depth 10, liquidity 20, volatility 15, agreement 25, track_record 15.
    Bands: >= 70 high, >= 45 medium, else low. The weights are fixed heuristics; the track-record term is
    the empirical anchor and moves with realized scorecard outcomes."""
    parts_s = {
        "sample": min(1.0, max(0, obs) / CONF_FULL_OBS),
        "depth": min(1.0, max(0.0, span_days) / CONF_FULL_DAYS),
        "liquidity": min(1.0, max(0.0, (liq_score or 0) / 100.0)),
        "volatility": max(0.0, 1.0 - vol_pct / CONF_VOL_CEIL_PCT) if vol_pct is not None else 0.0,
        "agreement": (agree / available) if available else 0.0,
        "track_record": wilson_lower(strat_hits, strat_graded),
    }
    parts = {k: round(CONF_WEIGHTS[k] * min(1.0, max(0.0, s)), 1) for k, s in parts_s.items()}
    score = int(round(max(0.0, min(100.0, sum(parts.values())))))
    band = next(lbl for lo, lbl in CONF_BANDS if score >= lo)
    return score, band, parts


def confidence_from_record(rec: dict, strategy_stats: dict | None) -> tuple[int, str, dict]:
    """Recompute (score, band, parts) from a stored quant record: every input is stored (rounded the same
    way it was used), so the breakdown shown on the dashboard reproduces `conf` exactly."""
    st = (strategy_stats or {}).get(rec.get("strategy") or "Other") or {}
    hits, misses = int(st.get("hits") or 0), int(st.get("misses") or 0)
    agree = rec.get("agree") or [0, 0]
    score, band, parts = confidence_score(
        int(rec.get("obs") or 0),
        float(rec.get("span_d") or 0.0),
        (rec.get("liq") or {}).get("score"),
        (rec.get("vol") or {}).get("pct"),
        int(agree[0]),
        int(agree[1]),
        hits,
        hits + misses,
    )
    # Trap Shield soft warnings (scripts/trap_filters.py) lower confidence; the parts stay the six weighted terms
    pen = (rec.get("trap") or {}).get("penalty") if isinstance(rec.get("trap"), dict) else None
    if isinstance(pen, int) and not isinstance(pen, bool) and pen > 0:
        score = max(0, score - pen)
        band = next(lbl for lo, lbl in CONF_BANDS if score >= lo)
    return score, band, parts


# --------------------------------------------------------------------------- per-item engine


def compute_item_quant(
    item_id: int,
    *,
    history: dict,
    run_metas: list[dict],
    run_rows: list[tuple],
    current: dict | None,
    cycle: dict | None = None,
    sold_per_day: float | None = None,
    strategy: str = "Other",
    strategy_stats: dict | None = None,
    anchor: datetime | None = None,
    name: str | None = None,
    contexts: list[str] | None = None,
) -> dict:
    """Quant record for one item. `current` = live aggregate row (min_buyout, median, total_qty,
    auction_count, qty_within_5pct, qty_within_15pct); missing fields stay None."""
    series = daily_series(history, item_id, run_metas, run_rows)
    if anchor is None:
        dates = history.get("dates") or []
        last = dates[-1] if dates else (series[-1]["date"] if series else None)
        anchor = datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=timezone.utc) if last else datetime.now(timezone.utc)

    w7 = [p["median"] for p in _window(series, anchor, 7)]
    w14_pts = _window(series, anchor, 14)
    w14 = [p["median"] for p in w14_pts]
    ema_vals = [p["median"] for p in _window(series, anchor, EMA_LOOKBACK_DAYS)]

    def win_stat(vals: list[float], days: int, fn):
        return fn(vals) if len(vals) >= WINDOW_MIN_POINTS[days] else None

    med7, med14 = win_stat(w7, 7, median), win_stat(w14, 14, median)
    sma7, sma14 = win_stat(w7, 7, mean), win_stat(w14, 14, mean)
    ema7 = ema(ema_vals, 7) if len(ema_vals) >= WINDOW_MIN_POINTS[7] else None
    ema14 = ema(ema_vals, 14) if len(ema_vals) >= WINDOW_MIN_POINTS[14] else None

    # Trend (14d, log-linear)
    slope = r2 = None
    if len(w14_pts) >= TREND_MIN_POINTS:
        xs = [_day_offset(p["date"], anchor) for p in w14_pts]
        if max(xs) - min(xs) >= TREND_MIN_SPAN_DAYS:
            slope, r2 = linear_trend(list(zip(xs, w14)))

    vol = log_return_vol(w14) if len(w14) >= VOL_MIN_POINTS else None

    # Bands / z-score window: 14d if it has enough points, else 7d
    band_vals, band_win = (w14, 14) if len(w14) >= BAND_MIN_POINTS else (w7, 7)
    bb = None
    sigma = None
    band_mid = None
    if len(band_vals) >= BAND_MIN_POINTS:
        sigma = pstdev(band_vals)
        band_mid = mean(band_vals)
        if sigma is not None:
            bb = {"lo": _ri(max(0.0, band_mid - 2 * sigma)), "mid": _ri(band_mid), "hi": _ri(band_mid + 2 * sigma), "win": band_win, "n": len(band_vals)}

    cur = current or {}
    cur_min = _num(cur.get("min_buyout"))
    cur_min = cur_min if cur_min and cur_min > 0 else None
    cur_med = _num(cur.get("median"))
    cur_med = cur_med if cur_med and cur_med > 0 else None
    med_ref, med_ref_lbl = (med14, "14d") if med14 is not None else ((med7, "7d") if med7 is not None else (None, None))
    pct_vs_med = _pct(cur_min, med_ref)
    z_med = median(band_vals) if len(band_vals) >= BAND_MIN_POINTS else None
    z = (cur_min - z_med) / sigma if (cur_min is not None and z_med is not None and sigma) else None

    liq = liquidity(cur if cur else None, sold_per_day)

    # Run observations for intraday / reset (min buyout = the price you can buy at)
    cutoff = (anchor + timedelta(days=1) - timedelta(days=bnet_ah.RUN_SNAPSHOT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_obs = []
    for idx, mn, _med, _qty, _auc in run_rows:
        ts = run_metas[idx].get("ts")
        if ts and ts >= cutoff and mn > 0:
            dt = bnet_ah._parse_iso(ts)
            if dt:
                run_obs.append((dt, float(mn)))
    intraday = intraday_evidence(run_obs, cycle)
    reset = reset_evidence(run_obs, cycle)

    # Targets from observed medians (conservative)
    sell_basis = [v for v in (med7, med14) if v is not None]
    targets = {"buy": None, "sell": None, "buy_cap": None, "net": None, "roi_pct": None, "buy_now": None}
    if sell_basis:
        sell = min(sell_basis + ([cur_med] if cur_med is not None else []))
        buy_cap = math.floor(sell * AH_CUT / (1.0 + TARGET_NET_ROI))
        buy = min(cur_min, buy_cap) if cur_min is not None else buy_cap
        # net/roi are derived from the displayed integer buy/sell so the card arithmetic adds up exactly
        buy_i, sell_i = _ri(buy), _ri(sell)
        net = int(round(sell_i * AH_CUT)) - buy_i
        targets = {
            "buy": buy_i,
            "sell": sell_i,
            "buy_cap": int(buy_cap),
            "net": net,
            "roi_pct": _r(net / buy_i * 100.0) if buy_i else None,
            "buy_now": (cur_min <= buy_cap) if cur_min is not None else None,
        }

    # Signal agreement with the trade thesis (buy side: dip entry; sell side: healthy exit price)
    side = "buy" if strategy in BUY_SIDE_STRATEGIES else "sell"
    signals: dict[str, bool | None] = {}
    if side == "buy":
        signals["value"] = (pct_vs_med <= -VALUE_EDGE_PCT) if pct_vs_med is not None else None
        signals["trend"] = (slope >= FALLING_KNIFE_SLOPE) if slope is not None else None
        signals["margin"] = targets["buy_now"]
        signals["intraday"] = (intraday["late_vs_prime_pct"] <= 0) if intraday["late_vs_prime_pct"] is not None else None
    else:
        ref_now = cur_med if cur_med is not None else cur_min
        signals["value"] = (ref_now >= med_ref * 0.97) if (ref_now is not None and med_ref) else None
        signals["trend"] = (slope >= 0) if slope is not None else None
        signals["zscore"] = (z >= -1.0) if z is not None else None
    signals["reset"] = (reset["pct"] >= 0) if reset["pct"] is not None else None
    available = sum(1 for v in signals.values() if v is not None)
    agree = sum(1 for v in signals.values() if v is True)

    obs14 = sum(max(1, p["runs"]) for p in w14_pts)
    span = (_day_offset(series[-1]["date"], anchor) - _day_offset(series[0]["date"], anchor) + 1) if series else 0.0

    rec = {
        "name": name,
        "strategy": strategy,
        "ctx": sorted(contexts or []),
        "cur": _ri(cur_min),
        "cur_med": _ri(cur_med),
        "med7": _ri(med7), "n7": len(w7),
        "med14": _ri(med14), "n14": len(w14),
        "sma7": _ri(sma7), "sma14": _ri(sma14),
        "ema7": _ri(ema7), "ema14": _ri(ema14), "n_ema": len(ema_vals),
        "pct_vs_med": _r(pct_vs_med), "med_ref": med_ref_lbl,
        "z": _r(z, 2),
        "trend": {"slope_pct_d": _r(slope, 2), "r2": _r(r2, 2), "n": len(w14_pts)},
        "vol": {"pct": _r(vol), "n": max(0, len(w14) - 1)},
        "bb": bb,
        "obs": obs14,
        "runs": len(run_obs),
        "days": len(series),
        "span_d": _r(span),
        "liq": liq,
        "intraday": intraday,
        "reset": reset,
        "targets": targets,
        "signals": signals,
        "agree": [agree, available],
    }
    rec["conf"], rec["conf_band"], _parts = confidence_from_record(rec, strategy_stats)
    return rec


# --------------------------------------------------------------------------- latest.json integration


def _cooldown_item_ids(latest: dict, name_to_id: dict[str, int]) -> set[int]:
    ids: set[int] = set()
    for cd in (latest.get("cooldown_margins") or {}).values():
        if not isinstance(cd, dict):
            continue
        names = [cd.get("product")] + [r.get("name") for r in cd.get("reagents") or [] if isinstance(r, dict)]
        for n in names:
            iid = name_to_id.get(str(n or "").lower())
            if iid:
                ids.add(iid)
    return ids


def collect_targets(latest: dict) -> dict[int, dict]:
    """Items that get a quant record, with their contexts and primary strategy.

    Contexts: overnight (screener candidates), flip (full-AH snipes/resets/flips), craft (top recipe outputs),
    tracked (watchlist), cooldown (cooldown products/reagents). Primary strategy priority:
    Overnight > Flips > Cooldowns > Crafting; tracked-only items are crafting inputs/outputs -> Crafting."""
    targets: dict[int, dict] = {}

    def add(iid, name, ctx: str) -> None:
        if not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0:
            return
        t = targets.setdefault(iid, {"name": name, "contexts": set()})
        t["contexts"].add(ctx)
        if not t.get("name") and name:
            t["name"] = name

    oc = latest.get("overnight_candidates") or {}
    for c in oc.get("candidates") or []:
        if isinstance(c, dict):
            add(c.get("item_id"), c.get("item_name"), "overnight")
    fah = latest.get("full_ah") or {}
    if isinstance(fah, dict):
        for bucket in FLIP_BUCKETS:
            for r in fah.get(bucket) or []:
                if isinstance(r, dict):
                    add(r.get("item_id"), r.get("name"), "flip")
    crafting = latest.get("crafting") or {}
    for prof, rows in crafting.items():
        if not isinstance(rows, list):
            continue
        if prof in CRAFT_CORE_LIMITS:
            # Player professions: every row the craft table shows (same order/limit as the dashboard)
            picked = [r for r in rows[: CRAFT_CORE_LIMITS[prof]] if isinstance(r, dict)]
        else:
            picked = sorted((r for r in rows if isinstance(r, dict) and (r.get("profit") or 0) > 0),
                            key=lambda r: r.get("profit") or 0, reverse=True)[:CRAFT_OTHER_LIMIT]
        for r in picked:
            item = r.get("item") or {}
            add(item.get("item_id"), item.get("name") or r.get("recipe_name"), "craft")
    name_to_id: dict[str, int] = {}
    for t in latest.get("tracked_items") or []:
        if isinstance(t, dict) and isinstance(t.get("item_id"), int):
            add(t["item_id"], t.get("name"), "tracked")
            name_to_id[str(t.get("name") or "").lower()] = t["item_id"]
    for iid in _cooldown_item_ids(latest, name_to_id):
        add(iid, None, "cooldown")

    for t in targets.values():
        ctx = t["contexts"]
        if "overnight" in ctx:
            t["strategy"] = "Overnight"
        elif "flip" in ctx:
            t["strategy"] = "Flips"
        elif "cooldown" in ctx:
            t["strategy"] = "Cooldowns"
        else:
            t["strategy"] = "Crafting"
    return targets


def current_rows_from_latest(latest: dict) -> dict[int, dict]:
    """Rebuild the live aggregate rows offline (no Battle.net payload) from full-AH rows, tracked/expanded
    items' bnet_* fields and overnight candidates. Only observed fields are filled; `build_quant` adds the
    newest history row for the anchor day underneath."""
    rows: dict[int, dict] = {}

    def merge(iid, **fields) -> None:
        r = rows.setdefault(iid, {})
        for k, v in fields.items():
            if r.get(k) is None and _num(v) is not None:
                r[k] = v

    fah = latest.get("full_ah") or {}
    if isinstance(fah, dict):
        for bucket in ("underpriced_snipes", "thin_supply_resets", "high_velocity_flips", "buyout_wall_traps"):
            for r in fah.get(bucket) or []:
                if isinstance(r, dict) and isinstance(r.get("item_id"), int):
                    merge(r["item_id"], min_buyout=r.get("min_buyout"), median=r.get("median"), total_qty=r.get("total_qty"),
                          auction_count=r.get("auction_count"), qty_within_5pct=r.get("qty_within_5pct"),
                          qty_within_15pct=r.get("qty_within_15pct"))
    for t in (latest.get("tracked_items") or []) + (latest.get("expanded_market") or []):
        if isinstance(t, dict) and isinstance(t.get("item_id"), int) and t.get("bnet_min_buyout") is not None:
            merge(t["item_id"], min_buyout=t.get("bnet_min_buyout"), median=t.get("bnet_median"), total_qty=t.get("bnet_qty"),
                  auction_count=t.get("bnet_auctions"), qty_within_5pct=t.get("bnet_qty_within_5pct"))
    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance(c, dict) and isinstance(c.get("item_id"), int):
            merge(c["item_id"], total_qty=c.get("total_qty"), auction_count=c.get("auction_count"))
    return rows


def _history_current(history: dict, iid: int) -> dict:
    pts = bnet_ah.get_item_history(history, iid)
    dates = history.get("dates") or []
    if pts and dates and pts[-1]["date"] == dates[-1]:
        p = pts[-1]
        return {"min_buyout": p["min"], "median": p["median"], "total_qty": p["qty"], "auction_count": p["auctions"]}
    return {}


def _sold_per_day_lookup(latest: dict) -> dict[int, float]:
    out: dict[int, float] = {}

    def put(iid, v) -> None:
        if isinstance(iid, int) and _num(v) is not None and iid not in out:
            out[iid] = float(v)

    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance(c, dict):
            put(c.get("item_id"), c.get("sold_per_day"))
    for t in (latest.get("tracked_items") or []) + (latest.get("expanded_market") or []):
        if isinstance(t, dict):
            put(t.get("item_id"), t.get("sold_per_day"))
    fah = latest.get("full_ah") or {}
    if isinstance(fah, dict):
        for bucket in FLIP_BUCKETS:
            for r in fah.get(bucket) or []:
                if isinstance(r, dict):
                    put(r.get("item_id"), r.get("sold_per_day"))
    for rows in (latest.get("crafting") or {}).values():
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict):
                put((r.get("item") or {}).get("item_id"), r.get("sold_per_day"))
    for k, cm in (latest.get("cycle_metrics") or {}).items():
        if isinstance(cm, dict) and str(k).isdigit():
            put(int(k), cm.get("est_daily_volume"))
    return out


def strategy_stats_from_scorecard(sc: dict | None) -> dict:
    calls = (sc or {}).get("calls") if isinstance(sc, dict) else None
    return scorecard.compute_strategy_breakdown(calls if isinstance(calls, list) else [])


def build_quant(
    latest: dict,
    history: dict | None,
    sc: dict | None = None,
    agg: dict[int, dict] | None = None,
    now: datetime | None = None,
) -> dict:
    """Compact quant block for latest.json["quant"]: {meta..., "strategies": {...}, "items": {id: record}}."""
    now = now or datetime.now(timezone.utc)
    history = history if isinstance(history, dict) else {}
    targets = collect_targets(latest)
    for iid, name, _role in RAID_CONSUMABLES:  # Shadow Priest raid-night highlight (strategy "Other" unless traded)
        targets.setdefault(iid, {"name": name, "contexts": set(), "strategy": "Other"})["contexts"].add("raid_consumable")
    run_metas, run_index = bnet_ah.build_run_index(history, item_ids=targets.keys())
    offline_rows = current_rows_from_latest(latest) if agg is None else {}
    spd = _sold_per_day_lookup(latest)
    cycles = latest.get("cycle_metrics") or {}
    strat_stats = strategy_stats_from_scorecard(sc)
    dates = history.get("dates") or []
    anchor = datetime.strptime(dates[-1], "%Y-%m-%d").replace(tzinfo=timezone.utc) if dates else None

    items: dict[str, dict] = {}
    for iid, t in targets.items():
        if agg is not None:
            cur = agg.get(iid) or agg.get(str(iid)) or {}
        else:
            cur = {**_history_current(history, iid), **{k: v for k, v in (offline_rows.get(iid) or {}).items() if v is not None}}
        if t["contexts"] == {"raid_consumable"} and not cur and not bnet_ah.get_item_history(history, iid):
            continue  # never observed on this AH: no record (the highlight shows "insufficient data")
        items[str(iid)] = compute_item_quant(
            iid,
            history=history,
            run_metas=run_metas,
            run_rows=run_index.get(iid) or [],
            current=cur,
            cycle=cycles.get(str(iid)),
            sold_per_day=spd.get(iid),
            strategy=t["strategy"],
            strategy_stats=strat_stats,
            anchor=anchor,
            name=t.get("name"),
            contexts=list(t["contexts"]),
        )
    return {
        "version": QUANT_VERSION,
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "history_version": int(history.get("version") or 3) if history else None,
        "history_days": len(dates),
        "runs_available": len(run_metas),
        "anchor_date": dates[-1] if dates else None,
        "ah_cut": round(1 - AH_CUT, 2),
        "target_net_roi_pct": TARGET_NET_ROI * 100,
        "conf_weights": dict(CONF_WEIGHTS),
        "conf_bands": {lbl: lo for lo, lbl in CONF_BANDS},
        "strategies": strat_stats,
        "items": items,
    }


def refresh_track_record(q: dict, sc: dict | None) -> dict:
    """Re-derive strategy stats from the current scorecard and recompute each item's confidence (the fetch
    step stores quant before the analyze step grades calls). Deterministic; other metrics are untouched."""
    if not isinstance(sc, dict) or not isinstance(sc.get("calls"), list) or not isinstance(q.get("items"), dict):
        return q
    q["strategies"] = strategy_stats_from_scorecard(sc)
    for rec in q["items"].values():
        rec["conf"], rec["conf_band"], _parts = confidence_from_record(rec, q["strategies"])
    return q


def normalize_targets(q: dict) -> dict:
    """Re-derive targets net/roi from the stored integer buy/sell (idempotent). Snapshots written before the
    rounding fix computed net from the unrounded sell, which could disagree with the displayed values by 1c."""
    for rec in (q.get("items") or {}).values():
        t = rec.get("targets") if isinstance(rec, dict) else None
        if not isinstance(t, dict) or not isinstance(t.get("sell"), int) or not isinstance(t.get("buy"), int):
            continue
        t["net"] = int(round(t["sell"] * AH_CUT)) - t["buy"]
        t["roi_pct"] = _r(t["net"] / t["buy"] * 100.0) if t["buy"] else None
    return q


def add_missing_records(q: dict, latest: dict, item_ids, history: dict | None = None) -> list[str]:
    """Compute records for `item_ids` that a stored quant block lacks (e.g. a snapshot written before the
    raid-consumable context existed), with the same offline inputs as build_quant. Returns added ids."""
    missing = [i for i in item_ids if str(i) not in (q.get("items") or {})]
    if not missing:
        return []
    if history is None:
        history = bnet_ah.load_full_ah_history()
    sub = dict(latest)
    sub.pop("quant", None)
    full = build_quant(sub, history, None)
    added = []
    for i in missing:
        rec = full["items"].get(str(i))
        if rec is not None:
            rec["conf"], rec["conf_band"], _p = confidence_from_record(rec, q.get("strategies"))
            q.setdefault("items", {})[str(i)] = rec
            added.append(str(i))
    return added


def ensure_quant(latest: dict, history: dict | None = None, sc: dict | None = None) -> dict:
    """Return latest["quant"], computing it offline from data files when the snapshot predates Wave 3."""
    q = latest.get("quant")
    if isinstance(q, dict) and isinstance(q.get("items"), dict):
        return normalize_targets(q)
    if history is None:
        history = bnet_ah.load_full_ah_history()
    if sc is None:
        try:
            sc = json.loads(SCORECARD_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            sc = {}
    return build_quant(latest, history, sc)


def dump_latest_json(latest: dict) -> str:
    """latest.json text: the usual indent=1 layout, with the "quant" block written compact (one line) so
    ~300 per-item records cost ~1 KB each instead of ~1.6 KB. Plain valid JSON for every reader."""
    q = latest.get("quant")
    rest = {k: v for k, v in latest.items() if k != "quant"}
    body = json.dumps(rest, indent=1)
    if q is None:
        return body + "\n"
    q_txt = json.dumps(q, separators=(",", ":"))
    if not rest:
        return '{\n "quant": ' + q_txt + "\n}\n"
    return body[:-1].rstrip() + ',\n "quant": ' + q_txt + "\n}\n"


def main(argv: list[str]) -> int:
    """Offline: compute the quant block from data files; --write stores it in data/latest.json."""
    latest = json.loads(LATEST_PATH.read_text(encoding="utf-8"))
    latest.pop("quant", None)
    q = ensure_quant(latest)
    items = q["items"]
    with_trend = sum(1 for r in items.values() if r["trend"]["slope_pct_d"] is not None)
    with_intra = sum(1 for r in items.values() if r["intraday"]["src"])
    print(
        f"[quant] {len(items)} items · history v{q['history_version']} {q['history_days']}d · runs={q['runs_available']} · "
        f"trend={with_trend} · intraday={with_intra} · payload {len(json.dumps(q, separators=(',', ':'))) // 1024} KB"
    )
    if "--write" in argv:
        latest["quant"] = q
        LATEST_PATH.write_text(dump_latest_json(latest), encoding="utf-8")
        print(f"[quant] wrote quant block to {LATEST_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
