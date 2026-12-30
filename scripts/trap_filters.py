#!/usr/bin/env python3
"""Trap Shield: deterministic anti-trap engine for the WoW: Forever AH dashboard (pure Python 3.12 stdlib).

Every number comes from the Battle.net full-AH scan (order-book ladders from bnet_ah.aggregate_auctions, or
the per-item quantiles when no ladder survives), the Forever AH rows (market value, p10, sold/day, 24h/7d
change) and the stored cycle/quant metrics. Nothing is invented: a missing input skips its check (and is said
so in the flag detail) instead of being guessed.

Taxonomy (code -> HARD-BLOCK / SOFT-WARN):
  supply_wall          units + gold listed strictly below the realistic sell target (= the queue in front of
                       you). block: wall > WALL_BLOCK_DAYS of sales, or > WALL_WARN_DAYS of sales while
                       clearing it costs > WALL_BLOCK_BANKROLL_SHARE of the bankroll. warn: > WALL_WARN_DAYS of
                       sales or clearing gold > the per-item budget.
  buyout_wall          the classic near-min wall (qty within 5% of min dominates the book) -> block.
  inflated_anchor      the sell target / listing median sits far above the realistic clearing price
                       (Forever AH market value; without it the book's p25 x 1.08; never above the live listing
                       median; BoE gear without a market value: never above the top of the cheap cluster below the
                       largest >= 30% gap of the ladder; after a <= -30% 24h crash: never above the cheapest-25% VWAP
                       x 1.08). block: target >= 2.0x realistic, or median >= 2.5x realistic while the target
                       leaned on it (target >= 1.25x), or realistic <= buy. Otherwise the target is CAPPED at the
                       realistic price (2% undercut) and profit recomputed; warn when the cap was material.
  single_listing_bait  penny listings (<= 50c) with absurd ROI, or an extreme (>= 80%) discount supported by
                       < 3 units near the min -> block; a lone tiny listing at the min -> warn.
  thin_market          <= 2 live buyout auctions -> block; <= 4 -> warn.
  illiquid             sold/day < 5 -> block (< 20 warn); BoE gear / recipes below the section's gear minimum
                       (30/day for flips & deals, 10/day for crafts) -> block, below 100/day -> warn; BoE gear
                       with unknown sold/day -> block in overnight picks (warn elsewhere).
  deposit_bleed        deposit = vendor sell x 2.5%/listing-hour (Forever's 2h 5% / 8h 20% / 24h 60% rates);
                       refunded on sale, lost on every expiry. Expected expiries come from a queue model
                       (wall + own qty) / sold-per-day vs the listing duration. block when net after the 5% cut
                       and the expected deposit loss <= 0; warn when deposits eat > 25% of the net.
  no_margin            realistic target x 0.95 <= effective buy cost -> block.
  thin_margin          (v2) the realistic (capped) net misses the overnight screener minimums (1s/u, 8% ROI, 0.50g
                       total) without any other trap -> block; a deep, liquid commodity (>= 20 auctions, >= 200 units,
                       >= 100 sold/day or unknown but >= 50 auctions / 500 units, no wall / knife / bait / bleed) still
                       netting >= 4% ROI and >= 0.50g -> warn (kept, target capped at the realistic price).
  vendor_price         (v2) only where the data knows a vendor PURCHASE price (crafting reagents with source
                       "vendor"): buying on the AH above it, or a sell target above it (buyers can use the vendor)
                       -> warn (the target is capped at the vendor price).
  falling_knife        worst 7d change (cycle metric and Forever AH) <= -40% without a >= +10% 24h rebound, or a
                       24h crash <= -40% on a 7d <= -25% trend -> block; 7d <= -20% or 24h <= -30% -> warn.
  structural_downtrend (long history, data/fah_history.json.gz via scripts/fah_trends.py) >= 21 days of Forever AH
                       daily prices with 30d <= -25%, since launch <= -35% and a negative 30-day slope -> block (it is
                       not a dip); >= 14 days with 30d <= -15% and all-time <= -20%, or a 30-day slope <= -1%/day
                       (R^2 >= 0.5) -> warn. Applied by apply_long_trends after the section checks.
  stale_deal           the deal's unit buyout is no longer on the live book (unit < live min by > 3%) or the item
                       has no live listing at all -> block.
  crafting_mirage      effective reagent cost from the order books for the needed quantities, output price vs the
                       live book, output liquidity, mats > 40% of the bankroll, skill above the player's
                       (when exposed) -> block broken / illiquid / unaffordable crafts; thin reagent books warn.
  cycle_noise          single-day spikes (24h >= +100% / 7d >= +150%), overnight windows with < 6 samples, stale
                       (> 24h) cycle data -> warn.
  volatility           quant daily volatility or cycle IQR spread >= 60% -> warn.

Position sizing (v2, position_size): qty = min(units at/below the buy price (+5% of min) on the book or
qty_within_5pct, the per-item bankroll cap (22% of bankroll), a liquidity cap (overnight 25% of a day's sales,
deals/flips 1 day), the screener's own quantity); live deals are indivisible lots (the whole lot or nothing).
Concentration (v2, concentration): soft warning when > 40% of the suggested overnight allocation or 3+ picks share
one category / crafting reagent.

Each evaluation returns {verdict: block|warn|ok, flags: [{code, severity, detail}], reason, realistic_target,
paper_target, avg_buy, net_unit (deposit-adjusted), net_total_g, paper_net_total_g, wall{units, gold_g, days,
est}, deposit_loss_unit, conf_penalty}. Soft warnings cost CONF_PENALTY_PER_WARN confidence points each.

Standalone (offline, no network): python3 scripts/trap_filters.py  -> prints which of today's
recommendations in data/ would be blocked / warned (data files are not modified).
"""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TRAP_VERSION = 2  # v2: thin_margin relabel / liquid re-admission, capped flip targets, sizing, concentration
CT = ZoneInfo("America/Chicago")
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

BANKROLL_G = 250.0
PER_ITEM_BUDGET_PCT = 0.22  # bnet_ah.OVERNIGHT_MAX_BUDGET_PCT
PLAYER_SKILLS = {"alchemy": 300, "tailoring": 240}
AH_KEEP = 0.95
UNDERCUT = 0.98

# Order book
BOOK_LEVELS = 40  # in-memory ladder depth per item (lowest price levels, equal prices merged)
BOOK_PERSIST_LEVELS = 12
BOOK_PERSIST_MAX_ITEMS = 160
CRAFT_CHECK_PER_PROF = 40  # top recipes by paper profit per player profession get a crafting trap check
DEPTH_FRACTION = 0.25  # depth-weighted realistic price = VWAP of the cheapest 25% of the book

# Thresholds
WALL_BLOCK_DAYS = 3.0
WALL_WARN_DAYS = 1.0
WALL_BLOCK_BANKROLL_SHARE = 0.40
ANCHOR_WARN_RATIO = 1.25
ANCHOR_BLOCK_TARGET_RATIO = 2.0
ANCHOR_BLOCK_MEDIAN_RATIO = 2.5
MEDIAN_WARN_RATIO = 1.8
NO_MV_ANCHOR_P25_MULT = 1.08
CLUSTER_GAP_RATIO = 1.30  # BoE gear: a >= 30% jump between adjacent book levels splits a bimodal (random-suffix) book
PENNY_COPPER = 50
PENNY_ROI_PCT = 300.0
BAIT_DISCOUNT = 0.80
BAIT_MIN_SUPPORT_UNITS = 3
THIN_BLOCK_AUCTIONS = 2
THIN_WARN_AUCTIONS = 4
ILLIQUID_BLOCK_SPD = 5.0
ILLIQUID_WARN_SPD = 20.0
GEAR_BLOCK_SPD = 30.0
CRAFT_GEAR_BLOCK_SPD = 10.0
GEAR_WARN_SPD = 100.0
BATCH_WARN_DAILY_SHARE = 0.50
FALLING_BLOCK_7D = -40.0
FALLING_WARN_7D = -20.0
FALLING_CRASH_24H = -40.0
FALLING_CRASH_7D = -25.0
FALLING_WARN_24H = -30.0
REBOUND_24H = 10.0
SPIKE_24H = 100.0
SPIKE_7D = 150.0
CYCLE_MIN_SAMPLES = 6
CYCLE_STALE_H = 24.0
VOL_WARN_PCT = 60.0
STALE_DEAL_TOL = 0.03
DEPOSIT_RATE_PER_HOUR = 0.025  # Forever faction house: 2h -> 5%, 8h -> 20%, 24h -> 60% of vendor sell (exactly linear)
DEPOSIT_EXPIRE_FLOOR = {"gear": 0.35, "other": 0.10}
DEPOSIT_MAX_RELISTS = 6.0
DEPOSIT_WARN_SHARE = 0.25
CRAFT_BANKROLL_SHARE = 0.40
CRAFT_REAGENT_SLIPPAGE_WARN = 1.15
CRAFT_UNLISTED_OUTPUT_MIN_SPD = 10.0
CONF_PENALTY_PER_WARN = 8
# Overnight screener minimums (mirrors bnet_ah.OVERNIGHT_MIN_*; trap_filters cannot import bnet_ah at module level)
SCREEN_MIN_UNIT_COPPER = 100
SCREEN_MIN_ROI_PCT = 8.0
SCREEN_MIN_TOTAL_G = 0.50
THIN_MARGIN_MIN_ROI_PCT = 4.0  # a deep liquid commodity below the 8% floor is kept (warned) down to this ROI
DEEP_MIN_AUCTIONS = 20
DEEP_MIN_UNITS = 200
DEEP_MIN_SPD = 100.0
DEEP_UNKNOWN_SPD_AUCTIONS = 50  # sold/day unknown: the book alone must prove depth
DEEP_UNKNOWN_SPD_UNITS = 500
DEEP_MIN_UNITS_PER_AUCTION = 2.0  # stackable listings when is_commodity is unknown
THIN_MARGIN_DISQUALIFY = frozenset({"supply_wall", "buyout_wall", "falling_knife", "single_listing_bait", "deposit_bleed",
                                    "thin_market", "vendor_price", "structural_downtrend"})
# Position sizing
SIZING_CAP_PCT = {"overnight": PER_ITEM_BUDGET_PCT, "deals": PER_ITEM_BUDGET_PCT, "flips": PER_ITEM_BUDGET_PCT}
SIZING_LIQ_DAYS = {"overnight": 0.25, "deals": 1.0, "flips": 1.0}  # overnight = bnet_ah.OVERNIGHT_MAX_DAILY_SHARE
SIZING_DEPTH_SLACK = 1.05  # units at/below the buy price, or within 5% of the live min when the buy is the min
# Concentration
CONC_SHARE = 0.40
CONC_MIN_PICKS = 3
CRAFT_CONC_PICKS_PER_PROF = 3  # the highlight-sized craft picks checked for a shared reagent
CONF_PENALTY_MAX = 24
QUANT_TARGET_NET_ROI = 0.10  # quant_engine.TARGET_NET_ROI (buy_cap = sell x 0.95 / 1.10)
QUANT_BLOCK_PENALTY = 40  # a hard-blocked item's quant record drops ~a band (it is never recommended anyway)

GEAR_CATEGORIES = frozenset({"cloth_leather", "other", "weapons", "armor"})
GEAR_CLASSES = frozenset({"armor", "weapon"})
GEAR_QUALITIES = frozenset({"UNCOMMON", "RARE", "EPIC", "LEGENDARY"})
CRAFT_GEAR_CATEGORIES = frozenset({
    "robes and vests", "shoes", "gloves", "leggings", "hoods", "shirts", "spaulders", "cloaks", "belts",
    "bracers", "dressed for the occasion", "chest", "legs", "feet", "hands", "head", "shoulder", "shoulders",
    "waist", "wrist", "back",
})
DURATION_H = {"2h": 2, "8h": 8, "24h": 24, "12h": 12, "48h": 48}  # Forever lists 2h / 8h / 24h; 12h / 48h = legacy labels

TRAP_LABEL = {
    "supply_wall": "supply wall",
    "buyout_wall": "wall",
    "inflated_anchor": "inflated anchor",
    "single_listing_bait": "bait listing",
    "thin_market": "thin market",
    "illiquid": "illiquid",
    "deposit_bleed": "deposit bleed",
    "no_margin": "no margin",
    "falling_knife": "falling knife",
    "structural_downtrend": "structural downtrend",
    "stale_deal": "stale deal",
    "crafting_mirage": "crafting mirage",
    "cycle_noise": "cycle noise",
    "volatility": "volatility",
    "thin_margin": "thin margin",
    "vendor_price": "vendor price",
}
# Gemini rejected_traps risk_flag vocabulary
GEMINI_RISK_FLAG = {
    "supply_wall": "fake_wall", "buyout_wall": "fake_wall", "inflated_anchor": "overpriced_entry",
    "single_listing_bait": "thin_liquidity", "thin_market": "thin_liquidity", "illiquid": "thin_liquidity",
    "deposit_bleed": "margin_after_cut", "no_margin": "margin_after_cut", "falling_knife": "falling_knife",
    "structural_downtrend": "falling_knife", "stale_deal": "thin_liquidity", "crafting_mirage": "capital_trap", "cycle_noise": "thin_liquidity",
    "volatility": "thin_liquidity", "thin_margin": "margin_after_cut", "vendor_price": "overpriced_entry",
}
SECTION_LABEL = {"overnight": "Overnight", "deals": "Live deals", "crafting": "Crafting", "flips": "Flip radar",
                 "gemini": "Gemini brief"}


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _pos(v) -> float | None:
    n = _num(v)
    return n if n is not None and n > 0 else None


def g(copper) -> str:
    """Compact gold text for flag details: 9.56g / 0.29g / 2c."""
    c = _num(copper)
    if c is None:
        return "—"
    if abs(c) < 100:
        return f"{int(round(c))}c"
    return f"{c / 10000:,.2f}g"


def _norm(name) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]+", " ", str(name or "").lower())).strip()


# --------------------------------------------------------------------------- order-book ladders


def book_metrics(sorted_lots: list[tuple[float, int]], total_qty: int, max_levels: int = BOOK_LEVELS) -> dict:
    """Compact book for one item from its ascending (unit_price, qty) lots (one pass, equal copper prices merged).

    book = [[price, qty], ...] for the lowest `max_levels` price levels; price_levels = all distinct levels;
    book_complete = every level kept; min_lot_qty / min_lot_listings / min_lot_share describe the cheapest level
    (single-listing bait detection)."""
    book: list[list[int]] = []
    levels = 0
    last = None
    min_listings = 0
    it = iter(sorted_lots)
    for price, qty in it:
        p = int(price + 0.5)
        if p != last:
            levels += 1
            if levels > max_levels:
                # past the kept depth only the distinct-level count matters (set build, no per-lot branching)
                levels = max_levels + len({int(pr + 0.5) for pr, _q in it} | {p})
                break
            last = p
            book.append([p, int(qty)])
        else:
            book[-1][1] += int(qty)
        if levels == 1:
            min_listings += 1
    min_q = book[0][1] if book else 0
    return {
        "book": book,
        "price_levels": levels,
        "book_complete": levels <= max_levels,
        "min_lot_qty": min_q,
        "min_lot_listings": min_listings,
        "min_lot_share": round(min_q / total_qty, 4) if total_qty else None,
    }


def units_below(book: list | None, price, inclusive: bool = False) -> int:
    """Units listed strictly below `price` (or at/below when inclusive)."""
    p = _num(price)
    if not book or p is None:
        return 0
    n = 0
    for lp, q in book:
        if lp < p or (inclusive and lp == p):
            n += q
        else:
            break
    return n


def gold_to_clear_below(book: list | None, price, inclusive: bool = False) -> int:
    """Copper needed to buy out every unit listed strictly below `price`."""
    p = _num(price)
    if not book or p is None:
        return 0
    total = 0
    for lp, q in book:
        if lp < p or (inclusive and lp == p):
            total += lp * q
        else:
            break
    return int(total)


def effective_buy_cost(book: list | None, qty) -> dict:
    """Walk the book cheapest-first: {qty, filled, total, avg, max_price, short}. avg/total are None without a book."""
    want = max(0, int(_num(qty) or 0))
    filled = 0
    total = 0
    max_p = None
    for lp, q in book or []:
        if filled >= want:
            break
        take = min(q, want - filled)
        filled += take
        total += lp * take
        max_p = lp
    return {
        "qty": want,
        "filled": filled,
        "total": int(total) if book else None,
        "avg": int(round(total / filled)) if filled else None,
        "max_price": max_p,
        "short": filled < want,
    }


def depth_weighted_price(book: list | None, frac: float = DEPTH_FRACTION, total_qty=None) -> int | None:
    """VWAP of the cheapest `frac` of the units (a realistic lower-book clearing price)."""
    if not book:
        return None
    tot = int(_num(total_qty) or 0) or sum(q for _p, q in book)
    want = max(1, int(math.ceil(tot * frac)))
    res = effective_buy_cost(book, want)
    return res["avg"]


