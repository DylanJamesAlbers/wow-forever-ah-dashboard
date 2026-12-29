#!/usr/bin/env python3
"""Long-run trend stats from the Forever AH daily history (data/fah_history.json.gz). Pure stdlib, no network.

One daily price per UTC day: p10 (the realistic trade price, as everywhere else on the dashboard), else the
daily min, else the median. Every statistic uses medians or robust spreads, skips zero/None days and is None
when its minimum sample is missing; fewer than THIN_DAYS days is labelled thin.

  days / span      days with a price / calendar days from the first to the last one
  now              the newest daily price (today's live point when this run had a Forever AH market row)
  c7 c14 c30       % change: median of the last 3 daily prices vs the median of the prices within +-1 day of
                   k days before the last day (needs a span of >= k days); call = the same vs the first 3 days
  s30, r2          log-linear OLS slope over the last 30 days (% per day, >= 7 points) and its R^2
  min med max      since launch (daily prices); pctl = share of days priced <= now (mid-rank, 0-100);
                   pos = (now - min) / (max - min) in %; vs_min / vs_med / vs_max = now vs each, %
  vol              robust daily volatility: 1.4826 x MAD of daily log returns (consecutive days), in %
  band             30-day median -+ 1.4826 x MAD of the daily prices (the normal range right now)
  wd               weekday pattern only when supported: >= 21 days, >= 3 prices per weekday, the price relative to
                   its centred 7-day median gives a mean per weekday; spread (dearest - cheapest) >= 4% and the
                   cheapest weekday below its local median in >= 60% of its weeks. Else None + "wd_note".
  q7 / n7          supply trend: median quantity / listings of the last 7 days vs the 21 days before, %
  crash            the worst episode of days <= -35% below the max of the 7 days before it began: its first day,
                   worst %, recovered (now >= 90% of that peak)
  shift            regime shift: the split (>= 7 days each side) with the largest gap in mean log price, when the
                   medians differ by >= 25% and the two sides' interquartile ranges do not overlap: date, %, medians
  flag             "structural_downtrend" (blocks buying it as a dip): >= 21 days, c30 <= -25%, call <= -35%
                   and a negative 30-day slope. "downtrend" (warning): >= 14 days and (c30 <= -15% and
                   call <= -20%) or a 30-day slope <= -1%/day with R^2 >= 0.5.
  cheap            cheap against its range: pctl <= 35 (computed on the days after a regime shift when one
                   happened, so an old range cannot make a new, lower level look cheap) and not flagged.
"""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import fah_history

THIN_DAYS = 14
STRUCT_MIN_DAYS = 21
STRUCT_C30 = -25.0
STRUCT_CALL = -35.0
WARN_MIN_DAYS = 14
WARN_C30 = -15.0
WARN_CALL = -20.0
WARN_SLOPE = -1.0
WARN_R2 = 0.5
CRASH_PCT = -35.0
CRASH_LOOKBACK = 7
CRASH_RECOVERED = 0.90
SHIFT_MIN_SIDE = 7
SHIFT_PCT = 25.0
WD_MIN_DAYS = 21
WD_MIN_PER_DAY = 3
WD_MIN_SPREAD = 4.0
WD_MIN_CONSISTENCY = 0.60
CHEAP_PCTL = 35.0
SLOPE_MIN_POINTS = 7
MAD_K = 1.4826
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TRENDS_NAME = "fah_trends.json"
# Long-run rank factor for the picks: x1.15 cheap vs range, x0.85 downtrend warning (flagged items are blocked)
RANK_CHEAP = 1.15
RANK_DOWN = 0.85


# --------------------------------------------------------------------------- small robust helpers


def median(vals):
    v = sorted(x for x in vals if x is not None)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def quantile(vals, p):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def mad(vals):
    m = median(vals)
    if m is None:
        return None
    return median([abs(x - m) for x in vals if x is not None])


