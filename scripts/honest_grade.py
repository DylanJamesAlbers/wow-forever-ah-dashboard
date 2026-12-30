#!/usr/bin/env python3
"""Honest flip grading (pure Python 3.12 stdlib, no network): one shared definition of "would this flip have made gold",
used by scripts/flip_backtest.py, scripts/scorecard.py and scripts/backtest.py.

A pick = buy up to `buy_c` copper, relist at `sell_c`, `qty` units, decided at time t. The market around it is a list of
per-UTC-day observations ("day obs", see `day_obs`): every scan's lowest price that day (Battle.net per-run / daily
snapshots, confidence "high") or the Forever AH daily lowest (one all-day minimum, confidence "low"), plus the day's
median, p10 (Forever AH), listed quantity and listings / auctions.

Two grades are computed for every pick (plus the legacy touch grade):

FAIR (primary: used for tuning, setup classes and gating; `grade_fair`)
  LOW      fills and sells read the SAME calibrated snapshot low: a Battle.net scan's own min buyout, or for a Forever AH
           day the scan-equivalent (lowest + p10) / 2 (`snap_min`; on 3,991 overlapping item-days a Battle.net scan's min
           sits at the median 53% of the way from the Forever AH all-day lowest to its p10). The all-day lowest is
           never used on either side.
  FILLED   `available_at` on the fill day with that low (0 when the snapshot low > buy).
  SOLD     a unit can only sell in a period (one scan, or one Forever AH day) whose competing floor -- the snapshot low --
           is >= the relist (you would be the cheapest listing). Qualifying periods convert to days: a qualifying
           Forever AH day = 1 day, a qualifying scan = 1 / (scans that day) days. sold = min(filled,
           floor(sold/day x qualifying days)); at least MIN_HELD_OBS (2) qualifying scans/days, so a single touch
           never sells. sold/day = `Market.rate`: the turnover estimate (Forever AH removals minus units listed, as a
           share of the listed units, times that day's listed units; `turnover_sold_rate`), never below the
           units-decline floor from data up to the decision (`units_decline_rate`).
  NET      same formula as the strict grade (below), the unsold units marked at the end-of-window snapshot low.
  Assumptions (none optimistic on purpose): the snapshot low is the price a buyer actually saw at a random scan
  time; we would be first in line only while our relist is at or under that floor (no credit for selling above it,
  no credit for undercutting); every sale inside a qualifying period happens at the relist, never above; sales per
  qualifying day are the turnover estimate (cancels and short listings bias it up, same-hour churn down); deposits and the
  5% cut as below.

STRICT (Phase 1, reported alongside; `grade`)
  FILLED   only what was plausibly listed at or under the buy price on the fill day: 0 when the day's lowest > buy, else
           `available_at` (a piecewise-linear quantity CDF through (lowest, one average listing = qty / listings),
           (p10, 10% of the listed units, Forever AH only) and (median, 50%); never more than 50% of the listed units).
           Partial fills are allowed: filled = min(qty, available).
  SOLD     only on window days where the market HELD at or above the relist price: the day's LOWEST >= relist on every
           scan of that day (a median that touches the target never counts). Nothing sells unless at least
           MIN_HELD_OBS (2) separate scans or days held. Then sold = min(filled, floor(sold/day x held days)).
           Known asymmetry: on Forever AH days that lowest is an all-day minimum (~34% under the median), which is
           generous to fills and harsh to sells -- the reason the fair grade exists.
  NET      realized net per sold unit = relist x 0.95 - buy - deposits lost; unsold units are marked to market at
           min(end-of-window lowest, relist) x 0.95 - buy - deposits lost (a loss when the market ended below the buy).
DEPOSIT  dep24 = vendor sell x 2.5% per listing hour x 24 h (trap_filters.DEPOSIT_RATE_PER_HOUR: the deposit is 60% of
         the vendor price per 24h listing, refunded on a sale, lost on every expiry). Unknown vendor price ->
         conservative proxy VENDOR_PROXY_FRAC (25%) of the buy price (about the 75th percentile of the observed
         vendor / median ratios). Expiries charged: a sold unit pays one dep24 per window day before the day the LAST
         sold unit sold (every sold unit is charged like the slowest one); an unsold unit pays one dep24 for every
         window day (relisted daily, every listing expired).
WIN      net > 0 for the filled quantity, after deposits and mark-to-market. OLD (legacy touch) grade for comparison: any
         window observation (lowest or median, any scan) reached the relist price. entry >= relist is never a win.

SETUP CLASSES (`class_stats`, `is_proven`): a pick's coarse setup key (see scripts/flip_backtest.py) with n resolved,
wins, the Wilson 95% lower bound and mean fair net; PROVEN = n >= PROVEN_MIN_N, mean net > 0, mean net still > 0 with
the single best pick removed (one lucky outlier cannot carry a class), and the MULTIPLE-TESTING-CORRECTED Wilson lower
bound ("lb_adj": z for a Bonferroni family of PROVEN_FAMILY classes, the 15 possible setup classes, at the same 2.5%
one-sided level as the plain 95% bound) > the breakeven win rate implied by the class's own average win / loss sizes
(avg loss / (avg win + avg loss)), never below PROVEN_MIN_LB (50%) when the class has no losses to size it. Without the
correction ~15 classes tested at 95% each give a ~1-in-3 chance that some losing class passes by luck; with it ~2.5%.
"""

