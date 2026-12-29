#!/usr/bin/env python3
"""Honest flip grading (pure Python 3.12 stdlib, no I/O): one shared definition of "would this flip have made gold",
used by scripts/flip_backtest.py and meant for the scorecard (Phase 2).

A pick = buy up to `buy_c` copper, relist at `sell_c`, `qty` units, decided at time t. The market around it is a list of
per-UTC-day observations ("day obs", see `day_obs`): every scan's lowest price that day (Battle.net per-run / daily
snapshots, confidence "high") or the Forever AH daily lowest (one all-day minimum, confidence "low"), plus the day's
median, p10 (Forever AH), listed quantity and listings / auctions.

FILLED   only what was plausibly listed at or under the buy price on the fill day: 0 when the day's lowest > buy, else
         `available_at` (a piecewise-linear quantity CDF through (lowest, one average listing = qty / listings),
         (p10, 10% of the listed units, Forever AH only) and (median, 50%); never more than 50% of the listed units).
         Partial fills are allowed: filled = min(qty, available).
SOLD     only on window days where the market HELD at or above the relist price: the day's LOWEST >= relist on every
         scan of that day (a median that touches the target never counts). Nothing sells unless at least
         MIN_HELD_OBS (2) separate scans or days held. Then sold = min(filled, floor(sold/day x held days)) with
         sold/day = the conservative units-decline rate (mean positive day-over-day drop of the listed quantity,
         from data up to the decision only; see `units_decline_rate`). A single touch never counts; partial sells
         are allowed.
NET      realized net per sold unit = relist x 0.95 - buy - deposits lost; unsold units are marked to market at
         min(end-of-window lowest, relist) x 0.95 - buy - deposits lost (a loss when the market ended below the buy).
DEPOSIT  dep24 = vendor sell x 2.5% per listing hour x 24 h (trap_filters.DEPOSIT_RATE_PER_HOUR: the deposit is 60% of
         the vendor price per 24h listing, refunded on a sale, lost on every expiry). Unknown vendor price ->
         conservative proxy VENDOR_PROXY_FRAC (25%) of the buy price (about the 75th percentile of the observed
         vendor / median ratios). Expiries charged: a sold unit pays one dep24 per window day before the day the LAST
         sold unit sold (every sold unit is charged like the slowest one); an unsold unit pays one dep24 for every
         window day (relisted daily, every listing expired).
WIN      net > 0 for the filled quantity, after deposits and mark-to-market. OLD (touch) grade for comparison: any
         window observation (lowest or median, any scan) reached the relist price.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from quant_engine import wilson_lower  # noqa: E402,F401  (re-exported: Wilson 95% lower bound, 0..1)
from trap_filters import DEPOSIT_RATE_PER_HOUR  # noqa: E402  (12h listing 30%, 24h 60% of the vendor price)

AH_KEEP = 0.95
LISTING_HOURS = 24
VENDOR_PROXY_FRAC = 0.25
MIN_HELD_OBS = 2
MAX_FILL_FRAC = 0.50  # above the median the book is unknown: never assume more than half of the listed units
DECLINE_DAYS = 14


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def day_obs(day: str, lows, med=None, qty=None, listings=None, p10=None, src: str = "fah") -> dict | None:
    """One UTC day of observations: lows = every scan's lowest price that day (a Forever AH day = one all-day low)."""
    lows = [int(v) for v in (lows or []) if _num(v) and v > 0]
    if not lows:
        return None
    return {"day": day, "lows": lows, "low": min(lows), "med": int(med) if _num(med) and med > 0 else None,
            "p10": int(p10) if _num(p10) and p10 > 0 else None, "qty": int(qty) if _num(qty) and qty > 0 else 0,
            "n": int(listings) if _num(listings) and listings > 0 else 0, "src": src}


def available_at(obs: dict | None, buy_c) -> int:
    """Units plausibly listed at or under buy_c on that day (0 when the lowest is above it). See module docstring."""
    buy = _num(buy_c)
    if not obs or not buy or obs["low"] > buy or obs["qty"] <= 0:
        return 0
    qty = obs["qty"]
    one = max(1.0, qty / max(1, obs["n"]))  # the cheapest listing: one average stack
    pts = [(obs["low"], min(1.0, one / qty))]
    for price, frac in ((obs.get("p10"), 0.10), (obs.get("med"), 0.50)):
        if price and price > pts[-1][0] and frac > pts[-1][1]:
            pts.append((price, frac))
    if buy >= pts[-1][0]:
        frac = max(pts[-1][1], MAX_FILL_FRAC if len(pts) > 1 else pts[-1][1])
    else:
        frac = pts[0][1]
        for (p0, f0), (p1, f1) in zip(pts, pts[1:]):
            if p0 <= buy < p1:
                frac = f0 + (f1 - f0) * (buy - p0) / (p1 - p0)
                break
    return max(int(one), int(math.floor(qty * min(frac, MAX_FILL_FRAC))))


def units_decline_rate(qtys: list) -> float | None:
    """Conservative sold/day: mean positive day-over-day drop of the listed quantity over the last DECLINE_DAYS days
    (consecutive pairs only; None = fewer than 3 usable pairs). Relists and new supply hide sales, so it is a floor."""
    q = list(qtys)[-(DECLINE_DAYS + 1):]
    drops = [max(0.0, a - b) for a, b in zip(q, q[1:]) if _num(a) is not None and _num(b) is not None]
    return sum(drops) / len(drops) if len(drops) >= 3 else None


