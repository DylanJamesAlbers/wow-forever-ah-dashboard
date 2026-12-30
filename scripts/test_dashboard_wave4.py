#!/usr/bin/env python3
"""Offline tests for the Wave 4 dashboard: payload compaction, budget pills, sortable tables, debounce,
lazy rendering, the item drawer and the Alchemy/Tailoring + Shadow Priest highlights.

Python checks run everywhere. When node is available the real page JS runs against a stub DOM (unpack
round trip on the real payload, numeric-aware sorting, gold-text sort keys, budget filter, 150 ms
debounce). When node and google-chrome are both available, the generated index.html is loaded headless
over a local HTTP server and checked for JS errors, lazy sections, the pills and the drawer.

Run:  python3 scripts/test_dashboard_wave4.py
"""

from __future__ import annotations

import functools
import gzip
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import bnet_ah  # noqa: E402
import build_dashboard as bd  # noqa: E402
import flip_setups  # noqa: E402
import highlights  # noqa: E402
import quant_engine as qe  # noqa: E402
import test_quant_engine as tqe  # noqa: E402

NODE = shutil.which("node")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")


def real_inputs():
    d = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
    a = json.loads((ROOT / "data" / "gemini_analysis.json").read_text(encoding="utf-8"))
    sc = json.loads((ROOT / "data" / "scorecard.json").read_text(encoding="utf-8"))
    hist = bnet_ah.load_full_ah_history()
    d["quant"] = qe.refresh_track_record(qe.ensure_quant(d, history=hist, sc=sc), sc)
    qe.add_missing_records(d["quant"], d, [i for i, _n, _r in qe.RAID_CONSUMABLES], hist)
    return d, a, sc, hist


def page_payload(page: str) -> dict:
    m = re.search(r'<script id="payload" type="application/json">(.*?)</script>', page, re.S)
    return json.loads(m.group(1))


# --------------------------------------------------------------------------- payload compaction


class TestPackRoundTrip(unittest.TestCase):
    def test_generic_round_trip_shapes(self):
        cases = [
            {"rows": [{"a": 1, "b": "x", "c": None}, {"a": 2, "b": "x", "c": [1, 2]}, {"a": 3, "b": "y", "c": {"k": True}}]},
            {"q": {"1": [1, "lo", True], "2": [2, "lo", False], "3": [3, "hi", None]}},
            {"strs": ["a"] * 10 + ["b"] * 3, "const": [None] * 8, "bools": [True, False] * 5},
            {"mixed": [{"a": 1}, {"b": 2}, {"a": 3}]},  # different keys: left as plain dicts
            {"nested": [{"s": {"v": True, "t": None}}, {"s": {"v": False, "t": True}}, {"s": {"v": None, "t": None}}]},
            {"empty": [], "emptyd": {}, "num": 7.5, "neg": -3, "uni": ["5–10 PM", "×", "é"]},
        ]
        for c in cases:
            self.assertEqual(bd.unpack(json.loads(json.dumps(bd.pack(c)))), c, c)

    def test_integral_floats_become_ints(self):
        self.assertEqual(bd.pack({"x": 7.0, "y": [1.0, 2.5]}), {"x": 7, "y": [1, 2.5]})

    def test_real_payload_round_trip_and_smaller(self):
        d, _a, _sc, hist = real_inputs()
        p = bd.build_payload(d, hist, drawer_ids={"12363"})
        packed = bd.pack(p)
        self.assertEqual(bd.unpack(json.loads(bd.embed_json(packed))), json.loads(json.dumps(p)))
        raw, comp = len(json.dumps(p, separators=(",", ":"))), len(json.dumps(packed, separators=(",", ":")))
        self.assertLess(comp, raw * 0.75, (raw, comp))

    def test_payload_drops_unused_and_adds_drawer_fields(self):
        d, _a, _sc, hist = real_inputs()
        p = bd.build_payload(d, hist, drawer_ids={"12363", "999999999"})
        self.assertFalse(any("anomaly_score" in r for r in p["full_ah"]))
        self.assertTrue(all("id" in r for r in p["opp"]))
        self.assertIn("12363", p["qx"])  # tracked item rendered server-side -> drawer quant
        self.assertNotIn("999999999", p["qx"])
        self.assertTrue(set(p["qx"]).isdisjoint(p["q"]))
        self.assertIn("strategy", bd.QUANT_FIELDS)
        self.assertEqual({"src", "base", "risers", "fallers"}, set(p["movers"]["h24"]))
        self.assertIn("12363", p["h"]["items"])

    def test_signals_encoding(self):
        self.assertEqual(bd.encode_signals({"value": True, "trend": False, "reset": None}), "value:1,trend:0,reset:-")
        self.assertEqual(bd.encode_signals(None), "")