from __future__ import annotations

import math
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from trap_filters import DEPOSIT_RATE_PER_HOUR  # noqa: E402  (Forever: 2h 5%, 8h 20%, 24h 60% of the vendor price)

AH_KEEP = 0.95
LISTING_HOURS = 24
VENDOR_PROXY_FRAC = 0.25
MIN_HELD_OBS = 2
MAX_FILL_FRAC = 0.50  # above the median the book is unknown: never assume more than half of the listed units
DECLINE_DAYS = 14
PROVEN_MIN_N = 8  # resolved (filled) picks a setup class needs before it can be PROVEN
PROVEN_MIN_LB = 0.50  # Wilson LB floor when the class's own breakeven win rate cannot be computed (no losses yet)
PROVEN_FAMILY = 15  # setup classes the gate tests (5 category groups x deep / shallow / unknown dip): Bonferroni family
PROVEN_Z = statistics.NormalDist().inv_cdf(1 - 0.025 / PROVEN_FAMILY)  # ~2.94 (plain 95% Wilson: 1.96)
TRACK_MIN_N = 3  # below this a track-record line says "no track record yet"


def wilson_lower(hits: int, n: int, z: float = 1.96) -> float:
    """Wilson 95% lower bound of a win rate (0..1); same formula as quant_engine.wilson_lower (kept here so the
    scorecard can import this module without a quant_engine <-> scorecard import cycle)."""
    if n <= 0:
        return 0.0
    p = hits / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def snap_min(row: list) -> int:
    """Scan-equivalent snapshot low of a Forever AH day row [lowest, median, p10, ...]: (lowest + p10) / 2 (the
    calibration in the module docstring); the lowest itself when p10 is missing or not above it."""
    lo, _med, p10 = row[0], row[1], row[2]
    return int(round((lo + p10) / 2)) if p10 and p10 > lo else int(lo)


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


def turnover_sold_rate(removed_per_day, listed) -> float | None:
    """Turnover sold/day (the sold/day estimate every section uses, 2026-12-30 audit): units that leave the AH per day
    minus the most that can have expired in that day.

    removed_per_day = Forever AH's "sold per day". Checked against hourly history (get_price_history, 7 days, 10
    items) it is the sum of positive hour-to-hour drops in listed units within 0.5-1.4x (median ~1.1x): it counts every
    disappearance -- sales, cancels AND expiries -- so it is a ceiling. Every unit that expires in the next 24h is
    listed right now (a 24h listing expires once), so expiries per day <= units listed, and removed - listed is what
    must have been bought (or cancelled). Biases: cancels and 2h/8h listings push it up; same-hour churn (listed and
    bought between two hourly snapshots) pushes it down. The old units-decline rate (`units_decline_rate`) stays the
    floor: on 136 items the turnover rate is a median 5x it (p25 1x, p75 10x) and Forever AH's count ~11x. None without
    inputs."""
    r, n = _num(removed_per_day), _num(listed)
    if r is None or n is None or r < 0 or n < 0:
        return None
    return max(0.0, r - n)


