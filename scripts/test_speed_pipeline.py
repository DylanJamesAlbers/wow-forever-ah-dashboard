#!/usr/bin/env python3
"""Offline tests for the Wave 1 run-speed overhaul (no network; all HTTP mocked).

Covers: dead Gemini model removal, single-pass Gemini flow, the thread-safe Forever AH
request gate + bounded concurrency helper, retry/backoff limits, Battle.net-first fetch
that skips bulk market pages, candidate-aware hourly history selection, and cycle
metrics reaching the overnight screener. Wave 1.1: strict priority tiers (candidate
hourlies before daily/crafting/movers), slow-lane isolation of hanging movers/deals,
per-tier start-by deadlines, and the mid-batch re-screen top-up.

Run:  python3 scripts/test_speed_pipeline.py
"""

from __future__ import annotations

import contextlib
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_with_gemini as gem  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402
import fetch_ah_data as fad  # noqa: E402


class FakeResponse:
    def __init__(self, payload):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


# --------------------------------------------------------------------------- Gemini


class TestGeminiModels(unittest.TestCase):
    def test_argon_never_in_static_lists(self):
        for lst in (gem.PRIORITY_MODELS, gem.STATIC_MODELS):
            self.assertNotIn("gemini-4-argon", lst)
        self.assertEqual(gem.PRIORITY_MODELS[0], "gemini-4-helium")
        self.assertIn("gemini-2.5-flash", gem.STATIC_MODELS)  # existing fallbacks kept

    def test_discovery_filters_argon_and_variants(self):
        models = [
            {"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]}
            for n in ("gemini-4-argon", "gemini-4-argon-001", "gemini-4-helium", "gemini-3.8-flash", "gemini-2.5-flash")
        ]
        ranked = gem.rank_models(models)
        self.assertFalse(any("argon" in m for m in ranked))
        self.assertEqual(ranked[0], "gemini-4-helium")

    def test_api_candidates_drop_argon_including_override(self):
        models = [
            {"name": "models/gemini-4-argon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-helium", "supportedGenerationMethods": ["generateContent"]},
        ]
        with mock.patch.object(gem, "list_gemini_models", return_value=models), \
                mock.patch.dict("os.environ", {"GEMINI_MODEL": "gemini-4-argon"}):
            picks = gem.api_candidates("fake-key")
        self.assertNotIn("gemini-4-argon", picks)
        self.assertEqual(picks[0], "gemini-4-helium")
        # Static fallback when discovery fails also excludes argon
        with mock.patch.object(gem, "list_gemini_models", side_effect=OSError("offline")), \
                mock.patch.dict("os.environ", {"GEMINI_MODEL": ""}):
            picks = gem.api_candidates("fake-key")
        self.assertNotIn("gemini-4-argon", picks)
        self.assertEqual(picks[0], "gemini-4-helium")


def _valid_analysis_json() -> dict:
    return {
        "candidates_screened": 12,
        "market_verdict": {"headline": "H", "summary": "S", "sentiment": "neutral", "top_play_now": "Mooncloth CD: 31.16g"},
        "top_actions": [{"title": "Mooncloth CD", "item_name": "Mooncloth", "category": "cooldown", "max_buy": "2x Felcloth <= 1.40g",
                         "target_sell": "35.53g", "expected_profit": "31.16g", "batch_size": "1", "buy_window": "Wed",
                         "sell_window": "Mon", "hold_time": "95h", "confidence": "high", "roi_note": "x"}],
        "rejected_traps": [{"item": "Dig Rat", "candidate_play": "flip", "rejection_reason": "thin", "risk_flag": "thin_liquidity"}],
        "capital_plan": {"starting_capital": "250g", "reserve_gold": "50g",
                         "allocations": [{"bucket": "CD", "amount_gold": "80g", "play": "x", "expected_return": "y", "risk": "low"}],
                         "tier_250g": "a", "tier_500g": "b", "tier_1000g": "c", "scale_up_rule": "d"},
        "cycle_timing_playbook": [], "pattern_calls": [], "flip_candidates": [], "flip_market_note": "", "watchouts": ["w"],
        "overnight_buy_before_bed": [], "overnight_rejected_traps": [],
    }


class TestGeminiSinglePass(unittest.TestCase):
    def test_single_call_compatible_output_and_grounded_compact_prompt(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        calls: list[tuple[str, str]] = []

        def fake_call(prompt, key, model, temperature=0.4, **_kw):
            calls.append((model, prompt))
            return json.dumps(_valid_analysis_json())

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
            with mock.patch.object(gem, "LATEST_PATH", tmp / "latest.json"), \
                    mock.patch.object(gem, "OUT_PATH", tmp / "gemini_analysis.json"), \
                    mock.patch.object(gem, "SCORECARD_PATH", tmp / "scorecard.json"), \
                    mock.patch.object(gem, "list_gemini_models", side_effect=OSError("offline")), \
                    mock.patch.object(gem, "call_gemini_api", side_effect=fake_call), \
                    mock.patch.object(gem, "find_bin", return_value=None), \
                    mock.patch.dict("os.environ", {"GEMINI_API_KEY": "fake-key", "GEMINI_MODEL": "", "GEMINI_TWO_PASS": ""}):
                self.assertEqual(gem.main(), 0)
                out = json.loads((tmp / "gemini_analysis.json").read_text(encoding="utf-8"))

        self.assertEqual(len(calls), 1, "single merged pass -> exactly one Gemini call")
        model, prompt = calls[0]
        self.assertEqual(model, "gemini-4-helium")
        self.assertLess(len(prompt.encode("utf-8")), 28_000)
        self.assertIn("Cite ONLY numbers that appear in MARKET DATA", prompt)
        self.assertIn("item|id|cat|min|ref", prompt)  # compact tables, not verbose bullet dumps
        # Schema compatibility with verify.py / build_dashboard.py / scorecard.py
        self.assertEqual(out["status"], "live")
        self.assertEqual(out["analysis_mode"], "single_pass_audit")
        self.assertEqual(out["candidates_screened"], 12)
        for k in ("pass1_model", "pass2_model", "engine", "two_pass_completed", "traps_rejected", "top_actions",
                  "capital_plan", "market_verdict", "rejected_traps", "overnight_buy_before_bed", "scorecard_snapshot"):
            self.assertIn(k, out)
        self.assertTrue(out["market_verdict"]["top_play_now"])
        html = build_dashboard.build_html(latest, out, {})
        self.assertIn("Screen + Audit", html)

    def test_dead_model_404_never_attempted(self):
        tried: list[str] = []

        def fake_call(prompt, key, model, temperature=0.4, **_kw):
            tried.append(model)
            return json.dumps(_valid_analysis_json())

        models = [{"name": "models/gemini-4-argon", "supportedGenerationMethods": ["generateContent"]},
                  {"name": "models/gemini-4-helium", "supportedGenerationMethods": ["generateContent"]}]
        with mock.patch.object(gem, "list_gemini_models", return_value=models), \
                mock.patch.object(gem, "call_gemini_api", side_effect=fake_call), \
                mock.patch.object(gem, "find_bin", return_value=None), \
                mock.patch.dict("os.environ", {"GEMINI_MODEL": ""}):
            engine, res = gem.run_with_backends("p", gem.api_candidates("k"), "k", gem.validate_single, stage="t")
        self.assertEqual(tried, ["gemini-4-helium"])
        self.assertIsNotNone(res)
        self.assertEqual(res["candidates_screened"], 12)


# --------------------------------------------------------------------------- HTTP gate & concurrency


class TestRequestGate(unittest.TestCase):
    def test_stagger_and_shared_backoff(self):
        clk = FakeClock()
        gate = fad.RequestGate(min_interval=0.5, clock=clk, sleep=clk.sleep)
        starts = []
        for _ in range(4):
            gate.wait_turn()
            starts.append(clk.t)
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertTrue(all(g >= 0.5 - 1e-9 for g in gaps), gaps)
        gate.backoff(4.0)
        before = clk.t
        gate.wait_turn()
        self.assertGreaterEqual(clk.t - before, 4.0 - 1e-9)
        self.assertEqual(gate.requests, 5)
        self.assertEqual(gate.backoffs, 1)

    def test_thread_safe_min_gap_between_starts(self):
        gate = fad.RequestGate(min_interval=0.02)
        starts: list[float] = []
        lock = threading.Lock()

        def worker():
            for _ in range(5):
                gate.wait_turn()
                with lock:
                    starts.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        starts.sort()
        self.assertEqual(len(starts), 15)
        self.assertEqual(gate.requests, 15)
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(min(gaps), 0.015)  # small scheduler tolerance


class TestRunConcurrent(unittest.TestCase):
    def test_bounded_parallelism_errors_and_deadline(self):
        in_flight = [0]
        peak = [0]
        lock = threading.Lock()

        def task(i):
            def _fn():
                with lock:
                    in_flight[0] += 1
                    peak[0] = max(peak[0], in_flight[0])
                time.sleep(0.03)
                with lock:
                    in_flight[0] -= 1
                if i == 3:
                    raise RuntimeError("boom")
                return i * 10
            return _fn

        res, skipped = fad.run_concurrent({i: task(i) for i in range(9)}, max_workers=3)
        self.assertLessEqual(peak[0], 3)
        self.assertGreaterEqual(peak[0], 2)  # actually concurrent
        self.assertIsNone(res[3])
        self.assertEqual(res[8], 80)
        self.assertEqual(skipped, [])

        res, skipped = fad.run_concurrent(
            {"must": lambda: 1, "optional": lambda: 2}, deadline=time.monotonic() - 1, no_deadline={"must"}
        )
        self.assertEqual(res, {"must": 1, "optional": None})
        self.assertEqual(skipped, ["optional"])


class TestPriorityRunner(unittest.TestCase):
    def test_strict_tier_order_regardless_of_add_order(self):
        r = fad.PriorityRunner(workers=1)
        for key, tier in (("core_hourly", fad.TIER_CORE_HOURLY), ("daily", fad.TIER_DAILY), ("craft", fad.TIER_CRAFTING),
                          ("hourly1", fad.TIER_HOURLY), ("market", fad.TIER_ESSENTIAL), ("hourly2", fad.TIER_HOURLY)):
            r.add(key, (lambda k=key: k), tier)
        res, skipped = r.run()
        self.assertEqual(r.started, ["market", "hourly1", "hourly2", "daily", "craft", "core_hourly"])
        self.assertEqual(res["daily"], "daily")
        self.assertEqual(skipped, [])

    def test_hanging_slow_lane_never_blocks_main_workers(self):
        lock = threading.Lock()
        slow_in_flight = [0]
        slow_peak = [0]
        main_done_at: list[float] = []

        def slow():
            with lock:
                slow_in_flight[0] += 1
                slow_peak[0] = max(slow_peak[0], slow_in_flight[0])
            time.sleep(0.25)  # "hanging" movers/deals
            with lock:
                slow_in_flight[0] -= 1
            return None

        def main_task(i):
            def _fn():
                time.sleep(0.01)
                with lock:
                    main_done_at.append(time.monotonic())
                return i
            return _fn

        t0 = time.monotonic()
        r = fad.PriorityRunner(workers=3, slow_workers=1)
        for k in ("movers:h24", "movers:d7", "deals"):
            r.add(k, slow, fad.TIER_LOW, lane="slow")
        for i in range(30):
            r.add(f"hourly:{i}", main_task(i), fad.TIER_HOURLY, deadline=t0 + 0.3)
        res, skipped = r.run()
        self.assertEqual(slow_peak[0], 1, "slow calls may occupy at most one worker")
        self.assertEqual(skipped, [], "high-priority tasks must not be skipped because slow calls ran")
        self.assertEqual(sorted(res[f"hourly:{i}"] for i in range(30)), list(range(30)))
        # 30 x 10ms on 3 main workers finishes long before the 3 x 250ms slow lane
        self.assertLess(max(main_done_at) - t0, 0.5)
        self.assertGreaterEqual(time.monotonic() - t0, 0.75 - 0.05)

    def test_per_tier_deadlines_skip_only_late_low_priority(self):
        now = time.monotonic()
        r = fad.PriorityRunner(workers=2)
        r.add("market:tracked", lambda: "m", fad.TIER_ESSENTIAL)
        r.add("hourly:1", lambda: "h", fad.TIER_HOURLY, deadline=now + 60)
        r.add("crafting:cooking", lambda: "c", fad.TIER_CRAFTING, deadline=now + 60)
        r.add("hourly:99", lambda: "core", fad.TIER_CORE_HOURLY, deadline=now - 1)
        res, skipped = r.run()
        self.assertEqual(skipped, ["hourly:99"])
        self.assertEqual((res["market:tracked"], res["hourly:1"], res["crafting:cooking"]), ("m", "h", "c"))
        self.assertIsNone(res["hourly:99"])
        # Deadlines in config: candidate hourlies outlast every lower tier
        for mode in ("bnet", "v2"):
            dl = fad.FAH_DEADLINES_S[mode]
            self.assertTrue(all(dl[fad.TIER_HOURLY] >= dl[t] for t in dl), mode)
            self.assertLess(dl[fad.TIER_LOW], dl[fad.TIER_CRAFTING])
        self.assertLessEqual(fad.FAH_DEADLINES_S["bnet"][fad.TIER_HOURLY], 80)
        self.assertLessEqual(fad.FAH_TOTAL_BUDGET_S, 90)

    def test_on_done_injects_tasks_ahead_of_lower_tiers(self):
        r = fad.PriorityRunner(workers=1)

        def on_done(key, value, runner):
            if key == "market:tracked":
                runner.add("hourly:new", lambda: "n", fad.TIER_HOURLY)

        r.on_done = on_done
        r.add("market:tracked", lambda: "m", fad.TIER_ESSENTIAL)
        r.add("daily:1", lambda: "d", fad.TIER_DAILY)
        r.add("hourly:old", lambda: "o", fad.TIER_HOURLY)
        res, _ = r.run()
        self.assertEqual(r.started, ["market:tracked", "hourly:old", "hourly:new", "daily:1"])
        self.assertEqual(res["hourly:new"], "n")

    def test_slow_tasks_join_main_lane_without_slow_workers(self):
        r = fad.PriorityRunner(workers=1, slow_workers=0)
        r.add("deals", lambda: "x", fad.TIER_LOW, lane="slow")
        r.add("daily:1", lambda: "d", fad.TIER_DAILY)
        res, _ = r.run()
        self.assertEqual(r.started, ["daily:1", "deals"])
        self.assertEqual(res["deals"], "x")


class TestRetryLimits(unittest.TestCase):
    def setUp(self):
        self.clk = FakeClock()
        self.gate = fad.RequestGate(min_interval=0.0, clock=self.clk, sleep=self.clk.sleep)
        self.backoffs: list[float] = []
        orig = self.gate.backoff

        def rec(s):
            self.backoffs.append(s)
            orig(s)

        self.gate.backoff = rec
        self.patch = mock.patch.object(fad, "GATE", self.gate)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_5xx_gives_up_after_one_fast_retry_with_capped_retry_after(self):
        attempts: list[float] = []

        def boom(req, timeout=None):
            attempts.append(timeout)
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {"Retry-After": "120"}, None)

        with mock.patch("urllib.request.urlopen", side_effect=boom):
            with self.assertRaises(RuntimeError):
                fad.api_get("/houses/3/movers", {"window": 24})
        self.assertEqual(len(attempts), fad.MAX_RETRIES + 1)
        self.assertLessEqual(fad.MAX_RETRIES, 2)
        self.assertTrue(all(t <= 15 for t in attempts), attempts)
        self.assertEqual(len(self.backoffs), fad.MAX_RETRIES)
        self.assertTrue(all(b <= fad.RETRY_AFTER_CAP_S <= 10 for b in self.backoffs), self.backoffs)
        self.assertLessEqual(sum(self.clk.sleeps), fad.RETRY_AFTER_CAP_S * fad.MAX_RETRIES + 1e-9)

    def test_critical_tracked_market_call_has_at_most_two_retries(self):
        attempts: list[float] = []

        def boom(req, timeout=None):
            attempts.append(timeout)
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "3"}, None)

        with mock.patch("urllib.request.urlopen", side_effect=boom):
            items, raw = fad.fetch_market({14342: "mooncloth"})
        self.assertEqual((items, raw), ([], {}))
        self.assertEqual(len(attempts), fad.CRITICAL_RETRIES + 1)
        self.assertLessEqual(fad.CRITICAL_RETRIES, 2)
        self.assertEqual(self.backoffs, [3.0, 3.0])  # Retry-After honoured (below the cap)

    def test_movers_and_deals_fail_fast_without_retry_or_shared_backoff(self):
        attempts: list[tuple[str, float]] = []

        def hang(req, timeout=None):
            attempts.append((req.full_url, timeout))
            raise socket.timeout("timed out")

        with mock.patch("urllib.request.urlopen", side_effect=hang):
            self.assertIsNone(fad.fetch_movers(24))
            self.assertIsNone(fad.fetch_movers(168))
            self.assertIsNone(fad.fetch_deals())
        self.assertEqual(len(attempts), 3, "exactly one attempt per low-priority endpoint")
        self.assertTrue(all(t == fad.LOW_PRIORITY_TIMEOUT_S <= 12 for _u, t in attempts), attempts)
        self.assertEqual(self.backoffs, [], "a hanging low-priority call must not pause the other workers")

    def test_crafting_gets_a_longer_read_timeout_one_retry_then_previous_snapshot(self):
        # /crafting answers in ~15-19s: it alone gets CRAFTING_TIMEOUT_S; every other endpoint keeps its timeout
        attempts: list[tuple[str, float]] = []

        def hang(req, timeout=None):
            attempts.append((urllib.parse.urlsplit(req.full_url).path, timeout))
            raise socket.timeout("The read operation timed out")

        with mock.patch("urllib.request.urlopen", side_effect=hang):
            self.assertIsNone(fad.fetch_crafting(fad.CRAFTING_PROFESSIONS["enchanting"]))
            self.assertIsNone(fad.safe_get("/houses/3/market", {"ids": "1"}))
            self.assertIsNone(fad.fetch_movers(24))
        craft = [t for p, t in attempts if p.endswith("/crafting")]
        self.assertEqual(craft, [fad.CRAFTING_TIMEOUT_S] * (fad.MAX_RETRIES + 1), "single retry kept")
        self.assertTrue(30 <= fad.CRAFTING_TIMEOUT_S <= 60)
        self.assertEqual([t for p, t in attempts if p.endswith("/market")], [fad.TIMEOUT_S] * (fad.MAX_RETRIES + 1))
        self.assertEqual([t for p, t in attempts if p.endswith("/movers")], [fad.LOW_PRIORITY_TIMEOUT_S])
        self.assertEqual(fad.TIMEOUT_S, 15)
        # bounded: a crafting task that starts at its tier deadline ends within 2 timeouts + one capped backoff
        worst = max(fad.FAH_DEADLINES_S["v2"].values()) + 2 * fad.CRAFTING_TIMEOUT_S + fad.RETRY_AFTER_CAP_S
        self.assertLess(worst, 15 * 60)
        # a slow (but answered) crafting call is used, not replaced by the previous snapshot
        row = {"recipe_id": 1, "recipe_name": "R", "profession": "enchanting", "complete": True,
               "item": {"item_id": 7, "name": "Thing", "quality": 2}}
        with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=None: FakeResponse({"rows": [row]})):
            self.assertEqual([r["item"]["name"] for r in fad.fetch_crafting(fad.CRAFTING_PROFESSIONS["enchanting"])], ["Thing"])

    def test_non_retryable_status_raises_immediately_and_retry_then_success(self):
        n = [0]

        def not_found(req, timeout=None):
            n[0] += 1
            raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)

        with mock.patch("urllib.request.urlopen", side_effect=not_found):
            self.assertIsNone(fad.safe_get("/items/1"))
        self.assertEqual(n[0], 1)

        seq = [urllib.error.URLError("timed out"), FakeResponse({"ok": 1})]

        def flaky(req, timeout=None):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch("urllib.request.urlopen", side_effect=flaky):
            self.assertEqual(fad.api_get("/x"), {"ok": 1})
        self.assertEqual(self.backoffs, [fad.BACKOFF_BASE_S])


