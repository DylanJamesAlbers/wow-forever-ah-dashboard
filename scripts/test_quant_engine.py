#!/usr/bin/env python3
"""Offline tests for Wave 3: history v4 (per-run snapshots + daily rollups), the deterministic quant engine,
confidence score, scorecard strategy breakdown, Gemini quant digest and dashboard evidence rendering.

Pure Python 3.12 stdlib (unittest), no network. Run:
  python3 scripts/test_quant_engine.py
"""

from __future__ import annotations

import copy
import gzip
import json
import math
import random
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_with_gemini as gem  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import quant_engine as qe  # noqa: E402
import scorecard  # noqa: E402

CT = qe.CT


def agg_row(mn: int, med: int | None = None, qty: int = 100, auc: int = 20, q5: int | None = None, q15: int | None = None) -> dict:
    return {
        "min_buyout": mn,
        "median": med if med is not None else mn,
        "total_qty": qty,
        "auction_count": auc,
        "qty_within_5pct": q5 if q5 is not None else qty // 4,
        "qty_within_15pct": q15 if q15 is not None else qty // 2,
    }


def ct_dt(y, m, d, h, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=CT).astimezone(timezone.utc)


def build_history(days: int, price_fn, iid: int = 501, end: str = "2026-12-28", **row_kw) -> dict:
    """Daily rollups only (v3-style updates, no run_ts)."""
    hist: dict = {}
    end_dt = datetime.strptime(end, "%Y-%m-%d")
    for i in range(days):
        day = (end_dt - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        p = price_fn(i)
        hist = bnet_ah.update_full_ah_history(hist, {iid: agg_row(p, p, **row_kw)}, snapshot_date=day)
    return hist


def v3_file_dict() -> dict:
    """A realistic v3 file: 3 daily snapshots, last one written by the run at updated_at_utc."""
    return {
        "version": 3,
        "house_id": 111,
        "region": "us",
        "dates": ["2026-12-26", "2026-12-27", "2026-12-28"],
        "updated_at_utc": "2026-12-28T00:50:14Z",
        "items": {
            "6559": [[0, 600, 1969, 53, 53], [1, 540, 2940, 46, 46], [2, 535, 2005, 89, 89]],
            "4659": [[0, 100, 100, 7, 7], [1, 100, 100, 3, 3], [2, 88, 88, 7, 7]],  # illiquid: not a run row
            "7777": [[0, 5000, 5200, 30, 6], [1, 5100, 5300, 32, 7]],  # not listed on the last day
        },
    }


# --------------------------------------------------------------------------- history v4


class TestHistoryMigration(unittest.TestCase):
    def test_v3_file_reads_unchanged_and_seeds_one_run(self):
        v3 = v3_file_dict()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json.gz"
            path.write_bytes(gzip.compress(json.dumps(v3).encode()))
            loaded = bnet_ah.load_full_ah_history(path)
        self.assertEqual(loaded["version"], 3)
        self.assertEqual(bnet_ah.get_item_history(loaded, 6559)[-1], {"date": "2026-12-28", "min": 535, "median": 2005, "qty": 89, "auctions": 89})
        runs = bnet_ah.get_runs(loaded)
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["ts"], "2026-12-28T00:50:14Z")
        self.assertEqual((r["ct_date"], r["ct_hour"], r["ct_wd"]), ("2026-12-27", 18, 6))  # Sun 6:50 PM CT
        self.assertEqual(bnet_ah.decode_run(r), {6559: (535, 2005, 89, 89)})  # liquid universe, last-day rows only

    def test_v3_without_matching_timestamp_seeds_nothing(self):
        v3 = v3_file_dict()
        v3["updated_at_utc"] = "2026-12-27T10:00:00Z"  # not the last daily date -> run time unknown
        self.assertEqual(bnet_ah.get_runs(v3), [])
        v3.pop("updated_at_utc")
        self.assertEqual(bnet_ah.get_runs(v3), [])

    def test_upgrade_keeps_daily_rows_and_baselines_identical(self):
        v3 = v3_file_dict()
        before = {iid: bnet_ah.compute_history_baselines(v3, iid, current_min=500) for iid in (6559, 4659, 7777)}
        ts = datetime(2026, 12, 28, 5, 30, tzinfo=timezone.utc)
        v4 = bnet_ah.update_full_ah_history(copy.deepcopy(v3), {}, snapshot_date="2026-12-28", run_ts=ts)
        self.assertEqual(v4["version"], 4)
        self.assertEqual(v4["dates"], v3["dates"])
        self.assertEqual(v4["items"], v3["items"])
        after = {iid: bnet_ah.compute_history_baselines(v4, iid, current_min=500) for iid in (6559, 4659, 7777)}
        self.assertEqual(before, after)
        self.assertEqual([r["ts"] for r in v4["runs"]], ["2026-12-28T00:50:14Z", "2026-12-28T05:30:00Z"])
        self.assertEqual(v4["run_columns"], bnet_ah.RUN_COLUMNS)

    def test_v4_roundtrip_and_daily_overwrite_semantics(self):
        hist: dict = {}
        t1 = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 27, 23, 0, tzinfo=timezone.utc)
        hist = bnet_ah.update_full_ah_history(hist, {9: agg_row(1000, 1200)}, snapshot_date="2026-12-27", run_ts=t1)
        hist = bnet_ah.update_full_ah_history(hist, {9: agg_row(900, 1100)}, snapshot_date="2026-12-27", run_ts=t2)
        # Daily rollup = latest run of the UTC day (v3 semantics); both runs retained
        self.assertEqual(bnet_ah.get_item_history(hist, 9), [{"date": "2026-12-27", "min": 900, "median": 1100, "qty": 100, "auctions": 20}])
        self.assertEqual(len(hist["runs"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json.gz"
            bnet_ah.save_full_ah_history(hist, path)
            loaded = bnet_ah.load_full_ah_history(path)
        metas, index = bnet_ah.build_run_index(loaded)
        self.assertEqual([m["ct_hour"] for m in metas], [8, 17])  # 8 AM and 5 PM CST
        self.assertEqual(index[9], [(0, 1000, 1200, 100, 20), (1, 900, 1100, 100, 20)])

    def test_verify_style_call_without_run_ts_adds_no_run(self):
        hist = bnet_ah.update_full_ah_history({}, {9: agg_row(1000)}, snapshot_date="2026-12-21")
        self.assertEqual(hist["runs"], [])
        self.assertEqual(hist["dates"], ["2026-12-21"])


class TestRunRetention(unittest.TestCase):
    def test_prunes_by_age_and_count_and_dedupes_timestamp(self):
        hist: dict = {}
        start = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
        for i in range(20 * 3):  # 20 days x 3 runs/day
            ts = start + timedelta(hours=8 * i)
            hist = bnet_ah.update_full_ah_history(hist, {9: agg_row(1000 + i)}, snapshot_date=ts.strftime("%Y-%m-%d"), run_ts=ts)
        runs = hist["runs"]
        newest = bnet_ah._parse_iso(runs[-1]["ts"])
        oldest = bnet_ah._parse_iso(runs[0]["ts"])
        self.assertLessEqual((newest - oldest).days, bnet_ah.RUN_SNAPSHOT_DAYS)
        self.assertEqual(len(runs), min(14 * 3 + 1, bnet_ah.RUN_MAX_SNAPSHOTS))  # inclusive 14-day window at 8h spacing
        # Re-running with the same timestamp replaces, not duplicates
        hist2 = bnet_ah.update_full_ah_history(hist, {9: agg_row(5)}, snapshot_date=newest.strftime("%Y-%m-%d"), run_ts=newest)
        self.assertEqual(len(hist2["runs"]), len(runs))
        self.assertEqual(bnet_ah.decode_run(hist2["runs"][-1]), {})  # min 5c is below the universe filter
        capped = bnet_ah.prune_runs(runs, max_days=30, max_count=10)
        self.assertEqual(len(capped), 10)
        self.assertEqual(capped[-1]["ts"], runs[-1]["ts"])

    def test_universe_filter_focus_ids_and_lossless_encoding(self):
        agg = {
            100: agg_row(5000, 6000, qty=50, auc=10),  # liquid
            7: agg_row(5000, 6000, qty=3, auc=1),  # illiquid
            250000: agg_row(120, 120, qty=200, auc=40),  # liquid, cheap but >= 1s
            42: agg_row(50, 60, qty=500, auc=90),  # under 1s
            43: {"min_buyout": 0, "median": 0, "total_qty": 0, "auction_count": 2},  # bid-only
        }
        run = bnet_ah.build_run_snapshot(agg, datetime(2026, 12, 29, 4, 30, tzinfo=timezone.utc), focus_ids=[7, 43])
        rows = bnet_ah.decode_run(run)
        self.assertEqual(set(rows), {100, 7, 250000})
        self.assertEqual(rows[100], (5000, 6000, 50, 10))
        self.assertEqual(rows[7], (5000, 6000, 3, 1))
        self.assertEqual((run["ct_date"], run["ct_hour"], run["ct_wd"]), ("2026-12-28", 22, 0))  # Mon 10:30 PM CT
        self.assertEqual(run["n"], 3)

    def test_compact_size_on_real_snapshot(self):
        """One run built from the newest real daily snapshot stays small (liquid universe, columnar)."""
        hist = bnet_ah.load_full_ah_history()
        if not hist.get("dates"):
            self.skipTest("no committed history")
        last = len(hist["dates"]) - 1
        agg = {int(k): {"min_buyout": r[-1][1], "median": r[-1][2], "total_qty": r[-1][3], "auction_count": r[-1][4]}
               for k, r in hist["items"].items() if r and r[-1][0] == last}
        run = bnet_ah.build_run_snapshot(agg, datetime(2026, 12, 29, tzinfo=timezone.utc))
        size = len(gzip.compress(json.dumps(run, separators=(",", ":")).encode(), 9))
        self.assertGreater(run["n"], 1000)
        self.assertLess(size, 30_000)


# --------------------------------------------------------------------------- metrics


class TestMetrics(unittest.TestCase):
    def test_stat_helpers(self):
        self.assertEqual(qe.median([3, 1, 2]), 2)
        self.assertEqual(qe.median([4, 1, 3, 2]), 2.5)
        self.assertIsNone(qe.median([]))
        self.assertEqual(qe.mean([1, 2, 3]), 2)
        self.assertAlmostEqual(qe.ema([10, 20], 3), 15.0)  # alpha = 0.5
        self.assertAlmostEqual(qe.pstdev([2, 4, 4, 4, 5, 5, 7, 9]), 2.0)
        self.assertIsNone(qe.log_return_vol([5]))
        self.assertEqual(qe.wilson_lower(0, 0), 0.0)
        self.assertGreater(qe.wilson_lower(24, 37), 0.45)
        self.assertLess(qe.wilson_lower(24, 37), 24 / 37)

    def test_trend_recovers_exact_growth(self):
        pts = [(float(x), 1000 * 1.02 ** x) for x in range(10)]
        slope, r2 = qe.linear_trend(pts)
        self.assertAlmostEqual(slope, 2.0, places=6)
        self.assertAlmostEqual(r2, 1.0, places=9)
        self.assertEqual(qe.linear_trend([(0.0, 5.0)]), (None, None))

    def test_full_record_from_14_days(self):
        prices = [10000, 10400, 9800, 10200, 10100, 9900, 10300, 10000, 10500, 9700, 10200, 10000, 10100, 9900]
        hist = build_history(14, lambda i: prices[i])
        metas, index = bnet_ah.build_run_index(hist)
        cur = agg_row(8000, 9900, qty=400, auc=60, q5=50, q15=120)
        rec = qe.compute_item_quant(501, history=hist, run_metas=metas, run_rows=index.get(501, []), current=cur,
                                    sold_per_day=300.0, strategy="Flips", strategy_stats={})
        self.assertEqual(rec["n7"], 7)
        self.assertEqual(rec["n14"], 14)
        self.assertEqual(rec["med14"], int(round(qe.median(prices))))
        self.assertEqual(rec["med7"], int(round(qe.median(prices[-7:]))))
        self.assertEqual(rec["sma14"], int(round(sum(prices) / 14)))
        self.assertEqual(rec["ema7"], int(round(qe.ema(prices, 7))))
        sigma = qe.pstdev(prices)
        self.assertEqual(rec["bb"]["lo"], int(round(sum(prices) / 14 - 2 * sigma)))
        self.assertEqual(rec["bb"]["win"], 14)
        self.assertAlmostEqual(rec["z"], round((8000 - qe.median(prices)) / sigma, 2))
        self.assertAlmostEqual(rec["vol"]["pct"], round(qe.log_return_vol(prices), 1))
        self.assertEqual(rec["vol"]["n"], 13)
        self.assertIsNotNone(rec["trend"]["slope_pct_d"])
        self.assertEqual(rec["trend"]["n"], 14)
        self.assertEqual(rec["pct_vs_med"], round((8000 / qe.median(prices) - 1) * 100, 1))
        # Targets: sell = min(med7, med14, now median); buy = min(now, floor(sell*.95/1.1))
        sell = min(qe.median(prices[-7:]), qe.median(prices), 9900)
        cap = math.floor(sell * 0.95 / 1.10)
        self.assertEqual(rec["targets"]["sell"], int(round(sell)))
        self.assertEqual(rec["targets"]["buy_cap"], cap)
        self.assertEqual(rec["targets"]["buy"], 8000)
        self.assertEqual(rec["targets"]["net"], int(round(sell * 0.95)) - 8000)
        self.assertTrue(rec["targets"]["buy_now"])
        self.assertEqual(rec["liq"]["q5"], 50)
        self.assertEqual(rec["liq"]["wall_pct"], 12.5)
        self.assertTrue(0 <= rec["liq"]["score"] <= 100)
        self.assertEqual(rec["signals"]["value"], True)

    def test_insufficient_data_yields_null_with_counts(self):
        hist = build_history(3, lambda i: 1000 + i)
        metas, index = bnet_ah.build_run_index(hist)
        rec = qe.compute_item_quant(501, history=hist, run_metas=metas, run_rows=index.get(501, []), current={},
                                    strategy="Overnight", strategy_stats={})
        for key in ("med7", "med14", "sma7", "sma14", "ema7", "ema14", "z", "cur", "pct_vs_med", "bb"):
            self.assertIsNone(rec[key], key)
        self.assertEqual((rec["n7"], rec["n14"]), (3, 3))
        self.assertEqual(rec["trend"], {"slope_pct_d": None, "r2": None, "n": 3})
        self.assertEqual(rec["vol"], {"pct": None, "n": 2})
        self.assertIsNone(rec["intraday"]["late_vs_prime_pct"])
        self.assertIsNone(rec["intraday"]["src"])
        self.assertEqual(rec["reset"], {"pct": None, "weeks": 0, "n_pre": 0, "n_post": 0, "src": None})
        self.assertIsNone(rec["targets"]["sell"])
        self.assertIsNone(rec["targets"]["buy"])
        self.assertIsNone(rec["liq"]["score"])  # no live listing -> no liquidity claim
        self.assertEqual(rec["agree"], [0, 0])
        self.assertTrue(0 <= rec["conf"] <= 100)

    def test_unknown_item_is_all_null(self):
        rec = qe.compute_item_quant(999, history={}, run_metas=[], run_rows=[], current=None, strategy="Other")
        self.assertEqual(rec["days"], 0)
        self.assertIsNone(rec["med14"])
        self.assertEqual(rec["conf"], 0)

    def test_liquidity_wall_penalty_and_unknown_velocity(self):
        base = qe.liquidity(agg_row(100, qty=1000, auc=100, q5=100), 500)
        wall = qe.liquidity(agg_row(100, qty=1000, auc=100, q5=1000), 500)
        self.assertEqual(base["score"], 100)
        self.assertEqual(wall["score"], 50)  # 100% of supply within 5% of min -> x0.5
        no_spd = qe.liquidity(agg_row(100, qty=1000, auc=100, q5=100), None)
        self.assertEqual(no_spd["score"], 60)  # velocity term (40) needs observed sold/day
        self.assertIsNone(no_spd["sold_per_day"])


class TestIntradayAndReset(unittest.TestCase):
    def _runs_history(self):
        """Per-run snapshots at 8 AM / 5 PM / 11:30 PM CT over 8 days spanning Tue 2026-12-29 9 AM CT."""
        hist: dict = {}
        for day in range(24, 32):
            for hour, minute, price in ((8, 0, 1000), (17, 0, 1100), (23, 30, 900)):
                ts = ct_dt(2026, 12, day, hour, minute)
                bump = 1.2 if ts >= ct_dt(2026, 12, 29, 9) else 1.0
                p = int(price * bump)
                hist = bnet_ah.update_full_ah_history(hist, {501: agg_row(p, p)}, snapshot_date=ts.strftime("%Y-%m-%d"), run_ts=ts)
        return hist

    def test_intraday_windows_from_runs_with_counts(self):
        hist = self._runs_history()
        metas, index = bnet_ah.build_run_index(hist)
        rec = qe.compute_item_quant(501, history=hist, run_metas=metas, run_rows=index[501], current=agg_row(900),
                                    strategy="Overnight", strategy_stats={})
        it = rec["intraday"]
        self.assertEqual(it["src"], "runs")
        self.assertEqual(it["late"]["n"], 8)
        self.assertEqual(it["prime"]["n"], 8)
        self.assertEqual(it["morning"]["n"], 8)
        self.assertEqual(it["prime"]["label"], "5–10 PM")
        late_avg = sum(int(900 * (1.2 if d >= 29 else 1.0)) for d in range(24, 32)) / 8
        prime_avg = sum(int(1100 * (1.2 if d >= 29 else 1.0)) for d in range(24, 32)) / 8
        self.assertEqual(it["late"]["avg"], int(round(late_avg)))
        self.assertAlmostEqual(it["late_vs_prime_pct"], round((round(late_avg) / round(prime_avg) - 1) * 100, 1), places=1)
        self.assertTrue(rec["signals"]["intraday"])

    def test_reset_momentum_from_runs(self):
        hist = self._runs_history()
        metas, index = bnet_ah.build_run_index(hist)
        rec = qe.compute_item_quant(501, history=hist, run_metas=metas, run_rows=index[501], current=agg_row(900),
                                    strategy="Overnight", strategy_stats={})
        rs = rec["reset"]
        self.assertEqual(rs["src"], "runs")
        self.assertEqual(rs["weeks"], 1)
        # 24h before Tue 9 AM: Mon 5 PM, Mon 11:30 PM, Tue 8 AM; after: Tue 5 PM, Tue 11:30 PM, Wed 8 AM
        self.assertEqual((rs["n_pre"], rs["n_post"]), (3, 3))
        self.assertAlmostEqual(rs["pct"], 20.0, places=1)

    def test_reset_momentum_requires_samples_on_both_sides(self):
        obs = [(ct_dt(2026, 12, 29, 8), 100.0), (ct_dt(2026, 12, 29, 10), 120.0)]
        self.assertEqual(qe.reset_momentum(obs, 2), {"pct": None, "weeks": 0, "n_pre": 0, "n_post": 0})
        self.assertEqual(qe.reset_momentum(obs, 1)["pct"], 20.0)

    def test_fah_hourly_fallback_and_legacy_daytime_label(self):
        legacy = {"resolution": "hour", "overnight_window": {"late_night_avg_copper": 900, "daytime_avg_copper": 1000,
                  "morning_avg_copper": 950, "samples": {"late_night": 40, "daytime": 120, "morning": 44}}}
        it = qe.intraday_evidence([], legacy)
        self.assertEqual(it["src"], "fah_hourly")
        self.assertEqual(it["prime"]["label"], "day 10 AM–9 PM")
        self.assertEqual(it["late_vs_prime_pct"], -10.0)
        new = {"resolution": "hour", "ct_windows": {"late_night": {"avg_copper": 900, "samples": 50},
               "prime_time": {"avg_copper": 1200, "samples": 60}, "morning": {"avg_copper": 1000, "samples": 3}}}
        it2 = qe.intraday_evidence([], new)
        self.assertEqual(it2["prime"]["label"], "5–10 PM")
        self.assertEqual(it2["late_vs_prime_pct"], -25.0)
        self.assertIsNone(it2["morning"]["avg"])  # 3 samples < 6
        self.assertEqual(it2["morning"]["n"], 3)
        thin = {"resolution": "hour", "ct_windows": {"late_night": {"avg_copper": 900, "samples": 2}, "prime_time": {"avg_copper": 1200, "samples": 60}}}
        self.assertIsNone(qe.intraday_evidence([], thin)["late_vs_prime_pct"])
        daily = {"resolution": "day", "ct_windows": new["ct_windows"]}
        self.assertIsNone(qe.intraday_evidence([], daily)["src"])  # daily data cannot show intraday cycles

    def test_cycle_metrics_emit_ct_windows_and_reset_momentum(self):
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        pts = []
        for h in range(14 * 24):
            ts = now - timedelta(hours=h)
            hr = ts.astimezone(CT).hour
            pts.append({"ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "p10_unit": 800 if hr in qe.LATE_NIGHT_HOURS_CT else 1000})
        cm = fad.compute_cycle_metrics(1, "X", "herbs", 100.0, hourly_points=list(reversed(pts)))
        self.assertEqual(cm["ct_windows"]["late_night"]["samples"], 14 * 4)
        self.assertEqual(cm["ct_windows"]["prime_time"]["samples"], 14 * 5)
        self.assertEqual(cm["ct_windows"]["late_night"]["avg_copper"], 800)
        self.assertEqual(cm["reset_momentum"]["weeks"], 2)
        self.assertEqual(cm["reset_momentum"]["pct"], 0.0)
        self.assertIn("overnight_window", cm)  # existing field untouched


# --------------------------------------------------------------------------- confidence


class TestConfidence(unittest.TestCase):
    def test_bounds_and_extremes(self):
        self.assertEqual(qe.confidence_score(0, 0, None, None, 0, 0, 0, 0)[0], 0)
        score, band, parts = qe.confidence_score(500, 60, 100, 0.0, 5, 5, 1000, 1000)
        self.assertEqual(band, "high")
        self.assertGreaterEqual(score, 98)
        self.assertLessEqual(score, 100)
        self.assertEqual(set(parts), set(qe.CONF_WEIGHTS))
        self.assertEqual(sum(qe.CONF_WEIGHTS.values()), 100)

    def test_fuzz_always_within_0_100(self):
        rnd = random.Random(11)
        for _ in range(2000):
            graded = rnd.randint(0, 300)
            avail = rnd.randint(0, 5)
            score, band, parts = qe.confidence_score(
                rnd.randint(-5, 400), rnd.uniform(-3, 90), rnd.choice([None, rnd.randint(-20, 150)]),
                rnd.choice([None, rnd.uniform(0, 500)]), rnd.randint(0, avail), avail, rnd.randint(0, graded), graded,
            )
            self.assertTrue(0 <= score <= 100)
            self.assertIn(band, ("high", "medium", "low"))
            for k, v in parts.items():
                self.assertTrue(0 <= v <= qe.CONF_WEIGHTS[k])

    def test_more_evidence_never_lowers_score(self):
        low = qe.confidence_score(7, 7, 60, 10, 2, 4, 2, 4)[0]
        high = qe.confidence_score(28, 14, 60, 10, 2, 4, 2, 4)[0]
        self.assertGreater(high, low)

    def test_record_reproduces_stored_confidence(self):
        hist = build_history(10, lambda i: 1000 + 13 * (i % 3))
        metas, index = bnet_ah.build_run_index(hist)
        stats = {"Flips": {"hits": 24, "misses": 13}}
        rec = qe.compute_item_quant(501, history=hist, run_metas=metas, run_rows=index.get(501, []), current=agg_row(900),
                                    sold_per_day=120, strategy="Flips", strategy_stats=stats)
        score, band, parts = qe.confidence_from_record(rec, stats)
        self.assertEqual((score, band), (rec["conf"], rec["conf_band"]))
        self.assertGreater(parts["track_record"], 0)


    def test_refresh_track_record_follows_scorecard(self):
        hist = build_history(10, lambda i: 1000 + 13 * (i % 3))
        q = qe.build_quant(mini_latest(), hist, {"calls": []})
        before = q["items"]["503"]["conf"]
        sc = {"calls": [{"category": "flip", "status": "hit", "theoretical_net_roi_pct": 20.0}] * 30}
        qe.refresh_track_record(q, sc)
        self.assertEqual(q["strategies"]["Flips"]["hits"], 30)
        self.assertGreater(q["items"]["503"]["conf"], before)  # Flips item gains the track-record term
        for rec in q["items"].values():
            self.assertEqual(rec["conf"], qe.confidence_from_record(rec, q["strategies"])[0])
        self.assertIs(qe.refresh_track_record(q, None), q)


# --------------------------------------------------------------------------- scorecard strategies


class TestScorecardStrategies(unittest.TestCase):
    CALLS = [
        {"category": "flip", "status": "hit", "theoretical_net_roi_pct": 50.0},
        {"category": "flip", "status": "miss", "theoretical_net_roi_pct": -10.0},
        {"category": "flip", "status": "expired", "theoretical_net_roi_pct": None},
        {"category": "flip", "status": "open"},
        {"category": "timing", "status": "hit", "theoretical_net_roi_pct": 20.0},
        {"category": "cooldown", "status": "hit", "theoretical_net_roi_pct": 3354.5},  # reagent-vs-product outlier
        {"category": "shuffle", "status": "open"},
        {"category": "craft", "status": "miss", "theoretical_net_roi_pct": -5.0},
        {"category": "farm", "status": "hit", "theoretical_net_roi_pct": 10.0},
        {"category": None, "status": "open"},
    ]

    def test_mapping_rates_and_roi(self):
        calls = copy.deepcopy(self.CALLS)
        out = scorecard.compute_strategy_breakdown(calls)
        self.assertEqual(calls, self.CALLS)  # historical records untouched
        self.assertEqual(list(out), list(scorecard.STRATEGIES))
        f = out["Flips"]
        self.assertEqual((f["calls"], f["hits"], f["misses"], f["expired"], f["open"], f["graded"]), (4, 1, 1, 1, 1, 3))
        self.assertEqual(f["win_rate_pct"], 50.0)
        self.assertEqual(f["realized_roi_pct"], 20.0)
        self.assertEqual(out["Overnight"]["win_rate_pct"], 100.0)
        cd = out["Cooldowns"]
        self.assertEqual((cd["win_rate_pct"], cd["realized_roi_pct"], cd["roi_n"], cd["roi_excluded"]), (100.0, None, 0, 1))
        self.assertEqual(out["Crafting"]["calls"], 2)  # craft + shuffle
        self.assertEqual(out["Crafting"]["win_rate_pct"], 0.0)
        self.assertEqual(out["Other"]["calls"], 2)  # farm + unknown
        self.assertEqual(sum(v["calls"] for v in out.values()), len(calls))

    def test_summary_carries_breakdown_and_prompt_line(self):
        summary = scorecard.compute_summary(copy.deepcopy(self.CALLS))
        self.assertIn("by_strategy", summary)
        self.assertEqual(summary["by_strategy"]["Flips"]["hits"], 1)
        text = scorecard.format_summary_for_prompt({"calls": self.CALLS, "summary": summary})
        self.assertIn("By strategy: Flips 50% win (1/2)", text)

    def test_real_scorecard_matches_summary_totals(self):
        sc = json.loads((ROOT / "data" / "scorecard.json").read_text(encoding="utf-8"))
        out = scorecard.compute_strategy_breakdown(sc["calls"])
        self.assertEqual(sum(v["hits"] for v in out.values()), sc["summary"]["hits"])
        self.assertEqual(sum(v["misses"] for v in out.values()), sc["summary"]["misses"])
        self.assertEqual(sum(v["calls"] for v in out.values()), sc["summary"]["total_calls"])


# --------------------------------------------------------------------------- latest.json integration


def mini_latest() -> dict:
    return {
        "tracked_items": [{"item_id": 501, "name": "Test Herb", "category": "herbs", "sold_per_day": 300.0,
                           "bnet_min_buyout": 900, "bnet_median": 1000, "bnet_qty": 400, "bnet_auctions": 60, "bnet_qty_within_5pct": 40}],
        "overnight_candidates": {"candidates": [{"item_id": 502, "item_name": "Night <Dip> Item", "sold_per_day": 80.0, "total_qty": 90, "auction_count": 12}]},
        "full_ah": {"enabled": True, "underpriced_snipes": [{"item_id": 503, "name": "Snipe Ring", "min_buyout": 2000, "median": 5000,
                    "total_qty": 30, "auction_count": 10, "qty_within_5pct": 2, "qty_within_15pct": 4}], "buyout_wall_traps": []},
        "crafting": {"alchemy": [{"recipe_name": "Brew", "item": {"item_id": 504, "name": "Brew"}, "profit": 100, "sold_per_day": 10}]},
        "cooldown_margins": {"x": {"product": "Test Herb", "reagents": []}},
        "cycle_metrics": {},
    }


class TestBuildQuant(unittest.TestCase):
    def test_targets_contexts_and_strategy_priority(self):
        latest = mini_latest()
        latest["full_ah"]["underpriced_snipes"].append({"item_id": 502, "name": "Night <Dip> Item"})
        t = qe.collect_targets(latest)
        self.assertEqual(set(t), {501, 502, 503, 504})
        self.assertEqual(t[502]["strategy"], "Overnight")  # overnight beats flip
        self.assertEqual(t[503]["strategy"], "Flips")
        self.assertEqual(t[501]["strategy"], "Cooldowns")  # tracked + cooldown product
        self.assertEqual(t[504]["strategy"], "Crafting")

    def test_build_quant_offline_rows_and_payload(self):
        hist: dict = {}
        for i in range(10):
            day = (datetime(2026, 12, 19) + timedelta(days=i)).strftime("%Y-%m-%d")
            hist = bnet_ah.update_full_ah_history(hist, {501: agg_row(1000 + i, 1100), 503: agg_row(4800, 5000), 504: agg_row(300)}, snapshot_date=day)
        sc = {"calls": [{"category": "flip", "status": "hit", "theoretical_net_roi_pct": 30.0}]}
        q = qe.build_quant(mini_latest(), hist, sc)
        self.assertEqual(set(q["items"]), {"501", "502", "503", "504"})
        self.assertEqual(q["strategies"]["Flips"]["hits"], 1)
        r501 = q["items"]["501"]
        self.assertEqual(r501["cur"], 900)  # tracked bnet_* fields override the history row
        self.assertEqual(r501["liq"]["q5"], 40)
        self.assertEqual(r501["liq"]["sold_per_day"], 300.0)
        r502 = q["items"]["502"]
        self.assertIsNone(r502["cur"])  # never invented: no observed min buyout for this item
        self.assertIsNone(r502["med14"])
        self.assertEqual(r502["days"], 0)
        r503 = q["items"]["503"]
        self.assertEqual(r503["cur"], 2000)
        self.assertEqual(r503["liq"]["q15"], 4)
        json.dumps(q)  # serializable

    def test_dump_latest_json_is_valid_and_compact(self):
        latest = {"a": 1, "b": [1, 2], "quant": {"items": {"1": {"x": None}}}}
        text = qe.dump_latest_json(latest)
        self.assertEqual(json.loads(text), latest)
        self.assertIn('"quant": {"items":{"1":{"x":null}}}', text)
        self.assertEqual(json.loads(qe.dump_latest_json({"quant": {}})), {"quant": {}})
        self.assertEqual(json.loads(qe.dump_latest_json({"a": 1})), {"a": 1})

    def test_real_data_quant_is_consistent(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        latest.pop("quant", None)
        hist = bnet_ah.load_full_ah_history()
        q = qe.build_quant(latest, hist, json.loads((ROOT / "data" / "scorecard.json").read_text(encoding="utf-8")))
        self.assertGreater(len(q["items"]), 50)
        oc_ids = {str(c["item_id"]) for c in latest["overnight_candidates"]["candidates"]}
        self.assertTrue(oc_ids <= set(q["items"]))
        for iid, r in q["items"].items():
            self.assertTrue(0 <= r["conf"] <= 100, iid)
            if r["med7"] is None:
                self.assertLess(r["n7"], qe.WINDOW_MIN_POINTS[7])
            if r["targets"]["sell"] is not None:
                self.assertEqual(r["targets"]["net"], int(round(r["targets"]["sell"] * 0.95)) - r["targets"]["buy"])
            it = r["intraday"]
            if it["late_vs_prime_pct"] is not None:
                self.assertGreater(it["late"]["n"], 0)
                self.assertGreater(it["prime"]["n"], 0)


# --------------------------------------------------------------------------- Gemini prompt


class TestGeminiQuantDigest(unittest.TestCase):
    def _data(self):
        hist = build_history(14, lambda i: 1000 + (i % 4) * 20, iid=501)
        latest = mini_latest()
        latest["quant"] = qe.build_quant(latest, hist, {"calls": TestScorecardStrategies.CALLS})
        return latest

    def test_digest_table_contains_verified_numbers_and_unknowns(self):
        d = self._data()
        text = "\n".join(gem.format_quant_digest(d))
        self.assertIn("VERIFIED QUANT SIGNALS", text)
        self.assertIn("item|id|strat|now|med14|med7|vs_med%|z|slope%/d", text)
        r = d["quant"]["items"]["501"]
        self.assertIn(f"{gem.gv(r['med14'])}(n{r['n14']})", text)
        row502 = next(line for line in text.splitlines() if "|502|" in line)
        self.assertIn("|-(n0)|", row502)  # unknown medians are '-' with their sample count, never filled
        self.assertIn("Strategy win rates", text)
        self.assertIn("Flips 50% (1/2)", text)

    def test_prompt_grounding_requires_verified_numbers_and_schema_unchanged(self):
        d = self._data()
        prompt = gem.single_pass_prompt(d, "No prior calls graded yet (first scorecard run).")
        self.assertIn("VERIFIED QUANT SIGNALS are the factual evidence layer", prompt)
        self.assertIn("never invent", prompt)
        self.assertIn('"overnight_buy_before_bed"', prompt)
        self.assertIn('"top_actions"', prompt)
        self.assertEqual(gem.format_quant_digest({}), [])

    def test_digest_budget_by_context(self):
        d = self._data()
        lines = gem.format_quant_digest(d, limit=4)
        rows = [l for l in lines if re.match(r"^[^#|].*\|\d+\|", l)]
        self.assertLessEqual(len(rows), 4)
        self.assertTrue(any("|502|" in l for l in rows))  # overnight first


# --------------------------------------------------------------------------- dashboard evidence


class TestEvidenceRendering(unittest.TestCase):
    def _quant(self):
        hist = build_history(14, lambda i: 1000 + (i % 4) * 20, iid=501)
        latest = mini_latest()
        latest["quant"] = qe.build_quant(latest, hist, {"calls": TestScorecardStrategies.CALLS})
        return latest

    def test_full_evidence_shows_numbers_counts_and_winrate(self):
        d = self._quant()
        q = d["quant"]
        html = build_dashboard.render_evidence(q["items"]["501"], q["strategies"], "Flips")
        r = q["items"]["501"]
        self.assertIn('<details class="ev">', html)
        self.assertIn(f"vs 14d med {build_dashboard.fmt_gold(r['med14'])}", html)
        self.assertIn(f"n={r['n14']}", html)
        self.assertIn("%/d</b> (R²", html)
        self.assertIn("Liquidity <b>", html)
        self.assertIn("net after 5% cut", html)
        self.assertIn(f"Conf {r['conf']}", html)
        self.assertIn("Flips win 50% (1/2)", html)
        self.assertIn("Night vs prime: insufficient data (n=0/0)", html)  # no intraday data
        self.assertIn("Tue 9 AM CT reset", html)
        self.assertNotIn(build_dashboard.EV_WR_TOKEN, html)

    def test_insufficient_and_missing_records(self):
        d = self._quant()
        q = d["quant"]
        html = build_dashboard.render_evidence(q["items"]["502"], q["strategies"], "Overnight")
        self.assertIn("Now vs median: insufficient data", html)
        self.assertIn("Trend: insufficient data (n=0 days)", html)
        self.assertIn("Buy/sell targets: insufficient data", html)
        self.assertIn("Overnight win 100% (1/1)", html)
        self.assertIn("Other", build_dashboard.strategy_winrate_chip({}, "Other"))
        self.assertIn("insufficient data (0 hit/miss graded)", build_dashboard.strategy_winrate_chip({}, "Other"))
        none_html = build_dashboard.render_evidence(None, q["strategies"])
        self.assertIn("insufficient data (no quant record", none_html)

    def test_names_are_escaped(self):
        d = self._quant()
        page = build_dashboard.render_watchlist({**d, "tracked_items": [{"item_id": 9, "name": "<b>x</b>", "category": "herbs"}]})
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertNotIn("<b>x</b>", page)

    def test_sections_and_payload(self):
        d = self._quant()
        d["overnight_candidates"]["candidates"][0].update({"buy_max_g": 0.1, "relist_target_g": 0.2, "suggested_qty": 5, "max_budget_g": 0.5, "est_net_profit_g": 0.3})
        on = build_dashboard.render_overnight(d, {})
        # the row opens the drawer on its quant record (full math + the strategy win-rate chip shipped in "wr")
        self.assertRegex(on, r'<tr class="has-ev" data-iid="502" data-name="Night &lt;Dip&gt; Item"')
        self.assertIn("Overnight win 100% (1/1)", build_dashboard.build_payload(d)["wr"]["Overnight"])
        wl = build_dashboard.render_watchlist(d)
        self.assertIn('id="watchlist"', wl)
        self.assertIn("Test Herb", wl)
        self.assertIn("Cooldowns win", wl)
        payload = build_dashboard.build_payload(d)
        self.assertEqual(payload["qf"], list(build_dashboard.QUANT_FIELDS))
        self.assertIn("503", payload["q"])  # full-AH snipe row
        self.assertIn("504", payload["q"])  # craft output row
        self.assertNotIn("502", payload["q"])  # overnight-only item is server-rendered, not in the table payload
        vals = payload["q"]["503"]
        self.assertEqual(len(vals), len(build_dashboard.QUANT_FIELDS))
        self.assertEqual(vals[build_dashboard.QUANT_FIELDS.index("cur")], 2000)
        self.assertEqual(vals[build_dashboard.QUANT_FIELDS.index("conf")], d["quant"]["items"]["503"]["conf"])
        cp = vals[build_dashboard.QUANT_FIELDS.index("conf_parts")]
        self.assertEqual(len(cp), len(qe.CONF_WEIGHTS))
        self.assertEqual(set(payload["wr"]), set(scorecard.STRATEGIES))
        craft = next(c for c in payload["crafts"] if c["recipe"] == "Brew")
        self.assertEqual((craft["item_id"], craft["strat"]), (504, "Crafting"))

    def test_full_page_contains_evidence_js_and_strategy_table(self):
        d = self._quant()
        sc = {"calls": TestScorecardStrategies.CALLS, "summary": scorecard.compute_summary(TestScorecardStrategies.CALLS)}
        page = build_dashboard.build_html(d, {}, sc)
        self.assertIn('id="sc-strategy"', page)
        self.assertIn("By strategy", page)
        self.assertIn("function evidenceHTML(r, strat)", page)
        self.assertIn('aria-controls="watch"', page)  # the Watchlist tab holds the tracked watchlist
        for field in build_dashboard.QUANT_FIELDS:
            top = field.split(".")[0]
            self.assertIn(f"r.{top}", page, field)  # JS mirror reads every shipped field

    def test_page_without_quant_still_builds(self):
        d = mini_latest()
        page = build_dashboard.build_html(d, {}, {})
        self.assertIn("insufficient data (no quant record", page)


# --------------------------------------------------------------------------- fetch pipeline


class TestFetchPipelineQuant(unittest.TestCase):
    def test_pipeline_writes_quant_and_run_snapshot(self):
        import test_speed_pipeline as tsp

        saved: list[dict] = []

        def capture(hist, path=None):
            saved.append(hist)
            return 1234

        case = tsp.TestFetchPipelineEndToEnd()
        patches = (mock.patch.object(bnet_ah, "save_full_ah_history", side_effect=capture), mock.patch.object(fad, "log"))
        out, _router = case._run(bnet_env=True, patches=patches)
        self.assertEqual(len(saved), 1)
        hist = saved[0]
        self.assertEqual(hist["version"], 4)
        self.assertEqual(len(hist["runs"]), 1)
        self.assertIn(7777, bnet_ah.decode_run(hist["runs"][0]))
        self.assertIn("quant", out)
        q = out["quant"]
        self.assertIn("7777", q["items"])
        rec = q["items"]["7777"]
        self.assertEqual(rec["strategy"], "Overnight")
        self.assertEqual(rec["runs"], 1)
        self.assertEqual(rec["liq"]["sold_per_day"], 500.0)
        cm = out["cycle_metrics"]["7777"]
        self.assertIn("ct_windows", cm)
        self.assertIn("reset_momentum", cm)
        self.assertEqual(rec["intraday"]["src"], "fah_hourly")
        self.assertIn("quant_engine", out["market_scan_stats"]["phase_durations_s"])

    def test_run_focus_ids_from_previous_snapshot(self):
        prev = {"quant": {"items": {"11": {}, "12": {}}}, "overnight_candidates": {"candidates": [{"item_id": 13}]},
                "full_ah": {"high_velocity_flips": [{"item_id": 14}], "buyout_wall_traps": [{"item_id": 15}]}}
        self.assertEqual(fad.run_snapshot_focus_ids(prev, [1, 2]), {1, 2, 11, 12, 13, 14})


if __name__ == "__main__":
    unittest.main()
