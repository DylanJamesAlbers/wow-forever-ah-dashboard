#!/usr/bin/env python3
"""Trap Shield tests (scripts/trap_filters.py + its integrations). Synthetic fixtures only; no network.

    python3 -m unittest discover -s scripts -p 'test_trap_filters.py'
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_with_gemini  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402
import flip_setups  # noqa: E402
import highlights  # noqa: E402
import pure_flip  # noqa: E402
import quant_engine  # noqa: E402
import scorecard  # noqa: E402
import trap_filters as tf  # noqa: E402

NOW = datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)
NODE = shutil.which("node")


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


def boe(**kw) -> dict:
    """A random-suffix BoE green without a Forever AH market value (only an hourly sold/day estimate)."""
    base = facts(name="Sentinel Girdle", category="cloth_leather", quality="UNCOMMON", is_commodity=False,
                 vendor_sell=2076, market_value=None, spd=66.1, chg_7d=[5.0], chg_24h=None, vol_pct=None,
                 min_buyout=2400, p10=2400, p25=7692, median=10649, total_qty=68, auctions=68, qty5=9, qty15=10,
                 book=[[2400, 9], [2450, 1], [3500, 1], [6660, 1], [6900, 1], [7000, 1], [7500, 1], [7800, 1],
                       [7849, 1], [8000, 1], [8600, 4], [8686, 1]], book_complete=False)
    base.update(kw)
    return base


class TestBimodalAndCrashAnchors(unittest.TestCase):
    def test_cluster_break_picks_largest_gap_below_limit(self):
        girdle = boe()["book"]
        self.assertEqual(tf.cluster_break(girdle), (3500, 11, 6660))  # 1.90x beats the 2450 -> 3500 1.43x jump
        self.assertEqual(tf.cluster_break(girdle, below=3000), (2450, 10, 3500))
        self.assertIsNone(tf.cluster_break([[1544, 2], [1600, 1], [1989, 1], [2544, 2], [3000, 1]]))  # smooth ladder
        self.assertIsNone(tf.cluster_break([[2400, 9]]))
        self.assertIsNone(tf.cluster_break(None))

    def test_bimodal_boe_without_market_value_anchors_to_cheap_cluster(self):
        # Sentinel Girdle: p25 x 1.08 = 8307 sits in the expensive cluster; 10 cheap units never reach it
        price, src = tf.realistic_price(boe())
        self.assertEqual((price, src), (3500, "cheap cluster"))
        res = tf.evaluate_flip(boe(), 2400, 9800, 10, section="overnight")
        self.assertEqual(res["verdict"], "block")
        self.assertIn("inflated_anchor", codes(res, "block"))
        self.assertIn("vs cheap cluster 0.35g", res["reason"])
        # Sentinel Shoulders: tight cheap cluster up to 4999, then 7076+ -> capped near it, still a (warned) pick
        sh = boe(name="Sentinel Shoulders", vendor_sell=1000, spd=63.0, min_buyout=3775, p25=7645, median=10300,
                 total_qty=76, auctions=76, qty5=15, qty15=15,
                 book=[[3775, 2], [3776, 4], [3777, 4], [3779, 1], [3780, 2], [3839, 1], [4999, 1], [7076, 1],
                       [7129, 1], [7305, 1], [7802, 1], [8098, 2]])
        res2 = tf.evaluate_flip(sh, 3775, 9892, 14, section="overnight")
        self.assertEqual(res2["verdict"], "warn")
        self.assertEqual(res2["realistic_target"], int(4999 * tf.UNDERCUT))
        self.assertIn("inflated_anchor", codes(res2, "warn"))
        self.assertGreater(res2["net_unit"], 0)
        # Archer's Boots: the two cheap units are the whole cheap cluster -> no flip
        ab = boe(name="Archer's Boots", min_buyout=2897, p25=8820, median=12098, total_qty=41, auctions=41,
                 book=[[2897, 1], [2898, 1], [6900, 2], [7000, 2], [7999, 1], [8000, 2]])
        self.assertEqual(tf.evaluate_flip(ab, 2897, 11368, 2, section="overnight")["verdict"], "block")
        # Scaled Leather Headband: cheap cluster top == buy
        hb = boe(min_buyout=10000, p25=29400, median=44177, book=[[10000, 3], [16069, 1], [16078, 1], [17099, 2]])
        res3 = tf.evaluate_flip(hb, 10000, 44177, 3, section="overnight")
        self.assertTrue(res3["reason"].startswith("Realistic price 1.00g (cheap cluster)"))

    def test_cluster_cap_never_applies_to_commodities_or_market_value_items(self):
        # A fungible commodity with a cheap cluster is a genuine snipe: the p25 anchor stands
        snipe = facts(market_value=None, p25=5000, median=6000, min_buyout=2000,
                      book=[[2000, 5], [5000, 200], [5100, 300]])
        self.assertEqual(tf.realistic_price(snipe), (5400, "book p25×1.08"))
        # Gear with a Forever AH market value keeps it (Devout Gloves shape)
        gloves = boe(market_value=50810, p25=30000, median=52000, book=[[24000, 8], [37500, 1], [53799, 1]])
        self.assertEqual(tf.realistic_price(gloves), (50810, "market value"))
        # Smooth gear ladder: no gap, the p25 anchor stands
        smooth = boe(book=[[2400, 2], [2600, 2], [2900, 3], [3300, 2], [3800, 2]], p25=3000)
        self.assertEqual(tf.realistic_price(smooth)[1], "book p25×1.08")

    def test_market_value_after_a_crash_is_capped_by_the_live_book(self):
        # Snickerfang Jowl: market value 17.65s lags a -64% day; 333 units sit at 8.50s
        jowl = facts(name="Snickerfang Jowl", category="other", market_value=1765, p10=850, p25=1818, median=1818,
                     min_buyout=850, total_qty=3029, auctions=150, qty5=421, qty15=421, spd=3124.8, chg_24h=-63.8,
                     chg_7d=[314.0], book=[[850, 333], [879, 26], [880, 62], [980, 108], [990, 20], [998, 1], [999, 55],
                                           [1000, 8], [1080, 3], [1222, 12], [1249, 25], [1250, 8]], book_complete=False)
        price, src = tf.realistic_price(jowl)
        self.assertEqual(src, "post-crash book VWAP×1.08")
        self.assertEqual(price, int(round(tf.depth_weighted_price(jowl["book"], total_qty=3029) * 1.08)))
        self.assertLess(price, 1100)
        res = tf.evaluate_flip(jowl, 850, 1924, 421, section="overnight")
        self.assertEqual(res["realistic_target"], int(price * tf.UNDERCUT))
        # An ordinary dip (Waylaid Crate: Expert Parts, 24h -8.6%) keeps its market value anchor and passes
        parts = facts(name="Waylaid Crate: Expert Parts", category="consumables", market_value=4100, p10=3820, p25=3835,
                      median=4200, min_buyout=3018, total_qty=1138, auctions=102, qty5=67, qty15=67, spd=1007.9,
                      chg_24h=-8.6, chg_7d=[-8.6],
                      book=[[3018, 3], [3118, 27], [3120, 3], [3130, 11], [3131, 1], [3132, 13], [3134, 9], [3633, 1],
                            [3820, 47], [3821, 131], [3822, 1], [3835, 502]])
        self.assertEqual(tf.realistic_price(parts), (4100, "market value"))
        ok = tf.evaluate_flip(parts, 3018, 4059, 67, section="overnight")
        self.assertEqual(ok["verdict"], "ok")
        self.assertEqual(ok["realistic_target"], 4059)  # paper target already below the market value: kept

    def test_good_commodity_picks_are_not_over_blocked(self):
        fabrics = facts(name="Waylaid Crate: Journeyman Fabrics", category="consumables", market_value=7844, p10=7454,
                        p25=7500, median=7900, min_buyout=6499, total_qty=572, auctions=81, qty5=43, qty15=60, spd=514.8,
                        chg_24h=-5.0, book=[[6499, 4], [6500, 29], [6599, 1], [6600, 1], [6699, 1], [6700, 2], [6800, 4],
                                            [6819, 1], [6898, 3], [6969, 1], [6995, 2], [6998, 1]], book_complete=False)
        cyl = facts(name="Inlaid Mithril Cylinder", category="metals", market_value=12303, p10=10594, p25=12494,
                    median=12575, min_buyout=10594, total_qty=165, auctions=28, qty5=30, qty15=30, spd=292.1,
                    book=[[10594, 30], [12494, 32], [12495, 18], [12497, 4], [12498, 25], [12573, 3], [12574, 2],
                          [12575, 3], [12579, 1], [12580, 18], [13080, 5], [19200, 12]], book_complete=False)
        for f, buy, paper, qty, mv in ((fabrics, 6499, 8385, 43, 7844), (cyl, 10594, 12247, 30, 12303)):
            res = tf.evaluate_flip(f, buy, paper, qty, section="overnight")
            self.assertIn(res["verdict"], ("ok", "warn"), f["name"])
            self.assertGreaterEqual(res["realistic_target"], int(min(mv, paper) * tf.UNDERCUT) - 1, f["name"])
            self.assertGreater(res["net_unit"], 0)

    def test_boe_with_unknown_sold_per_day_blocks_overnight_only(self):
        cloak = boe(name="Scaled Cloak", spd=None, min_buyout=1544, p25=4537, median=5000,
                    book=[[1544, 2], [1600, 1], [1670, 1], [1989, 1], [2544, 2], [3000, 1], [3044, 1], [3200, 2]])
        res = tf.evaluate_flip(cloak, 1544, 4900, 3, section="overnight")
        self.assertEqual(res["verdict"], "block")
        self.assertEqual(res["reason"], "Illiquid BoE: sold/day unknown")
        self.assertIn("illiquid", codes(tf.evaluate_flip(cloak, 1544, 4900, 1, section="flips"), "warn"))
        herb = tf.evaluate_flip(facts(spd=None), 3000, 3500, 1, section="overnight")
        self.assertIn("illiquid", codes(herb, "warn"))
        self.assertNotIn("illiquid", codes(herb, "block"))

    def test_offline_recheck_of_stored_picks_does_not_modify_them(self):
        stored = {"item_id": 7448, "item_name": "Sentinel Girdle", "category": "cloth_leather", "is_commodity": False,
                  "buy_max_copper": 2400, "relist_target_copper": 8307, "paper_target_copper": 9800, "suggested_qty": 10,
                  "sold_per_day": 66.1, "total_qty": 68, "auction_count": 68, "relist_duration": "12h",
                  "trap": {"v": "warn", "codes": ["illiquid"], "reason": "BoE gear: 66 sold/day"}}
        crate = {"item_id": 248710, "item_name": "Waylaid Crate: Expert Parts", "category": "consumables",
                 "is_commodity": True, "buy_max_copper": 3018, "relist_target_copper": 3758, "paper_target_copper": 4059,
                 "suggested_qty": 67, "sold_per_day": 1007.9, "total_qty": 1138, "auction_count": 102,
                 "relist_duration": "12h", "trap": {"v": "ok"}}
        latest = {
            "overnight_candidates": {"candidates": [stored, crate], "trap_checked": True},
            "expanded_market": [
                {"item_id": 7448, "name": "Sentinel Girdle", "category": "cloth_leather", "quality": "UNCOMMON",
                 "vendor_sell": 2076, "bnet_min_buyout": 2400, "bnet_median": 10649, "bnet_qty": 68, "bnet_auctions": 68},
                {"item_id": 248710, "name": "Waylaid Crate: Expert Parts", "category": "consumables", "market_value": 4100,
                 "p10_unit": 3820, "sold_per_day": 1007.9, "change_24h_pct": -8.6, "bnet_min_buyout": 3018,
                 "bnet_median": 3835, "bnet_qty": 1138, "bnet_auctions": 102, "bnet_qty_within_5pct": 67},
            ],
            "trap_shield": {"books": {"7448": tf.encode_book(boe()["book"]),
                                      "248710": "3018x3 3118x27 3120x3 3130x11 3131x1 3132x13 3134x9 3633x1 3820x47 3821x131 3822x1 3835x502"}},
        }
        before = copy.deepcopy(latest)
        out = {c["item_name"]: r for c, r in tf.recheck_overnight(latest, tf.MarketIndex(latest, history={}, catalog={}))}
        self.assertEqual(latest, before)
        self.assertEqual(out["Sentinel Girdle"]["verdict"], "block")
        self.assertEqual(out["Sentinel Girdle"]["realistic_src"], "cheap cluster")
        self.assertEqual(out["Waylaid Crate: Expert Parts"]["verdict"], "ok")
        # A kept pick whose realistic net misses the fetch screener minimums (8% ROI) is reported as blocked
        crate["paper_target_copper"] = 3300
        thin = {c["item_name"]: r for c, r in tf.recheck_overnight(latest, tf.MarketIndex(latest, history={}, catalog={}))}
        self.assertEqual(thin["Waylaid Crate: Expert Parts"]["verdict"], "block")
        self.assertIn("after cut + deposits", thin["Waylaid Crate: Expert Parts"]["reason"])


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

    def test_screener_blocks_bimodal_boe_without_market_value(self):
        agg, cat, fah = overnight_agg()
        agg[15018].update(p25=9000, book=[[999, 8], [1010, 2], [9000, 20], [9500, 38]], book_complete=True)
        del fah[15018]["market_value"]  # only the book: p25 x 1.08 would sit in the ~9g cluster
        hist: dict = {}
        for day in ("2026-12-20", "2026-12-21", "2026-12-22"):
            hist = bnet_ah.update_full_ah_history(hist, {15018: {**agg[15018], "min_buyout": 9000}, 13463: {**agg[13463], "min_buyout": 3800}},
                                                  snapshot_date=day)
        res = bnet_ah.screen_overnight_candidates(agg, hist, cat, forever_ah_by_id=fah,
                                                  now_ct=datetime(2026, 12, 23, 23, 30, tzinfo=bnet_ah.CT))
        self.assertEqual([c["item_name"] for c in res["candidates"]], ["Dreamfoil"])
        blocked = {b["name"]: b for b in res["trap_blocked"]}
        self.assertIn("vs cheap cluster 0.10g", blocked["Lupine Vest"]["reason"])
        self.assertEqual(blocked["Lupine Vest"]["realistic_target_g"], 0.1)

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
        # The trap layer alone leaves the cooldown play; the pure-flip layer every pipeline runs next removes it
        pure_flip.apply(out, d)
        self.assertNotIn("Mooncloth", json.dumps(out["top_actions"]))
        self.assertEqual(out["pure_flip"]["items"][0], {"s": "top_actions", "i": "Mooncloth", "r": "cooldown"})

    def test_apply_trap_shield_refills_empty_top_actions(self):
        d = self.latest()
        d.update({"tracked_items": [{"key": "felcloth", "name": "Felcloth", "price": 11808},
                                    {"key": "mooncloth", "name": "Mooncloth", "price": 381498}],
                  "cooldown_margins": {"mooncloth": {"current_net": 330000}}, "crafting": {"alchemy": []}})
        a = {"top_actions": [{"title": "Flip Waylaid Crate: Earthly Expert Herbs", "item_name": "Waylaid Crate: Earthly Expert Herbs"}]}
        out = analyze_with_gemini.apply_trap_shield(a, d)
        self.assertNotIn("Earthly", json.dumps(out["top_actions"]))
        self.assertTrue(out["top_actions"])
        # Pure-flip rule: the refill is never a cooldown craft. Without data-backed flips it is the "hold gold" action.
        self.assertNotIn("Mooncloth", json.dumps(out["top_actions"]))
        self.assertEqual(out["top_actions"][0]["category"], "timing")
        self.assertEqual(out["top_actions"][0]["title"], pure_flip.HOLD_ACTION["title"])
        # ... and with a Dreamfoil overnight pick backed by 7 days of data, the refill is that flip.
        d["overnight_candidates"]["candidates"][0].update(
            {"buy_max_copper": 3000, "relist_target_copper": 3700, "suggested_qty": 40, "est_net_profit_g": 2.06,
             "sold_per_day": 400.0, "fits_overnight_budget": True})
        d["quant"] = {"items": {"13463": {"name": "Dreamfoil", "obs": 20, "days": 7, "med7": 3800, "n7": 7,
                                          "liq": {"sold_per_day": 400.0}}}}
        out = analyze_with_gemini.apply_trap_shield({"top_actions": [{"title": "Mooncloth 95h CD", "category": "cooldown"}]}, d)
        self.assertEqual([(x["category"], x["item_name"]) for x in out["top_actions"]], [("flip", "Dreamfoil")])
        self.assertEqual(out["pure_flip"]["removed"], {"cooldown": 1})


class TestScorecardRealisticGrading(unittest.TestCase):
    """Phase 2 replaced the touch-based grade with the honest one (test_flip_phase2.TestHonestScorecard covers the fair
    win / loss rules): a touch of the target -- listing median or realistic price -- is never a hit by itself; old touch
    grades are kept, labelled, under legacy_touch. These keep the observation-tracking checks."""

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

    def grade(self, sc, latest):
        import honest_grade  # noqa: PLC0415
        return scorecard.grade_open_calls(sc, latest, now=NOW, market=honest_grade.Market({}, {}), vendor={})

    def test_median_touch_is_not_a_hit(self):
        sc = {"calls": [self.call()]}
        self.grade(sc, self.latest(price=1300, median=5000))
        c = sc["calls"][0]
        self.assertEqual(c["status"], "open")
        self.assertEqual(c["max_observed_copper"], 5000)  # raw high kept for transparency
        self.assertEqual(c["max_realistic_after_buy_copper"], 1300)
        self.assertEqual(c["grading"], scorecard.HONEST_GRADING)

    def test_realistic_touch_alone_is_not_a_hit(self):
        """Replaced behaviour: the old grader called this a hit (realistic price >= target once)."""
        sc = {"calls": [self.call()]}
        self.grade(sc, self.latest(price=3050, median=3100, p10=3050, mn=2990))
        c = sc["calls"][0]
        self.assertNotEqual(c["status"], "hit")
        self.assertEqual(c["max_realistic_after_buy_copper"], 3050)

    def test_historical_touch_hits_are_kept_as_legacy(self):
        """Replaced behaviour: old touch hits are no longer kept as hits; they move to legacy_touch (labelled)."""
        old = self.call(status="hit", grade_reason="target_hit", last_price_copper=1300, max_observed_copper=5000,
                        theoretical_net_roi_pct=119.2)
        sc = {"calls": [old]}
        self.grade(sc, self.latest(price=1300, median=5000))
        c = sc["calls"][0]
        self.assertEqual((c["legacy_touch"]["status"], c["legacy_touch"]["theoretical_net_roi_pct"]), ("hit", 119.2))
        self.assertTrue(c["legacy_touch"]["median_touch_suspect"])
        self.assertNotEqual(c["status"], "hit")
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
        page = build_dashboard.build_html(d, a, {}, track=flip_setups.proven_table())  # rows render as PROVEN picks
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


# =========================================================================== Trap Shield v2


def bards_gloves(**kw) -> dict:
    """Bard's Gloves (random-suffix green, 2026-12-28 book): 16 cheap units 3.66s-4.35s, then a >2x gap to the
    better suffixes at 10.50s+; no Forever AH market value, the listing median sits in the expensive cluster."""
    base = boe(name="Bard's Gloves", item_id=6554, vendor_sell=229, spd=180.0, min_buyout=366, p10=None, p25=None,
               median=3200, total_qty=131, auctions=131, qty5=None, qty15=None, chg_7d=[21.74], vol_pct=25.5,
               book=[[366, 4], [367, 1], [368, 2], [375, 3], [390, 1], [391, 1], [399, 1], [435, 3], [1050, 2],
                     [1200, 1], [1450, 3], [1489, 2]])
    base.update(kw)
    return base


def essence_of_air(**kw) -> dict:
    """Essence of Air (2026-12-28): a deep, fast commodity whose realistic (p25 x 1.08) target leaves ~5.6% ROI."""
    base = facts(name="Essence of Air", item_id=7082, category="elementals", quality="UNCOMMON", is_commodity=None,
                 vendor_sell=400, min_buyout=4318, p10=4318, p25=4548, median=5300, total_qty=2406, auctions=139,
                 qty5=478, qty15=None, market_value=None, spd=3052.15, chg_7d=[-17.15], chg_24h=None, vol_pct=None,
                 book=[[4318, 294], [4319, 84], [4324, 23], [4325, 32], [4425, 10], [4445, 3], [4446, 25], [4447, 7],
                       [4547, 5], [4548, 23], [4549, 20], [4550, 9]], book_complete=False)
    base.update(kw)
    return base


def heavy_thorium_ore(**kw) -> dict:
    """Heavy Thorium Ore (2026-12-28): no book, sold/day unknown, but 187 auctions / 1,324 units listed."""
    base = facts(name="Heavy Thorium Ore", item_id=248815, category="metals", is_commodity=None, vendor_sell=None,
                 min_buyout=2699, p10=None, p25=None, median=3058, total_qty=1324, auctions=187, qty5=180, qty15=None,
                 book=None, market_value=None, spd=None, chg_7d=[], chg_24h=None, vol_pct=None)
    base.update(kw)
    return base


def snickerfang_jowl(**kw) -> dict:
    """Snickerfang Jowl (2026-12-28): Forever AH market value 17.65s lagging a -63.8% day; 333 units at 8.50s."""
    base = facts(name="Snickerfang Jowl", item_id=8391, category="other", market_value=1765, p10=850, p25=1818,
                 median=1818, min_buyout=850, total_qty=3029, auctions=150, qty5=421, qty15=421, spd=3124.8,
                 chg_24h=-63.8, chg_7d=[314.0],
                 book=[[850, 333], [879, 26], [880, 62], [980, 108], [990, 20], [998, 1], [999, 55], [1000, 8],
                       [1080, 3], [1222, 12], [1249, 25], [1250, 8]], book_complete=False)
    base.update(kw)
    return base


def overnight(f: dict, buy: int, paper: int, qty: int) -> dict:
    """The fetch screener's decision for one pick: evaluate_flip + the screener minimums on the realistic numbers."""
    res = tf.evaluate_flip(f, buy, paper, qty, section="overnight", budget_copper=tf.BANKROLL_G * tf.PER_ITEM_BUDGET_PCT * 10000)
    return tf.apply_screen_minimums(f, res, paper)


