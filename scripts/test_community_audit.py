#!/usr/bin/env python3
"""Regression tests for the Community tab audit: net room to typical, past catalyst dates, multi-day events,
and the Darkmoon cards block.

Run: python3 -m unittest scripts.test_community_audit   (from the repo root)
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sentiment as S  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def mkt_for(iid, now, typical, vendor=None):
    row = {"item_id": iid, "name": "X", "min_unit": now, "trend": {"med": typical}}
    if vendor:
        row["vendor_c"] = vendor
    return {"by_id": {iid: row}, "names": {}}


class TestRoomNet(unittest.TestCase):
    def test_room_net_of_cut_and_deposit(self):
        pc = S.price_context(1, mkt_for(1, 10000, 20000, vendor=5000))
        self.assertEqual(pc["room_pct"], 100.0)  # gross
        # 20000 * 0.95 - 5000 * 0.60 = 16000; 16000 / 10000 - 1 = 60%
        self.assertEqual(pc["room_net_pct"], 60.0)
        self.assertTrue(pc["room_net_deposit"])

    def test_room_net_without_vendor_only_cut(self):
        pc = S.price_context(1, mkt_for(1, 10000, 20000))
        self.assertEqual(pc["room_net_pct"], 90.0)
        self.assertFalse(pc["room_net_deposit"])

    def test_catalog_vendor_reaches_market_index(self):
        m = S.market_index({}, {}, {}, {"42": {"name": "Thing", "vendor_sell": 1234}})
        self.assertEqual(m["by_id"][42]["vendor_c"], 1234)


class TestDates(unittest.TestCase):
    def test_multiday_event_stays_upcoming_until_end(self):
        cur = [{"id": "dm", "title": "Faire", "date": "2027-01-04", "end_date": "2027-01-10", "items": [],
                "origin": "curated", "date_confidence": "confirmed", "sources": []}]
        mid = S.merge_catalysts(cur, [], "2027-01-06")
        self.assertFalse(mid[0]["past"])
        after = S.merge_catalysts(cur, [], "2027-01-11")
        self.assertTrue(after[0]["past"])

    def test_claim_with_past_catalyst_date_dropped(self):
        claims = [{"item": "Old", "item_id": 5, "direction": "up", "strength": "medium", "reason": "was due",
                   "catalyst": "past event", "catalyst_date": "2026-12-09", "date_confidence": "confirmed",
                   "sources": [{"url": "https://example.com/a"}], "origin": "feeds"},
                  {"item": "New", "item_id": 6, "direction": "up", "strength": "medium", "reason": "coming",
                   "catalyst": "future event", "catalyst_date": "2027-01-04", "date_confidence": "confirmed",
                   "sources": [{"url": "https://example.com/b"}], "origin": "feeds"}]
        mkt = {"by_id": {}, "names": {}}
        buy, _ = S.build_buy_ahead(claims, [], mkt, "2026-12-30")
        names = [b["name"] for b in buy]
        self.assertIn("New", names)
        self.assertNotIn("Old", names)


class TestDarkmoon(unittest.TestCase):
    def test_baseline_has_all_cards_and_decks(self):
        b = json.loads((ROOT / "data" / "darkmoon_baseline.json").read_text(encoding="utf-8"))
        ids = {x["item_id"] for x in b["items"]}
        cards = {19227, 19230, 19231, 19232, 19233, 19234, 19235, 19236, 19276, 19278, 19279, 19280, 19281, 19282, 19283, 19284,
                 19258, 19259, 19260, 19261, 19262, 19263, 19264, 19265, 19268, 19269, 19270, 19271, 19272, 19273, 19274, 19275}
        self.assertTrue(cards <= ids)
        self.assertTrue({19228, 19277, 19257, 19267} <= ids)
        self.assertEqual(sum(1 for x in b["items"] if x["kind"] == "card"), 32)
        ace = next(x for x in b["items"] if x["item_id"] == 19227)
        self.assertEqual(ace["turnin_median_c"], 132430)  # Ace of Beasts ~13.24g median, Dec 9-12

    def test_net_math(self):
        dm = S.darkmoon_block(mkt_for(19227, 100000, 100000), "2026-12-30")
        row = next(r for r in dm["rows"] if r["item_id"] == 19227)
        dep = 12500 * 0.60
        self.assertEqual(row["deposit_c"], dep)
        self.assertEqual(row["net_low_c"], round(row["faire_low_c"] * 0.95 - dep - 100000))
        self.assertEqual(row["net_median_pct"], round((row["faire_median_c"] * 0.95 - dep - 100000) / 100000 * 100, 1))

    def test_hidden_after_faire(self):
        self.assertIsNone(S.darkmoon_block(mkt_for(19227, 100000, 100000), "2027-01-11"))

    def test_notes_are_honest_about_timing(self):
        dm = S.darkmoon_block(mkt_for(19227, 100000, 100000), "2026-12-30")
        text = " ".join(dm["notes"])
        self.assertIn("raid consumables", text)
        self.assertIn("since Dec 28", text)
        self.assertIn("not units sold", text)

    def test_sentiment_json_has_block(self):
        d = json.loads((ROOT / "data" / "sentiment.json").read_text(encoding="utf-8"))
        self.assertIn("darkmoon", d)
        self.assertEqual(len([r for r in d["darkmoon"]["rows"] if r["kind"] == "card"]), 32)

    def test_js_renders_block_and_net_room(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node missing")
        script = ("const s=require(process.argv[1]);const d=require(process.argv[2]);const h=s.render(d);"
                  "if(!h.includes('Darkmoon cards ahead')||!h.includes('Net vs low')||!h.includes('Room, net')){console.log(h.slice(0,300));process.exit(1)}")
        r = subprocess.run([node, "-e", script, str(ROOT / "sentiment.js"), str(ROOT / "data" / "sentiment.json")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
