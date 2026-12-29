#!/usr/bin/env python3
"""Full Forever AH price history: store / merge (fah_history.py), incremental top-up planning and the fetch
integration, trend math (fah_trends.py), the structural_downtrend trap reason, the quant / Gemini / build / verify
wiring, the lazy drawer chart (hist_chart.js) and the Ask AI context (ask_ai.js). No network: Forever AH is a fake
router, the JS runs in node (skipped without node).

    python3 -m unittest discover -s scripts -p 'test_fah_history.py'
"""

from __future__ import annotations

import gzip
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_with_gemini as gem  # noqa: E402
import build_dashboard as bd  # noqa: E402
import fah_history as fh  # noqa: E402
import fah_trends as ft  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import trap_filters as tf  # noqa: E402
import verify  # noqa: E402

NODE = shutil.which("node")
NOW = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)
START = date(2026, 11, 13)


def day(i: int) -> str:
    return (START + timedelta(days=i)).isoformat()


def rows_of(prices, q=None, first: int = 0) -> list[tuple[str, list]]:
    """fah_history.series()-shaped rows from a list of daily p10 prices (None = no point that day)."""
    out = []
    for i, p in enumerate(prices):
        if p is None:
            continue
        qty = q[i] if q else 100
        out.append((day(first + i), [int(p * 0.97), int(p * 1.05), int(p), qty, 10]))
    return out


def api_points(prices, first: int = 0) -> list[dict]:
    return [{"ts": day(first + i) + "T00:00:00Z", "min_unit": int(p * 0.97), "median_unit": int(p * 1.05),
             "p10_unit": int(p), "mean_unit": int(p * 1.06), "quantity": 100 + i, "listings": 10}
            for i, p in enumerate(prices) if p is not None]