class TestV2SuffixClusterAnchor(unittest.TestCase):
    """(a) random-suffix BoE: the realistic price anchors to the cheap suffix cluster, not the expensive one."""

    def test_bards_gloves_realistic_price_is_the_cheap_cluster_top(self):
        f = bards_gloves()
        self.assertEqual(tf.cluster_break(f["book"], below=3200), (435, 16, 1050))
        price, src = tf.realistic_price(f)
        self.assertEqual((price, src), (435, "cheap cluster"))
        # the anchor it replaces: the listing median (32s) sits among the better suffixes the cheap units never reach
        self.assertLess(price * 2, min(p for p, _q in f["book"] if p > 435))
        self.assertEqual(tf.realistic_price(bards_gloves(is_commodity=True)), (3200, "median"))  # not gear: no guard

    def test_bards_gloves_overnight_pick_at_the_paper_target_is_blocked(self):
        # the v1 screener kept it: buy 3.66s -> relist 18.61s (paper 30.73s); the cheap cluster tops out at 4.35s
        res = overnight(bards_gloves(), 366, 3073, 10)
        self.assertEqual(res["verdict"], "block")
        self.assertEqual(codes(res, "block"), {"inflated_anchor"})
        self.assertIn("vs cheap cluster 0.04g", res["reason"])
        self.assertLessEqual(res["realistic_target"], 435)
        self.assertLess(res["net_total_g"], 0.05)  # 10 gloves at the cheap-cluster price barely beat the 5% cut

    def test_flip_target_inside_the_cheap_cluster_is_kept_and_capped(self):
        # a flip target between the cheap and the expensive suffixes is capped at the cluster top, never raised
        res = tf.evaluate_flip(bards_gloves(), 366, 800, 1, section="flips")
        self.assertNotEqual(res["realistic_src"], "listing median")
        self.assertLessEqual(res["realistic_target"], 435)
        smooth = bards_gloves(book=[[366, 4], [400, 3], [440, 3], [480, 2], [520, 2], [560, 2]])  # no suffix gap
        self.assertIsNone(tf.cluster_break(smooth["book"], below=3200))
        self.assertNotEqual(tf.realistic_price(smooth)[1], "cheap cluster")


