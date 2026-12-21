#!/usr/bin/env python3
"""Unit tests for v3 Battle.net full-AH scanner, history, catalog, and dashboard integration.

Pure Python 3.12 stdlib (unittest). Run:
  python3 -m unittest scripts/test_bnet_ah.py -v
"""

from __future__ import annotations

import gzip
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_with_gemini  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402


class FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class FakeHTTPResponse:
    def __init__(self, body: bytes, headers: dict | None = None):
        self._buf = io.BytesIO(body)
        self.headers = FakeHeaders(headers or {})

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_regular_fixture() -> list[dict]:
    """Realistic WoW: Forever regular auctions (stacks, buyout, bid-only)."""
    return [
        # Item 9001: Underpriced snipe candidate (non-commodity gear/recipe)
        # 5 buyout listings + 1 bid-only listing
        {"id": 1, "item": {"id": 9001, "context": 0}, "buyout": 200000, "bid": 180000, "quantity": 1, "time_left": "SHORT"},
        {"id": 2, "item": {"id": 9001}, "buyout": 400000, "quantity": 1, "time_left": "LONG"},
        {"id": 3, "item": {"id": 9001}, "buyout": 410000, "quantity": 1, "time_left": "LONG"},
        {"id": 4, "item": {"id": 9001}, "buyout": 420000, "quantity": 1, "time_left": "VERY_LONG"},
        {"id": 5, "item": {"id": 9001}, "buyout": 430000, "quantity": 1, "time_left": "VERY_LONG"},
        {"id": 6, "item": {"id": 9001}, "bid": 100000, "quantity": 1, "time_left": "MEDIUM"},  # bid-only!
        # Item 9002: Multi-unit stack test (buyout is TOTAL stack price, not unit)
        {"id": 7, "item": {"id": 9002}, "buyout": 100000, "quantity": 5, "time_left": "LONG"},  # 20,000c/unit
        {"id": 8, "item": {"id": 9002}, "buyout": 300000, "quantity": 10, "time_left": "LONG"},  # 30,000c/unit
        # Item 9003: Pure bid-only item (excluded from price stats, counted in totals)
        {"id": 9, "item": {"id": 9003}, "bid": 50000, "quantity": 2, "time_left": "SHORT"},
        # Item 9004: Thin-supply reset candidate (2 units @10g, 18 units @18-20g; buyout is stack total)
        {"id": 10, "item": {"id": 9004}, "buyout": 200000, "quantity": 2, "time_left": "SHORT"},
        {"id": 11, "item": {"id": 9004}, "buyout": 1080000, "quantity": 6, "time_left": "LONG"},
        {"id": 12, "item": {"id": 9004}, "buyout": 1140000, "quantity": 6, "time_left": "LONG"},
        {"id": 13, "item": {"id": 9004}, "buyout": 1200000, "quantity": 6, "time_left": "VERY_LONG"},
    ]


def make_commodity_fixture() -> list[dict]:
    """Realistic WoW: Forever commodity auctions (unit_price already per unit)."""
    return [
        # Item 13463 (Dreamfoil): Liquid commodity with clean spread (high-velocity flip)
        {"id": 101, "item": {"id": 13463}, "quantity": 20, "unit_price": 3000, "time_left": "SHORT"},
        {"id": 102, "item": {"id": 13463}, "quantity": 80, "unit_price": 3600, "time_left": "LONG"},
        {"id": 103, "item": {"id": 13463}, "quantity": 300, "unit_price": 3900, "time_left": "LONG"},
        {"id": 104, "item": {"id": 13463}, "quantity": 200, "unit_price": 4200, "time_left": "VERY_LONG"},
        # Item 14047 (Runecloth): Buyout-wall trap (800 units stacked near min!)
        {"id": 201, "item": {"id": 14047}, "quantity": 800, "unit_price": 1500, "time_left": "LONG"},
        {"id": 202, "item": {"id": 14047}, "quantity": 100, "unit_price": 1550, "time_left": "LONG"},
        {"id": 203, "item": {"id": 14047}, "quantity": 100, "unit_price": 2400, "time_left": "VERY_LONG"},
        # Item 13468 (Black Lotus): weighted percentile check
        {"id": 301, "item": {"id": 13468}, "quantity": 10, "unit_price": 100000, "time_left": "SHORT"},
        {"id": 302, "item": {"id": 13468}, "quantity": 80, "unit_price": 120000, "time_left": "LONG"},
        {"id": 303, "item": {"id": 13468}, "quantity": 10, "unit_price": 150000, "time_left": "LONG"},
    ]


