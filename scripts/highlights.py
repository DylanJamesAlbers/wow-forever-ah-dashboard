#!/usr/bin/env python3
"""Wave 4 highlight cards (pure functions over data/latest.json + its "quant" block; nothing invented).

  crafting_arbitrage   best profitable Alchemy (300) / Tailoring (240) recipes from the Forever AH crafting
                       rows. Net profit = the row's `profit` (= market value x 0.95 - mat cost, i.e. after the
                       5% AH cut, as computed by Forever AH). Ranked by net profit among outputs that sell at
                       least MIN_CRAFT_SOLD_PER_DAY per day (Forever AH sold/day), so slow sellers don't win on
                       paper; each pick carries the output item's quant record id for its evidence.
                       Trap Shield (rows carrying a "trap" record, see trap_filters.evaluate_craft): hard-blocked
                       crafting mirages are dropped (fewer picks rather than bad ones) and the rest are ranked by
                       the effective net = realistic output value x 0.95 - order-book cost of the needed mats.
                       Cooldown crafts (Mooncloth, every Transmute, pure_flip.is_cooldown_recipe) are never ranked
                       here: they are "always profitable" and listed once in the compact cooldown_note instead.
  cooldown_note        the one-line "Cooldown crafts" side note: tracked cooldown margins (cooldown_margins
                       current net) + how many other profitable cooldown recipes were left out of the picks.
  raid_consumables     Shadow Priest / caster raid-night consumables (quant_engine.RAID_CONSUMABLES) that
                       exist in the data: observed late night (10 PM-2 AM CT) vs prime time (5-10 PM CT)
                       averages with sample counts from the quant "intraday" block. A buy/sell window is only
                       suggested when the quant engine had enough samples on both sides (late_vs_prime_pct is
                       set); a night->prime flip is only called when the spread beats the 5% AH cut.

Pure Python 3.12 standard library.
"""

from __future__ import annotations

import pure_flip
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
    cd = pure_flip.cooldown_info(latest)
    out = []
    for key, label, skill in PLAYER_PROFESSIONS:
        rows = [r for r in crafting.get(key) or [] if isinstance(r, dict)]
        profitable = [r for r in rows if (_num(r.get("profit")) or 0) > 0 and (_num(r.get("cost")) or 0) > 0]
        n_cd = sum(1 for r in profitable if is_cd_row(r, cd))
        liquid = [r for r in profitable if (_num(r.get("sold_per_day")) or 0) >= MIN_CRAFT_SOLD_PER_DAY and not is_cd_row(r, cd)]
        trapped = [r for r in liquid if (r.get("trap") or {}).get("v") == "block"]
        liquid = [r for r in liquid if r not in trapped]
        if any(isinstance(r.get("trap"), dict) for r in liquid + trapped):
            # Trap Shield ran: only rows it checked (the best by paper profit) can be picked
            liquid = [r for r in liquid if isinstance(r.get("trap"), dict)]

        def eff(r: dict) -> tuple[int, int]:
            t = r.get("trap") if isinstance(r.get("trap"), dict) else {}
            cost = int(t["effective_cost"]) if _num(t.get("effective_cost")) else int(r["cost"])
            value = int(t["realistic_value"]) if _num(t.get("realistic_value")) else None
            profit = int(round(value * (1 - AH_CUT) - cost)) if value is not None else int(r["profit"])
            return cost, profit

        liquid.sort(key=lambda r: (eff(r)[1], r.get("sold_per_day") or 0), reverse=True)
        sel = []
        for r in liquid:
            if len(sel) >= picks:
                break
            item = r.get("item") or {}
            iid = item.get("item_id") if isinstance(item.get("item_id"), int) else None
            qty = _num(r.get("crafted_quantity")) or 1
            cost, profit = eff(r)
            if profit <= 0:
                continue
            t = r.get("trap") if isinstance(r.get("trap"), dict) else None
            sel.append({
                "recipe": r.get("recipe_name"),
                "item_id": iid,
                "name": item.get("name") or r.get("recipe_name"),
                "cost": cost,
                "value": int(t["realistic_value"]) if t and _num(t.get("realistic_value")) else int(round((_num(r.get("unit_value")) or 0) * qty)),
                "profit": profit,
                "roi_pct": round(profit / cost * 100.0, 1) if cost else 0.0,
                "spd": round(float(r.get("sold_per_day") or 0), 1),
                "qty": qty,
                "has_quant": iid is not None and str(iid) in q_items,
                "paper_cost": int(r["cost"]),
                "paper_profit": int(r["profit"]),
                "trap": t,
            })
        out.append({"prof": label, "skill": skill, "rows": sel, "n_profitable": len(profitable), "n_rows": len(rows),
                    "n_trapped": len(trapped), "n_cooldown": n_cd})
    return out


def is_cd_row(r: dict, cd: dict | None = None) -> bool:
    return pure_flip.is_cooldown_recipe(r.get("recipe_name"), (r.get("item") or {}).get("name"), cd)


def cooldown_note(latest: dict) -> dict:
    """{"margins": [(label, current net copper)], "other": n} for the compact "Cooldown crafts" side note: the tracked
    cooldown margins and how many other profitable Alchemy/Tailoring cooldown recipes were left out of the picks."""
    margins = []
    tracked = set()
    for cd in ((latest or {}).get("cooldown_margins") or {}).values():
        if not isinstance(cd, dict):
            continue
        net = _num(cd.get("current_net"))
        if net is None:
            net = next((_num(x.get("net")) for x in reversed(cd.get("series") or []) if isinstance(x, dict) and _num(x.get("net")) is not None), None)
        if net is not None:
            margins.append((str(cd.get("label") or cd.get("product") or "Cooldown"), int(net)))
            tracked.add(pure_flip._norm(cd.get("product")))
    other = 0
    for key, _label, _skill in PLAYER_PROFESSIONS:
        for r in ((latest or {}).get("crafting") or {}).get(key) or []:
            if isinstance(r, dict) and (_num(r.get("profit")) or 0) > 0 and is_cd_row(r) \
                    and pure_flip._norm((r.get("item") or {}).get("name")) not in tracked:
                other += 1
    return {"margins": margins, "other": other}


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
