#!/usr/bin/env python3
"""Regression tests for the 2026-12-30 end-to-end verification (offline, no network).

1. Sold/day: the turnover estimate (Forever AH removals minus units listed, never below the units-decline floor) is
   what strict_sold_rates, Market.rate (the backtest's fill model), flip_setups.rate_from_fah (live setup features)
   and edge_research.strict_sell_rate (neutral gaps) all use, and they agree with each other.
2. Fetch: a crafting call that failed in the opening 503 burst gets one late retry once the batch is done.

Run:  python3 scripts/test_verify_audit.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import edge_research  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import flip_setups  # noqa: E402
import honest_grade as hg  # noqa: E402
import sentiment as se  # noqa: E402


def fah_store(rows: dict, start: str = "2026-12-01", updated: str = "2026-12-20T12:00:00Z") -> dict:
    """A fah_history store: {item id: [(lo, med, p10, q, n) per day from start]} (as scripts/test_flip_phase2.py)."""
    items = {}
    for iid, days in rows.items():
        cols = {f: [r[i] for r in days] for i, f in enumerate(("lo", "med", "p10", "q", "n"))}
        items[str(iid)] = {"d0": 0, **cols, "at": updated, "full": 1}
    return {"v": 1, "start": start, "updated": updated, "items": items}


class TestTurnoverSoldRate(unittest.TestCase):
    def test_removed_minus_listed(self):
        # Flask of Supreme Power, 2026-12-30: Forever AH 965.5/day, 435 listed -> 530.5 sold (or cancelled) a day
        self.assertAlmostEqual(hg.turnover_sold_rate(965.5, 435), 530.5)
        self.assertAlmostEqual(hg.turnover_sold_rate(2.4, 2), 0.4)
        self.assertEqual(hg.turnover_sold_rate(5, 9), 0.0)  # removals all explainable by expiries
        self.assertIsNone(hg.turnover_sold_rate(None, 9))
        self.assertIsNone(hg.turnover_sold_rate(5, None))

    def test_ratio_and_estimate(self):
        self.assertAlmostEqual(hg.turnover_ratio(300, 100), 2.0)
        self.assertIsNone(hg.turnover_ratio(300, 0))
        self.assertEqual(hg.sold_estimate(46.5, 530.5), 530.5)
        self.assertEqual(hg.sold_estimate(12.0, 0.0), 12.0)  # never below the floor
        self.assertEqual(hg.sold_estimate(None, 3.0), 3.0)
        self.assertIsNone(hg.sold_estimate(None, None))

    def test_strict_sold_rates_uses_latest_rows(self):
        latest = {"expanded_market": [{"item_id": 1, "sold_per_day": 300, "quantity": 100},
                                      {"item_id": 2, "sold_per_day": 50, "quantity": 100}],
                  "tracked_items": [{"item_id": 1, "sold_per_day": 9999, "quantity": 1}]}  # first row wins
        r = hg.strict_sold_rates({}, {}, latest)
        self.assertEqual(r[1], (200.0, "turnover"))
        self.assertEqual(r[2], (0.0, "turnover"))  # no floor known: the turnover figure (0) stands
        self.assertEqual(hg.strict_sold_rates({}, {}), {})  # without latest: unchanged floor-only behaviour
        self.assertEqual(hg.turnover_ratios(latest), {1: 2.0, 2: 0.0})

    def test_market_rate_applies_tau_to_that_days_listing(self):
        # qty falls 10/day from 200 -> floor 10/day; tau 2 -> 2 x that day's listed units
        rows = [[100, 120, 110, 200 - 10 * i, 20] for i in range(10)]
        st = fah_store({7: rows})
        m0 = hg.Market(st, {})
        m = hg.Market(st, {}, {7: 2.0})
        day = sorted(m.fah[7])[5]
        self.assertAlmostEqual(m0.rate(7, day), 10.0)
        self.assertAlmostEqual(m.rate(7, day), 2.0 * 150)
        self.assertAlmostEqual(m.listed_at(7, day), 150.0)
        self.assertAlmostEqual(hg.Market(st, {}, {7: 0.0}).rate(7, day), 10.0)  # floor wins
        # the live feature uses the same number as the replay
        self.assertAlmostEqual(flip_setups.rate_from_fah(st, 7, day, 2.0), m.rate(7, day))
        self.assertAlmostEqual(flip_setups.rate_from_fah(st, 7, day), m0.rate(7, day))

    def test_neutral_sell_rate_uses_the_sell_house_count(self):
        hist = {"9:5": [["2026-12-2%d" % i, 100, 100, q] for i, q in enumerate([6, 5, 6, 4, 4])]}
        floor = edge_research.strict_sell_rate(hist, 9, 5)
        self.assertAlmostEqual(floor, (1 + 0 + 2 + 0) / 4)
        self.assertAlmostEqual(edge_research.strict_sell_rate(hist, 9, 5, 14.4), 14.4 - 4)
        self.assertAlmostEqual(edge_research.strict_sell_rate(hist, 9, 5, 2.0), floor)  # never below the floor


class TestCommunityTrapCheck(unittest.TestCase):
    """A Community buy-ahead card never says medium/high for an item the Traps tab blocks (long-run downtrend)."""

    @staticmethod
    def mkt(flag: bool) -> dict:
        t = {"med": 100_000}
        if flag:
            t.update(flag="downtrend", crash={"d": "2026-12-19", "pct": -61.5, "rec": False})
        return {"by_id": {1: {"item_id": 1, "name": "Black Lotus", "min_unit": 80_000, "trend": t}}, "names": {}}

    CLAIMS = [{"item": "Black Lotus", "item_id": 1, "direction": "up", "strength": "high", "reason": "raid",
               "sources": [{"url": "u1"}, {"url": "u2"}, {"url": "u3"}], "origin": "curated",
               "catalyst_date": "2027-01-05", "date_confidence": "confirmed"}]

    def test_downtrend_caps_confidence_and_says_why(self):
        ok, _ = se.build_buy_ahead(self.CLAIMS, [], self.mkt(False), "2026-12-30")
        self.assertNotEqual(ok[0]["confidence"], "low")
        self.assertFalse(ok[0]["trap"])
        bad, _ = se.build_buy_ahead(self.CLAIMS, [], self.mkt(True), "2026-12-30")
        self.assertEqual(bad[0]["confidence"], "low")
        self.assertTrue(bad[0]["trap"])
        self.assertIn("Trap check", bad[0]["note"])
        self.assertIn("62%", bad[0]["note"])

    def test_ask_ai_context_carries_the_trap_check(self):
        js = (ROOT / "ask_ai.js").read_text(encoding="utf-8")
        self.assertIn('trap_check: b.trap ? "long-run downtrend', js)
        self.assertNotIn("likely overstated", js)


class TestLateRetryPass(unittest.TestCase):
    def test_recovers_failed_crafting_only(self):
        calls = []

        def ok(name):
            def f():
                calls.append(name)
                return [{"recipe_name": name}]
            return f

        res = {"crafting:alchemy": [{"recipe_name": "x"}], "crafting:tailoring": None, "deals": None}
        task_fns = {"crafting:alchemy": ok("alchemy"), "crafting:tailoring": ok("tailoring"), "deals": ok("deals"),
                    "crafting:cooking": ok("cooking")}  # cooking: skipped by its deadline (missing from res)
        got = fad.late_retry_pass(res, task_fns, sleep=lambda s: None)
        self.assertEqual(sorted(got), ["crafting:cooking", "crafting:tailoring"])
        self.assertEqual(sorted(calls), ["cooking", "tailoring"])  # no retry for successes or deals
        self.assertEqual(res["crafting:tailoring"], [{"recipe_name": "tailoring"}])
        self.assertIsNone(res["deals"])

    def test_budget_and_errors(self):
        t = [0.0]

        def clock():
            return t[0]

        def boom():
            t[0] += 100
            raise RuntimeError("server busy")

        res: dict = {}
        got = fad.late_retry_pass(res, {"crafting:a": boom, "crafting:b": boom}, budget_s=50, clock=clock, sleep=lambda s: None)
        self.assertEqual(got, [])
        self.assertNotIn("crafting:a", res)


if __name__ == "__main__":
    unittest.main(verbosity=1)