def pct(a, b):
    return (a / b - 1.0) * 100.0 if a is not None and b else None


def r1(v):
    return round(v, 1) if isinstance(v, (int, float)) and math.isfinite(v) else None


def ols_log(points):
    """OLS of ln(price) on day number: (slope % per day, R^2)."""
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


def daily_price(row) -> int | None:
    """p10, else min, else median of a [lo, med, p10, q, n] row (positive copper only)."""
    lo, med, p10 = row[0], row[1], row[2]
    for v in (p10, lo, med):
        if isinstance(v, (int, float)) and v > 0:
            return v
    return None


# --------------------------------------------------------------------------- per-item stats


def _near(by_day: dict[int, float], day: int, tol: int = 1):
    return median([by_day.get(d) for d in range(day - tol, day + tol + 1)])


def _change(by_day, first, last, k, now_med):
    if last - first + 1 < k:  # the window needs k calendar days of history (+-1 day tolerance at the old end)
        return None
    return pct(now_med, _near(by_day, last - k))


def _weekday(by_day: dict[int, float]) -> tuple[dict | None, str | None]:
    days = sorted(by_day)
    if len(days) < WD_MIN_DAYS:
        return None, f"insufficient data ({len(days)} days; needs {WD_MIN_DAYS}+)"
    rel: dict[int, list[float]] = {i: [] for i in range(7)}
    for d in days:
        local = median([by_day.get(x) for x in range(d - 3, d + 4)])
        if local:
            rel[date.fromordinal(d).weekday()].append(by_day[d] / local - 1.0)
    if min(len(v) for v in rel.values()) < WD_MIN_PER_DAY:
        return None, f"insufficient data (fewer than {WD_MIN_PER_DAY} prices on some weekday)"
    means = {i: sum(v) / len(v) * 100.0 for i, v in rel.items()}
    cheap = min(means, key=means.get)
    dear = max(means, key=means.get)
    spread = means[dear] - means[cheap]
    consistency = sum(1 for x in rel[cheap] if x < 0) / len(rel[cheap])
    weeks = min(len(v) for v in rel.values())
    if spread < WD_MIN_SPREAD or consistency < WD_MIN_CONSISTENCY:
        return None, f"no reliable weekday pattern (spread {spread:.1f}%, {weeks} weeks)"
    return {"cheap": WEEKDAYS[cheap], "dear": WEEKDAYS[dear], "spread": r1(spread), "weeks": weeks,
            "hit": round(consistency * 100)}, None


def _crash(days, by_day):
    """The worst crash episode: consecutive days <= CRASH_PCT below the max of the 7 days before the episode began.
    Reported with its first day (the onset), its worst drop and whether the price got back to 90% of that peak."""
    worst, ep = None, None  # ep = [start day, peak, worst %]
    for i, d in enumerate(days):
        if ep is not None:
            ch = pct(by_day[d], ep[1])
            if ch is not None and ch <= CRASH_PCT:
                ep[2] = min(ep[2], ch)
                continue
            worst = ep if worst is None or ep[2] < worst[2] else worst
            ep = None
        prev = [by_day[x] for x in days[:i] if d - CRASH_LOOKBACK <= x < d]
        ch = pct(by_day[d], max(prev)) if prev else None
        if ch is not None and ch <= CRASH_PCT:
            ep = [d, max(prev), ch]
    if ep is not None:
        worst = ep if worst is None or ep[2] < worst[2] else worst
    if worst is None:
        return None
    return {"d": fah_history.day_str(worst[0]), "pct": r1(worst[2]), "rec": by_day[days[-1]] >= worst[1] * CRASH_RECOVERED}


