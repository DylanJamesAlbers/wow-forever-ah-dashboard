#!/usr/bin/env python3
"""Offline tests for Wave 5 (no network; all HTTP mocked).

Covers: the 429-adaptive request gate and per-request latency stats, 4+1 workers and the early start of
Battle.net-independent Forever AH requests during the Battle.net scan (batch simulation vs the Wave 4 plan),
hourly selection with Shadow Priest raid-consumable priority, 24h reuse of hourly cycle metrics from the previous
latest.json (three runs sharing one data/ dir), the quant intraday blend of Forever AH hourly windows with our
per-run scans, the Gemini thinking-level body with its automatic legacy fallback + usage logging, and the
deterministic backtester (math on small synthetic fixtures, determinism, verify.py consistency checks, panel).

Run:  python3 scripts/test_wave5.py
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import math
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_with_gemini as gem  # noqa: E402
import backtest  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard as bd  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import highlights  # noqa: E402
import quant_engine as qe  # noqa: E402
import test_speed_pipeline as tsp  # noqa: E402
import verify  # noqa: E402

UTC = timezone.utc


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- request gate


class TestRequestGateWave5(unittest.TestCase):
    def test_latency_stats_and_429_cap(self):
        clk = tsp.FakeClock()
        gate = fad.RequestGate(min_interval=0.0, clock=clk, sleep=clk.sleep)
        gate.wait_turn()
        gate.wait_turn()
        self.assertEqual(gate.in_flight, 2)
        gate.done(1.0)
        gate.done(3.0)
        self.assertEqual(gate.in_flight, 0)
        st = gate.latency_stats()
        self.assertEqual((st["n"], st["p50_s"], st["max_s"], st["sum_s"]), (2, 2.0, 3.0, 4.0))
        self.assertIsNone(gate.max_in_flight)  # unbounded (worker count) until a 429
        self.assertTrue(gate.note_429())
        self.assertFalse(gate.note_429())  # applied once
        self.assertEqual(gate.max_in_flight, fad.FAH_MAX_IN_FLIGHT_AFTER_429)
        self.assertEqual(gate.backoffs, 0)  # the cap is not a backoff

    def test_capped_gate_waits_for_a_finished_request(self):
        clk = tsp.FakeClock()
        gate = fad.RequestGate(min_interval=0.0, clock=clk, after_429_cap=1)
        gate.note_429()
        gate.wait_turn()  # 1 in flight = the cap

        def sleep(s):
            clk.sleep(s)
            gate.done(0.5)  # the in-flight request finishes while we wait

        gate.sleep = sleep
        waited = gate.wait_turn()
        self.assertGreater(waited, 0)
        self.assertEqual(gate.in_flight, 1)

    def test_api_get_429_caps_in_flight_and_records_latency(self):
        clk = tsp.FakeClock()
        gate = fad.RequestGate(min_interval=0.0, clock=clk, sleep=clk.sleep)
        calls = [0]

        def urlopen(req, timeout=None):
            calls[0] += 1
            if calls[0] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, None)
            return tsp.FakeResponse({"ok": 1})

        with mock.patch.object(fad, "GATE", gate), mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                mock.patch.object(fad, "log"):
            self.assertEqual(fad.api_get("/x"), {"ok": 1})
        self.assertEqual(gate.max_in_flight, fad.FAH_MAX_IN_FLIGHT_AFTER_429)
        self.assertEqual(gate.latency_stats()["n"], 2)
        self.assertEqual((gate.backoffs, gate.in_flight), (1, 0))


# --------------------------------------------------------------------------- batch simulation


def simulate_end(specs, latency: float, workers: int, slow_workers: int = 1, stagger: float = 0.5,
                 deadlines=None) -> tuple[float, list]:
    """Discrete-event model of PriorityRunner (strict tier order, slow lane helps once empty, start-by
    deadlines, global stagger). Returns (batch end time, skipped keys)."""
    deadlines = deadlines if deadlines is not None else fad.FAH_DEADLINES_S["bnet"]
    pending = sorted(((t, i, k, lane) for i, (k, t, lane) in enumerate(specs)), key=lambda x: (x[0], x[1]))
    free = [(0.0, "main")] * workers + [(0.0, "slow")] * slow_workers
    skipped, last_start, end = [], -stagger, 0.0
    while pending:
        free.sort()
        t_free, home = free.pop(0)
        lanes = ("slow", "main") if home == "slow" else ("main",)
        task = next((p for lane in lanes for p in pending if p[3] == lane), None)
        if task is None:
            free.append((math.inf, home))
            if all(f[0] == math.inf for f in free):
                break
            continue
        pending.remove(task)
        start = max(t_free, last_start + stagger)
        dl = deadlines.get(task[0])
        if dl is not None and start > dl:
            skipped.append(task[2])
            free.append((t_free, home))
            continue
        last_start = start
        end = max(end, start + latency)
        free.append((start + latency, home))
    return end, skipped


class TestBatchSpeedWave5(unittest.TestCase):
    WAVE4 = dict(bnet_ok=True, n_market_chunks=3, hourly_screen_ids=list(range(100, 122)),  # 16 + 6 mid
                 daily_ids=list(range(8)), hourly_core_ids=list(range(200, 208)), mover_windows=[])
    WAVE5 = dict(bnet_ok=True, n_market_chunks=3, hourly_screen_ids=list(range(100, 118)),  # 14 + 4 mid
                 daily_ids=list(range(fad.DAILY_REFRESH_PER_RUN)), hourly_core_ids=list(range(200, 204)), mover_windows=[])

    def test_wave5_plan_is_faster_and_never_skips(self):
        old_end, _ = simulate_end(fad.plan_fah_batch(**self.WAVE4), latency=5.1, workers=3)
        new_end, skipped = simulate_end(fad.plan_fah_batch(**self.WAVE5), latency=5.1, workers=fad.FAH_WORKERS)
        self.assertEqual(skipped, [])
        self.assertLess(new_end, old_end * 0.65, (old_end, new_end))  # ~67s -> ~41s at the measured 5.1s/request
        for latency in (5.0, 6.0, 7.0):  # pessimistic: more workers may make each request slower
            _end, skipped = simulate_end(fad.plan_fah_batch(**self.WAVE5), latency=latency, workers=fad.FAH_WORKERS)
            self.assertEqual(skipped, [], f"latency {latency}s")

    def test_politeness_limits(self):
        self.assertLessEqual(fad.FAH_WORKERS + fad.SLOW_LANE_WORKERS, 5)
        self.assertGreaterEqual(fad.MIN_INTERVAL_S, 0.5)
        self.assertLess(fad.FAH_MAX_IN_FLIGHT_AFTER_429, fad.FAH_WORKERS + fad.SLOW_LANE_WORKERS)
        self.assertLessEqual(fad.HOURLY_MAX_ITEMS + fad.HOURLY_MID_TOPUP_MAX + fad.HOURLY_TOPUP_MAX, fad.HOURLY_HARD_CAP)

    def test_held_runner_waits_for_late_tasks(self):
        runner = fad.PriorityRunner(workers=2)
        runner.add("early", lambda: "e")
        runner.hold()
        runner.start()
        time.sleep(0.05)  # early task done, workers idle but alive (held)
        runner.add("late", lambda: "l", tier=1)
        runner.release()
        res, skipped = runner.join()
        self.assertEqual(res, {"early": "e", "late": "l"})
        self.assertEqual(skipped, [])


# --------------------------------------------------------------------------- hourly selection


class TestHourlySelectionWave5(unittest.TestCase):
    def test_raid_quota_inside_screen_slots_and_exclusion_before_quotas(self):
        overnight = {"candidates": [{"item_id": i, "score": 100 - i} for i in range(1, 11)]}
        full_ah = {"high_velocity_flips": [{"item_id": 50}, {"item_id": 51}, {"item_id": 52}]}
        picked = fad.select_hourly_candidates(
            overnight, full_ah, [14342, 13512], cap=10, screen_slots=7, flip_slots=2, exclude={1},
            priority_ids=[13512, 13444, 9264], priority_slots=2,
        )
        # 3 overnight (1 excluded, so 2-4) + 2 flips + 2 raid consumables, then tracked, then remaining raid
        self.assertEqual(picked, [2, 3, 4, 50, 51, 13512, 13444, 14342, 9264])

    def test_unused_priority_slots_go_back_to_overnight(self):
        overnight = {"candidates": [{"item_id": i, "score": 100 - i} for i in range(1, 11)]}
        picked = fad.select_hourly_candidates(
            overnight, {}, [], cap=6, screen_slots=6, flip_slots=2, exclude={13444},
            priority_ids=[13444], priority_slots=3,
        )
        self.assertEqual(picked, [1, 2, 3, 4, 5, 6])

    def test_observed_raid_ids(self):
        self.assertEqual(fad.observed_raid_ids({13444: {}, 1: {}, 13512: {}}, {}), [13512, 13444])
        prev = {"quant": {"items": {"20520": {}, "999": {}}}}
        self.assertEqual(fad.observed_raid_ids({}, prev), [20520])  # Forever AH-only mode: previous quant records


# --------------------------------------------------------------------------- hourly cache


def _cm(iid: int, fetched_at: str | None = None, resolution: str = "hour", ct: bool = True) -> dict:
    cm = {"item_id": iid, "name": f"Item {iid}", "category": "herbs", "resolution": resolution, "points_count": 300,
          "est_daily_volume": 10.0}
    if ct and resolution == "hour":
        cm["ct_windows"] = {"late_night": {"avg_copper": 90, "samples": 40}, "prime_time": {"avg_copper": 100, "samples": 60},
                            "morning": {"avg_copper": 95, "samples": 40}}
    if fetched_at:
        cm["fetched_at"] = fetched_at
    return cm


class TestHourlyCache(unittest.TestCase):
    NOW = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)

    def prev(self) -> dict:
        n = self.NOW
        return {
            "generated_at_utc": iso(n - timedelta(hours=10)),
            "stale_sections": ["cycle_metrics.mooncloth"],
            "cycle_metrics": {
                "1": _cm(1, iso(n - timedelta(hours=2))),       # own fetch time (Wave 5)
                "2": _cm(2),                                     # pre-Wave-5: the previous run's time (10h)
                "3": _cm(3, resolution="day"),                   # daily: never reused as hourly
                "4": _cm(4, iso(n - timedelta(hours=30))),      # too old
                "14342": _cm(14342),                             # previous run only carried a stale copy
                "6": _cm(6, ct=False),                           # legacy hourly metric without CT windows
            },
        }

    def test_load_ages_and_fresh_set(self):
        cache = fad.load_hourly_cache(self.prev(), self.NOW)
        self.assertEqual(sorted(cache), [1, 2])
        self.assertEqual(cache[2]["fetched_at"], iso(self.NOW - timedelta(hours=10)))
        self.assertEqual(fad.fresh_cached_ids(cache, self.NOW), {1, 2})
        later = self.NOW + timedelta(hours=5)  # item 2 is now 15h old: due for a refresh, still reusable
        self.assertEqual(fad.fresh_cached_ids(cache, later), {1})
        self.assertEqual(sorted(fad.load_hourly_cache(self.prev(), later)), [1, 2])
        self.assertEqual(fad.load_hourly_cache(self.prev(), self.NOW + timedelta(hours=14.5)), {1: cache[1]})
        self.assertEqual(fad.staleness_order([1, 9, 2], cache, self.NOW), [9, 2, 1])  # uncached, then oldest first

    def test_merge_marks_reuse_and_replaces_daily_only(self):
        cache = fad.load_hourly_cache(self.prev(), self.NOW)
        cache[7] = _cm(7, iso(self.NOW - timedelta(hours=3)))
        fresh = dict(_cm(1, iso(self.NOW)), source=fad.HOURLY_SOURCE)
        cms = {"1": fresh, "7": _cm(7, resolution="day")}
        meta = {2: ("Real Name", "consumables", 42.0)}
        used = fad.merge_cached_hourly(cms, cache, lambda i: meta.get(i, (f"Item {i}", "herbs", None)), self.NOW)
        self.assertEqual(used, [2, 7])
        self.assertIs(cms["1"], fresh)  # this run's hourly fetch always wins
        self.assertEqual(cms["7"]["resolution"], "hour")  # cached hourly beats a fresh daily-only metric
        self.assertEqual((cms["7"]["source"], cms["7"]["cache_age_h"]), (fad.HOURLY_CACHED_SOURCE, 3.0))
        self.assertEqual((cms["2"]["name"], cms["2"]["category"], cms["2"]["est_daily_volume"]), ("Real Name", "consumables", 42.0))
        self.assertEqual(cms["2"]["cache_age_h"], 10.0)

    def test_failed_refetch_uses_the_marked_cached_metric_not_the_previous_copy(self):
        cache = fad.load_hourly_cache(self.prev(), self.NOW)
        # compute_all_cycle_metrics fell back to the previous snapshot's copy of item 1 (refetch failed)
        prev_copy = dict(_cm(1, iso(self.NOW - timedelta(hours=2))), source=fad.HOURLY_SOURCE)
        cms = {"1": prev_copy}
        used = fad.merge_cached_hourly(cms, cache, lambda i: (f"Item {i}", "herbs", None), self.NOW, replace_ids=[1])
        self.assertIn(1, used)
        self.assertEqual((cms["1"]["source"], cms["1"]["cache_age_h"]), (fad.HOURLY_CACHED_SOURCE, 2.0))

    def test_coverage_stats_count_returned_candidates(self):
        oc = {"candidates": [{"item_id": 1}, {"item_id": 2}, {"item_id": 3}]}
        cms = {"1": {"resolution": "hour", "source": fad.HOURLY_SOURCE},
               "2": {"resolution": "hour", "source": fad.HOURLY_CACHED_SOURCE}, "9": {"resolution": "day"}}
        self.assertEqual(fad.cycle_coverage_stats(oc, cms), {
            "with_cycle_metrics_returned": 2, "with_hourly_cycle_returned": 2, "with_cached_hourly_returned": 1})


# --------------------------------------------------------------------------- end to end: three runs, one data/ dir


RAID_IDS = (13444, 9264)  # Major Mana Potion, Elixir of Shadow Power


class TestRunsShareHourlyCache(unittest.TestCase):
    def _run(self, tmp: Path, hist: dict, now: datetime, bnet_delay: float = 0.0):
        router = tsp.FakeForeverAH({7777: "Test Herb", 13444: "Major Mana Potion", 9264: "Elixir of Shadow Power"})
        aucs = tsp._herb_commodities(7777) + [a for iid in RAID_IDS for a in tsp._herb_commodities(iid)]
        bnet_payload = {
            "region": "us", "namespace": "dynamic-forever-us", "ruleset_id": 2, "ruleset_name": "Normal",
            "ruleset_mode": "discovered", "house_id": 111, "house_name": "US 111", "house_index_mode": "discovered",
            "regular_auctions": [], "commodity_auctions": aucs, "fetch_duration_s": 1.6,
        }
        saved: list[dict] = []
        events: list[tuple[float, str]] = []
        lock = threading.Lock()

        def fetch_full_ah(*_a, **_k):
            time.sleep(bnet_delay)
            with lock:
                events.append((time.monotonic(), "bnet_done"))
            return copy.deepcopy(bnet_payload)

        def urlopen(req, timeout=None):
            with lock:
                events.append((time.monotonic(), req.full_url))
            return router(req, timeout)

        class FixedDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)

        catalog = {"7777": {"name": "Test Herb", "category": "herbs"},
                   "13444": {"name": "Major Mana Potion", "category": "consumables"},
                   "9264": {"name": "Elixir of Shadow Power", "category": "consumables"}}
        with mock.patch.object(fad, "DATA_DIR", tmp), \
                mock.patch.object(fad, "OUT_PATH", tmp / "latest.json"), \
                mock.patch.object(fad, "CACHE_PATH", tmp / "ids.json"), \
                mock.patch.object(fad.GATE, "min_interval", 0.0), \
                mock.patch.object(fad, "datetime", FixedDT), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                mock.patch.object(bnet_ah, "fetch_full_ah", side_effect=fetch_full_ah), \
                mock.patch.object(bnet_ah, "load_full_ah_history", return_value=json.loads(json.dumps(hist))), \
                mock.patch.object(bnet_ah, "save_full_ah_history", side_effect=lambda h, path=None: saved.append(h) or 0), \
                mock.patch.object(bnet_ah, "load_item_catalog", return_value=copy.deepcopy(catalog)), \
                mock.patch.object(bnet_ah, "save_item_catalog", return_value=None), \
                mock.patch.object(bnet_ah, "enrich_item_catalog", return_value=0), \
                mock.patch.object(fad, "log"), \
                mock.patch.dict("os.environ", {"BNET_CLIENT_ID": "id", "BNET_CLIENT_SECRET": "secret"}):
            self.assertEqual(fad.main(), 0)
        out = json.loads((tmp / "latest.json").read_text(encoding="utf-8"))
        return out, router, saved[-1], events

    @staticmethod
    def hourly_ids(urls: list[str]) -> set[int]:
        return {int(u.split("/items/")[1].split("/")[0]) for u in urls if "resolution=hour" in u}

    def test_cache_reuse_raid_priority_and_refresh(self):
        now1 = datetime(2026, 12, 28, 4, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 1001, "Demonsage": 1002, "Death Lotus": 1003}))
            out1, r1, hist1, _ = self._run(tmp, {}, now1)
            h1 = self.hourly_ids(r1.urls)
            self.assertTrue(set(RAID_IDS) <= h1, "observed raid consumables get hourly histories")
            self.assertIn(13512, h1)  # tracked caster flask runs at raid-consumable priority
            cm = out1["cycle_metrics"]["13444"]
            self.assertEqual((cm["resolution"], cm["source"], cm["fetched_at"]), ("hour", fad.HOURLY_SOURCE, iso(now1)))
            intr = out1["quant"]["items"]["13444"]["intraday"]
            self.assertEqual(intr["src"], "fah_hourly")  # hourly CT windows immediately (only 1 run snapshot so far)
            self.assertIsNotNone(intr["late_vs_prime_pct"])
            cons = {c["item_id"]: c for c in highlights.raid_consumables(out1["quant"]["items"])}
            self.assertIsNotNone(cons[13444]["verdict"])  # the Shadow Priest card has a real spread, not "insufficient"
            self.assertEqual(out1["stale_sections"], [])

            out2, r2, hist2, _ = self._run(tmp, hist1, now1 + timedelta(hours=3))
            h2 = self.hourly_ids(r2.urls)
            self.assertFalse(h1 & h2, "items fetched 3h ago are not refetched")
            cm2 = out2["cycle_metrics"]["13444"]
            self.assertEqual((cm2["source"], cm2["fetched_at"], cm2["cache_age_h"]), (fad.HOURLY_CACHED_SOURCE, iso(now1), 3.0))
            self.assertEqual(out2["quant"]["items"]["13444"]["intraday"]["src"], "fah_hourly")
            self.assertEqual(out2["stale_sections"], [], "cached hourly reuse is never marked stale")
            scan = out2["market_scan_stats"]
            self.assertGreaterEqual(scan["hourly_cached_count"], len(h1))
            self.assertEqual(scan["hourly_history_items_count"], sum(1 for c in out2["cycle_metrics"].values() if c["resolution"] == "hour"))
            st = out2["overnight_candidates"]["stats"]
            self.assertEqual(st["with_cycle_metrics_returned"], st["with_hourly_cycle_returned"])
            self.assertGreaterEqual(st["with_cached_hourly_returned"], 1)
            self.assertLess(sum("resolution=hour" in u for u in r2.urls), sum("resolution=hour" in u for u in r1.urls))

            out3, r3, _h3, _ = self._run(tmp, hist2, now1 + timedelta(hours=20))  # 20h > refresh age, < 24h reuse
            self.assertTrue(set(RAID_IDS) <= self.hourly_ids(r3.urls), "due raid consumables are refetched first")
            self.assertEqual(out3["cycle_metrics"]["13444"]["source"], fad.HOURLY_SOURCE)
            self.assertEqual(out3["stale_sections"], [])
            for c in out3["cycle_metrics"].values():
                if c.get("source") == fad.HOURLY_CACHED_SOURCE:
                    self.assertLess(c["cache_age_h"], fad.HOURLY_REUSE_MAX_H)

    def test_bnet_independent_requests_overlap_the_battle_net_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 1001, "Demonsage": 1002, "Death Lotus": 1003}))
            out, _r, _h, events = self._run(tmp, {}, datetime(2026, 12, 28, 4, 0, tzinfo=UTC), bnet_delay=0.3)
        t_bnet = next(t for t, e in events if e == "bnet_done")
        early = [e for t, e in events if t < t_bnet and e != "bnet_done"]
        self.assertTrue(any("/market?" in u and "14342" in u for u in early), early)  # tracked market row
        self.assertTrue(any("profession=171" in u for u in early))
        self.assertTrue(any("profession=197" in u for u in early))
        self.assertFalse(any("resolution=" in u for u in early), "screen-dependent histories wait for the screen")
        self.assertEqual(out["stale_sections"], [])
        self.assertEqual(len(out["crafting"]["alchemy"]), 1)


# --------------------------------------------------------------------------- quant intraday blend


class TestIntradayBlend(unittest.TestCase):
    @staticmethod
    def runs_obs(late: float, prime: float, n: int) -> list[tuple[datetime, float]]:
        obs = []
        for d in range(n):
            day = datetime(2026, 12, 20 + d, tzinfo=qe.CT)
            obs.append((day.replace(hour=23).astimezone(UTC), late))
            obs.append((day.replace(hour=19).astimezone(UTC), prime))
        return obs

    def test_blend_weights_each_source_equally_in_both_windows(self):
        cycle = {"resolution": "hour", "ct_windows": {
            "late_night": {"avg_copper": 900, "samples": 40}, "prime_time": {"avg_copper": 1000, "samples": 60},
            "morning": {"avg_copper": 950, "samples": 40}}}
        it = qe.intraday_evidence(self.runs_obs(800, 1000, 4), cycle)
        self.assertEqual(it["src"], "fah_hourly+runs")
        # weights: hourly min(40, 60) = 40, runs min(4, 4) = 4
        late = (900 * 40 + 800 * 4) / 44
        prime = 1000.0
        self.assertEqual(it["late"], {"avg": round(late), "n": 44})
        self.assertEqual(it["prime"]["n"], 64)
        self.assertAlmostEqual(it["late_vs_prime_pct"], round((late / prime - 1) * 100, 1))
        self.assertEqual([(b["src"], b["w"], b["late_vs_prime_pct"]) for b in it["blend"]],
                         [("fah_hourly", 40, -10.0), ("runs", 4, -20.0)])
        self.assertIsNone(it["morning"]["avg"])  # our runs have no morning samples: no blended morning number

    def test_single_source_and_mismatched_windows(self):
        cycle = {"resolution": "hour", "ct_windows": {
            "late_night": {"avg_copper": 900, "samples": 40}, "prime_time": {"avg_copper": 1000, "samples": 60}}}
        self.assertEqual(qe.intraday_evidence(self.runs_obs(800, 1000, 2), cycle)["src"], "fah_hourly")  # runs < 3
        legacy = {"resolution": "hour", "overnight_window": {"late_night_avg_copper": 900, "daytime_avg_copper": 1000,
                                                            "samples": {"late_night": 40, "daytime": 100}}}
        self.assertEqual(qe.intraday_evidence(self.runs_obs(800, 1000, 4), legacy)["src"], "runs")  # different windows
        thin = {"resolution": "hour", "ct_windows": {"late_night": {"avg_copper": 900, "samples": 2},
                                                     "prime_time": {"avg_copper": 1000, "samples": 60}}}
        self.assertEqual(qe.intraday_evidence(self.runs_obs(800, 1000, 4), thin)["src"], "runs")


# --------------------------------------------------------------------------- Gemini thinking config + fallback


def _gemini_payload(text: str, finish: str = "STOP", thoughts: int | None = 512) -> dict:
    um = {"promptTokenCount": 7000, "candidatesTokenCount": 4000, "totalTokenCount": 11512}
    if thoughts is not None:
        um["thoughtsTokenCount"] = thoughts
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}], "usageMetadata": um}


class FakeGemini:
    def __init__(self, responses):
        self.responses = list(responses)
        self.bodies: list[dict] = []
        self.urls: list[str] = []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        self.bodies.append(json.loads(req.data.decode("utf-8")))
        r = self.responses.pop(0)
        if isinstance(r, int):
            raise urllib.error.HTTPError(req.full_url, r, "bad", {}, io.BytesIO(b'{"error":{"message":"Unknown name thinkingLevel"}}'))
        return tsp.FakeResponse(r)


class TestGeminiTuning(unittest.TestCase):
    def setUp(self):
        gem._TUNED_REJECTED.clear()
        gem.LAST_CALL.clear()
        self._lvl = mock.patch.object(gem, "GEMINI_THINKING_LEVEL", "low")
        self._lvl.start()
        self._log = mock.patch.object(gem, "log")
        self._log.start()

    def tearDown(self):
        self._lvl.stop()
        self._log.stop()
        gem._TUNED_REJECTED.clear()

    def test_tuned_body_and_usage(self):
        fake = FakeGemini([_gemini_payload('{"a": 1}')])
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            self.assertEqual(gem.call_gemini_api("p", "k", "gemini-4-helium"), '{"a": 1}')
        cfg = fake.bodies[0]["generationConfig"]
        self.assertEqual(cfg["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertEqual(cfg["maxOutputTokens"], gem.GEMINI_MAX_OUTPUT_TOKENS)
        self.assertEqual(cfg["responseMimeType"], "application/json")
        self.assertEqual(gem.LAST_CALL["usage"], {"prompt": 7000, "output": 4000, "thoughts": 512, "total": 11512})
        self.assertEqual(gem.LAST_CALL["thinking_level"], "low")

    def test_400_retries_same_model_without_the_fields(self):
        fake = FakeGemini([400, _gemini_payload('{"a": 1}', thoughts=None)])
        with mock.patch("urllib.request.urlopen", side_effect=fake), mock.patch.object(gem.time, "sleep") as slp:
            self.assertEqual(gem.call_gemini_api("p", "k", "gemini-4-helium"), '{"a": 1}')
        slp.assert_not_called()  # immediate, not a transient retry
        self.assertEqual(fake.urls[0], fake.urls[1])
        self.assertNotIn("thinkingConfig", fake.bodies[1]["generationConfig"])
        self.assertNotIn("maxOutputTokens", fake.bodies[1]["generationConfig"])
        self.assertEqual(fake.bodies[1]["generationConfig"], {"responseMimeType": "application/json", "temperature": 0.4})
        self.assertTrue(gem.LAST_CALL["tuned_fallback"])
        self.assertIsNone(gem.LAST_CALL["thinking_level"])
        # the model stays on the legacy body for the rest of the process
        fake2 = FakeGemini([_gemini_payload('{"b": 2}')])
        with mock.patch("urllib.request.urlopen", side_effect=fake2):
            gem.call_gemini_api("p", "k", "gemini-4-helium")
        self.assertNotIn("thinkingConfig", fake2.bodies[0]["generationConfig"])

    def test_legacy_400_still_fails_over(self):
        fake = FakeGemini([400, 400])
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            with self.assertRaises(gem.GeminiAPIError) as cm:
                gem.call_gemini_api("p", "k", "gemini-4-helium")
        self.assertTrue(cm.exception.prompt_failover)
        self.assertEqual(len(fake.bodies), 2)

    def test_max_tokens_cutoff_retries_legacy(self):
        fake = FakeGemini([_gemini_payload('{"a": ', finish="MAX_TOKENS"), _gemini_payload('{"a": 1}')])
        with mock.patch("urllib.request.urlopen", side_effect=fake):
            self.assertEqual(gem.call_gemini_api("p", "k", "gemini-4-helium"), '{"a": 1}')
        self.assertIn("thinkingConfig", fake.bodies[0]["generationConfig"])
        self.assertNotIn("thinkingConfig", fake.bodies[1]["generationConfig"])

    def test_invalid_tuned_output_retries_preferred_model_with_legacy_body(self):
        fake = FakeGemini([_gemini_payload("not json"), _gemini_payload(json.dumps(tsp._valid_analysis_json()))])
        with mock.patch("urllib.request.urlopen", side_effect=fake), mock.patch.object(gem, "find_bin", return_value=None):
            engine, parsed = gem.run_with_backends("p", ["gemini-4-helium", "gemini-3.8-flash"], "k", gem.validate_single, "t")
        self.assertEqual(engine, "gemini-4-helium (API)")
        self.assertTrue(parsed["top_actions"])
        self.assertTrue(all("/gemini-4-helium:" in u for u in fake.urls))
        self.assertNotIn("thinkingConfig", fake.bodies[1]["generationConfig"])

    def test_off_switch_sends_the_legacy_body(self):
        fake = FakeGemini([_gemini_payload('{"a": 1}')])
        with mock.patch.object(gem, "GEMINI_THINKING_LEVEL", "off"), mock.patch("urllib.request.urlopen", side_effect=fake):
            gem.call_gemini_api("p", "k", "gemini-4-helium")
        self.assertNotIn("thinkingConfig", fake.bodies[0]["generationConfig"])

    def test_main_records_call_metadata(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        fake = FakeGemini([_gemini_payload(json.dumps(tsp._valid_analysis_json()), thoughts=900)])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
            with mock.patch.object(gem, "LATEST_PATH", tmp / "latest.json"), \
                    mock.patch.object(gem, "OUT_PATH", tmp / "gemini_analysis.json"), \
                    mock.patch.object(gem, "SCORECARD_PATH", tmp / "scorecard.json"), \
                    mock.patch.object(gem, "list_gemini_models", side_effect=OSError("offline")), \
                    mock.patch.object(gem, "find_bin", return_value=None), \
                    mock.patch("urllib.request.urlopen", side_effect=fake), \
                    mock.patch.dict("os.environ", {"GEMINI_API_KEY": "fake-key", "GEMINI_MODEL": "", "GEMINI_TWO_PASS": ""}):
                self.assertEqual(gem.main(), 0)
                out = json.loads((tmp / "gemini_analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(out["status"], "live")
        call = out["gemini_calls"][0]
        self.assertEqual((call["stage"], call["model"], call["thinking_level"]), ("screen+audit", "gemini-4-helium", "low"))
        self.assertEqual(call["usage"]["thoughts"], 900)


# --------------------------------------------------------------------------- Gemini step budget


class ScriptedTransport:
    """Fake http_request: per model a list of (seconds, outcome); outcome = payload dict, an HTTP status int or
    "timeout". Advances the fake clock by the scripted seconds (capped at the request's timeout, like a real
    total bound) and records (model, timeout) for every request."""

    def __init__(self, clk, script: dict[str, list]):
        self.clk = clk
        self.script = {m: list(v) for m, v in script.items()}
        self.requests: list[tuple[str, float]] = []

    def __call__(self, req, timeout):
        model = req.full_url.split("/models/")[1].split(":")[0]
        self.requests.append((model, timeout))
        secs, outcome = self.script[model].pop(0)
        if outcome == "timeout" or secs > timeout:
            self.clk.t += timeout
            raise TimeoutError(f"no complete response within {timeout:.0f}s")
        self.clk.t += secs
        if isinstance(outcome, int):
            raise urllib.error.HTTPError(req.full_url, outcome, "err", {}, io.BytesIO(b'{"error":{"message":"x"}}'))
        return json.dumps(outcome).encode("utf-8")


class TestGeminiStepBudget(unittest.TestCase):
    CANDIDATES = ["gemini-4-helium", "gemini-helium", "gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen",
                  "gemini-pro-latest", "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3.7-flash"]

    def setUp(self):
        gem._TUNED_REJECTED.clear()
        self.clk = tsp.FakeClock()
        self._log = mock.patch.object(gem, "log")
        self._log.start()
        self._lvl = mock.patch.object(gem, "GEMINI_THINKING_LEVEL", "low")
        self._lvl.start()

    def tearDown(self):
        self._lvl.stop()
        self._log.stop()
        gem._TUNED_REJECTED.clear()

    def budget(self, total=230):
        return gem.StepBudget(total, clock=self.clk, sleep=self.clk.sleep)

    def ok(self):
        return _gemini_payload(json.dumps(tsp._valid_analysis_json()))

    def run_backends(self, script, budget, candidates=None, cli=None):
        fake = ScriptedTransport(self.clk, script)
        with mock.patch.object(gem, "http_request", side_effect=fake), \
                mock.patch.object(gem, "find_bin", return_value=cli):
            res = gem.run_with_backends("p", candidates or self.CANDIDATES, "k", gem.validate_single, "t", budget=budget)
        return res, fake

    def test_tuned_first_attempt_gets_the_short_slice_and_succeeds_at_20s(self):
        # run 52232653801: gemini-4-helium, thinking=low, 20.2s
        b = self.budget()
        (engine, parsed), fake = self.run_backends({"gemini-4-helium": [(20.2, self.ok())]}, b)
        self.assertEqual(engine, "gemini-4-helium (API)")
        self.assertEqual(fake.requests, [("gemini-4-helium", float(gem.TUNED_GENERATE_TIMEOUT))])
        self.assertTrue(60 <= gem.TUNED_GENERATE_TIMEOUT <= 75)
        self.assertGreaterEqual(gem.TUNED_GENERATE_TIMEOUT, 2.5 * 20.2)  # head room over the one live success
        self.assertAlmostEqual(b.elapsed(), 20.2)

    def test_legacy_body_first_attempt_still_gets_time_for_a_110s_call(self):
        b = self.budget()
        with mock.patch.object(gem, "GEMINI_THINKING_LEVEL", "off"):
            (engine, parsed), fake = self.run_backends({"gemini-4-helium": [(110, self.ok())]}, b)
        self.assertEqual(engine, "gemini-4-helium (API)")
        self.assertGreaterEqual(fake.requests[0][1], 110 + 30)  # head room over a default-thinking call
        self.assertLessEqual(fake.requests[0][1], gem.GENERATE_TIMEOUT)
        self.assertAlmostEqual(b.elapsed(), 110)

    def test_tuned_400_falls_back_to_the_legacy_body_with_the_long_slice(self):
        b = self.budget()
        (engine, parsed), fake = self.run_backends({"gemini-4-helium": [(1, 400), (110, self.ok())]}, b)
        self.assertEqual(engine, "gemini-4-helium (API)")
        self.assertEqual(fake.requests[0][1], gem.TUNED_GENERATE_TIMEOUT)
        self.assertGreaterEqual(fake.requests[1][1], 110 + 30)
        self.assertEqual(gem.CALL_LOG[-1]["thinking_level"], None)

    def test_replay_of_run_52228668333_is_bounded_and_reaches_flash(self):
        b = self.budget()
        script = {
            "gemini-4-helium": [(20, 503), (25, 503), (150, "timeout")],
            "gemini-helium": [(57, 503), (72, 503), (104, 503)],
            "gemini-4-neon": [(1, 429)], "gemini-4-carbon": [(1, 429)],
            "gemini-4-hydrogen": [(150, "timeout")] * 3,
            "gemini-pro-latest": [(1, 429)], "gemini-3.1-pro-preview": [(1, 429)],
            "gemini-3.8-flash": [(40, self.ok())],
        }
        (engine, parsed), fake = self.run_backends(script, b)
        self.assertEqual(engine, "gemini-3.8-flash (API)")
        self.assertTrue(parsed["top_actions"])
        models = [m for m, _t in fake.requests]
        self.assertEqual(models.count("gemini-4-helium"), 2)  # one 5xx retry, never a third attempt
        self.assertEqual(models.count("gemini-helium"), 1)  # no budget left for its retry above the flash reserve
        self.assertNotIn("gemini-4-hydrogen", models)  # skipped: slice below MIN_MODEL_ATTEMPT_S
        self.assertEqual(self.clk.sleeps, [5])
        self.assertLessEqual(b.elapsed(), 240)
        for _m, timeout in fake.requests:
            self.assertLessEqual(timeout, gem.GENERATE_TIMEOUT)

    def test_everything_hangs_worst_case_within_budget(self):
        b = self.budget()
        script = {m: [(999, "timeout")] * 3 for m in self.CANDIDATES}
        with mock.patch.object(gem, "run_cli", side_effect=AssertionError("CLI must not run without budget")):
            (engine, parsed), fake = self.run_backends(script, b, cli="/usr/bin/agy")
        self.assertEqual((engine, parsed), (None, None))
        # no retry of a timeout; two strong models and two flash models each get a try
        self.assertEqual([m for m, _t in fake.requests],
                         ["gemini-4-helium", "gemini-helium", "gemini-3.8-flash", "gemini-3.7-flash"])
        self.assertEqual(fake.requests[0][1], gem.TUNED_GENERATE_TIMEOUT)
        self.assertLessEqual(b.elapsed(), b.total_s)
        self.assertGreaterEqual(fake.requests[3][1], gem.MIN_FLASH_ATTEMPT_S)  # the reserve really was kept

    def test_replay_of_run_52236561559_hung_helium_leaves_room_for_more_models(self):
        # Live: gemini-4-helium (thinking=low) hung for its whole 150s slice, every other strong model was skipped,
        # gemini-3.8-flash hung for the last 80s, 3.7/3.6-flash were never tried, the brief stayed cached at 230s.
        cands = self.CANDIDATES + ["gemini-3.6-flash"]
        hang = [(999, "timeout")]
        script = {m: list(hang) for m in cands}
        script["gemini-3.7-flash"] = [(20, self.ok())]
        b = self.budget()
        (engine, parsed), fake = self.run_backends(script, b, candidates=cands)
        self.assertEqual(engine, "gemini-3.7-flash (API)")
        self.assertTrue(parsed["top_actions"])
        self.assertEqual([m for m, _t in fake.requests],
                         ["gemini-4-helium", "gemini-helium", "gemini-3.8-flash", "gemini-3.7-flash"])
        timeouts = [t for _m, t in fake.requests]
        self.assertEqual(timeouts[:3], [gem.TUNED_GENERATE_TIMEOUT] * 3)  # one hang costs a short slice, not 150s
        self.assertGreaterEqual(timeouts[3], 40)  # second flash try still has 2x the 20s tuned success
        self.assertLessEqual(b.elapsed(), 230)

    def test_replay_of_run_52236561559_all_hanging_through_main_stays_cached_within_budget(self):
        hang = {m: [(999, "timeout")] * 3 for m in gem.STATIC_MODELS}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            prev = {**tsp._valid_analysis_json(), "status": "live", "generated_at_utc": "2026-12-27T05:00:00Z",
                    "generated_at_ct": "2026-12-26 23:00 CST"}
            (tmp / "gemini_analysis.json").write_text(json.dumps(prev), encoding="utf-8")
            t0 = self.clk.t
            with mock.patch.object(gem, "GEMINI_STEP_BUDGET_S", 230.0):
                out, fake = self.run_main(tmp, hang, return_transport=True)
            sc = json.loads((tmp / "scorecard.json").read_text(encoding="utf-8"))
        self.assertLessEqual(self.clk.t - t0, 230)
        self.assertEqual([m for m, _t in fake.requests],
                         ["gemini-4-helium", "gemini-helium", "gemini-3.8-flash", "gemini-3.7-flash"])
        self.assertEqual(out["status"], "cached")
        self.assertEqual(out["generated_at_utc"], "2026-12-27T05:00:00Z")
        self.assertNotIn("gemini_calls", out)
        self.assertEqual({c.get("created_at_utc") for c in sc.get("calls") or []}, {"2026-12-27T05:00:00Z"})

    def test_budget_defaults_stay_bounded(self):
        self.assertLessEqual(gem.GEMINI_STEP_BUDGET_S, 230)
        self.assertGreaterEqual(gem.FLASH_RESERVE_S, gem.TUNED_GENERATE_TIMEOUT + gem.MIN_FLASH_ATTEMPT_S)

    def test_quota_models_fail_over_immediately_and_are_not_retried_by_a_later_stage(self):
        b = self.budget()
        script = {"gemini-4-helium": [(1, 429)], "gemini-3.8-flash": [(30, self.ok()), (30, _gemini_payload(json.dumps(tsp._valid_analysis_json())))]}
        cands = ["gemini-4-helium", "gemini-3.8-flash"]
        (engine, _p), fake = self.run_backends(script, b, candidates=cands)
        self.assertEqual(engine, "gemini-3.8-flash (API)")
        self.assertEqual(self.clk.sleeps, [])
        self.assertIn("gemini-4-helium", b.failed_models)
        (engine2, _p), fake2 = self.run_backends({"gemini-3.8-flash": [(30, self.ok())]}, b, candidates=cands)  # e.g. pass 2
        self.assertEqual([m for m, _t in fake2.requests], ["gemini-3.8-flash"])

    def test_cli_fallback_timeout_is_clamped_to_the_budget(self):
        b = self.budget(100)
        self.clk.t += 40
        seen = []
        with mock.patch.object(gem, "find_bin", return_value="/bin/x"), \
                mock.patch.object(gem, "run_cli", side_effect=lambda cmd, timeout: seen.append(timeout) or "nope"):
            self.assertEqual(gem.run_with_backends("p", [], "", gem.validate_single, "t", budget=b), (None, None))
        self.assertEqual(seen, [60.0, 60.0])

    def test_http_request_total_bound_is_real(self):
        def trickle(req, timeout=None):
            time.sleep(2.0)  # e.g. a server that keeps sending bytes so no single read times out
            raise AssertionError("unreachable")

        req = urllib.request.Request("https://example.invalid/x")
        with mock.patch.object(gem, "JOIN_GRACE_S", 0.05), mock.patch("urllib.request.urlopen", side_effect=trickle):
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                gem.http_request(req, 0.2)
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_http_request_reraises_http_errors(self):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"{}"))

        with mock.patch("urllib.request.urlopen", side_effect=boom):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                gem.http_request(urllib.request.Request("https://example.invalid/x"), 5)
        self.assertEqual(cm.exception.code, 503)

    def run_main(self, tmp: Path, script: dict, return_transport: bool = False):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        (tmp / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
        fake = ScriptedTransport(self.clk, script)
        real_budget = gem.StepBudget
        with mock.patch.object(gem, "LATEST_PATH", tmp / "latest.json"), \
                mock.patch.object(gem, "OUT_PATH", tmp / "gemini_analysis.json"), \
                mock.patch.object(gem, "SCORECARD_PATH", tmp / "scorecard.json"), \
                mock.patch.object(gem, "StepBudget", side_effect=lambda total: real_budget(total, clock=self.clk, sleep=self.clk.sleep)), \
                mock.patch.object(gem, "list_gemini_models", side_effect=OSError("offline")), \
                mock.patch.object(gem, "find_bin", return_value=None), \
                mock.patch.object(gem, "http_request", side_effect=fake), \
                mock.patch.dict("os.environ", {"GEMINI_API_KEY": "fake-key", "GEMINI_MODEL": "", "GEMINI_TWO_PASS": ""}):
            self.assertEqual(gem.main(), 0)
        out = json.loads((tmp / "gemini_analysis.json").read_text(encoding="utf-8"))
        return (out, fake) if return_transport else out

    def test_main_all_fail_preserves_prior_brief_as_cached_without_recording_calls(self):
        hang = {m: [(999, "timeout")] * 3 for m in gem.STATIC_MODELS}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            prev = {**tsp._valid_analysis_json(), "status": "live", "generated_at_utc": "2026-12-26T05:00:00Z",
                    "generated_at_ct": "2026-12-25 23:00 CST"}
            (tmp / "gemini_analysis.json").write_text(json.dumps(prev), encoding="utf-8")
            t0 = self.clk.t
            out = self.run_main(tmp, hang)
            sc = json.loads((tmp / "scorecard.json").read_text(encoding="utf-8"))
        self.assertLessEqual(self.clk.t - t0, gem.GEMINI_STEP_BUDGET_S)
        self.assertEqual(out["status"], "cached")
        self.assertEqual(out["generated_at_utc"], "2026-12-26T05:00:00Z")  # old brief keeps its old timestamp
        self.assertNotIn("gemini_calls", out)
        # the only calls are the ones scorecard.initialize_if_missing seeded from the OLD brief; none recorded now
        self.assertEqual({c.get("created_at_utc") for c in sc.get("calls") or []}, {"2026-12-26T05:00:00Z"})

    def test_main_all_fail_without_prior_brief_is_rule_based(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_main(Path(tmp), {m: [(1, 429)] for m in gem.STATIC_MODELS})
        self.assertEqual((out["status"], out["engine"]), ("fallback", "rule-based"))
        self.assertEqual(self.clk.sleeps, [])  # quota errors never wait


# --------------------------------------------------------------------------- backtester


def _hist(dates: list[str], items: dict[int, list[list[int]]], runs=()) -> dict:
    return {"version": 4, "dates": dates, "updated_at_utc": dates[-1] + "T01:00:00Z",
            "items": {str(k): v for k, v in items.items()}, "runs": list(runs)}


def _run(ts: datetime, rows: dict[int, tuple[int, int, int, int]]) -> dict:
    return {"ts": iso(ts), "ct_hour": ts.astimezone(qe.CT).hour, "cols": bnet_ah._encode_run_rows(rows)}


DATES = [f"2026-12-{d:02d}" for d in range(20, 26)]  # 6 daily closes, index 0..5


class TestBacktestMath(unittest.TestCase):
    def test_net_roi_after_cut(self):
        self.assertAlmostEqual(backtest.net_roi_pct(100, 120), 14.0)
        self.assertAlmostEqual(backtest.net_roi_pct(100, 100), -5.0)

    def value_dip_hist(self) -> dict:
        flat = [[i, 1000, 1000, 100, 20] for i in range(3)]
        return _hist(DATES, {
            1: flat + [[3, 800, 1000, 100, 20], [4, 1000, 1050, 100, 20], [5, 1000, 1000, 100, 20]],  # hit next day
            2: flat + [[3, 700, 1000, 100, 20], [4, 500, 900, 100, 20], [5, 600, 900, 100, 20]],      # stop-loss
            3: flat + [[3, 1000, 1000, 100, 20], [4, 850, 1000, 100, 20], [5, 900, 1000, 100, 20]],   # window open
            4: flat + [[3, 850, 1000, 100, 20]],                                                      # never seen again
            5: [[i, 1000, 1000, 5, 2] for i in range(3)] + [[3, 500, 1000, 5, 2]],                     # illiquid
            6: flat + [[3, 980, 1000, 100, 20]],                                                      # 2% dip: no signal
        })

    def test_value_dip_outcomes(self):
        hist = self.value_dip_hist()
        sig = {s["item_id"]: s for s in backtest.replay_value_dip(backtest._daily_points(hist), len(DATES))}
        self.assertEqual(sorted(sig), [1, 2, 3, 4])
        self.assertEqual((sig[1]["status"], sig[1]["tier"], sig[1]["band"]), ("hit", "high", "20-35%"))
        self.assertAlmostEqual(sig[1]["roi"], (1000 * 0.95 - 800) / 800 * 100)
        self.assertEqual(sig[2]["status"], "miss")
        self.assertAlmostEqual(sig[2]["roi"], (500 * 0.95 - 700) / 700 * 100)  # stopped out at the observed floor
        self.assertEqual(sig[3]["status"], "pending")  # t=4, window to t=6 > last observed day 5
        self.assertEqual(sig[4]["status"], "unobserved")
        st = backtest.outcome_stats(list(sig.values()))
        self.assertEqual((st["n_signals"], st["resolved"], st["hits"], st["misses"], st["pending"], st["unobserved"]), (4, 2, 1, 1, 1, 1))
        self.assertEqual(st["hit_rate_pct"], 50.0)
        self.assertEqual(st["median_net_roi_pct"], round(((150 / 800) + ((475 - 700) / 700)) / 2 * 100, 1))
        self.assertTrue(st["low_sample"])
        self.assertEqual(st["median_touch_rate_pct"], 50.0)  # item 1's later median reached 1000; item 2's never did

    def test_threshold_and_band_boundaries_are_exact(self):
        # float noise must not move a boundary: (1 - 900/1000) * 100 == 9.999999999999998
        self.assertEqual(backtest.pct_below(900, 1000), 10.0)
        self.assertEqual(backtest._dip_band(backtest.pct_below(800, 1000)), "20-35%")
        self.assertEqual(backtest._dip_band(backtest.pct_below(650, 1000)), "35%+")
        flat = [[i, 1000, 1000, 100, 20] for i in range(3)]
        hist = _hist(DATES, {1: flat + [[3, 900, 1000, 100, 20], [4, 1000, 1000, 100, 20]],   # exactly 10%: a signal
                             2: flat + [[3, 650, 1000, 100, 20], [4, 1000, 1000, 100, 20]]})  # exactly 35%: outlier tier
        sig = {s["item_id"]: s for s in backtest.replay_value_dip(backtest._daily_points(hist), len(DATES))}
        self.assertEqual((sig[1]["band"], sig[1]["tier"]), ("10-20%", "high"))
        self.assertEqual((sig[2]["band"], sig[2]["tier"]), ("35%+", "medium"))

    def test_missing_day_keeps_windows_in_calendar_days(self):
        dates = ["2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-26"]  # 24th + 25th never scanned
        flat = [[i, 1000, 1000, 100, 20] for i in range(3)]
        hist = _hist(dates, {1: flat + [[3, 800, 1000, 100, 20], [4, 1000, 1000, 100, 20]]})
        self.assertEqual(backtest.day_span(dates), 7)
        sig = backtest.replay_value_dip(backtest._daily_points(hist), backtest.day_span(dates))
        # the 26th is 3 days after entry, outside the 2-day hold: not a hit; the window is over -> unobserved
        self.assertEqual([(s["t"], s["status"]) for s in sig], [(3, "unobserved")])

    def test_one_position_per_item_per_hold_window(self):
        rows = [[i, 1000, 1000, 100, 20] for i in range(3)] + [[3, 800, 1000, 100, 20], [4, 800, 1000, 100, 20], [5, 800, 1000, 100, 20]]
        sig = backtest.replay_value_dip(backtest._daily_points(_hist(DATES, {1: rows})), len(DATES))
        self.assertEqual([s["t"] for s in sig], [3])  # days 4-5 fall inside the open day-3 position

    def test_overnight_runs(self):
        d = lambda day, hr: datetime(2026, 12, day, hr, 0, tzinfo=qe.CT).astimezone(UTC)  # noqa: E731
        runs = [
            _run(d(21, 18), {1: (1000, 1100, 100, 20), 2: (1000, 1100, 100, 20)}),
            _run(d(22, 19), {1: (1000, 1100, 100, 20), 2: (1000, 1100, 100, 20)}),
            _run(d(22, 23), {1: (900, 1100, 100, 20), 2: (980, 1100, 100, 20)}),  # item 1 dips 10%, item 2 only 2%
            _run(d(23, 9), {1: (1000, 1100, 100, 20)}),                            # morning rebound
        ]
        hist = _hist(DATES, {}, runs)
        sig = backtest.replay_overnight(backtest._run_snapshots(hist))
        self.assertEqual([(s["item_id"], s["status"]) for s in sig], [(1, "hit")])
        self.assertAlmostEqual(sig[0]["roi"], (1000 * 0.95 - 900) / 900 * 100)
        # same entry without the morning run, newest run < 24h after entry -> pending
        sig2 = backtest.replay_overnight(backtest._run_snapshots(_hist(DATES, {}, runs[:3])))
        self.assertEqual([s["status"] for s in sig2], ["pending"])

    def test_scorecard_replay_groups_and_roi_filter(self):
        calls = [
            {"category": "flip", "confidence": "high", "status": "hit", "theoretical_net_roi_pct": 40.0, "created_at_utc": "2026-12-21T00:00:00Z"},
            {"category": "flip", "confidence": "high", "status": "miss", "theoretical_net_roi_pct": -20.0, "ever_hit_buy": True},
            {"category": "flip", "confidence": "medium", "status": "expired"},
            {"category": "timing", "confidence": "medium", "status": "open"},
            {"category": "cooldown", "confidence": "high", "status": "hit", "theoretical_net_roi_pct": 3354.5},  # outlier
        ]
        res = backtest.scorecard_replay({"calls": calls})
        by = {r["strategy"]: r for r in res["by_strategy"]}
        self.assertEqual((by["Flips"]["calls"], by["Flips"]["resolved"], by["Flips"]["hit_rate_pct"]), (3, 2, 50.0))
        self.assertEqual(by["Flips"]["median_net_roi_pct"], 10.0)
        self.assertEqual(by["Flips"]["fill_rate_pct"], round(2 / 3 * 100, 1))
        self.assertEqual((by["Overnight"]["open"], by["Overnight"]["hit_rate_pct"]), (1, None))
        self.assertEqual((by["Cooldowns"]["roi_n"], by["Cooldowns"]["roi_excluded"], by["Cooldowns"]["median_net_roi_pct"]), (0, 1, None))
        conf = {r["confidence"]: r for r in res["by_confidence"]}
        self.assertEqual((conf["high"]["calls"], conf["high"]["hits"]), (3, 2))
        self.assertEqual(res["totals"]["calls"], 5)
        self.assertEqual(res["window"]["first_call_utc"], "2026-12-21T00:00:00Z")
        self.assertEqual(verify.backtest_problems({"version": 1, "scorecard_replay": res}, 5), [])

    def test_deterministic_output_and_atomic_write(self):
        hist = self.value_dip_hist()
        sc = {"calls": [{"category": "flip", "confidence": "high", "status": "hit", "theoretical_net_roi_pct": 12.0}]}
        a = backtest.dumps(backtest.run(copy.deepcopy(hist), sc))
        b = backtest.dumps(backtest.run(copy.deepcopy(hist), sc))
        self.assertEqual(a, b)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backtest.json"
            self.assertTrue(backtest.write(backtest.run(hist, sc), path))
            self.assertFalse(backtest.write(backtest.run(hist, sc), path))  # unchanged inputs -> unchanged file
            self.assertEqual(path.read_text(encoding="utf-8"), a)
            self.assertFalse((Path(tmp) / "backtest.json.tmp").exists())

    def test_empty_inputs(self):
        res = backtest.run({}, {})
        self.assertEqual(res["scorecard_replay"]["totals"]["calls"], 0)
        self.assertTrue(all(r["all"]["n_signals"] == 0 for r in res["snapshot_replay"]["rules"]))
        self.assertEqual(verify.backtest_problems(json.loads(backtest.dumps(res)), 0), [])
        html = bd.render_backtest(res)
        self.assertIn("No recorded scorecard calls yet (n=0)", html)
        self.assertIn("no late-night (10 PM–2 AM CT) per-run snapshots recorded yet", html)


class TestBacktestOnRecordedData(unittest.TestCase):
    """The real repository data: replay must be consistent and the panel must show sample counts."""

    @classmethod
    def setUpClass(cls):
        cls.hist = bnet_ah.load_full_ah_history()
        cls.sc = json.loads((ROOT / "data" / "scorecard.json").read_text(encoding="utf-8"))
        cls.res = json.loads(backtest.dumps(backtest.run(cls.hist, cls.sc)))

    def test_consistent_and_complete(self):
        self.assertEqual(verify.backtest_problems(self.res, len(self.sc["calls"])), [])
        self.assertEqual(self.res["scorecard_replay"]["totals"]["calls"], len(self.sc["calls"]))
        w = self.res["snapshot_replay"]["window"]
        self.assertEqual((w["daily_first"], w["daily_last"]), (self.hist["dates"][0], self.hist["dates"][-1]))
        self.assertEqual(w["runs"], len(bnet_ah.get_runs(self.hist)))

    def test_verify_catches_impossible_values(self):
        bad = copy.deepcopy(self.res)
        bad["scorecard_replay"]["totals"]["hits"] += 1
        bad["snapshot_replay"]["rules"][0]["all"]["median_net_roi_pct"] = -140.0
        bad["snapshot_replay"]["rules"][0]["by_tier"][0]["hit_rate_pct"] = float("nan")
        probs = verify.backtest_problems(bad, len(self.sc["calls"]))
        self.assertTrue(any("hits" in p and "resolved" in p for p in probs), probs)
        self.assertTrue(any("-100%" in p for p in probs), probs)
        self.assertTrue(any("nan" in p for p in probs), probs)
        self.assertTrue(verify.backtest_problems(self.res, len(self.sc["calls"]) + 1))  # stale vs scorecard

    def test_panel_renders_counts(self):
        html = bd.render_backtest(self.res)
        self.assertIn("Backtest / signal reliability", html)
        self.assertIn('id="backtest"', html)
        self.assertIn("low sample", html)
        self.assertIn(f'{self.res["snapshot_replay"]["window"]["daily_closes"]} daily closes', html)
        self.assertIn("pending", html.lower())


if __name__ == "__main__":
    unittest.main()