def turnover_ratio(removed_per_day, listed) -> float | None:
    """Turnover sold/day per listed unit (tau): the replay applies it to a past day's listed quantity."""
    t, n = turnover_sold_rate(removed_per_day, listed), _num(listed)
    return t / n if t is not None and n else None


def turnover_ratios(latest: dict | None) -> dict[int, float]:
    """{item_id: tau} from latest.json market rows carrying Forever AH's sold_per_day and listed quantity (same
    snapshot). The replay uses today's tau for past days: a rate parameter, not a price, so no price look-ahead."""
    out: dict[int, float] = {}
    if not isinstance(latest, dict):
        return out
    for r in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
        if isinstance(r, dict) and isinstance(r.get("item_id"), int) and r["item_id"] not in out:
            t = turnover_ratio(r.get("sold_per_day"), r.get("quantity"))
            if t is not None:
                out[r["item_id"]] = t
    return out


def sold_estimate(floor_rate, turnover_rate) -> float | None:
    """The sold/day estimate: the turnover rate, never below the units-decline floor."""
    vals = [v for v in (_num(floor_rate), _num(turnover_rate)) if v is not None]
    return max(vals) if vals else None


def strict_sold_rates(fah_store: dict | None, bnet_hist: dict | None, latest: dict | None = None) -> dict[int, tuple[float, str]]:
    """{item_id: (sold/day estimate, source)} -- the sold/day the honest backtest grades with (`Market.rate`).

    With latest.json rows: the turnover rate (`turnover_sold_rate`: Forever AH removals minus units listed), never
    below the units-decline floor; source "turnover" when the turnover rate is the larger. Floor sources:
    "fah" = Forever AH daily listed quantity (data/fah_history.json.gz, last DECLINE_DAYS days);
    "bnet" = Battle.net full-AH scans, the last scan of each day (data/full_ah_history.json.gz), used only
    when the Forever AH history gives no rate (fewer than 4 days)."""
    out: dict[int, tuple[float, str]] = {}
    items = (fah_store or {}).get("items") if isinstance(fah_store, dict) else None
    if isinstance(items, dict):
        try:
            import fah_history  # noqa: PLC0415
            for k in items:
                try:
                    iid = int(k)
                except (TypeError, ValueError):
                    continue
                ser = fah_history.series(fah_store, iid)
                if len(ser) >= 4:
                    r = units_decline_rate([p[3] for _d, p in ser])
                    if r is not None:
                        out[iid] = (r, "fah")
        except Exception:  # noqa: BLE001  (history unreadable: fall back to the Battle.net scans)
            pass
    dates = (bnet_hist or {}).get("dates") if isinstance(bnet_hist, dict) else None
    bitems = (bnet_hist or {}).get("items") if isinstance(bnet_hist, dict) else None
    if isinstance(dates, list) and isinstance(bitems, dict):
        for k, rows in bitems.items():
            try:
                iid = int(k)
            except (TypeError, ValueError):
                continue
            if iid in out or not isinstance(rows, list):
                continue
            by_day: dict[int, float] = {}
            for row in rows:  # rows are in scan order: the last row of a day is that day's last scan
                if isinstance(row, list) and len(row) >= 4 and isinstance(row[0], int) and _num(row[3]) is not None:
                    by_day[row[0]] = row[3]
            r = units_decline_rate([by_day[d] for d in sorted(by_day)])
            if r is not None:
                out[iid] = (r, "bnet")
    if isinstance(latest, dict):
        seen: set[int] = set()
        for row in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
            if not isinstance(row, dict) or not isinstance(row.get("item_id"), int) or row["item_id"] in seen:
                continue
            seen.add(row["item_id"])
            t = turnover_sold_rate(row.get("sold_per_day"), row.get("quantity"))
            if t is None:
                continue
            fl = out.get(row["item_id"])
            if fl is None or t > fl[0]:
                out[row["item_id"]] = (t, "turnover")
    return out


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


