#!/usr/bin/env python3
"""Tests for scripts/classic_patterns.py: placeholder filter, fees, rules, verdicts, the card and the build hook."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import classic_patterns as cp  # noqa: E402
import honest_grade as hg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def days(start: str, n: int) -> list[str]:
    return [cp.sh(start, i) for i in range(n)]


class TestClassicPatterns(unittest.TestCase):
    def setUp(self):
        cp.VENDOR = {}

    def test_placeholder_series_dropped(self):
        flat = {d: 33323 for d in days("2026-11-10", 40)}
        self.assertFalse(cp.is_real(flat))
        real = {d: 10000 + (i % 5) * 300 for i, d in enumerate(days("2026-11-10", 40))}
        self.assertTrue(cp.is_real(real))
        self.assertFalse(cp.is_real({d: i for i, d in enumerate(days("2026-11-10", 5))}))  # too short

    def test_net_includes_cut_and_deposit(self):
        n = cp.net(10000, 20000, "1")
        exp = round((20000 - 1) * hg.AH_KEEP - 10000 - hg.deposit_24h(10000, None))
        self.assertEqual(n, exp)
        self.assertLess(cp.net(10000, 10000, "1"), 0)  # flat price always loses after fees

    def test_event_rule_worst_vs_median(self):
        lo = {"2026-11-30": 10000, "2026-12-10": 30000, "2026-12-11": 12000, "2026-12-12": 30000}
        s = {"a|alliance": {"1": lo}}
        sell = ["2026-12-10", "2026-12-11", "2026-12-12"]
        w = cp.rule_event(s, ["a|alliance"], ["1"], "2026-11-30", sell, True)[0][1]
        m = cp.rule_event(s, ["a|alliance"], ["1"], "2026-11-30", sell, False)[0][1]
        self.assertLess(w, m)
        self.assertEqual(cp.rule_event(s, ["a|alliance"], ["1"], "2026-11-01", sell), [])  # no buy-day price: no trade

    def test_forever_sell_window_starts_after_turnins(self):
        self.assertEqual(cp.faire_sell_days("dec", True)[0], "2026-12-10")
        self.assertEqual(cp.faire_sell_days("dec", False)[0], "2026-12-08")
        self.assertEqual(cp.faire_sell_days("dec", True)[-1], "2026-12-13")

    def test_meanrev_no_lookahead_and_split(self):
        ds = days("2026-11-10", 50)
        lo = {d: 50000 for d in ds}
        for i, d in enumerate(ds):
            lo[d] += (i % 3) * 100
        lo[ds[30]] = 30000  # a 40% dip, recovers next day
        s = {"a|alliance": {"1": lo}}
        tr, va, bc, bb = cp.rule_meanrev(s, ["a|alliance"], {"1": {"group": "consumable"}}, 0.3)
        allt = tr + va
        self.assertEqual(len(allt), 1)
        self.assertGreater(allt[0][1], 0)
        self.assertEqual(len(va) == 1, ds[30] >= cp.SPLIT_DAY)

    def test_holds_needs_ci_and_winrate(self):
        self.assertFalse(cp.holds(None))
        self.assertFalse(cp.holds({"n": 20, "mean_g": 1, "ci_lo": -0.1, "wr": 0.6}))
        self.assertFalse(cp.holds({"n": 20, "mean_g": 1, "ci_lo": 0.1, "wr": 0.5}))
        self.assertTrue(cp.holds({"n": 20, "mean_g": 1, "ci_lo": 0.1, "wr": 0.6}))

    def test_cluster_bootstrap_needs_three_houses(self):
        self.assertEqual(cp.boot_ci({"a": [1], "b": [2]}), (None, None))
        lo, hi = cp.boot_ci({"a": [10000], "b": [20000], "c": [30000]})
        self.assertLessEqual(lo, hi)

    def test_saved_result_and_card(self):
        p = ROOT / "data" / "classic_patterns.json"
        if not p.exists():
            self.skipTest("no saved result")
        res = json.loads(p.read_text())
        ids = {x["id"] for x in res["patterns"]}
        for need in ("dmf_prefaire_d7", "dmf_d7_spread", "raid_open_d7", "dow", "winter_veil", "crash_recovery", "meanrev_30"):
            self.assertIn(need, ids)
        for x in res["patterns"]:
            self.assertIn("verdict", x)
            if x["classic_holds"]:
                self.assertTrue(cp.holds(x["classic"]["train"]) and cp.holds(x["classic"]["validate"]))
        html = cp.render_card(res)
        self.assertIn('id="classic-patterns"', html)
        self.assertIn("Classic evidence", html)
        self.assertEqual(cp.render_card({}), "")
        # no personal data / account names in the saved file
        txt = p.read_text().lower()
        for bad in ("savedvariables", "wtf/", "account"):
            self.assertNotIn(bad, txt)

    def test_build_hook(self):
        import build_dashboard as bd  # noqa: PLC0415
        self.assertEqual(bd.render_classic_patterns({}), "")
        self.assertIn("render_classic_patterns()", (ROOT / "scripts" / "build_dashboard.py").read_text())
        res = json.loads((ROOT / "data" / "classic_patterns.json").read_text()) if (ROOT / "data" / "classic_patterns.json").exists() else None
        if res:
            ph = bd.render_classic_patterns(res)
            self.assertIn('data-src="data/classic_patterns_card.html?v=', ph)  # lazy: the table is not in the page
            self.assertNotIn("<table", ph)
            self.assertIn("<table", bd.CLASSIC_CARD_HTML)


if __name__ == "__main__":
    unittest.main()