class TestTabData(unittest.TestCase):
    """Stats / More tab data leaves the page (data/tab_data.json) and round-trips to the same payload values."""

    def test_split_round_trip_and_verify(self):
        import verify
        d, a, sc, hist = real_inputs()
        inline, _ = bd.build_page(d, a, sc, hist)
        tab: dict = {}
        lazy, _ = bd.build_page(d, a, sc, hist, tab_data_out=tab)
        p_in, p_lazy = bd.unpack(page_payload(inline)), bd.unpack(page_payload(lazy))
        x = bd.unpack(json.loads(tab["json"]))
        self.assertEqual(set(x), {k for k in bd.TAB_DATA_KEYS if k in p_in})
        for k in x:
            self.assertEqual(x[k], p_in[k], k)
            self.assertNotIn(k, p_lazy)
        self.assertTrue(p_lazy["xsrc"].startswith("data/tab_data.json?v="))
        self.assertLess(len(gzip.compress(lazy.encode(), 9)), len(gzip.compress(inline.encode(), 9)) - 10_000)
        self.assertEqual(verify.tab_data_problems(lazy, tab["json"]), [])
        self.assertEqual(verify.tab_data_problems(inline, None), [])
        self.assertTrue(verify.tab_data_problems(lazy, None))
        self.assertTrue(any("stale" in p for p in verify.tab_data_problems(lazy, tab["json"] + " ")))


class TestDrawerHistory(unittest.TestCase):
    def test_series_are_observed_values(self):
        hist = tqe.build_history(5, lambda i: 1000 + 10 * i, iid=501)
        h = bd.drawer_history(hist, ["501", "777"])
        self.assertEqual(len(h["dates"]), 5)
        first, med, mn, run_idx, run_min = h["items"]["501"]
        self.assertEqual(first, 0)
        self.assertEqual(med, [p["median"] for p in bnet_ah.get_item_history(hist, 501)])
        self.assertEqual(mn, [p["min"] for p in bnet_ah.get_item_history(hist, 501)])
        self.assertNotIn("777", h["items"])  # no observations -> nothing shipped
        self.assertEqual(bd.drawer_history({}, ["501"]), {"dates": [], "runs": [], "items": {}})


# --------------------------------------------------------------------------- page structure


class TestPageStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d, a, sc, hist = real_inputs()
        cls.page, cls.drawer = bd.build_page(d, a, sc, hist, track=flip_setups.proven_table())  # picks render as PROVEN (gate: own tests)
        cls.d = d

    def test_budget_pills_default_250_and_documented(self):
        self.assertIn('id="budget-bar"', self.page)
        for g in ("50", "100", "250", "500", "0"):
            self.assertIn(f'data-budget="{g}"', self.page)
        self.assertRegex(self.page, r'role="radio" data-budget="250" aria-checked="true" class="active"')
        self.assertIn("per suggested qty/lot", self.page)
        self.assertIn('BUDGET_KEY = "fahd_budget_g"', bd.JS)
        self.assertIn("localStorage.setItem(BUDGET_KEY", bd.JS)

    def test_rows_carry_cost_sort_and_drawer_attrs(self):
        self.assertRegex(self.page, r'<tr class="has-ev" data-iid="\d+" data-name="[^"]*" data-cost="\d+"')
        self.assertIn('class="data bb sortable static-sort" data-budget="overnight"', self.page)

    def test_plan_cards_compact_ordered_and_summarised(self):
        plays = re.search(r'<section id="plays".*?</section>', self.page, re.S).group(0)
        cards = re.findall(r'<article class="action.*?</article>', plays, re.S)
        if not cards:
            self.skipTest("no plan cards in this snapshot")
        # display order only: clean picks first, then trap-warned / blocked ones (which keep their visible chip)
        warned = ['class="badge warning"' in c or 'class="badge critical"' in c for c in cards]
        self.assertEqual(warned, sorted(warned))
        for c in cards:
            self.assertIn('<dt data-k="buy_at_or_under">Buy ≤</dt>', c)
            self.assertIn('<dt data-k="relist_at">Relist</dt>', c)
            self.assertIn('class="profit"', c)
            self.assertEqual(c.count('class="pc-when"'), 1, "size + windows on one muted line")
            # every card's net goes through the coin formatter (green "+" / red, g/s/c units), whatever its data source
            prof = re.search(r'<dd class="profit">(<b[^>]*>)(.*?)</b>', c).group(1, 2)
            if 'data-nu="' in c or re.search(r"\d", re.sub(r"<[^>]+>", "", prof[1])):
                self.assertRegex(prof[0], r'^<b class="(pos|neg)( sz-net)?">$')
                self.assertRegex(prof[1], r'^[+-]\d[\d,]*<i class="c[gsc]">')
            self.assertRegex(re.sub(r"<[^>]+>", "", re.search(r'<p class="pc-when".*?</p>', c, re.S).group(0)), r"^Buy ")
        if 'data-nu="' in plays:
            self.assertRegex(plays, r'<p class="plan-sum" id="plan-sum">Spend ~[\d.,]+g of your \d+g → about [+-]?[\d.,]+g net after the 5% cut</p>')
        self.assertIn('<nav class="more-hint"', plays)
        # Buy before bed: rows already in the plan are tagged and listed after the others
        on = re.search(r'<section id="overnight".*?</section>', self.page, re.S).group(0)
        rows = re.findall(r'<tr class="has-ev".*?</tr>', on, re.S)
        tags = ["in-plan" in r for r in rows]
        self.assertEqual(tags, sorted(tags))
        for r in rows:  # Buy before bed net: the same coin formatter, green/red
            self.assertRegex(r, r'class="num bb-net (pos|neg)"[^>]*><b>[+-]\d[\d,]*<i class="c[gsc]">')

    def test_stale_banner_is_one_line_and_names_non_crafting_sections(self):
        craft = ["crafting.alchemy", "crafting.tailoring", "crafting.cooking"]
        h = bd.render_stale(craft)
        self.assertTrue(h.startswith('<details class="stale"><summary title="'), h)
        self.assertIn("Crafting data is from the previous scan", h)
        self.assertIn("not used for flips", h)
        for s in craft:  # full list kept (title + expandable details)
            self.assertEqual(h.count(s), 2)
        h = bd.render_stale(["deals", "crafting.alchemy"])
        self.assertTrue(h.startswith('<p class="stale stale-hi" role="status"'), h)
        self.assertIn("Previous-scan data reused for: deals + 1 crafting list (not used for flips)</p>", h)
        self.assertEqual(bd.render_stale([]), "")
        stale = self.d.get("stale_sections") or []
        self.assertEqual('class="stale' in self.page, bool(stale))
        for s in stale:
            self.assertIn(s, self.page)

    def test_short_windows(self):
        sw = bd.short_win
        self.assertEqual(sw("Tue 9:00 AM-12:00 PM CT"), "Tue 9 AM–noon")
        self.assertEqual(sw("10:00 PM-2:00 AM CT"), "10 PM–2 AM")
        self.assertEqual(sw("Now (late night)"), "now")
        self.assertEqual(sw("7:30 PM-12:00 AM CT"), "7:30 PM–midnight")
        self.assertIn('id="sc-strategy"', self.page)
        self.assertRegex(self.page, r'<table class="data sortable static-sort" id="sc-strategy">')
        self.assertIn('class="dr-open"', self.page)
        self.assertIn('aria-controls="drawer"', self.page)

    def test_drawer_markup_and_js(self):
        self.assertIn('<aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-labelledby="dr-title" hidden', self.page)
        self.assertIn('id="dr-close" aria-label="Close item details (Esc)"', self.page)
        for needle in ('e.key === "Escape"', "function chartSVG(", "View data table", "Net after 5% AH cut",
                       "Strategy win rate", "Intraday CT spread", "Bollinger mid / bands", "Confidence band"):
            self.assertIn(needle, bd.JS)
        # identity, not JS re-rounding: displayed round(sell*0.95) is net + buy
        self.assertIn("gold(tg.net + tg.buy)", bd.JS)

    def test_drawer_history_file_shape(self):
        self.assertEqual(set(self.drawer), {"dates", "runs", "items", "fd"})
        p = page_payload(self.page)
        self.assertTrue(p["hsrc"].startswith("data/drawer_history.json?v="))
        self.assertEqual(p["hn"], len(self.drawer["items"]))
        self.assertNotIn("h", p)

    def test_lazy_and_debounce_wiring(self):
        js = bd.JS
        self.assertIn("SEARCH_DEBOUNCE_MS = 150", js)
        self.assertIn("IntersectionObserver", js)
        self.assertIn('rootMargin: "600px 0px"', js)
        self.assertIn("requestIdleCallback", js)  # safe fallback renders the rest when idle
        for sec in ("full-ah", "opportunity-radar", "deals"):
            self.assertIn(f'whenVisible("{sec}"', js)
        for sec in ("cycles", "charts", "crafts", "movers"):  # Stats / More: rendered once data/tab_data.json is in
            self.assertIn(f'whenData("{sec}"', js)
        self.assertIn('lazyQueue.findIndex(q => shown(q.el))', js)  # the idle fallback only renders the open tab
        self.assertNotIn(f'<script src="{bd.CHART_JS}"', self.page)  # Chart.js is loaded on demand
        self.assertIn(bd.CHART_JS, self.page)
        self.assertNotRegex(js, r'addEventListener\("input", e => \{ \w+State\.q')  # no undebounced search
        self.assertIn("content-visibility:auto", self.page)

    def test_lazy_evidence_cards(self):
        self.assertRegex(self.page, r'<details class="ev" data-ev-iid="\d+"><summary>')
        self.assertIn('matches("details.ev[data-ev-iid]")', bd.JS)

    def panel(self, key: str) -> str:
        return re.search(rf'<div class="panel" id="{key}" role="tabpanel".*?(?=<div class="panel"|</main>)', self.page, re.S).group(0)

    def test_highlights_section(self):
        # crafting is not a flip: it lives in the More tab, after the plan and the overnight picks
        more = self.panel("more")
        self.assertIn('id="highlights"', more)
        self.assertIn("Alchemy 300 / Tailoring 240 crafting arbitrage", more)
        self.assertIn('id="consumables"', self.panel("stats"))
        self.assertIn("Shadow Priest raid-night consumable cycle", self.panel("stats"))
        self.assertLess(self.page.index('id="overnight"'), self.page.index('id="highlights"'))

    def test_hero_then_tabs(self):
        p = self.page
        self.assertLess(p.index('<section id="plays" class="plan"'), p.index('<section id="overnight"'))
        self.assertLess(p.index('<section id="overnight"'), p.index('role="tablist"'))
        tabs = re.findall(r'<button type="button" role="tab" id="t-(\w+)" aria-controls="(\w+)" aria-selected="(true|false)"', p)
        self.assertEqual([(t, c) for t, c, _ in tabs], [(k, k) for k in ("flips", "traps", "watch", "stats", "profits", "community", "more")])
        self.assertEqual([sel for _t, _c, sel in tabs], ["true", "false", "false", "false", "false", "false", "false"])
        for key, secs in (("flips", ("market", "full-ah", "opportunity-radar", "deals", "flip-list")),
                          ("traps", ("trap-shield", "audit")), ("watch", ("my-watchlist", "flip-tracker", "watchlist")),
                          ("stats", ("scorecard", "backtest", "cycles", "consumables", "charts", "movers")),
                          ("more", ("brief", "highlights", "crafts", "patterns", "capital", "pipeline"))):
            pane = self.panel(key)
            self.assertIn(f'aria-labelledby="t-{key}"' + ("" if key == "flips" else " hidden"), pane)
            for sec in secs:
                self.assertIn(f'id="{sec}"', pane, (key, sec))
        for needle in ('TAB_KEY = "fahd_tab_v1"', 'addEventListener("hashchange", fromHash)', 'k = e.key, n = k === "ArrowRight" ? i + 1'):
            self.assertIn(needle, bd.JS)
        self.assertNotIn('class="quicknav"', p)  # the 17 jump pills are replaced by the tabs
        self.assertNotIn('class="kpis"', p)

    def test_inline_scripts_and_size(self):
        scripts = re.findall(r"<script>(.*?)</script>", self.page, re.S)
        self.assertEqual(len(scripts), 2)
        self.assertIn("fahd_gh_pat", scripts[0])
        raw = len(self.page.encode())
        self.assertLess(raw, 503251)  # Wave 3 page was 503,251 bytes
        # Wave 3: 98,463 gz; Wave 5: ~101,900 gz. Wave 6 adds ~15 KB gz of page JS (My Watchlist + Auctionator
        # export, flip P&L tracker, drawer heatmap/keyboard chart), kept inline so the page stays self-contained.
        self.assertLess(len(gzip.compress(self.page.encode(), 9)), 120_000)

    def test_minify_keeps_newlines_and_drops_comment_lines(self):
        src = "  a();\n\n  /* note */\n  (b)();\n"
        self.assertEqual(bd.minify_js(src), "a();\n(b)();")