class TestAggregation(unittest.TestCase):
    def test_regular_and_commodity_aggregation(self):
        reg = make_regular_fixture()
        comm = make_commodity_fixture()
        agg = bnet_ah.aggregate_auctions(reg, comm)
        stats = bnet_ah.summarize_auction_counts(reg, comm, agg)

        # Pure bid-only item 9003 excluded from priced aggregation, still counted in totals
        self.assertNotIn(9003, agg)
        self.assertEqual(stats["total_unique_items"], 7)
        self.assertEqual(stats["priced_unique_items"], 6)
        self.assertEqual(stats["regular_unique_items"], 4)
        self.assertEqual(stats["commodity_unique_items"], 3)
        self.assertEqual(stats["total_live_auctions"], len(reg) + len(comm))
        self.assertEqual(stats["bid_only_auctions"], 2)  # id=6 and id=9

        # Item 9001: 5 buyout + 1 bid-only
        r9001 = agg[9001]
        self.assertFalse(r9001["is_commodity"])
        self.assertEqual(r9001["auction_count"], 6)
        self.assertEqual(r9001["buyout_auction_count"], 5)
        self.assertEqual(r9001["bid_only_count"], 1)
        self.assertEqual(r9001["min_buyout"], 200000)
        self.assertEqual(r9001["median"], 410000)
        self.assertEqual(r9001["max_buyout"], 430000)
        self.assertEqual(r9001["total_qty"], 5)
        self.assertEqual(r9001["qty_within_5pct"], 1)
        self.assertEqual(r9001["spread_ratio"], 2.05)
        self.assertGreater(r9001["anomaly_score"], 40.0)

        # Item 9002: multi-unit stack division (100000/5=20000, 300000/10=30000)
        r9002 = agg[9002]
        self.assertEqual(r9002["min_buyout"], 20000)
        self.assertEqual(r9002["median"], 30000)
        self.assertEqual(r9002["total_qty"], 15)
        self.assertEqual(r9002["total_value_copper"], 400000)

        # Item 13468: quantity-weighted percentiles (10 @10g, 80 @12g, 10 @15g)
        lotus = agg[13468]
        self.assertTrue(lotus["is_commodity"])
        self.assertEqual(lotus["p10"], 100000)
        self.assertEqual(lotus["p25"], 120000)
        self.assertEqual(lotus["median"], 120000)
        self.assertEqual(lotus["total_qty"], 100)
        self.assertEqual(lotus["total_value_copper"], 10 * 100000 + 80 * 120000 + 10 * 150000)

        # Item 14047: wall depth within 5% = 800 (1500) + 100 (1550 <= 1575) = 900
        rc = agg[14047]
        self.assertEqual(rc["qty_within_5pct"], 900)
        self.assertEqual(rc["qty_within_15pct"], 900)