def run_js(script: str, src: Path, checks: str) -> dict:
    prog = (f"const M = require({json.dumps(str(src))});\nconst OUT = {{}};\n(async () => {{\n{script}\n{checks}\n}})()"
            ".then(() => console.log(JSON.stringify(OUT)), e => { console.error(e && e.stack || e); process.exit(1); });\n")
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "t.js"
        f.write_text(prog, encoding="utf-8")
        r = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr[-3000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------------------- trend math


class TestTrendMath(unittest.TestCase):
    def test_uptrend(self):
        s = ft.item_trend(rows_of([1000 * 1.01 ** i for i in range(40)]))
        self.assertEqual((s["days"], s["thin"], s["flag"], s["trend"]), (40, False, None, "up"))
        self.assertAlmostEqual(s["s30"], 1.0, delta=0.05)
        self.assertGreater(s["c30"], 30)
        self.assertGreater(s["call"], 40)
        self.assertGreater(s["pctl"], 90)  # the newest price is the highest of the range
        self.assertFalse(s["cheap"])

    def test_structural_downtrend(self):
        s = ft.item_trend(rows_of([10000 * 0.98 ** i for i in range(40)]))
        self.assertEqual(s["flag"], "structural_downtrend")
        self.assertLess(s["c30"], ft.STRUCT_C30)
        self.assertLess(s["call"], ft.STRUCT_CALL)
        self.assertLess(s["s30"], 0)
        self.assertFalse(s["cheap"], "a falling item is never 'cheap vs range'")
        self.assertIn("STRUCTURAL DOWNTREND", s["label"])
        sev, detail = tf.long_trend_flag(s)
        self.assertEqual(sev, "block")
        self.assertIn("not a dip", detail)

    def test_mild_downtrend_warns_and_needs_enough_days(self):
        s = ft.item_trend(rows_of([10000 * 0.993 ** i for i in range(35)]))
        self.assertEqual(s["flag"], "downtrend")
        self.assertEqual(tf.long_trend_flag(s)[0], "warn")
        # the same -45% slide over only 20 days: not enough days for the structural rule
        short = ft.item_trend(rows_of([10000 * 0.97 ** i for i in range(20)]))
        self.assertNotEqual(short["flag"], "structural_downtrend")
        self.assertIsNone(short["c30"])

    def test_crash_with_date_and_recovery(self):
        prices = [5000] * 25 + [2600, 2500, 2550, 2500, 2520]
        s = ft.item_trend(rows_of(prices))
        self.assertEqual(s["crash"]["d"], day(25))
        self.assertLess(s["crash"]["pct"], ft.CRASH_PCT)
        self.assertFalse(s["crash"]["rec"])
        rec = ft.item_trend(rows_of(prices + [4800, 4900, 4950]))
        self.assertTrue(rec["crash"]["rec"])

    def test_regime_shift(self):
        s = ft.item_trend(rows_of([1000 + (i % 3) for i in range(15)] + [1500 + (i % 3) for i in range(15)]))
        self.assertEqual(s["shift"]["d"], day(15))
        self.assertAlmostEqual(s["shift"]["pct"], 50.0, delta=1.0)
        self.assertEqual((s["shift"]["before"], s["shift"]["after"]), (1001, 1501))
        self.assertIn("pctl_regime", s)
        self.assertIsNone(ft.item_trend(rows_of([1000 + (i % 5) * 10 for i in range(30)]))["shift"])

    def test_flat(self):
        s = ft.item_trend(rows_of([990 if i % 2 else 1010 for i in range(30)]))
        self.assertEqual((s["flag"], s["trend"], s["crash"], s["shift"]), (None, "flat", None, None))
        self.assertLess(abs(s["c30"]), 3)
        self.assertEqual((s["min"], s["med"], s["max"]), (990, 1000, 1010))
        self.assertIsNotNone(s["vol"])
        self.assertEqual(len(s["band"]), 2)

    def test_short_history_is_labelled_thin(self):
        s = ft.item_trend(rows_of([1000, 1010, 990, 1005, 1000, 995]))
        self.assertTrue(s["thin"])
        self.assertEqual(s["trend"], "thin")
        self.assertIsNone(s["c7"])
        self.assertIsNone(s["c30"])
        self.assertIsNone(s["flag"])
        self.assertFalse(s["cheap"])
        self.assertIsNone(s["wd"])
        self.assertIn("insufficient", s["wd_note"])
        self.assertIn("(thin)", s["label"])
        self.assertEqual(ft.rank_factor(s), 1.0)

    def test_weekday_pattern_only_when_supported(self):
        # 6 weeks with every Wednesday 10% cheaper
        prices = [900 if (START + timedelta(days=i)).weekday() == 2 else 1000 for i in range(42)]
        s = ft.item_trend(rows_of(prices))
        self.assertEqual(s["wd"]["cheap"], "Wed")
        self.assertGreaterEqual(s["wd"]["spread"], ft.WD_MIN_SPREAD)
        self.assertEqual(s["wd"]["weeks"], 6)
        noisy = ft.item_trend(rows_of([1000 + (i % 2) for i in range(42)]))
        self.assertIsNone(noisy["wd"])
        self.assertIn("no reliable weekday pattern", noisy["wd_note"])

    def test_range_percentile_and_supply(self):
        prices = [1000] * 10 + [2000] * 10 + [1200] * 10
        qty = [100] * 23 + [200] * 7
        s = ft.item_trend(rows_of(prices, qty))
        self.assertEqual((s["min"], s["max"], s["now"]), (1000, 2000, 1200))
        self.assertAlmostEqual(s["pos"], 20.0)
        self.assertAlmostEqual(s["vs_max"], -40.0)
        self.assertAlmostEqual(s["pctl"], (10 + 0.5 * 10) / 30 * 100, places=0)
        self.assertAlmostEqual(s["q7"], 100.0)

    def test_guards_zero_none_and_empty(self):
        self.assertIsNone(ft.item_trend([]))
        self.assertIsNone(ft.item_trend([(day(0), [None, None, None, None, None]), (day(1), [0, 0, 0, 5, 1])]))
        s = ft.item_trend([(day(0), [100, 120, None, None, None]), (day(1), [0, 130, 0, 5, 1])])
        self.assertEqual(s["days"], 2)  # p10 missing -> min; min and p10 zero -> median
        self.assertEqual(s["now"], 130)
        self.assertIsNone(s["q7"])

    def test_cheap_uses_post_shift_range(self):
        # an old high range then a new, lower level: now is low against launch but mid-range against the new level
        prices = [3000 + (i % 3) for i in range(20)] + [1000 + (i % 7) * 10 for i in range(20)] + [1030]
        s = ft.item_trend(rows_of(prices))
        self.assertIsNotNone(s["shift"])
        self.assertLess(s["pctl"], 35)
        self.assertGreater(s["pctl_regime"], 35)
        self.assertFalse(s["cheap"])

    def test_compute_trends_and_file(self):
        h = fh.empty()
        fh.merge_fetch(h, 1, api_points([1000] * 20), NOW, full=True)
        fh.merge_fetch(h, 2, [], NOW, full=True)  # no Forever AH data: no stats
        tr = ft.compute_trends(h)
        self.assertEqual(list(tr), ["1"])
        body = json.loads(ft.trends_file(tr))
        self.assertEqual(body["src"], fh.HISTORY_NAME)
        self.assertNotIn("label", body["items"]["1"])
        self.assertEqual(ft.load_trends(Path(tempfile.gettempdir()) / "no-such-dir"), {})


# --------------------------------------------------------------------------- store & merge


class TestStoreAndMerge(unittest.TestCase):
    def test_fresh_fetch_replaces_same_dates_and_keeps_older_days(self):
        h = fh.empty()
        self.assertEqual(fh.merge_fetch(h, 12359, api_points([1000, 1100, 1200]), NOW - timedelta(days=2), full=True), 3)
        fh.merge_fetch(h, 12359, api_points([1150, 1300], first=1), NOW)
        pts = dict(fh.series(h, 12359))
        self.assertEqual([pts[day(i)][2] for i in range(3)], [1000, 1150, 1300])
        e = h["items"]["12359"]
        self.assertEqual((e["d0"], e["at"], e["full"]), (0, fh.iso(NOW), 1))
        self.assertEqual(len({len(e[f]) for f in fh.FIELDS}), 1)

    def test_gaps_are_null_and_start_rebases(self):
        h = fh.empty()
        fh.merge_fetch(h, 1, api_points([1000, None, 1200], first=2), NOW, full=True)
        self.assertEqual(h["items"]["1"]["p10"], [1000, None, 1200])
        self.assertEqual(h["items"]["1"]["d0"], 2)
        fh.merge_fetch(h, 2, [{"ts": "2026-11-10T00:00:00Z", "p10_unit": 50, "min_unit": 49, "median_unit": 51}], NOW, full=True)
        self.assertEqual(h["start"], "2026-11-10")
        self.assertEqual(h["items"]["1"]["d0"], 5)
        self.assertEqual(dict(fh.series(h, 1))[day(2)][2], 1000)  # same calendar day after the rebase

    def test_live_row_only_replaces_today(self):
        h = fh.empty()
        fh.merge_fetch(h, 5, api_points([1000, 1000]), NOW - timedelta(days=1), full=True)
        today = NOW.strftime("%Y-%m-%d")
        rows = [{"item_id": 5, "ts": NOW.strftime("%Y-%m-%dT00:40:00Z"), "min_unit": 880, "p10_unit": 900, "median_unit": 950,
                 "quantity": 40, "listings": 4},
                {"item_id": 5, "ts": day(1) + "T10:00:00Z", "p10_unit": 1, "min_unit": 1, "median_unit": 1},  # a completed day
                {"item_id": 6, "ts": NOW.strftime("%Y-%m-%dT00:40:00Z"), "p10_unit": None, "min_unit": None, "median_unit": None},
                {"item_id": 7, "ts": NOW.strftime("%Y-%m-%dT00:40:00Z"), "p10_unit": 70, "min_unit": 69, "median_unit": 71}]
        self.assertEqual(fh.merge_live_rows(h, rows, NOW, ids={5}), 1)
        pts = dict(fh.series(h, 5))
        self.assertEqual(pts[today], [880, 950, 900, 40, 4])
        self.assertEqual(pts[day(1)][2], 1000, "a market row never overwrites a completed day")
        self.assertNotIn("7", h["items"], "ids restricts the merge")
        self.assertEqual(fh.merge_live_rows(h, rows, NOW), 1)  # item 7 is new: created without a backfill
        self.assertNotIn("full", h["items"]["7"])
        self.assertEqual(fh.merge_live_rows(h, rows, NOW), 0, "unchanged rows are not counted twice")

    def test_daily_cache_merges_completed_days_when_newer(self):
        h = fh.empty()
        fh.merge_fetch(h, 9, api_points([1000, 1000, 1000]), datetime(2026, 11, 16, 3, tzinfo=timezone.utc), full=True)
        cache = {"items": {"9": {"fetched_at": "2026-11-17T05:00:00Z", "points": api_points([1000, 1111, 1222, 1333, 1444])}}}
        n = fh.merge_daily_cache(h, cache)
        pts = dict(fh.series(h, 9))
        self.assertEqual(n, 3)  # 11-14, 11-15, 11-16 changed; 11-17 is the cache's own (partial) fetch day
        self.assertEqual([pts[day(i)][2] for i in range(4)], [1000, 1111, 1222, 1333])
        self.assertNotIn(day(4), pts)
        old = {"items": {"9": {"fetched_at": "2026-11-15T00:00:00Z", "points": api_points([5, 5, 5])}}}
        fh.merge_daily_cache(h, old)
        self.assertEqual(dict(fh.series(h, 9))[day(0)][2], 1000, "a cache older than the last history request is ignored")

    def test_save_load_roundtrip_atomic_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / fh.HISTORY_NAME
            self.assertIsNone(fh.load(p))
            h = fh.empty()
            fh.merge_fetch(h, 1, api_points([1000, 1001]), NOW, full=True)
            n1 = fh.save(p, h)
            b1 = p.read_bytes()
            fh.save(p, fh.load(p))
            self.assertEqual(p.read_bytes(), b1, "unchanged history -> byte-identical file")
            self.assertEqual(n1, len(b1))
            self.assertEqual(fh.load(p), fh.normalize(h))
            self.assertEqual(sorted(x.name for x in Path(tmp).iterdir()), [fh.HISTORY_NAME], "no temp file left behind")
            self.assertEqual(p.stat().st_mode & 0o777, 0o644)
            p.write_bytes(b"not gzip")
            self.assertEqual(fh.load(p), fh.empty())
            p.write_bytes(gzip.compress(json.dumps({"v": 1, "start": "2026-11-13", "items": {"3": {"d0": 0, "lo": [1], "med": [], "p10": [1], "q": [1], "n": [1]}}}).encode()))
            self.assertEqual(fh.load(p)["items"], {}, "misaligned entries are dropped")

    def test_items_that_disappear_keep_their_history(self):
        h = fh.empty()
        fh.merge_fetch(h, 1, api_points([1000] * 3), NOW - timedelta(days=2), full=True)
        fh.merge_fetch(h, 2, api_points([2000] * 3), NOW - timedelta(days=2), full=True)
        plan = fh.plan_topup(h, [2], [], NOW)
        self.assertEqual([p[0] for p in plan], [2], "an item outside the universe is not topped up")
        fh.merge_live_rows(h, [], NOW)
        self.assertEqual(len(fh.series(h, 1)), 3, "and keeps its stored days")


# --------------------------------------------------------------------------- rotation / budget planning


class TestTopupPlanning(unittest.TestCase):
    def hist(self) -> dict:
        h = fh.empty()
        for iid, hours in ((10, 40), (11, 70), (12, 30), (20, 50), (21, 90), (22, 0.5)):
            fh.merge_fetch(h, iid, api_points([1000]), NOW - timedelta(hours=hours), full=True)
        fh.merge_live_rows(h, [{"item_id": 13, "ts": fh.iso(NOW), "p10_unit": 5, "min_unit": 5, "median_unit": 5}], NOW)
        return h

    def test_order_priority_missing_then_stale_oldest_first_then_others(self):
        plan = fh.plan_topup(self.hist(), [10, 11, 12, 13, 14], [20, 21, 22, 23], NOW, cap=20)
        self.assertEqual([p[0] for p in plan], [13, 14, 11, 10, 12, 23, 21, 20])
        self.assertEqual([p[2] for p in plan], [True, True, False, False, False, True, False, False])
        self.assertNotIn(22, [p[0] for p in plan], "fetched today (after 00:00 UTC): not due")

    def test_cap_and_default_budget(self):
        h = self.hist()
        self.assertEqual(len(fh.plan_topup(h, list(range(100, 150)), [], NOW)), fh.TOPUP_MAX_REQUESTS)
        self.assertEqual([p[0] for p in fh.plan_topup(h, [10, 11], [10, 20], NOW, cap=3)], [11, 10, 20], "no duplicates")
        self.assertEqual(fh.plan_topup(h, [10], [], NOW, cap=0), [])
        self.assertLessEqual(fh.TOPUP_MAX_REQUESTS, 8)

    def test_request_ranges(self):
        self.assertEqual(fh.topup_from(None, NOW), NOW - timedelta(days=fh.BACKFILL_DAYS))
        e = {"full": 1, "at": "2026-12-28T14:10:00Z"}
        self.assertEqual(fh.topup_from(e, NOW), datetime(2026, 12, 26, tzinfo=timezone.utc))  # >= 3 days back
        e = {"full": 1, "at": "2026-12-10T14:10:00Z"}
        self.assertEqual(fh.topup_from(e, NOW), datetime(2026, 12, 9, tzinfo=timezone.utc))
        p = fh.fetch_params(datetime(2026, 12, 26, tzinfo=timezone.utc), NOW)
        self.assertEqual(p, {"resolution": "day", "from": "2026-12-26T00:00:00Z", "to": "2026-12-29T01:00:00Z"})

    def test_universe(self):
        latest = {
            "tracked_items": [{"item_id": 1, "name": "Thorium Bar"}],
            "overnight_candidates": {"candidates": [{"item_id": 2, "item_name": "Crate"}]},
            "trap_shield": {"blocked": [{"item_id": 3, "name": "Bait"}, {"item_id": None, "name": "Named Pick"}]},
            "quant": {"items": {"4": {"name": "Named Pick"}, "5": {"name": "Other"}}},
        }
        analysis = {"top_actions": [{"item_name": "Named Pick"}], "flip_candidates": [{"item": "Unknown"}],
                    "overnight_buy_before_bed": [{"item_name": "Crate", "item_id": 2}]}
        drawer = {"items": {"6": [], "1": []}, "fd": {"7": []}}
        pri, oth = fh.universe(latest, analysis, drawer)
        self.assertEqual(pri, [1, 2, 3, 4])  # watchlist, overnight, trap audit (id, then "Named Pick" by name)
        self.assertEqual(sorted(oth), [5, 6, 7])
        self.assertEqual(fh.universe(None), ([], []))

    def test_batch_plan_puts_history_last_on_the_main_lane(self):
        kw = dict(bnet_ok=True, n_market_chunks=1, hourly_screen_ids=[1], daily_ids=[2], hourly_core_ids=[3], mover_windows=[])
        self.assertFalse(any(k.startswith("fahhist:") for k, _t, _l in fad.plan_fah_batch(**kw)))
        specs = fad.plan_fah_batch(**kw, fah_history_ids=[7, 8])
        hist = [(k, t, ln) for k, t, ln in specs if k.startswith("fahhist:")]
        self.assertEqual(hist, [("fahhist:7", fad.TIER_FAH_HISTORY, "main"), ("fahhist:8", fad.TIER_FAH_HISTORY, "main")])
        self.assertGreater(fad.TIER_FAH_HISTORY, max(t for k, t, ln in specs if ln == "main" and not k.startswith("fahhist:")))
        # start-by deadline + one slow request stays inside the batch's existing worst case (max deadline + timeout)
        self.assertLessEqual(fh.TOPUP_DEADLINE_S + fad.TIMEOUT_S, max(fad.FAH_DEADLINES_S["bnet"].values()) + fad.TIMEOUT_S)
        self.assertLessEqual(fh.TOPUP_MAX_REQUESTS * 9.5 / fad.FAH_WORKERS, 60, "<= ~1 min of extra worker time per run")


class TestFetchIntegration(unittest.TestCase):
    """Two fetch runs in one data/ dir with an (empty) history file: run 1 has no previous snapshot (no universe ->
    no requests, free merges only); run 2 tops up at most TOPUP_MAX_REQUESTS items with full-range requests."""

    def _runner(self):
        import test_stale_sections as tss
        return tss.TestTwoRunsShareCache()

    def test_no_history_file_means_no_requests_and_no_file(self):
        t = self._runner()
        with tempfile.TemporaryDirectory() as tmp:
            out, router, _ = t._run(Path(tmp), {}, NOW)
            self.assertFalse((Path(tmp) / fh.HISTORY_NAME).exists())
        self.assertEqual(out["market_scan_stats"]["fah_history"], {})
        full_from = (NOW - timedelta(days=fh.BACKFILL_DAYS)).strftime("from=%Y-%m-%d")
        self.assertFalse(any(full_from in u for u in router.urls), "no full-history requests")

    def test_two_runs_top_up_and_merge(self):
        t = self._runner()
        now2 = NOW + timedelta(minutes=40)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 7777, "Demonsage": 1002, "Death Lotus": 1003}))
            fh.save(tmp / fh.HISTORY_NAME, fh.empty())
            out1, r1, hist1 = t._run(tmp, {}, NOW)
            h1 = fh.load(tmp / fh.HISTORY_NAME)
            full_from = (NOW - timedelta(days=fh.BACKFILL_DAYS)).strftime("from=%Y-%m-%d")
            self.assertEqual(sum(full_from in u for u in r1.urls), 0, "no previous snapshot: nothing to top up yet")
            self.assertIn("12359", h1["items"])  # completed days from the daily cache + today's live point
            today = NOW.strftime("%Y-%m-%d")
            self.assertIn(today, dict(fh.series(h1, 13512)))
            out2, r2, _ = t._run(tmp, hist1, now2)
            h2 = fh.load(tmp / fh.HISTORY_NAME)
        tops = [u for u in r2.urls if "resolution=day" in u and (now2 - timedelta(days=fh.BACKFILL_DAYS)).strftime("from=%Y-%m-%d") in u]
        self.assertEqual(len(tops), fh.TOPUP_MAX_REQUESTS)
        st = out2["market_scan_stats"]["fah_history"]
        self.assertEqual((st["requests_planned"], st["fetched"]), (fh.TOPUP_MAX_REQUESTS, fh.TOPUP_MAX_REQUESTS))
        self.assertEqual(st["full"], fh.TOPUP_MAX_REQUESTS)
        fetched = [int(re.search(r"/items/(\d+)/history", u).group(1)) for u in tops]
        for iid in fetched:
            self.assertEqual(h2["items"][str(iid)].get("full"), 1)
            self.assertGreaterEqual(len(fh.series(h2, iid)), 30)
        self.assertEqual(out2["stale_sections"], [], "the top-up never costs a section")