# --------------------------------------------------------------------------- candidate selection


class TestHourlyCandidateSelection(unittest.TestCase):
    def test_candidates_then_flips_then_tracked_with_cap_and_exclude(self):
        overnight = {"candidates": [{"item_id": i, "score": s} for i, s in ((5051, 80), (248704, 90), (21151, 70), (6587, 60))]}
        full_ah = {"high_velocity_flips": [{"item_id": 5051}, {"item_id": 900}, {"item_id": 901}]}
        tracked = [14342, 14256, 12360]
        picked = fad.select_hourly_candidates(overnight, full_ah, tracked, cap=7, screen_slots=5, flip_slots=2)
        self.assertEqual(picked[:3], [248704, 5051, 21151])  # overnight by score first
        self.assertIn(900, picked)
        self.assertIn(901, picked)
        self.assertEqual(len(picked), 7)
        self.assertEqual(picked[5:], [14342, 14256])  # tracked fill the remainder
        self.assertNotIn(6587, picked)  # screen slots exhausted

        again = fad.select_hourly_candidates(overnight, full_ah, tracked, cap=4, screen_slots=4, exclude=set(picked))
        self.assertEqual(again, [6587, 12360])

    def test_screen_candidate_ids_round_robin(self):
        overnight = {"candidates": [{"item_id": 1}, {"item_id": 2}]}
        full_ah = {"high_velocity_flips": [{"item_id": 3}], "underpriced_snipes": [{"item_id": 4}, {"item_id": 1}],
                   "thin_supply_resets": [{"item_id": 5}]}
        self.assertEqual(fad.screen_candidate_ids(overnight, full_ah, limit=4, exclude={5}), [1, 3, 4, 2])