# --------------------------------------------------------------------------- highlights logic


class TestHighlights(unittest.TestCase):
    def test_crafting_arbitrage_ranks_liquid_profitable_with_real_numbers(self):
        latest = {"crafting": {
            "alchemy": [
                {"recipe_name": "Big", "item": {"item_id": 1, "name": "Big"}, "cost": 1000, "unit_value": 5000, "profit": 3750, "sold_per_day": 0.2, "crafted_quantity": 1},
                {"recipe_name": "Good", "item": {"item_id": 2, "name": "Good"}, "cost": 1000, "unit_value": 2000, "profit": 900, "sold_per_day": 50, "crafted_quantity": 1},
                {"recipe_name": "Loss", "item": {"item_id": 3, "name": "Loss"}, "cost": 1000, "unit_value": 900, "profit": -145, "sold_per_day": 80, "crafted_quantity": 1},
                {"recipe_name": "Pair", "item": {"item_id": 4, "name": "Pair"}, "cost": 500, "unit_value": 400, "profit": 260, "sold_per_day": 5, "crafted_quantity": 2},
            ],
            "tailoring": [],
        }}
        out = highlights.crafting_arbitrage(latest, {"2": {}})
        alch, tail = out
        self.assertEqual((alch["prof"], alch["skill"], tail["prof"], tail["skill"]), ("Alchemy", 300, "Tailoring", 240))
        self.assertEqual([r["recipe"] for r in alch["rows"]], ["Good", "Pair"])  # slow seller excluded, loss excluded
        good = alch["rows"][0]
        self.assertEqual((good["profit"], good["cost"], good["roi_pct"], good["has_quant"]), (900, 1000, 90.0, True))
        self.assertEqual(alch["rows"][1]["value"], 800)  # unit value x crafted quantity
        self.assertEqual(alch["n_profitable"], 3)
        self.assertEqual(tail["rows"], [])

    def test_raid_consumables_windows_only_with_samples(self):
        base = {"name": "Flask of Supreme Power", "cur": 200000, "med7": 190000, "n7": 7}
        no = dict(base, intraday={"src": None, "late": {"avg": None, "n": 0}, "prime": {"avg": None, "n": 2, "label": "5–10 PM"}, "late_vs_prime_pct": None})
        dip = dict(base, intraday={"src": "runs", "late": {"avg": 180000, "n": 4}, "prime": {"avg": 200000, "n": 5, "label": "5–10 PM"}, "late_vs_prime_pct": -10.0})
        tiny = dict(base, intraday={"src": "runs", "late": {"avg": 198000, "n": 4}, "prime": {"avg": 200000, "n": 5, "label": "5–10 PM"}, "late_vs_prime_pct": -1.0})
        self.assertIsNone(highlights.raid_consumables({"13512": no})[0]["buy_window"])
        e = highlights.raid_consumables({"13512": dip})[0]
        self.assertEqual((e["buy_window"], e["sell_window"]), (highlights.LATE_LABEL, highlights.PRIME_LABEL))
        self.assertEqual(e["spread_pct"], 11.1)
        self.assertIn("clears the 5% AH cut", e["verdict"])
        t = highlights.raid_consumables({"13512": tiny})[0]
        self.assertIn("don't flip", t["verdict"])
        self.assertEqual(highlights.raid_consumables({}), [])
        self.assertIn("Demonic Rune", highlights.missing_raid_consumables({}))
        self.assertAlmostEqual(highlights.CUT_BREAKEVEN_PCT, 5.26, places=2)

    def test_quant_records_for_observed_consumables_only(self):
        hist = tqe.build_history(8, lambda i: 9000 + i, iid=13454)
        q = qe.build_quant(tqe.mini_latest(), hist, {})
        self.assertIn("13454", q["items"])  # observed -> record
        self.assertEqual(q["items"]["13454"]["strategy"], "Other")
        self.assertNotIn("12662", q["items"])  # never observed -> no invented record
        q2 = {"items": {}, "strategies": {}}
        self.assertEqual(qe.add_missing_records(q2, tqe.mini_latest(), [13454, 12662], hist), ["13454"])

    def test_normalize_targets_matches_display(self):
        q = {"items": {"1": {"targets": {"buy": 4000, "sell": 14934, "net": 10188, "roi_pct": 254.7}}}}
        t = qe.normalize_targets(q)["items"]["1"]["targets"]
        self.assertEqual(t["net"], int(round(14934 * 0.95)) - 4000)
        self.assertEqual(t["roi_pct"], round(t["net"] / 4000 * 100, 1))