class TestV2PostCrashAnchor(unittest.TestCase):
    """(b) a stale market value lagging a crash is capped by the live post-crash book."""

    def test_snickerfang_market_value_is_capped_by_the_post_crash_book(self):
        f = snickerfang_jowl()
        price, src = tf.realistic_price(f)
        self.assertEqual(src, "post-crash book VWAP×1.08")
        self.assertLess(price, f["market_value"] * 0.65)  # 17.65s market value vs the ~10s the book supports
        self.assertGreaterEqual(price, f["min_buyout"])

    def test_the_cap_needs_both_a_crash_and_a_book(self):
        self.assertEqual(tf.realistic_price(snickerfang_jowl(chg_24h=-20.0)), (1765, "market value"))  # ordinary dip
        self.assertEqual(tf.realistic_price(snickerfang_jowl(chg_24h=None)), (1765, "market value"))
        self.assertEqual(tf.realistic_price(snickerfang_jowl(book=None)), (1765, "market value"))  # no book: nothing to cap with

    def test_crashed_pick_is_not_kept_at_the_stale_target(self):
        # stored v1 pick: buy 8.50s -> relist 17.29s (paper 19.24s) x421; the post-crash book does not support it
        res = overnight(snickerfang_jowl(), 850, 1924, 421)
        self.assertEqual(res["verdict"], "block")
        self.assertLess(res["realistic_target"], 1100)
        self.assertIn("falling_knife", codes(res))  # a crash disqualifies the thin-margin re-admission too
        self.assertFalse(tf.is_deep_liquid_commodity(snickerfang_jowl(), res))

    def test_v1_snapshot_upgrade_moves_the_crashed_pick_to_blocked(self):
        latest = {
            "overnight_candidates": {"trap_checked": True, "candidates": [
                {"item_id": 8391, "item_name": "Snickerfang Jowl", "category": "other", "is_commodity": True,
                 "buy_max_copper": 850, "buy_max_g": 0.09, "relist_target_copper": 1729, "relist_target_g": 0.17,
                 "paper_target_copper": 1924, "suggested_qty": 421, "max_budget_g": 35.78, "est_net_profit_g": 2.79,
                 "sold_per_day": 3124.8, "total_qty": 3029, "auction_count": 150, "relist_duration": "12h",
                 "fits_overnight_budget": True, "trap": {"v": "ok"}}],
                "trap_blocked": [], "rejected": [], "stats": {"rejection_reasons": {}, "overnight_allocation_g": 150.0}},
            "expanded_market": [{"item_id": 8391, "name": "Snickerfang Jowl", "category": "other", "market_value": 1765,
                                 "sold_per_day": 3124.8, "change_24h_pct": -63.8, "change_7d_pct": 314.0,
                                 "bnet_min_buyout": 850, "bnet_median": 1818, "bnet_qty": 3029, "bnet_auctions": 150,
                                 "bnet_qty_within_5pct": 421}],
            "trap_shield": {"version": 1, "blocked": [], "books": {"8391": tf.encode_book(snickerfang_jowl()["book"])}},
        }
        ts = tf.ensure_trap_shield(latest, history={}, catalog={})
        oc = latest["overnight_candidates"]
        self.assertEqual(ts["version"], tf.TRAP_VERSION)
        self.assertEqual(ts["upgrade"]["moved"], ["Snickerfang Jowl"])
        self.assertEqual(oc["candidates"], [])
        blocked = {b["name"]: b for b in oc["trap_blocked"]}
        self.assertLess(blocked["Snickerfang Jowl"]["realistic_target_g"], 0.11)
        self.assertEqual(blocked["Snickerfang Jowl"]["paper_target_g"], 0.19)
        self.assertEqual(sum(oc["stats"]["rejection_reasons"].values()), 1)


