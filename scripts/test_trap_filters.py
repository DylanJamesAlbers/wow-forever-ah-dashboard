#!/usr/bin/env python3
"""Trap Shield tests (scripts/trap_filters.py + its integrations). Synthetic fixtures only; no network.

    python3 -m unittest discover -s scripts -p 'test_trap_filters.py'
"""

from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_with_gemini  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402
import highlights  # noqa: E402
import quant_engine  # noqa: E402
import scorecard  # noqa: E402
import trap_filters as tf  # noqa: E402

NOW = datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)


def facts(**kw) -> dict:
    """A healthy liquid commodity unless overridden."""
    base = {
        "item_id": 1, "name": "Dreamfoil", "category": "herbs", "quality": "COMMON", "is_commodity": True,
        "vendor_sell": 0, "min_buyout": 3000, "p10": 3100, "p25": 3300, "median": 3600, "total_qty": 600,
        "auctions": 40, "qty5": 30, "qty15": 90, "book": None, "book_complete": True,
        "market_value": 3700, "spd": 1500.0, "chg_7d": [2.0], "chg_24h": 1.0, "vol_pct": 12.0, "cycle": None,
        "live": True,
    }
    base.update(kw)
    return base


def codes(res: dict, severity: str | None = None) -> set[str]:
    return {f["code"] for f in res["flags"] if severity is None or f["severity"] == severity}


class TestOrderBook(unittest.TestCase):
    BOOK = [[100, 5], [150, 10], [400, 100]]

    def test_book_helpers(self):
        self.assertEqual(tf.units_below(self.BOOK, 150), 5)
        self.assertEqual(tf.units_below(self.BOOK, 150, inclusive=True), 15)
        self.assertEqual(tf.gold_to_clear_below(self.BOOK, 401), 100 * 5 + 150 * 10 + 400 * 100)
        eb = tf.effective_buy_cost(self.BOOK, 20)  # 5@100 + 10@150 + 5@400
        self.assertEqual((eb["total"], eb["avg"], eb["max_price"], eb["short"]), (4000, 200, 400, False))
        self.assertTrue(tf.effective_buy_cost(self.BOOK, 500)["short"])
        self.assertEqual(tf.depth_weighted_price(self.BOOK, 0.25), tf.effective_buy_cost(self.BOOK, 29)["avg"])

    def test_book_metrics_merges_levels_and_counts_single_listing(self):
        lots = [(99.6, 1), (100.4, 2), (150.0, 3), (150.2, 1), (220.0, 4)] + [(300.0 + i, 1) for i in range(50)]
        bm = tf.book_metrics(lots, sum(q for _p, q in lots), max_levels=4)
        self.assertEqual(bm["book"], [[100, 3], [150, 4], [220, 4], [300, 1]])
        self.assertEqual(bm["price_levels"], 53)
        self.assertFalse(bm["book_complete"])
        self.assertEqual((bm["min_lot_qty"], bm["min_lot_listings"]), (3, 2))

    def test_aggregate_attaches_book_but_history_stays_compact(self):
        comm = [{"item": {"id": 13468}, "quantity": q, "unit_price": p} for p, q in ((100000, 5), (100000, 2), (120000, 15))]
        agg = bnet_ah.aggregate_auctions([], comm)
        row = agg[13468]
        self.assertEqual(row["book"], [[100000, 7], [120000, 15]])
        self.assertEqual((row["price_levels"], row["min_lot_listings"], row["book_complete"]), (2, 2, True))
        hist = bnet_ah.update_full_ah_history({}, agg, snapshot_date="2026-12-28")
        self.assertNotIn("book", json.dumps(hist))

    def test_estimated_book_from_quantiles(self):
        bk = tf.estimate_book(facts())
        self.assertEqual(sum(q for _p, q in bk), 600)
        self.assertEqual(bk[0][0], 3000)
        self.assertGreater(tf.units_below(bk, 3700), tf.units_below(bk, 3200))