def deposit_24h(buy_c, vendor_c=None, vendor_frac: float = VENDOR_PROXY_FRAC) -> float:
    """Deposit of one 24h listing per unit (refunded on a sale, lost on expiry), copper. vendor_frac = the proxy
    vendor price as a fraction of the buy price when the vendor price is unknown (0 = no deposits)."""
    v = _num(vendor_c)
    if v is None or v < 0:  # unknown (a known 0 vendor price costs no deposit)
        v = (_num(buy_c) or 0.0) * vendor_frac
    return v * DEPOSIT_RATE_PER_HOUR * LISTING_HOURS


def grade(buy_c, sell_c, qty, fill_obs: dict | None, window: list, rate, vendor_c=None, complete: bool = True,
          vendor_frac: float = VENDOR_PROXY_FRAC) -> dict:
    """Honest grade of one pick. window = the window days' observations in order (None = no data that day);
    complete = the data covers the whole window. Returns {"status": "graded" | "unfilled" | "pending" | "unobserved",
    "filled", "sold", "held_days", "held_obs", "net_c", "dep_c" (deposits lost, included in net_c), "win", "touch",
    "conf", "dep24", "last_low"}."""
    buy, sell, want = _num(buy_c), _num(sell_c), int(_num(qty) or 0)
    out = {"status": "unobserved", "filled": 0, "sold": 0, "held_days": 0, "held_obs": 0, "net_c": 0, "dep_c": 0, "win": None,
           "touch": None, "conf": None, "dep24": None, "last_low": None}
    if not buy or not sell or buy <= 0 or sell <= 0 or want < 1:
        out["status"] = "invalid"
        return out
    if fill_obs is None:
        return out
    seen = [o for o in window if o]
    out["touch"] = any(max(o["lows"] + ([o["med"]] if o.get("med") else [])) >= sell for o in seen)
    if not complete:
        out["status"] = "pending"
        return out
    filled = min(want, available_at(fill_obs, buy))
    out["filled"] = filled
    out["conf"] = "high" if fill_obs["src"] == "bnet" and seen and all(o["src"] == "bnet" for o in seen) else "low"
    if filled < 1:
        out["status"] = "unfilled"
        return out
    if not seen:
        out["status"] = "unobserved"
        return out
    out["status"] = "graded"
    r = max(0.0, _num(rate) or 0.0)
    held_days = held_obs = 0
    sold = 0
    last_sale_idx = 0  # 1-based window day on which the last sold unit sold
    for i, o in enumerate(window, 1):
        if not o or o["low"] < sell:
            continue
        held_days += 1
        held_obs += len(o["lows"])
        cap = int(math.floor(r * held_days))
        if min(filled, cap) > sold:
            sold, last_sale_idx = min(filled, cap), i
    if held_obs < MIN_HELD_OBS:
        sold, last_sale_idx = 0, 0
    dep = deposit_24h(buy, vendor_c, vendor_frac)
    last_low = seen[-1]["low"]
    unsold = filled - sold
    dep_c = dep * (sold * max(0, last_sale_idx - 1) + unsold * len(window))
    net = sold * (sell * AH_KEEP - buy) + unsold * (min(last_low, sell) * AH_KEEP - buy) - dep_c
    out.update(sold=sold, held_days=held_days, held_obs=held_obs, net_c=int(round(net)), dep_c=int(round(dep_c)),
               win=net > 0, dep24=round(dep, 1), last_low=last_low)
    return out


def simulate_bankroll(trades: list[dict], bankroll_c: int) -> dict:
    """Follow every trade in time order with one cash balance: a trade = {"t_open", "t_close" (sortable), "key" (item),
    "cost_c" (gold spent at the fill), "net_c" (graded net)}. Capital is locked from open to close; a trade that does
    not fit the free cash, or repeats an item already held, is skipped. Returns {"taken", "skipped", "final_c",
    "total_net_c", "max_drawdown_c", "max_locked_c"}; equity = cash + open positions at cost (realized at close)."""
    cash = float(bankroll_c)
    open_pos: list[dict] = []
    taken = skipped = 0
    peak = equity = float(bankroll_c)
    max_dd = max_locked = 0.0

    def close_until(t) -> None:
        nonlocal cash, peak, equity, max_dd
        open_pos.sort(key=lambda p: p["t_close"])
        while open_pos and (t is None or open_pos[0]["t_close"] <= t):
            p = open_pos.pop(0)
            cash += p["cost_c"] + p["net_c"]
            equity = cash + sum(x["cost_c"] for x in open_pos)
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)

    for tr in sorted(trades, key=lambda x: (x["t_open"], str(x.get("key")))):
        close_until(tr["t_open"])
        cost = max(0, int(tr.get("cost_c") or 0))
        if cost <= 0 or cost > cash + 1e-9 or any(p["key"] == tr.get("key") for p in open_pos):
            skipped += 1
            continue
        cash -= cost
        open_pos.append({"t_close": tr["t_close"], "key": tr.get("key"), "cost_c": cost, "net_c": int(tr.get("net_c") or 0)})
        max_locked = max(max_locked, sum(p["cost_c"] for p in open_pos))
        taken += 1
    close_until(None)
    return {"taken": taken, "skipped": skipped, "final_c": int(round(cash)), "total_net_c": int(round(cash - bankroll_c)),
            "max_drawdown_c": int(round(max_dd)), "max_locked_c": int(round(max_locked))}
