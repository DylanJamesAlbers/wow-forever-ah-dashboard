#!/usr/bin/env python3
"""Tests for scripts/edge_research.py: vendor flips from a scan's order book (risk-free rows vs unverified vendor
prices), catalog enrichment never overwriting, the hour-of-day cycle test (finds a planted cycle, rejects flat noise,
and picks windows from the first days only), thin-market resets, hourly sniping (catchable vs vanished), the main-page
Vendor flips section, the Stats-tab Edge research card, verify.py's checks and the saved research file.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import copy
import json
import math
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_dashboard as bd  # noqa: E402
import edge_research as er  # noqa: E402
import verify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc)  # 00:00 CT


def hourly(price_fn, hours: int = 7 * 24, q: int = 200, vend=None, name="Test Item") -> dict:
    """A slim hourly record: price_fn(i, ct_hour) -> (min, p10, med)."""
    t, mn, p10, med, qq, n = [], [], [], [], [], []
    for i in range(hours):
        u = T0 + timedelta(hours=i)
        a, b, c = price_fn(i, u.astimezone(er.CT).hour)
        t.append(int(u.timestamp() // 3600))
        mn.append(int(a))
        p10.append(int(b))
        med.append(int(c))
        qq.append(q)
        n.append(40)
    return {"name": name, "vend": vend, "t": t, "min": mn, "p10": p10, "med": med, "q": qq, "n": n}


class TestVendorFlips(unittest.TestCase):
    CAT = {"1": {"name": "Neck", "vendor_sell": 1000}, "2": {"name": "Odd Reagent", "vendor_sell": 25000},
           "3": {"name": "Crumb", "vendor_sell": 100}, "4": {"name": "No Vendor", "vendor_sell": None}}

    def test_rows_unverified_and_crumbs(self):
        agg = {1: {"min_buyout": 600, "median": 1500, "book": [[600, 2], [900, 3], [1100, 5]]},
               2: {"min_buyout": 5000, "median": 5400, "book": [[5000, 40], [5400, 60]]},
               3: {"min_buyout": 99, "median": 120, "book": [[99, 50]]},
               4: {"min_buyout": 10, "median": 20, "book": [[10, 1]]}}
        out = er.bnet_vendor_flips(agg, self.CAT, {})
        self.assertEqual([r["item_id"] for r in out["rows"]], [1])
        r = out["rows"][0]
        self.assertEqual((r["qty"], r["profit_c"], r["max_buy_c"], r["vendor_c"]), (5, 400 * 2 + 100 * 3, 900, 1000))
        self.assertEqual([x["item_id"] for x in out["unverified"]], [2])  # its market sits far under the vendor price
        self.assertTrue(all(x["max_buy_c"] < x["vendor_c"] for x in out["rows"] + out["unverified"]))

    def test_history_marks_suspect(self):
        hist = {"dates": ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"],
                "items": {"1": [[0, 600, 100, 10, 10], [1, 650, 100, 10, 10], [2, 700, 100, 10, 10], [3, 640, 90, 10, 10]]}}
        self.assertEqual(er.suspect_vendor_items(hist, {}, {1: 1000}), {1})
        agg = {1: {"min_buyout": 600, "median": 1500, "book": [[600, 9]]}}
        out = er.bnet_vendor_flips(agg, self.CAT, hist)
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["unverified"], [])  # market under its vendor price for days: dropped, never shown

    def test_enrich_never_overwrites(self):
        cat = {"1": {"name": "Neck", "vendor_sell": 1000}, "5": {"name": "Blank", "vendor_sell": None}}
        cache = {"vendor_snaps": [{"as_of": "x", "rows": [[1, "Neck", 1, 10, 999, 0, 0, "LONG"], [5, "Blank", 1, 10, 77, 0, 0, "LONG"],
                                                          [6, "New", 1, 10, 55, 0, 0, "LONG"]]}]}
        self.assertEqual(er.enrich_catalog_vendor(cat, cache), 2)
        self.assertEqual((cat["1"]["vendor_sell"], cat["5"]["vendor_sell"], cat["6"]["vendor_sell"]), (1000, 77, 55))


class TestIntraday(unittest.TestCase):
    @staticmethod
    def cycle(i, hr):
        base = 10000 * (1 + 0.01 * math.sin(i / 40))
        f = 0.88 if 2 <= hr < 6 else (1.12 if 19 <= hr < 23 else 1.0)
        p = base * f
        return p, p * 1.01, p * 1.03

    def test_finds_planted_cycle(self):
        r = er.intraday_item(hourly(self.cycle), 500, 2000)
        self.assertIsNotNone(r)
        self.assertTrue(r["repeatable"], r)
        self.assertIn(int(r["buy_ct"][:2]), (2, 3))
        self.assertIn(int(r["sell_ct"][:2]), (19, 20))
        self.assertGreater(r["test_mean_net_pct"], 5)

    def test_rejects_flat_noise(self):
        rng = random.Random(7)
        r = er.intraday_item(hourly(lambda i, hr: (lambda p: (p, p * 1.01, p * 1.03))(10000 * (1 + rng.uniform(-0.03, 0.03)))), 500, 2000)
        self.assertIsNotNone(r)
        self.assertFalse(r["repeatable"])

    def test_windows_come_from_train_days_only(self):
        base = hourly(self.cycle)
        later = copy.deepcopy(base)
        cut = 4 * 24 + 6
        for k in ("min", "p10", "med"):
            later[k] = later[k][:cut] + [x * 3 for x in later[k][cut:]]
        a, b = er.intraday_item(base, 500, 2000), er.intraday_item(later, 500, 2000)
        self.assertEqual((a["buy_ct"], a["sell_ct"], a["train_edge_pct"]), (b["buy_ct"], b["sell_ct"], b["train_edge_pct"]))


class TestThinAndSnipes(unittest.TestCase):
    def test_thin_reset_event_and_grading(self):
        def f(i, hr):
            if i == 30:
                return 7000, 10000, 11000  # cheap layer 30% under the wall
            return 10000, 10100, 11000
        ev = er.thin_reset_events(hourly(f, q=40), 2000, 100, 0.2, 1.0, spd=100)
        self.assertEqual(len(ev), 1)
        e = ev[0]
        self.assertEqual(e["relist_c"], int(10000 * 0.99))
        self.assertGreater(e["sold"], 0)
        self.assertGreater(e["real_c"], 0)
        self.assertEqual(er.thin_reset_events(hourly(f, q=4000), 2000, 100, 0.2, 1.0, spd=100), [])  # not thin

    def test_hourly_snipes_catchable_vs_vanished(self):
        def lasting(i, hr):
            return (6000, 10000, 10500) if i in (60, 61) else (10000, 10000, 10500)

        def vanished(i, hr):
            return (6000, 10000, 10500) if i == 60 else (10000, 10000, 10500)
        a = er.hourly_snipes({"hourly": {"1": hourly(lasting)}})
        b = er.hourly_snipes({"hourly": {"1": hourly(vanished)}})
        self.assertEqual((a["events"], a["catchable"]), (1, 1))
        self.assertGreater(a["catchable_stats"]["mean_net_pct"], 0)
        self.assertEqual((b["events"], b["catchable"]), (1, 0))


class TestPage(unittest.TestCase):
    def test_vendor_section(self):
        d = {"full_ah": {"vendor_flips": {"rows": [{"item_id": 18340, "name": "Eidolon Talisman", "max_buy_c": 23599, "vendor_c": 28853,
                                                    "qty": 8, "profit_c": 42032}],
                                          "unverified": [{"item_id": 273131, "name": "Bottled Screams", "max_buy_c": 5059, "vendor_c": 25000,
                                                          "qty": 64, "profit_c": 1200000}]}}}
        h = bd.render_vendor_flips(d)
        self.assertIn('id="vendor-flips"', h)
        self.assertIn("Eidolon Talisman", h)
        self.assertNotIn('id="vf-unverified"', h)
        self.assertNotIn("Bottled Screams", h)  # unverified vendor price: never shown
        only_bad = bd.render_vendor_flips({"full_ah": {"vendor_flips": {"rows": [
            {"item_id": 273125, "name": "Lich's Index Finger", "max_buy_c": 5299, "vendor_c": 25000, "qty": 11, "profit_c": 216711}],
            "unverified": []}}})
        self.assertIn("None worth a click", only_bad)
        self.assertNotIn("Index Finger", only_bad)
        empty = bd.render_vendor_flips({"full_ah": {"vendor_flips": {"rows": [], "unverified": []}}})
        self.assertIn("None worth a click", empty)
        self.assertEqual(bd.render_vendor_flips({"full_ah": {}}), "")

    def test_edge_card_and_verify(self):
        res = json.loads((ROOT / "data" / "edge_research.json").read_text(encoding="utf-8"))
        card = bd.render_edge_research(res)
        self.assertIn('id="edge-research"', card)
        for v in res["verdicts"]:
            self.assertIn(bd.esc(v["title"]), card)
        self.assertEqual(bd.render_edge_research(None), "")
        self.assertEqual(verify.edge_research_problems(res, card), [])
        bad = copy.deepcopy(res)
        bad["verdicts"] = bad["verdicts"][:-1]
        self.assertTrue(verify.edge_research_problems(bad, card))
        latest = {"full_ah": {"vendor_flips": {"rows": [{"max_buy_c": 900, "vendor_c": 800, "profit_c": 5}]}}}
        self.assertTrue(verify.edge_research_problems(res, card, latest))

    def test_bad_vendor_ids_never_rows(self):
        cat = {"273125": {"name": "Lich's Index Finger", "vendor_sell": 25000}, "1": {"name": "Neck", "vendor_sell": 1000}}
        agg = {273125: {"min_buyout": 5299, "median": 6000, "book": [[5299, 11]]}, 1: {"min_buyout": 600, "median": 1500, "book": [[600, 2]]}}
        out = er.bnet_vendor_flips(agg, cat, {})
        self.assertEqual([r["item_id"] for r in out["rows"]], [1])
        self.assertNotIn(273125, [r["item_id"] for r in out["unverified"]])

    def test_neutral_label(self):
        res = json.loads((ROOT / "data" / "edge_research.json").read_text(encoding="utf-8"))
        nt = next(v["text"] for v in res["verdicts"] if v["area"] == "neutral")
        self.assertIn("blackwater 117 is the neutral house of the normal (pve) ruleset", nt.lower())
        self.assertNotIn("unverified", nt.lower())
        self.assertIn("15% neutral cut", nt)
        self.assertIn("deposit", nt)

    def test_saved_file(self):
        res = json.loads((ROOT / "data" / "edge_research.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(v["area"] for v in res["verdicts"]), sorted(verify.EDGE_AREAS))
        self.assertEqual(res["split"]["validate"][0], "2026-12-13")
        self.assertLessEqual(res["split"]["train"][1], "2026-12-10")  # 48h train windows close before validate
        self.assertTrue(set(res["suspect_vendor_ids"]) <= {s["iid"] for s in res["vendor"]["suspect_items"]})


if __name__ == "__main__":
    unittest.main()