# --------------------------------------------------------------------------- trap reason + recommendations


def latest_fixture() -> dict:
    cand = {"item_id": 101, "item_name": "Falling Ore", "category": "metals", "buy_max_copper": 900, "relist_target_copper": 1200,
            "suggested_qty": 10, "est_net_profit_g": 0.24, "max_budget_g": 0.9, "score": 80.0,
            "trap": {"v": "ok", "codes": [], "flags": [], "penalty": 0, "reason": "Trap-checked: no trap found"}}
    cheap = dict(cand, item_id=102, item_name="Cheap Herb", score=70.0, trap={"v": "ok", "codes": [], "flags": [], "penalty": 0})
    warn = dict(cand, item_id=103, item_name="Sliding Dust", score=75.0, trap={"v": "ok", "codes": [], "flags": [], "penalty": 0})
    rec = {"name": "Falling Ore", "strategy": "Flips", "obs": 20, "span_d": 14.0, "liq": {"score": 80}, "vol": {"pct": 5.0},
           "agree": [2, 4], "signals": {"value": True, "trend": False, "margin": True, "intraday": None, "reset": False},
           "targets": {"buy": 900, "sell": 1200}, "trap": {"v": "ok"}, "sizing": {"qty": 5}}
    return {
        "overnight_candidates": {"bankroll_g": 250, "candidates": [cand, warn, cheap], "stats": {}, "rejected": [], "trap_blocked": []},
        "deals": [{"item_id": 101, "name": "Falling Ore", "sellable_profit": 5000, "trap": {"v": "ok"}},
                  {"item_id": 102, "name": "Cheap Herb", "sellable_profit": 100, "trap": {"v": "ok"}}],
        "quant": {"strategies": {}, "items": {"101": rec, "102": dict(rec, name="Cheap Herb", trap={"v": "ok"}, signals=dict(rec["signals"])),
                                              "104": dict(rec, name="Craft Out", strategy="Crafting", signals={})}},
        "trap_shield": {"version": tf.TRAP_VERSION, "blocked": [], "warned": [], "blocked_count": 0, "warned_count": 0,
                        "counts_by_flag": {}, "counts_by_section": {}},
    }


