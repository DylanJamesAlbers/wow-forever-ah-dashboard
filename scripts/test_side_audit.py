#!/usr/bin/env python3
"""Regression tests for the side-strategy audit (neutral AH gaps, live vendor flips, My profits ledger math).

Run: python3 -m unittest scripts.test_side_audit   (from the repo root)
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import edge_research as er  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def pts(days: dict) -> list:
    """{day: [(min, median), ...]} -> history points."""
    out = []
    for d, xs in days.items():
        for mn, med in xs:
            out.append([d, mn, med, 10])
    return out


class TestNeutralGaps(unittest.TestCase):
    def test_day_uses_median_of_snapshots_not_last(self):
        p = [["2026-12-01", 100, 200, 1], ["2026-12-01", 300, 400, 1], ["2026-12-01", 900, 900, 1]]
        lv = er.daily_levels(p)
        self.assertEqual(lv["2026-12-01"], (300, 400))  # last snapshot would be (900, 900)

    def test_sell_at_lowest_ask_minus_cut(self):
        # sell house: lowest ask 1000, median listing 2000; buy house median listing 500
        sell = pts({"d1": [(1000, 2000)], "d2": [(1000, 2000)], "d3": [(1000, 2000)]})
        buy = pts({"d1": [(400, 500)], "d2": [(400, 500)], "d3": [(400, 500)]})
        r = er.neutral_gap_days(sell, buy, er.NEUTRAL_KEEP)
        self.assertEqual(r["sell_med_c"], 999)  # undercut the cheapest listing by 1c, not the 2000 median listing
        self.assertEqual(r["buy_med_c"], 500)
        self.assertEqual(r["net_per_unit_c"], int(999 * 0.85 - 500))
        self.assertEqual(r["days_positive"], 3)

    def test_neutral_cut_is_15_percent(self):
        self.assertEqual(er.NEUTRAL_KEEP, 0.85)
        self.assertEqual(er.AH_KEEP, 0.95)

    def test_deposit_note_neutral_is_5x(self):
        self.assertEqual(er.NEUTRAL_DEPOSIT_MULT, 5)
        # 24h faction deposit = 60% of vendor price (Blizzard forum, Nov 9 2026); neutral 5x = 300%
        self.assertAlmostEqual(er.DEP_RATE_H * 24, 0.60)

    def test_gear_excluded_from_persistent(self):
        res = json.loads((ROOT / "data" / "edge_research.json").read_text(encoding="utf-8"))
        for p in res["neutral"].get("persistent") or []:
            self.assertFalse(p.get("gear"), p.get("name"))
            self.assertNotIn(p.get("name"), ("Magister's Bindings", "Devout Gloves", "Green Winter Clothes"))

    def test_home_neutral_confirmed_label(self):
        res = json.loads((ROOT / "data" / "edge_research.json").read_text(encoding="utf-8"))
        nt = next(v["text"] for v in res["verdicts"] if v["area"] == "neutral")
        self.assertIn("Blackwater 117", nt)
        self.assertNotIn("unverified", nt.lower())
        self.assertIn("cheapest listing there", nt)


class TestVendorFallback(unittest.TestCase):
    def test_checked_fah_vendor_price_used_when_catalog_lacks_it(self):
        cache = {"vendor_snaps": [{"as_of": "x", "rows": [
            [18340, "Eidolon Talisman", 1, 23599, 28853, 39373, 1, "LONG"],
            [273127, "Golem Heart", 1, 5000, 25000, 5750, 1, "LONG"],
            [5, "Odd", 1, 100, 900, 200, 1, "LONG"],
        ]}]}
        got = er.checked_fah_vendor_prices({}, cache, None, {273127})
        self.assertEqual(got.get(18340), 28853)
        self.assertNotIn(273127, got)  # unverified
        self.assertNotIn(5, got)  # market value under the vendor price

    def test_catalog_price_wins(self):
        cache = {"vendor_snaps": [{"as_of": "x", "rows": [[7, "X", 1, 100, 900, 2000, 1, "LONG"]]}]}
        self.assertNotIn(7, er.checked_fah_vendor_prices({"7": {"vendor_sell": 500}}, cache, None, set()))

    def test_known_bad_never_added(self):
        cache = {"vendor_snaps": [{"as_of": "x", "rows": [[273125, "Lich", 1, 5000, 25000, 30000, 1, "LONG"]]}]}
        self.assertNotIn(273125, er.checked_fah_vendor_prices({}, cache, None, set()))


NODE = r'''
const fs = require("fs");
const P = require(process.argv[2]);
let pass = 0, fail = 0;
function ok(c, m) { if (c) pass++; else { fail++; console.log("FAIL " + m); } }
const NOW = 1798582012, TZ = -6 * 3600;
function load(f) { return P.extractLedger(P.parseSavedVariables(fs.readFileSync(f, "utf8")))["PvE Alliance"]; }
const carry = P.analyzeRealm(load(process.argv[3]), { now: NOW, tz: TZ });
const bar = carry.items["12359"];
ok(bar && bar.openCrafted === 15 && bar.openCraftedCost === 45000, "carried crafted stock (rolled-up rows) counts as unsold crafted stock");
const vc = P.analyzeRealm(load(process.argv[4]), { now: NOW, tz: TZ });
const t = vc.totals.all;
ok(t.craftProfit === 0 && Math.abs(t.estProfit - 29595) < 1e-6, "50g vendor Black Lotus with 15-17g purchases is an estimated cost, kept out of profit (got " + t.craftProfit + ", est " + t.estProfit + ")");
ok(vc.crafts[1] && vc.crafts[1].est === true, "craft marked estimated");
ok(t.deposits === 0 && t.depositsEst === 3000, "expired listing without a recorded deposit estimated from the item's sales (got " + t.depositsEst + ")");
console.log("node: " + pass + " passed, " + fail + " failed");
process.exit(fail ? 1 : 0);
'''


class TestProfits(unittest.TestCase):
    def test_profits_matches_addon(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node missing")
        gen = ROOT / "scripts" / "fixtures"
        carry, vc = gen / "audit_carry_fixture.txt", gen / "audit_vendor_fixture.txt"
        if not (carry.exists() and vc.exists()):
            self.skipTest("audit fixtures not generated")
        r = subprocess.run([node, "-", str(ROOT / "profits.js"), str(carry), str(vc)], input=NODE, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_flip_deposits_label(self):
        js = (ROOT / "profits.js").read_text(encoding="utf-8")
        self.assertIn("Lost deposits, all listings (crafted and bought)", js)
        self.assertNotIn("x.pnl - x.craftProfit", js)


if __name__ == "__main__":
    unittest.main()