class TestV2ThinMarginDowngrade(unittest.TestCase):
    """(c) deep liquid commodities: thin realistic margin is a soft thin_margin warning, never inflated_anchor."""

    def test_essence_of_air_is_kept_with_a_thin_margin_warning(self):
        res = overnight(essence_of_air(), 4318, 5090, 127)
        self.assertEqual(res["verdict"], "warn")
        self.assertTrue(res["thin_margin"])
        self.assertIn("thin_margin", codes(res, "warn"))
        self.assertNotIn("inflated_anchor", codes(res))
        self.assertLess(res["realistic_target"], 5090)  # capped at the realistic price, not the paper target
        roi = res["net_unit"] / 4318 * 100
        self.assertTrue(tf.THIN_MARGIN_MIN_ROI_PCT <= roi < tf.SCREEN_MIN_ROI_PCT, roi)
        self.assertGreater(res["penalty"] if "penalty" in res else res["conf_penalty"], 0)

    def test_heavy_thorium_ore_with_unknown_sold_per_day_is_kept_on_book_depth(self):
        res = overnight(heavy_thorium_ore(), 2699, 3200, 180)
        self.assertEqual(res["verdict"], "warn")
        self.assertEqual(codes(res, "block"), set())
        self.assertIn("thin_margin", codes(res, "warn"))
        self.assertIn("sold/d unknown", res["reason"])

    def test_thin_illiquid_gear_or_too_thin_margins_still_block(self):
        cases = {
            "thin book": essence_of_air(auctions=12, total_qty=150, qty5=60),
            "slow seller": essence_of_air(spd=40.0),
            "unknown rate, shallow book": heavy_thorium_ore(auctions=30, total_qty=300),
            "BoE gear": boe(),
        }
        for label, f in cases.items():
            with self.subTest(label):
                buy = int(f["min_buyout"])
                res = overnight(f, buy, int(buy * 1.2), 10)
                self.assertEqual(res["verdict"], "block", res["reason"])
                self.assertFalse(res.get("thin_margin"))
        # deep and liquid, but the realistic margin is below the 4% floor: a thin_margin block (not inflated anchor)
        res = overnight(essence_of_air(p25=4445), 4318, 5090, 127)
        self.assertEqual(res["verdict"], "block")
        self.assertEqual(codes(res, "block"), {"thin_margin"})
        self.assertTrue(res["reason"].startswith("Thin margin: realistic target"))

    def test_deep_liquid_commodity_rule(self):
        self.assertTrue(tf.is_deep_liquid_commodity(essence_of_air()))
        self.assertTrue(tf.is_deep_liquid_commodity(heavy_thorium_ore()))
        self.assertFalse(tf.is_deep_liquid_commodity(heavy_thorium_ore(auctions=40)))  # unknown rate needs >= 50 auctions
        self.assertFalse(tf.is_deep_liquid_commodity(essence_of_air(is_commodity=False)))
        self.assertFalse(tf.is_deep_liquid_commodity(essence_of_air(total_qty=200)))  # ~1 unit per auction: not stackable
        wall = {"flags": [{"code": "supply_wall", "severity": "warn", "detail": ""}]}
        self.assertFalse(tf.is_deep_liquid_commodity(essence_of_air(), wall))

    def test_screener_keeps_deep_commodity_as_warned_pick(self):
        f = essence_of_air()
        agg = {7082: {"item_id": 7082, "is_commodity": True, "min_buyout": 4318, "p10": 4318, "p25": 4548, "median": 5300,
                      "total_qty": 2406, "auction_count": 139, "buyout_auction_count": 139, "qty_within_5pct": 478,
                      "qty_within_15pct": 700, "total_value_copper": 12_000_000, "book": f["book"], "book_complete": False}}
        cat = {"7082": {"name": "Essence of Air", "category": "elementals", "quality": "UNCOMMON", "vendor_sell": 400}}
        fah = {7082: {"name": "Essence of Air", "sold_per_day": 3052.15}}

        def screen(**row):
            a = {7082: {**agg[7082], **row}}
            hist: dict = {}
            for day in ("2026-12-20", "2026-12-21", "2026-12-22"):
                hist = bnet_ah.update_full_ah_history(hist, {7082: {**a[7082], "min_buyout": 5300, "median": 5400}}, snapshot_date=day)
            return bnet_ah.screen_overnight_candidates(a, hist, cat, forever_ah_by_id=fah,
                                                       now_ct=datetime(2026, 12, 23, 23, 30, tzinfo=bnet_ah.CT))

        res = screen()
        self.assertEqual([c["item_name"] for c in res["candidates"]], ["Essence of Air"])
        c = res["candidates"][0]
        self.assertTrue(c["thin_margin"])
        self.assertEqual((c["trap"]["v"], c["trap"]["codes"]), ("warn", ["thin_margin"]))
        self.assertLess(c["relist_target_copper"], c["paper_target_copper"])
        self.assertLess(c["est_net_roi_pct"], tf.SCREEN_MIN_ROI_PCT)
        self.assertEqual(res["trap_blocked"], [])
        # the same economics on a thin book: blocked as a thin margin, counted under "thin margin" (not inflated anchor)
        thin = screen(auction_count=12, buyout_auction_count=12, total_qty=150, qty_within_5pct=60)
        self.assertEqual(thin["candidates"], [])
        self.assertEqual(thin["trap_blocked"][0]["flags"], ["thin_margin"])
        self.assertEqual(thin["stats"]["rejection_reasons"], {"thin margin": 1})

    def test_v1_snapshot_upgrade_relabels_and_readmits(self):
        latest = {
            "overnight_candidates": {
                "trap_checked": True, "candidates": [], "sell_window_ct": "AM",
                "trap_blocked": [
                    {"item_id": 7082, "name": "Essence of Air", "section": "overnight", "verdict": "block",
                     "flags": ["inflated_anchor"], "paper_profit_g": 6.57, "buy_g": 0.43, "paper_target_g": 0.51,
                     "realistic_target_g": 0.48,
                     "reason": "Realistic target 0.48g (paper 0.51g) leaves 0.0270g/u net (+6% ROI, 3.43g total) after cut + deposits"},
                    {"item_id": 15309, "name": "Rigid Cape", "section": "overnight", "verdict": "block",
                     "flags": ["inflated_anchor"], "paper_profit_g": 1.1, "buy_g": 0.04, "paper_target_g": 0.39,
                     "realistic_target_g": 0.21,
                     "reason": "Realistic target 0.21g (paper 0.39g) leaves 0.1505g/u net (+386% ROI, 0.45g total) after cut + deposits"},
                    {"item_id": 2772, "name": "Iron Ore", "section": "overnight", "verdict": "block", "flags": ["supply_wall"],
                     "paper_profit_g": 0.9, "reason": "Supply wall: 900 units / 45g below target"},
                ],
                "rejected": [{"item_name": "Rigid Cape", "item_id": 15309, "flag": "inflated anchor", "reason": "v1"}],
                "stats": {"rejection_reasons": {"inflated anchor": 2, "supply wall": 1}, "overnight_allocation_g": 150.0},
            },
            "expanded_market": [
                {"item_id": 7082, "name": "Essence of Air", "category": "elementals", "quality": "UNCOMMON", "sold_per_day": 3052.15,
                 "bnet_min_buyout": 4318, "bnet_median": 5300, "bnet_qty": 2406, "bnet_auctions": 139, "bnet_qty_within_5pct": 478},
                {"item_id": 15309, "name": "Rigid Cape", "category": "cloth_leather", "quality": "UNCOMMON", "sold_per_day": 60.0,
                 "bnet_min_buyout": 400, "bnet_median": 3900, "bnet_qty": 40, "bnet_auctions": 40, "bnet_qty_within_5pct": 3},
            ],
            "trap_shield": {"version": 1, "mode": "fetch", "blocked": [], "books": {"7082": tf.encode_book(essence_of_air()["book"])}},
        }
        ts = tf.ensure_trap_shield(latest, history={}, catalog={})
        oc = latest["overnight_candidates"]
        self.assertEqual(ts["upgrade"], {"moved": [], "relabeled": 2, "readmitted": ["Essence of Air"]})
        self.assertEqual(ts["mode"], "fetch + v2 upgrade")
        # re-admitted as a soft-warned pick at (or below) the fetch-time realistic target
        c = oc["candidates"][0]
        self.assertEqual(c["item_name"], "Essence of Air")
        self.assertTrue(c["readmitted"])
        self.assertEqual(c["trap"]["v"], "warn")
        self.assertIn("thin_margin", c["trap"]["codes"])
        self.assertLessEqual(c["relist_target_copper"], 4800)
        self.assertGreater(c["est_net_profit_g"], 0)
        self.assertLessEqual(c["max_budget_g"], tf.BANKROLL_G * tf.PER_ITEM_BUDGET_PCT)
        # gear is never re-admitted: relabeled thin_margin and kept in the audit
        blocked = {b["name"]: b for b in oc["trap_blocked"]}
        self.assertNotIn("Essence of Air", blocked)
        self.assertEqual(blocked["Rigid Cape"]["flags"], ["thin_margin"])
        self.assertTrue(blocked["Rigid Cape"]["reason"].startswith("Thin margin: realistic target 0.21g"))
        self.assertEqual(blocked["Iron Ore"]["flags"], ["supply_wall"])
        # the funnel counts move with the labels, also for blocks missing from the truncated "rejected" list
        self.assertEqual(oc["stats"]["rejection_reasons"], {"supply wall": 1, "thin margin": 1})
        self.assertEqual(oc["stats"]["rejected_count"], 2)
        self.assertEqual(latest["overnight_candidates"]["rejected"][0]["flag"], "thin margin")
        self.assertEqual(ts["counts_by_flag"].get("thin_margin"), 1)
        self.assertNotIn("inflated_anchor", ts["counts_by_flag"])

    def test_offline_recheck_keeps_the_fetch_time_target_as_upper_bound(self):
        # offline facts only know the listing median (higher than the fetch-time p25 cap): the stored target stands
        latest = {
            "overnight_candidates": {"trap_checked": True, "candidates": [
                {"item_id": 7082, "item_name": "Essence of Air", "category": "elementals", "buy_max_copper": 4318,
                 "relist_target_copper": 4813, "paper_target_copper": 5090, "suggested_qty": 127, "sold_per_day": 3052.15,
                 "relist_duration": "12h", "trap": {"v": "warn"}}]},
            "expanded_market": [{"item_id": 7082, "name": "Essence of Air", "category": "elementals", "sold_per_day": 3052.15,
                                 "bnet_min_buyout": 4318, "bnet_median": 5300, "bnet_qty": 2406, "bnet_auctions": 139,
                                 "bnet_qty_within_5pct": 478}],
        }
        (_c, res), = tf.recheck_overnight(latest, tf.MarketIndex(latest, history={}, catalog={}))
        self.assertLessEqual(res["realistic_target"], 4813)
        self.assertEqual(res["verdict"], "warn")
        self.assertTrue(res.get("thin_margin"))


class TestV2PositionSizing(unittest.TestCase):
    """(d) bankroll-safe sizing (default 250g bankroll, 22% per item) and concentration warnings."""

    def test_default_bankroll_cap_binds_for_a_deep_cheap_commodity(self):
        self.assertEqual((tf.BANKROLL_G, tf.PER_ITEM_BUDGET_PCT), (250.0, 0.22))
        sz = tf.position_size(4318, depth=478, spd=3052.15, section="overnight")
        self.assertEqual((sz["qty"], sz["bind"], sz["liq"]), (127, "bankroll", 763))  # 55g / 0.4318g = 127.4
        self.assertEqual((sz["max_g"], sz["pct"]), (54.84, 21.9))
        self.assertLessEqual(sz["qty"] * sz["unit_c"], 250 * 0.22 * 10000)
        self.assertEqual(tf.sizing_text(sz), "Buy 127 · up to 54.84g (21.9% of bankroll)")

    def test_depth_liquidity_and_pick_caps(self):
        self.assertEqual(tf.position_size(3000, depth=20, spd=5000, section="overnight")["bind"], "depth")
        liq = tf.position_size(3000, depth=500, spd=40.0, section="overnight")  # overnight: 25% of a day's sales
        self.assertEqual((liq["qty"], liq["bind"]), (10, "liquidity"))
        self.assertEqual(tf.position_size(3000, depth=500, spd=40.0, section="flips")["qty"], 40)  # flips: 1 day
        self.assertEqual(tf.position_size(3000, depth=500, spd=5000, section="overnight", qty_cap=7)["bind"], "pick")
        self.assertEqual(tf.position_size(3000)["qty"], 183)  # only the bankroll is known
        self.assertEqual(tf.position_size(3000, bankroll_g=0)["qty"], 1)  # nothing known at all ("All"): one unit
        self.assertIsNone(tf.position_size(3000, bankroll_g=0)["pct"])
        self.assertIsNone(tf.position_size(0))
        self.assertEqual(tf.position_size(0.30 * 10000, depth=5)["unit_c"], 3000)  # whole copper, like data-sz

    def test_live_deal_lots_are_all_or_nothing(self):
        fits = tf.position_size(5000, spd=10, section="deals", lot=100)  # 50g lot <= 55g
        self.assertEqual((fits["qty"], fits["bind"], fits["max_g"]), (100, "lot", 50.0))
        over = tf.position_size(5000, spd=10, section="deals", lot=120)  # 60g lot > 55g
        self.assertEqual((over["qty"], over["bind"]), (0, "bankroll"))
        self.assertEqual(tf.sizing_text(over), "Skip · lot over the 22% per-item cap")
        self.assertEqual(tf.position_size(5000, section="deals", lot=120, bankroll_g=500)["qty"], 120)
        self.assertEqual(tf.position_size(5000, section="deals", lot=120, bankroll_g=0)["qty"], 120)

    def test_overnight_sizing_never_exceeds_the_screener_quantity(self):
        c = {"buy_max_copper": 4318, "suggested_qty": 40, "sold_per_day": 3052.15}
        self.assertEqual(tf.overnight_sizing(c, essence_of_air())["qty"], 40)
        thin = essence_of_air(book=[[4318, 12], [4900, 500]], qty5=12)
        self.assertEqual(tf.overnight_sizing(c, thin)["qty"], 12)  # only 12 units at/near the buy price

    def test_size_picks_shrinks_overnight_pick_to_book_depth(self):
        latest = {"overnight_candidates": {"candidates": [
            {"item_id": 7082, "item_name": "Essence of Air", "buy_max_copper": 4318, "buy_max_g": 0.43, "suggested_qty": 100,
             "max_budget_g": 43.18, "est_net_profit_g": 2.0, "sold_per_day": 3052.15}]}}
        idx = tf.MarketIndex(latest, history={}, catalog={})
        idx.facts = lambda iid: essence_of_air(book=[[4318, 30], [4900, 500]], qty5=30)
        tf.size_picks(latest, idx)
        c = latest["overnight_candidates"]["candidates"][0]
        self.assertEqual((c["suggested_qty"], c["sizing"]["bind"]), (30, "depth"))
        self.assertEqual(c["max_budget_g"], 12.95)
        self.assertEqual(c["est_net_profit_g"], 0.6)  # same net per unit, 30 instead of 100

    def test_concentration_warnings(self):
        def cand(name, cat, comm, g):
            return {"item_name": name, "category": cat, "is_commodity": comm, "max_budget_g": g, "fits_overnight_budget": True}

        gear = [cand("Sentinel Shoulders", "cloth_leather", False, 5.3), cand("Devout Gloves", "cloth_leather", False, 31.2),
                cand("Superior Shoulders", "armor", False, 2.6), cand("Dreamfoil", "herbs", True, 30.0)]
        warns = tf.concentration({"overnight_candidates": {"candidates": gear}})
        self.assertEqual([(w["key"], w["n"], w["of"]) for w in warns], [("boe_gear", 3, 4)])  # 3+ picks, 57% of spend
        self.assertEqual(warns[0]["picks"], ["Sentinel Shoulders", "Devout Gloves", "Superior Shoulders"])
        two = [cand("Expert Parts", "consumables", True, 20.2), cand("Journeyman Fabrics", "consumables", True, 28.0),
               cand("Inlaid Mithril Cylinder", "metals", True, 31.8)]
        (w,) = tf.concentration({"overnight_candidates": {"candidates": two}})
        self.assertEqual((w["key"], w["n"], w["share_pct"]), ("cat:consumables", 2, 60.2))  # 2 picks but > 40%
        spread = [cand("A", "herbs", True, 10), cand("B", "metals", True, 10), cand("C", "elementals", True, 10)]
        self.assertEqual(tf.concentration({"overnight_candidates": {"candidates": spread}}), [])
        over = [dict(c, fits_overnight_budget=False) for c in gear[:3]] + gear[3:]  # unfunded picks do not count
        self.assertEqual(tf.concentration({"overnight_candidates": {"candidates": over}}), [])

    def test_crafting_reagent_concentration(self):
        def craft(name, profit, reagents):
            return {"recipe_name": name, "profit": profit, "cost": 1000, "sold_per_day": 50.0,
                    "trap": {"v": "ok", "net_g": profit / 10000}, "reagents": [
                        {"name": n, "unit_price": p, "quantity": q} for n, p, q in reagents]}

        rows = [craft("Flask A", 9000, [("Black Lotus", 900, 1), ("Herb A", 50, 2)]),
                craft("Flask B", 8000, [("Black Lotus", 900, 1), ("Herb B", 50, 2)]),
                craft("Flask C", 7000, [("Black Lotus", 900, 1), ("Herb C", 50, 2)])]
        warns = tf.concentration({"crafting": {"alchemy": rows}})
        (w,) = [x for x in warns if x["scope"] == "crafting"]
        self.assertEqual((w["label"], w["n"]), ("Black Lotus", 3))
        self.assertIn("depend on Black Lotus", w["detail"])


