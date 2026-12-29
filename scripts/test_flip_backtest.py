#!/usr/bin/env python3
"""Tests for the honest flip grading (scripts/honest_grade.py) and the walk-forward replay (scripts/flip_backtest.py).

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_dashboard  # noqa: E402
import flip_backtest as fb  # noqa: E402
import honest_grade as hg  # noqa: E402

BUY, SELL = 10_000, 12_000  # 1.00g -> 1.20g


def day(i: int, low: int, src: str = "fah", lows=None, med=11_000, qty=1_000, n=50, p10=None):
    return hg.day_obs(f"2026-12-{i:02d}", lows or [low], med=med, qty=qty, listings=n, p10=p10, src=src)


class TestHonestGrade(unittest.TestCase):
    def test_single_touch_is_not_a_sale(self):
        # one day held at the relist (a single scan), the next day the lowest is back under it
        g = hg.grade(BUY, SELL, 10, day(1, 9_000), [day(2, 12_500), day(3, 11_000)], rate=1_000, vendor_c=0)
        self.assertEqual(g["status"], "graded")
        self.assertEqual((g["held_obs"], g["sold"]), (1, 0))
        self.assertTrue(g["touch"])  # the old grade calls it a hit
        # a median touch alone is not a held day either
        g = hg.grade(BUY, SELL, 10, day(1, 9_000), [day(2, 11_000, med=13_000), day(3, 11_000, med=13_000)], rate=1_000, vendor_c=0)
        self.assertEqual((g["held_days"], g["sold"]), (0, 0))
        self.assertTrue(g["touch"])

    def test_held_above_sells_and_cut_math(self):
        g = hg.grade(BUY, SELL, 10, day(1, 9_000), [day(2, 12_100), day(3, 12_000)], rate=1_000, vendor_c=0)
        self.assertEqual((g["filled"], g["sold"], g["held_days"], g["held_obs"]), (10, 10, 2, 2))
        self.assertEqual(g["net_c"], 10 * (12_000 * 0.95 - 10_000))  # 1,400c/u after the 5% cut
        self.assertTrue(g["win"])
        # two Battle.net scans on ONE day count as two separate observations (high confidence)
        g = hg.grade(BUY, SELL, 5, day(1, 9_000, src="bnet"), [day(2, 0, src="bnet", lows=[12_000, 12_400]), None],
                     rate=1_000, vendor_c=0)
        self.assertEqual((g["held_obs"], g["held_days"], g["sold"], g["conf"]), (2, 1, 5, "high"))

    def test_not_fillable_when_lowest_above_buy(self):
        g = hg.grade(BUY, SELL, 10, day(1, 10_001), [day(2, 12_100), day(3, 12_100)], rate=1_000)
        self.assertEqual((g["status"], g["filled"], g["net_c"]), ("unfilled", 0, 0))
        self.assertIsNone(g["win"])

    def test_partial_fill_and_partial_sell(self):
        # lowest 9,000 (one listing of qty / n = 2 units), median 11,000: a 10,000 buy sits half way -> 26% of 100 units
        fill = day(1, 9_000, med=11_000, qty=100, n=50)
        self.assertEqual(hg.available_at(fill, 9_000), 2)
        self.assertEqual(hg.available_at(fill, 10_000), 26)
        self.assertEqual(hg.available_at(fill, 50_000), 50)  # never more than half of the listed units
        # 30 wanted, 26 fillable; 2 held days x 5/day = 10 sold, 16 unsold marked to the end lowest
        g = hg.grade(BUY, SELL, 30, fill, [day(2, 12_000), day(3, 12_500)], rate=5, vendor_c=0)
        self.assertEqual((g["filled"], g["sold"]), (26, 10))
        self.assertEqual(g["net_c"], round(10 * (12_000 * 0.95 - BUY) + 16 * (12_000 * 0.95 - BUY)))  # end low capped at relist

    def test_deposit_math(self):
        # vendor 400c: 24h deposit = 400 x 2.5%/h x 24h = 240c; sold on window day 2 -> each sold unit paid 1 expiry
        self.assertEqual(hg.deposit_24h(BUY, 400), 240)
        self.assertEqual(hg.deposit_24h(BUY, None, vendor_frac=0.1), 1_000 * 0.025 * 24)  # proxy: 10% of the buy
        g = hg.grade(BUY, SELL, 4, day(1, 9_000), [day(2, 11_000), day(3, 12_000), day(4, 12_000)], rate=2, vendor_c=400)
        # held days 3 and 4: capacity 2 after day 3, 4 after day 4 -> last sale on window day 3 -> 2 expiries each
        self.assertEqual((g["sold"], g["held_days"]), (4, 2))
        self.assertEqual(g["dep_c"], 4 * 240 * 2)
        self.assertEqual(g["net_c"], round(4 * (12_000 * 0.95 - BUY) - 4 * 240 * 2))

    def test_unsold_marked_to_market(self):
        # never held: 10 units valued at the end-of-window lowest 9,000 x 0.95, minus one deposit per window day
        g = hg.grade(BUY, SELL, 10, day(1, 9_500), [day(2, 11_000), day(3, 9_000)], rate=1_000, vendor_c=100)
        dep = hg.deposit_24h(BUY, 100)
        self.assertEqual(g["sold"], 0)
        self.assertEqual(g["net_c"], round(10 * (9_000 * 0.95 - BUY) - 10 * dep * 2))
        self.assertFalse(g["win"])

    def test_pending_and_unobserved(self):
        self.assertEqual(hg.grade(BUY, SELL, 1, day(1, 9_000), [day(2, 12_500)], rate=5, complete=False)["status"], "pending")
        self.assertEqual(hg.grade(BUY, SELL, 1, None, [day(2, 12_500)], rate=5)["status"], "unobserved")
        self.assertEqual(hg.grade(None, SELL, 1, day(1, 9_000), [], rate=5)["status"], "invalid")

    def test_units_decline_rate(self):
        self.assertIsNone(hg.units_decline_rate([100, 90]))
        self.assertEqual(hg.units_decline_rate([100, 90, 95, 80]), (10 + 0 + 15) / 3)

    def test_wilson_lower_bound(self):
        self.assertEqual(hg.wilson_lower(0, 0), 0.0)
        self.assertAlmostEqual(hg.wilson_lower(5, 10), 0.2366, places=4)
        self.assertAlmostEqual(hg.wilson_lower(10, 10), 0.7225, places=4)
        self.assertLess(hg.wilson_lower(49, 67), 49 / 67)

    def test_bankroll_simulation(self):
        trades = [
            {"t_open": "2026-12-01", "t_close": "2026-12-03", "key": 1, "cost_c": 1_500_000, "net_c": 100_000},
            {"t_open": "2026-12-02", "t_close": "2026-12-04", "key": 2, "cost_c": 1_500_000, "net_c": -50_000},  # 100g left: skip
            {"t_open": "2026-12-02", "t_close": "2026-12-04", "key": 3, "cost_c": 900_000, "net_c": -300_000},
            {"t_open": "2026-12-02", "t_close": "2026-12-05", "key": 1, "cost_c": 10_000, "net_c": 5_000},  # item 1 held: skip
            {"t_open": "2026-12-03", "t_close": "2026-12-06", "key": 4, "cost_c": 1_700_000, "net_c": 20_000},  # 10g + 160g freed
        ]
        r = hg.simulate_bankroll(trades, 2_500_000)
        self.assertEqual((r["taken"], r["skipped"]), (3, 2))
        self.assertEqual(r["total_net_c"], 100_000 - 300_000 + 20_000)
        self.assertEqual(r["final_c"], 2_500_000 - 180_000)
        self.assertEqual(r["max_locked_c"], 900_000 + 1_700_000)
        self.assertEqual(r["max_drawdown_c"], 300_000)  # peak 260g after item 1 -> 230g after item 3

    def test_dedupe_and_hold(self):
        p = {"strategy": "plan", "iid": 7, "hold_h": 48}
        picks = [{**p, "t": "2026-12-01T00:00:00Z"}, {**p, "t": "2026-12-02T00:00:00Z"}, {**p, "t": "2026-12-03T00:00:00Z"},
                 {**p, "strategy": "Overnight", "t": "2026-12-02T00:00:00Z"}]
        self.assertEqual([x["t"][:10] for x in fb.dedupe(picks)], ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual(len(fb.dedupe(picks, by_strategy=False)), 2)
        self.assertEqual((fb.parse_hold_h("1–3d"), fb.parse_hold_h("12h"), fb.parse_hold_h(None)), (72, 48, 48))


# --------------------------------------------------------------------------- walk-forward


N_ITEMS = 6
DIP_DAY = 20


def fah_history(n_days: int, future_crash: bool = False) -> dict:
    """Synthetic Forever AH history: steady liquid herbs, a dip on DIP_DAY, optionally a crash afterwards."""
    items = {}
    for k in range(N_ITEMS):
        base = 10_000 + 200 * k
        cols = {f: [] for f in ("lo", "med", "p10", "q", "n")}
        for d in range(n_days):
            f = 0.70 if d == DIP_DAY else (0.3 if future_crash and d > DIP_DAY else 0.9)
            cols["lo"].append(int(base * f))
            cols["p10"].append(int(base * (f + 0.08 if d == DIP_DAY else f + 0.05)))
            cols["med"].append(int(base * (0.97 if d == DIP_DAY else (0.4 if future_crash and d > DIP_DAY else 1.0))))
            cols["q"].append(3_000 - (d % 3) * 100)
            cols["n"].append(120)
        items[str(20_000 + k)] = {"d0": 0, **cols, "at": "2026-11-30T12:00:00Z", "full": 1}
    return {"v": 1, "start": "2026-11-01", "updated": "2026-11-30T12:00:00Z", "items": items}


CATALOG = {str(20_000 + k): {"name": f"Test Herb {k}", "category": "herbs", "quality": "COMMON", "vendor_sell": 100}
           for k in range(N_ITEMS)}
EMPTY_BNET = {"version": 4, "dates": [], "items": {}, "runs": []}


class TestWalkForward(unittest.TestCase):
    def picks(self, fah: dict, sc: dict, bnet: dict = EMPTY_BNET) -> list[dict]:
        ctx = fb.make_ctx(fah, bnet, copy.deepcopy(CATALOG), sc, {})
        return fb.walk_forward_day(ctx, "2026-11-21")  # day index 20 = DIP_DAY

    def test_selection_uses_the_live_functions_and_picks_the_dip(self):
        picks = self.picks(fah_history(DIP_DAY + 1), {})
        self.assertTrue(picks)
        self.assertIn("plan", {p["strategy"] for p in picks})
        for p in picks:
            self.assertLess(p["buy_c"], p["sell_c"])
            self.assertGreaterEqual(p["qty"], 1)
            self.assertLessEqual(p["buy_c"] * p["qty"], 250 * 10_000 * 0.22 + 1)  # the live per-item bankroll cap

    def test_no_look_ahead(self):
        """Data after D (a later crash, later Battle.net scans, calls graded later) must not change the picks at D."""
        sc_past = {"calls": [{"call_id": "a", "category": "flip", "status": "open", "created_at_utc": "2026-11-20T00:00:00Z"}]}
        sc_future = {"calls": [
            {"call_id": "a", "category": "flip", "status": "miss", "created_at_utc": "2026-11-20T00:00:00Z",
             "graded_at_utc": "2026-11-25T00:00:00Z"},
            {"call_id": "b", "category": "flip", "status": "hit", "created_at_utc": "2026-11-24T00:00:00Z",
             "graded_at_utc": "2026-11-26T00:00:00Z"}]}
        bnet_future = {"version": 4, "dates": ["2026-11-23"], "runs": [],
                       "items": {str(20_000 + k): [[0, 1_000, 2_000, 50, 5]] for k in range(N_ITEMS)}}
        base = self.picks(fah_history(DIP_DAY + 1), sc_past)
        full = self.picks(fah_history(DIP_DAY + 6, future_crash=True), sc_future, bnet_future)
        self.assertTrue(base)
        self.assertEqual(json.dumps(base, sort_keys=True), json.dumps(full, sort_keys=True))

    def test_scorecard_at_hides_later_grades(self):
        sc = {"calls": [{"status": "hit", "created_at_utc": "2026-11-20T00:00:00Z", "graded_at_utc": "2026-11-23T00:00:00Z"},
                        {"status": "hit", "created_at_utc": "2026-11-23T00:00:00Z", "graded_at_utc": "2026-11-23T01:00:00Z"}]}
        calls = fb.scorecard_at(sc, datetime(2026, 11, 22, tzinfo=timezone.utc))["calls"]
        self.assertEqual([c["status"] for c in calls], ["open"])

    def test_graded_end_to_end_and_bnet_preferred(self):
        fah = fah_history(DIP_DAY + 4)
        bnet = {"version": 4, "dates": ["2026-11-22"], "runs": [],
                "items": {"20003": [[0, 12_000, 12_500, 2_000, 100]]}}
        res = fb.run(fah, bnet, copy.deepcopy(CATALOG), {}, {}, [], days=["2026-11-21"], scans=False)
        graded = [p for p in res["walk_forward"] if p["status"] == "graded"]
        self.assertTrue(graded)
        m = res["market"]
        self.assertEqual(m.obs(20003, "2026-11-22")["src"], "bnet")
        self.assertEqual(m.obs(20002, "2026-11-22")["src"], "fah")
        self.assertEqual(m.obs(20002, "2026-11-22", fah_low="snapshot")["low"], fb.snap_min(m.fah[20002]["2026-11-22"]))
        rep = fb.report(res)
        self.assertEqual(rep["walk_forward"]["raw"]["picks"], len(res["walk_forward"]))
        self.assertIn("fah_snapshot_low", rep["sensitivity"])


class TestPanel(unittest.TestCase):
    def test_panel_renders_from_report_and_is_skipped_without_it(self):
        self.assertEqual(build_dashboard.render_flip_backtest(None), "")
        s = {"picks": 10, "resolved": 9, "filled": 8, "win_rate_pct": 25.0, "win_wilson_lb_pct": 7.1, "touch_rate_pct": 75.0,
             "touch_wilson_lb_pct": 40.9, "median_net_g": -0.5, "mean_net_g": -1.25}
        fbr = {"walk_forward": {"dedup": s, "by_strategy": [{"key": "plan", **s}], "window": {"first": "2026-11-20", "last": "2026-12-28"},
                                "bankroll_plan_cards": {"total_net_g": -12.5, "taken": 6}, "top_winners": [{"name": "Dreamfoil", "net_g": 6.6}],
                                "top_losers": [{"name": "Righteous Orb", "net_g": -46.9}]}}
        html = build_dashboard.render_flip_backtest(fbr)
        for want in ('id="honest-bt"', "25%", "75%", "-12.50g", "Dreamfoil +6.60g", "Righteous Orb -46.90g", "plan"):
            self.assertIn(want, html)


if __name__ == "__main__":
    unittest.main()