def _hourly_points(base: int, night: int, days: int = 14) -> list[dict]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    pts = []
    for h in range(days * 24):
        ts = now - timedelta(hours=h)
        hr_ct = ts.astimezone(fad.CT).hour
        price = night if hr_ct in fad.LATE_NIGHT_HOURS_CT else base
        pts.append({"ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "p10_unit": price, "min_unit": price - 5, "median_unit": price + 5})
    return list(reversed(pts))


def _herb_commodities(item_id: int) -> list[dict]:
    aucs = [{"id": 1, "item": {"id": item_id}, "quantity": 30, "unit_price": 1000}]
    for i in range(10):
        aucs.append({"id": 10 + i, "item": {"id": item_id}, "quantity": 50, "unit_price": 1500 + i * 10})
    return aucs


class TestCycleMetricsReachOvernight(unittest.TestCase):
    def test_screen_counts_cycle_metrics_for_candidate(self):
        agg = bnet_ah.aggregate_auctions([], _herb_commodities(7777))
        catalog = {"7777": {"name": "Test Herb", "category": "herbs"}}
        fah = {7777: {"item_id": 7777, "name": "Test Herb", "category": "herbs", "sold_per_day": 500.0}}
        now_ct = datetime(2026, 12, 23, 23, 0, tzinfo=fad.CT)  # Wednesday night
        base = bnet_ah.screen_overnight_candidates(agg, {}, catalog, forever_ah_by_id=fah, cycle_metrics={}, now_ct=now_ct)
        self.assertEqual(base["stats"]["with_cycle_metrics_count"], 0)
        self.assertEqual([c["item_id"] for c in base["candidates"]], [7777])

        cm = fad.compute_cycle_metrics(7777, "Test Herb", "herbs", 500.0, hourly_points=_hourly_points(1500, 1350))
        self.assertEqual(cm["resolution"], "hour")
        res = bnet_ah.screen_overnight_candidates(agg, {}, catalog, forever_ah_by_id=fah,
                                                  cycle_metrics={"7777": cm}, now_ct=now_ct)
        self.assertEqual(res["stats"]["with_cycle_metrics_count"], 1)
        self.assertLess(res["candidates"][0]["overnight_dip_pct"], 0)

    def test_unknown_volume_stays_null(self):
        cm = fad.compute_cycle_metrics(1, "X", "herbs", None, hourly_points=_hourly_points(100, 90))
        self.assertIsNone(cm["est_daily_volume"])
        rows, _counts = fad.build_expanded_market(
            [], [{"item_id": 5, "name": "Bnet Only Herb", "category": "herbs", "price": 500, "sold_per_day": None}], {}, [], {}
        )
        self.assertIsNone(rows[0]["sold_per_day"])


# --------------------------------------------------------------------------- end-to-end fetch (mocked)


class FakeForeverAH:
    """Routes Forever AH URLs to deterministic fixture payloads; records every URL. `now` pins the fixture clock
    (market-row / as_of timestamp 20 min before it, daily points up to its UTC day) so a test can keep both
    consistent with the run's own clock; default: the fixed 2026-12-27T17:00Z snapshot and the real clock."""

    def __init__(self, names: dict[int, str], spd: float = 500.0, now: datetime | None = None):
        self.names = names
        self.spd = spd
        self.now = now
        self.as_of = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ") if now else "2026-12-27T17:00:00Z"
        self.urls: list[str] = []
        self.lock = threading.Lock()

    def market_row(self, iid: int, price: int = 1500) -> dict:
        return {
            "item": {"item_id": iid, "name": self.names.get(iid, f"Fixture Item {iid}"), "quality": "COMMON",
                     "item_class": "Trade Goods", "item_subclass": "Herb"},
            "current": {"ts": self.as_of, "min_unit": price - 10, "p10_unit": price, "median_unit": price + 20,
                        "quantity": 500, "listings": 40},
            "stats": {"market_value": price + 30, "sold_per_day": self.spd, "trend_pct": 1.0},
        }

    def __call__(self, req, timeout=None):
        url = req.full_url
        with self.lock:
            self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path.replace("/v1", "", 1)
        if path.endswith("/market"):
            if "ids" in q:
                ids = [int(x) for x in q["ids"].split(",")]
                return FakeResponse({"house": {"house_key": 3}, "as_of": self.as_of,
                                     "rows": [self.market_row(i) for i in ids]})
            return FakeResponse({"total": 3, "rows": [self.market_row(8000 + n) for n in range(3)]})
        if path.endswith("/crafting"):
            return FakeResponse({"rows": [{
                "recipe_id": 1, "recipe_name": "Transmute: Arcanite", "complete": True,
                "item": {"item_id": 12360, "name": "Arcanite Bar"}, "unit_value": 250000, "cost": 160000,
                "profit": 77500, "sold_per_day": 50, "reagents": [],
            }]})
        if path.endswith("/movers"):
            return FakeResponse({"window_hours": int(q.get("window", 24)), "risers": [], "fallers": []})
        if path.endswith("/deals"):
            return FakeResponse({"rows": []})
        if "/history" in path:
            if q.get("resolution") == "hour":
                return FakeResponse({"points": _hourly_points(1500, 1350)})
            now = self.now or datetime.now(timezone.utc)
            return FakeResponse({"points": [
                {"ts": (now - timedelta(days=d)).strftime("%Y-%m-%dT00:00:00Z"), "p10_unit": 1500, "min_unit": 1490,
                 "median_unit": 1520, "quantity": 500, "listings": 40}
                for d in range(30, -1, -1)
            ]})
        if path.startswith("/items/"):
            return FakeResponse({})
        raise AssertionError(f"unexpected URL {url}")


class TestFetchPipelineEndToEnd(unittest.TestCase):
    def _run(self, bnet_env: bool, bnet_ok: bool = True, urlopen=None, patches=()) -> tuple[dict, FakeForeverAH]:
        router = FakeForeverAH({7777: "Test Herb"})
        bnet_payload = {
            "region": "us", "namespace": "dynamic-forever-us", "ruleset_id": 2, "ruleset_name": "Normal",
            "ruleset_mode": "discovered", "house_id": 111, "house_name": "US 111", "house_index_mode": "discovered",
            "regular_auctions": [], "commodity_auctions": _herb_commodities(7777), "fetch_duration_s": 1.6,
        }
        env = {"BNET_CLIENT_ID": "id", "BNET_CLIENT_SECRET": "secret"} if bnet_env else {"BNET_CLIENT_ID": "", "BNET_CLIENT_SECRET": ""}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cache = tmp / "item_ids_cache.json"
            cache.write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 1001, "Demonsage": 1002, "Death Lotus": 1003}))
            fetch_mock = mock.Mock(return_value=bnet_payload) if bnet_ok else mock.Mock(side_effect=RuntimeError("bnet down"))
            with mock.patch.object(fad, "DATA_DIR", tmp), \
                    mock.patch.object(fad, "OUT_PATH", tmp / "latest.json"), \
                    mock.patch.object(fad, "CACHE_PATH", cache), \
                    mock.patch.object(fad.GATE, "min_interval", 0.0), \
                    mock.patch("urllib.request.urlopen", side_effect=urlopen(router) if urlopen else router), \
                    mock.patch.object(bnet_ah, "fetch_full_ah", fetch_mock), \
                    mock.patch.object(bnet_ah, "load_full_ah_history", return_value={}), \
                    mock.patch.object(bnet_ah, "save_full_ah_history", return_value=0), \
                    mock.patch.object(bnet_ah, "load_item_catalog", return_value={"7777": {"name": "Test Herb", "category": "herbs"}}), \
                    mock.patch.object(bnet_ah, "save_item_catalog", return_value=None), \
                    mock.patch.object(bnet_ah, "enrich_item_catalog", return_value=0), \
                    mock.patch.dict("os.environ", env), \
                    contextlib.ExitStack() as stack:
                for pt in patches:
                    stack.enter_context(pt)
                rc = fad.main()
                self.assertEqual(rc, 0)
                out = json.loads((tmp / "latest.json").read_text(encoding="utf-8"))
        return out, router

    def test_bnet_first_skips_bulk_pages_and_feeds_cycle_metrics_to_overnight(self):
        out, router = self._run(bnet_env=True)
        self.assertEqual(out["data_source_mode"], "bnet_full_ah_hybrid")
        self.assertFalse(any("class=" in u for u in router.urls), "bulk class pages must be skipped when Battle.net works")
        market_id_calls = [u for u in router.urls if "/market?" in u and "ids=" in u]
        self.assertTrue(any("7777" in urllib.parse.unquote(u) for u in market_id_calls), "screen candidate priced via ids")
        hourly = [u for u in router.urls if "resolution=hour" in u]
        self.assertTrue(any("/items/7777/history" in u for u in hourly), "hourly history fetched for the overnight candidate")
        self.assertLessEqual(len(hourly), fad.HOURLY_HARD_CAP)

        oc = out["overnight_candidates"]
        # The screener returns the candidate; with no stored price history (load_full_ah_history mocked empty) the
        # pure-flip data gate then holds it back from the headline picks for "history" (pure_flip.finalize).
        self.assertEqual([c["item_id"] for c in oc["candidates"]], [])
        self.assertEqual([(g["item_id"], g["why"]) for g in oc["data_gated"]], [(7777, "history")])
        self.assertEqual(oc["stats"]["data_gate"], {"history": 1})
        self.assertGreater(oc["stats"]["with_cycle_metrics_count"], 0)
        self.assertEqual(out["cycle_metrics"]["7777"]["resolution"], "hour")
        self.assertEqual(oc["data_gated"][0]["ev"]["spd"], 500.0)  # real Forever AH value, not invented

        # Backward-compatible latest.json keys + new per-phase timing
        for k in ("tracked_items", "expanded_market", "history", "cycle_metrics", "cooldown_margins", "crafting",
                  "movers", "deals", "full_ah", "market_scan_stats", "stale_sections"):
            self.assertIn(k, out)
        scan = out["market_scan_stats"]
        self.assertIn("bnet_full_ah_scan", scan["phase_durations_s"])
        self.assertIn("forever_ah_batch", scan["phase_durations_s"])
        self.assertEqual(scan["forever_ah_requests"], len(router.urls))
        self.assertEqual(len(out["crafting"]["alchemy"]), 1)
        self.assertEqual(out["stale_sections"], [])
        bnet_rows = [r for r in out["expanded_market"] if r["item_id"] == 7777]
        self.assertEqual(bnet_rows[0]["bnet_min_buyout"], 1000)

    @staticmethod
    def _main_lane(urls: list[str]) -> list[str]:
        return [u for u in urls if "/movers" not in u and "/deals" not in u]

    def test_candidate_hourlies_scheduled_before_daily_crafting_and_movers(self):
        out, router = self._run(bnet_env=True, patches=(mock.patch.object(fad, "FAH_WORKERS", 1),))
        lane = self._main_lane(router.urls)
        core = {str(fad.TRACKED[k][0]) for k in fad.HISTORY_KEYS}

        def idx(pred):
            return [i for i, u in enumerate(lane) if pred(u)]

        def hourly_of(u):
            return u.split("/items/")[1].split("/")[0] if "resolution=hour" in u else None

        essential = idx(lambda u: "/market?" in u or "profession=171" in u or "profession=197" in u)
        cand_hourly = idx(lambda u: hourly_of(u) is not None and hourly_of(u) not in core)
        daily = idx(lambda u: "resolution=day" in u)
        extra_craft = idx(lambda u: "/crafting" in u and "profession=171" not in u and "profession=197" not in u)
        core_hourly = idx(lambda u: hourly_of(u) in core)
        self.assertEqual(len(daily), 16)
        self.assertEqual(len(extra_craft), 5)
        self.assertTrue(cand_hourly, "candidate hourly history fetched")
        self.assertLess(max(essential), min(cand_hourly))
        self.assertLess(max(cand_hourly), min(daily), "candidate hourlies before tracked daily histories")
        self.assertLess(max(daily), min(extra_craft))
        self.assertLess(max(extra_craft), min(core_hourly))
        self.assertEqual(out["stale_sections"], [])

    def test_mid_batch_rescreen_queues_fresh_candidates_inside_the_batch(self):
        real_screen = bnet_ah.screen_overnight_candidates
        calls = [0]
        lock = threading.Lock()

        def screen(*a, **kw):
            res = real_screen(*a, **kw)
            with lock:
                calls[0] += 1
                n = calls[0]
            if n == 2:  # the mid-batch re-screen (fresh Forever AH sold/day) surfaces a new candidate
                res = dict(res, candidates=list(res.get("candidates") or []) + [{"item_id": 6666, "score": 99}])
            return res

        out, router = self._run(bnet_env=True, patches=(
            mock.patch.object(fad, "FAH_WORKERS", 1),
            mock.patch.object(bnet_ah, "screen_overnight_candidates", side_effect=screen),
        ))
        lane = self._main_lane(router.urls)
        mid = [i for i, u in enumerate(lane) if "/items/6666/history" in u and "resolution=hour" in u]
        daily = [i for i, u in enumerate(lane) if "resolution=day" in u]
        self.assertEqual(len(mid), 1)
        self.assertLess(mid[0], min(daily), "mid-batch candidate hourly runs at candidate priority")
        self.assertEqual(out["cycle_metrics"]["6666"]["resolution"], "hour")
        self.assertEqual(out["overnight_candidates"]["stats"]["hourly_histories_fetched"], 18)
        self.assertIn("mid_batch_rescreen", out["market_scan_stats"]["phase_durations_s"])

    def test_hanging_movers_do_not_starve_histories_or_crafting(self):
        attempts: list[str] = []

        def wrap(router):
            def _open(req, timeout=None):
                if "/movers" in req.full_url or "/deals" in req.full_url:
                    attempts.append(req.full_url)
                    time.sleep(0.3)  # hangs until (scaled) timeout
                    raise socket.timeout("timed out")
                time.sleep(0.005)
                return router(req, timeout)
            return _open

        tight = {fad.TIER_HOURLY: 0.6, fad.TIER_DAILY: 0.6, fad.TIER_CRAFTING: 0.6, fad.TIER_CORE_HOURLY: 0.6,
                 fad.TIER_LOW: 0.6}
        out, _router = self._run(bnet_env=True, urlopen=wrap, patches=(
            mock.patch.dict(fad.FAH_DEADLINES_S, {"bnet": tight}),
        ))
        self.assertEqual(len(attempts), len(set(attempts)), "no retries for hanging movers/deals")
        self.assertLessEqual(len(attempts), 3)
        self.assertTrue(set(out["stale_sections"]) <= {"movers.h24", "movers.d7", "deals"}, out["stale_sections"])
        self.assertIn("movers.h24", out["stale_sections"])
        scan = out["market_scan_stats"]
        self.assertEqual(scan["hourly_history_items_count"], 17)  # 1 candidate + 16 tracked, none skipped
        self.assertEqual(len(scan["professions_scanned"]), 7)
        self.assertEqual(scan["forever_ah_backoffs"], 0)

    def test_forever_ah_fallback_when_bnet_unavailable(self):
        for bnet_env, bnet_ok in ((False, True), (True, False)):
            out, router = self._run(bnet_env=bnet_env, bnet_ok=bnet_ok)
            self.assertEqual(out["data_source_mode"], "forever_ah_v2")
            self.assertEqual(sum(1 for u in router.urls if "class=" in u), len(fad.BULK_MARKET_QUERIES))
            self.assertEqual(out["overnight_candidates"]["stats"]["source_mode"], "forever_ah_fallback")
            self.assertTrue(out["expanded_market"])
            self.assertTrue(any("resolution=hour" in u for u in router.urls))
            if bnet_env:
                self.assertIn("bnet_full_ah", out["stale_sections"])

    def test_stale_fallback_when_endpoints_fail(self):
        prev = {"crafting": {"enchanting": [{"recipe_name": "Prev Enchant"}]},
                "movers": {"h24": {"window_hours": 24, "risers": [{"name": "Prev"}], "fallers": []}}}
        router = FakeForeverAH({7777: "Test Herb"})

        def flaky(req, timeout=None):
            if "profession=333" in req.full_url or "movers" in req.full_url and "window=24" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)
            return router(req, timeout)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "latest.json").write_text(json.dumps(prev))
            cache = tmp / "c.json"
            cache.write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 1001, "Demonsage": 1002, "Death Lotus": 1003}))
            clk = FakeClock()
            with mock.patch.object(fad, "DATA_DIR", tmp), mock.patch.object(fad, "OUT_PATH", tmp / "latest.json"), \
                    mock.patch.object(fad, "CACHE_PATH", cache), \
                    mock.patch.object(fad, "GATE", fad.RequestGate(min_interval=0.0, sleep=lambda s: clk.sleep(min(s, 0.001)))), \
                    mock.patch("urllib.request.urlopen", side_effect=flaky), \
                    mock.patch.dict("os.environ", {"BNET_CLIENT_ID": "", "BNET_CLIENT_SECRET": ""}):
                self.assertEqual(fad.main(), 0)
                out = json.loads((tmp / "latest.json").read_text(encoding="utf-8"))
        self.assertIn("crafting.enchanting", out["stale_sections"])
        self.assertIn("movers.h24", out["stale_sections"])
        self.assertEqual(out["crafting"]["enchanting"][0]["recipe_name"], "Prev Enchant")
        self.assertEqual(out["movers"]["h24"]["risers"][0]["name"], "Prev")


if __name__ == "__main__":
    unittest.main()