class TestDiscoveryAndHttp(unittest.TestCase):
    def test_oauth_and_gzip_and_house_index_fallback(self):
        seen_urls: list[str] = []

        def fake_getter(url, token, timeout=60, max_retries=4, allow_404=False):
            seen_urls.append(url)
            if "/data/wow/ruleset/index" in url:
                return {
                    "rulesets": [
                        {"id": 1, "name": {"en_US": "PvP"}},
                        {"id": 2, "name": {"en_US": "Normal"}},
                        {"id": 3, "name": {"en_US": "Roleplaying"}},
                    ]
                }, {}
            if "/data/wow/ruleset/2/auctions/?" in url:
                # Simulate Blizzard flipping trailing slash -> 404
                return None, {}
            if "/data/wow/ruleset/2/auctions/index" in url:
                return {
                    "auctions": [
                        {"id": 111, "name": "Alliance", "key": {"href": "https://us.api.blizzard.com/data/wow/ruleset/2/auctions/111?namespace=dynamic-forever-us"}}
                    ]
                }, {}
            if url.endswith("/auctions/111?namespace=dynamic-forever-us"):
                return {
                    "id": 111,
                    "name": "US PvE Alliance",
                    "auctions": make_regular_fixture()[:2],
                    "commodities": {"href": "https://us.api.blizzard.com/data/wow/ruleset/2/auctions/111/commodities?namespace=dynamic-forever-us"},
                }, {"last-modified": "Mon, 21 Dec 2026 22:00:00 GMT"}
            if "/commodities" in url:
                return {"auctions": make_commodity_fixture()[:2]}, {"last-modified": "Mon, 21 Dec 2026 22:05:00 GMT"}
            raise AssertionError(f"Unexpected URL: {url}")

        res = bnet_ah.fetch_full_ah(
            "dummy_id_1234",
            "dummy_secret_5678",
            house_id=111,
            region="us",
            getter=fake_getter,
            token_fn=lambda cid, csec: "tok_secret_value",
        )
        self.assertEqual(res["ruleset_id"], 2)
        self.assertEqual(res["house_id"], 111)
        self.assertEqual(res["house_index_mode"], "index_path")
        self.assertEqual(res["last_modified"], "Mon, 21 Dec 2026 22:05:00 GMT")
        self.assertEqual(res["regular_count"], 2)
        self.assertEqual(res["commodity_count"], 2)
        # Ensure token / credentials are NOT present in returned dict
        serialized = json.dumps(res)
        self.assertNotIn("tok_secret_value", serialized)
        self.assertNotIn("dummy_secret_5678", serialized)
        self.assertTrue(any("/auctions/index" in u for u in seen_urls))

    def test_gzip_decompression_and_secret_redaction(self):
        payload = {"auctions": [{"id": 1, "item": {"id": 13468}, "quantity": 1, "unit_price": 100000}]}
        gz = gzip.compress(json.dumps(payload).encode("utf-8"))
        with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(gz, {"Content-Encoding": "gzip", "Last-Modified": "Mon, 21 Dec 2026 22:00:00 GMT"})):
            data, headers = bnet_ah.bnet_get_json(
                "https://us.api.blizzard.com/data/wow/ruleset/2/auctions/111/commodities?namespace=dynamic-forever-us",
                "super_secret_bearer_token",
            )
        self.assertEqual(data, payload)
        self.assertEqual(headers["last-modified"], "Mon, 21 Dec 2026 22:00:00 GMT")

        # Non-Blizzard URL must be refused before sending token
        with self.assertRaises(ValueError):
            bnet_ah.bnet_get_json("https://example.com/steal-token", "tok")

        # Sanitizer strips credentials and Bearer tokens
        msg = bnet_ah.sanitize_error(
            "failed Authorization: Bearer abc.def.ghi client_secret=xyz123 MY_ID MY_SEC",
            ("MY_ID", "MY_SEC"),
        )
        self.assertNotIn("abc.def.ghi", msg)
        self.assertNotIn("xyz123", msg)
        self.assertNotIn("MY_ID", msg)
        self.assertNotIn("MY_SEC", msg)

    def test_oauth_basic_auth_and_error_safety(self):
        captured = {}

        def fake_urlopen(req, timeout=25):
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = req.data
            return FakeHTTPResponse(json.dumps({"access_token": "tok_ok"}).encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            tok = bnet_ah.get_oauth_token("my_cid_xyz", "my_csec_xyz")
        self.assertEqual(tok, "tok_ok")
        self.assertTrue(captured["auth"].startswith("Basic "))
        self.assertEqual(captured["body"], b"grant_type=client_credentials")

        # HTTP 401 must not leak secret in raised error
        err_401 = urllib.error.HTTPError(bnet_ah.OAUTH_URL, 401, "Unauthorized", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err_401):
            with self.assertRaises(RuntimeError) as ctx:
                bnet_ah.get_oauth_token("my_cid_xyz", "my_csec_xyz")
        self.assertNotIn("my_cid_xyz", str(ctx.exception))
        self.assertNotIn("my_csec_xyz", str(ctx.exception))


class TestRollingHistory(unittest.TestCase):
    def test_save_load_prune_30d_and_baselines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full_ah_history.json.gz"
            hist = bnet_ah.load_full_ah_history(path)
            base_day = datetime(2026, 12, 21, tzinfo=timezone.utc)

            # Insert 35 days; verify pruning caps to 30 days
            for offset in range(34, -1, -1):
                day = (base_day - timedelta(days=offset)).strftime("%Y-%m-%d")
                agg = {
                    13468: {
                        "min_buyout": 100000 + offset * 1000,
                        "median": 120000 if offset >= 14 else 100000,
                        "total_qty": 50 if offset >= 14 else 20,
                        "auction_count": 10,
                    }
                }
                hist = bnet_ah.update_full_ah_history(hist, agg, snapshot_date=day, max_days=30)

            # Same-day overwrite should NOT duplicate date
            hist = bnet_ah.update_full_ah_history(
                hist,
                {13468: {"min_buyout": 80000, "median": 100000, "total_qty": 20, "auction_count": 9}},
                snapshot_date="2026-12-21",
                max_days=30,
            )
            size = bnet_ah.save_full_ah_history(hist, path)
            self.assertGreater(size, 0)
            self.assertLess(size, 10000)

            loaded = bnet_ah.load_full_ah_history(path)
            self.assertEqual(len(loaded["dates"]), 30)
            self.assertEqual(loaded["dates"][0], "2026-11-22")
            self.assertEqual(loaded["dates"][-1], "2026-12-21")

            b = bnet_ah.compute_history_baselines(loaded, 13468)
            self.assertEqual(b["days_observed"], 30)
            self.assertEqual(b["median_14d"], 100000)
            self.assertEqual(b["median_30d"], 120000)  # 16 days at 120k, 14 days at 100k
            self.assertEqual(b["avg_qty_14d"], 20.0)
            self.assertEqual(b["pct_vs_14d_median"], -20.0)
            self.assertAlmostEqual(b["pct_vs_30d_median"], -33.3, places=1)


class TestCatalogAndScanner(unittest.TestCase):
    def test_catalog_seed_fallback_miss_cache_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            cat_path = Path(tmp) / "item_catalog.json"
            catalog = bnet_ah.load_item_catalog(cat_path)
            bnet_ah.seed_item_catalog(
                catalog,
                tracked={"black_lotus": (13468, "Black Lotus")},
                item_ids_cache={"Marefoil": 248823},
                forever_ah_items=[{"item_id": 13463, "name": "Dreamfoil", "category": "herbs", "quality": "Common", "vendor_sell": 100}],
            )
            self.assertEqual(catalog["13468"]["name"], "Black Lotus")
            self.assertEqual(catalog["248823"]["name"], "Marefoil")
            self.assertEqual(catalog["13463"]["source"], "forever_ah")

            calls: list[str] = []

            def fake_getter(url, token, timeout=15, max_retries=1, allow_404=True):
                calls.append(url)
                if "/item/1111?" in url and "static-classic1x-us" in url:
                    return {
                        "name": {"en_US": "Classic Green Blade"},
                        "quality": {"name": {"en_US": "Uncommon"}},
                        "item_class": {"name": {"en_US": "Weapon"}},
                        "item_subclass": {"name": {"en_US": "Sword"}},
                        "sell_price": 4500,
                    }, {}
                # 1111 on forever -> 404; 2222 & 3333 on both -> 404
                return None, {}

            def fake_fah(iid):
                if iid == 2222:
                    return {"name": "Forever Custom Relic", "item_class": "Consumable", "sell_price": 250}
                return None

            now = datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)
            n = bnet_ah.enrich_item_catalog(
                catalog,
                [1111, 2222, 3333],
                client_id="cid",
                client_secret="csec",
                getter=fake_getter,
                token_fn=lambda a, b: "tok",
                forever_ah_lookup=fake_fah,
                now=now,
                sleep_s=0,
            )
            self.assertEqual(n, 3)
            self.assertEqual(catalog["1111"]["name"], "Classic Green Blade")
            self.assertEqual(catalog["1111"]["source"], "bnet_classic1x")
            self.assertEqual(catalog["1111"]["vendor_sell"], 4500)
            self.assertEqual(catalog["2222"]["name"], "Forever Custom Relic")
            self.assertEqual(catalog["2222"]["source"], "forever_ah_item")
            self.assertIn("3333", catalog["_misses"])

            # Second run within miss window skips 3333
            calls.clear()
            n2 = bnet_ah.enrich_item_catalog(
                catalog,
                [1111, 2222, 3333],
                client_id="cid",
                client_secret="csec",
                getter=fake_getter,
                token_fn=lambda a, b: "tok",
                forever_ah_lookup=fake_fah,
                now=now + timedelta(days=1),
                sleep_s=0,
            )
            self.assertEqual(n2, 0)
            self.assertEqual(calls, [])

            # Respect max_lookups cap
            many = list(range(5000, 5100))
            n3 = bnet_ah.enrich_item_catalog(
                catalog,
                many,
                client_id=None,
                client_secret=None,
                max_lookups=40,
                forever_ah_lookup=lambda iid: None,
                now=now,
                sleep_s=0,
            )
            self.assertEqual(n3, 40)

            bnet_ah.save_item_catalog(catalog, cat_path)
            reloaded = bnet_ah.load_item_catalog(cat_path)
            self.assertEqual(reloaded["1111"]["name"], "Classic Green Blade")

    def test_opportunity_scanner_classifies_all_buckets(self):
        reg = make_regular_fixture()
        comm = make_commodity_fixture()
        agg = bnet_ah.aggregate_auctions(reg, comm)
        stats = bnet_ah.summarize_auction_counts(reg, comm, agg)
        hist = bnet_ah.update_full_ah_history({}, agg, snapshot_date="2026-12-21")
        catalog = {
            "9001": {"name": "Arcane Schematic", "category": "recipes", "quality": "Rare", "vendor_sell": 5000, "source": "test"},
            "9004": {"name": "Rare Shoulderpad", "category": "other", "quality": "Rare", "vendor_sell": 15000, "source": "test"},
            "13463": {"name": "Dreamfoil", "category": "herbs", "quality": "Common", "vendor_sell": 100, "source": "test"},
            "14047": {"name": "Runecloth", "category": "cloth_leather", "quality": "Common", "vendor_sell": 100, "source": "test"},
            "_misses": {},
        }
        summary = bnet_ah.scan_full_ah_opportunities(
            agg, hist, catalog,
            meta={"ruleset_id": 2, "ruleset_name": "Normal", "house_id": 111, "house_name": "US PvE Alliance"},
            ah_stats=stats,
        )
        self.assertTrue(summary["enabled"])
        snipe_ids = {r["item_id"] for r in summary["underpriced_snipes"]}
        reset_ids = {r["item_id"] for r in summary["thin_supply_resets"]}
        trap_ids = {r["item_id"] for r in summary["buyout_wall_traps"]}
        flip_ids = {r["item_id"] for r in summary["high_velocity_flips"]}

        self.assertIn(9001, snipe_ids)
        self.assertIn(9004, reset_ids)
        self.assertIn(14047, trap_ids)
        self.assertIn(13463, flip_ids)
        self.assertNotIn(14047, snipe_ids)  # trap must never be pitched as a snipe

        # Gemini digest includes both opportunities and traps
        digest = "\n".join(analyze_with_gemini.format_full_ah_digest(summary))
        self.assertIn("Arcane Schematic", digest)
        self.assertIn("Runecloth", digest)
        self.assertIn("Buyout-Wall Traps", digest)

        # Dashboard renders v3 badge & scanner rows for enabled and disabled modes
        base_latest = {
            "generated_at_ct": "2026-12-21 16:00 CST",
            "as_of_ct": "2026-12-21 15:55 CST",
            "data_source_mode": "bnet_full_ah_hybrid",
            "full_ah": summary,
            "market_scan_stats": {"total_unique_items_scanned": summary["total_unique_items"]},
            "tracked_items": [],
            "expanded_market": [],
            "history": {},
            "cycle_metrics": {},
            "cooldown_margins": {},
            "crafting": {"alchemy": [], "tailoring": []},
            "movers": {"h24": {"risers": [], "fallers": []}, "d7": {"risers": [], "fallers": []}},
            "deals": [],
        }
        html_on = build_dashboard.build_html(base_latest, {"status": "live", "market_verdict": {"top_play_now": "Test"}}, {})
        self.assertIn("Battle.net 100% Full-AH + Forever AH", html_on)
        self.assertIn("Full-AH Opportunity Scanner", html_on)
        self.assertIn("Arcane Schematic", html_on)

        base_off = {**base_latest, "data_source_mode": "forever_ah_v2", "full_ah": {"enabled": False, "mode": "forever_ah_v2"}}
        html_off = build_dashboard.build_html(base_off, {"status": "live", "market_verdict": {"top_play_now": "Test"}}, {})
        self.assertIn("Forever AH 240-item scan (Battle.net Full-AH ready)", html_off)
        self.assertIn("BNET_CLIENT_ID", html_off)


if __name__ == "__main__":
    unittest.main()