def trends_fixture() -> dict:
    return {"101": ft.item_trend(rows_of([10000 * 0.98 ** i for i in range(40)])),
            "102": ft.item_trend(rows_of([3000 + (i % 3) for i in range(25)] + [1200, 1210, 1190] + [1205] * 0)),
            "103": ft.item_trend(rows_of([10000 * 0.993 ** i for i in range(35)]))}


class TestStructuralDowntrendTrap(unittest.TestCase):
    def test_trends_fixture_shapes(self):
        tr = trends_fixture()
        self.assertEqual(tr["101"]["flag"], "structural_downtrend")
        self.assertEqual(tr["103"]["flag"], "downtrend")
        self.assertTrue(tr["102"]["cheap"])

    def test_blocks_everywhere_and_is_idempotent(self):
        d, tr = latest_fixture(), trends_fixture()
        res = tf.apply_long_trends(d, tr)
        self.assertEqual(res, {"blocked": 2, "warned": 1})  # the quant block folds into the item's overnight row
        oc = d["overnight_candidates"]
        self.assertEqual([c["item_id"] for c in oc["candidates"]], [103, 102])
        self.assertEqual(oc["rejected"][0]["flag"], "structural downtrend")
        self.assertEqual(oc["trap_blocked"][0]["flags"], ["structural_downtrend"])
        self.assertEqual(oc["stats"]["rejection_reasons"], {"structural downtrend": 1})
        self.assertEqual([x["item_id"] for x in d["deals"]], [102])
        rec = d["quant"]["items"]["101"]
        self.assertEqual((rec["trap"]["v"], rec["trap"]["penalty"]), ("block", tf.QUANT_BLOCK_PENALTY))
        self.assertIn("structural_downtrend", rec["trap"]["codes"])
        self.assertNotIn("sizing", rec, "a blocked flip is never sized")
        ts = d["trap_shield"]
        self.assertEqual(sorted(e["section"] for e in ts["blocked"]), ["deals", "overnight"])
        self.assertEqual(ts["counts_by_flag"], {"structural_downtrend": 2})
        self.assertEqual(ts["blocked_count"], 2)
        self.assertEqual(tf.verdict_index(d)["id"][101]["v"], "block")
        w = oc["candidates"][0]["trap"]
        self.assertEqual((w["v"], w["penalty"]), ("warn", tf.CONF_PENALTY_PER_WARN))
        self.assertIn("Long-run downtrend", w["reason"])
        snap = json.dumps(d, sort_keys=True)
        self.assertEqual(tf.apply_long_trends(d, tr), {"blocked": 0, "warned": 0})
        self.assertEqual(json.dumps(d, sort_keys=True), snap)

    def test_label_chip_gemini_blocklist_and_brief_filter(self):
        d, tr = latest_fixture(), trends_fixture()
        tf.apply_long_trends(d, tr)
        self.assertEqual(tf.TRAP_LABEL["structural_downtrend"], "structural downtrend")
        self.assertEqual(tf.GEMINI_RISK_FLAG["structural_downtrend"], "falling_knife")
        html = bd.render_trap_shield(d)
        self.assertIn('data-tf="structural_downtrend"', html)
        self.assertIn("structural downtrend <b>", html)
        self.assertIn('data-flags="structural_downtrend"', html)
        self.assertIn("Falling Ore", [e["name"] for e in tf.gemini_blocklist(d)])
        a = tf.filter_analysis({"flip_candidates": [{"item": "Falling Ore", "buy_below": "0.09g", "target_sell": "0.12g"}],
                                "top_actions": [], "overnight_buy_before_bed": []}, d)
        self.assertEqual(a["flip_candidates"], [])

    def test_an_existing_block_row_gets_the_code_instead_of_a_duplicate_row(self):
        d, tr = latest_fixture(), trends_fixture()
        d["overnight_candidates"]["candidates"] = []
        d["deals"] = []
        d["trap_shield"]["blocked"] = [{"item_id": 101, "name": "Falling Ore", "section": "flips", "verdict": "block",
                                        "flags": ["supply_wall"], "reason": "Supply wall"}]
        tf.apply_long_trends(d, tr)
        self.assertEqual(len(d["trap_shield"]["blocked"]), 1)
        self.assertEqual(d["trap_shield"]["blocked"][0]["flags"], ["supply_wall", "structural_downtrend"])

    def test_no_trends_changes_nothing(self):
        d = latest_fixture()
        snap = json.dumps(d, sort_keys=True)
        self.assertEqual(tf.apply_long_trends(d, {}), {})
        self.assertEqual(ft.apply(d, {}), {})
        self.assertEqual(json.dumps(d, sort_keys=True), snap)