def grade_fair(buy_c, sell_c, qty, fill_obs: dict | None, window: list, rate, vendor_c=None, complete: bool = True,
               vendor_frac: float = VENDOR_PROXY_FRAC) -> dict:
    """FAIR grade of one pick (module docstring). fill_obs / window must carry CALIBRATED snapshot lows (a Battle.net
    scan min per scan, a Forever AH day's `snap_min`), the same on both sides. Same return shape as `grade`, plus
    "q_obs" (qualifying scans/days) and "q_days" (qualifying periods converted to days); held_days / held_obs mirror
    them so the reports can share code. `touch` is left to the strict grade (it reads the raw lowest / median)."""
    buy, sell, want = _num(buy_c), _num(sell_c), int(_num(qty) or 0)
    out = {"status": "unobserved", "filled": 0, "sold": 0, "held_days": 0, "held_obs": 0, "q_days": 0.0, "q_obs": 0,
           "net_c": 0, "dep_c": 0, "win": None, "conf": None, "dep24": None, "last_low": None}
    if not buy or not sell or buy <= 0 or sell <= 0 or want < 1:
        out["status"] = "invalid"
        return out
    if fill_obs is None:
        return out
    seen = [o for o in window if o]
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
        return out
    out["status"] = "graded"
    r = max(0.0, _num(rate) or 0.0)
    q_obs, q_days, sold, last_sale_idx = 0, 0.0, 0, 0
    for i, o in enumerate(window, 1):
        if not o:
            continue
        ok = sum(1 for v in o["lows"] if v >= sell)  # scans where we would be the cheapest listing
        if not ok:
            continue
        q_obs += ok
        q_days += ok / len(o["lows"])
        cap = int(math.floor(r * q_days + 1e-9))
        if min(filled, cap) > sold:
            sold, last_sale_idx = min(filled, cap), i
    if q_obs < MIN_HELD_OBS:
        sold, last_sale_idx = 0, 0
    dep = deposit_24h(buy, vendor_c, vendor_frac)
    last_low = seen[-1]["lows"][-1]  # the end-of-window snapshot
    unsold = filled - sold
    dep_c = dep * (sold * max(0, last_sale_idx - 1) + unsold * len(window))
    net = sold * (sell * AH_KEEP - buy) + unsold * (min(last_low, sell) * AH_KEEP - buy) - dep_c
    out.update(sold=sold, q_obs=q_obs, q_days=round(q_days, 3), held_obs=q_obs, held_days=round(q_days, 3),
               net_c=int(round(net)), dep_c=int(round(dep_c)), win=net > 0, dep24=round(dep, 1), last_low=last_low)
    return out


# --------------------------------------------------------------------------- setup classes


def class_stats(nets_c: list) -> dict:
    """Track record of one setup class from its resolved (filled) picks' fair net copper: n, wins, Wilson LB, mean net,
    average win / loss and the breakeven win rate those sizes imply (None without both wins and losses)."""
    nets = [float(v) for v in nets_c if _num(v) is not None]
    n, wins = len(nets), sum(1 for v in nets if v > 0)
    w = [v for v in nets if v > 0]
    lo = [-v for v in nets if v <= 0]
    avg_w = statistics.mean(w) if w else None
    avg_l = statistics.mean(lo) if lo else None
    be = avg_l / (avg_w + avg_l) if avg_w and avg_l is not None and avg_w + avg_l > 0 else None
    ex_best = sorted(nets)[:-1]
    return {"n": n, "wins": wins, "wr": round(wins / n, 3) if n else None, "lb": round(wilson_lower(wins, n), 3),
            "lb_adj": round(wilson_lower(wins, n, PROVEN_Z), 3),
            "mean_g": round(statistics.mean(nets) / 10000, 2) if n else None,
            "mean_ex_best_g": round(statistics.mean(ex_best) / 10000, 2) if ex_best else None,
            "avg_win_g": round(avg_w / 10000, 2) if avg_w is not None else None,
            "avg_loss_g": round(avg_l / 10000, 2) if avg_l is not None else None,
            "breakeven": round(be, 3) if be is not None else None}