def estimate_book(f: dict) -> list[list[int]] | None:
    """Synthetic ladder from the quantiles we always have (min, qty within 5%/15%, p10, p25, median, max, total).
    Used only when no real ladder survived; every value it uses is observed, the placement between quantiles is
    linear (flagged `est` in the results)."""
    mn = _pos(f.get("min_buyout"))
    tot = int(_num(f.get("total_qty")) or 0)
    if not mn or tot <= 0:
        return None
    anchors: list[tuple[float, float]] = []
    q5, q15 = _num(f.get("qty5")), _num(f.get("qty15"))
    if q5 is not None and q5 > 0:
        anchors.append((mn * 1.05, q5))
    if q15 is not None and q15 > 0:
        anchors.append((mn * 1.15, q15))
    for key, share in (("p10", 0.10), ("p25", 0.25), ("median", 0.50)):
        v = _pos(f.get(key))
        if v:
            anchors.append((max(v, mn), tot * share))
    mx = _pos(f.get("max_buyout"))
    anchors.sort(key=lambda a: a[0])
    ladder: list[list[int]] = []
    prev_p, cum = mn, 0.0
    for p, c in anchors:
        c = min(float(tot), c)
        if c > cum:
            lp = mn if p <= mn * 1.05 else (prev_p + p) / 2.0
            ladder.append([int(round(lp)), int(round(c - cum))])
            cum = c
        prev_p = max(prev_p, p)
    if cum < tot:
        top = mx if (mx and mx > prev_p) else prev_p * 1.25
        ladder.append([int(round((prev_p + top) / 2.0)), int(round(tot - cum))])
    merged: list[list[int]] = []
    for p, q in sorted(ladder):
        if q <= 0:
            continue
        if merged and merged[-1][0] == p:
            merged[-1][1] += q
        else:
            merged.append([p, q])
    return merged or None


# --------------------------------------------------------------------------- facts (one normalized dict per item)

FACT_KEYS = (
    "item_id", "name", "category", "quality", "item_class", "is_commodity", "vendor_sell",
    "min_buyout", "p10", "p25", "median", "max_buyout", "total_qty", "auctions", "qty5", "qty15",
    "book", "book_complete", "price_levels", "min_lot_qty", "min_lot_listings",
    "market_value", "fah_p10", "fah_median", "spd", "chg_7d", "chg_24h", "vol_pct", "cycle", "live", "vendor_buy",
)


def facts_from_agg(row: dict | None, fah: dict | None = None, cat_entry: dict | None = None, cm: dict | None = None,
                   quant_rec: dict | None = None, **overrides) -> dict:
    """Facts for one item from a bnet_ah aggregated row (+ Forever AH row, catalog entry, cycle metric, quant record)."""
    row = row if isinstance(row, dict) else {}
    fah = fah if isinstance(fah, dict) else {}
    cat_entry = cat_entry if isinstance(cat_entry, dict) else {}
    cm = cm if isinstance(cm, dict) else None
    qr = quant_rec if isinstance(quant_rec, dict) else {}
    chg7 = [v for v in ((cm or {}).get("trend_7d_pct"), fah.get("change_7d_pct")) if _num(v) is not None]
    vol = _num((qr.get("vol") or {}).get("pct"))
    if vol is None and cm:
        vol = _num(cm.get("volatility_pct"))
    spd = _num(fah.get("sold_per_day"))
    if spd is None:
        spd = _num(row.get("sold_per_day"))
    if spd is None and cm:
        spd = _num(cm.get("est_daily_volume"))
    f = {
        "item_id": row.get("item_id") or fah.get("item_id"),
        "name": cat_entry.get("name") or fah.get("name") or row.get("name"),
        "category": str(cat_entry.get("category") or fah.get("category") or row.get("category") or "").lower(),
        "quality": str(cat_entry.get("quality") or fah.get("quality") or row.get("quality") or "").upper(),
        "item_class": str(fah.get("item_class") or cat_entry.get("item_class") or "").lower(),
        "is_commodity": row.get("is_commodity") if isinstance(row.get("is_commodity"), bool) else None,
        "vendor_sell": _num(cat_entry.get("vendor_sell")) if _num(cat_entry.get("vendor_sell")) is not None else _num(fah.get("vendor_sell")),
        "min_buyout": _pos(row.get("min_buyout")),
        "p10": _pos(row.get("p10")),
        "p25": _pos(row.get("p25")),
        "median": _pos(row.get("median")),
        "max_buyout": _pos(row.get("max_buyout")),
        "total_qty": _num(row.get("total_qty")),
        "auctions": _num(row.get("buyout_auction_count")) if _num(row.get("buyout_auction_count")) is not None else _num(row.get("auction_count")),
        "qty5": _num(row.get("qty_within_5pct")),
        "qty15": _num(row.get("qty_within_15pct")),
        "book": row.get("book") if isinstance(row.get("book"), list) and row.get("book") else None,
        "book_complete": bool(row.get("book_complete", True)),
        "price_levels": _num(row.get("price_levels")),
        "min_lot_qty": _num(row.get("min_lot_qty")),
        "min_lot_listings": _num(row.get("min_lot_listings")),
        "market_value": _pos(fah.get("market_value")),
        "fah_p10": _pos(fah.get("p10_unit")),
        "fah_median": _pos(fah.get("median_unit")),
        "spd": spd if spd is not None and spd >= 0 else None,
        "chg_7d": chg7,
        "chg_24h": _num(fah.get("change_24h_pct")),
        "vol_pct": vol,
        "cycle": cm,
        "live": True if row.get("min_buyout") else None,
        "vendor_buy": None,  # a known vendor PURCHASE price (crafting reagent source "vendor"); never guessed
    }
    for k, v in overrides.items():
        if v is not None:
            f[k] = v
    return f


def is_gear(f: dict) -> bool:
    """BoE gear / recipe heuristic: non-commodity armor/weapon-like listings (each auction = one unit)."""
    cat = str(f.get("category") or "").lower()
    if cat == "recipes":
        return True
    if f.get("is_commodity") is True:
        return False
    cls = str(f.get("item_class") or "").lower()
    if cls in GEAR_CLASSES:
        return True
    if cat in ("consumables", "herbs", "metals", "elementals", "enchanting", "event_mats"):
        return False
    q = str(f.get("quality") or "").upper()
    tot, auc = _num(f.get("total_qty")), _num(f.get("auctions"))
    single_units = tot is not None and auc is not None and auc > 0 and tot <= auc
    if cat == "cloth_leather":
        return single_units or q in GEAR_QUALITIES
    return cat in GEAR_CATEGORIES and q in GEAR_QUALITIES and (single_units or tot is None)


def cluster_break(book: list | None, below=None) -> tuple[int, int, int] | None:
    """(top price of the cheap cluster, units in it, next price level) at the largest jump of >= CLUSTER_GAP_RATIO
    between adjacent levels of a real ladder (only gaps starting below `below` when given), else None.
    2400x9 2450x1 3500x1 6660x1 6900x1 -> (3500, 11, 6660)."""
    if not isinstance(book, list) or len(book) < 2:
        return None
    lim = _num(below)
    best, cum = None, 0
    for (p0, q0), (p1, _q1) in zip(book, book[1:]):
        cum += int(q0)
        if lim is not None and p0 >= lim:
            break
        if p0 > 0 and p1 >= p0 * CLUSTER_GAP_RATIO and (best is None or p1 / p0 > best[2] / best[0]):
            best = (int(p0), cum, int(p1))
    return best


def realistic_price(f: dict) -> tuple[int | None, str]:
    """(realistic clearing price, source): Forever AH market value, else the book's p25 x 1.08 (the screener's own
    conservative anchor), else the listing median; never above the live listing median.

    Two order-book guards lower it further (never raise it):
      * BoE gear without a market value: a random-suffix book is often bimodal (cheap cluster, price gap, expensive
        cluster of better suffixes), so p25 / the median can sit in a cluster the cheap units never reach. The price
        is capped at the top of the cheap cluster below the largest >= 30% gap of the real ladder.
      * A market value after a 24h crash (<= -30%) lags the live book: capped at the VWAP of the cheapest 25% of the
        book x 1.08 (the same margin the p25 anchor allows)."""
    med = _pos(f.get("median")) or _pos(f.get("fah_median"))
    mv = _pos(f.get("market_value"))
    if mv:
        val, src = mv, "market value"
    elif _pos(f.get("p25")):
        val, src = f["p25"] * NO_MV_ANCHOR_P25_MULT, "book p25×1.08"
    elif med:
        val, src = med, "median"
    else:
        return None, ""
    if med and val > med:
        val, src = med, "listing median"
    book = f.get("book") if isinstance(f.get("book"), list) and f.get("book") else None
    if book and not mv and is_gear(f):
        br = cluster_break(book, below=val)
        if br:
            val, src = br[0], "cheap cluster"
    c24 = _num(f.get("chg_24h"))
    if book and mv and c24 is not None and c24 <= FALLING_WARN_24H:
        dp = depth_weighted_price(book, total_qty=f.get("total_qty"))
        if dp and dp * NO_MV_ANCHOR_P25_MULT < val:
            val, src = dp * NO_MV_ANCHOR_P25_MULT, "post-crash book VWAP×1.08"
    return int(round(val)), src


# --------------------------------------------------------------------------- core evaluation


def _flag(flags: list, code: str, severity: str, detail: str) -> None:
    flags.append({"code": code, "severity": severity, "detail": detail})


# Which hard block explains a rejection best (root cause first: a phantom/bait/thin book makes every price stat moot)
REASON_PRIORITY = ("stale_deal", "single_listing_bait", "thin_market", "falling_knife", "structural_downtrend", "buyout_wall", "supply_wall",
                   "inflated_anchor", "crafting_mirage", "illiquid", "deposit_bleed", "no_margin", "thin_margin",
                   "vendor_price", "cycle_noise", "volatility")


def _finish(flags: list[dict], out: dict) -> dict:
    flags.sort(key=lambda x: (x["severity"] != "block", REASON_PRIORITY.index(x["code"]) if x["code"] in REASON_PRIORITY else 99))
    blocks = [x for x in flags if x["severity"] == "block"]
    warns = [x for x in flags if x["severity"] == "warn"]
    out["verdict"] = "block" if blocks else ("warn" if warns else "ok")
    out["flags"] = flags
    out["reason"] = blocks[0]["detail"] if blocks else ("; ".join(w["detail"] for w in warns[:2]) if warns else "Trap-checked: no trap found")
    out["conf_penalty"] = 0 if blocks else min(CONF_PENALTY_MAX, CONF_PENALTY_PER_WARN * len(warns))
    return out


def _wall_check(flags, wall_units, wall_gold, spd, total_qty, bankroll_g, budget_copper, est) -> float | None:
    days = (wall_units / spd) if (spd and spd > 0) else None
    tag = " (est. from quantiles)" if est else ""
    detail = f"Supply wall: {wall_units:,} units / {wall_gold / 10000:,.0f}g below target" + (
        f" = {days:.1f} days of sales" if days is not None else "") + tag
    big_gold = wall_gold >= bankroll_g * WALL_BLOCK_BANKROLL_SHARE * 10000
    if days is not None:
        if days > WALL_BLOCK_DAYS or (days > WALL_WARN_DAYS and big_gold):
            _flag(flags, "supply_wall", "block", detail)
        elif days > WALL_WARN_DAYS or (days > WALL_WARN_DAYS / 2 and budget_copper and wall_gold > budget_copper):
            _flag(flags, "supply_wall", "warn", detail)
    elif total_qty and wall_units >= 20 and wall_units / total_qty >= 0.5:
        _flag(flags, "supply_wall", "warn", detail + " (sold/day unknown)")
    return days


def _trend_checks(flags, f: dict) -> None:
    t7 = [float(v) for v in f.get("chg_7d") or [] if _num(v) is not None]
    worst = min(t7) if t7 else None
    best = max(t7) if t7 else None
    c24 = _num(f.get("chg_24h"))
    if worst is not None and worst <= FALLING_BLOCK_7D:
        if c24 is not None and c24 >= REBOUND_24H:
            _flag(flags, "falling_knife", "warn", f"7d {worst:+.0f}% with 24h {c24:+.0f}% rebound")
        else:
            _flag(flags, "falling_knife", "block", f"Falling knife: 7d {worst:+.1f}% without rebound" + (f" (24h {c24:+.0f}%)" if c24 is not None else ""))
    elif c24 is not None and c24 <= FALLING_CRASH_24H and worst is not None and worst <= FALLING_CRASH_7D:
        _flag(flags, "falling_knife", "block", f"Falling knife: 24h {c24:+.0f}% on a 7d {worst:+.0f}% slide")
    elif (worst is not None and worst <= FALLING_WARN_7D) or (c24 is not None and c24 <= FALLING_WARN_24H):
        parts = ([f"7d {worst:+.0f}%"] if worst is not None and worst <= FALLING_WARN_7D else []) + (
            [f"24h {c24:+.0f}%"] if c24 is not None and c24 <= FALLING_WARN_24H else [])
        _flag(flags, "falling_knife", "warn", "Downtrend: " + ", ".join(parts))
    if (c24 is not None and c24 >= SPIKE_24H) or (best is not None and best >= SPIKE_7D):
        parts = ([f"24h {c24:+.0f}%"] if c24 is not None and c24 >= SPIKE_24H else []) + (
            [f"7d {best:+.0f}%"] if best is not None and best >= SPIKE_7D else [])
        _flag(flags, "cycle_noise", "warn", "Price spike (" + ", ".join(parts) + "): anchor unreliable")


def _cycle_checks(flags, f: dict, section: str) -> None:
    cm = f.get("cycle") if isinstance(f.get("cycle"), dict) else None
    vol = _num(f.get("vol_pct"))
    iqr = _num((cm or {}).get("volatility_iqr_pct"))
    if vol is not None and vol >= VOL_WARN_PCT:
        _flag(flags, "volatility", "warn", f"High volatility {vol:.0f}%/day")
    elif iqr is not None and iqr >= VOL_WARN_PCT:
        _flag(flags, "volatility", "warn", f"Wide price range (IQR {iqr:.0f}% of median)")
    if not cm:
        return
    age = _num(cm.get("cache_age_h"))
    if age is not None and age > CYCLE_STALE_H:
        _flag(flags, "cycle_noise", "warn", f"Cycle data {age:.0f}h old")
    if section == "overnight":
        smp = (cm.get("overnight_window") or {}).get("samples") or {}
        ln, dn = _num(smp.get("late_night")), _num(smp.get("daytime"))
        if (ln is not None and ln < CYCLE_MIN_SAMPLES) or (dn is not None and dn < CYCLE_MIN_SAMPLES):
            _flag(flags, "cycle_noise", "warn", f"Overnight cycle from few samples (n={int(ln or 0)}/{int(dn or 0)})")


