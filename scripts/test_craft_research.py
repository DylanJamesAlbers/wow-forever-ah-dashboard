#!/usr/bin/env python3
"""Tests for scripts/craft_research.py: recipe-book parsing from the addon capture, the reagent ladder (lowest / p10 /
median / too deep), vendor reagents, own intermediates, craft net after the 5% cut and a lost 24h deposit, the
walk-forward train/validate split (no peeking: a recipe that only pays on validate days is not picked), the recovery
summary, the Stats card (escaping, empty state) and the saved research file.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import craft_research as cr  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

LUA = '''
AuctionTrendsCharDB = {
["recipes"] = {
["Tailoring"] = {
["at"] = 1,
["skill"] = {
["at"] = 1,
["diff"] = {
[100] = 1,
},
["max"] = 300,
["level"] = 238,
["v"] = 1,
},
["list"] = {
[100] = {
500,
1,
1,
0,
501,
4,
2321,
1,
},
[101] = {
502,
1,
1,
1,
503,
2,
},
},
},
["version"] = 1,
["Alchemy"] = {
["at"] = 2,
["skill"] = {
["at"] = 2,
["level"] = 300,
},
["list"] = {
[200] = {
600,
1,
2,
0,
601,
3,
},
},
},
},
}
'''


def days(n: int, start: str = "2026-12-01") -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def cache_with(hist: dict, recipes: dict, info: dict | None = None, vendor: dict | None = None) -> dict:
    return {"recipes": recipes, "hist": {str(k): v for k, v in hist.items()},
            "items": {str(k): v for k, v in (info or {}).items()}, "vendor_reagents": {str(k): v for k, v in (vendor or {}).items()}}


def flat(lo: int, med: int, p10: int, q, ds: list[str]) -> list:
    qs = q if isinstance(q, list) else [q] * len(ds)
    return [[d, lo, med, p10, qq] for d, qq in zip(ds, qs)]


class ParseTests(unittest.TestCase):
    def test_parse_book(self):
        b = cr.parse_recipe_book(LUA)
        self.assertEqual(b["Tailoring"]["level"], 238)
        self.assertEqual(b["Alchemy"]["level"], 300)
        self.assertEqual(set(b["Tailoring"]["recipes"]), {"100", "101"})
        self.assertEqual(b["Tailoring"]["recipes"]["100"]["reagents"], [[501, 4], [2321, 1]])
        self.assertEqual(b["Tailoring"]["recipes"]["101"]["cd"], 1)
        self.assertEqual(b["Alchemy"]["recipes"]["200"], {"product": 600, "ymin": 1, "ymax": 2, "cd": 0, "reagents": [[601, 3]]})
        self.assertNotIn("200", b["Tailoring"]["recipes"])  # no bleed between professions


class LadderTests(unittest.TestCase):
    def setUp(self):
        ds = days(3)
        self.m = cr.Market(None, cache_with({1: flat(100, 300, 150, 100, ds)}, {}, {5: {"buy": 50}}, {7: 40}))
        self.d = ds[0]

    def test_ladder(self):
        self.assertEqual(self.m.buy_cost(1, self.d, 1), 100)     # single unit: the lowest
        self.assertEqual(self.m.buy_cost(1, self.d, 10), 150)    # <=10% of listed: p10
        self.assertEqual(self.m.buy_cost(1, self.d, 40), 300)    # <=50%: median
        self.assertIsNone(self.m.buy_cost(1, self.d, 80))        # deeper than half the book: not buyable
        self.assertIsNone(self.m.buy_cost(1, "2027-01-01", 1))   # no data that day

    def test_vendor(self):
        self.assertEqual(self.m.buy_cost(7, self.d, 1000), 40)   # vendor-labelled reagent, unlimited

    def test_vendor_sold_uses_item_buy_price(self):
        ds = days(2)
        m = cr.Market(None, cache_with({}, {}, {2321: {"buy": 100}}))
        self.assertEqual(m.buy_cost(2321, ds[0], 500), 100)

    def test_sale_undercuts_lowest_capped_by_median(self):
        self.assertEqual(self.m.sale(1, self.d), 99)


class CraftTests(unittest.TestCase):
    def test_net_counts_cut_and_deposit(self):
        ds = days(2)
        m = cr.Market(None, cache_with({10: flat(1000, 1200, 1100, 50, ds), 11: flat(100, 120, 110, 1000, ds)}, {},
                                       {10: {"sell": 100}}))
        r = {"product": 10, "ymin": 1, "ymax": 1, "cd": 0, "reagents": [[11, 5]]}
        x = cr.craft_net(m, r, ds[0], ds[1], 1, {})
        # cost 5 x p10 110 = 550; sale 999 x 0.95 - 60 deposit = 889.05
        self.assertAlmostEqual(x["cost"], 550)
        self.assertAlmostEqual(x["net"], 999 * 0.95 - 60 - 550)

    def test_own_intermediate_cheaper(self):
        ds = days(1)
        hist = {20: flat(5000, 5000, 5000, 100, ds), 21: flat(1000, 1000, 1000, 100, ds), 22: flat(100, 100, 100, 1000, ds)}
        book = {"T": {"recipes": {"1": {"product": 20, "ymin": 1, "ymax": 1, "cd": 0, "reagents": [[21, 1]]},
                                  "2": {"product": 21, "ymin": 1, "ymax": 1, "cd": 0, "reagents": [[22, 4]]}}}}
        m = cr.Market(None, cache_with(hist, book))
        cost, used = cr.recipe_cost(m, book["T"]["recipes"]["1"], ds[0], 1, cr.craftable_map(book))
        self.assertEqual(cost, 400)
        self.assertEqual(used[0][2], "craft")

    def test_cooldown_not_an_intermediate(self):
        book = {"T": {"recipes": {"1": {"product": 9, "ymin": 1, "ymax": 1, "cd": 1, "reagents": [[8, 1]]}}}}
        self.assertEqual(cr.craftable_map(book), {})


def regime_cache(product_lo_fn, q_fn=lambda i: 200 - (i % 2) * 20) -> tuple[dict, list[str]]:
    ds = days(30, "2026-12-05")
    prod = [[d, product_lo_fn(d), product_lo_fn(d) + 100, product_lo_fn(d) + 50, q_fn(i)] for i, d in enumerate(ds)]
    mat = flat(100, 110, 105, 2000, ds)
    book = {"Alchemy": {"level": 300, "recipes": {"1": {"product": 30, "ymin": 1, "ymax": 1, "cd": 0, "reagents": [[31, 4]]}}}}
    return cache_with({30: prod, 31: mat}, book, {30: {"name": "Test <Flask>", "sell": 10}}), ds


class WalkForwardTests(unittest.TestCase):
    def test_steady_margin_survives(self):
        c, ds = regime_cache(lambda d: 1000)
        r = cr.analyze(c, None, today="2027-01-04")
        row = r["recipes"][0]
        self.assertTrue(row["train"]["pass"])
        self.assertGreater(row["validate"]["days"], 4)
        self.assertEqual(len(r["survivors"]), 1)
        self.assertTrue(r["verdicts"][0]["edge"].startswith("yes"))
        self.assertGreater(row["sold_per_day_train"], 0)

    def test_no_peeking_validate_only_margin_not_picked(self):
        c, ds = regime_cache(lambda d: 300 if d <= cr.TRAIN[1] else 2000)
        r = cr.analyze(c, None, today="2027-01-04")
        self.assertFalse(r["recipes"][0]["train"]["pass"])
        self.assertEqual(r["survivors"], [])
        self.assertEqual(r["verdicts"][0]["edge"], "no")

    def test_train_only_margin_fails_validate(self):
        c, ds = regime_cache(lambda d: 2000 if d <= cr.TRAIN[1] else 300)
        r = cr.analyze(c, None, today="2027-01-04")
        self.assertTrue(r["recipes"][0]["train"]["pass"])
        self.assertEqual(r["survivors"], [])

    def test_decline_rate_is_floor(self):
        ds = days(5)
        m = cr.Market(None, cache_with({1: [[d, 10, 10, 10, q] for d, q in zip(ds, [100, 90, 95, 80, 80])]}, {}))
        self.assertAlmostEqual(cr.decline_rate(m, 1, ds[0], ds[-1]), (10 + 0 + 15 + 0) / 4)
        self.assertIsNone(cr.decline_rate(m, 1, ds[0], ds[2]))


class SoldRateTests(unittest.TestCase):
    def test_turnover_never_below_floor(self):
        ds = days(5)
        m = cr.Market(None, cache_with({1: [[d, 10, 10, 10, q] for d, q in zip(ds, [100, 90, 95, 80, 80])]}, {}))
        floor = (10 + 0 + 15 + 0) / 4
        self.assertAlmostEqual(cr.sold_rate(m, 1, ds[0], ds[-1]), floor)  # no turnover ratio: the floor
        m.tau = {1: 0.5}  # 0.5 x median listed 90 = 45 > floor
        self.assertAlmostEqual(cr.sold_rate(m, 1, ds[0], ds[-1]), 45.0)
        m.tau = {1: 0.01}  # turnover below the floor: the floor wins
        self.assertAlmostEqual(cr.sold_rate(m, 1, ds[0], ds[-1]), floor)

    def test_cap_uses_sold_rate(self):
        c, ds = regime_cache(lambda d: 1000, q_fn=lambda i: 400 - i)  # drops 1/day: floor 1
        base = cr.analyze(c, None, today="2027-01-04")["recipes"][0]
        self.assertEqual(base["crafts_per_day"], 1)


class RecoveryTests(unittest.TestCase):
    def test_hold_to_last(self):
        ds = days(30, "2026-12-05")
        prices = {d: (1000 if d < "2026-12-16" else 500 if d < "2026-12-27" else 1500) for d in ds}
        m = cr.Market(None, cache_with({19227: [[d, p, p, p, 10] for d, p in prices.items()]}, {}))
        hl = cr.hold_to_last(m, [19227], cr.FAIRE_END, "2027-01-03", xs=(3,))
        self.assertEqual(hl[0]["x"], 3)
        self.assertEqual(hl[0]["wins"], 1)  # bought 500 on Dec 16, sold 1499 x 0.95 on Jan 3

    def test_recovery_item_and_buy_after(self):
        ds = days(30, "2026-12-05")
        prices = {d: (1000 if d < cr.HERB_DAY else 400 if d < "2026-12-25" else 700) for d in ds}
        m = cr.Market(None, cache_with({13468: [[d, p, p, p, 100] for d, p in prices.items()]}, {}))
        x = cr.recovery_item(m, 13468, ("2026-12-10", "2026-12-16"), cr.HERB_DAY, "2027-01-03")
        self.assertEqual(x["low_c"], 400)
        self.assertEqual(x["fall_pct"], -60.0)
        self.assertEqual(x["now_vs_base_pct"], -30.0)
        ba = cr.buy_after_test(m, [13468], cr.HERB_DAY, "2027-01-03", xs=(1,), hs=(10,))
        self.assertEqual(ba[0]["wins"], 1)  # bought 400 on Dec 18, sold 699 x 0.95 on Dec 28
        self.assertAlmostEqual(ba[0]["mean_net_pct"], round(100 * ((699 * 0.95) / 400 - 1), 1))


class CardTests(unittest.TestCase):
    def test_card_escapes_and_empty(self):
        c, ds = regime_cache(lambda d: 1000)
        r = cr.analyze(c, None, today="2027-01-04")
        html = cr.render_card(r)
        self.assertIn('id="craft-edges"', html)
        self.assertIn("Test &lt;Flask&gt;", html)
        self.assertNotIn("<Flask>", html)
        r["survivors"] = []
        self.assertIn("No recipe you know passed", cr.render_card(r))
        self.assertEqual(cr.render_card(None), "")

    def test_saved_file_shape(self):
        p = ROOT / "data" / "craft_research.json"
        if not p.exists():
            self.skipTest("no saved research file")
        r = json.loads(p.read_text(encoding="utf-8"))
        self.assertTrue(r["verdicts"])
        for x in r["survivors"]:
            self.assertFalse(x["cooldown"])
            self.assertTrue(x["train"]["pass"])
            self.assertGreater(x["validate"]["mean_net_c"], 0)
        self.assertLess(r["split"]["train"][1], r["split"]["validate"][0])
        self.assertIn("turnover", r["method"]["sold_per_day"])
        self.assertEqual(r["recovery"]["darkmoon_after"]["instances"], 1)
        text = p.read_text(encoding="utf-8")
        self.assertNotIn("AuctionTrendsCharDB", text)  # recipe data only, no raw SavedVariables

    def test_dashboard_shows_card(self):
        import build_dashboard as bd  # noqa: PLC0415
        self.assertTrue(hasattr(bd, "render_craft_research"))
        self.assertEqual(bd.render_craft_research({}), "")  # no research -> no card (None = load the saved file)


if __name__ == "__main__":
    unittest.main()