def is_proven(st: dict | None) -> bool:
    """PROVEN: n >= PROVEN_MIN_N, mean fair net > 0 (also without the class's best pick) and the multiple-testing
    corrected Wilson LB ("lb_adj") above the breakeven win rate implied by the class's own average win / loss
    (PROVEN_MIN_LB when it cannot be computed: no losses observed). A record without "lb_adj" / "mean_ex_best_g"
    (written before the correction) is never proven: re-run scripts/flip_backtest.py."""
    if not isinstance(st, dict) or (st.get("n") or 0) < PROVEN_MIN_N or not ((st.get("mean_g") or 0) > 0):
        return False
    if not ((st.get("mean_ex_best_g") or 0) > 0) or not isinstance(st.get("lb_adj"), (int, float)):
        return False
    be = st.get("breakeven")
    return st["lb_adj"] > (be if isinstance(be, (int, float)) else PROVEN_MIN_LB)


def track_text(st: dict | None) -> str:
    """'similar setups: won 7/9, avg +3.10g' (or 'no track record yet' under TRACK_MIN_N resolved picks)."""
    if not isinstance(st, dict) or (st.get("n") or 0) < TRACK_MIN_N or st.get("mean_g") is None:
        n = (st or {}).get("n") or 0
        return "similar setups: no track record yet" + (f" (n={n})" if n else "")
    return f"similar setups: won {st['wins']}/{st['n']}, avg {st['mean_g']:+.2f}g"


# --------------------------------------------------------------------------- observations