class TestRecommendationRanking(unittest.TestCase):
    def test_quant_signals_agree_and_confidence(self):
        d, tr = latest_fixture(), trends_fixture()
        before = d["quant"]["items"]["102"]["conf"] if "conf" in d["quant"]["items"]["102"] else None
        self.assertEqual(ft.apply_to_quant(d, tr), 2)
        r = d["quant"]["items"]["102"]
        self.assertIs(r["signals"]["range"], True)
        self.assertIs(r["signals"]["longrun"], True)
        self.assertEqual(r["agree"], [4, 6])
        self.assertEqual(r["lt"]["flag"], None)
        self.assertNotEqual(r.get("conf"), before)
        fall = d["quant"]["items"]["101"]
        self.assertEqual((fall["signals"]["range"], fall["signals"]["longrun"]), (False, False))
        self.assertNotIn("range", d["quant"]["items"]["104"]["signals"], "sell-side / crafting records are untouched")
        self.assertEqual(ft.apply_to_quant(d, tr), 2)
        self.assertEqual(r["agree"], [4, 6], "idempotent")

    def test_overnight_rerank_and_full_apply(self):
        d, tr = latest_fixture(), trends_fixture()
        out = ft.apply(d, tr)
        self.assertEqual(out["blocked"], 2)
        ids = [c["item_id"] for c in d["overnight_candidates"]["candidates"]]
        # Cheap Herb 70 x 1.15 = 80.5 beats Sliding Dust 75 x 0.85 = 63.75 (downtrend warning)
        self.assertEqual(ids, [102, 103])
        self.assertEqual(d["overnight_candidates"]["candidates"][0]["lt_rank"], ft.RANK_CHEAP)
        self.assertIn("fits_overnight_budget", d["overnight_candidates"]["candidates"][0])
        self.assertEqual(ft.rank_factor(None), 1.0)


class TestGeminiPrompt(unittest.TestCase):
    def test_long_run_table_in_the_digest(self):
        d = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        base = gem.build_summary(d, max_bytes=gem.SINGLE_PASS_SUMMARY_MAX_BYTES)
        self.assertNotIn("LONG-RUN", base)
        self.assertIn("7-day daily p10 series", base)
        ids = [c["item_id"] for c in d["overnight_candidates"]["candidates"]][:3] + [t["item_id"] for t in d["tracked_items"]][:3]
        d["fah_trends"] = {str(i): ft.item_trend(rows_of([1000 * 0.98 ** k for k in range(40)])) for i in ids}
        s = gem.build_summary(d, max_bytes=gem.SINGLE_PASS_SUMMARY_MAX_BYTES)
        self.assertLessEqual(len(s.encode("utf-8")), gem.SINGLE_PASS_SUMMARY_MAX_BYTES)
        self.assertIn("## LONG-RUN FOREVER AH HISTORY since launch", s)
        self.assertIn("item|id|days|now|7d%|30d%|all%|pctl|min|med|max|vol%/d|wd|sup7d%|event|flag", s)
        self.assertIn("|STRUCT", s)
        self.assertNotIn("7-day daily p10 series", s)
        if "Full-AH" in s:
            self.assertLess(s.index("LONG-RUN"), s.index("Full-AH"))
        prompt = gem.single_pass_prompt(d, "-")
        self.assertIn("structural downtrend", prompt)
        self.assertIn("LONG-RUN flag", prompt)


# --------------------------------------------------------------------------- build / verify / page


