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
                       median). block: target >= 2.0x realistic, or median >= 2.5x realistic while the target
                       leaned on it (target >= 1.25x), or realistic <= buy. Otherwise the target is CAPPED at the
                       realistic price (2% undercut) and profit recomputed; warn when the cap was material.
  single_listing_bait  penny listings (<= 50c) with absurd ROI, or an extreme (>= 80%) discount supported by
                       < 3 units near the min -> block; a lone tiny listing at the min -> warn.
  thin_market          <= 2 live buyout auctions -> block; <= 4 -> warn.
  illiquid             sold/day < 5 -> block (< 20 warn); BoE gear / recipes below the section's gear minimum
                       (30/day for flips & deals, 10/day for crafts) -> block, below 100/day -> warn.
  deposit_bleed        deposit = vendor sell x 2.5%/listing-hour (the screener's 12h 30% / 24h 60% rates);
                       refunded on sale, lost on every expiry. Expected expiries come from a queue model
                       (wall + own qty) / sold-per-day vs the listing duration. block when net after the 5% cut
                       and the expected deposit loss <= 0; warn when deposits eat > 25% of the net.
  no_margin            realistic target x 0.95 <= effective buy cost -> block.
  falling_knife        worst 7d change (cycle metric and Forever AH) <= -40% without a >= +10% 24h rebound, or a
                       24h crash <= -40% on a 7d <= -25% trend -> block; 7d <= -20% or 24h <= -30% -> warn.
  stale_deal           the deal's unit buyout is no longer on the live book (unit < live min by > 3%) or the item
                       has no live listing at all -> block.
  crafting_mirage      effective reagent cost from the order books for the needed quantities, output price vs the
                       live book, output liquidity, mats > 40% of the bankroll, skill above the player's
                       (when exposed) -> block broken / illiquid / unaffordable crafts; thin reagent books warn.
  cycle_noise          single-day spikes (24h >= +100% / 7d >= +150%), overnight windows with < 6 samples, stale
                       (> 24h) cycle data -> warn.
  volatility           quant daily volatility or cycle IQR spread >= 60% -> warn.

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

TRAP_VERSION = 1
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
DEPOSIT_RATE_PER_HOUR = 0.025  # 12h -> 30%, 24h -> 60% of vendor sell (bnet_ah.OVERNIGHT_DEPOSIT_RATE_*)
DEPOSIT_EXPIRE_FLOOR = {"gear": 0.35, "other": 0.10}
DEPOSIT_MAX_RELISTS = 6.0
DEPOSIT_WARN_SHARE = 0.25
CRAFT_BANKROLL_SHARE = 0.40
CRAFT_REAGENT_SLIPPAGE_WARN = 1.15
CRAFT_UNLISTED_OUTPUT_MIN_SPD = 10.0
CONF_PENALTY_PER_WARN = 8
CONF_PENALTY_MAX = 24
QUANT_BLOCK_PENALTY = 40  # a hard-blocked item's quant record drops ~a band (it is never recommended anyway)

GEAR_CATEGORIES = frozenset({"cloth_leather", "other", "weapons", "armor"})
GEAR_CLASSES = frozenset({"armor", "weapon"})
GEAR_QUALITIES = frozenset({"UNCOMMON", "RARE", "EPIC", "LEGENDARY"})
CRAFT_GEAR_CATEGORIES = frozenset({
    "robes and vests", "shoes", "gloves", "leggings", "hoods", "shirts", "spaulders", "cloaks", "belts",
    "bracers", "dressed for the occasion", "chest", "legs", "feet", "hands", "head", "shoulder", "shoulders",
    "waist", "wrist", "back",
})
DURATION_H = {"12h": 12, "24h": 24, "48h": 48}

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
    "stale_deal": "stale deal",
    "crafting_mirage": "crafting mirage",
    "cycle_noise": "cycle noise",
    "volatility": "volatility",
}
# Gemini rejected_traps risk_flag vocabulary
GEMINI_RISK_FLAG = {
    "supply_wall": "fake_wall", "buyout_wall": "fake_wall", "inflated_anchor": "overpriced_entry",
    "single_listing_bait": "thin_liquidity", "thin_market": "thin_liquidity", "illiquid": "thin_liquidity",
    "deposit_bleed": "margin_after_cut", "no_margin": "margin_after_cut", "falling_knife": "falling_knife",
    "stale_deal": "thin_liquidity", "crafting_mirage": "capital_trap", "cycle_noise": "thin_liquidity",
    "volatility": "thin_liquidity",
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
    "market_value", "fah_p10", "fah_median", "spd", "chg_7d", "chg_24h", "vol_pct", "cycle", "live",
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


def realistic_price(f: dict) -> tuple[int | None, str]:
    """(realistic clearing price, source): Forever AH market value, else the book's p25 x 1.08 (the screener's own
    conservative anchor), else the listing median; never above the live listing median."""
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
    return int(round(val)), src


# --------------------------------------------------------------------------- core evaluation


def _flag(flags: list, code: str, severity: str, detail: str) -> None:
    flags.append({"code": code, "severity": severity, "detail": detail})


# Which hard block explains a rejection best (root cause first: a phantom/bait/thin book makes every price stat moot)
REASON_PRIORITY = ("stale_deal", "single_listing_bait", "thin_market", "falling_knife", "buyout_wall", "supply_wall",
                   "inflated_anchor", "crafting_mirage", "illiquid", "deposit_bleed", "no_margin", "cycle_noise", "volatility")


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
    duration: str = "12h",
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

    # Effective entry cost (walk the real book; the quoted buy otherwise)
    avg_buy = buy_c
    eb_total = buy_c * qty_i
    if real_book:
        eb = effective_buy_cost(real_book, qty_i)
        if eb["filled"]:
            avg_buy = max(buy_c, eb["avg"]) if eb["filled"] == qty_i else buy_c
            eb_total = eb["total"] + (qty_i - eb["filled"]) * (eb["max_price"] or buy_c)
        if eb["short"] and f.get("book_complete", True):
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
    if spd is None:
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
    budget = bankroll_g * PER_ITEM_BUDGET_PCT * 10000
    for c in oc.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        f = index.facts(c.get("item_id")) or {}
        f.setdefault("spd", _num(c.get("sold_per_day")))
        if f.get("spd") is None:
            f["spd"] = _num(c.get("sold_per_day"))
        res = evaluate_flip(f, c.get("buy_max_copper"), c.get("relist_target_copper"), c.get("suggested_qty") or 1,
                            section="overnight", duration=c.get("relist_duration") or "12h", bankroll_g=bankroll_g, budget_copper=budget)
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


def _apply_kept_overnight(c: dict, res: dict) -> None:
    """Realistic target / deposit-adjusted net on a kept overnight candidate (paper numbers kept alongside)."""
    c["trap"] = compact(res)
    qty = int(_num(c.get("suggested_qty")) or 1)
    if res["realistic_target"] < int(_num(c.get("relist_target_copper")) or 0):
        c["paper_target_copper"] = c.get("relist_target_copper")
        c["relist_target_copper"] = res["realistic_target"]
        c["relist_target_g"] = round(res["realistic_target"] / 10000.0, 2)
    c["paper_net_profit_g"] = c.get("est_net_profit_g")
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
            res = evaluate_flip(f, tg["buy"], tg["sell"], 1, section="flips", bankroll_g=bankroll_g)
            t = compact(res)
            entry = _audit_entry(iid, rec.get("name"), "flips", res)
            if res["verdict"] == "block":
                blocked.append(entry)
            elif res["verdict"] == "warn":
                warned.append(entry)
        rec["trap"] = {"v": t["v"]} if t["v"] == "ok" else {
            "v": t["v"], "codes": t.get("codes", [])[:4], "reason": str(t.get("reason") or "")[:110],
            "penalty": QUANT_BLOCK_PENALTY if t["v"] == "block" else int(t.get("penalty") or 0)}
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


def build_trap_shield(latest: dict, history: dict | None = None, agg: dict | None = None, catalog: dict | None = None,
                      now: datetime | None = None, bankroll_g: float = BANKROLL_G, include_quant: bool = True) -> dict:
    """Run every section integration on `latest` (mutating it) and store the audit block latest["trap_shield"]."""
    now = now or datetime.now(timezone.utc)
    index = MarketIndex(latest, history=history, agg=agg, catalog=catalog)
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
    blocked = ob + db + cb + sorted(qb, key=lambda e: -(e.get("paper_profit_g") or 0))[:25]
    warned = ow + dw + cw + qw
    counts: dict[str, int] = {}
    for e in blocked:
        for code in e.get("flags") or []:
            counts[code] = counts.get(code, 0) + 1
    checked = (
        len((latest.get("overnight_candidates") or {}).get("candidates") or []) + len(ob)
        + len(latest.get("deals") or []) + len(db) + len(craft_candidates(latest))
        + sum(1 for r in (((latest.get("quant") or {}).get("items")) or {}).values() if isinstance(r, dict) and r.get("trap"))
    )
    shield = {
        "version": TRAP_VERSION,
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
        "mode": "fetch" if agg else "offline",
        "bankroll_g": bankroll_g,
        "checked_count": checked,
        "blocked_count": len(blocked),
        "warned_count": len(warned),
        "counts_by_flag": dict(sorted(counts.items(), key=lambda x: (-x[1], x[0]))),
        "counts_by_section": {s: sum(1 for e in blocked if e["section"] == s) for s in ("overnight", "deals", "crafting", "flips")},
        "blocked": blocked[:100],
        "warned": [{k: w.get(k) for k in ("item_id", "name", "section", "flags")} for w in warned[:60]],
    }
    books = collect_books(latest, agg)
    if books:
        shield["books"] = books
    elif (latest.get("trap_shield") or {}).get("books"):
        shield["books"] = latest["trap_shield"]["books"]
    latest["trap_shield"] = shield
    return shield


def ensure_trap_shield(latest: dict, history: dict | None = None, catalog: dict | None = None) -> dict:
    """latest["trap_shield"] as written by the fetch step, else computed in memory (older snapshots)."""
    ts = latest.get("trap_shield")
    if isinstance(ts, dict) and ts.get("version") == TRAP_VERSION and isinstance(ts.get("blocked"), list):
        return ts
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
    return build_trap_shield(latest, history=history, catalog=catalog)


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


def filter_analysis(analysis: dict, latest: dict) -> dict:
    """Post-filter a Gemini brief: hard-blocked items can never stay in top_actions, flip_candidates or
    overnight_buy_before_bed (moved to rejected_traps / overnight_rejected_traps, listed in trap_filtered).
    Kept overnight picks get their relist target capped at the screener's realistic target. Idempotent."""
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

    kept_actions = []
    for a in analysis.get("top_actions") or []:
        e = hit(a.get("item_id") if isinstance(a, dict) else None, (a or {}).get("item_name"), (a or {}).get("title")) if isinstance(a, dict) else None
        if e:
            note("top_actions", a.get("item_name") or a.get("title") or "", e, a.get("title") or "")
        else:
            kept_actions.append(a)
    flips = []
    for x in analysis.get("flip_candidates") or []:
        e = hit(None, (x or {}).get("item")) if isinstance(x, dict) else None
        if e:
            note("flip_candidates", x.get("item") or "", e, f"Flip {x.get('buy_below')} → {x.get('target_sell')}")
        else:
            flips.append(x)
    cands = {c.get("item_id"): c for c in (latest.get("overnight_candidates") or {}).get("candidates") or [] if isinstance(c, dict)}
    cand_names = {_norm(c.get("item_name")): c for c in cands.values()}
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
        picks.append(p)
    analysis["top_actions"] = kept_actions
    analysis["flip_candidates"] = flips
    analysis["overnight_buy_before_bed"] = picks
    analysis["overnight_rejected_traps"] = on_rej[:10]
    analysis["trap_filtered"] = filtered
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
    latest = json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))
    try:
        analysis = json.loads((DATA_DIR / "gemini_analysis.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        analysis = {}
    before = [(c.get("item_name"), c.get("buy_max_copper"), c.get("relist_target_copper"))
              for c in (latest.get("overnight_candidates") or {}).get("candidates") or []]
    stored = isinstance(latest.get("trap_shield"), dict)
    import time as _t
    t0 = _t.perf_counter()
    if stored and "--recompute" not in argv:
        ts = latest["trap_shield"]
    else:
        latest.pop("trap_shield", None)
        ts = ensure_trap_shield(latest)
    dt = (_t.perf_counter() - t0) * 1000
    print(f"[trap] mode={ts.get('mode')} checked={ts['checked_count']} blocked={ts['blocked_count']} "
          f"warned={ts['warned_count']} ({dt:.0f} ms) flags={ts['counts_by_flag']}")
    vi = verdict_index(latest)
    print("\nOvernight candidates (as stored -> Trap Shield):")
    for name, buy, tgt in before:
        t = lookup(vi, None, name) or {}
        print(f"  {str(t.get('v', '?')).upper():5} {name[:38]:38} buy {g(buy):>8} paper {g(tgt):>8}  {t.get('reason', '')}")
    for sec in ("deals", "crafting", "flips"):
        rows = [e for e in ts["blocked"] if e["section"] == sec]
        print(f"\nBlocked in {sec} ({len(rows)}):")
        for e in rows[:20]:
            print(f"  BLOCK {e['name'][:38]:38} paper {e.get('paper_profit_g')}g  {e['reason']}")
    if analysis:
        before_a = {k: [x.get("item_name") or x.get("item") for x in analysis.get(k) or []]
                    for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed")}
        filter_analysis(analysis, latest)
        print("\nGemini brief post-filter:")
        for k, names in before_a.items():
            after = [x.get("item_name") or x.get("item") for x in analysis.get(k) or []]
            print(f"  {k}: {len(names)} -> {len(after)}; removed {[n for n in names if n not in after]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