def _shift(days, by_day):
    vals = [by_day[d] for d in days]
    logs = [math.log(v) for v in vals]
    best = None
    for k in range(SHIFT_MIN_SIDE, len(vals) - SHIFT_MIN_SIDE + 1):
        # change point = the split with the largest gap between the mean log price before and after it
        s = abs(sum(logs[k:]) / (len(logs) - k) - sum(logs[:k]) / k)
        if best is None or s > best[0]:
            best = (s, k)
    if best is None:
        return None
    k = best[1]
    a, b = median(vals[:k]), median(vals[k:])
    if not a or not b or abs(math.log(b / a)) < math.log(1 + SHIFT_PCT / 100.0):
        return None
    before, after = vals[:k], vals[k:]
    if not (quantile(after, 0.75) < quantile(before, 0.25) or quantile(after, 0.25) > quantile(before, 0.75)):
        return None
    return {"d": fah_history.day_str(days[k]), "pct": r1(pct(b, a)), "before": round(a), "after": round(b), "k": k}


def item_trend(rows: list[tuple[str, list]]) -> dict | None:
    """Trend stats for one item from fah_history.series() rows; None without any priced day."""
    by_day: dict[int, float] = {}
    qty: dict[int, int] = {}
    lst: dict[int, int] = {}
    for d, row in rows:
        p = daily_price(row)
        if p is None:
            continue
        n = fah_history.day_num(d)
        by_day[n] = float(p)
        if isinstance(row[3], int) and row[3] >= 0:
            qty[n] = row[3]
        if isinstance(row[4], int) and row[4] >= 0:
            lst[n] = row[4]
    if not by_day:
        return None
    days = sorted(by_day)
    first, last = days[0], days[-1]
    vals = [by_day[d] for d in days]
    now = by_day[last]
    now_med = median([by_day.get(d) for d in range(last - 2, last + 1)])
    out: dict = {"days": len(days), "span": last - first + 1, "first": fah_history.day_str(first),
                 "last": fah_history.day_str(last), "thin": len(days) < THIN_DAYS, "now": round(now)}
    for k in (7, 14, 30):
        out[f"c{k}"] = r1(_change(by_day, first, last, k, now_med))
    out["call"] = r1(pct(now_med, median([by_day.get(d) for d in range(first, first + 3)]))) if last - first >= 3 else None
    recent = [(d, by_day[d]) for d in days if d > last - 30]
    s30, r2 = ols_log(recent) if len(recent) >= SLOPE_MIN_POINTS else (None, None)
    out["s30"], out["r2"] = (round(s30, 2), round(r2, 2)) if s30 is not None else (None, None)
    lo, md, hi = min(vals), median(vals), max(vals)
    out.update({"min": round(lo), "med": round(md), "max": round(hi),
                "min_d": fah_history.day_str(days[vals.index(lo)]), "max_d": fah_history.day_str(days[vals.index(hi)])})
    below = sum(1 for v in vals if v < now)
    equal = sum(1 for v in vals if v == now)
    out["pctl"] = r1((below + 0.5 * equal) / len(vals) * 100.0)
    out["pos"] = r1((now - lo) / (hi - lo) * 100.0) if hi > lo else None
    out["vs_min"], out["vs_med"], out["vs_max"] = r1(pct(now, lo)), r1(pct(now, md)), r1(pct(now, hi))
    rets = [math.log(by_day[d] / by_day[d - 1]) for d in days if d - 1 in by_day and by_day[d - 1] > 0]
    m = mad(rets) if len(rets) >= 5 else None
    out["vol"] = r1(MAD_K * m * 100.0) if m is not None else None
    last30 = [by_day[d] for d in days if d > last - 30]
    if len(last30) >= 7:
        c, s = median(last30), mad(last30)
        out["band"] = [round(max(0.0, c - MAD_K * s)), round(c + MAD_K * s)]
    else:
        out["band"] = None
    out["wd"], note = _weekday(by_day)
    if note:
        out["wd_note"] = note

    def supply(series_):
        a = median([v for d, v in series_.items() if d > last - 7])
        b = median([v for d, v in series_.items() if last - 28 < d <= last - 7])
        return r1(pct(a, b)) if a is not None and b else None
    out["q7"], out["n7"] = supply(qty), supply(lst)
    out["q_now"] = qty.get(last)
    out["crash"] = _crash(days, by_day)
    sh = _shift(days, by_day)
    if sh:
        k = sh.pop("k")
        post = vals[k:]
        out["shift"] = sh
        b2 = sum(1 for v in post if v < now) + 0.5 * sum(1 for v in post if v == now)
        out["pctl_regime"] = r1(b2 / len(post) * 100.0)
    else:
        out["shift"] = None
    out["flag"] = trend_flag(out)
    ref_pctl = out.get("pctl_regime") if out.get("shift") else out["pctl"]
    out["cheap"] = (not out["thin"] and out["flag"] is None and ref_pctl is not None and ref_pctl <= CHEAP_PCTL)
    out["trend"] = ("thin" if out["thin"] else "down" if out["flag"] or (out["c30"] or out["c14"] or 0) <= -10
                    else "up" if (out["c30"] if out["c30"] is not None else (out["c14"] or 0)) >= 10 else "flat")
    out["label"] = label(out)
    return out