def evaluate_flip(
    f: dict,
    buy,
    target,
    qty=1,
    section: str = "flips",
    duration: str = "8h",
    bankroll_g: float = BANKROLL_G,
    budget_copper=None,
    gear_block_spd: float = GEAR_BLOCK_SPD,
) -> dict:
    """Trap-check buying `qty` at `buy` (copper/unit) to relist at `target` (copper/unit)."""
    flags: list[dict] = []
    buy_c = int(round(_num(buy) or 0))
    paper_t = int(round(_num(target) or 0))
    qty_i = max(1, int(_num(qty) or 1))
    spd = _num(f.get("spd"))
    tot = _num(f.get("total_qty"))
    real_book = f.get("book") if isinstance(f.get("book"), list) and f.get("book") else None
    est_book = None if (real_book and f.get("book_complete", True)) else estimate_book(f)
    book = real_book or est_book
    est = real_book is None

    # Effective entry cost: walk the ladder cheapest-first (the real book, else the estimated one); never the cheapest
    # listing's price for every unit. Units past the end of the ladder are priced at its top level (a floor: the
    # unseen rest of a truncated book is at least that expensive).
    avg_buy = buy_c
    eb_total = buy_c * qty_i
    if book:
        eb = effective_buy_cost(book, qty_i)
        if eb["filled"]:
            eb_total = eb["total"] + (qty_i - eb["filled"]) * (eb["max_price"] or buy_c)
            avg_buy = max(buy_c, int(round(eb_total / qty_i)))
        if eb["short"] and real_book and f.get("book_complete", True):
            _flag(flags, "thin_market", "warn", f"Only {eb['filled']} of {qty_i} units on the book")

    # Inflated anchor -> realistic target
    real, real_src = realistic_price(f)
    med = _pos(f.get("median")) or _pos(f.get("fah_median"))
    target_eff = paper_t
    if real and paper_t > 0:
        t_ratio = paper_t / real
        m_ratio = (med / real) if med else None
        if real <= buy_c:
            _flag(flags, "inflated_anchor", "block", f"Realistic price {g(real)} ({real_src}) ≤ buy {g(buy_c)}")
        elif t_ratio >= ANCHOR_BLOCK_TARGET_RATIO or (m_ratio and m_ratio >= ANCHOR_BLOCK_MEDIAN_RATIO and t_ratio >= ANCHOR_WARN_RATIO):
            _flag(flags, "inflated_anchor", "block",
                  f"Inflated anchor: target {g(paper_t)}" + (f" / median {g(med)}" if med else "") + f" vs {real_src} {g(real)}")
        if t_ratio > 1.0:
            target_eff = int(real * UNDERCUT)
            if t_ratio >= ANCHOR_WARN_RATIO or (m_ratio and m_ratio >= MEDIAN_WARN_RATIO):
                if not any(x["code"] == "inflated_anchor" for x in flags):
                    _flag(flags, "inflated_anchor", "warn", f"Target capped {g(paper_t)} → {g(target_eff)} ({real_src} {g(real)})")
        elif m_ratio and m_ratio >= MEDIAN_WARN_RATIO:
            _flag(flags, "inflated_anchor", "warn", f"Listing median {g(med)} is {m_ratio:.1f}× {real_src} {g(real)} (bimodal book)")

    # Known vendor purchase price (only reagents the data lists as vendor-sold): nobody pays the AH more than it
    vb = _pos(f.get("vendor_buy"))
    if vb:
        if buy_c > vb:
            _flag(flags, "vendor_price", "warn", f"AH buy {g(buy_c)} is above the vendor price {g(vb)}: buy it from the vendor")
        if target_eff > vb:
            _flag(flags, "vendor_price", "warn", f"Target capped {g(target_eff)} → vendor price {g(vb)} (buyers can use the vendor)")
            target_eff = int(vb)

    # Near-min buyout wall (bnet_ah screener rule)
    q5 = _num(f.get("qty5"))
    if q5 and tot:
        share = q5 / max(1.0, tot)
        if (q5 >= 100 and share >= 0.55) or (q5 >= 500 and share >= 0.35):
            _flag(flags, "buyout_wall", "block", f"Buyout wall: {int(q5):,} units ({share * 100:.0f}% of supply) within 5% of min")

    # Supply wall between buy and the realistic target
    wall_units, wall_gold, wall_days = 0, 0, None
    if book and target_eff > 0:
        below = units_below(book, target_eff)
        gold_below = gold_to_clear_below(book, target_eff)
        if real_book and not f.get("book_complete", True) and target_eff > real_book[-1][0] and est_book:
            e_below = units_below(est_book, target_eff)
            if e_below > below:
                gold_below += gold_to_clear_below(est_book, target_eff) - gold_to_clear_below(est_book, real_book[-1][0], inclusive=True)
                below = e_below
                est = True
        wall_units = max(0, below - qty_i)
        wall_gold = max(0, gold_below - eb_total)
        wall_days = _wall_check(flags, wall_units, wall_gold, spd, tot, bankroll_g, budget_copper, est)

    # Thin market / bait listings
    aucs = _num(f.get("auctions"))
    if aucs is not None and aucs <= THIN_BLOCK_AUCTIONS:
        _flag(flags, "thin_market", "block", f"Thin market: only {int(aucs)} live auction(s)")
    elif aucs is not None and aucs <= THIN_WARN_AUCTIONS:
        _flag(flags, "thin_market", "warn", f"Thin market: {int(aucs)} live auctions")
    paper_roi = ((paper_t * AH_KEEP - buy_c) / buy_c * 100.0) if buy_c > 0 else None
    if buy_c <= PENNY_COPPER and paper_roi is not None and paper_roi >= PENNY_ROI_PCT:
        _flag(flags, "single_listing_bait", "block", f"Penny listing: buy {g(buy_c)} vs target {g(paper_t)} ({paper_roi:,.0f}% paper ROI)")
    ref = real or med
    q15 = _num(f.get("qty15"))
    if ref and buy_c > 0 and 1 - buy_c / ref >= BAIT_DISCOUNT and (q15 if q15 is not None else 0) < BAIT_MIN_SUPPORT_UNITS:
        _flag(flags, "single_listing_bait", "block", f"Bait: {(1 - buy_c / ref) * 100:.0f}% below {g(ref)} from {int(q15 or 0)} unit(s) near min")
    if real_book and len(real_book) > 1 and (f.get("min_lot_listings") or 0) == 1 and real_book[0][1] <= 2 \
            and real_book[1][0] >= real_book[0][0] * 1.3 and qty_i > real_book[0][1]:
        _flag(flags, "single_listing_bait", "warn", f"Min price is one tiny listing ({real_book[0][1]}u); next level {g(real_book[1][0])}")

    # Liquidity
    gear = is_gear(f)
    if spd is None and gear and section == "overnight":
        # overnight capital sits in the order for a night or more: an unmeasured BoE sell rate is not a pick
        _flag(flags, "illiquid", "block", "Illiquid BoE: sold/day unknown")
    elif spd is None:
        _flag(flags, "illiquid", "warn", "Sold/day unknown")
    elif spd < ILLIQUID_BLOCK_SPD:
        _flag(flags, "illiquid", "block", f"Illiquid: {spd:.1f} sold/day")
    elif gear and spd < gear_block_spd:
        _flag(flags, "illiquid", "block", f"Illiquid BoE: {spd:.0f} sold/day (< {gear_block_spd:.0f})")
    elif gear and spd < GEAR_WARN_SPD:
        _flag(flags, "illiquid", "warn", f"BoE gear: {spd:.0f} sold/day")
    elif spd < ILLIQUID_WARN_SPD:
        _flag(flags, "illiquid", "warn", f"Slow: {spd:.0f} sold/day")
    if spd and qty_i > spd * BATCH_WARN_DAILY_SHARE and qty_i > 1:
        _flag(flags, "illiquid", "warn", f"Batch {qty_i} > {BATCH_WARN_DAILY_SHARE * 100:.0f}% of daily sales")

    _trend_checks(flags, f)
    _cycle_checks(flags, f, section)

    # Deposit bleed & net after the 5% cut
    vendor = _num(f.get("vendor_sell")) or 0.0
    dur_h = DURATION_H.get(duration, 12)
    dep_unit = vendor * DEPOSIT_RATE_PER_HOUR * dur_h
    floor = DEPOSIT_EXPIRE_FLOOR["gear" if gear else "other"]
    if spd and spd > 0:
        days_to_sell = (wall_units + qty_i) / spd
        lost = min(DEPOSIT_MAX_RELISTS, max(floor, days_to_sell * 24.0 / dur_h - 1.0))
    else:
        days_to_sell = None
        lost = 1.0
    dep_loss = int(round(dep_unit * lost))
    net_unit = int(round(target_eff * AH_KEEP - avg_buy - dep_loss))
    if target_eff > 0 and net_unit <= 0:
        if dep_loss > 0 and target_eff * AH_KEEP - avg_buy > 0:
            _flag(flags, "deposit_bleed", "block", f"Deposit bleed: {g(target_eff * AH_KEEP - avg_buy)}/u net eaten by {g(dep_loss)}/u expected deposit loss")
        else:
            _flag(flags, "no_margin", "block", f"No margin: realistic {g(target_eff)} × 0.95 vs cost {g(avg_buy)}")
    elif dep_loss > 0 and dep_loss > DEPOSIT_WARN_SHARE * (net_unit + dep_loss):
        _flag(flags, "deposit_bleed", "warn", f"Deposits eat {g(dep_loss)}/u of {g(net_unit + dep_loss)}/u net")

    out = {
        "section": section,
        "buy": buy_c,
        "avg_buy": avg_buy,
        "qty": qty_i,
        "paper_target": paper_t,
        "realistic_target": target_eff,
        "realistic_src": real_src,
        "realistic_price": real,
        "net_unit": net_unit,
        "net_total_g": round(net_unit * qty_i / 10000.0, 2),
        "paper_net_total_g": round((paper_t * AH_KEEP - buy_c) * qty_i / 10000.0, 2),
        "wall": {"units": int(wall_units), "gold_g": round(wall_gold / 10000.0, 2),
                 "days": round(wall_days, 2) if wall_days is not None else None, "est": est},
        "deposit_loss_unit": dep_loss,
        "days_to_sell": round(days_to_sell, 2) if days_to_sell is not None else None,
        "spd": spd,
        "gear": gear,
    }
    return _finish(flags, out)


def evaluate_deal(deal: dict, f: dict, live_known: bool = True, bankroll_g: float = BANKROLL_G) -> dict:
    """Forever AH /deals row: stale/phantom check against the live Battle.net book, then the flip checks."""
    unit = _pos(deal.get("unit_buyout"))
    if unit is None and _pos(deal.get("buyout")) and _pos(deal.get("quantity")):
        unit = deal["buyout"] / deal["quantity"]
    target = _pos(deal.get("resale_unit")) or _pos(deal.get("market_value")) or 0
    qty = int(_num(deal.get("quantity")) or 1)
    res = evaluate_flip(f, unit or 0, target, qty, section="deals", bankroll_g=bankroll_g,
                        budget_copper=bankroll_g * PER_ITEM_BUDGET_PCT * 10000)
    live_min = _pos(f.get("min_buyout"))
    extra = []
    if live_known and f.get("live") is False:
        extra.append({"code": "stale_deal", "severity": "block", "detail": "Phantom deal: no live Battle.net listing"})
    elif live_min and unit and unit < live_min * (1 - STALE_DEAL_TOL):
        extra.append({"code": "stale_deal", "severity": "block", "detail": f"Stale deal: listed {g(unit)} but live min {g(live_min)}"})
    if extra:
        flags = extra + res["flags"]
        res = _finish(flags, res)
    res["live_min"] = int(live_min) if live_min else None
    return res


def evaluate_craft(row: dict, lookup, prof_key: str = "", bankroll_g: float = BANKROLL_G, player_skill=None) -> dict:
    """One crafting row ({recipe_name, item, crafted_quantity, unit_value, cost, profit, sold_per_day, reagents}).
    `lookup(item_id) -> facts | None`. Reagent cost = walking each reagent's order book for the needed quantity."""
    flags: list[dict] = []
    reag_out = []
    eff_cost = 0
    paper_cost = int(_num(row.get("cost")) or 0)
    est_any = False
    for r in row.get("reagents") or []:
        if not isinstance(r, dict):
            continue
        need = int(_num(r.get("quantity")) or 0)
        unit = _num(r.get("unit_price")) or 0.0
        iid = r.get("item_id")
        rf = lookup(iid) if (str(r.get("source") or "ah") == "ah" and isinstance(iid, int)) else None
        line = {"item_id": iid, "name": r.get("name"), "qty": need, "listed_unit": int(round(unit)), "src": "listed"}
        cost = None
        if rf:
            rbook = rf.get("book") if isinstance(rf.get("book"), list) and rf.get("book") else None
            bk = rbook or estimate_book(rf)
            if bk:
                eb = effective_buy_cost(bk, need)
                avail = sum(q for _p, q in bk)
                if eb["short"] and (rbook is None or rf.get("book_complete", True)) and avail < need:
                    _flag(flags, "crafting_mirage", "block", f"Reagent short: {r.get('name')} {avail}/{need} units listed")
                if eb["filled"]:
                    cost = eb["total"] + (need - eb["filled"]) * (eb["max_price"] or unit)
                    line["src"] = "book" if rbook else "book est."
                    est_any = est_any or rbook is None
            vb = _pos(rf.get("vendor_buy"))
            per_unit = (cost / need) if (cost is not None and need) else unit
            if vb and per_unit > vb:
                _flag(flags, "vendor_price", "warn", f"{r.get('name')} costs {g(per_unit)} on the AH but {g(vb)} from a vendor")
        elif str(r.get("source") or "ah") == "ah" and isinstance(iid, int):
            line["src"] = "listed (not on live AH)"
            _flag(flags, "crafting_mirage", "warn", f"Reagent {r.get('name')} has no live listing (Forever AH price)")
        if cost is None:
            cost = int(round(unit * need))
        line["cost"] = int(cost)
        eff_cost += int(cost)
        reag_out.append(line)
    if paper_cost > 0 and eff_cost > paper_cost * CRAFT_REAGENT_SLIPPAGE_WARN:
        _flag(flags, "crafting_mirage", "warn", f"Thin reagent books: effective mats {g(eff_cost)} vs listed {g(paper_cost)}")

    item = row.get("item") or {}
    out_id = item.get("item_id") if isinstance(item.get("item_id"), int) else None
    cq = _num(row.get("crafted_quantity")) or 1.0
    unit_value = _num(row.get("unit_value")) or 0.0
    of = lookup(out_id) if out_id else None
    spd = _num(row.get("sold_per_day"))
    live_min = _pos((of or {}).get("min_buyout"))
    real_unit = unit_value
    if live_min and live_min < unit_value:
        real_unit = live_min * UNDERCUT  # you must undercut the cheapest live listing
    mv = _pos((of or {}).get("market_value"))
    if mv and mv < real_unit:
        real_unit = mv
    value_real = int(round(real_unit * cq))
    profit_eff = int(round(value_real * AH_KEEP - eff_cost))
    cat = str(row.get("category") or "").lower()
    gear = cat in CRAFT_GEAR_CATEGORIES or (str(item.get("quality") or "").upper() in ("RARE", "EPIC") and cat not in ("reagents", "specialty bags", "bags"))

    if eff_cost > bankroll_g * CRAFT_BANKROLL_SHARE * 10000:
        _flag(flags, "crafting_mirage", "block", f"Unaffordable: mats {g(eff_cost)} = {eff_cost / (bankroll_g * 100):.0f}% of the {bankroll_g:.0f}g bankroll")
    if spd is None or spd < 1.0:
        _flag(flags, "illiquid", "block", f"Illiquid output: {spd or 0:.1f} sold/day")
    elif gear and spd < CRAFT_GEAR_BLOCK_SPD:
        _flag(flags, "illiquid", "block", f"Illiquid BoE output: {spd:.1f} sold/day")
    elif gear and spd < GEAR_BLOCK_SPD:
        _flag(flags, "illiquid", "warn", f"BoE output: {spd:.0f} sold/day")
    if of is None or not live_min:
        if spd is not None and spd < CRAFT_UNLISTED_OUTPUT_MIN_SPD:
            _flag(flags, "crafting_mirage", "block", f"Output not on the live AH and only {spd:.1f} sold/day: price unverified")
        else:
            _flag(flags, "crafting_mirage", "warn", "Output not on the live AH: Forever AH value unverified")
    else:
        aucs = _num(of.get("auctions"))
        if aucs is not None and aucs <= THIN_BLOCK_AUCTIONS:
            _flag(flags, "thin_market", "warn", f"Output thin: {int(aucs)} live auction(s)")
    if profit_eff <= 0:
        _flag(flags, "crafting_mirage", "block", f"Mirage: effective mats {g(eff_cost)} vs realistic value {g(value_real)} × 0.95")
    req = _num(row.get("required_skill")) or _num(row.get("skill"))
    skill = _num(player_skill) if player_skill is not None else PLAYER_SKILLS.get(prof_key)
    if req is not None and skill is not None and req > skill:
        _flag(flags, "crafting_mirage", "block", f"Skill lock: needs {int(req)} (you have {int(skill)})")
    if of:
        _trend_checks(flags, {"chg_7d": of.get("chg_7d"), "chg_24h": of.get("chg_24h")})

    out = {
        "section": "crafting",
        "paper_cost": paper_cost,
        "effective_cost": int(eff_cost),
        "paper_value": int(round(unit_value * cq)),
        "realistic_value": value_real,
        "paper_profit": int(_num(row.get("profit")) or 0),
        "net_profit": profit_eff,
        "net_total_g": round(profit_eff / 10000.0, 2),
        "paper_net_total_g": round((_num(row.get("profit")) or 0) / 10000.0, 2),
        "spd": spd,
        "output_live_min": int(live_min) if live_min else None,
        "reagents": reag_out,
        "est": est_any,
        "skill_known": req is not None,
    }
    return _finish(flags, out)


# --------------------------------------------------------------------------- v2: screener minimums, sizing, concentration


def is_deep_liquid_commodity(f: dict, res: dict | None = None) -> bool:
    """A stackable, deep, fast-selling commodity whose thin realistic margin is still a real trade: >= 20 live
    auctions and >= 200 units listed, sold/day >= 100 (or unknown with >= 50 auctions / 500 units), not BoE gear,
    and no wall / falling knife / bait / thin book / deposit bleed flag (any severity) on its evaluation."""
    if is_gear(f):
        return False
    auc, tot, spd = _num(f.get("auctions")), _num(f.get("total_qty")), _num(f.get("spd"))
    if auc is None or tot is None or auc < DEEP_MIN_AUCTIONS or tot < DEEP_MIN_UNITS:
        return False
    if f.get("is_commodity") is False or (f.get("is_commodity") is None and tot < auc * DEEP_MIN_UNITS_PER_AUCTION):
        return False
    if spd is None:
        if auc < DEEP_UNKNOWN_SPD_AUCTIONS or tot < DEEP_UNKNOWN_SPD_UNITS:
            return False
    elif spd < DEEP_MIN_SPD:
        return False
    flags = (res or {}).get("flags") or []
    if any(x["code"] in THIN_MARGIN_DISQUALIFY for x in flags):
        return False
    # a known-rate illiquidity / oversized-batch warning disqualifies; "Sold/day unknown" alone does not
    return not any(x["code"] == "illiquid" and spd is not None for x in flags)