def _day(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


class Market:
    """Every observed price per item and UTC day: Forever AH daily rows, Battle.net daily rollups and per-run scans.
    fah = the fah_history store (fah_history.load), bnet = the full_ah_history store (bnet_ah.load_full_ah_history)."""

    def __init__(self, fah: dict, bnet: dict, tau: dict | None = None):
        import bnet_ah  # noqa: PLC0415  (lazy: the scorecard imports this module)
        import fah_history  # noqa: PLC0415
        self.tau: dict[int, float] = {int(k): float(v) for k, v in (tau or {}).items() if _num(v) is not None}
        self.fah: dict[int, dict[str, list]] = {}
        for k in ((fah or {}).get("items") or {}):
            if str(k).isdigit():
                pts = dict(fah_history.series(fah, k))
                if pts:
                    self.fah[int(k)] = pts
        self.fah_days = sorted({d for pts in self.fah.values() for d in pts})
        self.fah_updated = fah_history.parse_iso((fah or {}).get("updated"))
        # Battle.net: {iid: {day: [(ts or None, min, med, qty, auctions), ...]}}; a daily rollup is that day's latest
        # run, so it is only used for days without a per-run scan of the item
        self.bnet: dict[int, dict[str, list]] = {}
        bnet = bnet or {}
        dates = bnet.get("dates") or []
        runs_by: dict[int, dict[str, list]] = {}
        for run in bnet_ah.get_runs(bnet):
            ts = bnet_ah._parse_iso(run.get("ts"))
            if not ts:
                continue
            for iid, (mn, med, qty, auc) in bnet_ah.decode_run(run).items():
                runs_by.setdefault(int(iid), {}).setdefault(_day(ts), []).append((ts, mn, med, qty, auc))
        for k, rows in (bnet.get("items") or {}).items():
            if not str(k).isdigit():
                continue
            iid = int(k)
            per = self.bnet.setdefault(iid, {})
            for r in rows:
                if isinstance(r, list) and len(r) >= 5 and 0 <= r[0] < len(dates) and r[1] > 0:
                    per[dates[r[0]]] = [(None, r[1], r[2], r[3], r[4])]
            for day, scans in (runs_by.get(iid) or {}).items():
                per[day] = sorted(scans, key=lambda s: s[0])
        for iid, per in runs_by.items():
            if iid not in self.bnet:
                self.bnet[iid] = dict(per)
        stamps = [bnet_ah._parse_iso(bnet.get("updated_at_utc")), self.fah_updated]
        newest = max([s for s in stamps if s] or [datetime(2000, 1, 1, tzinfo=timezone.utc)])
        self.last_full_day = _day(newest - timedelta(days=1))  # the newest UTC day is still incomplete

    def obs(self, iid: int, day: str, fah_low: str = "lowest") -> dict | None:
        """The day's observations: Battle.net scans (high) when the item was scanned that day, else Forever AH (low).
        fah_low="snapshot" (the FAIR grade): a Forever AH day's lowest is replaced by the scan-equivalent `snap_min`
        -- the all-day minimum sits 34% under the median on the median item-day. Battle.net scans are snapshots
        already and are used as they are by both grades."""
        scans = (self.bnet.get(iid) or {}).get(day)
        if scans:
            last = scans[-1]
            return day_obs(day, [s[1] for s in scans], med=statistics.median([s[2] for s in scans]),
                           qty=last[3], listings=last[4], src="bnet")
        row = (self.fah.get(iid) or {}).get(day)
        if row and row[0]:
            low = snap_min(row) if fah_low == "snapshot" else row[0]
            return day_obs(day, [low], med=row[1], qty=row[3], listings=row[4], p10=row[2], src="fah")
        return None

    def snap_series(self, iid: int, last_day: str, days: int = 14) -> list[int]:
        """Daily calibrated snapshot lows (Forever AH `snap_min`) of the `days` days ending at last_day (inclusive)."""
        pts = self.fah.get(iid) or {}
        ds = sorted(d for d in pts if d <= last_day and pts[d][0])[-days:]
        return [snap_min(pts[d]) for d in ds]

    def floor_rate(self, iid: int, day: str) -> float | None:
        """Units-decline sold/day from data up to `day` (Forever AH daily quantity, else Battle.net daily)."""
        pts = self.fah.get(iid) or {}
        days = [d for d in pts if d <= day]
        if len(days) >= 4:
            ordered = [pts[d][3] for d in sorted(days)]
            r = units_decline_rate(ordered)
            if r is not None:
                return r
        b = self.bnet.get(iid) or {}
        qs = [b[d][-1][3] for d in sorted(b) if d <= day]
        return units_decline_rate(qs)

    def listed_at(self, iid: int, day: str) -> float | None:
        """Units listed on the last day <= `day` (Forever AH daily, else the day's last Battle.net scan)."""
        pts = self.fah.get(iid) or {}
        ds = [d for d in pts if d <= day and _num(pts[d][3]) is not None]
        if ds:
            return float(pts[max(ds)][3])
        b = self.bnet.get(iid) or {}
        ds = [d for d in b if d <= day and b[d] and _num(b[d][-1][3]) is not None]
        return float(b[max(ds)][-1][3]) if ds else None

    def rate(self, iid: int, day: str) -> float | None:
        """Sold/day at `day`: the turnover estimate (tau x units listed that day, `turnover_sold_rate`) when the item
        has a tau, never below the units-decline floor; the floor alone otherwise."""
        fl = self.floor_rate(iid, day)
        tau = self.tau.get(iid)
        if tau is None:
            return fl
        n = self.listed_at(iid, day)
        return sold_estimate(fl, tau * n if n is not None else None)

    def known(self, iid: int) -> bool:
        return iid in self.fah or iid in self.bnet


def window_days(t_iso: str, hold_h: float) -> tuple[str, list[str]]:
    """(fill day, the UTC days after it whose start falls before t + hold): the grading window of a pick made at t."""
    t = datetime.fromisoformat(str(t_iso).replace("Z", "+00:00")).astimezone(timezone.utc)
    end = t + timedelta(hours=float(hold_h))
    fill = _day(t)
    days, d = [], datetime.strptime(fill, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    while d < end:
        days.append(_day(d))
        d += timedelta(days=1)
    return fill, days


def grade_both(m: "Market", iid: int, t_iso: str, hold_h: float, buy_c, sell_c, qty, vendor_c=None,
               vendor_frac: float = VENDOR_PROXY_FRAC) -> dict:
    """STRICT + FAIR grades of one pick made at t_iso from a Market (same rules as scripts/flip_backtest.py):
    {"fair": grade_fair(...), "strict": grade(...), "complete": window covered by complete data days}."""
    fill, days = window_days(t_iso, hold_h)
    complete = bool(days) and days[-1] <= m.last_full_day
    rate = m.rate(iid, fill)
    strict = grade(buy_c, sell_c, qty, m.obs(iid, fill), [m.obs(iid, x) for x in days], rate, vendor_c,
                   complete=complete, vendor_frac=vendor_frac)
    fair = grade_fair(buy_c, sell_c, qty, m.obs(iid, fill, "snapshot"), [m.obs(iid, x, "snapshot") for x in days], rate,
                      vendor_c, complete=complete, vendor_frac=vendor_frac)
    return {"fair": fair, "strict": strict, "complete": complete}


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
