#!/usr/bin/env python3
"""Tests for the profitability audit, phase 2: the FAIR grade, the train / validate recalibration, setup classes and
the PROVEN rule, the proven-setup gate on the page ("No confident flips tonight"), track-record lines, the honest
scorecard, one shared relist target and the plain-words risk column.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_with_gemini  # noqa: E402
import build_dashboard as bd  # noqa: E402
import flip_backtest as fb  # noqa: E402
import flip_setups  # noqa: E402
import honest_grade as hg  # noqa: E402
import scorecard  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BUY, SELL = 10_000, 12_000


def day(i: int, lows, src: str = "fah", med=11_000, qty=1_000, n=50, p10=None):
    return hg.day_obs(f"2026-12-{i:02d}", lows if isinstance(lows, list) else [lows], med=med, qty=qty, listings=n, p10=p10, src=src)


def fah_store(rows: dict[int, list[tuple]], start: str = "2026-12-01", updated: str = "2026-12-20T12:00:00Z") -> dict:
    """A fah_history store: {item id: [(lo, med, p10, q, n) per day from `start`]}."""
    items = {}
    for iid, days in rows.items():
        cols = {f: [r[i] for r in days] for i, f in enumerate(("lo", "med", "p10", "q", "n"))}
        items[str(iid)] = {"d0": 0, **cols, "at": updated, "full": 1}
    return {"v": 1, "start": start, "updated": updated, "items": items}


class TestFairGrade(unittest.TestCase):
    def test_sells_only_while_cheapest_listing(self):
        # two days whose snapshot low (the competing floor) is >= the relist: we would be the cheapest listing
        g = hg.grade_fair(BUY, SELL, 10, day(1, 9_000), [day(2, 12_000), day(3, 12_500)], rate=1_000, vendor_c=0)
        self.assertEqual((g["status"], g["filled"], g["sold"], g["q_obs"]), ("graded", 10, 10, 2))
        self.assertEqual(g["net_c"], round(10 * (SELL * 0.95 - BUY)))
        self.assertTrue(g["win"])
        # floor under the relist every day: a cheaper listing exists, nothing sells; unsold marked at the end snapshot
        g = hg.grade_fair(BUY, SELL, 10, day(1, 9_000), [day(2, 11_900), day(3, 10_000)], rate=1_000, vendor_c=0)
        self.assertEqual((g["sold"], g["q_obs"]), (0, 0))
        self.assertEqual(g["net_c"], round(10 * (10_000 * 0.95 - BUY)))
        self.assertFalse(g["win"])

    def test_single_touch_never_sells(self):
        g = hg.grade_fair(BUY, SELL, 10, day(1, 9_000), [day(2, 12_400), day(3, 11_000)], rate=1_000, vendor_c=0)
        self.assertEqual((g["q_obs"], g["sold"]), (1, 0))
        # one qualifying scan of three on a Battle.net day is still a single touch
        g = hg.grade_fair(BUY, SELL, 10, day(1, [9_000], src="bnet"), [day(2, [11_000, 12_100, 11_500], src="bnet")],
                          rate=1_000, vendor_c=0)
        self.assertEqual((g["q_obs"], g["sold"]), (1, 0))

    def test_scan_periods_convert_to_days(self):
        # 2 of 4 scans qualify -> half a day of sales at 10/day -> 5 units
        g = hg.grade_fair(BUY, SELL, 20, day(1, [9_000], src="bnet", qty=1_000),
                          [day(2, [12_000, 11_000, 12_200, 11_100], src="bnet")], rate=10, vendor_c=0)
        self.assertEqual((g["q_obs"], g["q_days"], g["sold"]), (2, 0.5, 5))

    def test_fills_and_sells_read_the_same_calibrated_low(self):
        # Forever AH days: lowest 9,000 / p10 11,400 -> snapshot (9,000 + 11,400) / 2 = 10,200 > the 10,000 buy
        start = "2026-12-01"
        # listed quantity falls 50/day -> units-decline sold/day 50
        rows = [(9_000, 12_000, 11_400, 2_000 - 50 * i, 50) for i in range(9)] + \
               [(11_000, 13_000, 13_400, 1_500, 50), (11_000, 13_000, 13_400, 1_450, 50)]
        m = hg.Market(fah_store({7: rows}, start), {})
        g = hg.grade_both(m, 7, "2026-12-09T23:00:00Z", 72, BUY, SELL, 5, vendor_c=0)
        self.assertEqual(g["strict"]["status"], "graded")  # the all-day minimum fills the strict grade (generous) ...
        self.assertEqual(g["fair"]["status"], "unfilled")  # ... the snapshot a buyer actually sees does not
        self.assertEqual(m.obs(7, "2026-12-10", "snapshot")["low"], hg.snap_min(list(rows[9])))
        # the sell side: lowest 11,000 < relist 12,000 fails the strict grade, the snapshot 12,200 is the cheapest-listing floor
        g = hg.grade_both(m, 7, "2026-12-09T23:00:00Z", 72, 10_500, SELL, 5, vendor_c=0)
        self.assertEqual((g["strict"]["sold"], g["fair"]["q_obs"]), (0, 2))
        self.assertGreater(g["fair"]["sold"], 0)

    def test_entry_at_or_above_target_never_wins(self):
        for buy in (SELL, SELL + 100):
            g = hg.grade_fair(buy, SELL, 3, day(1, 9_000), [day(2, 13_000), day(3, 13_000)], rate=1_000, vendor_c=0)
            self.assertFalse(g["win"])
            self.assertLess(g["net_c"], 0)

    def test_deposits_on_unsold_units(self):
        dep = hg.deposit_24h(BUY, 400)
        g = hg.grade_fair(BUY, SELL, 4, day(1, 9_000), [day(2, 11_000), day(3, 11_000)], rate=1_000, vendor_c=400)
        self.assertEqual(g["dep_c"], round(4 * dep * 2))
        self.assertEqual(g["net_c"], round(4 * (11_000 * 0.95 - BUY) - 4 * dep * 2))


# --------------------------------------------------------------------------- recalibration


def pool_pick(i: int, day_: str, buy: int, cat: str = "herbs", rate: float = 50.0) -> dict:
    f = flip_setups.features([buy + 2_000] * 10, buy, rate, 0.0, {"flag": None, "pctl": 30})
    return {"iid": 1000 + i, "t": f"{day_}T23:00:00Z", "day": day_, "buy_c": buy, "sell_c": buy + 3_000, "qty": 5,
            "cat": cat, "f": f, "trap": None, "hold_h": 48, "strategy": "plan", "card": True}


def fake_grader(outcome):
    """grade(pick): the fair outcome = outcome(pick) (net copper); the window closes two days after the pick."""
    def grade(p):
        d = datetime.fromisoformat(p["day"]).replace(tzinfo=timezone.utc)
        close = (d.replace(day=d.day + 2) if d.day <= 26 else d).strftime("%Y-%m-%dT00:00:00Z")
        net = outcome(p)
        return {**p, "t_close": close, "fair": {"status": "graded", "filled": 5, "sold": 5 if net > 0 else 0, "net_c": net,
                                                "dep_c": 0, "win": net > 0}}
    return grade


DAYS = [f"2026-12-{i:02d}" for i in range(1, 21)]


def make_pool() -> list[dict]:
    out = []
    for i, d in enumerate(DAYS):
        out.append(pool_pick(2 * i, d, 5_000))  # cheap: buy 0.5g
        out.append(pool_pick(2 * i + 1, d, 50_000))  # expensive: buy 5g
    return out


LEVERS = {"max_buy_g": (None, 1.0), "min_rate": (None, 100)}


class TestTrainValidate(unittest.TestCase):
    def test_split_is_chronological(self):
        train, val = fb.split_days(list(reversed(DAYS)))
        self.assertEqual(train, DAYS[:12])
        self.assertEqual(val, DAYS[12:])
        self.assertLess(max(train), min(val))

    def test_tuning_reads_no_validate_data(self):
        train, val = fb.split_days(DAYS)
        base = lambda p: 20_000 if p["buy_c"] < 10_000 else -30_000  # noqa: E731  cheap items win on TRAIN

        def tampered(p):  # same TRAIN outcomes, wildly different VALIDATE outcomes
            return base(p) if p["day"] in train else (-99_000 if p["buy_c"] < 10_000 else 99_000)
        with mock.patch.object(fb, "MIN_TUNE_N", 5):  # the synthetic pool is small
            a = fb.tune(make_pool(), fake_grader(base), train, val, LEVERS)
            b = fb.tune(make_pool(), fake_grader(tampered), train, val, LEVERS)
        self.assertEqual(a["selected_on_train"], {"max_buy_g": 1.0})
        self.assertEqual(a["selected_on_train"], b["selected_on_train"])  # VALIDATE never chooses a value
        self.assertEqual(a["steps"], b["steps"])
        self.assertEqual(a["kept"], {"max_buy_g": 1.0})
        self.assertEqual(b["kept"], {})  # ... it can only veto a rule that hurts VALIDATE
        self.assertTrue(all(not c["kept"] for c in b["validate_checks"]))

    def test_embargo_drops_train_picks_whose_window_reads_validate_prices(self):
        train, val = fb.split_days(DAYS)
        picks = [fake_grader(lambda p: 1)(p) for p in make_pool()]
        emb = f"{val[0]}T00:00:00Z"
        sc = fb.score(picks, train, emb)
        self.assertEqual(sc["n"], sum(1 for p in picks if p["day"] in train and p["t_close"] <= emb))
        self.assertLess(sc["n"], sum(1 for p in picks if p["day"] in train))

    def test_rules_pass_through_when_off_and_only_lower_the_relist(self):
        p = pool_pick(1, "2026-12-05", 5_000)
        r, why = flip_setups.apply_rules(p["buy_c"], p["sell_c"], p["qty"], p["cat"], p["f"], {})
        self.assertIsNone(why)
        self.assertEqual((r["buy_c"], r["sell_c"]), (p["buy_c"], p["sell_c"]))
        r, why = flip_setups.apply_rules(p["buy_c"], 99_000, 10, p["cat"], p["f"], {"relist_q": 0.5})
        self.assertEqual(r["sell_c"], 7_000)  # min(brief relist, the median of the 14-day snapshot lows)
        self.assertEqual(flip_setups.apply_rules(50_000, 60_000, 1, "herbs", p["f"], {"max_buy_g": 1.0})[1], "max_buy_g")
        # a lowered relist must still clear the 1g / 10% net gate for the whole quantity
        self.assertEqual(flip_setups.apply_rules(p["buy_c"], 99_000, 5, p["cat"], p["f"], {"relist_q": 0.5})[1], "net_gate")


class TestSetupClasses(unittest.TestCase):
    def test_class_stats_and_breakeven(self):
        st = hg.class_stats([30_000] * 7 + [-10_000] * 2)
        self.assertEqual((st["n"], st["wins"], st["mean_g"]), (9, 7, round((210_000 - 20_000) / 9 / 10_000, 2)))
        self.assertEqual(st["breakeven"], 0.25)  # avg loss 1g / (avg win 3g + 1g)
        self.assertAlmostEqual(st["lb"], round(hg.wilson_lower(7, 9), 3))
        self.assertTrue(hg.is_proven(st))  # n >= 8, mean > 0, LB 0.45 > breakeven 0.25

    def test_proven_rule(self):
        self.assertFalse(hg.is_proven(hg.class_stats([30_000] * 7)))  # n < 8
        self.assertFalse(hg.is_proven(hg.class_stats([5_000] * 5 + [-20_000] * 4)))  # mean <= 0
        # profitable but the Wilson LB does not clear the breakeven its win / loss sizes imply
        st = hg.class_stats([12_000] * 6 + [-10_000] * 4)
        self.assertGreater(st["mean_g"], 0)
        self.assertLess(st["lb"], st["breakeven"])
        self.assertFalse(hg.is_proven(st))
        # no losses (no breakeven to compute): the multiple-testing corrected LB must beat 50%; 8/8 wins has a plain
        # LB of 0.68 but a corrected one of 0.48 (z 2.94 for 15 classes), 9/9 clears it (0.51)
        self.assertIsNone(hg.class_stats([1_000] * 8)["breakeven"])
        self.assertGreater(hg.class_stats([1_000] * 8)["lb"], 0.5)
        self.assertFalse(hg.is_proven(hg.class_stats([1_000] * 8)))
        self.assertTrue(hg.is_proven(hg.class_stats([1_000] * 9)))
        self.assertFalse(hg.is_proven(hg.class_stats([1_000] * 7)))

    def test_proven_needs_multiple_testing_correction_and_no_single_outlier(self):
        # regression (logic audit): 12 wins of 20 at 2g / -1g clears the plain 95% LB vs its breakeven (0.387 > 0.333)
        # but not the Bonferroni-corrected one (0.299), so a lucky class among the 15 tested no longer passes
        st = hg.class_stats([20_000] * 12 + [-10_000] * 8)
        self.assertGreater(st["lb"], st["breakeven"])
        self.assertLess(st["lb_adj"], st["breakeven"])
        self.assertFalse(hg.is_proven(st))
        self.assertAlmostEqual(hg.PROVEN_Z, 2.935, places=2)
        # one huge win carrying an otherwise losing class: mean > 0 but not without its best pick
        st = hg.class_stats([2_000_000] + [500] * 19 + [-30_000] * 4)
        self.assertGreater(st["mean_g"], 0)
        self.assertLessEqual(st["mean_ex_best_g"], 0)
        self.assertFalse(hg.is_proven(st))
        # a record written before the correction (no lb_adj) is never proven
        old = {k: v for k, v in hg.class_stats([1_000] * 30).items() if k not in ("lb_adj", "mean_ex_best_g")}
        self.assertFalse(hg.is_proven(old))

    def test_gate_replay_uses_only_closed_picks(self):
        picks = []
        for i in range(12):
            t = f"2026-12-{i + 1:02d}T23:00:00Z"
            picks.append({"t": t, "t_close": f"2026-12-{i + 3:02d}T00:00:00Z", "key": "herbs · deep dip (≥10%)",
                          "fair": {"status": "graded", "net_c": 20_000, "win": True}})
        passed = fb.gate_replay(picks)
        # the first proven decision needs 9 straight wins (corrected LB > 50%) whose windows closed before it: pick #11
        # (index 10) at the earliest
        self.assertEqual(passed[0]["t"], picks[10]["t"])
        self.assertEqual(len(passed), 2)

    def test_track_text(self):
        self.assertEqual(hg.track_text(None), "similar setups: no track record yet")
        self.assertEqual(hg.track_text(hg.class_stats([1, 2])), "similar setups: no track record yet (n=2)")
        st = hg.class_stats([31_000] * 7 + [-1_000] * 2)
        self.assertEqual(hg.track_text(st), f"similar setups: won 7/9, avg {st['mean_g']:+.2f}g")


# --------------------------------------------------------------------------- the page


def page_inputs():
    d = {"generated_at_utc": "2026-12-29T12:00:00Z", "generated_at_ct": "2026-12-29 06:00 CST", "tracked_items": [],
         "expanded_market": [], "history": {}, "cycle_metrics": {}, "cooldown_margins": {}, "crafting": {}, "movers": {},
         "deals": [],
         "quant": {"items": {"6359": {"name": "Plated Armorfish", "strategy": "Flips", "cur": 300,
                                      "targets": {"buy": 300, "sell": 550, "net": 222, "buy_cap": 475, "roi_pct": 74.0, "buy_now": True}}},
                   "strategies": {}},
         "overnight_candidates": {"candidates": [
             {"item_id": 13463, "item_name": "Dreamfoil", "category": "herbs", "buy_max_copper": 3000, "relist_target_copper": 3700,
              "buy_max_g": 0.3, "relist_target_g": 0.37, "suggested_qty": 40, "max_budget_g": 12.0, "est_net_profit_g": 2.06,
              "fits_overnight_budget": True, "reason": "Screener warn:deposit_bleed+illiquid; falling_knife watch",
              "sold_per_day": 400.0}], "stats": {"overnight_allocation_g": 150}, "bankroll_g": 250}}
    a = {"status": "live", "top_actions": [
        {"title": "Flip Plated Armorfish", "category": "flip", "item_name": "Plated Armorfish", "item_id": 6359,
         "max_buy": "0.03g", "target_sell": "0.0434g", "batch_size": "20 units", "confidence": "high", "expected_profit": "0.2g"}]}
    return d, a


class TestGate(unittest.TestCase):
    def test_no_proven_class_means_no_cards_and_reasons(self):
        d, a = page_inputs()
        page, _ = bd.build_page(d, a, {}, track={"classes": {}, "rules": {}, "headline": {"fair_win_pct": 22.4, "filled_fair": 98, "fair_mean_g": -1.0}})
        plays = re.search(r'<section id="plays".*?</section>', page, re.S).group(0)
        on = re.search(r'<section id="overnight".*?</section>', page, re.S).group(0)
        self.assertNotIn('<article class="action', plays)
        self.assertIn("No confident flips tonight", plays)
        why = re.findall(r"<li>(.*?)</li>", re.search(r'<ul class="nc-why">(.*?)</ul>', plays, re.S).group(1))
        self.assertTrue(any("belongs to a setup that has made money" in w for w in why))
        self.assertTrue(any("won 22%" in w for w in why))
        self.assertIn("Near misses · watchlist only, not buy advice", plays)
        self.assertIn("Plated Armorfish", plays)
        # Buy before bed: the same gate (Gemini or screener rows alike) -> watch-only list, no rows
        self.assertNotIn('<tr class="has-ev"', on)
        self.assertIn("Unproven setups · watch only, not buy advice", on)

    def test_missing_track_record_file_is_a_reason(self):
        d, a = page_inputs()
        gate = bd.setup_gate(d, a, None)
        html = bd.render_no_confident(gate, bd.select_plan(a, d)[0], 1)
        self.assertIn("track record (data/setup_track_record.json) is missing", html)

    def test_proven_class_shows_cards_with_track_line_and_class_badge(self):
        d, a = page_inputs()
        page, _ = bd.build_page(d, a, {}, track=flip_setups.proven_table())
        plays = re.search(r'<section id="plays".*?</section>', page, re.S).group(0)
        on = re.search(r'<section id="overnight".*?</section>', page, re.S).group(0)
        cards = re.findall(r'<article class="action.*?</article>', plays, re.S)
        self.assertEqual(len(cards), 1)
        self.assertRegex(cards[0], r'class="trk"[^>]*>similar setups: won 18/20, avg \+2\.60g<')
        self.assertIn("● High</span>", cards[0])  # from the class record: proven, Wilson LB 0.70 >= 0.65
        rows = re.findall(r'<tr class="has-ev".*?</tr>', on, re.S)
        self.assertEqual(len(rows), 1)
        self.assertIn("similar setups: won 18/20", rows[0])

    def test_rules_in_the_track_record_apply(self):
        d, a = page_inputs()
        table = flip_setups.proven_table(rules={"max_buy_g": 0.01})  # every pick costs more than 1s
        gate = bd.setup_gate(d, a, table)
        ev = bd.gate_for(gate, 6359, "Plated Armorfish")
        self.assertFalse(ev["ok"])
        self.assertEqual(ev["reason"], flip_setups.PLAIN["max_buy_g"])

    def test_confidence_comes_from_the_class(self):
        self.assertIsNone(flip_setups.confidence(hg.class_stats([1] * 3)))  # unproven: no badge at all
        self.assertEqual(flip_setups.confidence(hg.class_stats([30_000] * 18 + [-10_000] * 2)), "high")  # LB 0.70
        self.assertEqual(flip_setups.confidence(hg.class_stats([30_000] * 10 + [-10_000] * 3)), "medium")  # LB 0.50 > breakeven 0.25



class TestSharedRelist(unittest.TestCase):
    def test_drawer_card_and_ask_ai_use_one_relist(self):
        """Plated Armorfish: the drawer sold at the quant target (5s50c) while the card relisted at 4s34c."""
        d, a = page_inputs()
        page, _ = bd.build_page(d, a, {}, track=flip_setups.proven_table())
        card = re.search(r'<article class="action.*?</article>', page, re.S).group(0)
        rel = re.search(r'data-k="relist_at">Relist</dt><dd>(.*?)</dd>', card).group(1)
        self.assertEqual(rel, bd.money(434))
        tg = d["quant"]["items"]["6359"]["targets"]  # what the drawer chart / net row and Ask AI's quantRec read
        self.assertEqual((tg["buy"], tg["sell"]), (300, 434))
        self.assertEqual(tg["net"], bd._js_round(434 * 0.95) - 300)
        self.assertEqual(bd.pick_targets(a["top_actions"][0]), (300, 434))

    def test_overnight_row_uses_the_screener_copper(self):
        d, _a = page_inputs()
        r = {"item_id": 13463, "item_name": "Dreamfoil", "buy_max_g": 0.3, "relist_target_g": 0.37}
        self.assertEqual(bd.pick_targets(r, d["overnight_candidates"]["candidates"][0]), (3000, 3700))


class TestPlainWordsRisk(unittest.TestCase):
    def test_why_column_has_no_raw_codes(self):
        d, a = page_inputs()
        for track in (flip_setups.proven_table(), None):
            html = bd.render_overnight(copy.deepcopy(d), {}) if track is None else \
                re.search(r'<section id="overnight".*?</section>', bd.build_page(copy.deepcopy(d), {}, {}, track=track)[0], re.S).group(0)
            why = re.findall(r'<td data-label="Why" class="on-why"[^>]*>(.*?)</td>', html, re.S)
            self.assertTrue(why)
            for w in why:
                self.assertNotRegex(w, r"\b[a-z]+_[a-z_]+\b")
                self.assertIn("Trap Shield warning: deposit bleed, illiquid", w)
                self.assertIn("falling knife", w)
        self.assertEqual(bd.plain_reason("block:structural_downtrend"), "Trap Shield block: structural downtrend")


# --------------------------------------------------------------------------- scorecard


def sc_market() -> hg.Market:
    # item 1: dips to 1.00g on 12-05 then the snapshot floor holds at 1.30g+ -> a fair win at relist 1.20g
    # item 2: flat at 1.00g
    up = [(9_500, 11_000, 10_500, 1_400 - 100 * i, 50) for i in range(4)] + [(9_000, 11_000, 10_000, 1_000, 50)] + \
         [(12_500, 14_000, 13_500, 800, 50)] * 5  # listed quantity falls 100/day before the call
    flat = [(9_500, 10_500, 10_500, 1_000, 50)] * 10
    return hg.Market(fah_store({1: up, 2: flat}, "2026-12-01", "2026-12-12T12:00:00Z"), {})


def call(iid, buy, sell, created="2026-12-05T20:00:00Z", hold=3, cat="flip", **kw) -> dict:
    return {"call_id": f"c{iid}{buy}{sell}", "category": cat, "item_id": iid, "item_name": f"Item {iid}", "max_buy_copper": buy,
            "target_sell_copper": sell, "status": "open", "created_at_utc": created, "hold_days": hold,
            "expires_at_utc": "2026-12-08T20:00:00Z", **kw}


class TestHonestScorecard(unittest.TestCase):
    NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)

    def test_fair_win_and_loss(self):
        sc = {"calls": [call(1, 10_200, 12_000), call(2, 10_200, 12_000)]}
        scorecard.honest_grade_calls(sc, sc_market(), {}, self.NOW)
        a, b = sc["calls"]
        self.assertEqual((a["status"], a["grading"], a["grade_reason"]), ("hit", scorecard.HONEST_GRADING, "honest_fair_win"))
        self.assertEqual(b["status"], "miss")
        self.assertIn("strict", a["honest"])
        self.assertIn("fair", a["honest"])

    def test_entry_equal_target_is_never_a_hit(self):
        # a cooldown craft scored with its product price as both entry and target, and a plain entry == target call
        sc = {"calls": [call(1, 12_000, 12_000, cat="cooldown"), call(1, 12_000, 12_000), call(1, 13_000, 12_000)]}
        scorecard.honest_grade_calls(sc, sc_market(), {}, self.NOW)
        for c in sc["calls"]:
            self.assertNotEqual(c["status"], "hit", c)
            if c["status"] == "miss":
                self.assertLess(c["theoretical_net_roi_pct"], 0)

    def test_open_until_the_window_is_complete_and_never_fillable_expires(self):
        sc = {"calls": [call(1, 10_200, 12_000, created="2026-12-10T20:00:00Z", hold=5), call(2, 5_000, 12_000)]}
        scorecard.honest_grade_calls(sc, sc_market(), {}, self.NOW)
        self.assertEqual(sc["calls"][0]["status"], "open")
        self.assertEqual((sc["calls"][1]["status"], sc["calls"][1]["grade_reason"]), ("expired", "never_fillable_at_buy"))

    def test_touch_grades_are_kept_as_legacy_and_regraded(self):
        old = call(2, 10_200, 12_000, status="hit", grade_reason="target_hit", theoretical_net_roi_pct=11.8,
                   graded_at_utc="2026-12-06T00:00:00Z", last_price_copper=10_000)
        sc = {"calls": [old]}
        scorecard.honest_grade_calls(sc, sc_market(), {}, self.NOW)
        c = sc["calls"][0]
        self.assertEqual(c["legacy_touch"]["status"], "hit")
        self.assertTrue(c["legacy_touch"]["median_touch_suspect"])
        self.assertEqual(c["status"], "miss")
        s = scorecard.compute_summary(sc["calls"])
        self.assertEqual((s["hits"], s["legacy_touch"]["hits"], s["grading"]), (0, 1, scorecard.HONEST_GRADING))
        self.assertIn("legacy touch grade", s["legacy_touch"]["label"])


# --------------------------------------------------------------------------- prompt / workflow integration


class TestPromptAndRefresh(unittest.TestCase):
    def test_prompt_under_budget_with_the_honest_block(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        sc = scorecard.load_scorecard()
        prompt = analyze_with_gemini.single_pass_prompt(latest, scorecard.format_summary_for_prompt(sc))
        self.assertLess(len(prompt.encode("utf-8")), 28_000)
        self.assertIn("HONEST BACKTEST", prompt)
        self.assertIn("PROVEN setup classes", prompt)
        block = analyze_with_gemini.honest_backtest_block(flip_setups.proven_table(["herbs · deep dip (≥10%)"]))
        self.assertIn("herbs · deep dip (≥10%) (won 18/20", block)
        self.assertLess(len(block.encode("utf-8")), 1_200)

    def test_refresh_only_in_the_workflow_and_only_when_due(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "FAHD_BACKTEST_REFRESH": ""}):
            self.assertIsNone(analyze_with_gemini.start_backtest_refresh())
        with mock.patch.dict(os.environ, {"FAHD_BACKTEST_REFRESH": "1"}), \
                mock.patch.object(analyze_with_gemini, "LATEST_PATH", Path("/tmp/elsewhere/latest.json")):
            self.assertIsNone(analyze_with_gemini.start_backtest_refresh())  # never on test / copied data
        t = flip_setups.load_track_record()
        if t and t.get("inputs"):
            self.assertFalse(fb.is_due(t["inputs"]))
            self.assertTrue(fb.is_due({**t["inputs"], "last_full_day": "2099-01-01"}))


if __name__ == "__main__":
    unittest.main()