def trend_flag(s: dict) -> str | None:
    days, c30, call, s30, r2 = s.get("days") or 0, s.get("c30"), s.get("call"), s.get("s30"), s.get("r2")
    if days >= STRUCT_MIN_DAYS and c30 is not None and call is not None and s30 is not None \
            and c30 <= STRUCT_C30 and call <= STRUCT_CALL and s30 < 0:
        return "structural_downtrend"
    if days >= WARN_MIN_DAYS and ((c30 is not None and call is not None and c30 <= WARN_C30 and call <= WARN_CALL)
                                  or (s30 is not None and r2 is not None and s30 <= WARN_SLOPE and r2 >= WARN_R2)):
        return "downtrend"
    return None


def _p(v) -> str:
    return "–" if v is None else f"{v:+.0f}%"


def label(s: dict) -> str:
    """One-line human summary, e.g. 'since launch 46d: 30d -31% · all -48% · now p12 of range · STRUCTURAL DOWNTREND'."""
    bits = [f"since launch {s['days']}d" + (" (thin)" if s["thin"] else "")]
    bits.append(f"7d {_p(s.get('c7'))} · 30d {_p(s.get('c30'))} · all {_p(s.get('call'))}")
    if s.get("pctl") is not None:
        bits.append(f"now at p{s['pctl']:.0f} of its range")
    if s.get("flag") == "structural_downtrend":
        bits.append("STRUCTURAL DOWNTREND")
    elif s.get("flag") == "downtrend":
        bits.append("long-run downtrend")
    elif s.get("cheap"):
        bits.append("cheap vs since-launch range")
    return " · ".join(bits)


def compute_trends(h: dict | None) -> dict[str, dict]:
    """{item id: stats} for every item with at least one priced day."""
    out: dict[str, dict] = {}
    if not isinstance(h, dict):
        return out
    for iid in sorted((h.get("items") or {}), key=int):
        s = item_trend(fah_history.series(h, iid))
        if s:
            out[iid] = s
    return out


def load_trends(data_dir: Path) -> dict[str, dict]:
    """Trend stats from data_dir/fah_history.json.gz ({} when it does not exist yet or cannot be read)."""
    try:
        return compute_trends(fah_history.load(Path(data_dir) / fah_history.HISTORY_NAME))
    except Exception:  # noqa: BLE001 - a broken history file must never break a pipeline step
        return {}


def trends_file(trends: dict, generated: str | None = None) -> str:
    """data/fah_trends.json text (lazy-loaded by the page with the history file)."""
    items = {k: {f: v for f, v in s.items() if f != "label"} for k, s in trends.items()}  # label: prompt text only
    body = {"v": 1, "src": fah_history.HISTORY_NAME, "items": items}
    if generated:
        body["generated"] = generated
    return json.dumps(body, separators=(",", ":"), sort_keys=True) + "\n"