class TestTrapTaxonomy(unittest.TestCase):
    def test_healthy_flip_is_trap_checked_ok(self):
        res = tf.evaluate_flip(facts(), 3000, 3500, 10, section="overnight")
        self.assertEqual(res["verdict"], "ok", res["flags"])
        self.assertEqual(res["realistic_target"], 3500)
        self.assertEqual(res["net_unit"], int(round(3500 * 0.95 - 3000)))
        self.assertEqual(res["conf_penalty"], 0)

    def test_supply_wall_block_and_warn(self):
        book = [[1000, 5], [1200, 400], [1500, 50], [2000, 500]]
        f = facts(min_buyout=1000, p10=1200, p25=1200, median=2000, total_qty=955, qty5=5, qty15=5,
                  book=book, market_value=2100, spd=100.0)
        res = tf.evaluate_flip(f, 1000, 1600, 5)
        self.assertIn("supply_wall", codes(res, "block"))
        self.assertEqual(res["wall"]["units"], 450)  # 400 @1.2g + 50 @1.5g between the buy and the 1.6g target
        self.assertEqual(res["wall"]["gold_g"], round((400 * 1200 + 50 * 1500) / 10000, 2))
        self.assertIn("Supply wall: 450 units", res["reason"])
        warn = tf.evaluate_flip({**f, "spd": 300.0}, 1000, 1600, 5)  # 1.5 days of sales
        self.assertIn("supply_wall", codes(warn, "warn"))
        self.assertNotEqual(warn["verdict"], "block")
        ok = tf.evaluate_flip({**f, "spd": 2000.0}, 1000, 1600, 5)
        self.assertNotIn("supply_wall", codes(ok))

    def test_inflated_median_anchor_blocks_and_caps(self):
        # Lupine-Vest shape: bimodal book, median 9.56g, market value 2.28g
        f = facts(name="Lupine Vest", category="cloth_leather", is_commodity=False, quality="UNCOMMON",
                  min_buyout=999, p10=1000, p25=1500, median=9562, total_qty=68, auctions=68, qty5=8, qty15=10,
                  market_value=2278, spd=61.6)
        res = tf.evaluate_flip(f, 999, 9183, 8)
        self.assertEqual(res["verdict"], "block")
        self.assertIn("inflated_anchor", codes(res, "block"))
        self.assertIn("median 0.96g vs market value 0.23g", res["reason"])
        # Moderate: target 1.3x market value -> capped at the realistic price, profit recomputed, soft warning
        f2 = facts(market_value=3000, median=4000, min_buyout=2500, p10=2600, p25=2800)
        res2 = tf.evaluate_flip(f2, 2500, 3900, 5)
        self.assertEqual(res2["realistic_target"], int(3000 * tf.UNDERCUT))
        self.assertEqual(res2["net_unit"], int(round(res2["realistic_target"] * 0.95 - 2500)))
        self.assertIn("inflated_anchor", codes(res2, "warn"))
        self.assertGreater(res2["conf_penalty"], 0)
        # Realistic clearing price below the buy (Wild Leather Helmet): no flip at all
        res3 = tf.evaluate_flip(facts(market_value=9347, median=15022, min_buyout=9521), 9521, 14427, 3)
        self.assertIn("Realistic price", res3["reason"])
        self.assertEqual(res3["verdict"], "block")

    def test_fake_spike_median_without_market_value_uses_book_p25(self):
        f = facts(market_value=None, min_buyout=1000, p10=1050, p25=1100, median=4000)
        res = tf.evaluate_flip(f, 1000, 3800, 5)
        self.assertIn("inflated_anchor", codes(res, "block"))
        self.assertIn("book p25", res["reason"])

    def test_single_listing_bait_and_thin_market(self):
        penny = tf.evaluate_flip(facts(min_buyout=2, p10=200, p25=400, median=700, market_value=650), 2, 588, 49)
        self.assertIn("single_listing_bait", codes(penny, "block"))
        self.assertTrue(penny["reason"].startswith("Penny listing"))
        bait = tf.evaluate_flip(facts(min_buyout=500, qty5=1, qty15=1, market_value=5000, median=5200), 500, 4800, 1)
        self.assertIn("single_listing_bait", codes(bait, "block"))
        thin = tf.evaluate_flip(facts(auctions=1), 3000, 3500, 1)
        self.assertIn("thin_market", codes(thin, "block"))
        self.assertTrue(thin["reason"].startswith("Thin market"))
        lone = tf.evaluate_flip(facts(book=[[3000, 1], [4200, 50], [4400, 500]], min_lot_listings=1, total_qty=551), 3000, 3600, 5)
        self.assertIn("single_listing_bait", codes(lone, "warn"))

    def test_illiquid_boe_gear(self):
        gear = facts(name="Sickle Axe", category="other", quality="RARE", is_commodity=False, total_qty=5, auctions=5,
                     min_buyout=89000, p10=89000, p25=120000, median=139000, market_value=139414, spd=12.5)
        res = tf.evaluate_flip(gear, 89000, 138999, 1, section="deals")
        self.assertIn("illiquid", codes(res, "block"))
        self.assertIn("Illiquid BoE", res["reason"])
        self.assertTrue(tf.is_gear(gear))
        warn = tf.evaluate_flip({**gear, "spd": 60.0}, 89000, 130000, 1)
        self.assertIn("illiquid", codes(warn, "warn"))
        slow = tf.evaluate_flip(facts(spd=3.0), 3000, 3500, 1)
        self.assertIn("illiquid", codes(slow, "block"))

    def test_deposit_bleed(self):
        # vendor 40s, 12h deposit = 12s; 40 units behind us at 2/day -> many expiries eat the 4s/u margin
        f = facts(vendor_sell=4000, spd=8.0, market_value=13000, median=13500, min_buyout=11000, p10=11500,
                  p25=12000, total_qty=40, auctions=30, qty5=2, qty15=4, chg_7d=[0.0])
        res = tf.evaluate_flip(f, 11000, 12500, 2)
        self.assertIn("deposit_bleed", codes(res, "block"))
        self.assertGreater(res["deposit_loss_unit"], 0)
        self.assertLessEqual(res["net_unit"], 0)
        ok = tf.evaluate_flip(facts(vendor_sell=10), 3000, 3500, 5)
        self.assertNotIn("deposit_bleed", codes(ok))

    def test_falling_knife_uses_worst_signal_and_rebound(self):
        # cycle metric says +11% but Forever AH says -90.9% (Waylaid Crate: Apprentice Ore) -> blocked
        res = tf.evaluate_flip(facts(chg_7d=[11.3, -90.9], chg_24h=-61.2), 3000, 3500, 5)
        self.assertIn("falling_knife", codes(res, "block"))
        self.assertIn("-90.9%", res["reason"])
        rebound = tf.evaluate_flip(facts(chg_7d=[-50.0], chg_24h=15.0), 3000, 3500, 5)
        self.assertIn("falling_knife", codes(rebound, "warn"))
        self.assertNotEqual(rebound["verdict"], "block")
        crash = tf.evaluate_flip(facts(chg_7d=[-30.0], chg_24h=-74.0), 3000, 3500, 5)
        self.assertIn("falling_knife", codes(crash, "block"))

    def test_overnight_cycle_noise_volatility_and_penalty(self):
        cm = {"overnight_window": {"samples": {"late_night": 3, "daytime": 40}}, "cache_age_h": 30.0,
              "volatility_iqr_pct": 20.0}
        res = tf.evaluate_flip(facts(cycle=cm, chg_24h=285.0, vol_pct=102.0), 3000, 3500, 5, section="overnight")
        self.assertEqual(res["verdict"], "warn")
        self.assertIn("cycle_noise", codes(res, "warn"))
        self.assertIn("volatility", codes(res, "warn"))
        details = " ".join(f["detail"] for f in res["flags"])
        self.assertIn("few samples (n=3/40)", details)
        self.assertIn("30h old", details)
        self.assertIn("Price spike", details)
        self.assertEqual(res["conf_penalty"], tf.CONF_PENALTY_MAX)

    def test_stale_and_phantom_deal(self):
        deal = {"item_id": 1602, "name": "Sickle Axe", "quantity": 1, "unit_buyout": 89000, "buyout": 89000,
                "market_value": 139414, "resale_unit": 138999, "sold_per_day": 40.0}
        f = facts(min_buyout=136300, median=139000, market_value=139414, total_qty=5, auctions=5, spd=40.0)
        res = tf.evaluate_deal(deal, f)
        self.assertEqual(res["verdict"], "block")
        self.assertEqual(res["reason"], "Stale deal: listed 8.90g but live min 13.63g")
        phantom = tf.evaluate_deal(deal, {"live": False, "spd": 40.0})
        self.assertIn("Phantom deal", phantom["reason"])
        fresh = tf.evaluate_deal({**deal, "unit_buyout": 136300}, f)
        self.assertNotIn("stale_deal", codes(fresh))