def apply_screen_minimums(f: dict, res: dict, paper=None) -> dict:
    """Overnight screener minimums on the REALISTIC (capped, deposit-adjusted) numbers of a non-blocked evaluation.

    Missing them is a thin margin, not an inflated anchor (that block is decided inside evaluate_flip): hard block
    as "thin_margin", except a deep, liquid commodity still netting > 0 with >= 4% ROI and >= 0.50g total, which is
    kept with a soft thin_margin warning (res["thin_margin"] = True) at the capped target."""
    if res.get("verdict") == "block":
        return res
    buy = res.get("avg_buy") or res.get("buy") or 0
    net_u, total = res["net_unit"], res["net_total_g"]
    roi = net_u / buy * 100.0 if buy > 0 else 0.0
    misses = ([f"{g(net_u)}/u < 1s"] if net_u < SCREEN_MIN_UNIT_COPPER else []) + (
        [f"ROI {roi:+.1f}% < {SCREEN_MIN_ROI_PCT:g}%"] if roi < SCREEN_MIN_ROI_PCT else []) + (
        [f"{total:.2f}g total < {SCREEN_MIN_TOTAL_G:.2f}g"] if total < SCREEN_MIN_TOTAL_G else [])
    if not misses:
        return res
    paper_c = int(_num(paper) or res.get("paper_target") or 0)
    rt = res["realistic_target"]
    capped = 0 < rt < paper_c
    head = (f"Thin margin: realistic target {g(rt)}" + (f" (paper {g(paper_c)}, {res.get('realistic_src') or 'capped'})" if capped else "")
            + f" leaves {g(net_u)}/u net ({roi:+.1f}% ROI, {total:.2f}g total) after cut + deposits")
    flags = list(res["flags"])
    if net_u > 0 and roi >= THIN_MARGIN_MIN_ROI_PCT and total >= SCREEN_MIN_TOTAL_G and is_deep_liquid_commodity(f, res):
        auc, tot, spd = _num(f.get("auctions")), _num(f.get("total_qty")), _num(f.get("spd"))
        depth = f"{int(auc or 0):,} auctions / {int(tot or 0):,} units" + (f", {spd:,.0f} sold/d" if spd is not None else ", sold/d unknown")
        flags.append({"code": "thin_margin", "severity": "warn",
                      "detail": f"Thin margin: realistic ROI {roi:.1f}% below the usual {SCREEN_MIN_ROI_PCT:g}% floor ({depth}; target {g(rt)})"})
        res["thin_margin"] = True
    else:
        flags.append({"code": "thin_margin", "severity": "block", "detail": head + " — below the screener minimum (" + ", ".join(misses) + ")"})
    return _finish(flags, res)


def depth_units(f: dict, buy) -> int | None:
    """Units purchasable at the buy price: the real book at/below max(buy, live min x 1.05), else qty_within_5pct."""
    b = _pos(buy)
    book = f.get("book") if isinstance(f.get("book"), list) and f.get("book") else None
    q5 = _num(f.get("qty5"))
    if q5 is not None and q5 > 0 and (not book or not b):
        return int(q5)
    if book and b:
        mn = _pos(f.get("min_buyout")) or book[0][0]
        n = units_below(book, max(b, mn * SIZING_DEPTH_SLACK), inclusive=True)
        return max(n, int(q5)) if (q5 and b <= mn * SIZING_DEPTH_SLACK) else n
    return None


def position_size(unit_c, depth=None, spd=None, section: str = "flips", bankroll_g: float = BANKROLL_G,
                  qty_cap=None, lot=None) -> dict | None:
    """Bankroll-safe size for one pick: {"qty", "unit_c", "max_g", "pct", "cap_pct", "depth", "liq", "cap", "lot",
    "bind", "bankroll_g"}. qty = min(depth, floor(bankroll x cap% / unit), liquidity cap, qty_cap); a live-deal lot
    is indivisible (the whole lot if it fits the per-item cap, else 0). bankroll_g <= 0 = no bankroll cap ("All").
    The page JS (sizeFor) mirrors this from data-sz="unit,depth,liq,cap,lot" when the budget pill changes."""
    u = _pos(unit_c)
    u = int(round(u)) if u else 0  # whole copper, exactly as the page JS sees it in data-sz
    if u <= 0:
        return None
    pct = SIZING_CAP_PCT.get(section, PER_ITEM_BUDGET_PCT)
    cap_bp = int(round(pct * 10000))  # per-item cap in copper per gold of bankroll (the JS constant SZ_CAP_BP)
    liq = int(math.floor(spd * SIZING_LIQ_DAYS.get(section, 1.0))) if (_num(spd) or 0) > 0 else None
    dep = int(depth) if _num(depth) is not None and depth >= 0 else None
    cap = int(qty_cap) if _num(qty_cap) is not None and qty_cap >= 0 else None
    lot_q = int(lot) if (_num(lot) or 0) > 0 else None
    budget_c = bankroll_g * cap_bp if bankroll_g and bankroll_g > 0 else None
    if lot_q:
        fits = budget_c is None or u * lot_q <= budget_c + 1e-6
        qty, bind = (lot_q, "lot") if fits else (0, "bankroll")
    else:
        # math.floor(a / b), not a // b: the same IEEE ops as the page JS Math.floor(lim / u)
        caps = {"depth": dep, "liquidity": liq, "pick": cap,
                "bankroll": int(math.floor(budget_c / u)) if budget_c is not None else None}
        caps = {k: v for k, v in caps.items() if v is not None}
        if not caps:
            caps = {"single": 1}
        bind = min(caps, key=lambda k: (caps[k], k != "bankroll"))
        qty = max(0, caps[bind])
    spend = int(qty) * u
    return {
        "qty": int(qty), "unit_c": u, "max_g": round(spend / 10000.0, 2),
        "pct": _js_round(spend / (bankroll_g * 10000) * 1000) / 10 if bankroll_g and bankroll_g > 0 else None,
        "cap_pct": round(pct * 100, 1), "depth": dep, "liq": liq, "cap": cap, "lot": lot_q, "bind": bind,
        "bankroll_g": bankroll_g,
    }


def _js_round(v: float) -> int:
    """JavaScript Math.round (ties toward +Infinity), so server text matches the page JS mirror exactly."""
    r = math.floor(v)
    return int(r + 1 if v - r >= 0.5 else r)


def _js_num(v: float) -> str:
    """JavaScript String(number) for the short decimals used here (8 -> "8", 8.3 -> "8.3")."""
    return str(int(v)) if float(v).is_integer() else repr(float(v))


def sizing_text(sz: dict | None) -> str:
    """'Buy 127 · up to 54.84g (22% of bankroll)'; the page JS sizeFor() renders the identical text from data-sz
    (whole copper rounded half-up to the silver, the percentage to 0.1 with Math.round) for other budgets."""
    if not isinstance(sz, dict) or not isinstance(sz.get("qty"), int):
        return ""
    if sz["qty"] <= 0:
        return (f"Skip · {'lot' if sz.get('lot') else '1 unit'} over the {_js_num(sz.get('cap_pct', 22))}% per-item cap")
    pct = f" ({_js_num(sz['pct'])}% of bankroll)" if isinstance(sz.get("pct"), (int, float)) else ""
    s = (sz["qty"] * int(sz.get("unit_c") or 0) + 50) // 100 if isinstance(sz.get("unit_c"), int) else int(round(sz["max_g"] * 100))
    return f"Buy {sz['qty']:,} · up to {s // 100:,}.{s % 100:02d}g{pct}"


def _exposure(category, is_commodity, gear=None) -> tuple[str, str]:
    """(key, label) of the correlated-exposure bucket a pick belongs to."""
    cat = str(category or "other").lower()
    if gear or (gear is None and is_commodity is False and cat in GEAR_CATEGORIES):
        return "boe_gear", "BoE gear (random-suffix greens / blues)"
    return f"cat:{cat}", cat.replace("_", " ")


def _conc_groups(scope: str, picks: list[tuple[str, str, str, float]], what: str) -> list[dict]:
    """picks = [(name, key, label, alloc_g)] -> warnings for buckets with >= 3 picks or > 40% of the allocation."""
    total = sum(a for *_x, a in picks)
    groups: dict[str, dict] = {}
    for name, key, label, alloc in picks:
        gr = groups.setdefault(key, {"label": label, "picks": [], "alloc_g": 0.0})
        gr["picks"].append(name)
        gr["alloc_g"] += alloc
    out = []
    for key, gr in groups.items():
        n, share = len(gr["picks"]), (gr["alloc_g"] / total if total > 0 else 0.0)
        if n >= CONC_MIN_PICKS or (n >= 2 and share > CONC_SHARE):
            out.append({"scope": scope, "key": key, "label": gr["label"], "n": n, "of": len(picks),
                        "alloc_g": round(gr["alloc_g"], 2), "share_pct": round(share * 100, 1), "picks": gr["picks"][:8],
                        "detail": f"{n} of {len(picks)} {what} ({share * 100:.0f}% of {total:.2f}g) share {gr['label']}"})
    return sorted(out, key=lambda x: (-x["share_pct"], -x["n"]))


def concentration(latest: dict, index: "MarketIndex | None" = None, analysis: dict | None = None) -> list[dict]:
    """Soft correlated-exposure warnings (never blocks): overnight picks (those fitting the overnight allocation),
    the Gemini overnight picks, and the highlight-sized craft picks sharing one reagent."""
    out: list[dict] = []
    cands = [c for c in (latest.get("overnight_candidates") or {}).get("candidates") or [] if isinstance(c, dict)]
    fit = [c for c in cands if c.get("fits_overnight_budget", True)]
    rows = []
    for c in fit:
        sz = c.get("sizing") if isinstance(c.get("sizing"), dict) else {}
        alloc = _num(sz.get("max_g")) if sz else None
        alloc = alloc if alloc is not None else (_num(c.get("max_budget_g")) or 0.0)
        key, label = _exposure(c.get("category"), c.get("is_commodity"))
        rows.append((str(c.get("item_name") or "?"), key, label, alloc))
    if len(rows) >= 2:
        out += _conc_groups("overnight", rows, "overnight picks")
    if isinstance(analysis, dict):
        by_id = {c.get("item_id"): c for c in cands}
        by_name = {_norm(c.get("item_name")): c for c in cands}
        grows = []
        for p in analysis.get("overnight_buy_before_bed") or []:
            if not isinstance(p, dict):
                continue
            c = by_id.get(p.get("item_id")) or by_name.get(_norm(p.get("item_name")))
            f = (index.facts(p.get("item_id")) if index is not None else None) or {}
            cat = (c or {}).get("category") or f.get("category")
            comm = (c or {}).get("is_commodity") if c else f.get("is_commodity")
            key, label = _exposure(cat, comm, gear=is_gear(f) if (f and not c) else None)
            grows.append((str(p.get("item_name") or "?"), key, label, _num(p.get("max_budget_g")) or 0.0))
        if len(grows) >= 2:
            out += _conc_groups("gemini", grows, "Gemini overnight picks")
    # crafts: the best few surviving recipes per profession, grouped by each reagent they consume; cooldown crafts
    # (Mooncloth, transmutes) are never suggested (pure-flip rule, as in the Highlights craft picks)
    import pure_flip  # noqa: PLC0415 -- pure_flip imports this module

    cd = pure_flip.cooldown_info(latest)
    picks_by_prof: dict[str, list[dict]] = {}
    for key, r in craft_candidates(latest):
        t = r.get("trap") if isinstance(r.get("trap"), dict) else None
        if t is None or t.get("v") == "block" or pure_flip.is_cooldown_recipe(r.get("recipe_name"), (r.get("item") or {}).get("name"), cd):
            continue
        picks_by_prof.setdefault(key, []).append(r)
    craft_rows = []
    for key, rs in picks_by_prof.items():
        rs.sort(key=lambda r: -(_num((r.get("trap") or {}).get("net_g")) or 0))
        craft_rows += rs[:CRAFT_CONC_PICKS_PER_PROF]
    if len(craft_rows) >= 2:
        dep: dict[str, dict] = {}
        total_cost = sum(_num(r.get("cost")) or 0 for r in craft_rows)
        for r in craft_rows:
            name = str(r.get("recipe_name") or (r.get("item") or {}).get("name") or "?")
            for rg in r.get("reagents") or []:
                if not isinstance(rg, dict) or not rg.get("name"):
                    continue
                d = dep.setdefault(str(rg["name"]), {"picks": [], "cost": 0.0})
                if name not in d["picks"]:
                    d["picks"].append(name)
                d["cost"] += (_num(rg.get("unit_price")) or 0) * (_num(rg.get("quantity")) or 0)
        for rname, d in dep.items():
            n = len(d["picks"])
            share = d["cost"] / total_cost if total_cost > 0 else 0.0
            if n >= CONC_MIN_PICKS or (n >= 2 and share > CONC_SHARE):
                out.append({"scope": "crafting", "key": f"reagent:{_norm(rname)}", "label": rname, "n": n, "of": len(craft_rows),
                            "alloc_g": round(d["cost"] / 10000.0, 2), "share_pct": round(share * 100, 1), "picks": d["picks"][:8],
                            "detail": f"{n} of {len(craft_rows)} suggested crafts depend on {rname} ({share * 100:.0f}% of their mat cost)"})
    return out


# --------------------------------------------------------------------------- offline market index (latest.json + history)


class MarketIndex:
    """Facts per item from data already on disk / in memory: live aggregates (when the fetch passes them), the
    persisted compact books, full-AH bucket rows, Forever AH rows, overnight candidates, deals, crafting rows,
    cycle/quant metrics, the item catalog and the newest Battle.net run/daily close in the history file."""

    def __init__(self, latest: dict, history: dict | None = None, agg: dict | None = None, catalog: dict | None = None):
        self.latest = latest if isinstance(latest, dict) else {}
        self.agg = agg if isinstance(agg, dict) else {}
        self.catalog = catalog if isinstance(catalog, dict) else {}
        self.books = {str(k): v for k, v in ((self.latest.get("trap_shield") or {}).get("books") or {}).items()}
        self.cycles = self.latest.get("cycle_metrics") or {}
        self.quant = ((self.latest.get("quant") or {}).get("items")) or {}
        self.rows: dict[int, dict] = {}
        self.fah: dict[int, dict] = {}
        self.live_min: dict[int, tuple] = {}
        self.vendor: dict[int, int] = {}  # known vendor purchase prices (crafting reagents with source "vendor")
        self.live_known = bool(self.agg) or bool((self.latest.get("full_ah") or {}).get("enabled"))
        self._load_latest()
        self._load_history(history)

    def _merge(self, store: dict, iid, fields: dict) -> None:
        if not isinstance(iid, int) or isinstance(iid, bool):
            return
        r = store.setdefault(iid, {})
        for k, v in fields.items():
            if r.get(k) is None and v is not None:
                r[k] = v

    def _load_latest(self) -> None:
        d = self.latest
        for t in (d.get("tracked_items") or []) + (d.get("expanded_market") or []):
            if isinstance(t, dict):
                self._merge(self.fah, t.get("item_id"), {k: t.get(k) for k in (
                    "name", "category", "quality", "item_class", "market_value", "p10_unit", "median_unit",
                    "sold_per_day", "change_7d_pct", "change_24h_pct", "vendor_sell")})
                if t.get("bnet_min_buyout") is not None:
                    self._merge(self.rows, t.get("item_id"), {
                        "min_buyout": t.get("bnet_min_buyout"), "median": t.get("bnet_median"),
                        "total_qty": t.get("bnet_qty"), "auction_count": t.get("bnet_auctions"),
                        "qty_within_5pct": t.get("bnet_qty_within_5pct")})
        fa = d.get("full_ah") or {}
        for bucket in ("underpriced_snipes", "thin_supply_resets", "high_velocity_flips", "buyout_wall_traps"):
            for r in fa.get(bucket) or []:
                if isinstance(r, dict):
                    self._merge(self.rows, r.get("item_id"), {k: r.get(k) for k in (
                        "min_buyout", "p10", "p25", "median", "total_qty", "auction_count", "qty_within_5pct",
                        "qty_within_15pct", "is_commodity")})
                    self._merge(self.fah, r.get("item_id"), {"name": r.get("name"), "category": r.get("category"),
                                                              "quality": r.get("quality"), "vendor_sell": r.get("vendor_sell"),
                                                              "sold_per_day": r.get("sold_per_day")})
        for c in (d.get("overnight_candidates") or {}).get("candidates") or []:
            if isinstance(c, dict):
                self._merge(self.rows, c.get("item_id"), {"total_qty": c.get("total_qty"), "auction_count": c.get("auction_count"),
                                                           "is_commodity": c.get("is_commodity")})
                self._merge(self.fah, c.get("item_id"), {"name": c.get("item_name"), "category": c.get("category"),
                                                          "sold_per_day": c.get("sold_per_day")})
        for x in d.get("deals") or []:
            if isinstance(x, dict):
                self._merge(self.fah, x.get("item_id"), {"name": x.get("name"), "quality": x.get("quality"),
                                                          "market_value": x.get("market_value"), "sold_per_day": x.get("sold_per_day")})
        for rows in (d.get("crafting") or {}).values():
            for r in rows if isinstance(rows, list) else []:
                it = (r or {}).get("item") or {}
                self._merge(self.fah, it.get("item_id"), {"name": it.get("name"), "quality": it.get("quality"),
                                                           "sold_per_day": r.get("sold_per_day")})
                for rg in (r or {}).get("reagents") or []:
                    iid, up = (rg or {}).get("item_id"), _pos((rg or {}).get("unit_price"))
                    if str((rg or {}).get("source") or "") == "vendor" and isinstance(iid, int) and up:
                        self.vendor[iid] = int(min(up, self.vendor.get(iid, up)))

    def _load_history(self, history: dict | None) -> None:
        if not isinstance(history, dict) or not history:
            return
        import bnet_ah  # lazy: bnet_ah imports this module
        dates = history.get("dates") or []
        runs = bnet_ah.get_runs(history)
        if runs:
            try:
                for iid, (mn, med, qty, auc) in bnet_ah.decode_run(runs[-1]).items():
                    self.live_min[int(iid)] = (mn, med, qty, auc)
            except (TypeError, ValueError):
                pass
        if dates:
            last_idx = len(dates) - 1
            for k, rows in (history.get("items") or {}).items():
                if not str(k).isdigit() or int(k) in self.live_min or not rows:
                    continue
                row = rows[-1]
                if isinstance(row, list) and len(row) >= 5 and row[0] == last_idx:
                    self.live_min[int(k)] = (int(row[1]), int(row[2]), int(row[3]), int(row[4]))
        self.live_known = self.live_known or bool(self.live_min)

    def facts(self, iid) -> dict | None:
        if not isinstance(iid, int) or isinstance(iid, bool):
            return None
        row = dict(self.agg.get(iid) or self.agg.get(str(iid)) or {})
        for k, v in (self.rows.get(iid) or {}).items():
            if row.get(k) is None:
                row[k] = v
        lv = self.live_min.get(iid)
        if lv:
            mn, med, qty, auc = lv
            for k, v in (("min_buyout", mn), ("median", med), ("total_qty", qty), ("auction_count", auc)):
                if row.get(k) is None:
                    row[k] = v
        if not row.get("book") and self.books.get(str(iid)):
            row["book"] = decode_book(self.books[str(iid)])
            row["book_complete"] = False
        fah = self.fah.get(iid)
        cat = self.catalog.get(str(iid)) if isinstance(self.catalog.get(str(iid)), dict) else None
        if not row and not fah and not cat:
            return None
        row["item_id"] = iid
        f = facts_from_agg(row, fah, cat, self.cycles.get(str(iid)), self.quant.get(str(iid)))
        f["vendor_buy"] = self.vendor.get(iid)
        if self.live_known:
            f["live"] = bool(row.get("min_buyout"))
        return f


