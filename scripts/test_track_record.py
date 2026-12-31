#!/usr/bin/env python3
"""Tests for the user's own track record (profits.js trackRecord, computed in the browser from the loaded ledger) and the
Darkmoon pre-faire rule (scripts/darkmoon_prefaire.py): the track record's net equals the Ledger's flip profit, holds and
the concentration split are consistent, nothing personal is committed, and the rule's grade / gate / split are honest.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import darkmoon_prefaire as dp  # noqa: E402
import fah_history  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "profits.js"
FIX = ROOT / "scripts" / "fixtures" / "ledger_fixture.txt"

NODE = r'''
const fs = require("fs"); const P = require(process.argv[2]);
const env = P.parseSavedVariables(fs.readFileSync(process.argv[3], "utf8"));
const realms = P.extractLedger(env); const out = {};
for (const k of Object.keys(realms)) {
  const vm = P.viewModel(realms[k], { now: 1798000000, tz: -6 * 3600 }); const t = vm.track;
  out[k] = { n: t.all.n, wins: t.all.wins, net: t.all.net, flip: vm.analysis.totals.all.flipProfit, hold: t.medianHoldH,
    fast: t.fast.n, slow: t.slow.n, timed: vm.analysis.flipSegs.filter(s => s.bt !== null).length, segs: vm.analysis.flipSegs.length,
    rest: t.rest ? t.rest.net : null, top: t.top ? t.top.net : null, best: t.best.length, worst: t.worst.length };
}
console.log(JSON.stringify(out));
'''


class TrackRecordJS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node not found")
        res = subprocess.run([node, "-", str(JS), str(FIX)], input=NODE, capture_output=True, text=True, check=True)
        cls.out = json.loads(res.stdout)

    def test_net_matches_ledger_flip_profit(self):
        for k, r in self.out.items():
            self.assertAlmostEqual(r["net"], r["flip"], delta=1, msg=k)

    def test_counts_and_split_are_consistent(self):
        any_sales = False
        for k, r in self.out.items():
            self.assertLessEqual(r["wins"], r["n"], k)
            self.assertLessEqual(r["fast"] + r["slow"], r["n"], k)
            if r["n"]:
                any_sales = True
                self.assertIsNotNone(r["top"], k)
                self.assertAlmostEqual(r["top"] + r["rest"], r["net"], delta=1, msg=k)
            if r["timed"]:
                self.assertIsNotNone(r["hold"], k)
                self.assertGreaterEqual(r["hold"], 0, k)
        self.assertTrue(any_sales, "the fixture has at least one resale of bought units")

    def test_card_is_client_side_only(self):
        js = JS.read_text(encoding="utf-8")
        self.assertIn("Your track record", js)
        self.assertIn("trackRecord: trackRecord", js)
        code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
        self.assertNotIn("fetch(", code)
        self.assertNotIn("XMLHttpRequest", code)
        # no ledger-derived file is committed: the only own-flip output is computed in the browser
        for p in (ROOT / "data").glob("*"):
            self.assertFalse(re.search(r"track_record_own|my_flips|ledger", p.name), p.name)


def _hist(points: dict) -> dict:
    h = fah_history.empty()
    for iid, pts in points.items():
        fah_history._set_points(h, str(iid), pts)
    return h


def _row(lo):
    return [lo, lo, lo, 10, 10]


class DarkmoonPrefaire(unittest.TestCase):
    def setUp(self):
        self.base = {"items": [{"item_id": 100 + i, "name": f"Card {i}", "kind": "card", "vendor_c": 0} for i in range(10)]
                     + [{"item_id": 999, "name": "Deck", "kind": "deck"}]}
        self.f = dp.FAIRES[0]

    def _series(self, buy, sells, presale=None):
        pts = {dp._shift(self.f["start"], -dp.BUY_OFFSET): _row(buy)}
        for d, v in zip(dp.sell_days(self.f), sells):
            pts[d] = _row(v)
        pts[self.f["turnins"]] = _row(presale if presale is not None else buy)  # turn-in day itself is NOT a sell day
        return pts

    def test_sell_window_starts_the_day_after_turnins(self):
        days = dp.sell_days(self.f)
        self.assertEqual(days[0], dp._shift(self.f["turnins"], 1))
        self.assertEqual(days[-1], self.f["end"])

    def test_worst_day_grade_with_cut_and_deposit(self):
        h = _hist({c["item_id"]: self._series(10_000, [30_000, 20_000, 25_000, 40_000]) for c in self.base["items"] if c["kind"] == "card"})
        g = dp.grade_faire(h, dp.cards(self.base), self.f, dp.BUY_OFFSET, None, "worst")
        self.assertEqual(g["n"], 10)
        self.assertEqual(g["nets"][0], round((20_000 - 1) * 0.95 - 10_000))  # vendor 0 -> no deposit
        self.assertTrue(g["proven"])

    def test_losing_cards_fail_the_gate(self):
        h = _hist({c["item_id"]: self._series(30_000, [20_000, 25_000, 28_000, 29_000]) for c in self.base["items"] if c["kind"] == "card"})
        res = dp.analyze(h, self.base)
        self.assertFalse(res["gate"]["train_proven"])
        self.assertFalse(res["gate"]["proven"])

    def test_one_faire_is_never_proven_validate_pending(self):
        h = _hist({c["item_id"]: self._series(10_000, [30_000] * 4) for c in self.base["items"] if c["kind"] == "card"})
        res = dp.analyze(h, self.base)
        self.assertTrue(res["gate"]["train_proven"])
        self.assertEqual(res["gate"]["validate_status"], "pending")
        self.assertFalse(res["gate"]["proven"])
        card = dp.render_card(res)
        self.assertIn("not proven", card)
        self.assertIn("pending", card)

    def test_validate_skips_cards_above_previous_faire_prices(self):
        v = dp.FAIRES[1]
        pts = {}
        for c in dp.cards(self.base):
            s = self._series(10_000, [30_000] * 4)
            s[dp._shift(v["start"], -dp.BUY_OFFSET)] = _row(50_000)  # dearer than last faire's listing-day lows
            for d in dp.sell_days(v):
                s[d] = _row(60_000)
            pts[c["item_id"]] = s
        g = dp.grade_faire(_hist(pts), dp.cards(self.base), v, dp.BUY_OFFSET, self.f, "worst")
        self.assertEqual(g["n"], 0)
        self.assertEqual(g["skipped"], 10)

    def test_render_escapes_and_handles_missing(self):
        self.assertEqual(dp.render_card(None), "")
        res = {"rule": "<b>x</b>", "verdict": "v", "faires": [], "gate": {}}
        self.assertIn("&lt;b&gt;", dp.render_card(res))

    def test_saved_result_matches_the_cache(self):
        path = ROOT / "data" / "darkmoon_prefaire.json"
        if not path.exists() or not dp.CACHE_PATH.exists():
            self.skipTest("no saved result")
        saved = json.loads(path.read_text(encoding="utf-8"))
        h = fah_history.load(dp.CACHE_PATH)
        res = dp.analyze(h, json.loads(dp.BASELINE_PATH.read_text(encoding="utf-8")))
        self.assertEqual(saved["gate"], res["gate"])
        self.assertEqual(saved["faires"][0].get("worst", {}).get("stats"), res["faires"][0].get("worst", {}).get("stats"))


if __name__ == "__main__":
    unittest.main()