class TestCraftingMirage(unittest.TestCase):
    def setUp(self):
        self.books = {
            # 20 Felcloth needed: 5 @ 1g, 10 @ 1.5g, then 4g -> effective 40g vs listed 20 x 1g = 20g
            14256: tf.facts_from_agg({"item_id": 14256, "min_buyout": 10000, "median": 40000, "total_qty": 115,
                                      "auction_count": 30, "book": [[10000, 5], [15000, 10], [40000, 100]]}),
            7080: tf.facts_from_agg({"item_id": 7080, "min_buyout": 40000, "median": 41000, "total_qty": 300,
                                     "auction_count": 30, "book": [[40000, 300]]}),
            500: tf.facts_from_agg({"item_id": 500, "min_buyout": 600000, "median": 620000, "total_qty": 20,
                                    "auction_count": 20, "book": [[600000, 20]]}),
        }

    def row(self, **kw) -> dict:
        r = {"recipe_name": "Felcloth Gloves", "category": "Gloves", "item": {"item_id": 500, "name": "Felcloth Gloves", "quality": "RARE"},
             "crafted_quantity": 1.0, "unit_value": 600000, "cost": 200000, "profit": 370000, "sold_per_day": 36.0,
             "reagents": [{"item_id": 14256, "name": "Felcloth", "quantity": 20, "unit_price": 10000, "source": "ah"}]}
        r.update(kw)
        return r

    def test_effective_multi_unit_reagent_cost(self):
        res = tf.evaluate_craft(self.row(), self.books.get, prof_key="tailoring")
        self.assertEqual(res["effective_cost"], 5 * 10000 + 10 * 15000 + 5 * 40000)
        self.assertEqual(res["reagents"][0]["src"], "book")
        self.assertIn("crafting_mirage", codes(res, "warn"))  # thin reagent book: 40g vs listed 20g
        self.assertEqual(res["net_profit"], int(round(600000 * 0.95 - 400000)))
        undercut = tf.evaluate_craft(self.row(unit_value=700000), self.books.get, prof_key="tailoring")
        self.assertEqual(undercut["realistic_value"], int(600000 * tf.UNDERCUT))  # must undercut the 60g live min

    def test_mirage_unaffordable_illiquid_and_short(self):
        mirage = tf.evaluate_craft(self.row(unit_value=380000), self.books.get, prof_key="tailoring")
        self.assertIn("crafting_mirage", codes(mirage, "block"))
        self.assertIn("Mirage", mirage["reason"])
        pricey = self.row(reagents=[{"item_id": 7080, "name": "Essence of Water", "quantity": 30, "unit_price": 40000, "source": "ah"}],
                          unit_value=2000000)
        unaff = tf.evaluate_craft(pricey, self.books.get, prof_key="tailoring")
        self.assertTrue(unaff["reason"].startswith("Unaffordable"))
        slow = tf.evaluate_craft(self.row(sold_per_day=6.8), self.books.get, prof_key="tailoring")
        self.assertIn("Illiquid BoE output", slow["reason"])
        short = self.row(reagents=[{"item_id": 7080, "name": "Essence of Water", "quantity": 400, "unit_price": 100, "source": "ah"}])
        self.assertIn("Reagent short", " ".join(f["detail"] for f in tf.evaluate_craft(short, self.books.get)["flags"]))
        skill = tf.evaluate_craft(self.row(required_skill=285), self.books.get, prof_key="tailoring")
        self.assertIn("Skill lock: needs 285 (you have 240)", " ".join(f["detail"] for f in skill["flags"]))

    def test_highlights_drop_blocked_and_rank_by_effective_net(self):
        latest = {"crafting": {"alchemy": [], "tailoring": [
            self.row(recipe_name="Blocked", trap={"v": "block", "codes": ["illiquid"], "reason": "x"}, profit=900000),
            self.row(recipe_name="Paper Winner", profit=500000, trap={"v": "warn", "effective_cost": 500000, "realistic_value": 600000}),
            self.row(recipe_name="Real Winner", profit=300000, trap={"v": "ok", "effective_cost": 100000, "realistic_value": 500000}),
        ]}}
        tail = highlights.crafting_arbitrage(latest, {})[1]
        self.assertEqual([r["recipe"] for r in tail["rows"]], ["Real Winner", "Paper Winner"])  # fewer than 3, no bad pick
        self.assertEqual(tail["n_trapped"], 1)
        self.assertEqual(tail["rows"][0]["profit"], int(round(500000 * 0.95 - 100000)))