class TestBuildAndVerify(unittest.TestCase):
    def _build(self, tmp: Path, with_history: bool) -> tuple[str, Path]:
        hist_path = tmp / fh.HISTORY_NAME
        if with_history:
            h = fh.empty()
            fh.merge_fetch(h, 12359, api_points([2000 + 10 * i for i in range(30)]), NOW, full=True)
            fh.save(hist_path, h)
        out = tmp / "out"
        out.mkdir()
        with mock.patch.object(bd, "FAH_HISTORY_PATH", hist_path), mock.patch.object(bd, "FAH_TRENDS_PATH", out / "fah_trends.json"), \
                mock.patch.object(bd, "OUT_PATH", out / "index.html"), mock.patch.object(bd, "BUILD_MARKER_PATH", out / "build.json"), \
                mock.patch.object(bd, "BACKTEST_PATH", out / "backtest.json"):
            self.assertEqual(bd.main(), 0)
        return (out / "index.html").read_text(encoding="utf-8"), out

    def test_build_without_history_keeps_the_8_day_chart(self):
        with tempfile.TemporaryDirectory() as tmp:
            page, out = self._build(Path(tmp), False)
            self.assertFalse((out / "fah_trends.json").exists())
        self.assertNotIn("fah_history.json.gz", page)
        self.assertNotIn("hist_chart.js?v=", page)
        self.assertEqual([p for _l, p in verify.long_history_problems(page, None, None, None) if p], [])
        self.assertIn("function chartSVG(", bd.JS)

    def test_build_with_history_references_hashed_lazy_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page, out = self._build(tmp, True)
            trends = (out / "fah_trends.json").read_text(encoding="utf-8")
            hist = (tmp / fh.HISTORY_NAME).read_bytes()
        self.assertIn("12359", json.loads(trends)["items"])
        self.assertRegex(page, r'"lt":\{"h":"data/fah_history\.json\.gz\?v=[0-9a-f]{10}","js":"hist_chart\.js\?v=[0-9a-f]{10}","t":"data/fah_trends\.json\?v=[0-9a-f]{10}"\}')
        probs = verify.long_history_problems(page, hist, trends, (ROOT / "hist_chart.js").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(probs), 6)
        self.assertEqual([p for _l, p in probs if p], [])
        stale = dict(verify.long_history_problems(page, hist + b"", trends.replace("12359", "12358"), "x"))
        self.assertTrue(any(stale.values()))
        self.assertTrue(any(p for _l, p in verify.long_history_problems(page, None, None, None)), "references without the file")
        self.assertLess(len(gzip.compress(page.encode("utf-8"), 9)), verify.MAX_HTML_GZ_BYTES)

    def test_verify_history_structure(self):
        good = {"v": 1, "start": "2026-11-13", "items": {"1": {"d0": 0, "lo": [1, None], "med": [2, None], "p10": [1, None], "q": [3, None], "n": [1, None], "at": "2026-12-28T00:00:00Z"},
                                                          "2": {"d0": None, "lo": [], "med": [], "p10": [], "q": [], "n": [], "at": "2026-12-28T00:00:00Z", "full": 1}}}
        self.assertEqual(verify.fah_history_problems(good), [])
        bad = json.loads(json.dumps(good))
        bad["items"]["1"]["med"] = [2]
        bad["items"]["2"]["lo"] = [5]
        self.assertEqual(len(verify.fah_history_problems(bad)), 2)
        bad = json.loads(json.dumps(good))
        bad["items"]["1"]["lo"] = [-1, 2.5]
        self.assertTrue(verify.fah_history_problems(bad))
        self.assertTrue(verify.fah_history_problems({"v": 9}))

    def test_page_hooks_stay_small(self):
        js = bd.JS
        for needle in ("function loadLong()", "window.__fahdLong.load(P.lt)", "rd: renderDrawer", "loadLong: loadLong",
                       'qd.includes("conf_parts")', "lg ? ch.tip(best.t) : tipFor(s, best.t)"):
            self.assertIn(needle, js)
        self.assertNotIn("hist_chart.js?v", js, "the src comes from the payload only")

    @unittest.skipUnless(NODE, "node not available")
    def test_conf_parts_rederived_exactly_by_the_page(self):
        import test_dashboard_wave4 as w4
        import test_trap_filters as ttf
        d, _a, _sc, hist = w4.real_inputs()
        page, _ = bd.build_page(d, {}, {}, hist)
        ids = set(re.findall(r'data-(?:ev-)?iid="(\d+)"', page))
        payload = bd.build_payload(d, hist, ids)
        st = d["quant"].get("strategies")
        rec_ids = sorted(set(payload["q"]) | set(payload["qx"]), key=int)
        want = {k: bd.slim_quant(d["quant"]["items"][k], st)[bd.QUANT_FIELDS.index("conf_parts")] for k in rec_ids}
        self.assertGreaterEqual(len(rec_ids), bd.CONF_PARTS_DERIVE_MIN_ROWS)
        self.assertIn("conf_parts", payload["qd"])
        i = bd.QUANT_FIELDS.index("conf_parts")
        nulled = sum(1 for t in (payload["q"], payload["qx"]) for v in t.values() if v[i] is None)
        self.assertGreater(nulled, len(rec_ids) // 2)
        out = ttf.run_page_js("", "OUT.got = {}; %s.forEach(k => { OUT.got[k] = window.__fahd.quantRec(k).conf_parts; });" % json.dumps(rec_ids), payload)
        self.assertEqual(out["got"], want)

    def test_conf_parts_all_or_nothing(self):
        idx = {f: i for i, f in enumerate(bd.QUANT_FIELDS)}
        row = [None] * len(bd.QUANT_FIELDS)
        row[idx["obs"]], row[idx["span_d"]], row[idx["agree"]], row[idx["strategy"]] = 20, 7.0, [1, 2], "Flips"
        row[idx["conf_parts"]] = None  # missing while derivable: the page would invent it
        p = {"q": {"1": list(row)}, "qx": {}, "qd": []}
        self.assertEqual(bd.derive_conf_parts(p), 0)
        self.assertNotIn("conf_parts", p["qd"])
        row[idx["conf_parts"]] = [10.7, 5.0, 0.0, 0.0, 12.5, 9.0]
        p = {"q": {"1": list(row)}, "qx": {}, "qd": []}
        self.assertEqual(bd.derive_conf_parts(p), 1)
        self.assertEqual(p["trp"], {"Flips": 9.0})


# --------------------------------------------------------------------------- hist_chart.js (node)


HIST_SETUP = r"""
const DAY = 86400000;
function hist(n, start, fn){
  const e = {d0: 0, lo: [], med: [], p10: [], q: [], n: []};
  for (let i = 0; i < n; i++) { const p = fn(i); ["lo","med","p10","q","n"].forEach((f, j) => e[f].push(p === null ? null : [Math.round(p*0.97), Math.round(p*1.05), p, 100 + i, 10][j])); }
  return {v: 1, start: start, items: {"5": e}};
}
"""


@unittest.skipUnless(NODE, "node not available")
class TestHistChartJs(unittest.TestCase):
    SRC = ROOT / "hist_chart.js"

    def js(self, checks: str) -> dict:
        return run_js(HIST_SETUP, self.SRC, checks)

    def test_series_ranges_chart_and_table(self):
        o = self.js("""
M.setData(hist(47, "2026-11-13", i => i === 10 ? null : 1000 + i * 10), {items: {"5": {days: 46, thin: false, first: "2026-11-13", last: "2026-12-29", now: 1460,
  c7: 4.1, c14: 9, c30: 25, call: 46, s30: 0.9, r2: 0.98, min: 1000, med: 1230, max: 1460, pctl: 99, vs_min: 46, vs_med: 18.7, vs_max: 0,
  vol: 0.3, band: [1300, 1400], wd: null, wd_note: "no reliable weekday pattern (spread 0.1%, 6 weeks)", q7: 5, n7: 0, crash: null, shift: null, flag: null, cheap: false, trend: "up"}}});
const s = M.series("5");
OUT.n = s.length; OUT.first = s[0].d; OUT.gap = s.some(p => p.d === "2026-11-23"); OUT.has = M.has("5"); OUT.no = M.has("6");
const bn = {med: [{t: Date.parse("2026-12-28T12:00:00Z"), v: 1400, d: "2026-12-28"}], min: [], run: [{t: Date.parse("2026-12-29T01:00:00Z"), v: 1350, d: "2026-12-29 01:00 UTC"}]};
const counts = {};
["7", "14", "30", "all"].forEach(r => { const v = M.view("5", bn, r); counts[r] = v.fm.length; });
OUT.counts = counts;
const ch = M.chart("5", bn, {targets: {buy: 1200, sell: 1450}}, 640, [{v: 1300, l: "max 13s"}], "all");
OUT.html = ch.html; OUT.pts = ch.pts.length; OUT.table = ch.table; OUT.tip = ch.tip(Date.parse("2026-12-28T12:00:00Z"));
OUT.html7 = M.chart("5", bn, null, 640, [], "7").html;
OUT.none = M.chart("6", {med: [], min: [], run: []}, null, 640, [], "all").html;
""")
        self.assertEqual((o["n"], o["first"], o["gap"], o["has"], o["no"]), (46, "2026-11-13", False, True, False))
        self.assertEqual(o["counts"], {"7": 7, "14": 14, "30": 30, "all": 46})
        h = o["html"]
        self.assertEqual(h.count('data-fhr="'), 4)
        self.assertIn('data-fhr="all" aria-checked="true" class="active"', h)
        for needle in ("Forever AH daily median (n=46)", "Forever AH daily lowest (n=46)", "Battle.net daily median (n=1)",
                       "Per-scan min buyout (our scans) (n=1)", "Prices per unit in gold", "buy ≤ 12s", "sell 14s 50c", "max 13s",
                       "Since launch", "46 days", "Forever AH data 2026-11-13", "no reliable weekday pattern", 'role="radiogroup"', "stroke-dasharray"):
            self.assertIn(needle, h)
        paths = re.findall(r'<path d="([^"]+)"', h)
        self.assertEqual(len(paths), 2)
        self.assertEqual([d.count("M") for d in paths], [2, 2], "the missing day 2026-11-23 breaks both lines")
        self.assertEqual(o["pts"], 47)
        self.assertIn("<th class=\"num\">FAH lowest</th>", o["table"])
        self.assertEqual(o["table"].count("<tr><td>2026-"), 46)
        self.assertIn("Scan 2026-12-29 01:00 UTC", o["table"])
        self.assertIn("FAH lowest <b>14s 07c</b>", o["tip"])
        self.assertIn("FAH median <b>15s 23c</b>", o["tip"])
        self.assertIn("145 qty · 10 listings", o["tip"])
        self.assertIn("Bnet daily median <b>14s</b>", o["tip"])
        self.assertIn("last 7 days", o["html7"])
        self.assertIn("insufficient data", o["none"])

    def test_stats_badges(self):
        o = self.js("""
OUT.thin = M.statsHTML({days: 6, thin: true, first: "a", last: "b", now: 100, min: 90, med: 100, max: 110});
OUT.struct = M.statsHTML({days: 40, thin: false, flag: "structural_downtrend", crash: {d: "2026-12-20", pct: -40, rec: false}, shift: {d: "2026-12-21", pct: -30, before: 2000, after: 1400}, wd: {cheap: "Wed", dear: "Sat", spread: 6.2, weeks: 6}});
OUT.cheap = M.statsHTML({days: 40, cheap: true});
OUT.none = M.statsHTML(null);
""")
        self.assertIn("thin: 6 days (&lt; 14)", o["thin"])
        self.assertIn("Structural downtrend — not a dip", o["struct"])
        self.assertIn("crash -40.0% on 2026-12-20 (not recovered)", o["struct"])
        self.assertIn("regime shift -30.0% on 2026-12-21 (20s → 14s)", o["struct"])
        self.assertIn("cheapest <b>Wed</b>, dearest <b>Sat</b>", o["struct"])
        self.assertIn("Cheap vs since-launch range", o["cheap"])
        self.assertIn("not computed", o["none"])

    def test_gunzip_and_plain_json(self):
        h = fh.empty()
        fh.merge_fetch(h, 5, api_points([1000, 1100]), NOW, full=True)
        raw = list(fh.dumps(h))
        o = self.js(f"""
const gz = new Uint8Array({json.dumps(raw)}).buffer;
OUT.gz = await M.gunzipJSON(gz);
OUT.plain = await M.gunzipJSON(new TextEncoder().encode('{{"v":1}}').buffer);
""")
        self.assertEqual(o["gz"], fh.normalize(h))
        self.assertEqual(o["plain"], {"v": 1})


# --------------------------------------------------------------------------- Ask AI context (node)


ASK_LONG = r"""
const A = M;
function longFix(n){
  const rows = [];
  for (let i = 0; i < n; i++) { const t = Date.parse("2026-11-13T12:00:00Z") + i * 86400000; const p = 20000 - i * 100;
    rows.push({t: t, d: new Date(t).toISOString().slice(0, 10), lo: p - 500, med: p + 500, p10: p, q: 100 + i, n: 10}); }
  const tr = {days: n, thin: n < 14, first: rows[0].d, last: rows[n - 1].d, now: rows[n - 1].p10, c7: -4.1, c14: -8, c30: -26, call: -40,
    s30: -0.7, r2: 0.99, min: rows[n - 1].p10, med: 17700, max: 20000, min_d: rows[n - 1].d, max_d: rows[0].d, pctl: 1.1, vs_min: 0, vs_med: -23, vs_max: -38,
    vol: 0.5, band: [15000, 16000], wd: null, wd_note: "no reliable weekday pattern (spread 0.2%, 6 weeks)", q7: 12, n7: 0,
    crash: null, shift: {d: "2026-12-05", pct: -27, before: 19000, after: 14000}, flag: "structural_downtrend", cheap: false};
  return {series: id => (id === "5000" || id === "248710") ? rows : [], trend: id => (id === "5000" || id === "248710") ? tr : null};
}
"""


@unittest.skipUnless(NODE, "node not available")
class TestAskAiLongHistory(unittest.TestCase):
    def js(self, checks: str) -> dict:
        import test_ask_ai as tai
        return run_js(tai.SRC_FIXTURE + ASK_LONG, ROOT / "ask_ai.js", checks)

    def test_named_item_gets_trend_stats_and_downsampled_history(self):
        o = self.js("""
const f = fixture(3, 4); f.fahd.long = longFix(47);
const c = A.buildContext(f.src, "Is snickerfang a trap?", {fahd: f.fahd});
OUT.it = c.obj.named_items[0]; OUT.picks = c.obj.long_run_trends; OUT.note = c.obj.long_run_note; OUT.len = c.json.length;
OUT.ds = A.downsampleLong(longFix(47).series("5000"), 14, 3);
OUT.short = A.downsampleLong(longFix(5).series("5000"), 14, 3);
""")
        lh = o["it"]["long_history"]
        ts = lh["trend_stats"]
        self.assertEqual(ts["days_of_data"], 47)
        self.assertEqual(ts["since_launch_range_g"]["max"], 2.0)
        self.assertEqual(ts["change_pct"], {"d7": -4.1, "d14": -8, "d30": -26, "since_launch": -40})
        self.assertIn("structural_downtrend", ts["flag"])
        self.assertEqual(ts["regime_shift"]["day"], "2026-12-05")
        self.assertIn("no reliable weekday pattern", ts["weekday_pattern_utc"])
        rows = lh["forever_ah_daily"]["rows"]
        self.assertEqual(lh["forever_ah_daily"]["columns"], ["date_utc", "fah_lowest_g", "fah_median_g", "quantity"])
        self.assertEqual(len(rows), 11 + 14)  # 33 older days in 3-day medians + the last 14 days daily
        self.assertEqual(rows[0][0], "2026-11-13")
        self.assertEqual(rows[-1], ["2026-12-29", 1.49, 1.59, 146])
        self.assertIn("3-day medians before 2026-12-16", lh["forever_ah_daily"]["resolution"])
        self.assertEqual(o["short"]["resolution"], "daily")
        self.assertEqual(len(o["short"]["rows"]), 5)
        self.assertEqual(o["picks"][0]["id"], "248710")
        self.assertIn(o["picks"][0]["pick"], ("headline", "overnight"))
        self.assertIn("structural_downtrend", o["picks"][0]["long_run"]["flag"])
        self.assertEqual(o["picks"][0]["long_run"]["chg"], {"7": -4.1, "14": -8, "30": -26, "all": -40})
        self.assertEqual(o["picks"][0]["long_run"]["rng"], [1.54, 1.77, 2.0])
        self.assertIn("2026-12-05", o["picks"][0]["long_run"]["shift"])
        self.assertIn("since launch", o["note"])
        self.assertLessEqual(o["len"], 60000)

    def test_thin_and_missing_long_history_are_labelled(self):
        o = self.js("""
const f = fixture(3, 4); f.fahd.long = longFix(6);
OUT.thin = A.buildContext(f.src, "snickerfang?", {fahd: f.fahd}).obj.named_items[0].long_history.trend_stats;
OUT.none = A.buildContext(f.src, "Black Lotus?", {fahd: f.fahd}).obj.named_items[0].long_history;
const g = fixture(3, 4); g.src.long_note = "no full Forever AH price history on this page yet (backfill pending)";
OUT.pending = A.buildContext(g.src, "snickerfang?", {fahd: g.fahd}).obj;
OUT.noLt = await A.loadLong({P: {}});
OUT.prompt = A.systemPrompt(250);
""")
        self.assertIn("fewer than 14 days", o["thin"]["thin_history"])
        self.assertEqual(o["none"], "no Forever AH daily history for this item yet")
        self.assertIn("backfill pending", o["pending"]["named_items"][0]["long_history"])
        self.assertIn("backfill pending", o["pending"]["long_run_note"])
        self.assertIn("backfill pending", o["noLt"])
        p = o["prompt"]
        for needle in ("since-launch", "structural or long-run downtrend", "dip buy", "weekday pattern", "fewer than 14 days", "percentile"):
            self.assertIn(needle, p)

    def test_cap_respected_with_long_histories(self):
        o = self.js("""
const f = fixture(600, 40); f.fahd.long = longFix(365);
f.src.index.forEach(e => { if (e.id) f.fahd.long.series = (x => id => x)(longFix(365).series("5000")); });
f.fahd.long.trend = longFix(365).trend.bind(null, "5000");
const items = f.src.index.filter(e => e.id).slice(0, 5).map(e => ({name: e.name, id: e.id, matched_by: "full name"}));
const c = A.buildContext(f.src, "compare them", {fahd: f.fahd, items: items});
OUT.len = c.json.length; OUT.trimmed = c.obj.trimmed; OUT.stats = c.obj.named_items.map(it => !!(it.long_history && it.long_history.trend_stats));
const small = A.buildContext(fixture(600, 40).src, "x", {fahd: f.fahd, items: items, cap: 15000});
OUT.small = {len: small.json.length, t: small.obj.trimmed, stats: small.obj.named_items.filter(it => it.long_history && it.long_history.trend_stats).length};
OUT.weekly = A.weekly([["a", 1, 2, 3], ["b", 3, 4, 5], ["c", 5, 6, 7], ["d", 1, 1, 1], ["e", 1, 1, 1], ["f", 1, 1, 1], ["g", 1, 1, 1], ["h", 9, 9, 9]]);
""")
        self.assertLessEqual(o["len"], 60000)
        self.assertEqual(o["stats"], [True] * 5)
        self.assertLessEqual(o["small"]["len"], 15000)
        self.assertEqual(o["small"]["stats"], 5, "trend stats survive trimming; the daily history goes first")
        self.assertTrue(any("long_history" in t for t in o["small"]["t"]))
        self.assertEqual(o["weekly"], [["a", 1, 1, 1], ["h", 9, 9, 9]])


if __name__ == "__main__":
    unittest.main()