def rank_factor(s: dict | None) -> float:
    if not isinstance(s, dict) or s.get("thin"):
        return 1.0
    if s.get("flag"):
        return RANK_DOWN
    return RANK_CHEAP if s.get("cheap") else 1.0


# --------------------------------------------------------------------------- applying the stats to latest.json


def apply_to_quant(latest: dict, trends: dict) -> int:
    """Buy-side quant records (Flips / Overnight) get two more agreement signals from the long history -- "range"
    (now in the cheapest 35% of its since-launch/post-shift range) and "longrun" (no downtrend flag) -- plus a
    compact "lt" summary; confidence is recomputed. Records without non-thin history are left untouched.
    Idempotent. Returns the number of records changed."""
    items = ((latest.get("quant") or {}).get("items")) if isinstance(latest.get("quant"), dict) else None
    if not isinstance(items, dict) or not trends:
        return 0
    import quant_engine  # lazy: quant_engine imports bnet_ah

    stats = (latest.get("quant") or {}).get("strategies")
    n = 0
    for k, rec in items.items():
        s = trends.get(str(k))
        if not isinstance(rec, dict) or not isinstance(s, dict) or s.get("thin") or rec.get("strategy") not in quant_engine.BUY_SIDE_STRATEGIES:
            continue
        sig = rec.get("signals") if isinstance(rec.get("signals"), dict) else {}
        sig["range"] = bool(s.get("cheap"))
        sig["longrun"] = s.get("flag") is None
        rec["signals"] = sig
        rec["agree"] = [sum(1 for v in sig.values() if v is True), sum(1 for v in sig.values() if v is not None)]
        rec["lt"] = {"d": s["days"], "pctl": s.get("pctl"), "c30": s.get("c30"), "call": s.get("call"), "flag": s.get("flag")}
        rec["conf"], rec["conf_band"], _p = quant_engine.confidence_from_record(rec, stats)
        n += 1
    return n


def rerank_overnight(latest: dict, trends: dict) -> int:
    """Stable re-sort of the overnight candidates by screener score x rank_factor (cheap vs range up, long-run
    downtrend warnings down); the allocation is re-fitted by the caller. Returns how many moved."""
    oc = latest.get("overnight_candidates") if isinstance(latest.get("overnight_candidates"), dict) else None
    cands = [c for c in (oc or {}).get("candidates") or [] if isinstance(c, dict)]
    if not cands or not trends:
        return 0
    before = [c.get("item_id") for c in cands]

    def key(c):
        sc = c.get("score") if isinstance(c.get("score"), (int, float)) else 0.0
        f = rank_factor(trends.get(str(c.get("item_id"))))
        c["lt_rank"] = f if f != 1.0 else None
        if c["lt_rank"] is None:
            c.pop("lt_rank")
        return -sc * f

    cands.sort(key=key)
    oc["candidates"] = cands + [c for c in oc.get("candidates") or [] if not isinstance(c, dict)]
    return sum(1 for a, b in zip(before, [c.get("item_id") for c in cands]) if a != b)


def apply(latest: dict, trends: dict) -> dict:
    """Everything the long history changes in a snapshot (idempotent, in memory): quant signals, the
    structural_downtrend trap reason / downtrend warnings (trap_filters.apply_long_trends) and the overnight
    order. Returns counts for the log."""
    if not trends or not isinstance(latest, dict):
        return {}
    import trap_filters

    out = dict(trap_filters.apply_long_trends(latest, trends))
    out["quant"] = apply_to_quant(latest, trends)  # after the trap pass: confidence includes its penalties
    out["reranked"] = rerank_overnight(latest, trends)
    oc = latest.get("overnight_candidates")
    if isinstance(oc, dict):
        trap_filters._reallocate(oc, trap_filters._pos(oc.get("bankroll_g")) or trap_filters.BANKROLL_G)
    return out