class TestV2GeminiTargetCaps(unittest.TestCase):
    """(e) Gemini sell targets are capped to the trap-checked realistic target (margin recomputed or dropped)."""

    def latest(self) -> dict:
        return {
            "overnight_candidates": {"candidates": [
                {"item_id": 13463, "item_name": "Dreamfoil", "buy_max_copper": 3018, "buy_max_g": 0.30,
                 "relist_target_copper": 3700, "relist_target_g": 0.37, "suggested_qty": 10, "category": "herbs",
                 "is_commodity": True, "max_budget_g": 3.02, "fits_overnight_budget": True, "trap": {"v": "ok"},
                 "sizing": tf.position_size(3018, depth=20, spd=400.0, section="overnight", qty_cap=10)}]},
            "quant": {"items": {
                "7442": {"name": "Savannah Ring", "strategy": "Flips", "targets": {"buy": 3500, "sell": 7400},
                         "trap": {"v": "warn", "rt": 7400}, "sizing": tf.position_size(3500, depth=8, spd=40.0)},
                "2593": {"name": "Volatile Rum", "strategy": "Flips", "trap": {"v": "ok", "rt": 540}},
                "7443": {"name": "Prairie Ring", "strategy": "Flips", "trap": {"v": "ok", "rt": 7300}},
            }},
        }

    def analysis(self) -> dict:
        return {
            "flip_candidates": [
                {"item": "Savannah Ring", "buy_below": "0.35g", "target_sell": "1.29g", "est_margin": "0.88g/u (+251%)"},
                {"item": "Volatile Rum", "buy_below": "0.05g", "target_sell": "0.09g", "est_margin": "0.03g/u (+55%)"},
                {"item": "Prairie Ring", "buy_below": "whatever is cheap", "target_sell": "1.30g", "est_margin": "0.68g/u"},
            ],
            "top_actions": [
                {"category": "flip", "item_name": "Savannah Ring", "title": "Flip rings", "max_buy": "0.35g",
                 "target_sell": "1.29g", "sell_target": "1.29g", "expected_profit": "0.88g/u (+251% ROI)", "batch_size": "5-10 units"},
                {"category": "overnight", "item_name": "Dreamfoil", "title": "Buy Dreamfoil", "max_buy": "0.30g",
                 "target_sell": "0.45g", "expected_profit": "1.2g net", "batch_size": "10 units (3.02g)"},
                {"category": "cooldown", "item_name": "Mooncloth", "title": "Mooncloth", "max_buy": "5.12g", "target_sell": "36.99g"},
            ],
            "overnight_buy_before_bed": [
                {"item_id": 13463, "item_name": "Dreamfoil", "buy_max_g": 0.30, "relist_target_g": 0.45, "suggested_qty": 10,
                 "est_net_profit_g": 1.27, "max_budget_g": 3.0, "confidence": "high"}],
        }

    def test_flip_candidates_capped_thin_dropped_unparseable_kept(self):
        a = tf.filter_analysis(self.analysis(), self.latest())
        flips = {x["item"]: x for x in a["flip_candidates"]}
        ring = flips["Savannah Ring"]
        self.assertEqual((ring["target_sell"], ring["paper_target_sell"]), ("0.74g", "1.29g"))
        self.assertEqual(ring["est_margin"], "0.35g/u (+101%)")  # 0.74 x 0.95 - 0.35
        self.assertTrue(ring["trap_capped"])
        self.assertEqual(ring["sizing"]["qty"], 8)  # the book depth at the buy price
        self.assertNotIn("Volatile Rum", flips)  # 0.054 x 0.95 - 0.05 = +2.6% < 4% after the cap
        tm = [e for e in a["trap_filtered"] if e["item"] == "Volatile Rum"]
        self.assertEqual(tm[0]["flags"], ["thin_margin"])
        self.assertIn("Thin margin at the realistic target 0.05g", tm[0]["reason"])
        self.assertEqual(a["rejected_traps"][-1]["risk_flag"], "margin_after_cut") if a.get("rejected_traps") else None
        prairie = flips["Prairie Ring"]  # buy price not parseable: still capped, never judged on a guessed buy
        self.assertEqual(prairie["target_sell"], "0.73g")
        self.assertEqual(prairie["est_margin"], "recheck at the realistic target")

    def test_top_actions_and_overnight_picks_are_capped(self):
        a = tf.filter_analysis(self.analysis(), self.latest())
        acts = {x["item_name"]: x for x in a["top_actions"]}
        ring = acts["Savannah Ring"]
        self.assertEqual((ring["target_sell"], ring["sell_target"], ring["paper_target_sell"]), ("0.74g", "0.74g", "1.29g"))
        self.assertEqual(ring["expected_profit"], "0.35g/u (+101% ROI at realistic 0.74g)")
        herb = acts["Dreamfoil"]
        self.assertEqual(herb["target_sell"], "0.37g")  # the overnight screener's realistic relist target
        self.assertEqual(herb["expected_profit"], "0.52g net (10u, +17% ROI at realistic 0.37g)")
        self.assertEqual(acts["Mooncloth"]["target_sell"], "36.99g")  # cooldowns are not flip targets
        (p,) = a["overnight_buy_before_bed"]
        self.assertEqual((p["relist_target_g"], p["paper_relist_target_g"]), (0.37, 0.45))
        self.assertAlmostEqual(p["est_net_profit_g"], (0.37 * 0.95 - 0.30) * 10, delta=0.006)
        self.assertEqual(p["confidence"], "high")
        self.assertEqual(p["sizing"]["unit_c"], 3018)  # the screener's exact copper behind the rounded 0.30g

    def test_filter_is_idempotent(self):
        latest = self.latest()
        once = tf.filter_analysis(self.analysis(), latest)
        twice = tf.filter_analysis(copy.deepcopy(once), latest)
        for k in ("flip_candidates", "top_actions", "overnight_buy_before_bed"):
            self.assertEqual(twice[k], once[k], k)

    def test_cap_quant_targets(self):
        tg = {"buy": 30000, "sell": 52000, "buy_cap": 44909, "net": 19400, "roi_pct": 64.7, "buy_now": True}
        self.assertTrue(tf.cap_quant_targets(tg, 39200))
        self.assertEqual(tg, {"buy": 30000, "sell": 39200, "buy_cap": 33854, "net": 7240, "roi_pct": 24.1, "buy_now": True,
                              "paper_sell": 52000, "paper_buy": 30000})
        self.assertTrue(tf.cap_quant_targets(tg, 39200))  # idempotent: re-derived from the paper numbers
        self.assertEqual((tg["sell"], tg["buy"], tg["net"]), (39200, 30000, 7240))
        self.assertFalse(tf.cap_quant_targets(tg, 60000))  # the realistic price never raises a target
        deep = {"buy": 30000, "sell": 52000, "buy_now": True}
        tf.cap_quant_targets(deep, 33000)  # buy cap floor(33000 x 0.95 / 1.1) = 28499 < buy: "buy now" no longer holds
        self.assertEqual((deep["buy"], deep["buy_cap"], deep["buy_now"], deep["net"]), (28499, 28499, False, 31350 - 28499))

    def test_trap_shield_caps_quant_flip_targets_for_the_page_and_prompt(self):
        latest = {
            "expanded_market": [{"item_id": 4500, "name": "Traveler's Backpack", "category": "containers", "quality": "COMMON",
                                 "market_value": 40000, "sold_per_day": 900.0, "bnet_min_buyout": 30000, "bnet_median": 52000,
                                 "bnet_qty": 400, "bnet_auctions": 60, "bnet_qty_within_5pct": 25}],
            "quant": {"items": {"4500": {"name": "Traveler's Backpack", "strategy": "Flips", "conf": 70, "conf_band": "high",
                                         "targets": {"buy": 30000, "sell": 52000, "buy_cap": 44909, "net": 19400,
                                                     "roi_pct": 64.7, "buy_now": True}}}, "strategies": {}},
        }
        tf.build_trap_shield(latest, history={}, catalog={})
        rec = latest["quant"]["items"]["4500"]
        self.assertEqual((rec["trap"]["v"], rec["trap"]["rt"]), ("warn", 39200))  # market value 4.00g, 2% undercut
        self.assertEqual((rec["targets"]["sell"], rec["targets"]["paper_sell"]), (39200, 52000))
        self.assertEqual(rec["sizing"]["qty"], 18)  # 55g / 3g, below the 25-unit depth
        a = tf.filter_analysis({"flip_candidates": [{"item": "Traveler's Backpack", "buy_below": "3.00g", "target_sell": "5.20g"}]}, latest)
        self.assertEqual(a["flip_candidates"][0]["target_sell"], "3.92g")


