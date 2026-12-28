#!/usr/bin/env python3
"""Wave 4 highlight cards (pure functions over data/latest.json + its "quant" block; nothing invented).

  crafting_arbitrage   best profitable Alchemy (300) / Tailoring (240) recipes from the Forever AH crafting
                       rows. Net profit = the row's `profit` (= market value x 0.95 - mat cost, i.e. after the
                       5% AH cut, as computed by Forever AH). Ranked by net profit among outputs that sell at
                       least MIN_CRAFT_SOLD_PER_DAY per day (Forever AH sold/day), so slow sellers don't win on
                       paper; each pick carries the output item's quant record id for its evidence.
  raid_consumables     Shadow Priest / caster raid-night consumables (quant_engine.RAID_CONSUMABLES) that
                       exist in the data: observed late night (10 PM-2 AM CT) vs prime time (5-10 PM CT)
                       averages with sample counts from the quant "intraday" block. A buy/sell window is only
                       suggested when the quant engine had enough samples on both sides (late_vs_prime_pct is
                       set); a night->prime flip is only called when the spread beats the 5% AH cut.

Pure Python 3.12 standard library.
"""

from __future__ import annotations

import quant_engine

PLAYER_PROFESSIONS = (("alchemy", "Alchemy", 300), ("tailoring", "Tailoring", 240))
MIN_CRAFT_SOLD_PER_DAY = 1.0
CRAFT_PICKS_PER_PROF = 3
AH_CUT = 0.05
# A buy-late / sell-prime cycle nets money only when prime / late - 1 > 1 / 0.95 - 1 (~5.26%)
CUT_BREAKEVEN_PCT = round((1 / (1 - AH_CUT) - 1) * 100, 2)
LATE_LABEL = "Late night 10 PM–2 AM CT"
PRIME_LABEL = "Prime time 5–10 PM CT"


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def crafting_arbitrage(latest: dict, q_items: dict, picks: int = CRAFT_PICKS_PER_PROF) -> list[dict]:
    """[{prof, skill, rows: [{recipe, item_id, name, cost, value, profit, roi_pct, spd, qty, has_quant}], n_profitable, n_rows}]"""
    crafting = latest.get("crafting") or {}
    out = []
    for key, label, skill in PLAYER_PROFESSIONS:
        rows = [r for r in crafting.get(key) or [] if isinstance(r, dict)]
        profitable = [r for r in rows if (_num(r.get("profit")) or 0) > 0 and (_num(r.get("cost")) or 0) > 0]
        liquid = [r for r in profitable if (_num(r.get("sold_per_day")) or 0) >= MIN_CRAFT_SOLD_PER_DAY]
        liquid.sort(key=lambda r: (r["profit"], r.get("sold_per_day") or 0), reverse=True)
        sel = []
        for r in liquid[:picks]:
            item = r.get("item") or {}
            iid = item.get("item_id") if isinstance(item.get("item_id"), int) else None
            qty = _num(r.get("crafted_quantity")) or 1
            sel.append({
                "recipe": r.get("recipe_name"),
                "item_id": iid,
                "name": item.get("name") or r.get("recipe_name"),
                "cost": int(r["cost"]),
                "value": int(round((_num(r.get("unit_value")) or 0) * qty)),
                "profit": int(r["profit"]),
                "roi_pct": round(r["profit"] / r["cost"] * 100.0, 1),
                "spd": round(float(r.get("sold_per_day") or 0), 1),
                "qty": qty,
                "has_quant": iid is not None and str(iid) in q_items,
            })
        out.append({"prof": label, "skill": skill, "rows": sel, "n_profitable": len(profitable), "n_rows": len(rows)})
    return out


def raid_consumables(q_items: dict) -> list[dict]:
    """One entry per configured consumable that has a quant record (= observed on this AH)."""
    out = []
    for iid, name, role in quant_engine.RAID_CONSUMABLES:
        rec = q_items.get(str(iid))
        if not isinstance(rec, dict):
            continue
        it = rec.get("intraday") or {}
        late, prime = it.get("late") or {}, it.get("prime") or {}
        pct = _num(it.get("late_vs_prime_pct"))
        entry = {
            "item_id": iid,
            "name": rec.get("name") or name,
            "role": role,
            "cur": rec.get("cur"),
            "med7": rec.get("med7"),
            "n7": rec.get("n7") or 0,
            "late_avg": late.get("avg"),
            "late_n": late.get("n") or 0,
            "prime_avg": prime.get("avg"),
            "prime_n": prime.get("n") or 0,
            "prime_label": prime.get("label") or "5–10 PM",
            "src": it.get("src"),
            "late_vs_prime_pct": pct,
            "buy_window": None,
            "sell_window": None,
            "verdict": None,
        }
        if pct is not None:
            prime_lbl = PRIME_LABEL if entry["prime_label"] == "5–10 PM" else f"{entry['prime_label']} CT"
            if pct < 0:
                entry["buy_window"], entry["sell_window"] = LATE_LABEL, prime_lbl
                spread = (1 / (1 + pct / 100.0) - 1) * 100.0  # prime over late
            else:
                entry["buy_window"], entry["sell_window"] = prime_lbl, LATE_LABEL
                spread = pct
            entry["spread_pct"] = round(spread, 1)
            entry["verdict"] = (
                "cycle flip clears the 5% AH cut" if spread > CUT_BREAKEVEN_PCT
                else "spread below the 5% AH cut: buy your raid stock in the cheaper window, don't flip"
            )
        out.append(entry)
    return out


def missing_raid_consumables(q_items: dict) -> list[str]:
    return [name for iid, name, _r in quant_engine.RAID_CONSUMABLES if str(iid) not in q_items]
