#!/usr/bin/env python3
"""Tests for scripts/strategy_experiments.py: no look-ahead (later data never changes the candidates or picks made at
day D), staged grading = flip_backtest.grade_pick for one stage, the ladder, the weekday-effect statistic, raid-timing
holds, entry filters, the Stats-tab card and the saved experiment file.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import copy
import json
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_dashboard as bd  # noqa: E402
import flip_backtest as fb  # noqa: E402
import strategy_experiments as se  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
START = "2026-11-30"  # a Monday
NDAYS = 35


def _day(i: int) -> str:
    return (datetime.strptime(START, "%Y-%m-%d") + timedelta(days=i)).strftime("%Y-%m-%d")


def synth_rows(seed: int, base: int, wed_bump: float = 0.10, dips=(), ndays: int = NDAYS) -> list[tuple]:
    rng = random.Random(seed)
    rows = []
    for i in range(ndays):
        wd = (datetime.strptime(START, "%Y-%m-%d") + timedelta(days=i)).weekday()
        p = base * (1 + (wed_bump if wd == 2 else 0.0)) * (1 + rng.uniform(-0.03, 0.03))
        if i in dips:
            p *= 0.7
        q = 400 - 8 * (i % 7) + rng.randint(0, 20)
        rows.append((int(p * 0.92), int(p), int(p * 0.97), q, 30))
    return rows


def store(rows: dict[int, list[tuple]], updated: str | None = None) -> dict:
    upd = updated or (_day(NDAYS) + "T12:00:00Z")
    items = {}
    for iid, days in rows.items():
        cols = {f: [r[i] for r in days] for i, f in enumerate(("lo", "med", "p10", "q", "n"))}
        items[str(iid)] = {"d0": 0, **cols, "at": upd, "full": 1}
    return {"v": 1, "start": START, "updated": upd, "items": items}


CATALOG = {**{str(1000 + k): {"name": f"Elixir of Testing {k}", "category": "consumables", "vendor_sell": 500} for k in range(6)},
           "2001": {"name": "Plain Widget", "category": "other", "vendor_sell": 100}}


def synth_rows_all(mutate_after: int | None = None) -> dict[int, list[tuple]]:
    rows = {1000 + k: synth_rows(k, 10_000 + 1_000 * k, dips=(12 + k, 19 + k, 26 + k)) for k in range(6)}
    rows[2001] = synth_rows(99, 50_000, wed_bump=0.0, dips=(15, 22))
    if mutate_after is not None:  # rewrite every later day with wild values
        for iid, rs in rows.items():
            rows[iid] = [r if i <= mutate_after else (r[0] * 3, r[1] * 3, r[2] * 3, r[3] * 5 + 7, r[4]) for i, r in enumerate(rs)]
    return rows


def ctx_for(rows) -> dict:
    return se.make_ctx(store(rows), {}, CATALOG)


CFGS = ({}, {"relist": "undercut"}, {"relist": "ladder"}, {"relist": "p25_14", "cats": "consumables", "hold_h": 96, "step_after": 2},
        {"relist": "raid_level", "cats": "raid", "raid_timing": True, "buy_days": [5, 6], "min_disc": -1.0},
        {"relist": "sell_through", "min_rate": 1, "below_p10_7": True, "dep_cap": 0.5, "band_g": (0, 10)})


def choices(picks, upto: str):
    return [(p["day"], p["iid"], p["buy_c"], tuple(p["stages"]), p["qty"], p["hold_h"]) for p in picks if p["day"] <= upto]


class TestNoLookAhead(unittest.TestCase):
    def test_later_data_never_changes_day_d(self):
        D = 20
        full = ctx_for(synth_rows_all())
        changed = ctx_for(synth_rows_all(mutate_after=D))
        changed["vendor_frac"] = full["vendor_frac"]  # a static item fact (deposit proxy), not a price path
        days = [_day(i) for i in range(7, NDAYS)]
        for i in range(7, D + 1):
            self.assertEqual(se.candidates_for_day(full, _day(i)), se.candidates_for_day(changed, _day(i)), _day(i))
        cf = {d: se.candidates_for_day(full, d) for d in days}
        cc = {d: se.candidates_for_day(changed, d) for d in days}
        n = 0
        for cfg in CFGS:
            a = choices(se.run_config(full, cf, cfg, {}), _day(D))
            b = choices(se.run_config(changed, cc, cfg, {}), _day(D))
            self.assertEqual(a, b, cfg)
            n += len(a)
        self.assertGreater(n, 0, "the synthetic market must produce picks for the test to mean anything")
        # and the later days really did change (otherwise the test proves nothing)
        self.assertNotEqual(se.candidates_for_day(full, _day(D + 2)), se.candidates_for_day(changed, _day(D + 2)))


class TestGrading(unittest.TestCase):
    def setUp(self):
        self.ctx = ctx_for(synth_rows_all())
        self.days = [_day(i) for i in range(7, NDAYS - 3)]
        self.cands = {d: se.candidates_for_day(self.ctx, d) for d in self.days}

    def test_single_stage_equals_grade_pick(self):
        picks = se.run_config(self.ctx, self.cands, {}, {})
        graded = [p for p in picks if p["fair"].get("status") == "graded"]
        self.assertTrue(graded)
        m, facts = self.ctx["market"], self.ctx["facts"]
        for p in graded:
            ref = fb.grade_pick(m, {k: p[k] for k in ("iid", "day", "t", "hold_h", "buy_c", "sell_c", "qty", "cat")},
                                facts.vendor, self.ctx["vendor_frac"])
            self.assertEqual((p["fair"]["net_c"], p["fair"]["sold"], p["fair"]["filled"]),
                             (ref["fair"]["net_c"], ref["fair"]["sold"], ref["fair"]["filled"]))
            self.assertEqual((p["strict"]["net_c"], p["strict"]["sold"]), (ref["net_c"], ref["sold"]))
            self.assertLessEqual(p["fair"]["real_c"], p["fair"]["net_c"])  # realized never credits unsold mark-ups

    def test_ladder_steps_down_and_sells_at_least_as_much(self):
        p = next(p for p in se.run_config(self.ctx, self.cands, {"hold_h": 96}, {}) if p["fair"].get("status") == "graded")
        hi = int(p["buy_c"] * 5)  # never reachable
        single = se.grade_staged(self.ctx, {**p, "stages": [(hi, 4)]})
        ladder = se.grade_staged(self.ctx, {**p, "stages": [(hi, 2), (int(p["buy_c"] * 1.02), 2)]})
        self.assertEqual(single["fair"]["sold"], 0)
        self.assertGreaterEqual(ladder["fair"]["sold"], single["fair"]["sold"])
        self.assertEqual(ladder["fair"]["filled"], single["fair"]["filled"])

    def test_metrics_and_gate_shapes(self):
        picks = se.run_config(self.ctx, self.cands, {}, {})
        mt = se.metrics(picks)
        for k in ("fair", "strict", "realized", "bankroll", "class_stats", "proven"):
            self.assertIn(k, mt)
        self.assertEqual(mt["fair"]["n"], mt["realized"]["n"])


class TestRaidAndFilters(unittest.TestCase):
    def test_weekday_effect_finds_a_planted_wednesday_bump(self):
        ctx = ctx_for(synth_rows_all())
        eff = se.weekday_effect(ctx["market"], ctx["facts"], [_day(i) for i in range(NDAYS)])
        wd = {r["wd"]: r for r in eff["by_weekday"]}
        self.assertGreater(wd["Wed"]["mean_pct"], 4.0)
        self.assertGreater(eff["raid_vs_other_pct"], 0)
        self.assertGreater(eff["raid_vs_other_ci_pct"][0], 0)
        self.assertNotIn(2, se.cheap_weekdays(eff))  # raid days are never the buy days

    def test_raid_hold_runs_to_friday_utc(self):
        self.assertEqual(se.hold_hours({"raid_timing": True}, "2026-12-05"), 144)  # Sat decision -> Sun..Fri
        self.assertEqual(se.hold_hours({"raid_timing": True}, "2026-12-07"), 96)  # Mon decision -> Tue..Fri
        self.assertEqual(se.hold_hours({}, "2026-12-07"), 48)

    def test_entry_filters(self):
        c = {"iid": 1, "day": "2026-12-05", "cat": "consumables", "name": "Elixir X", "now": 10_000, "src": "fah",
             "ref": 15_000, "disc": 0.3333, "p10_7": 11_000, "rate": 50.0, "dep24": 100.0, "vendor_known": True,
             "cons": True, "raid": True,
             "levels": {"ref_median": 15_000, "p25_14": 13_000, "p50_7": 14_000, "p10_14": 12_000, "sell_through": 14_500,
                        "undercut": 13_500, "raid_level": 16_000}}
        self.assertIsNotNone(se.select(c, {}))
        self.assertIsNone(se.select({**c, "disc": 0.8}, {}))  # a "dip" deeper than MAX_DISC is a glitch
        self.assertIsNone(se.select({**c, "disc": 0.05}, {}))
        self.assertIsNone(se.select({**c, "cons": False, "raid": False}, {"cats": "consumables"}))
        self.assertIsNone(se.select(c, {"min_rate": 100}))
        self.assertIsNone(se.select({**c, "now": 12_000, "disc": 0.2}, {"below_p10_7": True}))
        self.assertIsNone(se.select(c, {"band_g": (0, 1)}))
        self.assertIsNone(se.select({**c, "day": "2026-12-09"}, {"raid_timing": True, "buy_days": [5, 6]}))  # a Wednesday
        p = se.select(c, {"relist": "ladder", "hold_h": 96})
        self.assertEqual([s[0] for s in p["stages"]], [14_000, 13_000, 12_000])
        self.assertLessEqual(p["qty"] * p["buy_c"], se.POS_CAP_G * 10_000)


class TestCardAndFile(unittest.TestCase):
    def test_card(self):
        self.assertEqual(bd.render_strategy_experiments(None), "")
        rep = {"rows": [{"name": "x", "text": "relist=undercut", "ships": False,
                         "train": {"n": 10, "win_pct": 50.0, "lb_pct": 23.7, "mean_g": 0.1, "bankroll_final_g": 251.0},
                         "validate": {"n": 9, "win_pct": 33.3, "lb_pct": 12.1, "mean_g": -0.5, "bankroll_final_g": 245.0}}],
               "best": {"relist": "x"}, "split": {"train": ["2026-11-19", "2026-12-12"], "validate": ["2026-12-13", "2026-12-28"]},
               "variants_tried": 1, "passed": [], "data_through": "2026-12-28",
               "weekday": {"snap": {"by_weekday": [{"wd": "Wed", "mean_pct": 5.5}, {"wd": "Sat", "mean_pct": -6.6}],
                                    "raid_vs_other_pct": 6.0, "raid_vs_other_ci_pct": [1.6, 10.9], "dates": 38}}}
        html = bd.render_strategy_experiments(rep)
        for s in ('id="strat-exp"', "No strategy passed", "VALIDATE 12-13", "Raid-night effect", "+6.0%"):
            self.assertIn(s, html)

    def test_saved_file_is_consistent(self):
        path = ROOT / "data" / "strategy_experiments.json"
        if not path.exists():
            self.skipTest("no experiment file")
        rep = json.loads(path.read_text(encoding="utf-8"))
        names = {r["name"] for r in rep["rows"]}
        self.assertEqual(rep["variants_tried"], len(rep["rows"]))
        self.assertTrue(set(rep["best"].values()) <= names)
        self.assertEqual(set(rep["passed"]), {r["name"] for r in rep["rows"] if r["ships"]})
        for r in rep["rows"]:
            if r["ships"]:  # shipping needs the gate on fair AND realized VALIDATE net, and positive TRAIN
                self.assertTrue(r["validate"]["proven"] or r["proven_classes_validate"])
                self.assertTrue(r["validate"]["real_proven"])
        self.assertNotIn(2, [se.WEEKDAYS.index(d) for d in rep["buy_days_train"]])


if __name__ == "__main__":
    unittest.main()