def overnight_agg() -> tuple[dict, dict, dict]:
    agg = {
        # Bimodal BoE book: 8 cheap vests, the rest ~9.5g; Forever AH market value 2.28g
        15018: {"item_id": 15018, "is_commodity": False, "min_buyout": 999, "p10": 1000, "p25": 1500, "median": 9562,
                "total_qty": 68, "auction_count": 68, "buyout_auction_count": 68, "qty_within_5pct": 8,
                "qty_within_15pct": 8, "total_value_copper": 500_000},
        # Healthy commodity dip with a real book
        13463: {"item_id": 13463, "is_commodity": True, "min_buyout": 3000, "p10": 3200, "p25": 3600, "median": 3900,
                "total_qty": 600, "auction_count": 15, "buyout_auction_count": 15, "qty_within_5pct": 20,
                "qty_within_15pct": 60, "total_value_copper": 2_200_000,
                "book": [[3000, 20], [3300, 40], [3600, 90], [3900, 450]], "book_complete": True},
    }
    cat = {"15018": {"name": "Lupine Vest", "category": "cloth_leather", "quality": "UNCOMMON", "vendor_sell": 706},
           "13463": {"name": "Dreamfoil", "category": "herbs", "vendor_sell": 100}}
    fah = {15018: {"name": "Lupine Vest", "sold_per_day": 180.0, "market_value": 2278},
           13463: {"name": "Dreamfoil", "sold_per_day": 400.0, "market_value": 3900}}
    return agg, cat, fah