# --------------------------------------------------------------------------- page JS in node (stub DOM)

STUB = r"""
"use strict";
const fs = require("fs");
const SRC = fs.readFileSync(process.argv[2], "utf8");
const PAYLOAD = fs.readFileSync(process.argv[3], "utf8");
let timers = [], tid = 0, now = 0;
global.setTimeout = (fn, ms) => { const id = ++tid; timers.push({id, fn, at: now + (ms || 0)}); return id; };
global.clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
function advance(ms){ now += ms; const due = timers.filter(t => t.at <= now).sort((a, b) => a.at - b.at); timers = timers.filter(t => t.at > now); due.forEach(t => t.fn()); }
const store = new Map();
global.localStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)};
global.window = {addEventListener(){}, getSelection: () => ""};
global.document = {readyState: "loading", getElementById: id => id === "payload" ? {textContent: PAYLOAD} : null,
  querySelectorAll: () => [], querySelector: () => null, addEventListener(){}, body: {classList: {add(){}, remove(){}}}};
eval(SRC);
const F = window.__fahd;
const out = {};
out.unpacked = F.unpack(JSON.parse(PAYLOAD));
out.sortNums = [3, null, 1, undefined, 2].sort((a, b) => F.cmpVals(a, b, "asc"));
out.sortNumsDesc = [3, null, 1, 2].sort((a, b) => F.cmpVals(a, b, "desc"));
out.sortStr = ["Item 10", "item 9", "Item 1"].sort((a, b) => F.cmpVals(a, b, "asc"));
const td = t => ({dataset: {}, textContent: t});
out.keys = ["1,234g 05s", "-2g 10s", "45s 07c", "12c", "+16s 80c", "12.5%", "×20", "—", "2026-12-27", "Flask"].map(t => F.cellKey(td(t)));
out.keyV = F.cellKey({dataset: {v: "4.25"}, textContent: "whatever"});
F.setBudget(50, true);
out.b50 = [F.overBudget(500000), F.overBudget(500001), F.overBudget(null), store.get("fahd_budget_g")];
F.setBudget(0, true);
out.bAll = F.overBudget(1e12);
let calls = 0, last = null;
const deb = F.debounce(v => { calls++; last = v; }, 150);
deb("f"); deb("fl"); deb("fla"); advance(149); out.debMid = calls; advance(1); out.debAfter = [calls, last];
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "node not available")
class TestPageJsInNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d, a, sc, hist = real_inputs()
        cls.page, _ = bd.build_page(d, a, sc, hist)
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        scripts = re.findall(r"<script>(.*?)</script>", cls.page, re.S)
        (tmp / "page.js").write_text(scripts[1], encoding="utf-8")
        m = re.search(r'<script id="payload" type="application/json">(.*?)</script>', cls.page, re.S)
        (tmp / "payload.json").write_text(m.group(1), encoding="utf-8")
        (tmp / "stub.js").write_text(STUB, encoding="utf-8")
        r = subprocess.run([NODE, str(tmp / "stub.js"), str(tmp / "page.js"), str(tmp / "payload.json")],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise AssertionError(r.stderr)
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])
        cls.payload = bd.build_payload(d, hist, set(re.findall(r'data-(?:ev-)?iid="(\d+)"', cls.page)))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_js_unpack_matches_python_payload(self):
        expected = json.loads(json.dumps(self.payload))
        expected.pop("h")
        expected.pop("fd")
        got = self.out["unpacked"]
        got.pop("hsrc")
        got.pop("hn")
        if "hmsrc" in got:
            hmsrc = got.pop("hmsrc")
            self.assertIsInstance(hmsrc, str)
            self.assertTrue(hmsrc.startswith("data/hourly_heatmap.json?v="), hmsrc)
        self.assertEqual(got, expected)

    def test_numeric_aware_sort_missing_last(self):
        self.assertEqual(self.out["sortNums"][:3], [1, 2, 3])
        self.assertEqual(self.out["sortNumsDesc"], [3, 2, 1, None])
        self.assertEqual(self.out["sortStr"], ["Item 1", "item 9", "Item 10"])

    def test_gold_text_sort_keys(self):
        self.assertEqual(self.out["keys"], [12340500, -21000, 4507, 12, 1680, 12.5, 20, None, "2026-12-27", "flask"])
        self.assertEqual(self.out["keyV"], 4.25)

    def test_budget_filter_copper_and_persistence(self):
        self.assertEqual(self.out["b50"], [False, True, False, "50"])
        self.assertFalse(self.out["bAll"])

    def test_debounce_150ms(self):
        self.assertEqual(self.out["debMid"], 0)
        self.assertEqual(self.out["debAfter"], [1, "fla"])


# --------------------------------------------------------------------------- headless Chrome smoke test

CDP = r"""
const { spawn } = require("node:child_process");
(async () => {
const port = 9300 + Math.floor(Math.random() * 600);
const chrome = spawn(process.argv[3], ["--headless=new", "--no-sandbox", "--disable-gpu", "--remote-debugging-port=" + port, "about:blank"], {stdio: "ignore"});
const sleep = ms => new Promise(r => setTimeout(r, ms));
let list;
for (let i = 0; i < 75; i++) { try { list = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json(); if (list.length) break; } catch (e) {} await sleep(200); }
const ws = new WebSocket(list.find(t => t.type === "page").webSocketDebuggerUrl);
await new Promise(r => ws.onopen = r);
let id = 0; const pend = new Map(); const errors = [];
ws.onmessage = e => { const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); }
  if (m.method === "Runtime.exceptionThrown") errors.push(m.params.exceptionDetails.exception ? m.params.exceptionDetails.exception.description : m.params.exceptionDetails.text);
  if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") errors.push(m.params.args.map(a => a.value || a.description).join(" "));
};
const send = (method, params) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({id: i, method, params: params || {}})); });
const ev = async x => (await send("Runtime.evaluate", {expression: x, awaitPromise: true, returnByValue: true})).result.result.value;
await send("Runtime.enable"); await send("Page.enable");
await send("Page.navigate", {url: process.argv[2]});
await sleep(300);
const out = {};
out.early = await ev('({fah: document.querySelectorAll("#fah-table tbody tr").length, chart: typeof window.Chart})');
await sleep(1200);
out.pill = await ev('(() => { document.querySelector(\'#budget-bar button[data-budget="50"]\').click(); return [document.querySelector("#budget-bar button.active").textContent, localStorage.getItem("fahd_budget_g")]; })()');
await ev('document.getElementById("full-ah").scrollIntoView()'); await sleep(600);
out.fah = await ev('document.querySelectorAll("#fah-table tbody tr").length');
out.drawer = await ev('(async () => { document.querySelector("#fah-table .dr-open").click(); await new Promise(r => setTimeout(r, 900)); const d = document.getElementById("drawer"); const o = {open: !d.hidden, svg: !!d.querySelector(".dr-chart svg"), grid: d.querySelectorAll(".dr-grid > div").length}; document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true})); o.closed = d.hidden; return o; })()');
out.tabs = await ev(`(async () => { const sleep = ms => new Promise(r => setTimeout(r, ms));
  const before = {fetched: performance.getEntriesByType("resource").some(e => /tab_data\\.json/.test(e.name)), cycles: document.querySelectorAll("#cycle-table tbody tr").length};
  const t = document.getElementById("t-traps"); t.focus(); t.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowRight", bubbles: true}));
  t.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowRight", bubbles: true}));
  const st = document.getElementById("t-stats"), sel = st.getAttribute("aria-selected"), focus = document.activeElement.id;
  document.getElementById("cycles").scrollIntoView(); await sleep(1500);
  return {before: before, sel: sel, focus: focus, hidden: document.getElementById("stats").hidden, flipsHidden: document.getElementById("flips").hidden,
    cycles: document.querySelectorAll("#cycle-table tbody tr").length, hash: location.hash, saved: localStorage.getItem("fahd_tab_v1")}; })()`);