PAGE_JS_STUB = r"""
const fs = require("fs");
const SRC = fs.readFileSync(process.argv[2], "utf8");
const PAYLOAD = fs.readFileSync(process.argv[3], "utf8");
const store = new Map();
global.localStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)};
global.window = {addEventListener(){}, getSelection: () => ""};
global.setTimeout = () => 0; global.clearTimeout = () => {};
global.ELS = {}; global.QSA = {};
global.document = {readyState: "loading", getElementById: id => id === "payload" ? {textContent: PAYLOAD} : (ELS[id] || null),
  querySelectorAll: sel => QSA[sel] || [], querySelector: () => null, addEventListener(){}, body: {classList: {add(){}, remove(){}}}};
eval(fs.readFileSync(process.argv[4], "utf8"));  // setup: fake DOM nodes in ELS / QSA
eval(SRC);
const OUT = {};
eval(fs.readFileSync(process.argv[5], "utf8"));  // checks: fill OUT
console.log(JSON.stringify(OUT));
"""


def run_page_js(setup: str, checks: str, payload: dict | None = None):
    """Run the page JS (JS_MIN, as shipped) in node against a packed payload (default: the TestTrapShieldUi page)
    with a stubbed DOM; returns OUT."""
    payload = payload if payload is not None else build_dashboard.build_payload(TestTrapShieldUi().latest())
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        files = {"stub.js": PAGE_JS_STUB, "page.js": build_dashboard.JS_MIN,
                 "payload.json": build_dashboard.embed_json(build_dashboard.pack(payload)), "setup.js": setup, "checks.js": checks}
        for name, text in files.items():
            (t / name).write_text(text, encoding="utf-8")
        r = subprocess.run([NODE, str(t / "stub.js"), str(t / "page.js"), str(t / "payload.json"), str(t / "setup.js"),
                            str(t / "checks.js")], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr[-3000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class TestV2SizingJsMirror(unittest.TestCase):
    """(d) the page JS sizeFor() (budget pills) renders exactly trap_filters.sizing_text(position_size(...))."""

    def test_js_sizing_matches_python_for_every_budget_pill(self):
        cases = [  # (unit, depth, spd, section, qty_cap, lot)
            (4318, 478, 3052.15, "overnight", None, None), (3018, 67, 1007.9, "overnight", 67, None),
            (24000, 13, 80.2, "overnight", 13, None), (850, 421, 3124.8, "overnight", None, None),
            (5000, None, 10.0, "deals", None, 100), (5000, None, 10.0, "deals", None, 120), (499, None, 48.1, "deals", None, 21),
            (3500, 8, 40.0, "flips", None, None), (30000, 25, 900.0, "flips", None, None), (1, None, None, "flips", None, None),
            (2750, None, None, "flips", None, None), (999999, 3, 5.0, "overnight", None, None), (366, 10, 180.0, "overnight", 10, None),
            (12345, 1000, 50000.0, "flips", None, None), (7, 100000, 900000.0, "flips", None, None),
        ]
        pills = [g for g in build_dashboard.BUDGET_PILLS_G]
        want, attrs = [], []
        for unit, depth, spd, sec, cap, lot in cases:
            a = build_dashboard.sizing_attr(tf.position_size(unit, depth, spd, sec, tf.BANKROLL_G, qty_cap=cap, lot=lot))
            attrs.append(a)
            want.append([tf.sizing_text(tf.position_size(unit, depth, spd, sec, float(g), qty_cap=cap, lot=lot)) for g in pills])
        out = run_page_js("", f"OUT.got = {json.dumps(attrs)}.map(a => {json.dumps(pills)}.map(g => window.__fahd.sizeFor(a, g)));")
        for case, w, g in zip(cases, want, out["got"]):
            self.assertEqual(g, w, case)
        self.assertIn("Buy 127 · up to 54.84g (21.9% of bankroll)", want[0])
        self.assertIn("Skip · lot over the 22% per-item cap", want[5])

    def test_js_short_sizing_and_plan_summary_match_python(self):
        # plan cards / Buy before bed show "Buy N (Xg)"; the plan header "Spend ~Xg of your Bg → about +Yg net ..."
        cases = [(4318, 478, 3052.15, "overnight", None, None), (24000, 13, 80.2, "overnight", 13, None),
                 (5000, None, 10.0, "deals", None, 120), (999999, 3, 5.0, "overnight", None, None), (366, 10, 180.0, "overnight", 10, None)]
        pills = [g for g in build_dashboard.BUDGET_PILLS_G]
        want, attrs = [], []
        for unit, depth, spd, sec, cap, lot in cases:
            attrs.append(build_dashboard.sizing_attr(tf.position_size(unit, depth, spd, sec, tf.BANKROLL_G, qty_cap=cap, lot=lot)))
            want.append([build_dashboard.sizing_short(tf.position_size(unit, depth, spd, sec, float(g), qty_cap=cap, lot=lot)) for g in pills])
        sums = [(441234, 231500, 250), (88000, -12000, 50), (1234567, 98765, 0)]
        out = run_page_js("", f"OUT.got = {json.dumps(attrs)}.map(a => {json.dumps(pills)}.map(g => window.__fahd.sizeFor(a, g, true)));"
                              f"OUT.sums = {json.dumps(sums)}.map(x => window.__fahd.planSum(x[0], x[1], x[2]));")
        for case, w, g in zip(cases, want, out["got"]):
            self.assertEqual(g, w, case)
        self.assertIn("Buy 127 (54.84g)", want[0])
        self.assertIn("Skip (over the per-item cap)", want[2])
        self.assertEqual(out["sums"], [build_dashboard.plan_sum_text(*x) for x in sums])
        self.assertEqual(out["sums"][0], "Spend ~44g of your 250g → about +23g net after the 5% cut")
        self.assertEqual(out["sums"][1], "Spend ~8.8g of your 50g → about -1.2g net after the 5% cut")
        self.assertIn("(no bankroll cap)", out["sums"][2])

    # Tonight's plan shaped like the 2026-12-29 snapshot: two "timing" picks with no stored sizing (one also screened
    # overnight, with exact copper prices and depth/liquidity caps; one with its batch size only) and one trap-checked
    # flip with a sizing record
    PLAN_CANDS = {"overnight_candidates": {"candidates": [
        {"item_id": 248710, "item_name": "Waylaid Crate: Expert Parts", "buy_max_copper": 2500, "relist_target_copper": 3758,
         "suggested_qty": 11, "sizing": {"qty": 11, "unit_c": 2500, "max_g": 2.75, "pct": 1.1, "cap_pct": 22.0, "depth": 11,
                                         "liq": 267, "cap": None, "lot": None, "bind": "depth", "bankroll_g": 250.0}}]}}
    PLAN_FIXTURE = [
        {"title": "Top Reset Overnight Flip", "item_name": "Waylaid Crate: Expert Parts", "category": "timing", "max_buy": "0.25g",
         "target_sell": "0.38g", "expected_profit": "1.17g", "batch_size": "11 units", "buy_window": "10 PM-2 AM CT",
         "sell_window": "Tue 9 AM-12 PM CT", "hold_time": "12h", "confidence": "high"},
        {"title": "Overnight Fabric Crate", "item_name": "Waylaid Crate: Expert Fabrics", "category": "timing", "max_buy": "0.89g",
         "target_sell": "1.18g", "expected_profit": "4.62g", "batch_size": "20 units", "buy_window": "10 PM-2 AM CT",
         "sell_window": "Tue 9 AM-12 PM CT", "hold_time": "12h", "confidence": "medium"},
        {"title": "Liquid Ring Flip", "item_name": "Jacinth Circle", "category": "flip", "max_buy": "0.50g", "target_sell": "0.82g",
         "expected_profit": "4.19g", "batch_size": "15 units", "buy_window": "Now (dip)", "sell_window": "Tue 9 AM-1 AM CT",
         "hold_time": "12h-24h", "confidence": "medium",
         "sizing": {"qty": 9, "unit_c": 5000, "max_g": 4.5, "pct": 1.8, "cap_pct": 22.0, "depth": 9, "liq": 102, "cap": None,
                    "lot": None, "bind": "depth", "bankroll_g": 250.0}},
    ]

    def test_plan_cards_with_and_without_sizing_record_total_the_same_in_js_and_python(self):
        html = build_dashboard.render_plan({"top_actions": [dict(x) for x in self.PLAN_FIXTURE]}, json.loads(json.dumps(self.PLAN_CANDS)))
        cards = re.findall(r'<article class="action.*?</article>', html, re.S)
        self.assertEqual(len(cards), 3)
        spans = [re.search(r'<span class="sz" data-k="size" data-short="1" data-sz="([^"]*)" data-nu="(-?\d+)">([^<]*)</span>', c)
                 for c in cards]
        self.assertTrue(all(spans), "every card is sized (stored record or its own batch quantity) and carries its net/unit")
        attrs = [[None if v == "" else int(v) for v in m.group(1).split(",")] for m in spans]
        nus = [int(m.group(2)) for m in spans]
        self.assertEqual(attrs[0], [2500, 11, None, 11, None])  # no record, overnight-screened: its depth + batch quantity
        self.assertEqual(attrs[1], [8900, None, None, 20, None])  # no record: buy price x batch quantity, per-item cap applies
        self.assertEqual(attrs[2], [5000, 9, 102, None, None])  # stored record
        self.assertEqual(nus, [1070, 2310, 2790])  # round(sell x 0.95) - buy, copper (#1 at the screener's exact 37s 58c relist)
        self.assertIn('<dd>37<i class="cs">s</i> 58<i class="cc">c</i></dd>', cards[0])
        for c in cards:  # one compact line: "Buy N (spend) · buy … · sell …"
            self.assertRegex(re.sub(r"<[^>]+>", "", re.search(r'<p class="pc-when".*?</p>', c, re.S).group(0)),
                             r"^Buy \d+ \(\d+\.\d\dg\) · buy [^·]+ · sell ")
        pills = list(build_dashboard.BUDGET_PILLS_G)
        want = []
        for g in pills:
            szs = [tf.position_size(a[0], a[1], a[2], "flips", float(g), qty_cap=a[3], lot=a[4]) for a in attrs]
            nets = [sz["qty"] * nu for sz, nu in zip(szs, nus)]
            want.append({"sum": build_dashboard.plan_sum_text(sum(sz["qty"] * a[0] for sz, a in zip(szs, attrs)), sum(nets), g),
                         "size": [build_dashboard.sizing_short(sz) for sz in szs],
                         "net": [build_dashboard.money(n, True) for n in nets],
                         "cls": [f"{build_dashboard.tone(n)} sz-net" for n in nets]})
        # server render (default 250g bankroll): every card's total net through the coin formatter, and a summary of ALL cards
        at = want[pills.index(build_dashboard.DEFAULT_BUDGET_G)]
        self.assertIn(f'<p class="plan-sum" id="plan-sum">{at["sum"]}</p>', html)
        self.assertEqual(at["sum"], "Spend ~25g of your 250g → about +8.3g net after the 5% cut")  # 2.75 + 17.80 + 4.50g
        for c, n, cls, sz in zip(cards, at["net"], at["cls"], at["size"]):
            self.assertIn(f'<dd class="profit"><b class="{cls}">{n}</b>', c)
            self.assertIn('<i class="cg">g</i>', n)
            self.assertIn(f">{sz}</span>", c)
        self.assertEqual(at["net"][0], '+1<i class="cg">g</i> 17<i class="cs">s</i>')  # = its Buy before bed row (1.17g)
        setup = (f"const SP = {json.dumps([[m.group(1), m.group(2)] for m in spans])};"
                 "global.CARDS = SP.map(x => { const nb = {innerHTML: '', className: ''}, card = {querySelector: s => s === '.sz-net' ? nb : null};"
                 " return {nb: nb, el: {dataset: {sz: x[0], short: '1', nu: x[1]}, textContent: '', closest: s => s === '.action' ? card : null}}; });"
                 "QSA['.sz[data-sz]'] = CARDS.map(c => c.el); ELS['plan-sum'] = {textContent: ''};")
        out = run_page_js(setup, f"OUT.got = {json.dumps(pills)}.map(g => {{ window.__fahd.setBudget(g, false);"
                                 " return {sum: ELS['plan-sum'].textContent, size: CARDS.map(c => c.el.textContent),"
                                 " net: CARDS.map(c => c.nb.innerHTML), cls: CARDS.map(c => c.nb.className)}; });")
        for g, w, got in zip(pills, want, out["got"]):
            self.assertEqual(got, w, g)
        self.assertIn("(no bankroll cap)", out["got"][pills.index(0)]["sum"])
        self.assertIn("Buy 11 (2.75g)", out["got"][pills.index(50)]["size"])  # 11 x 25s fits 22% of 50g
        self.assertIn("Buy 12 (10.68g)", out["got"][pills.index(50)]["size"])  # 20 x 89s capped at 22% of 50g = 11g

    def test_server_rendered_sizing_span_carries_the_mirror_inputs(self):
        sz = tf.position_size(4318, 478, 3052.15, "overnight")
        html = build_dashboard.sizing_html(sz)
        self.assertEqual(html, '<span class="sz" data-sz="4318,478,763,,">Buy 127 · up to 54.84g (21.9% of bankroll)</span>')
        self.assertIn("const SZ_CAP_BP=2200;", build_dashboard.JS_MIN)  # = PER_ITEM_BUDGET_PCT x 10000


class TestV2TrapAuditChips(unittest.TestCase):
    """(f) Traps Filtered Out: reason filter chips (data-tf) over every blocked row (data-flags)."""

    FLAGS = (["inflated_anchor"], ["illiquid"], ["thin_margin"], ["crafting_mirage", "crafting_mirage", "illiquid"],
             ["supply_wall", "deposit_bleed"])

    def shield(self, n: int = 30) -> dict:
        blocked = [{"item_id": 1000 + i, "name": f"Item {i:02d}", "section": ("overnight", "deals", "crafting", "flips")[i % 4],
                    "flags": list(self.FLAGS[i % len(self.FLAGS)]), "reason": f"Reason {i:02d}", "paper_profit_g": float(i)}
                   for i in range(n)]
        return {"trap_shield": {"version": tf.TRAP_VERSION, "checked_count": 50, "blocked_count": n, "warned_count": 0,
                                "counts_by_flag": {}, "blocked": blocked, "warned": []}}

    def rows(self, html: str) -> list[dict]:
        return [{"iid": int(m.group(1)), "flags": m.group(2).split(), "hidden": bool(m.group(3)), "name": m.group(4)}
                for m in re.finditer(r'<tr data-iid="(\d+)" data-flags="([^"]*)"( class="tx" hidden)?><td>[^<]*</td><td>([^<]*)</td>', html)]

    def test_chip_markup_counts_and_default_rows(self):
        html = build_dashboard.render_trap_shield(self.shield())
        rows = self.rows(html)
        self.assertEqual(len(rows), 30)  # every blocked row is in the audit, not just the top 25
        self.assertEqual([r["name"] for r in rows[:3]], ["Item 29", "Item 28", "Item 27"])  # by paper profit
        self.assertEqual([r["hidden"] for r in rows], [False] * 25 + [True] * 5)
        chips = dict(re.findall(r'<button type="button"[^>]* data-tf="([^"]*)"[^>]*>[^<]*<b>(\d+)</b>', html))
        self.assertEqual(chips[""], "30")
        # one chip per flag code, counting items (crafting_mirage twice in one entry counts once)
        expect = {}
        for r in rows:
            for c in set(r["flags"]):
                expect[c] = expect.get(c, 0) + 1
        self.assertEqual({k: int(v) for k, v in chips.items() if k}, expect)
        self.assertEqual(expect["illiquid"], 12)
        self.assertEqual(rows[0]["flags"], ["supply_wall", "deposit_bleed"])
        self.assertIn('aria-pressed="true">All <b>30</b>', html)
        self.assertIn("All shows the top 25 of 30 by paper profit", html)
        self.assertIn('id="trap-more"', html)

    def test_short_audit_has_no_hidden_rows_or_note(self):
        html = build_dashboard.render_trap_shield(self.shield(6))
        self.assertTrue(all(not r["hidden"] for r in self.rows(html)))
        self.assertNotIn('id="trap-more"', html)

    def test_counts_by_flag_count_items_like_the_chips(self):
        latest = {"overnight_candidates": {"trap_checked": True, "candidates": [], "trap_blocked": [
            {"item_id": 1, "name": "A", "flags": ["crafting_mirage", "crafting_mirage"], "reason": "x"},
            {"item_id": 2, "name": "B", "flags": ["crafting_mirage", "illiquid"], "reason": "y"}]}}
        ts = tf.build_trap_shield(latest, history={}, catalog={}, include_quant=False)
        self.assertEqual(ts["counts_by_flag"], {"crafting_mirage": 2, "illiquid": 1})

    def test_concentration_card_lists_each_exposure_once(self):
        d = self.shield(3)
        w = {"scope": "overnight", "key": "boe_gear", "label": "BoE gear", "picks": ["A", "B", "C"], "detail": "3 of 5 overnight picks"}
        d["trap_shield"]["concentration"] = [w]
        a = {"trap_concentration": [dict(w, scope="gemini", detail="3 of 4 Gemini overnight picks"),
                                    dict(w, scope="gemini", picks=["A", "D"], detail="2 of 4 Gemini picks (60%)")]}
        html = build_dashboard.render_trap_shield(d, a)
        self.assertIn("Correlated exposure (soft warning)", html)
        self.assertEqual(html.count("⚠ concentration"), 2)  # the Gemini copy of the same picks is not repeated
        self.assertNotIn("3 of 4 Gemini overnight picks", html)
        self.assertIn("2 of 4 Gemini picks (60%)", html)

    @unittest.skipUnless(NODE, "node not available")
    def test_js_chip_filter_on_the_rendered_rows(self):
        rows = self.rows(build_dashboard.render_trap_shield(self.shield()))
        setup = """
const ROWS = %s;
global.rowEls = ROWS.map(r => ({dataset: {flags: r.flags.join(" ")}, hidden: r.hidden, classList: {contains: c => c === "tx" && r.hidden}}));
global.btnEls = ["", "thin_margin", "illiquid"].map(tf => { const b = {dataset: {tf}, cls: new Set(tf ? [] : ["active"]), attrs: {},
  classList: {toggle(c, on){ on ? b.cls.add(c) : b.cls.delete(c); }}, setAttribute(k, v){ b.attrs[k] = v; }}; b.closest = () => b; return b; });
global.bar = {h: [], addEventListener(t, f){ this.h.push(f); }, querySelectorAll: () => btnEls,
  parentNode: {querySelector: s => s === "tbody" ? {rows: rowEls} : null}};
ELS["trap-more"] = {hidden: false};
QSA[".trap-chips"] = [bar];
""" % json.dumps(rows)
        checks = """
const click = i => bar.h.forEach(f => f({target: btnEls[i]}));
const vis = () => rowEls.map((r, i) => r.hidden ? null : i).filter(i => i !== null);
OUT.handlers = bar.h.length;
click(1); OUT.thin = vis(); OUT.thinMore = ELS["trap-more"].hidden; OUT.pressed = btnEls.map(b => b.attrs["aria-pressed"]);
OUT.active = btnEls.map(b => b.cls.has("active"));
click(2); OUT.illiquid = vis();
click(0); OUT.all = vis(); OUT.allMore = ELS["trap-more"].hidden;
"""
        out = run_page_js(setup, checks)
        self.assertEqual(out["handlers"], 1)
        thin = [i for i, r in enumerate(rows) if "thin_margin" in r["flags"]]
        self.assertTrue(any(i >= 25 for i in thin))  # a reason chip reaches the rows hidden under "All"
        self.assertEqual(out["thin"], thin)
        self.assertEqual(out["illiquid"], [i for i, r in enumerate(rows) if "illiquid" in r["flags"]])
        self.assertTrue(out["thinMore"])
        self.assertEqual(out["pressed"], ["false", "true", "false"])
        self.assertEqual(out["active"], [False, True, False])
        self.assertEqual(out["all"], list(range(25)))
        self.assertFalse(out["allMore"])


class TestV2PageCompaction(unittest.TestCase):
    """v2 page-size work: derived quant fields (quantRec mirror), delta columns, whitespace-only JS squeeze."""

    def test_derive_quant_drops_only_exactly_reproducible_values(self):
        idx = {f: i for i, f in enumerate(build_dashboard.QUANT_FIELDS)}

        def row(**kv):
            v = [None] * len(build_dashboard.QUANT_FIELDS)
            for k, x in kv.items():
                v[idx[k.replace("__", ".")]] = x
            return v

        ok = row(targets__buy=3000, targets__sell=4000, targets__net=800, targets__roi_pct=26.7, conf=72, conf_band="high")
        py_round = row(targets__buy=3000, targets__sell=70, targets__net=-2934,  # 66.5: Python round() 66 vs JS 67 -> explicit
                       targets__roi_pct=-97.8)
        rows = {"1": ok, "2": py_round}
        derived = build_dashboard.derive_quant(rows)
        self.assertIn("targets.net", derived)
        self.assertIsNone(ok[idx["targets.net"]])
        self.assertIsNone(ok[idx["targets.roi_pct"]])
        self.assertIsNone(ok[idx["conf_band"]])
        self.assertEqual(py_round[idx["targets.net"]], -2934)  # JS would derive -2933: shipped as is
        self.assertIsNone(py_round[idx["targets.roi_pct"]])  # derived from the shipped net: -2934 / 3000
        # a value missing while its inputs are known would be filled in by the JS: that field is not derived at all
        gap = {"1": row(targets__buy=3000, targets__sell=4000, targets__net=800), "2": row(targets__buy=1, targets__sell=2)}
        self.assertNotIn("targets.net", build_dashboard.derive_quant(gap))
        self.assertEqual(gap["1"][idx["targets.net"]], 800)

    @unittest.skipUnless(NODE, "node not available")
    def test_js_quant_rec_restores_every_derived_field_on_the_real_snapshot(self):
        import test_dashboard_wave4 as w4
        d, _a, _sc, hist = w4.real_inputs()
        page, _ = build_dashboard.build_page(d, {}, {}, hist)
        ids = set(re.findall(r'data-(?:ev-)?iid="(\d+)"', page))
        payload = build_dashboard.build_payload(d, hist, ids)
        self.assertTrue(payload["qd"])
        q, st = d["quant"]["items"], d["quant"].get("strategies")
        rec_ids = sorted(set(payload["q"]) | set(payload["qx"]), key=int)
        fields = [f for f in build_dashboard.QUANT_FIELDS if f != "signals"]
        want = {k: [build_dashboard.slim_quant(q[k], st)[build_dashboard.QUANT_FIELDS.index(f)] for f in fields] for k in rec_ids}
        checks = ("const F = %s; OUT.got = {}; %s.forEach(k => { const r = window.__fahd.quantRec(k); "
                  "OUT.got[k] = F.map(p => p.split('.').reduce((o, x) => (o === null || o === undefined) ? o : o[x], r)); });"
                  % (json.dumps(fields), json.dumps(rec_ids)))
        out = run_page_js("", checks, payload)
        nulled = sum(1 for k in rec_ids for f in payload["qd"] if (payload["q"].get(k) or payload["qx"].get(k))[
            build_dashboard.QUANT_FIELDS.index(f)] is None and want[k][fields.index(f)] is not None)
        self.assertGreater(nulled, len(rec_ids))  # the derivation is really used
        for k in rec_ids:
            self.assertEqual(out["got"][k], want[k], k)

    def test_delta_columns_round_trip(self):
        base = list(range(100, 140))
        rows = [{"sma7": b, "mid": b if i % 9 else b + 1, "hi": b + 7 + (i % 3), "f": None if i == 5 else b + 0.5}
                for i, b in enumerate(base)]
        packed = build_dashboard.pack(rows)
        cols = dict(zip(packed["$t"], packed["c"]))
        self.assertIn("$b", cols["mid"])  # mostly equal to sma7: sparse positions
        self.assertIn("$a", cols["hi"])  # tracks sma7: small arithmetic deltas
        self.assertEqual(build_dashboard.unpack(json.loads(json.dumps(packed))), rows)
        if NODE:
            out = run_page_js("", "OUT.rows = window.__fahd.unpack(%s);" % json.dumps(packed))
            self.assertEqual(out["rows"], rows)


class TestPageBudgetCompaction(unittest.TestCase):
    """Real-page gzip budget: item-id key gaps, transposed tuple columns, reagent name list, verify.py budget check."""

    def test_key_gaps_and_tuple_columns_round_trip(self):
        data = {
            "q": {"12": [1, "a"], "305": [2, "b"], "9000": [3, None]},  # column map with ascending id keys
            "ts": {"7": ["block"], "40": ["ok", "", 0.5], "41": None},  # plain dict with ascending id keys
            "unsorted": {"40": 1, "7": 2, "41": 3}, "zeros": {"007": 1, "8": 2, "9": 3}, "few": {"1": 1, "2": 2},
            "rows": [{"cp": [1.5, i, None, -2]} for i in range(8)],  # same-length number tuples
            "ragged": [{"cp": [1, 2] if i % 2 else [1]} for i in range(8)],
        }
        packed = build_dashboard.pack(data)
        self.assertEqual(packed["q"]["$m"], {"$k": [12, 293, 8695]})
        self.assertEqual(packed["ts"]["$k"], [7, 33, 1])
        self.assertEqual(packed["unsorted"], {"40": 1, "7": 2, "41": 3})  # gaps only for strictly ascending ids
        self.assertEqual(packed["zeros"], {"007": 1, "8": 2, "9": 3})  # "007" would not round-trip
        self.assertEqual(packed["few"], {"1": 1, "2": 2})
        self.assertEqual(packed["rows"]["c"][0]["$z"], [[1.5] * 8, list(range(8)), [None] * 8, [-2] * 8])
        self.assertNotIn("$z", json.dumps(packed["ragged"]))
        self.assertEqual(build_dashboard.unpack(json.loads(build_dashboard.embed_json(packed))), data)
        if NODE:
            out = run_page_js("", "OUT.d = window.__fahd.unpack(%s);" % build_dashboard.embed_json(packed))
            self.assertEqual(out["d"], data)

    def test_reagent_text_ships_as_name_indices_and_js_rebuilds_it(self):
        def craft(rid, name, reagents):
            return {"recipe_name": name, "item": {"item_id": rid, "name": name}, "category": "Elixirs", "profession": "Alchemy",
                    "cost": 1000, "unit_value": 2000, "crafted_quantity": 1, "profit": 900, "sold_per_day": 50,
                    "reagents": [{"name": n, "quantity": q} for n, q in reagents]}

        d = TestTrapShieldUi().latest()
        d["crafting"] = {"alchemy": [
            craft(1, "Elixir A", [("Peacebloom", 2), ("Empty Vial", 1)]),
            craft(2, "Elixir B", [("Empty Vial", 12), ("Silverleaf", 3)]),
            craft(3, "Odd Elixir", [("Peacebloom", 1.5)]),  # non-whole quantity: keeps the text
            craft(4, "No Mats", []),
        ]}
        want = ["2× Peacebloom; 1× Empty Vial", "12× Empty Vial; 3× Silverleaf", "1.5× Peacebloom", ""]
        p = build_dashboard.build_payload(d)
        self.assertEqual(p["rn"], ["Peacebloom", "Empty Vial", "Silverleaf"])
        self.assertEqual([c["reagents"] for c in p["crafts"]], [[2, 0, 1, 1], [12, 1, 3, 2], "1.5× Peacebloom", ""])
        if NODE:
            out = run_page_js("", "OUT.r = window.__fahd.P.crafts.map(c => c.reagents);", p)
            self.assertEqual(out["r"], want)

    def test_verify_gzip_budget_check(self):
        import random
        import verify
        self.assertEqual(verify.MAX_HTML_GZ_BYTES, 120_000)
        self.assertEqual(verify.html_budget_problems(b"<!doctype html>" + b"<p>ok</p>" * 50_000), [])
        noise = random.Random(7).randbytes(125_000)  # incompressible: gzip -9 stays above 120,000 bytes
        self.assertGreaterEqual(verify.html_gzip_bytes(noise), 120_000)
        self.assertTrue(verify.html_budget_problems(noise))
        n = verify.html_gzip_bytes(b"x" * 1000)
        self.assertTrue(verify.html_budget_problems(b"x" * 1000, limit=n))  # the budget is exclusive: == fails
        self.assertEqual(verify.html_budget_problems(b"x" * 1000, limit=n + 1), [])


@unittest.skipUnless(NODE, "node not available")
class TestV2JsSqueeze(unittest.TestCase):
    def test_squeeze_keeps_literals_signs_and_function_headers(self):
        src = """
  function evidenceHTML(r, strat){  /* a comment */
    const s = "a  //  b", t = 'x /* y */ z';
    if (a - -b > c + +d) return s.replace(/ +/g, " ").split(/[/ ]/);
    const k = x / 2 / y;  // half
    /* multi
       line */
    return typeof v === "number" ? v : null;
  }
"""
        out = build_dashboard.minify_js(src)
        self.assertEqual(out.splitlines(), [
            "function evidenceHTML(r, strat){",
            "const s=\"a  //  b\",t='x /* y */ z';",
            'if(a- -b>c+ +d)return s.replace(/ +/g," ").split(/[/ ]/);',
            "const k=x/2/y;",
            'return typeof v==="number"?v:null;',
            "}",
        ])

    def test_css_keeps_calc_spaces(self):
        self.assertIn("calc(100% - 24px)", build_dashboard.CSS_MIN)

    def test_squeezed_page_js_parses_to_the_same_ast(self):
        probe = subprocess.run([NODE, "--expose-internals", "-e", "require('internal/deps/acorn/acorn/dist/acorn')"],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode:
            self.skipTest("node's bundled acorn parser is not reachable")
        cmp = r"""
const acorn = require('internal/deps/acorn/acorn/dist/acorn'), fs = require('fs');
const strip = n => Array.isArray(n) ? n.map(strip) : (n && typeof n === 'object') ?
  Object.fromEntries(Object.entries(n).filter(([k]) => !['start', 'end', 'loc', 'range'].includes(k)).map(([k, v]) => [k, strip(v)])) : n;
const ast = f => JSON.stringify(strip(acorn.parse(fs.readFileSync(f, 'utf8'), {ecmaVersion: 'latest', sourceType: 'script'})));
console.log(JSON.stringify(process.argv.slice(2).reduce((o, f, i, a) => (i % 2 ? o : o.concat([ast(f) === ast(a[i + 1])])), [])));
"""
        full = build_dashboard.JS.replace("__CHART_JS__", build_dashboard.CHART_JS).replace("__SZ_CAP_BP__", "2200")
        pairs = [(build_dashboard.minify_js(full, squeeze=False), build_dashboard.JS_MIN),
                 (build_dashboard.minify_js(build_dashboard.SCAN_JS, squeeze=False), build_dashboard.SCAN_JS_MIN)]
        with tempfile.TemporaryDirectory() as tmp:
            args = []
            for i, (a, b) in enumerate(pairs):
                for tag, text in (("a", a), ("b", b)):
                    (Path(tmp) / f"{tag}{i}.js").write_text(text, encoding="utf-8")
                    args.append(str(Path(tmp) / f"{tag}{i}.js"))
            (Path(tmp) / "cmp.js").write_text(cmp, encoding="utf-8")
            r = subprocess.run([NODE, "--expose-internals", str(Path(tmp) / "cmp.js")] + args, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(json.loads(r.stdout), [True, True])
        for js in (build_dashboard.JS_MIN, build_dashboard.SCAN_JS_MIN):
            self.assertNotIn("</script", js.lower())
            self.assertNotIn("<!--", js)


if __name__ == "__main__":
    unittest.main()
