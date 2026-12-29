#!/usr/bin/env python3
"""Offline tests for the Wave 4 stale-section fix (no network; all HTTP mocked).

Covers: the once-per-UTC-day daily-history cache with today's point taken from the live Forever AH
market row, Battle.net-derived movers (baseline selection + Forever AH-equivalent filters), the pure
batch plan, a discrete-event simulation of the Forever AH batch at the measured ~7s/request on 3+1
workers (old plan skips work, new plan does not), and two consecutive end-to-end runs sharing one
data/ directory (second run: zero daily requests, no movers requests, nothing stale).

Run:  python3 scripts/test_stale_sections.py
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import bnet_ah  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import test_speed_pipeline as tsp  # noqa: E402

NOW = datetime(2026, 12, 28, 1, 30, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- daily cache


class TestDailyCache(unittest.TestCase):
    def test_refresh_plan_uncached_always_stale_capped_oldest_first(self):
        cache = {"items": {
            "1": {"fetched_at": iso(NOW - timedelta(hours=1)), "points": [{}]},   # fetched today -> fresh
            "2": {"fetched_at": iso(NOW - timedelta(days=1, hours=5)), "points": [{}]},
            "3": {"fetched_at": iso(NOW - timedelta(days=2)), "points": [{}]},
            "4": {"fetched_at": iso(NOW - timedelta(hours=3)), "points": [{}]},   # 22:30 UTC yesterday -> due
            "5": {"fetched_at": iso(NOW - timedelta(days=3)), "points": []},      # empty entry counts as uncached
        }}
        ids = [1, 2, 3, 4, 5, 6]
        self.assertEqual(fad.daily_refresh_plan(cache, ids, NOW, cap=2), [5, 6, 3, 2])
        self.assertEqual(fad.daily_refresh_plan(cache, ids, NOW, cap=8), [5, 6, 3, 2, 4])
        self.assertEqual(fad.daily_refresh_plan({"items": {}}, [7, 8], NOW, cap=0), [7, 8])  # nothing to fall back to

    def test_merge_keeps_completed_days_and_uses_live_row_for_today(self):
        cached = [{"ts": f"2026-12-{d:02d}T00:00:00Z", "p10_unit": 100 + d, "min_unit": 90, "median_unit": 120}
                  for d in range(20, 29)]
        live = {"ts": "2026-12-28T01:10:00Z", "min_unit": 150, "p10_unit": 155, "median_unit": 160, "mean_unit": 161,
                "quantity": 42, "listings": 7, "name": "ignored"}
        pts = fad.merge_daily_points(cached, None, live, NOW)
        self.assertEqual(len(pts), 9)
        self.assertEqual(pts[-1], {"ts": "2026-12-28T01:10:00Z", "min_unit": 150, "p10_unit": 155, "median_unit": 160,
                                   "mean_unit": 161, "quantity": 42, "listings": 7})
        self.assertEqual(pts[-2]["p10_unit"], 127)  # completed day untouched
        fresh = [{"ts": "2026-12-27T00:00:00Z", "p10_unit": 999}]
        self.assertEqual([p["p10_unit"] for p in fad.merge_daily_points(cached, fresh, None, NOW)], [999])
        old = [{"ts": "2026-10-01T00:00:00Z", "p10_unit": 1}]
        self.assertEqual(fad.merge_daily_points(old, None, None, NOW), [])  # pruned past 31 days

    def test_bnet_daily_points_are_observed_rollups(self):
        agg = {13512: {"min_buyout": 200000, "median": 205000, "total_qty": 300, "auction_count": 60}}
        hist = bnet_ah.update_full_ah_history({}, agg, snapshot_date="2026-12-27")
        pts = fad.bnet_daily_points(hist, 13512)
        self.assertEqual(pts, [{"date": "2026-12-27", "min_unit": 200000, "p10_unit": None, "median_unit": 205000,
                                "mean_unit": None, "quantity": 300, "listings": 60, "price": 205000}])
        self.assertEqual(fad.bnet_daily_raw(hist, 13512)[0]["ts"], "2026-12-27T00:00:00Z")
        self.assertEqual(fad.bnet_daily_points(hist, 1), [])


# --------------------------------------------------------------------------- Battle.net movers


def history_with(days: dict[str, dict[int, int]], runs: list[tuple[datetime, dict[int, int]]] = ()) -> dict:
    hist: dict = {}
    for day in sorted(days):
        agg = {i: {"min_buyout": m - 10, "median": m, "total_qty": 100, "auction_count": 20} for i, m in days[day].items()}
        hist = bnet_ah.update_full_ah_history(hist, agg, snapshot_date=day)
    hist.setdefault("runs", [])
    for ts, meds in runs:
        agg = {i: {"min_buyout": m - 10, "median": m, "total_qty": 100, "auction_count": 20} for i, m in meds.items()}
        hist["runs"].append(bnet_ah.build_run_snapshot(agg, ts, focus_ids=meds))
    return hist


class TestBnetMovers(unittest.TestCase):
    def test_baselines_prefer_24h_run_then_previous_day_rollup(self):
        days = {f"2026-12-{d}": {1: 1000} for d in range(20, 29)}
        hist = history_with(days, [(NOW - timedelta(hours=23), {1: 1000}), (NOW - timedelta(hours=2), {1: 1000})])
        b = fad.bnet_mover_baselines(hist, NOW)
        self.assertEqual(b["h24"]["kind"], "run")
        self.assertEqual(b["h24"]["ts"], iso(NOW - timedelta(hours=23)))
        self.assertEqual((b["d7"]["date"], b["d7"]["days_back"]), ("2026-12-21", 7))
        # no run in 16-32h: previous UTC day's rollup, unless its last scan is known to be too recent
        b = fad.bnet_mover_baselines(history_with(days), NOW)
        self.assertEqual((b["h24"]["kind"], b["h24"]["date"]), ("rollup", "2026-12-27"))
        b = fad.bnet_mover_baselines(history_with(days, [(NOW - timedelta(hours=2), {1: 1})]), NOW)
        self.assertIsNone(b["h24"])  # 2026-12-27 23:30 scan is only 2h old
        # no rollup within 7 +/- 1.5 days
        b = fad.bnet_mover_baselines(history_with({"2026-12-27": {1: 1}}), NOW)
        self.assertIsNone(b["d7"])
        self.assertEqual(fad.bnet_mover_baselines({}, NOW), {"h24": None, "d7": None})

    def test_movers_apply_forever_ah_filters_to_observed_prices(self):
        hist = history_with({"2026-12-21": {1: 1000, 2: 1000, 3: 1000, 4: 400, 5: 1000}})
        agg = {1: {"median": 1500, "min_buyout": 1450, "total_qty": 50, "auction_count": 9},
               2: {"median": 800, "min_buyout": 790, "total_qty": 50, "auction_count": 9},
               3: {"median": 2000, "min_buyout": 1990, "total_qty": 50, "auction_count": 9},   # sold/day too low
               4: {"median": 900, "min_buyout": 890, "total_qty": 50, "auction_count": 9},     # prev median < 5s
               5: {"median": 1200, "min_buyout": 1190, "total_qty": 2, "auction_count": 1}}    # too few auctions
        base = fad.bnet_mover_baselines(hist, NOW)["d7"]
        m = fad.bnet_movers(agg, hist, base, 168, {1: 50.0, 2: 12.5, 3: 1.0, 4: 99.0, 5: 99.0},
                            {1: "Riser", 2: "Faller", 3: "Thin", 4: "Cheap", 5: "Rare"})
        self.assertEqual([r["name"] for r in m["risers"]], ["Riser"])
        self.assertEqual([r["name"] for r in m["fallers"]], ["Faller"])
        r = m["risers"][0]
        self.assertEqual((r["median_unit"], r["prev_median_unit"], r["median_change_pct"], r["sold_per_day"]), (1500, 1000, 50.0, 50.0))
        self.assertEqual((m["window_hours"], m["source"]), (168, "bnet_full_ah"))
        self.assertIn("2026-12-21", m["baseline"])


# --------------------------------------------------------------------------- batch plan + simulation


def simulate(specs, latency: float, workers: int = 3, slow_workers: int = 1, deadlines=None, stagger: float = 0.5):
    """Discrete-event model of PriorityRunner: strict (tier, seq) order, slow lane on its own worker(s)
    that help the main lane once empty, start-by deadlines per tier, global stagger between starts."""
    deadlines = deadlines if deadlines is not None else fad.FAH_DEADLINES_S["bnet"]
    pending = sorted(((t, i, k, lane) for i, (k, t, lane) in enumerate(specs)), key=lambda x: (x[0], x[1]))
    free = [(0.0, "main")] * workers + [(0.0, "slow")] * slow_workers
    started, skipped, last_start = [], [], -stagger
    while pending:
        free.sort()
        t_free, home = free.pop(0)
        lanes = ("slow", "main") if home == "slow" else ("main",)
        task = next((p for lane in lanes for p in pending if p[3] == lane), None)
        if task is None:
            free.append((float("inf"), home))
            if all(f[0] == float("inf") for f in free):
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
        started.append(task[2])
        free.append((start + latency, home))
    return started, skipped


def typical(**over):
    kw = dict(bnet_ok=True, n_market_chunks=3, hourly_screen_ids=list(range(100, 122)),  # 16 + 6 mid-batch
              daily_ids=[], hourly_core_ids=list(range(200, 208)), mover_windows=[])
    kw.update(over)
    return fad.plan_fah_batch(**kw)


class TestBatchPlan(unittest.TestCase):
    def test_plan_order_and_contents(self):
        specs = typical(daily_ids=[1, 2], mover_windows=[24])
        keys = [k for k, _t, _l in specs]
        self.assertEqual(keys[0], "market:tracked")
        self.assertEqual([t for _k, t, _l in specs], sorted(t for _k, t, _l in specs))
        self.assertIn("daily:1", keys)
        self.assertIn("movers:h24", keys)
        self.assertNotIn("movers:d7", keys)
        self.assertEqual(sum(k.startswith("crafting:") for k in keys), 7)
        self.assertFalse(any(k.startswith("bulk:") for k in keys))
        self.assertEqual({lane for k, _t, lane in specs if k in ("deals", "movers:h24")}, {"slow"})
        self.assertEqual(sum(k.startswith("bulk:") for k, _t, _l in typical(bnet_ok=False)), len(fad.BULK_MARKET_QUERIES))

    def test_old_plan_skips_at_7s_new_plan_fits(self):
        old = typical(daily_ids=list(range(16)), mover_windows=[24, 168])  # pre-Wave-4: every run
        _s, skipped_old = simulate(old, latency=7.0)
        self.assertGreaterEqual(len(skipped_old), 8, skipped_old)
        self.assertTrue(any(k.startswith(("crafting:", "hourly:2", "daily:")) for k in skipped_old))
        for latency in (5.0, 6.0, 7.0):
            started, skipped = simulate(typical(), latency=latency)  # steady state: daily cached, bnet movers
            self.assertEqual(skipped, [], f"latency {latency}s")
            self.assertEqual(sum(k.startswith("crafting:") for k in started), 7)

    def test_first_run_of_utc_day_keeps_crafting_and_screen_hourlies(self):
        specs = typical(daily_ids=list(range(fad.DAILY_REFRESH_PER_RUN)))
        started, skipped = simulate(specs, latency=7.0)
        self.assertFalse([k for k in skipped if k.startswith(("crafting:", "daily:", "market:"))], skipped)
        # only tracked-item hourlies may miss the cut (their cycle metrics then use the fresh daily series)
        self.assertTrue(all(k.startswith("hourly:2") for k in skipped), skipped)
        self.assertLessEqual(len(skipped), 4)


# --------------------------------------------------------------------------- end to end (two runs, one data/ dir)


class TestTwoRunsShareCache(unittest.TestCase):
    def _run(self, tmp: Path, hist: dict, now: datetime):
        # the fixture's market row (today's live point) and daily points follow this run's clock, not a fixed date:
        # with a fixed 2026-12-27 row, a real clock from 2026-12-29 UTC on put a cached completed day after it
        router = tsp.FakeForeverAH({7777: "Test Herb"}, now=now)
        bnet_payload = {
            "region": "us", "namespace": "dynamic-forever-us", "ruleset_id": 2, "ruleset_name": "Normal",
            "ruleset_mode": "discovered", "house_id": 111, "house_name": "US 111", "house_index_mode": "discovered",
            "regular_auctions": [], "commodity_auctions": tsp._herb_commodities(7777), "fetch_duration_s": 1.6,
        }
        saved: list[dict] = []

        class FixedDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)

        with mock.patch.object(fad, "DATA_DIR", tmp), \
                mock.patch.object(fad, "OUT_PATH", tmp / "latest.json"), \
                mock.patch.object(fad, "CACHE_PATH", tmp / "ids.json"), \
                mock.patch.object(fad.GATE, "min_interval", 0.0), \
                mock.patch.object(fad, "datetime", FixedDT), \
                mock.patch("urllib.request.urlopen", side_effect=router), \
                mock.patch.object(bnet_ah, "fetch_full_ah", mock.Mock(return_value=dict(bnet_payload))), \
                mock.patch.object(bnet_ah, "load_full_ah_history", return_value=json.loads(json.dumps(hist))), \
                mock.patch.object(bnet_ah, "save_full_ah_history", side_effect=lambda h, path=None: saved.append(h) or 0), \
                mock.patch.object(bnet_ah, "load_item_catalog", return_value={"7777": {"name": "Test Herb", "category": "herbs"}}), \
                mock.patch.object(bnet_ah, "save_item_catalog", return_value=None), \
                mock.patch.object(bnet_ah, "enrich_item_catalog", return_value=0), \
                mock.patch.object(fad, "log"), \
                mock.patch.dict("os.environ", {"BNET_CLIENT_ID": "id", "BNET_CLIENT_SECRET": "secret"}), \
                contextlib.ExitStack():
            self.assertEqual(fad.main(), 0)
        return json.loads((tmp / "latest.json").read_text(encoding="utf-8")), router, saved[-1]

    def test_second_run_uses_cache_and_bnet_movers(self):
        self._two_runs(datetime.now(timezone.utc).replace(hour=1, minute=0, second=0, microsecond=0))

    def test_two_runs_do_not_depend_on_the_calendar_date(self):
        # pinned run clocks before, on and well after the fixture's old fixed 2026-12-27 snapshot
        for now1 in (datetime(2026, 12, 27, 1, tzinfo=timezone.utc), datetime(2026, 12, 29, 1, tzinfo=timezone.utc),
                     datetime(2027, 3, 1, 1, tzinfo=timezone.utc)):
            with self.subTest(now1=now1.date()):
                self._two_runs(now1)

    def _two_runs(self, now1: datetime):
        now2 = now1 + timedelta(minutes=40)
        days = {(now1 - timedelta(days=d)).strftime("%Y-%m-%d"): {7777: 1200} for d in range(7, 0, -1)}
        hist = history_with(days)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # Test Herb is a tracked extra here, so this run's Forever AH market row carries its sold/day
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 7777, "Demonsage": 1002, "Death Lotus": 1003}))
            out1, r1, hist1 = self._run(tmp, hist, now1)
            self.assertEqual(sum("resolution=day" in u for u in r1.urls), 16)  # cold cache: everything fetched once
            self.assertTrue((tmp / fad.DAILY_CACHE_NAME).exists())
            out2, r2, _ = self._run(tmp, hist1, now2)
        self.assertEqual(sum("resolution=day" in u for u in r2.urls), 0, "completed days come from the cache")
        self.assertFalse(any("/movers" in u for u in r1.urls + r2.urls), "Battle.net baseline covers both windows")
        self.assertEqual(out2["stale_sections"], [])
        h = out2["history"]["flask_supreme_power"]
        self.assertEqual(h["source"], "forever_ah_daily_cached+live_today")
        live = next(t for t in out2["tracked_items"] if t["item_id"] == 13512)
        self.assertEqual(h["points"][-1]["price"], live["price"])  # today's point = this run's market row
        self.assertEqual(h["points"][-1]["date"], live["ts"][:10])
        self.assertEqual(out2["cycle_metrics"]["13512"]["resolution"], "hour")
        mv = out2["movers"]["d7"]
        self.assertEqual(mv["source"], "bnet_full_ah")
        self.assertEqual([r["item_id"] for r in mv["risers"]], [7777])
        r = mv["risers"][0]
        agg = bnet_ah.aggregate_auctions([], tsp._herb_commodities(7777))[7777]
        self.assertEqual((r["median_unit"], r["prev_median_unit"]), (int(agg["median"]), 1200))  # observed both ends
        self.assertEqual(r["sold_per_day"], 500.0)  # Forever AH sold/day of this run
        self.assertEqual(out2["market_scan_stats"]["section_sources"]["movers.d7"], "bnet_full_ah")
        self.assertEqual(out2["market_scan_stats"]["daily_history_refreshes"], 0)


if __name__ == "__main__":
    unittest.main()
