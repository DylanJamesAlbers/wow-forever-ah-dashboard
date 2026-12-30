#!/usr/bin/env python3
"""Recalibrated flip rules and setup classes (profitability audit, phase 2). Pure Python 3.12 stdlib, no network.

One definition shared by the walk-forward replay (scripts/flip_backtest.py: tuning on TRAIN days, checks on VALIDATE
days, the setup-class track record) and the live steps (scripts/build_dashboard.py: Tonight's plan / Buy-before-bed
gate, track-record line, relist target; scripts/analyze_with_gemini.py: the prompt's proven classes and the Gemini
pick gate), so the page can only show what the backtest measured.

FEATURES of a pick decided on UTC day D (data before / at D only):
  ref      median of the calibrated daily snapshot lows (honest_grade.snap_min) of the REF_DAYS days before D
           (>= MIN_REF_DAYS of them, else no setup at all)
  now      the snapshot low at decision time (live: the Battle.net min buyout; replay: D's snap_min or the scan min)
  disc     1 - now / ref (how deep under its own recent floor the item is)
  rate     sold/day at D (honest_grade.Market.rate: turnover estimate, floored by the units decline)
  dep24    one 24h listing deposit per unit (honest_grade.deposit_24h; vendor proxy when unknown)
  trend    the item's long-run Forever AH stats at D (fah_trends: flag, pctl)
RULES (levers; a rule value of None = the current logic, unchanged). FINAL_RULES is what the live page applies; it was
chosen by scripts/flip_backtest.py (search on TRAIN only, kept only when it also helps VALIDATE; see the report).
SETUP CLASS = category group x discount band, e.g. "consumables · deep dip (>=10%)". Coarse on purpose: ~100-150
replay picks cannot support finer classes.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import honest_grade as hg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TRACK_RECORD_PATH = ROOT / "data" / "setup_track_record.json"
TRACK_VERSION = 1
REF_DAYS = 14
MIN_REF_DAYS = 7
NET_GATE_C = 10_000  # the existing 1g-net gate (whole bankroll-safe quantity)
MIN_ROI = 0.10  # the pure-flip gate's 10% net ROI, re-applied after a relist change

CAT_GROUPS = {"consumables": "consumables", "herbs": "herbs", "elementals": "elementals", "metals": "metals & ore"}
DISC_BANDS = ((0.10, "deep dip (≥10%)"), (-1e9, "shallow (<10%)"))  # disc >= edge -> label (first match)

# Lever grids searched by scripts/flip_backtest.py (coarse: 2-3 values each; None = current logic)
LEVERS: dict[str, tuple] = {
    "relist_q": (None, 0.65, 0.50),  # relist = min(brief relist, this quantile of the REF_DAYS snapshot lows)
    "min_disc": (None, 0.05, 0.10, 0.20),  # buy only when now <= ref x (1 - d)
    "min_rate": (None, 10, 50),  # units-decline sold/day floor
    "max_buy_g": (None, 1.0, 10.0),  # price band: buy price ceiling (gold)
    "cats": (None, "consumables", "no_elementals"),  # category filter
    "trend": (None, "no_downtrend", "lower_half"),  # long-run: no downtrend flag / now in the lower half of its range
    "max_dep_ratio": (None, 0.25),  # deposit per 24h listing <= this share of the gross margin per unit
    "hold_h": (None, 96),  # hold window override (hours; the brief's own window otherwise, floor 48h)
    "no_trap_warn": (None, True),  # drop picks carrying a Trap Shield warning
}
# The rules the live page applies (scripts/flip_backtest.py prints the search; update only from its output).
# 2026-12-29 search (46 configs, data 2026-11-19 → 2026-12-28): greedy on TRAIN added only max_buy_g=1.0 (fair mean
# net/pick -0.66g -> -0.34g, n 49 -> 33) and VALIDATE confirmed it (-1.46g -> -1.18g, n 35 -> 29). Still negative: it
# mostly shrinks the size of the losses; the proven-class gate is what keeps losing setups off the page.
FINAL_RULES: dict = {"max_buy_g": 1.0}

PLAIN = {
    "no_ref": "fewer than 7 days of price history to judge the dip",
    "no_now": "no live price to judge the dip",
    "min_disc": "not far enough under its 14-day floor",
    "min_rate": "sells too slowly",
    "max_buy_g": "price band that loses in the backtest",
    "cats": "category that loses in the backtest",
    "trend": "long-run trend or range position that loses in the backtest",
    "max_dep_ratio": "deposits eat too much of the margin",
    "no_trap_warn": "Trap Shield warning",
    "net_gate": "under 1g / 10% net at a reachable relist",
}


def _num(v) -> float | None:
    return hg._num(v)


def cat_group(cat) -> str:
    return CAT_GROUPS.get(str(cat or "other"), "other")


def disc_band(disc) -> str:
    d = _num(disc)
    if d is None:
        return "unknown"
    return next(lbl for edge, lbl in DISC_BANDS if d >= edge - 1e-9)


def class_key(cat, disc) -> str:
    """'consumables · deep dip (≥10%)'; '… · unknown' when the item lacks the 7 days of history to measure the dip."""
    return f"{cat_group(cat)} · {disc_band(disc)}"


def quantile(xs: list, q: float) -> float | None:
    xs = sorted(v for v in xs if _num(v) is not None)
    if not xs:
        return None
    i = q * (len(xs) - 1)
    lo = int(i)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def features(ref_lows: list, now_c, rate, dep24, trend: dict | None = None) -> dict:
    """Decision-time features (module docstring). ref_lows = the calibrated daily snapshot lows of the REF_DAYS days
    BEFORE the decision day (oldest first)."""
    lows = [int(v) for v in (ref_lows or []) if _num(v) and v > 0][-REF_DAYS:]
    ref = statistics.median(lows) if len(lows) >= MIN_REF_DAYS else None
    now = int(now_c) if _num(now_c) and now_c > 0 else None
    t = trend if isinstance(trend, dict) else {}
    return {"ref": int(round(ref)) if ref else None, "now": now, "lows": lows,
            "disc": round(1 - now / ref, 4) if ref and now else None,
            "rate": round(_num(rate) or 0.0, 2), "dep24": round(_num(dep24) or 0.0, 1),
            "flag": t.get("flag"), "pctl": _num(t.get("pctl"))}


def apply_rules(buy_c: int, sell_c: int, qty: int, cat, f: dict, rules: dict, trap_v: str | None = None,
                hold_h: int | None = None) -> tuple[dict | None, str | None]:
    """The recalibrated pick: ({"buy_c", "sell_c", "qty", "hold_h", "key"}, None) or (None, reason code in PLAIN).
    Rules with value None are off (the current logic). The relist only ever moves DOWN (to a reachable level)."""
    rules = {k: v for k, v in (rules or {}).items() if v is not None}
    needs_ref = any(k in rules for k in ("relist_q", "min_disc"))
    if needs_ref and f.get("ref") is None:
        return None, "no_ref"
    if needs_ref and f.get("now") is None:
        return None, "no_now"
    sell = int(sell_c)
    if rules.get("relist_q") is not None:
        q = quantile(f["lows"], rules["relist_q"])
        if q:
            sell = min(sell, int(q))
    if "min_disc" in rules and not (f["disc"] is not None and f["disc"] >= rules["min_disc"] - 1e-9):
        return None, "min_disc"
    if "min_rate" in rules and f["rate"] < rules["min_rate"]:
        return None, "min_rate"
    if "max_buy_g" in rules and buy_c > rules["max_buy_g"] * 10_000:
        return None, "max_buy_g"
    c = rules.get("cats")
    if c == "consumables" and cat_group(cat) != "consumables" or c == "no_elementals" and cat_group(cat) == "elementals":
        return None, "cats"
    tr = rules.get("trend")
    if tr == "no_downtrend" and f.get("flag") in ("downtrend", "structural_downtrend"):
        return None, "trend"
    if tr == "lower_half" and not (f.get("pctl") is not None and f["pctl"] <= 50):
        return None, "trend"
    gross = sell * hg.AH_KEEP - buy_c
    if "max_dep_ratio" in rules and (gross <= 0 or f["dep24"] > rules["max_dep_ratio"] * gross):
        return None, "max_dep_ratio"
    if rules.get("no_trap_warn") and trap_v in ("warn", "block"):
        return None, "no_trap_warn"
    # the 1g-net / 10% ROI gate already ran on the brief's relist; it is re-checked (after one 24h deposit) only when a
    # rule moved the relist down
    net_u = gross - f["dep24"]
    if sell != int(sell_c) and (net_u * qty < NET_GATE_C or net_u < MIN_ROI * buy_c):
        return None, "net_gate"
    h = rules.get("hold_h") or hold_h
    return {"buy_c": int(buy_c), "sell_c": sell, "qty": int(qty), "hold_h": int(h) if h else None,
            "key": class_key(cat, f["disc"])}, None


def rules_text(rules: dict) -> str:
    on = {k: v for k, v in (rules or {}).items() if v is not None}
    return ", ".join(f"{k}={v}" for k, v in sorted(on.items())) or "current logic (no extra rule)"


# --------------------------------------------------------------------------- track record (data/setup_track_record.json)


def load_track_record(path: Path = TRACK_RECORD_PATH) -> dict | None:
    try:
        t = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return t if isinstance(t, dict) and isinstance(t.get("classes"), dict) else None


def class_record(table: dict | None, key: str | None) -> dict | None:
    return ((table or {}).get("classes") or {}).get(key) if key else None


def proven_keys(table: dict | None) -> list[str]:
    return sorted(k for k, st in ((table or {}).get("classes") or {}).items() if hg.is_proven(st))


def confidence(st: dict | None) -> str | None:
    """Confidence band from the class track record only (the old heuristic badge ranked backwards): proven with a Wilson
    LB >= 65% -> high, proven -> medium, anything else -> None (no badge)."""
    if not hg.is_proven(st):
        return None
    return "high" if (st.get("lb") or 0) >= 0.65 else "medium"


def ref_lows_from_fah(fah: dict | None, iid, before_day: str) -> list[int]:
    """The REF_DAYS calibrated daily snapshot lows before `before_day` (UTC) from the fah_history store."""
    import fah_history  # noqa: PLC0415
    if not isinstance(iid, int) or not isinstance(fah, dict) or str(iid) not in (fah.get("items") or {}):
        return []
    pts = [(d, r) for d, r in fah_history.series(fah, str(iid)) if d < before_day and r and r[0]]
    return [hg.snap_min(r) for _d, r in pts[-REF_DAYS:]]


def rate_from_fah(fah: dict | None, iid, day: str, tau: float | None = None) -> float | None:
    """Sold/day at `day` as the replay computes it (honest_grade.Market.rate): tau x the day's listed units, never
    below the units-decline floor; the floor alone without a tau."""
    import fah_history  # noqa: PLC0415
    if not isinstance(iid, int) or not isinstance(fah, dict) or str(iid) not in (fah.get("items") or {}):
        return None
    rows = [r for d, r in fah_history.series(fah, str(iid)) if d <= day]
    fl = hg.units_decline_rate([r[3] for r in rows])
    n = hg._num(rows[-1][3]) if rows else None
    return hg.sold_estimate(fl, tau * n if tau is not None and n is not None else None)


def evaluate(buy_c, sell_c, qty, cat, f: dict, table: dict | None, trap_v=None, rules: dict | None = None) -> dict:
    """Live gate of one pick: the recalibrated pick (the track record's rules, else FINAL_RULES), its setup class, the class track record and whether
    it may appear as a plan card / overnight pick. Returns {"ok", "key", "st", "proven", "track", "conf", "sell_c",
    "buy_c", "reason" (plain words when not ok)}."""
    if rules is None:  # the rules the class table was measured with (written by the backtest), else the code's
        rules = table["rules"] if isinstance((table or {}).get("rules"), dict) else FINAL_RULES
    out = {"ok": False, "key": None, "st": None, "proven": False, "track": hg.track_text(None), "conf": None,
           "buy_c": buy_c, "sell_c": sell_c, "reason": None}
    if not (_num(buy_c) and _num(sell_c) and _num(qty)):
        out["reason"] = "no verifiable buy / relist price or quantity"
        return out
    pick, why = apply_rules(int(buy_c), int(sell_c), int(qty), cat, f, rules, trap_v)
    key = pick["key"] if pick else class_key(cat, f.get("disc"))
    st = class_record(table, key)
    out.update(key=key, st=st, proven=hg.is_proven(st), track=hg.track_text(st), conf=confidence(st))
    if pick:
        out["sell_c"] = pick["sell_c"]
    if why:
        out["reason"] = PLAIN.get(why, why)
    elif table is None:
        out["reason"] = "no backtest track record file yet"
    elif not out["proven"]:
        out["reason"] = ("its setup has not made money in the backtest" if st and (st.get("n") or 0) >= hg.PROVEN_MIN_N
                         else "too few similar setups in the backtest to trust it")
    else:
        out["ok"] = True
    return out


def proven_table(keys=None, rules: dict | None = None) -> dict:
    """A track-record table in which `keys` (default: every class) are PROVEN, with `rules` (default none). For tests
    and previews of the gated page; the live page reads data/setup_track_record.json."""
    bands = [lbl for _e, lbl in DISC_BANDS] + ["unknown"]
    groups = sorted(set(CAT_GROUPS.values()) | {"other"})
    keys = keys or [f"{g} · {b}" for g in groups for b in bands]
    st = {**hg.class_stats([30_000] * 18 + [-10_000] * 2), "proven": True}
    return {"version": TRACK_VERSION, "rules": dict(rules or {}), "classes": {k: dict(st) for k in keys},
            "proven": sorted(keys), "headline": {}}
