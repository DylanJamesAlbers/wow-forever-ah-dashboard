#!/usr/bin/env python3
"""Regression tests from the flip / backtest logic audit (Dec 30, 2026): Forever fees and listing lengths, the ladder walk
of a multi-unit buy, the proven-setup gate's multiple-testing correction and a few edge cases. Stdlib only, offline."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_with_gemini as gem  # noqa: E402
import bnet_ah  # noqa: E402
import honest_grade as hg  # noqa: E402
import trap_filters as tf  # noqa: E402

CT = ZoneInfo("America/Chicago")


class TestForeverFees(unittest.TestCase):
    def test_deposit_rates_match_forever_listing_lengths(self):
        # Forever faction house: 2h 5%, 8h 20%, 24h 60% of the vendor sell price (Neutral x5, handled elsewhere)
        for dur, share in (("2h", 0.05), ("8h", 0.20), ("24h", 0.60)):
            self.assertAlmostEqual(tf.DURATION_H[dur] * tf.DEPOSIT_RATE_PER_HOUR, share)
        self.assertEqual(bnet_ah.OVERNIGHT_DEPOSIT_RATE_8H, 0.20)
        self.assertEqual(bnet_ah.OVERNIGHT_DEPOSIT_RATE_24H, 0.60)
        self.assertAlmostEqual(hg.deposit_24h(50_000, 10_000), 6_000)  # vendor 1g -> 60s per 24h listing
        self.assertEqual(hg.deposit_24h(50_000, 0), 0)  # a known 0 vendor price costs nothing
        self.assertAlmostEqual(hg.deposit_24h(40_000, None, 0.25), 6_000)  # unknown -> 25% of buy proxy

    def test_ah_cut_is_five_percent_of_the_sale(self):
        self.assertEqual(hg.AH_KEEP, 0.95)
        self.assertEqual(tf.AH_KEEP, 0.95)

    def test_no_12h_listing_is_recommended(self):
        # Forever / Classic era has no 12h listing: the overnight screener picks 8h or 24h
        wed = datetime(2026, 12, 30, 23, 30, tzinfo=CT)
        self.assertEqual(bnet_ah._pick_overnight_sell_window(wed, None, 500.0)[1], "8h")
        self.assertEqual(bnet_ah._pick_overnight_sell_window(wed, None, 50.0)[1], "24h")
        self.assertEqual(gem.OVERNIGHT_DURATIONS, {"2h", "8h", "24h"})

    def test_deposit_bleed_uses_8h_by_default(self):
        f = {"spd": 100.0, "total_qty": 200, "auctions": 30, "vendor_sell": 10_000, "market_value": 60_000,
             "median": 62_000}
        res = tf.evaluate_flip(f, 40_000, 58_000, 1)
        # fast seller: one expiry floor (10%) of an 8h deposit (20% of 1g) = 200c
        self.assertEqual(res["deposit_loss_unit"], 200)


class TestLadderWalk(unittest.TestCase):
    def test_short_real_book_is_not_priced_at_the_min(self):
        # regression: buying 4 when the book holds 1 @ 1s and 1 @ 2s used to cost 1s each (the min) because the book
        # could not fill the order; now the walk prices the missing units at the top level -> (1 + 2 + 2 + 2) / 4
        f = {"spd": 100.0, "total_qty": 2, "auctions": 10, "vendor_sell": 0, "book": [[100, 1], [200, 1]],
             "book_complete": True, "market_value": 1_000, "median": 1_000}
        res = tf.evaluate_flip(f, 100, 900, 4)
        self.assertEqual(res["avg_buy"], 175)
        self.assertTrue(any(x["code"] == "thin_market" for x in res["flags"]))

    def test_full_fill_walks_the_ladder(self):
        f = {"spd": 100.0, "total_qty": 30, "auctions": 10, "vendor_sell": 0, "book": [[100, 2], [150, 2], [400, 26]],
             "book_complete": True, "market_value": 1_000, "median": 1_000}
        res = tf.evaluate_flip(f, 100, 900, 4)
        self.assertEqual(res["avg_buy"], 125)

    def test_estimated_book_is_walked_too(self):
        # regression: with no real ladder the cost used to be the min for every unit; the estimated ladder (from the
        # observed qty-within-5% / p10 / p25 / median) is walked now
        f = {"spd": 500.0, "total_qty": 1000, "auctions": 60, "vendor_sell": 0, "min_buyout": 1_000, "qty5": 20,
             "qty15": 60, "p10": 1_200, "p25": 1_400, "median": 1_600, "max_buyout": 3_000, "market_value": 2_000}
        res = tf.evaluate_flip(f, 1_000, 1_900, 200)
        self.assertGreater(res["avg_buy"], 1_000)
        one = tf.evaluate_flip(f, 1_000, 1_900, 1)
        self.assertEqual(one["avg_buy"], 1_000)


class TestGradeEdges(unittest.TestCase):
    def _obs(self, day, low, qty=100, n=10):
        return hg.day_obs(day, [low], med=low * 1.2, qty=qty, listings=n, p10=low * 1.05)

    def test_unknown_rate_never_sells_and_marks_to_market(self):
        g = hg.grade_fair(1_000, 1_500, 5, self._obs("2026-12-01", 900),
                          [self._obs("2026-12-02", 1_600), self._obs("2026-12-03", 1_600)], None, vendor_c=0)
        self.assertEqual(g["status"], "graded")
        self.assertEqual(g["sold"], 0)  # no measured sell-through -> nothing sells
        self.assertEqual(g["net_c"], int(round(5 * (1_500 * 0.95 - 1_000))))  # unsold marked at min(end low, relist)

    def test_zero_quantity_day_fills_nothing(self):
        g = hg.grade_fair(1_000, 1_500, 5, hg.day_obs("2026-12-01", [900], qty=0), [self._obs("2026-12-02", 1_600)], 5.0)
        self.assertEqual(g["status"], "unfilled")

    def test_units_decline_needs_three_pairs(self):
        self.assertIsNone(hg.units_decline_rate([10, 8]))
        self.assertEqual(hg.units_decline_rate([10, 8, 9, 5]), (2 + 0 + 4) / 3)

    def test_window_starts_the_utc_day_after_the_fill(self):
        # 11:30 PM CT on Dec 30 = 05:30 UTC Dec 31: the fill day is the UTC day, the window starts the next UTC day
        fill, days = hg.window_days("2026-12-31T05:30:00Z", 48)
        self.assertEqual(fill, "2026-12-31")
        self.assertEqual(days, ["2027-01-01", "2027-01-02"])


if __name__ == "__main__":
    unittest.main()
