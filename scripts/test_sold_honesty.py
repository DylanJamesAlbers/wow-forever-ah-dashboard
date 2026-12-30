#!/usr/bin/env python3
"""Sold-per-day honesty: sections outside the backtest use the stricter units-decline sold/day where the history has
one, and say so when they fall back to Forever AH's count (which runs about 13x higher).

    python3 scripts/test_sold_honesty.py
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as bd  # noqa: E402
import edge_research as er  # noqa: E402
import honest_grade as hg  # noqa: E402
import sentiment  # noqa: E402
import trap_filters as tf  # noqa: E402


class TestStrictRates(unittest.TestCase):
    def test_fah_daily_quantity_then_bnet_fallback(self):
        # 16 daily quantities: declines of 10 every other day -> mean positive drop over the last 14 pairs
        q = [100 - 10 * (i // 2) for i in range(16)]
        store = {"v": 1, "start": "2026-12-01", "items": {"5": {"d0": 0, "lo": [1] * 16, "med": [1] * 16, "p10": [1] * 16,
                                                              "q": q, "n": [1] * 16}}}
        bnet = {"dates": [f"2026-12-{d:02d}" for d in range(1, 11)],
                "items": {"5": [[i, 1, 0, 999, 1] for i in range(10)],
                          "7": [[i, 1, 0, 50 - 3 * i, 1] for i in range(10)]}}
        rates = hg.strict_sold_rates(store, bnet)
        self.assertEqual(rates[5][1], "fah")
        self.assertAlmostEqual(rates[5][0], hg.units_decline_rate(q))
        self.assertEqual(rates[7], (3.0, "bnet"))

    def test_neutral_history_uses_one_quantity_per_day(self):
        pts = []
        for day, qty in enumerate([100, 90, 80, 70, 60, 50]):
            pts += [[f"2026-12-{day + 1:02d}", 1, 1, qty], [f"2026-12-{day + 1:02d}", 1, 1, qty + 40]]
        self.assertEqual(er.daily_qty(pts), [120, 110, 100, 90, 80, 70])
        self.assertAlmostEqual(er.strict_sell_rate({"9:1": pts}, 9, 1), 10.0)
        self.assertIsNone(er.strict_sell_rate({}, 9, 1))


class TestNeutralDeposit(unittest.TestCase):
    def test_neutral_24h_deposit_is_five_times_sixty_percent(self):
        p = {"iid": 1, "dir": "111->neutral", "net_per_unit_c": 10000}
        er.add_neutral_net(p, {1: 5000})
        self.assertEqual(p["deposit_c"], 15000)  # 5000 x 60% x 5
        self.assertEqual(p["net_after_deposit_c"], -5000)
        f = {"iid": 1, "dir": "neutral->111", "net_per_unit_c": 10000}
        er.add_neutral_net(f, {1: 5000})
        self.assertEqual(f["deposit_c"], 3000)  # faction sale: 60% of vendor
        u = {"iid": 2, "dir": "111->neutral", "net_per_unit_c": 100}
        er.add_neutral_net(u, {})
        self.assertIsNone(u["net_after_deposit_c"])

    def test_current_output_reports_strict_rate_and_net_after_deposit(self):
        path = ROOT / "data" / "edge_research.json"
        if not path.exists():
            self.skipTest("no edge_research.json")
        ne = json.loads(path.read_text(encoding="utf-8"))["neutral"]
        home = [p for p in ne.get("persistent") or [] if p.get("house_id") == 117]
        self.assertTrue(home)
        self.assertTrue(any(p.get("sell_side_sold_strict") is not None for p in home))
        text = ne.get("verdict_text") or ""
        self.assertIn("Sold/day (est.) on the selling house", text)
        self.assertNotIn("/day sold)", text)  # no bare Forever AH count left in the neutral verdict


class TestLiveSizing(unittest.TestCase):
    def sz(self, qty, liq, depth, section="overnight"):
        return {"qty": qty, "unit_c": 1000, "liq": liq, "depth": depth, "cap": None, "lot": None, "bind": "depth",
                "bankroll_g": 250.0}

    def test_overnight_batch_capped_by_stricter_rate(self):
        d = {"overnight_candidates": {"bankroll_g": 250.0, "candidates": [
            {"item_id": 1, "item_name": "A", "suggested_qty": 209, "est_net_profit_g": 20.9, "max_budget_g": 7.77,
             "sizing": self.sz(209, 209, 225)},
            {"item_id": 2, "item_name": "B", "suggested_qty": 5, "sizing": self.sz(5, 500, 5)},
            {"item_id": 3, "item_name": "C", "suggested_qty": 8, "sizing": self.sz(8, 80, 8)}]}}
        a = {"overnight_buy_before_bed": [{"item_id": 1, "item_name": "A", "sizing": dict(self.sz(209, 209, 225), cap=209)}],
             "flip_candidates": [{"item": "B", "batch_size": "5", "sizing": self.sz(5, 500, 5, "flips")}]}
        n = bd.cap_batches_by_strict_sold(d, a, {1: 127.6, 2: 4.0})
        c = d["overnight_candidates"]["candidates"]
        self.assertEqual(c[0]["sizing"]["qty"], 31)  # floor(127.6 x 0.25)
        self.assertEqual(c[0]["suggested_qty"], 31)
        self.assertEqual(c[1]["sizing"]["qty"], 1)  # floor(4.0 x 0.25)
        self.assertEqual(c[2]["sizing"]["qty"], 8)  # no stricter rate: unchanged
        self.assertEqual(a["overnight_buy_before_bed"][0]["sizing"]["qty"], 31)
        self.assertEqual(a["flip_candidates"][0]["sizing"]["qty"], 4)  # flips: 100% of a day
        self.assertEqual(a["flip_candidates"][0]["batch_size"], "4")
        self.assertEqual(n, 4)  # A overnight, A buy-before-bed, B overnight, B flip
        # the page JS rescales from data-sz: the capped liquidity is what it carries
        self.assertEqual(bd.sizing_attr(c[0]["sizing"])[2], 31)

    def test_deal_lots_are_left_whole(self):
        lot = {"qty": 1, "unit_c": 5000, "liq": 80, "depth": None, "cap": None, "lot": 1, "bind": "lot", "bankroll_g": 250.0}
        d = {"deals": [{"item_id": 9, "sizing": lot}]}
        bd.cap_batches_by_strict_sold(d, {}, {9: 0.5})
        self.assertEqual(d["deals"][0]["sizing"], lot)
        self.assertEqual(tf.SIZING_LIQ_DAYS["overnight"], 0.25)


class TestCommunityLabels(unittest.TestCase):
    def test_price_context_carries_strict_rate(self):
        mkt = {"by_id": {4: {"item_id": 4, "min_unit": 100, "sold_per_day": 900.0, "sold_strict": 12.34, "sold_strict_src": "fah"}}}
        pc = sentiment.price_context(4, mkt)
        self.assertEqual(pc["sold_strict"], 12.3)
        self.assertEqual(pc["sold_per_day"], 900.0)

    def test_js_labels(self):
        js = (ROOT / "sentiment.js").read_text(encoding="utf-8")
        self.assertIn("Sold / day (est.)", js)
        self.assertIn("Forever AH count, likely overstated", js)
        self.assertIn("Sold/day (est.)", js)


if __name__ == "__main__":
    unittest.main()