await send("Page.reload"); await sleep(1500);
out.restored = await ev('document.getElementById("t-stats").getAttribute("aria-selected")');
await send("Page.navigate", {url: process.argv[2] + "#trap-shield"}); await sleep(1500);
out.deep = await ev('({traps: document.getElementById("traps").hidden, sel: document.getElementById("t-traps").getAttribute("aria-selected")})');
out.errors = errors;
console.log(JSON.stringify(out));
ws.close(); chrome.kill(); process.exit(0);
})().catch(e => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(NODE and CHROME, "node + headless chrome not available")
class TestHeadlessChrome(unittest.TestCase):
    def test_page_loads_without_js_errors_and_drawer_works(self):
        d, a, sc, hist = real_inputs()
        tab: dict = {}
        page, drawer = bd.build_page(d, a, sc, hist, tab_data_out=tab)  # as main() builds it: Stats / More data in a side file
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "index.html").write_text(page, encoding="utf-8")
            (tmp / "data").mkdir()
            (tmp / "data" / bd.DRAWER_HISTORY_NAME).write_text(json.dumps(drawer), encoding="utf-8")
            (tmp / "data" / bd.TAB_DATA_NAME).write_text(tab["json"], encoding="utf-8")
            (tmp / "cdp.js").write_text(CDP, encoding="utf-8")
            handler = functools.partial(QuietHandler, directory=str(tmp))
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                r = subprocess.run([NODE, str(tmp / "cdp.js"), f"http://127.0.0.1:{srv.server_port}/index.html", CHROME],
                                   capture_output=True, text=True, timeout=120)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(o["errors"], [])
        self.assertEqual(o["early"], {"fah": 1, "chart": "undefined"})  # lazy: placeholder row, no Chart.js yet
        self.assertEqual(o["pill"], ["50g", "50"])  # the Bankroll pills
        self.assertGreater(o["fah"], 1)
        self.assertEqual(o["drawer"]["open"], True)
        self.assertTrue(o["drawer"]["svg"])
        self.assertGreater(o["drawer"]["grid"], 10)
        self.assertTrue(o["drawer"]["closed"])
        tb = o["tabs"]
        self.assertEqual(tb["before"], {"fetched": False, "cycles": 1}, "Stats data is not fetched until the tab is used")
        self.assertEqual((tb["sel"], tb["focus"], tb["hidden"], tb["flipsHidden"]), ("true", "t-stats", False, True))  # arrow keys
        self.assertGreater(tb["cycles"], 1)  # rendered from data/tab_data.json
        self.assertEqual((tb["hash"], tb["saved"]), ("#stats", "stats"))
        self.assertEqual(o["restored"], "true", "the open tab is remembered")
        self.assertEqual(o["deep"], {"traps": False, "sel": "true"}, "#section deep links open their tab")


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    unittest.main()