class TestOvernightIntegration(unittest.TestCase):
    def test_screener_blocks_trap_and_keeps_checked_pick(self):
        agg, cat, fah = overnight_agg()
        hist: dict = {}
        for day in ("2026-12-20", "2026-12-21", "2026-12-22"):  # 14d baseline: the vest's listing median ~9.6g
            hist = bnet_ah.update_full_ah_history(hist, {15018: {**agg[15018], "min_buyout": 9000}, 13463: {**agg[13463], "min_buyout": 3800}},
                                                  snapshot_date=day)
        res = bnet_ah.screen_overnight_candidates(agg, hist, cat, forever_ah_by_id=fah,
                                                  now_ct=datetime(2026, 12, 23, 23, 30, tzinfo=bnet_ah.CT))
        self.assertEqual([c["item_name"] for c in res["candidates"]], ["Dreamfoil"])
        c = res["candidates"][0]
        self.assertIn(c["trap"]["v"], ("ok", "warn"))
        self.assertLessEqual(c["relist_target_copper"], int(3900 * tf.UNDERCUT))
        self.assertTrue(res["trap_checked"])
        blocked = {b["name"]: b for b in res["trap_blocked"]}
        self.assertIn("Lupine Vest", blocked)
        self.assertIn("inflated_anchor", blocked["Lupine Vest"]["flags"])
        self.assertGreater(blocked["Lupine Vest"]["paper_profit_g"], 0)
        rej = {r["item_name"]: r for r in res["rejected"]}
        self.assertEqual(rej["Lupine Vest"]["flag"], "inflated anchor")
        self.assertEqual(res["stats"]["rejection_reasons"].get("inflated anchor"), 1)
        self.assertEqual(res["stats"]["trap_blocked_count"], 1)

    def test_offline_shield_moves_blocked_candidate_and_builds_audit(self):
        latest = {
            "overnight_candidates": {"candidates": [
                {"item_id": 15018, "item_name": "Lupine Vest", "category": "cloth_leather", "is_commodity": False,
                 "buy_max_copper": 999, "relist_target_copper": 9183, "suggested_qty": 8, "est_net_profit_g": 6.18,
                 "sold_per_day": 61.6, "total_qty": 68, "auction_count": 68, "relist_duration": "12h"},
            ], "rejected": [], "stats": {"rejection_reasons": {}}},
            "expanded_market": [{"item_id": 15018, "name": "Lupine Vest", "category": "cloth_leather", "quality": "UNCOMMON",
                                 "market_value": 2278, "sold_per_day": 61.6, "bnet_min_buyout": 999, "bnet_median": 9562,
                                 "bnet_qty": 68, "bnet_auctions": 68, "bnet_qty_within_5pct": 8}],
            "deals": [
                {"item_id": 1602, "name": "Sickle Axe", "quality": "RARE", "quantity": 1, "unit_buyout": 89000, "buyout": 89000,
                 "market_value": 139414, "resale_unit": 138999, "sold_per_day": 12.5, "sellable_profit": 43049},
            ],
            "full_ah": {"enabled": True},
        }
        hist = {"version": 4, "dates": ["2026-12-28"], "items": {"1602": [[0, 136300, 139000, 5, 5]],
                                                                 "15018": [[0, 999, 9562, 68, 68]]}, "runs": []}
        ts = tf.build_trap_shield(latest, history=hist, catalog={}, now=NOW)
        self.assertEqual(latest["overnight_candidates"]["candidates"], [])
        self.assertEqual(latest["deals"], [])
        self.assertEqual(ts["blocked_count"], 2)
        by = {e["name"]: e for e in ts["blocked"]}
        self.assertEqual(by["Sickle Axe"]["section"], "deals")
        self.assertIn("Stale deal: listed 8.90g but live min 13.63g", by["Sickle Axe"]["reason"])
        self.assertEqual(by["Lupine Vest"]["paper_profit_g"], 6.18)
        self.assertEqual(ts["counts_by_flag"].get("stale_deal"), 1)
        self.assertIs(tf.ensure_trap_shield(latest), ts)  # stored block reused as is
        # re-running is idempotent (sections already checked)
        again = tf.build_trap_shield(copy.deepcopy(latest), history=hist, catalog={}, now=NOW)
        self.assertEqual(again["blocked_count"], 2)

    def test_quant_records_get_verdict_and_confidence_penalty(self):
        rec = {"strategy": "Flips", "obs": 28, "span_d": 14.0, "liq": {"score": 100}, "vol": {"pct": 0.0},
               "agree": [5, 5], "targets": {"buy": 3000, "sell": 3500}}
        base, _b, parts = quant_engine.confidence_from_record(rec, {})
        warned = {**rec, "trap": {"v": "warn", "penalty": 16}}
        score, band, parts2 = quant_engine.confidence_from_record(warned, {})
        self.assertEqual(score, base - 16)
        self.assertEqual(parts, parts2)
        latest = {"quant": {"strategies": {}, "items": {"1": dict(rec, name="Dreamfoil")}},
                  "expanded_market": [{"item_id": 1, "name": "Dreamfoil", "market_value": 3700, "sold_per_day": 1500.0,
                                       "bnet_min_buyout": 3000, "bnet_median": 3600, "bnet_qty": 600, "bnet_auctions": 40,
                                       "bnet_qty_within_5pct": 30}]}
        tf.build_trap_shield(latest, history={}, catalog={}, now=NOW)
        q = latest["quant"]["items"]["1"]
        self.assertIn(q["trap"]["v"], ("ok", "warn"))
        self.assertEqual(q["conf"], quant_engine.confidence_from_record(q, {})[0])