# --------------------------------------------------------------------------- section integrations


def compact(res: dict) -> dict:
    """Small per-item trap record stored on candidate/deal/craft rows (and rendered as badges)."""
    out = {
        "v": res["verdict"],
        "codes": sorted({x["code"] for x in res["flags"]}),
        "reason": res["reason"],
        "flags": [{"code": x["code"], "severity": x["severity"], "detail": x["detail"]} for x in res["flags"]][:4],
        "net_g": res.get("net_total_g"),
        "penalty": res.get("conf_penalty", 0),
    }
    if res.get("wall"):
        out["wall"] = res["wall"]
    for k in ("realistic_target", "paper_target", "effective_cost", "realistic_value", "deposit_loss_unit", "spd", "live_min"):
        if res.get(k) is not None:
            out[k] = res[k]
    return out


def _audit_entry(item_id, name, section: str, res: dict, **extra) -> dict:
    e = {
        "item_id": item_id if isinstance(item_id, int) else None,
        "name": str(name or "")[:80],
        "section": section,
        "verdict": res["verdict"],
        "flags": [x["code"] for x in res["flags"] if x["severity"] == ("block" if res["verdict"] == "block" else "warn")][:4],
        "reason": res["reason"][:200],
        "paper_profit_g": res.get("paper_net_total_g"),
        "net_profit_g": res.get("net_total_g"),
    }
    e.update({k: v for k, v in extra.items() if v is not None})
    return e