class TestGeminiIntegration(unittest.TestCase):
    def latest(self) -> dict:
        return {
            "overnight_candidates": {"candidates": [
                {"item_id": 13463, "item_name": "Dreamfoil", "relist_target_g": 0.37, "buy_max_g": 0.30,
                 "trap": {"v": "warn", "codes": ["volatility"], "reason": "High volatility 70%/day"}}]},
            "trap_shield": {"version": tf.TRAP_VERSION, "checked_count": 5, "blocked_count": 1, "warned_count": 1,
                            "counts_by_flag": {"inflated_anchor": 1},
                            "blocked": [{"item_id": 248690, "name": "Waylaid Crate: Earthly Expert Herbs", "section": "overnight",
                                         "verdict": "block", "flags": ["inflated_anchor"],
                                         "reason": "Inflated anchor: target 0.96g / median 1.00g vs market value 0.41g",
                                         "paper_profit_g": 7.42}],
                            "warned": [{"name": "Dreamfoil", "flags": ["volatility"]}]},
        }

    def test_prompt_includes_trap_flags_and_blocked_items(self):
        d = self.latest()
        prompt = "\n".join(tf.prompt_section(d))
        self.assertIn("TRAP SHIELD", prompt)
        self.assertIn("BLOCKED [overnight] Waylaid Crate: Earthly Expert Herbs: Inflated anchor", prompt)
        self.assertIn("Dreamfoil (volatility)", prompt)
        summary = analyze_with_gemini.build_summary({**d, "tracked_items": [], "history": {}}, max_bytes=20000)
        self.assertIn("HARD-BLOCKED items must NEVER appear", summary)
        self.assertIn("warn:volatility", summary)  # trap column of the overnight digest
        self.assertIn("TRAP SHIELD", analyze_with_gemini.AUDIT_CHECKLIST)

    def test_output_post_filter_excludes_blocked(self):
        d = self.latest()
        a = {
            "top_actions": [{"title": "Flip Waylaid Crate: Earthly Expert Herbs", "item_name": "Waylaid Crate: Earthly Expert Herbs",
                             "category": "flip"},
                            {"title": "Run Mooncloth 95h Cooldown", "item_name": "Mooncloth", "category": "cooldown"}],
            "flip_candidates": [{"item": "Waylaid Crate: Earthly Expert Herbs", "buy_below": "0.29g", "target_sell": "0.96g"}],
            "overnight_buy_before_bed": [
                {"item_name": "Waylaid Crate: Earthly Expert Herbs", "item_id": 248690, "buy_max_g": 0.29, "relist_target_g": 0.96, "suggested_qty": 12},
                {"item_name": "Dreamfoil", "item_id": 13463, "buy_max_g": 0.30, "relist_target_g": 0.45, "suggested_qty": 10, "confidence": "high"},
            ],
            "rejected_traps": [], "overnight_rejected_traps": [], "traps_rejected": 0,
        }
        out = tf.filter_analysis(a, d)
        blob = json.dumps({k: out[k] for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed")})
        self.assertNotIn("Earthly Expert Herbs", blob)
        self.assertEqual([x["item_name"] for x in out["top_actions"]], ["Mooncloth"])
        self.assertEqual(out["rejected_traps"][0]["risk_flag"], "overpriced_entry")
        self.assertIn("Trap Shield", out["rejected_traps"][0]["rejection_reason"])
        self.assertEqual(out["overnight_rejected_traps"][0]["item_name"], "Waylaid Crate: Earthly Expert Herbs")
        self.assertEqual({x["section"] for x in out["trap_filtered"]}, {"top_actions", "flip_candidates", "overnight_buy_before_bed"})
        dream = out["overnight_buy_before_bed"][0]
        self.assertEqual((dream["relist_target_g"], dream["paper_relist_target_g"], dream["confidence"]), (0.37, 0.45, "medium"))
        self.assertEqual(out["traps_rejected"], 1)
        self.assertEqual(tf.filter_analysis(out, d)["trap_filtered"], out["trap_filtered"])  # idempotent

    def test_apply_trap_shield_refills_empty_top_actions(self):
        d = self.latest()
        d.update({"tracked_items": [{"key": "felcloth", "name": "Felcloth", "price": 11808},
                                    {"key": "mooncloth", "name": "Mooncloth", "price": 381498}],
                  "cooldown_margins": {"mooncloth": {"current_net": 330000}}, "crafting": {"alchemy": []}})
        a = {"top_actions": [{"title": "Flip Waylaid Crate: Earthly Expert Herbs", "item_name": "Waylaid Crate: Earthly Expert Herbs"}]}
        out = analyze_with_gemini.apply_trap_shield(a, d)
        self.assertNotIn("Earthly", json.dumps(out["top_actions"]))
        self.assertTrue(out["top_actions"])
        self.assertEqual(out["top_actions"][0]["category"], "cooldown")


class TestScorecardRealisticGrading(unittest.TestCase):
    def call(self, **kw) -> dict:
        c = {"call_id": "x", "category": "flip", "item_id": 250955, "item_name": "Potion of Beast Slaying",
             "max_buy_copper": 1300, "target_sell_copper": 3000, "status": "open", "ever_hit_buy": True,
             "created_at_utc": "2026-12-27T00:00:00Z", "expires_at_utc": "2027-01-03T00:00:00Z",
             "min_observed_copper": 1300, "max_observed_copper": 1300, "max_after_buy_copper": 1300}
        c.update(kw)
        return c

    def latest(self, price, median, p10=None, mn=None) -> dict:
        return {"expanded_market": [{"item_id": 250955, "name": "Potion of Beast Slaying", "price": price,
                                     "median_unit": median, "p10_unit": p10 or price, "min_unit": mn or price}]}

    def test_median_touch_is_not_a_hit(self):
        sc = {"calls": [self.call()]}
        scorecard.grade_open_calls(sc, self.latest(price=1300, median=5000), now=NOW)
        c = sc["calls"][0]
        self.assertEqual(c["status"], "open")
        self.assertEqual(c["max_observed_copper"], 5000)  # raw high kept for transparency
        self.assertEqual(c["max_realistic_after_buy_copper"], 1300)
        self.assertEqual(c["grading"], scorecard.REALISTIC_GRADING)

    def test_realistic_price_reaching_target_is_a_hit(self):
        sc = {"calls": [self.call()]}
        scorecard.grade_open_calls(sc, self.latest(price=3050, median=3100, p10=3050, mn=2990), now=NOW)
        c = sc["calls"][0]
        self.assertEqual((c["status"], c["grade_reason"]), ("hit", "target_hit"))

    def test_historical_median_hits_are_annotated_not_rewritten(self):
        old = self.call(status="hit", grade_reason="target_hit", last_price_copper=1300, max_observed_copper=5000,
                        theoretical_net_roi_pct=119.2)
        sc = {"calls": [old]}
        scorecard.grade_open_calls(sc, self.latest(price=1300, median=5000), now=NOW)
        c = sc["calls"][0]
        self.assertEqual((c["status"], c["theoretical_net_roi_pct"]), ("hit", 119.2))
        self.assertTrue(c["median_touch_suspect"])
        self.assertEqual(scorecard.compute_summary(sc["calls"])["median_touch_suspect_hits"], 1)


class TestTrapShieldUi(unittest.TestCase):
    def latest(self) -> dict:
        return {
            "generated_at_ct": "2026-12-28 08:41 CST", "as_of_ct": "2026-12-28 08:40 CST",
            "tracked_items": [], "expanded_market": [], "history": {}, "cycle_metrics": {}, "cooldown_margins": {},
            "crafting": {"alchemy": [], "tailoring": []},
            "movers": {"h24": {"risers": [], "fallers": []}, "d7": {"risers": [], "fallers": []}},
            "deals": [{"item_id": 7, "name": "Cheap Beer", "quantity": 21, "buyout": 10479, "unit_buyout": 499,
                       "market_value": 763, "sold_per_day": 48.1, "discount_pct": 34.6, "sellable_profit": 2907,
                       "trap": {"v": "ok", "codes": [], "reason": "Trap-checked: no trap found"}}],
            "deals_trap_checked": True, "deals_removed": [{"name": "Sickle Axe"}],
            "overnight_candidates": {"buy_window_ct": "10 PM", "sell_window_ct": "AM", "bankroll_g": 250,
                                     "stats": {"overnight_allocation_g": 150.0}, "candidates": [
                {"item_id": 13463, "item_name": "Dreamfoil", "buy_max_g": 0.30, "relist_target_g": 0.37, "suggested_qty": 10,
                 "max_budget_g": 3.0, "est_net_profit_g": 0.52, "confidence": "high", "fits_overnight_budget": True,
                 "trap": {"v": "ok", "codes": [], "reason": "Trap-checked: no trap found", "net_g": 0.52,
                          "wall": {"units": 40, "gold_g": 12.5, "days": 0.1, "est": False}, "spd": 400.0}},
                {"item_id": 8391, "item_name": "Snickerfang Jowl", "buy_max_g": 0.09, "relist_target_g": 0.17, "suggested_qty": 19,
                 "max_budget_g": 1.67, "est_net_profit_g": 1.45, "confidence": "medium", "fits_overnight_budget": True,
                 "trap": {"v": "warn", "codes": ["volatility"], "reason": "High volatility 112%/day"}},
            ]},
            "trap_shield": {"version": tf.TRAP_VERSION, "generated_at_ct": "2026-12-28 08:41 CST", "mode": "fetch",
                            "checked_count": 9, "blocked_count": 2, "warned_count": 1,
                            "counts_by_flag": {"supply_wall": 1, "stale_deal": 1},
                            "blocked": [
                                {"item_id": 248690, "name": "<b>Earthly</b> Herbs", "section": "overnight", "verdict": "block",
                                 "flags": ["supply_wall"], "reason": "Supply wall: 280 units / 412g below target", "paper_profit_g": 7.42},
                                {"item_id": 1602, "name": "Sickle Axe", "section": "deals", "verdict": "block",
                                 "flags": ["stale_deal"], "reason": "Stale deal: listed 8.90g but live min 13.63g", "paper_profit_g": 4.3}],
                            "warned": []},
        }

    def test_badges_audit_section_and_escaping(self):
        d = self.latest()
        a = {"status": "live", "market_verdict": {"top_play_now": "Test"}, "overnight_buy_before_bed": [],
             "flip_candidates": [{"item": "Snickerfang Jowl", "buy_below": "0.09g", "target_sell": "0.17g"}]}
        page = build_dashboard.build_html(d, a, {})
        self.assertIn("✓ Trap-checked", page)
        self.assertIn("⚠ volatility", page)
        self.assertIn("wall 40u / 12.5g below target", page)
        self.assertIn("net after cut + deposits +0.52g", page)
        self.assertIn('id="trap-shield"', page)
        self.assertIn("Traps Filtered Out (2)", page)
        self.assertIn("Supply wall: 280 units / 412g below target", page)
        self.assertIn("Stale deal: listed 8.90g but live min 13.63g", page)
        self.assertIn("1 removed by Trap Shield", page)
        self.assertNotIn("<b>Earthly</b>", page)
        self.assertIn("&lt;b&gt;Earthly&lt;/b&gt; Herbs", page)
        payload = build_dashboard.unpack(json.loads(re.search(r'<script id="payload" type="application/json">(.*?)</script>', page, re.S).group(1)))
        self.assertEqual(payload["deals"][0]["tv"], "ok")
        self.assertIn("function trapHTML(id)", build_dashboard.JS)

    def test_no_shield_block_renders_nothing_extra(self):
        d = self.latest()
        d.pop("trap_shield")
        self.assertNotIn('id="trap-shield"', build_dashboard.build_html(d, {"status": "live"}, {}))


if __name__ == "__main__":
    unittest.main()