def shield_overnight(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> tuple[list, list]:
    """Overnight candidates: the fetch screener already trap-checks them (oc["trap_checked"]); older snapshots are
    checked here in memory with the same engine (blocked ones move to the rejected list)."""
    oc = latest.get("overnight_candidates")
    if not isinstance(oc, dict):
        return [], []
    blocked, warned = [], []
    if oc.get("trap_checked"):
        for b in oc.get("trap_blocked") or []:
            if isinstance(b, dict):
                blocked.append({**b, "section": "overnight"})
        for c in oc.get("candidates") or []:
            t = (c or {}).get("trap") or {}
            if t.get("v") == "warn":
                warned.append({"item_id": c.get("item_id"), "name": c.get("item_name"), "section": "overnight", "verdict": "warn",
                               "flags": [x["code"] for x in t.get("flags") or [] if x.get("severity") == "warn"][:4],
                               "reason": t.get("reason"), "net_profit_g": c.get("est_net_profit_g")})
        return blocked, warned
    kept = []
    stats = oc.setdefault("stats", {})
    reasons = stats.setdefault("rejection_reasons", {})
    rejected = oc.setdefault("rejected", [])
    for c in oc.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        f = index.facts(c.get("item_id")) or {}
        f.setdefault("spd", _num(c.get("sold_per_day")))
        if f.get("spd") is None:
            f["spd"] = _num(c.get("sold_per_day"))
        res = _overnight_eval(c, f, bankroll_g, paper=c.get("relist_target_copper"))
        if res["verdict"] == "block":
            code = next(x["code"] for x in res["flags"] if x["severity"] == "block")
            lbl = TRAP_LABEL.get(code, code)
            reasons[lbl] = reasons.get(lbl, 0) + 1
            rejected.insert(0, {"item_name": c.get("item_name"), "item_id": c.get("item_id"), "category": c.get("category"),
                                "flag": lbl, "reason": res["reason"]})
            blocked.append(_audit_entry(c.get("item_id"), c.get("item_name"), "overnight", res,
                                        paper_profit_g=c.get("est_net_profit_g")))
            continue
        _apply_kept_overnight(c, res)
        if res["verdict"] == "warn":
            warned.append(_audit_entry(c.get("item_id"), c.get("item_name"), "overnight", res))
        kept.append(c)
    oc["candidates"] = kept
    stats["rejected_count"] = sum(v for v in reasons.values() if isinstance(v, int))
    stats["candidates_returned"] = len(kept)
    stats["trap_blocked_count"] = len(blocked)
    oc["trap_checked"] = "offline"
    oc["trap_blocked"] = blocked[:40]
    return blocked, warned


def _overnight_eval(c: dict, f: dict, bankroll_g: float, paper=None) -> dict:
    """evaluate_flip + the screener minimums for one overnight candidate (paper target -> realistic)."""
    if f.get("spd") is None:
        f["spd"] = _num(c.get("sold_per_day"))
    paper = paper if paper is not None else (c.get("paper_target_copper") or c.get("relist_target_copper"))
    res = evaluate_flip(f, c.get("buy_max_copper"), paper, c.get("suggested_qty") or 1, section="overnight",
                        duration=c.get("relist_duration") or "8h", bankroll_g=bankroll_g,
                        budget_copper=bankroll_g * PER_ITEM_BUDGET_PCT * 10000)
    return apply_screen_minimums(f, res, paper)


def recheck_overnight(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> list[tuple[dict, dict]]:
    """Re-run the current engine on the stored (already trap-checked) overnight picks from their paper targets and
    the persisted books, without modifying them: [(candidate, evaluation)] for the offline CLI. A pick whose
    realistic net misses the fetch screener's minimums (1s/u, 8% ROI, 0.50g total) is a thin_margin block, or a
    thin_margin warning for a deep liquid commodity (apply_screen_minimums), exactly as the fetch step decides."""
    out = []
    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        if not isinstance(c, dict):
            continue
        res = _overnight_eval(c, index.facts(c.get("item_id")) or {}, bankroll_g)
        stored = int(_num(c.get("relist_target_copper")) or 0)
        if res["verdict"] != "block" and 0 < stored < res["realistic_target"]:
            # the fetch-time realistic target saw the full live book (offline facts may know less): it stays an
            # upper bound, so the re-run net / screener minimums are those of the target the pick will be posted at
            res = _overnight_eval(c, index.facts(c.get("item_id")) or {}, bankroll_g, paper=stored)
        out.append((c, res))
    return out


def overnight_sizing(c: dict, f: dict | None, bankroll_g: float = BANKROLL_G) -> dict | None:
    """position_size for an overnight candidate: depth at the buy price, 25% of a day's sales, per-item cap; never
    above the screener's suggested_qty at the default bankroll."""
    f = f or {}
    buy = c.get("buy_max_copper") or (_num(c.get("buy_max_g")) or 0) * 10000
    depth = depth_units(f, buy)
    sq = int(_num(c.get("suggested_qty")) or 0) or None
    spd = _num(f.get("spd")) if f.get("spd") is not None else _num(c.get("sold_per_day"))
    sz = position_size(buy, depth if depth is not None else sq, spd, "overnight", bankroll_g)
    if sz and sq and sz["qty"] > sq:
        sz = position_size(buy, depth if depth is not None else sq, spd, "overnight", bankroll_g, qty_cap=sq)
    return sz


def _apply_kept_overnight(c: dict, res: dict) -> None:
    """Realistic target / deposit-adjusted net on a kept overnight candidate (paper numbers kept alongside)."""
    c["trap"] = compact(res)
    qty = int(_num(c.get("suggested_qty")) or 1)
    paper = int(_num(c.get("paper_target_copper")) or _num(c.get("relist_target_copper")) or 0)
    if 0 < res["realistic_target"] < paper and res["realistic_target"] != c.get("relist_target_copper"):
        c["paper_target_copper"] = paper
        c["relist_target_copper"] = res["realistic_target"]
        c["relist_target_g"] = round(res["realistic_target"] / 10000.0, 2)
    c.setdefault("paper_net_profit_g", c.get("est_net_profit_g"))
    c["est_net_profit_g"] = round(res["net_unit"] * qty / 10000.0, 2)
    buy = _num(c.get("buy_max_copper")) or 0
    if buy > 0:
        c["est_net_roi_pct"] = round(res["net_unit"] / buy * 100.0, 1)
    if res["verdict"] == "warn" and c.get("confidence") == "high":
        c["confidence"] = "medium"


def shield_deals(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> tuple[list, list]:
    deals = latest.get("deals")
    if not isinstance(deals, list):
        return [], []
    if latest.get("deals_trap_checked"):
        removed = latest.get("deals_removed") or []
        warned = [{"item_id": d.get("item_id"), "name": d.get("name"), "section": "deals", "verdict": "warn",
                   "flags": d["trap"].get("codes", [])[:4], "reason": d["trap"].get("reason")}
                  for d in deals if isinstance(d, dict) and (d.get("trap") or {}).get("v") == "warn"]
        return [dict(r, section="deals") for r in removed if isinstance(r, dict)], warned
    kept, blocked, warned = [], [], []
    for d in deals:
        if not isinstance(d, dict):
            continue
        f = index.facts(d.get("item_id")) or {"live": False if index.live_known else None}
        if f.get("spd") is None:
            f["spd"] = _num(d.get("sold_per_day"))
        if not f.get("quality"):
            f["quality"] = str(d.get("quality") or "").upper()
        if f.get("is_commodity") is None and (d.get("quantity") or 0) == 1 and str(d.get("quality") or "").upper() in GEAR_QUALITIES:
            f["is_commodity"] = False
        res = evaluate_deal(d, f, live_known=index.live_known, bankroll_g=bankroll_g)
        d["trap"] = compact(res)
        if res["verdict"] == "block":
            blocked.append(_audit_entry(d.get("item_id"), d.get("name"), "deals", res,
                                        paper_profit_g=round((_num(d.get("sellable_profit")) or 0) / 10000.0, 2),
                                        unit_g=round((_num(d.get("unit_buyout")) or 0) / 10000.0, 4),
                                        live_min_g=round(res["live_min"] / 10000.0, 4) if res.get("live_min") else None))
            continue
        if res["verdict"] == "warn":
            warned.append(_audit_entry(d.get("item_id"), d.get("name"), "deals", res))
        kept.append(d)
    latest["deals"] = kept
    latest["deals_removed"] = blocked
    latest["deals_trap_checked"] = True
    return blocked, warned


def craft_candidates(latest: dict) -> list[tuple[str, dict]]:
    """Player-profession rows the highlights could pick: profitable, complete, output selling >= 1/day (the
    CRAFT_CHECK_PER_PROF best by paper profit per profession)."""
    out = []
    for key in PLAYER_SKILLS:
        rows = [r for r in (latest.get("crafting") or {}).get(key) or []
                if isinstance(r, dict) and (_num(r.get("profit")) or 0) > 0 and (_num(r.get("cost")) or 0) > 0
                and (_num(r.get("sold_per_day")) or 0) >= 1.0]
        rows.sort(key=lambda r: -(_num(r.get("profit")) or 0))
        out.extend((key, r) for r in rows[:CRAFT_CHECK_PER_PROF])
    return out


def shield_crafting(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> tuple[list, list]:
    blocked, warned = [], []
    for key, r in craft_candidates(latest):
        if not isinstance(r.get("trap"), dict):
            res = evaluate_craft(r, index.facts, prof_key=key, bankroll_g=bankroll_g)
            # slim record (~150 rows live in latest.json): verdict, codes, reason, effective numbers
            r["trap"] = {"v": res["verdict"], "codes": sorted({x["code"] for x in res["flags"]}),
                         "blk": [x["code"] for x in res["flags"] if x["severity"] == "block"][:3],
                         "reason": res["reason"][:160], "net_g": res["net_total_g"], "penalty": res["conf_penalty"],
                         "effective_cost": res["effective_cost"], "realistic_value": res["realistic_value"]}
        t = r["trap"]
        item = r.get("item") or {}
        name = r.get("recipe_name") or item.get("name")
        blk = t.get("blk") if isinstance(t.get("blk"), list) else [x["code"] for x in t.get("flags") or [] if x.get("severity") == "block"]
        entry = {"item_id": item.get("item_id"), "name": name, "section": "crafting", "verdict": t["v"],
                 "flags": (blk if t["v"] == "block" else [c for c in t.get("codes") or [] if c not in blk])[:4],
                 "reason": t.get("reason"), "paper_profit_g": round((_num(r.get("profit")) or 0) / 10000.0, 2),
                 "net_profit_g": t.get("net_g"), "prof": key}
        if t["v"] == "block":
            blocked.append(entry)
        elif t["v"] == "warn":
            warned.append(entry)
    return blocked, warned


def cap_quant_targets(tg: dict, realistic) -> bool:
    """Cap a quant record's sell target at the trap-checked realistic price (paper sell kept as "paper_sell") and
    re-derive buy_cap / buy / net / roi with quant_engine's formulas, so every flip target the page or the Gemini
    prompt shows is the realistic one. Idempotent; returns whether the target was capped."""
    rt = int(_num(realistic) or 0)
    sell = tg.get("paper_sell") if isinstance(tg.get("paper_sell"), int) else tg.get("sell")
    if not (isinstance(sell, int) and isinstance(tg.get("buy"), int)) or rt <= 0 or rt >= sell:
        return False
    tg["paper_sell"] = sell
    tg["sell"] = rt
    buy_cap = math.floor(rt * AH_KEEP / (1.0 + QUANT_TARGET_NET_ROI))
    old_buy = int(tg.get("paper_buy") if isinstance(tg.get("paper_buy"), int) else tg["buy"])
    tg["paper_buy"] = old_buy
    tg["buy"] = min(old_buy, buy_cap)
    tg["buy_cap"] = int(buy_cap)
    tg["net"] = int(round(rt * AH_KEEP)) - tg["buy"]
    tg["roi_pct"] = round(tg["net"] / tg["buy"] * 100.0, 1) if tg["buy"] else None
    if isinstance(tg.get("buy_now"), bool):
        tg["buy_now"] = tg["buy_now"] and old_buy <= buy_cap
    return True


def shield_quant(latest: dict, index: MarketIndex, verdicts: dict[int, dict], bankroll_g: float = BANKROLL_G) -> tuple[list, list]:
    """Attach trap verdicts to quant records (section verdict when the item was checked there, else the quant
    buy/sell targets) and the confidence penalty for soft warnings."""
    items = ((latest.get("quant") or {}).get("items")) or {}
    blocked, warned = [], []
    for k, rec in items.items():
        if not isinstance(rec, dict) or not str(k).isdigit():
            continue
        iid = int(k)
        t = verdicts.get(iid)
        if t is None:
            tg = rec.get("targets") or {}
            if not (isinstance(tg.get("buy"), int) and isinstance(tg.get("sell"), int)) or rec.get("strategy") not in ("Flips", "Overnight"):
                continue
            f = index.facts(iid)
            if not f:
                continue
            paper_sell = tg.get("paper_sell") if isinstance(tg.get("paper_sell"), int) else tg["sell"]
            buy0 = tg["paper_buy"] if isinstance(tg.get("paper_buy"), int) else tg["buy"]
            res = evaluate_flip(f, buy0, paper_sell, 1, section="flips", bankroll_g=bankroll_g)
            t = compact(res)
            entry = _audit_entry(iid, rec.get("name"), "flips", res)
            if res["verdict"] == "block":
                blocked.append(entry)
            else:
                cap_quant_targets(tg, res["realistic_target"])
                if res["verdict"] == "warn":
                    warned.append(entry)
        rec["trap"] = {"v": t["v"]} if t["v"] == "ok" else {
            "v": t["v"], "codes": t.get("codes", [])[:4], "reason": str(t.get("reason") or "")[:110],
            "penalty": QUANT_BLOCK_PENALTY if t["v"] == "block" else int(t.get("penalty") or 0)}
        if t["v"] != "block" and isinstance(t.get("realistic_target"), int):
            rec["trap"]["rt"] = t["realistic_target"]  # the realistic sell price Gemini flip targets are capped at
    try:
        import quant_engine  # lazy (quant_engine -> bnet_ah -> trap_filters)
        stats = (latest.get("quant") or {}).get("strategies")
        for rec in items.values():
            if isinstance(rec, dict) and rec.get("trap") and "obs" in rec:
                rec["conf"], rec["conf_band"], _p = quant_engine.confidence_from_record(rec, stats)
    except Exception:  # noqa: BLE001
        pass
    return blocked, warned


def encode_book(book: list) -> str:
    """[[3000, 20], [3300, 40]] -> "3000x20 3300x40" (one short line per item in the indent=1 latest.json)."""
    return " ".join(f"{int(p)}x{int(q)}" for p, q in book)


def decode_book(val) -> list[list[int]] | None:
    if isinstance(val, list):
        return [[int(p), int(q)] for p, q in val] or None
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return [[int(a), int(b)] for a, b in (tok.split("x", 1) for tok in val.split())] or None
    except ValueError:
        return None


def collect_books(latest: dict, agg: dict | None, extra_ids=()) -> dict[str, list]:
    """Compact ladders for the items later steps re-check offline (candidates, deals, craft reagents/outputs)."""
    if not agg:
        return {}
    ids: list[int] = []

    def add(i) -> None:
        if isinstance(i, int) and not isinstance(i, bool) and i not in ids:
            ids.append(i)

    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        add((c or {}).get("item_id"))
    for b in (latest.get("overnight_candidates") or {}).get("trap_blocked") or []:
        add((b or {}).get("item_id"))  # offline rechecks / thin-margin re-admission need the blocked books too
    for d in (latest.get("deals") or []) + (latest.get("deals_removed") or []):
        add((d or {}).get("item_id"))
    for _key, r in craft_candidates(latest):
        for g_ in r.get("reagents") or []:
            add((g_ or {}).get("item_id"))
    for i in extra_ids:
        add(i)
    out = {}
    for i in ids:
        row = agg.get(i) or {}
        bk = row.get("book")
        if isinstance(bk, list) and bk:
            out[str(i)] = encode_book(bk[:BOOK_PERSIST_LEVELS])
        if len(out) >= BOOK_PERSIST_MAX_ITEMS:
            break
    return out


def _is_screen_min_block(e: dict) -> bool:
    """A v1 overnight block that only missed the screener minimums on the realistic numbers (mislabeled
    inflated_anchor / deposit_bleed before v2): "Realistic target X (paper Y) leaves Z/u net (...) after cut + deposits"."""
    r = str(e.get("reason") or "")
    return "leaves" in r and "after cut + deposits" in r and not r.startswith(("Deposit bleed", "Thin margin"))


def _relabel_thin_margin(e: dict) -> None:
    r = str(e.get("reason") or "")
    e["flags"] = ["thin_margin"]
    e["reason"] = ("Thin margin: " + r[:1].lower() + r[1:] + " — below the screener minimum (1s/u, 8% ROI, 0.50g total)")[:200]


def overnight_allocation(oc: dict | None, bankroll_g: float = BANKROLL_G) -> float:
    """The overnight allocation in gold (the screener's stats value, default 60% of the bankroll), never above the
    bankroll itself."""
    oc = oc if isinstance(oc, dict) else {}
    bank = _pos(oc.get("bankroll_g")) or _pos(bankroll_g) or BANKROLL_G
    alloc = _pos((oc.get("stats") or {}).get("overnight_allocation_g")) or bank * 0.60
    return min(alloc, bank)


def pick_spend_g(c: dict) -> float | None:
    """Max spend of one overnight pick in gold after sizing (max_budget_g, else buy x qty; never above the
    bankroll-safe sizing max); None when sizing says skip (0 units) or nothing is known."""
    sz = c.get("sizing") if isinstance(c.get("sizing"), dict) else None
    if sz and isinstance(sz.get("qty"), int) and sz["qty"] <= 0:
        return None
    bud = _num(c.get("max_budget_g"))
    if bud is None and _num(c.get("buy_max_g")) is not None and _num(c.get("suggested_qty")) is not None:
        bud = round(c["buy_max_g"] * c["suggested_qty"], 2)
    if bud is not None and sz and _num(sz.get("max_g")) is not None:
        bud = min(bud, sz["max_g"])
    return bud if bud is not None and bud >= 0 else None


def allocate_overnight(picks: list, alloc_g: float) -> float:
    """fits_overnight_budget in list order against the allocation using the post-sizing budgets: gold freed by a
    shrunk pick lets the next qualifying picks in. Returns the allocated gold (<= alloc_g)."""
    used = 0.0
    for c in picks or []:
        if not isinstance(c, dict):
            continue
        bud = pick_spend_g(c)
        c["fits_overnight_budget"] = bud is not None and used + bud <= alloc_g + 1e-9
        if c["fits_overnight_budget"]:
            used = round(used + bud, 2)
    return used


def _reallocate(oc: dict, bankroll_g: float) -> None:
    """fits_overnight_budget in list order against the overnight allocation (bnet_ah's rule), re-run after the v2
    upgrade, after bankroll-safe sizing (size_picks) and after the pure-flip data gate."""
    allocate_overnight(oc.get("candidates") or [], overnight_allocation(oc, bankroll_g))


def _readmit_candidate(e: dict, f: dict, oc: dict, bankroll_g: float) -> tuple[dict, dict] | None:
    """Rebuild an overnight candidate from a v1 thin-margin block with the screener's own sizing rule (per-item
    cap, qty within 5% of min, 25% of a day's sales) and re-run it; (candidate, evaluation) or None."""
    buy = int(_pos(f.get("min_buyout")) or round((_num(e.get("buy_g")) or 0) * 10000))
    paper = int(round((_num(e.get("paper_target_g")) or 0) * 10000))
    if buy <= 0 or paper <= buy:
        return None
    # the fetch-time realistic target saw the full live book (p25 / market value); offline facts may know less,
    # so it stays an upper bound for the re-run
    rt_fetch = int(round((_num(e.get("realistic_target_g")) or 0) * 10000))
    target = min(paper, rt_fetch) if rt_fetch > buy else paper
    spd, tot, q5 = _num(f.get("spd")), int(_num(f.get("total_qty")) or 0), int(_num(f.get("qty5")) or 0)
    qty = min(int(bankroll_g * PER_ITEM_BUDGET_PCT * 10000 // buy), q5 if q5 > 0 else min(1, tot))
    if spd:
        qty = min(qty, int(math.floor(spd * SIZING_LIQ_DAYS["overnight"])))
    if qty < 1:
        return None
    c = {"item_id": e.get("item_id"), "item_name": e.get("name"), "category": f.get("category") or None,
         "is_commodity": f.get("is_commodity"), "buy_max_copper": buy, "relist_target_copper": target,
         "paper_target_copper": paper, "paper_net_profit_g": e.get("paper_profit_g"),
         "buy_max_g": round(buy / 10000.0, 2), "relist_target_g": round(target / 10000.0, 2), "suggested_qty": qty,
         "max_budget_g": round(qty * buy / 10000.0, 2), "est_net_profit_g": e.get("paper_profit_g"),
         "relist_duration": "8h", "best_sell_window_ct": oc.get("sell_window_ct"),
         "sold_per_day": round(spd, 1) if spd is not None else None, "total_qty": tot or None,
         "auction_count": int(_num(f.get("auctions")) or 0) or None, "confidence": "medium", "score": 0.0}
    res = _overnight_eval(c, f, bankroll_g, paper=target)
    if res["verdict"] != "warn" or not res.get("thin_margin"):
        return None
    _apply_kept_overnight(c, res)
    c["reason"] = (f"Re-admitted by Trap Shield v2: deep liquid commodity, thin realistic margin "
                   f"({c.get('est_net_roi_pct', 0):+.1f}% ROI) · target capped to realistic {c['relist_target_g']:.2f}g")
    c["readmitted"] = True
    return c, res


def upgrade_overnight_v2(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> dict:
    """In-memory v1 -> v2 upgrade of a fetch-checked overnight block (the build/analyze steps run it on snapshots
    written before v2; a v2 fetch decides all of this inside the screener):
      * stored picks are re-run from their paper targets with the current engine (cheap-cluster / post-crash
        anchors, BoE with unknown sold/day, thin_margin minimums); new hard blocks move to trap_blocked;
      * blocks that only missed the screener minimums are relabeled thin_margin (not inflated_anchor);
      * thin-margin deep liquid commodities are re-admitted as soft-warned picks at the realistic target.
    Returns {"moved": [names], "relabeled": n, "readmitted": [names]}."""
    oc = latest.get("overnight_candidates")
    out = {"moved": [], "relabeled": 0, "readmitted": []}
    if not isinstance(oc, dict) or not oc.get("trap_checked"):
        return out
    stats = oc.setdefault("stats", {})
    reasons = stats.setdefault("rejection_reasons", {})
    rejected = oc.setdefault("rejected", [])
    tb = [b for b in oc.get("trap_blocked") or [] if isinstance(b, dict)]
    kept = []
    for c, res in recheck_overnight(latest, index, bankroll_g):
        if res["verdict"] == "block":
            code = next(x["code"] for x in res["flags"] if x["severity"] == "block")
            lbl = TRAP_LABEL.get(code, code)
            reasons[lbl] = reasons.get(lbl, 0) + 1
            rejected.insert(0, {"item_name": c.get("item_name"), "item_id": c.get("item_id"), "category": c.get("category"),
                                "flag": lbl, "reason": res["reason"]})
            tb.insert(0, _audit_entry(c.get("item_id"), c.get("item_name"), "overnight", res,
                                      paper_profit_g=c.get("paper_net_profit_g") or c.get("est_net_profit_g"),
                                      buy_g=c.get("buy_max_g"), realistic_target_g=round(res["realistic_target"] / 10000.0, 2),
                                      paper_target_g=round((c.get("paper_target_copper") or c.get("relist_target_copper") or 0) / 10000.0, 2)))
            out["moved"].append(c.get("item_name"))
            continue
        _apply_kept_overnight(c, res)
        kept.append(c)
    relabeled_names = set()
    for e in tb:
        if _is_screen_min_block(e):
            # the funnel count moves with the label (the stored "rejected" list is truncated, so count per entry)
            code = (e.get("flags") or [None])[0]
            old = TRAP_LABEL.get(code, code)
            if isinstance(reasons.get(old), int) and reasons[old] > 0:
                reasons[old] -= 1
                if not reasons[old]:
                    reasons.pop(old)
            reasons["thin margin"] = reasons.get("thin margin", 0) + 1
            _relabel_thin_margin(e)
            relabeled_names.add(_norm(e.get("name")))
            out["relabeled"] += 1
    for r in rejected:
        if isinstance(r, dict) and _norm(r.get("item_name")) in relabeled_names and r.get("flag") != "thin margin":
            r["flag"] = "thin margin"
            r["reason"] = next((e["reason"] for e in tb if _norm(e.get("name")) == _norm(r.get("item_name"))), r.get("reason"))
    kept_ids = {c.get("item_id") for c in kept}
    still = []
    for e in tb:
        if e.get("flags") == ["thin_margin"] and e.get("item_id") not in kept_ids:
            f = index.facts(e.get("item_id"))
            got = _readmit_candidate(e, f, oc, bankroll_g) if f else None
            if got:
                kept.append(got[0])
                kept_ids.add(e.get("item_id"))
                out["readmitted"].append(e.get("name"))
                rejected[:] = [r for r in rejected if not (isinstance(r, dict) and _norm(r.get("item_name")) == _norm(e.get("name")))]
                if isinstance(reasons.get("thin margin"), int) and reasons["thin margin"] > 0:
                    reasons["thin margin"] -= 1
                    if not reasons["thin margin"]:
                        reasons.pop("thin margin")
                continue
        still.append(e)
    oc["candidates"] = kept
    oc["trap_blocked"] = sorted(still, key=lambda b: -(b.get("paper_profit_g") or 0))[:40]
    stats["rejection_reasons"] = dict(sorted(reasons.items(), key=lambda x: -x[1]))
    stats["rejected_count"] = sum(v for v in reasons.values() if isinstance(v, int))
    stats["candidates_returned"] = len(kept)
    stats["trap_blocked_count"] = len(still)
    _reallocate(oc, bankroll_g)
    oc["trap_version"] = TRAP_VERSION
    return out


def size_picks(latest: dict, index: MarketIndex, bankroll_g: float = BANKROLL_G) -> None:
    """Store bankroll-safe "sizing" (position_size) on every surviving pick: overnight candidates (shrinking
    suggested_qty / max spend / net when the book or liquidity allows fewer units), live deals (whole lots) and the
    non-blocked quant flip records (Gemini flips are sized from these by filter_analysis)."""
    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        if not isinstance(c, dict):
            continue
        sz = overnight_sizing(c, index.facts(c.get("item_id")), bankroll_g)
        if not sz:
            continue
        c["sizing"] = sz
        sq = int(_num(c.get("suggested_qty")) or 0)
        if 0 < sz["qty"] < sq:
            per = (_num(c.get("est_net_profit_g")) or 0) / sq
            c["suggested_qty"] = sz["qty"]
            c["max_budget_g"] = sz["max_g"]
            c["est_net_profit_g"] = round(per * sz["qty"], 2)
    for d in latest.get("deals") or []:
        if not isinstance(d, dict) or (d.get("trap") or {}).get("v") == "block":
            continue
        unit = _pos(d.get("unit_buyout")) or ((_pos(d.get("buyout")) or 0) / max(1, int(_num(d.get("quantity")) or 1)))
        f = index.facts(d.get("item_id")) or {}
        spd = _num(f.get("spd")) if f.get("spd") is not None else _num(d.get("sold_per_day"))
        sz = position_size(unit, None, spd, "deals", bankroll_g, lot=int(_num(d.get("quantity")) or 1))
        if sz:
            d["sizing"] = sz
    for k, rec in (((latest.get("quant") or {}).get("items")) or {}).items():
        tg = (rec or {}).get("targets") if isinstance(rec, dict) else None
        if not isinstance(tg, dict) or not isinstance(tg.get("buy"), int) or rec.get("strategy") not in ("Flips", "Overnight") \
                or (rec.get("trap") or {}).get("v") in (None, "block") or not str(k).isdigit():
            continue
        f = index.facts(int(k)) or {}
        sz = position_size(tg["buy"], depth_units(f, tg["buy"]), f.get("spd"), "flips", bankroll_g)
        if sz:
            rec["sizing"] = sz


def build_trap_shield(latest: dict, history: dict | None = None, agg: dict | None = None, catalog: dict | None = None,
                      now: datetime | None = None, bankroll_g: float = BANKROLL_G, include_quant: bool = True,
                      upgrade: bool = False) -> dict:
    """Run every section integration on `latest` (mutating it) and store the audit block latest["trap_shield"].
    upgrade=True (ensure_trap_shield on a v1 fetch snapshot) first applies the v2 overnight rules in memory."""
    now = now or datetime.now(timezone.utc)
    prev_mode = (latest.get("trap_shield") or {}).get("mode") if isinstance(latest.get("trap_shield"), dict) else None
    index = MarketIndex(latest, history=history, agg=agg, catalog=catalog)
    upg = upgrade_overnight_v2(latest, index, bankroll_g) if upgrade else None
    ob, ow = shield_overnight(latest, index, bankroll_g)
    db, dw = shield_deals(latest, index, bankroll_g)
    cb, cw = shield_crafting(latest, index, bankroll_g)
    verdicts: dict[int, dict] = {}
    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance((c or {}).get("trap"), dict) and isinstance(c.get("item_id"), int):
            verdicts[c["item_id"]] = c["trap"]
    for b in ob:
        if isinstance(b.get("item_id"), int):
            verdicts[b["item_id"]] = {"v": "block", "codes": b.get("flags") or [], "reason": b.get("reason"), "penalty": 0}
    qb, qw = shield_quant(latest, index, verdicts, bankroll_g) if include_quant else ([], [])
    size_picks(latest, index, bankroll_g)
    if isinstance(latest.get("overnight_candidates"), dict):
        # sizing can shrink max_budget_g: re-fit the allocation so freed gold goes to the next qualifying picks
        _reallocate(latest["overnight_candidates"], bankroll_g)
    blocked = ob + db + cb + sorted(qb, key=lambda e: -(e.get("paper_profit_g") or 0))[:25]
    warned = ow + dw + cw + qw
    counts: dict[str, int] = {}
    for e in blocked:
        for code in dict.fromkeys(e.get("flags") or []):  # one count per item (the audit chips count the same way)
            counts[code] = counts.get(code, 0) + 1
    checked = (
        len((latest.get("overnight_candidates") or {}).get("candidates") or []) + len(ob)
        + len(latest.get("deals") or []) + len(db) + len(craft_candidates(latest))
        + sum(1 for r in (((latest.get("quant") or {}).get("items")) or {}).values() if isinstance(r, dict) and r.get("trap"))
    )
    shield = {
        "version": TRAP_VERSION,
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
        "mode": "fetch" if agg else (f"{prev_mode} + v2 upgrade" if upgrade and prev_mode else "offline"),
        "bankroll_g": bankroll_g,
        "checked_count": checked,
        "blocked_count": len(blocked),
        "warned_count": len(warned),
        "counts_by_flag": dict(sorted(counts.items(), key=lambda x: (-x[1], x[0]))),
        "counts_by_section": {s: sum(1 for e in blocked if e["section"] == s) for s in ("overnight", "deals", "crafting", "flips")},
        "blocked": blocked[:200],  # every blocked row is auditable on the page (reason filter chips)
        "warned": [{k: w.get(k) for k in ("item_id", "name", "section", "flags")} for w in warned[:60]],
        "concentration": concentration(latest, index),
    }
    if upg is not None:
        shield["upgrade"] = upg
    books = collect_books(latest, agg)
    if books:
        shield["books"] = books
    elif (latest.get("trap_shield") or {}).get("books"):
        shield["books"] = latest["trap_shield"]["books"]
    latest["trap_shield"] = shield
    return shield


LONG_TREND_CODE = "structural_downtrend"


def long_trend_flag(s: dict | None) -> tuple[str, str] | None:
    """(severity, detail) of the structural_downtrend check for one item's long-run stats (scripts/fah_trends.py),
    or None. Thresholds live in fah_trends.trend_flag: "structural_downtrend" blocks, "downtrend" warns."""
    if not isinstance(s, dict) or s.get("flag") not in ("structural_downtrend", "downtrend"):
        return None

    def p(v):
        return f"{v:+.0f}%" if isinstance(v, (int, float)) else "n/a"
    facts = f"30d {p(s.get('c30'))}, all {p(s.get('call'))} ({s.get('days')}d)"
    if s["flag"] == "structural_downtrend":
        return "block", f"Structural downtrend, not a dip: {facts}"
    return "warn", f"Long-run downtrend: {facts}"


def _add_warn(t: dict, detail: str) -> bool:
    """Add a structural_downtrend soft warning to a compact trap record (idempotent)."""
    if not isinstance(t, dict) or t.get("v") == "block" or LONG_TREND_CODE in (t.get("codes") or []):
        return False
    t["codes"] = sorted(set(t.get("codes") or []) | {LONG_TREND_CODE})
    if isinstance(t.get("flags"), list):
        t["flags"] = (t["flags"] + [{"code": LONG_TREND_CODE, "severity": "warn", "detail": detail}])[:4]
    t["reason"] = detail if t.get("v") == "ok" else f"{t.get('reason') or ''}; {detail}"[:200]
    t["v"] = "warn"
    t["penalty"] = min(CONF_PENALTY_MAX, int(_num(t.get("penalty")) or 0) + CONF_PENALTY_PER_WARN)
    return True


def apply_long_trends(latest: dict, trends: dict | None) -> dict:
    """Trap Shield pass for the long Forever AH history (after build_trap_shield / ensure_trap_shield, in memory,
    idempotent). A structural downtrend is a hard block -- overnight candidates move to the rejected traps, live
    deals leave the list, Flips/Overnight quant records get a block verdict -- and every block is added to
    trap_shield["blocked"] (reason chip "structural downtrend"), so the Gemini brief filter, the pure-flip gate
    and the drawer see it like any other block. A weaker long-run downtrend adds a soft warning (-8 confidence)."""
    ts = latest.get("trap_shield") if isinstance(latest, dict) else None
    if not trends or not isinstance(ts, dict):
        return {}
    blocked = ts.setdefault("blocked", [])
    have = {(e.get("item_id"), e.get("section")) for e in blocked if isinstance(e, dict) and LONG_TREND_CODE in (e.get("flags") or [])}
    added, warned = [], 0

    def block_entry(iid, name, section, detail, **extra) -> None:
        if (iid, section) in have:
            return
        have.add((iid, section))
        if section == "flips" and isinstance(iid, int):
            # a quant record already blocked elsewhere keeps its one audit row: the code joins that row's flags
            for e in blocked:
                if isinstance(e, dict) and e.get("item_id") == iid:
                    if LONG_TREND_CODE not in (e.get("flags") or []):
                        e["flags"] = (list(e.get("flags") or []) + [LONG_TREND_CODE])[:5]
                    return
        e = {"item_id": iid if isinstance(iid, int) else None, "name": str(name or "")[:80], "section": section,
             "verdict": "block", "flags": [LONG_TREND_CODE], "reason": detail[:200]}
        e.update({k: v for k, v in extra.items() if v is not None})
        blocked.append(e)
        added.append(e)

    oc = latest.get("overnight_candidates")
    if isinstance(oc, dict):
        kept = []
        stats = oc.setdefault("stats", {})
        reasons = stats.setdefault("rejection_reasons", {})
        for c in oc.get("candidates") or []:
            fl = long_trend_flag(trends.get(str((c or {}).get("item_id")))) if isinstance(c, dict) else None
            if fl and fl[0] == "block":
                lbl = TRAP_LABEL[LONG_TREND_CODE]
                reasons[lbl] = reasons.get(lbl, 0) + 1
                oc.setdefault("rejected", []).insert(0, {"item_name": c.get("item_name"), "item_id": c.get("item_id"),
                                                         "category": c.get("category"), "flag": lbl, "reason": fl[1]})
                entry = {"item_id": c.get("item_id"), "name": c.get("item_name"), "verdict": "block", "flags": [LONG_TREND_CODE],
                         "reason": fl[1], "paper_profit_g": c.get("est_net_profit_g"), "section": "overnight"}
                oc.setdefault("trap_blocked", []).insert(0, entry)
                block_entry(c.get("item_id"), c.get("item_name"), "overnight", fl[1], paper_profit_g=c.get("est_net_profit_g"))
                continue
            if fl and _add_warn(c.setdefault("trap", {"v": "ok", "codes": [], "flags": [], "penalty": 0}), fl[1]):
                warned += 1
            kept.append(c)
        if len(kept) != len(oc.get("candidates") or []):
            oc["candidates"] = kept
            stats["candidates_returned"] = len(kept)
            stats["rejected_count"] = sum(v for v in reasons.values() if isinstance(v, int))
    if isinstance(latest.get("deals"), list):
        kept = []
        for d in latest["deals"]:
            fl = long_trend_flag(trends.get(str((d or {}).get("item_id")))) if isinstance(d, dict) else None
            if fl and fl[0] == "block":
                block_entry(d.get("item_id"), d.get("name"), "deals", fl[1],
                            paper_profit_g=round((_num(d.get("sellable_profit")) or 0) / 10000.0, 2))
                continue
            if fl and isinstance(d.get("trap"), dict) and _add_warn(d["trap"], fl[1]):
                warned += 1
            kept.append(d)
        latest["deals"] = kept
    for k, rec in (((latest.get("quant") or {}).get("items")) or {}).items():
        if not isinstance(rec, dict) or not str(k).isdigit() or rec.get("strategy") not in ("Flips", "Overnight"):
            continue
        fl = long_trend_flag(trends.get(str(k)))
        if not fl:
            continue
        t = rec.get("trap") if isinstance(rec.get("trap"), dict) else {"v": "ok"}
        if fl[0] == "block":
            if t.get("v") != "block" or LONG_TREND_CODE not in (t.get("codes") or []):
                rec["trap"] = {"v": "block", "codes": sorted(set(t.get("codes") or []) | {LONG_TREND_CODE})[:4],
                               "reason": fl[1][:110], "penalty": QUANT_BLOCK_PENALTY}
                rec.pop("sizing", None)
            block_entry(int(k), rec.get("name"), "flips", fl[1])
        elif _add_warn(t, fl[1]):
            t.pop("flags", None)
            rec["trap"] = t
            warned += 1
    if added or warned:
        counts = {}
        for e in blocked:
            for code in dict.fromkeys(e.get("flags") or []):
                counts[code] = counts.get(code, 0) + 1
        ts["counts_by_flag"] = dict(sorted(counts.items(), key=lambda x: (-x[1], x[0])))
        ts["blocked_count"] = int(ts.get("blocked_count") or 0) + len(added)
        ts["warned_count"] = int(ts.get("warned_count") or 0) + warned
        cbs = ts.setdefault("counts_by_section", {})
        for e in added:
            cbs[e["section"]] = cbs.get(e["section"], 0) + 1
        ts["long_trend"] = {"blocked": sum(1 for e in blocked if LONG_TREND_CODE in (e.get("flags") or [])),
                            "warned": int((ts.get("long_trend") or {}).get("warned") or 0) + warned}
    if added or warned:
        try:
            import quant_engine  # lazy (quant_engine -> bnet_ah -> trap_filters)
            stats = (latest.get("quant") or {}).get("strategies")
            for rec in (((latest.get("quant") or {}).get("items")) or {}).values():
                if isinstance(rec, dict) and rec.get("trap") and "obs" in rec:
                    rec["conf"], rec["conf_band"], _p = quant_engine.confidence_from_record(rec, stats)
        except Exception:  # noqa: BLE001
            pass
    return {"blocked": len(added), "warned": warned}


def ensure_trap_shield(latest: dict, history: dict | None = None, catalog: dict | None = None) -> dict:
    """latest["trap_shield"] as written by the fetch step, else computed in memory (older snapshots)."""
    ts = latest.get("trap_shield")
    if isinstance(ts, dict) and ts.get("version") == TRAP_VERSION and isinstance(ts.get("blocked"), list):
        return ts
    upgrade = isinstance(ts, dict) and isinstance(ts.get("version"), int) and ts["version"] < TRAP_VERSION \
        and bool((latest.get("overnight_candidates") or {}).get("trap_checked"))
    if history is None:
        try:
            import bnet_ah
            history = bnet_ah.load_full_ah_history()
        except Exception:  # noqa: BLE001
            history = {}
    if catalog is None:
        try:
            catalog = json.loads((DATA_DIR / "item_catalog.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            catalog = {}
    return build_trap_shield(latest, history=history, catalog=catalog, upgrade=upgrade)


# --------------------------------------------------------------------------- lookups for renderers / Gemini


def verdict_index(latest: dict) -> dict:
    """{"id": {item_id: compact}, "name": {norm_name: compact}} across sections (most severe verdict wins)."""
    rank = {"block": 2, "warn": 1, "ok": 0}
    by_id: dict[int, dict] = {}
    by_name: dict[str, dict] = {}

    def put(iid, name, t: dict | None) -> None:
        if not isinstance(t, dict) or t.get("v") not in rank:
            return
        if isinstance(iid, int) and (iid not in by_id or rank[t["v"]] > rank[by_id[iid]["v"]]):
            by_id[iid] = t
        n = _norm(name)
        if n and (n not in by_name or rank[t["v"]] > rank[by_name[n]["v"]]):
            by_name[n] = t

    ts = latest.get("trap_shield") or {}
    for e in ts.get("blocked") or []:
        put(e.get("item_id"), e.get("name"), {"v": "block", "codes": e.get("flags") or [], "reason": e.get("reason"),
                                              "section": e.get("section")})
    for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
        put((c or {}).get("item_id"), (c or {}).get("item_name"), (c or {}).get("trap"))
    for d in latest.get("deals") or []:
        put((d or {}).get("item_id"), (d or {}).get("name"), (d or {}).get("trap"))
    for _k, r in craft_candidates(latest):
        put((r.get("item") or {}).get("item_id"), r.get("recipe_name"), r.get("trap"))
    for k, rec in (((latest.get("quant") or {}).get("items")) or {}).items():
        if isinstance(rec, dict) and str(k).isdigit():
            put(int(k), rec.get("name"), rec.get("trap"))
    return {"id": by_id, "name": by_name}


def lookup(vi: dict, item_id=None, name=None) -> dict | None:
    if isinstance(item_id, int) and item_id in vi["id"]:
        return vi["id"][item_id]
    n = _norm(name)
    return vi["name"].get(n) if n else None


def gemini_blocklist(latest: dict) -> list[dict]:
    """Hard-blocked items Gemini must never recommend (blocked anywhere, minus items still kept as overnight picks)."""
    kept_ids = {c.get("item_id") for c in (latest.get("overnight_candidates") or {}).get("candidates") or [] if isinstance(c, dict)}
    out, seen = [], set()
    for e in (latest.get("trap_shield") or {}).get("blocked") or []:
        if not isinstance(e, dict) or not e.get("name") or e.get("item_id") in kept_ids:
            continue
        key = e.get("item_id") or _norm(e["name"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def _match_blocked(text: str, by_name: dict[str, dict]) -> dict | None:
    n = _norm(text)
    if not n:
        return None
    if n in by_name:
        return by_name[n]
    best, best_len = None, 0
    for key, e in by_name.items():
        if len(key) >= 6 and re.search(r"(?<![a-z0-9'])" + re.escape(key) + r"(?![a-z0-9'])", n) and len(key) > best_len:
            best, best_len = e, len(key)
    return best


_GOLD_RE = re.compile(r"^\s*(?:~|≤|<=|<|under\b|below\b|max\b|up to\b)?\s*(?:([0-9][0-9,]*(?:\.[0-9]+)?|\.[0-9]+)\s*g\b)?"
                      r"\s*(?:([0-9]+)\s*s\b)?\s*(?:([0-9]+)\s*c\b)?", re.I)
_QTY_RE = re.compile(r"(\d[\d,]*)\s*(?:u\b|units?\b|x\b|×)", re.I)


def _parse_g(text) -> float | None:
    """'0.35g' / '1,204.5g (2x ...)' / '1g 20s' / '35s 7c' / '≤0.35g' -> gold float; None for free text that does not
    start with a gold amount."""
    if _num(text) is not None:
        return float(text)
    m = _GOLD_RE.match(str(text or ""))
    if not m or not any(m.groups()):
        return None
    gold, silver, copper = m.groups()
    return float((gold or "0").replace(",", "")) + int(silver or 0) / 100.0 + int(copper or 0) / 10000.0


def _quant_by_name(latest: dict) -> tuple[dict, dict]:
    items = ((latest.get("quant") or {}).get("items")) or {}
    by_id = {int(k): r for k, r in items.items() if isinstance(r, dict) and str(k).isdigit()}
    by_name = {}
    for k, r in by_id.items():
        n = _norm(r.get("name"))
        if n and n not in by_name:
            by_name[n] = (k, r)
    return by_id, by_name


def _flip_cap(buy_g: float | None, sell_g: float | None, rt_c) -> tuple[float, float | None, float | None] | None:
    """(capped sell g, net/u g, roi %) when the pitched sell is above the realistic price rt_c (copper), else None.
    net / roi are None when the pitched buy price is unknown (the target is still capped, the pick is not judged)."""
    rt = _pos(rt_c)
    if not rt or sell_g is None or sell_g * 10000 <= rt + 50:  # within the 0.01g display rounding: not inflated
        return None
    if not buy_g or buy_g <= 0:
        return round(rt / 10000.0, 2), None, None
    net = (rt * AH_KEEP - buy_g * 10000) / 10000.0
    return round(rt / 10000.0, 2), round(net, 4), round(net / buy_g * 100.0, 1)


def _gemini_sizing(buy_g: float | None, base: dict | None, section: str, qty_cap=None, exact_c=None) -> dict | None:
    """position_size at the pitched buy price from a stored pick sizing (its depth / liquidity / lot). exact_c: the
    screener's exact copper buy price, used when the pitched gold price is just its 0.01g rounding."""
    if not isinstance(base, dict) or not buy_g:
        return None
    liq_days = SIZING_LIQ_DAYS.get(section, 1.0)
    spd = (base["liq"] / liq_days) if isinstance(base.get("liq"), int) and liq_days else None
    cap = qty_cap if _num(qty_cap) is not None else base.get("cap")
    ex = _pos(exact_c)
    unit = ex if ex and abs(ex / 10000.0 - buy_g) <= 0.005 + 1e-9 else buy_g * 10000
    return position_size(unit, base.get("depth"), spd, section, base.get("bankroll_g") or BANKROLL_G,
                         qty_cap=cap, lot=base.get("lot"))


def filter_analysis(analysis: dict, latest: dict) -> dict:
    """Post-filter a Gemini brief: hard-blocked items can never stay in top_actions, flip_candidates or
    overnight_buy_before_bed (moved to rejected_traps / overnight_rejected_traps, listed in trap_filtered).
    Kept overnight picks get their relist target capped at the screener's realistic target; flip candidates and
    flip/overnight top actions get their target capped at the trap-checked realistic price (quant record "rt" /
    the overnight candidate) with margin and ROI recomputed (dropped as thin_margin when < 4% ROI remains), and
    every pick with a known item gets bankroll-safe "sizing". Idempotent."""
    if not isinstance(analysis, dict):
        return analysis
    blocked = gemini_blocklist(latest)
    by_id = {e["item_id"]: e for e in blocked if isinstance(e.get("item_id"), int)}
    by_name = {_norm(e["name"]): e for e in blocked}
    filtered: list[dict] = [x for x in analysis.get("trap_filtered") or [] if isinstance(x, dict)]
    seen = {(x.get("section"), _norm(x.get("item"))) for x in filtered}
    if not isinstance(analysis.get("rejected_traps"), list):
        analysis["rejected_traps"] = []
    rejected = analysis["rejected_traps"]
    on_rej = analysis.get("overnight_rejected_traps") if isinstance(analysis.get("overnight_rejected_traps"), list) else []

    def hit(iid, *texts) -> dict | None:
        if isinstance(iid, int) and iid in by_id:
            return by_id[iid]
        for t in texts:
            e = _match_blocked(t or "", by_name)
            if e:
                return e
        return None

    def note(section: str, item: str, e: dict, play: str) -> None:
        key = (section, _norm(item))
        if key in seen:
            return
        seen.add(key)
        filtered.append({"section": section, "item": item[:80], "reason": e.get("reason"), "flags": e.get("flags") or []})
        code = (e.get("flags") or ["crafting_mirage"])[0]
        if not any(_norm(r.get("item")) == _norm(item) for r in rejected if isinstance(r, dict)):
            rejected.append({"item": item[:100], "candidate_play": play[:180],
                             "rejection_reason": f"Trap Shield: {e.get('reason')}"[:260],
                             "risk_flag": GEMINI_RISK_FLAG.get(code, "capital_trap")})

    cands = {c.get("item_id"): c for c in (latest.get("overnight_candidates") or {}).get("candidates") or [] if isinstance(c, dict)}
    cand_names = {_norm(c.get("item_name")): c for c in cands.values()}
    q_by_id, q_by_name = _quant_by_name(latest)

    def realistic_for(iid, name) -> tuple[int | None, dict | None, str]:
        """(realistic sell copper, base sizing, sizing section) for a pitched item."""
        c = cands.get(iid) if isinstance(iid, int) else None
        c = c or cand_names.get(_norm(name))
        if c:
            return c.get("relist_target_copper"), c.get("sizing"), "overnight"
        rec = q_by_id.get(iid) if isinstance(iid, int) else None
        rec = rec or (q_by_name.get(_norm(name)) or (None, None))[1]
        if isinstance(rec, dict):
            t = rec.get("trap") if isinstance(rec.get("trap"), dict) else {}
            return t.get("rt"), rec.get("sizing"), "flips"
        return None, None, "flips"

    def thin(section: str, item: str, play: str, roi: float, rt_g: float) -> None:
        note(section, item, {"reason": f"Thin margin at the realistic target {rt_g:.2f}g ({roi:+.0f}% ROI after the 5% cut)",
                             "flags": ["thin_margin"]}, play)

    kept_actions = []
    for a in analysis.get("top_actions") or []:
        e = hit(a.get("item_id") if isinstance(a, dict) else None, (a or {}).get("item_name"), (a or {}).get("title")) if isinstance(a, dict) else None
        if e:
            note("top_actions", a.get("item_name") or a.get("title") or "", e, a.get("title") or "")
            continue
        if isinstance(a, dict) and str(a.get("category") or "").lower() in ("flip", "overnight"):
            rt, base, sec = realistic_for(a.get("item_id"), a.get("item_name"))
            buy = _parse_g(a.get("max_buy") if a.get("max_buy") is not None else a.get("buy_target"))
            sell_key = "target_sell" if a.get("target_sell") is not None else "sell_target"
            cap = _flip_cap(buy, _parse_g(a.get(sell_key)), rt)
            if cap:
                new_sell, net, roi = cap
                if net is not None and (net <= 0 or roi < THIN_MARGIN_MIN_ROI_PCT):
                    thin("top_actions", a.get("item_name") or a.get("title") or "", a.get("title") or "", roi, new_sell)
                    continue
                a.setdefault("paper_target_sell", a.get(sell_key))
                for k in ("target_sell", "sell_target"):
                    if a.get(k) is not None:
                        a[k] = f"{new_sell:.2f}g"
                m = _QTY_RE.search(str(a.get("batch_size") or a.get("expected_profit") or ""))
                q = int(m.group(1).replace(",", "")) if m else None
                a.setdefault("paper_expected_profit", a.get("expected_profit"))
                if net is None:  # buy price not parseable: the paper profit no longer holds, the realistic one is unknown
                    a["expected_profit"] = f"recheck at the realistic {new_sell:.2f}g target"
                else:
                    a["expected_profit"] = (f"{net * q:.2f}g net ({q}u, {roi:+.0f}% ROI at realistic {new_sell:.2f}g)" if q and sec == "overnight"
                                            else f"{net:.2f}g/u ({roi:+.0f}% ROI at realistic {new_sell:.2f}g)")
                a["trap_capped"] = True
            sz = _gemini_sizing(buy, base, sec)
            if sz:
                a["sizing"] = sz
        kept_actions.append(a)
    flips = []
    for x in analysis.get("flip_candidates") or []:
        e = hit(None, (x or {}).get("item")) if isinstance(x, dict) else None
        if e:
            note("flip_candidates", x.get("item") or "", e, f"Flip {x.get('buy_below')} → {x.get('target_sell')}")
            continue
        if isinstance(x, dict):
            rt, base, sec = realistic_for(x.get("item_id"), x.get("item"))
            buy = _parse_g(x.get("buy_below"))
            cap = _flip_cap(buy, _parse_g(x.get("target_sell")), rt)
            if cap:
                new_sell, net, roi = cap
                if net is not None and (net <= 0 or roi < THIN_MARGIN_MIN_ROI_PCT):
                    thin("flip_candidates", x.get("item") or "", f"Flip {x.get('buy_below')} → {x.get('target_sell')}", roi, new_sell)
                    continue
                x.setdefault("paper_target_sell", x.get("target_sell"))
                x.setdefault("paper_est_margin", x.get("est_margin"))
                x["target_sell"] = f"{new_sell:.2f}g"
                x["est_margin"] = f"{net:.2f}g/u ({roi:+.0f}%)" if net is not None else "recheck at the realistic target"
                x["trap_capped"] = True
            sz = _gemini_sizing(buy, base, sec)
            if sz:
                x["sizing"] = sz
        flips.append(x)
    picks = []
    for p in analysis.get("overnight_buy_before_bed") or []:
        if not isinstance(p, dict):
            continue
        e = hit(p.get("item_id"), p.get("item_name"))
        if e:
            note("overnight_buy_before_bed", p.get("item_name") or "", e, f"Overnight {p.get('buy_max_g')}g → {p.get('relist_target_g')}g")
            if not any(_norm(r.get("item_name")) == _norm(p.get("item_name")) for r in on_rej if isinstance(r, dict)):
                on_rej.insert(0, {"item_name": str(p.get("item_name"))[:80], "reason": f"Trap Shield: {e.get('reason')}"[:220]})
            continue
        c = cands.get(p.get("item_id")) or cand_names.get(_norm(p.get("item_name")))
        if ((c or {}).get("trap") or {}).get("v") == "warn" and p.get("confidence") == "high":
            p["confidence"] = "medium"
        rt = _num((c or {}).get("relist_target_g"))
        sell, buy, qty = _num(p.get("relist_target_g")), _num(p.get("buy_max_g")), _num(p.get("suggested_qty"))
        if rt and sell and sell > rt + 1e-9 and buy and qty:
            p["paper_relist_target_g"] = sell
            p["relist_target_g"] = rt
            p["est_net_profit_g"] = round((rt * AH_KEEP - buy) * qty, 2)
            p["trap_capped"] = True
            if p["est_net_profit_g"] <= 0:
                note("overnight_buy_before_bed", p.get("item_name") or "", {"reason": f"No margin at realistic target {rt:.2f}g", "flags": ["no_margin"]},
                     f"Overnight {buy}g → {sell}g")
                continue
        base = (c or {}).get("sizing")
        if not base:
            rec = q_by_id.get(p.get("item_id")) if isinstance(p.get("item_id"), int) else None
            base = (rec or {}).get("sizing")
        sz = _gemini_sizing(buy, base, "overnight", qty_cap=qty if qty and qty > 0 else None,
                            exact_c=(c or {}).get("buy_max_copper"))
        if sz and qty:
            p["sizing"] = sz
            if 0 < sz["qty"] < qty:
                per = (_num(p.get("est_net_profit_g")) or 0) / qty
                p["paper_suggested_qty"] = int(qty)
                p["suggested_qty"] = sz["qty"]
                p["max_budget_g"] = sz["max_g"]
                p["est_net_profit_g"] = round(per * sz["qty"], 2)
        picks.append(p)
    # Gemini overnight picks fit the overnight allocation against their post-sizing budgets, in list order
    allocate_overnight(picks, overnight_allocation(latest.get("overnight_candidates")))
    analysis["top_actions"] = kept_actions
    analysis["flip_candidates"] = flips
    analysis["overnight_buy_before_bed"] = picks
    analysis["overnight_rejected_traps"] = on_rej[:10]
    analysis["trap_filtered"] = filtered
    analysis["trap_concentration"] = [x for x in concentration(latest, None, analysis) if x["scope"] == "gemini"]
    if "traps_rejected" in analysis:
        analysis["traps_rejected"] = len(rejected)
    return analysis


def prompt_section(latest: dict, max_rows: int = 18) -> list[str]:
    """TRAP SHIELD block for the Gemini prompt: hard-blocked items (never recommend) + soft warnings."""
    blocked = gemini_blocklist(latest)
    ts = latest.get("trap_shield") or {}
    if not blocked and not ts.get("warned"):
        return []
    lines = [
        "\n## TRAP SHIELD (deterministic order-book audit; HARD-BLOCKED items must NEVER appear in top_actions, "
        "flip_candidates or overnight_buy_before_bed; mention them only in rejected_traps)",
        f"checked {ts.get('checked_count', 0)} · blocked {ts.get('blocked_count', len(blocked))} · flags {json.dumps(ts.get('counts_by_flag') or {}, separators=(',', ':'))}",
    ]
    for e in blocked[:max_rows]:
        lines.append(f"- BLOCKED [{e.get('section')}] {e.get('name')}: {e.get('reason')}")
    warns = [w for w in ts.get("warned") or [] if isinstance(w, dict) and w.get("name")][:8]
    if warns:
        lines.append("Soft warnings (lower confidence, smaller size): " + "; ".join(
            f"{w.get('name')} ({', '.join(w.get('flags') or [])})" for w in warns))
    return lines


# --------------------------------------------------------------------------- offline CLI


def main(argv: list[str]) -> int:
    import copy
    import time as _t
    latest = json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))
    try:
        analysis = json.loads((DATA_DIR / "gemini_analysis.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        analysis = {}
    try:
        import bnet_ah
        history = bnet_ah.load_full_ah_history()
    except Exception:  # noqa: BLE001
        history = {}
    try:
        catalog = json.loads((DATA_DIR / "item_catalog.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        catalog = {}
    stored_v = (latest.get("trap_shield") or {}).get("version") if isinstance(latest.get("trap_shield"), dict) else None
    original = copy.deepcopy(latest)
    t0 = _t.perf_counter()
    if "--recompute" in argv:
        latest.pop("trap_shield", None)
    ts = ensure_trap_shield(latest, history=history, catalog=catalog)
    dt = (_t.perf_counter() - t0) * 1000
    print(f"[trap] stored v{stored_v} -> v{ts.get('version')} mode={ts.get('mode')} checked={ts['checked_count']} "
          f"blocked={ts['blocked_count']} warned={ts['warned_count']} ({dt:.0f} ms) flags={ts['counts_by_flag']}")
    upg = ts.get("upgrade") or {}
    if upg:
        print(f"[trap] v2 upgrade: moved to blocked {upg.get('moved')}; relabeled thin_margin {upg.get('relabeled')}; "
              f"re-admitted {upg.get('readmitted')}")
    rechecked = recheck_overnight(original, MarketIndex(original, history=history, catalog=catalog))
    if rechecked:
        print("\nStored overnight picks re-checked with the current engine (paper target -> realistic, persisted books):")
        for c, res in rechecked:
            old = str(((c.get("trap") or {}).get("v")) or "?").upper()
            print(f"  {old:5}-> {res['verdict'].upper():5} {str(c.get('item_name'))[:30]:30} buy {g(c.get('buy_max_copper')):>7} "
                  f"paper {g(c.get('paper_target_copper') or c.get('relist_target_copper')):>7} stored {g(c.get('relist_target_copper')):>7} "
                  f"-> {g(res['realistic_target']):>7} ({res['realistic_src'] or '—'})  {res['reason']}")
    oc = latest.get("overnight_candidates") or {}
    print(f"\nOvernight picks after v2 ({len(oc.get('candidates') or [])}; bankroll {BANKROLL_G:g}g, per-item cap "
          f"{PER_ITEM_BUDGET_PCT * 100:g}%):")
    for c in oc.get("candidates") or []:
        t = c.get("trap") or {}
        print(f"  {str(t.get('v', '?')).upper():5} {str(c.get('item_name'))[:30]:30} buy {g(c.get('buy_max_copper')):>7} -> "
              f"{g(c.get('relist_target_copper')):>7} net {c.get('est_net_profit_g'):>6}g {'fits' if c.get('fits_overnight_budget') else 'over'} "
              f"| {sizing_text(c.get('sizing')) or '—'}  {t.get('reason', '')}")
    tm = [e for e in ts["blocked"] if "thin_margin" in (e.get("flags") or [])]
    print(f"\nThin-margin blocks ({len(tm)}):")
    for e in tm[:12]:
        print(f"  BLOCK [{e['section']}] {e['name'][:34]:34} {e['reason']}")
    for c in ts.get("concentration") or []:
        print(f"[concentration:{c['scope']}] {c['detail']}: {', '.join(c['picks'])}")
    for sec in ("deals", "crafting", "flips"):
        rows = [e for e in ts["blocked"] if e["section"] == sec]
        print(f"\nBlocked in {sec} ({len(rows)}):")
        for e in rows[:12]:
            print(f"  BLOCK {e['name'][:38]:38} paper {e.get('paper_profit_g')}g  {e['reason']}")
    if analysis:
        before_a = {k: [x.get("item_name") or x.get("item") for x in analysis.get(k) or []]
                    for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed")}
        filter_analysis(analysis, latest)
        print("\nGemini brief post-filter:")
        for k, names in before_a.items():
            after = [x.get("item_name") or x.get("item") for x in analysis.get(k) or []]
            print(f"  {k}: {len(names)} -> {len(after)}; removed {[n for n in names if n not in after]}")
        for x in (analysis.get("flip_candidates") or []) + (analysis.get("top_actions") or []):
            if x.get("trap_capped"):
                print(f"  capped {str(x.get('item') or x.get('item_name'))[:28]:28} target {x.get('paper_target_sell')} -> "
                      f"{x.get('target_sell') or x.get('sell_target')}; margin {x.get('est_margin') or x.get('expected_profit')} | "
                      f"{sizing_text(x.get('sizing')) or '—'}")
        for p in analysis.get("overnight_buy_before_bed") or []:
            print(f"  overnight {str(p.get('item_name'))[:28]:28} {p.get('buy_max_g')}g -> {p.get('relist_target_g')}g "
                  f"x{p.get('suggested_qty')} | {sizing_text(p.get('sizing')) or '—'}")
        for c in analysis.get("trap_concentration") or []:
            print(f"[concentration:gemini] {c['detail']}: {', '.join(c['picks'])}")
    print("\n(data files are not modified)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
