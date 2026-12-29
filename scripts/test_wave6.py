#!/usr/bin/env python3
"""Offline tests for Wave 6 (no network: Forever AH / Battle.net are faked, Gemini and its CLIs are never called).

Covers: the CT weekday x hour heatmap aggregates written by fetch_ah_data (math, CT/DST bucketing, reuse together
with the Wave 5 hourly cache across three fake runs, no extra requests), the page sections / payload / verify.py
checks, and -- when node is available -- the real page JS: integer-copper gold parsing, the Auctionator shopping
list string (format checked against Auctionator's Source/Shopping/ImportExport.lua and Source/Search/Advanced.lua),
the flip P&L math, backup validation, HTML escaping and the heatmap grid, run under four localStorage states
(working, corrupt JSON, blocked, full). When node and google-chrome are both available, the built page is
smoke-tested headless at 1280 / 884 / 390 / 344 px wide (desktop, foldable inner + cover screen, phone).

Run:  python3 scripts/test_wave6.py
"""

from __future__ import annotations

import functools
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as bd  # noqa: E402
import fetch_ah_data as fad  # noqa: E402
import test_dashboard_wave4 as tw4  # noqa: E402
import test_wave5 as tw5  # noqa: E402
import verify  # noqa: E402

NODE = shutil.which("node")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
UTC = timezone.utc


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def hourly_points(start: datetime, hours: int, price=lambda dt: 1000) -> list[dict]:
    return [{"ts": iso(start + timedelta(hours=h)), "p10_unit": price(start + timedelta(hours=h)), "min_unit": 1,
             "median_unit": 1} for h in range(hours)]


# --------------------------------------------------------------------------- fetch: heatmap aggregates


class TestHeatmapMath(unittest.TestCase):
    def test_cells_are_ct_weekday_hour_means_with_counts(self):
        # Mon 2026-12-21 06:00 UTC = Mon 00:00 CST; 14 days of hourly points, price = 1000 + CT hour
        start = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
        pts = hourly_points(start, 14 * 24, lambda dt: 1000 + dt.astimezone(fad.CT).hour)
        hm = fad.hourly_heatmap(pts, "2027-01-04T06:00:00Z")
        self.assertEqual((len(hm["a"]), len(hm["n"]), len(hm["ha"]), len(hm["hn"])), (168, 168, 24, 24))
        self.assertEqual(set(hm["n"]), {2})  # every weekday/hour seen exactly twice in 14 days
        self.assertEqual(hm["a"][0 * 24 + 0], 1000)  # Mon 00 CT
        self.assertEqual(hm["a"][1 * 24 + 22], 1022)  # Tue 22 CT
        self.assertEqual(hm["ha"][9], 1009)
        self.assertEqual(hm["hn"][9], 14)
        self.assertEqual(hm["pts"], 336)
        self.assertEqual((hm["t0"], hm["f"]), ("2026-12-21T06:00:00Z", "2027-01-04T06:00:00Z"))
        self.assertEqual(hm["med"], 1012)  # percentile 0.5 of 336 points = 1011.5 -> round() -> 1012

    def test_fewer_than_24_points_and_bad_points(self):
        start = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
        self.assertIsNone(fad.hourly_heatmap(hourly_points(start, 23), "x"))
        pts = hourly_points(start, 30) + [{"ts": "bad", "p10_unit": 5}, {"ts": iso(start), "p10_unit": 0, "min_unit": 0, "median_unit": 0}]
        self.assertEqual(fad.hourly_heatmap(pts, "x")["pts"], 30)

    def test_dst_switch_buckets_by_local_ct_hour(self):
        # 2026-03-08: CST -> CDT at 2 AM local. 07:00 UTC = 1 AM CST, 08:00 UTC = 3 AM CDT (Sun)
        start = datetime(2026, 3, 7, 6, 0, tzinfo=UTC)
        hm = fad.hourly_heatmap(hourly_points(start, 48), "x")
        sun = 6 * 24
        self.assertEqual(hm["n"][sun + 1], 1)
        self.assertEqual(hm["n"][sun + 2], 0)  # 2 AM does not exist that night
        self.assertEqual(hm["n"][sun + 3], 1)


class TestHeatmapCacheRules(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
        self.pts = hourly_points(start, 48)

    def test_fresh_cached_and_dropped(self):
        fresh_at, old_at = "2026-12-28T04:00:00Z", "2026-12-27T20:00:00Z"
        cms = {
            "1": {"resolution": "hour", "source": fad.HOURLY_SOURCE, "fetched_at": fresh_at},
            "2": {"resolution": "hour", "source": fad.HOURLY_CACHED_SOURCE, "fetched_at": old_at},
            "3": {"resolution": "hour", "source": fad.HOURLY_CACHED_SOURCE, "fetched_at": old_at},
            "4": {"resolution": "day"},
        }
        prev_entry = fad.hourly_heatmap(self.pts, old_at)
        prev = {"version": 1, "items": {
            "1": dict(prev_entry), "2": dict(prev_entry), "3": dict(prev_entry, f="2026-12-26T00:00:00Z"),
            "4": dict(prev_entry), "9": dict(prev_entry)}}
        out = fad.update_hourly_heatmaps(prev, {1: self.pts, 5: None}, cms)
        self.assertEqual(list(out["items"]), ["1", "2"])
        self.assertEqual(out["items"]["1"]["f"], fresh_at)  # refetched this run
        self.assertEqual(out["items"]["2"]["f"], old_at)  # same fetch as its cached cycle metric: kept
        # "3": the previous entry belongs to an older fetch than the cached metric -> dropped (never older data)

    def test_malformed_or_other_version_previous_file_is_ignored(self):
        cms = {"2": {"resolution": "hour", "source": fad.HOURLY_CACHED_SOURCE, "fetched_at": "t"}}
        good = fad.hourly_heatmap(self.pts, "t")
        for prev in (None, [], {"version": 2, "items": {"2": good}}, {"version": 1, "items": {"2": dict(good, a=[1, 2])}},
                     {"version": 1, "items": {"2": "x"}}, {"version": 1, "items": []}):
            self.assertEqual(fad.update_hourly_heatmaps(prev, {}, cms)["items"], {}, prev)
        self.assertIn("2", fad.update_hourly_heatmaps({"version": 1, "items": {"2": good}}, {}, cms)["items"])


class TestHeatmapAcrossRuns(unittest.TestCase):
    """Three fake runs sharing one data dir (the Wave 5 harness): the heatmap follows the hourly cache."""

    def test_written_reused_and_refreshed_without_extra_requests(self):
        runner = tw5.TestRunsShareHourlyCache()
        now1 = datetime(2026, 12, 28, 4, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655, "Marefoil": 1001, "Demonsage": 1002, "Death Lotus": 1003}))
            out1, r1, hist1, _ = runner._run(tmp, {}, now1)
            hm1 = json.loads((tmp / fad.HEATMAP_NAME).read_text())
            hourly1 = runner.hourly_ids(r1.urls)
            self.assertEqual(hm1["version"], 1)
            self.assertEqual({int(k) for k in hm1["items"]}, {i for i in hourly1 if out1["cycle_metrics"].get(str(i), {}).get("resolution") == "hour"})
            e = hm1["items"]["13444"]
            self.assertEqual(e["f"], iso(now1))
            self.assertEqual(sum(e["n"]), e["pts"])
            self.assertEqual(sum(e["hn"]), e["pts"])
            self.assertEqual(e["f"], out1["cycle_metrics"]["13444"]["fetched_at"])

            out2, r2, hist2, _ = runner._run(tmp, hist1, now1 + timedelta(hours=3))
            hm2 = json.loads((tmp / fad.HEATMAP_NAME).read_text())
            self.assertFalse(hourly1 & runner.hourly_ids(r2.urls), "no hourly refetch for cached items")
            self.assertEqual(out2["cycle_metrics"]["13444"]["source"], fad.HOURLY_CACHED_SOURCE)
            self.assertEqual(hm2["items"]["13444"], e, "cached hourly metric keeps its heatmap entry unchanged")
            self.assertEqual(len(r1.urls) >= len(r2.urls), True)

            out3, r3, _h3, _ = runner._run(tmp, hist2, now1 + timedelta(hours=20))
            hm3 = json.loads((tmp / fad.HEATMAP_NAME).read_text())
            self.assertEqual(out3["cycle_metrics"]["13444"]["source"], fad.HOURLY_SOURCE)
            self.assertEqual(hm3["items"]["13444"]["f"], iso(now1 + timedelta(hours=20)))
            for k, entry in hm3["items"].items():
                self.assertEqual(entry["f"], out3["cycle_metrics"][k]["fetched_at"])
            self.assertFalse(verify.heatmap_problems(hm3))

    def test_heatmap_write_failure_never_fails_the_run(self):
        runner = tw5.TestRunsShareHourlyCache()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "ids.json").write_text(json.dumps({"Heavy Thorium Bar": 12655}))
            with mock.patch.object(fad, "write_hourly_heatmaps", side_effect=OSError("disk full")):
                out, _r, _h, _ = runner._run(tmp, {}, datetime(2026, 12, 28, 4, 0, tzinfo=UTC))
            self.assertEqual(out["stale_sections"], [])


# --------------------------------------------------------------------------- build + verify


def synthetic_heatmap(item_id: int) -> dict:
    start = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
    pts = hourly_points(start, 14 * 24 - 5, lambda dt: 300000 + 4000 * (dt.astimezone(fad.CT).hour in (22, 23, 0, 1)) - 3000 * (dt.astimezone(fad.CT).weekday() == 6))
    return {"version": 1, "tz": "America/Chicago", "price": "test", "items": {str(item_id): fad.hourly_heatmap(pts, "2026-12-28T04:00:00Z")}}


class TestBuildAndVerify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d, cls.a, cls.sc, cls.hist = tw4.real_inputs()

    def build(self, heatmap: dict | None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hourly_heatmap.json"
            if heatmap is not None:
                path.write_text(json.dumps(heatmap))
            with mock.patch.object(bd, "HEATMAP_PATH", path):
                return bd.build_page(self.d, self.a, self.sc, self.hist)[0]

    def test_sections_nav_and_names(self):
        page = self.build(None)
        watch = re.search(r'<div class="panel" id="watch" role="tabpanel".*?(?=<div class="panel"|</main>)', page, re.S).group(0)  # the Watchlist tab
        self.assertIn('<button type="button" role="tab" id="t-watch" aria-controls="watch"', page)
        for needle in ('id="my-watchlist"', 'id="flip-tracker"', 'id="watchlist"', 'href="#my-watchlist"'):
            self.assertIn(needle, watch)
        for needle in ("Tracked Watchlist", "My Watchlist", "Flip P&amp;L Tracker", "manual records",
                       "Copy Auctionator shopping list", "nothing here buys, posts or bids"):
            self.assertIn(needle, page)
        self.assertNotIn('"hmsrc":', page, "no heatmap pointer until the fetch step has written the file")

    def test_heatmap_pointer_only_when_file_has_items(self):
        self.assertNotIn('"hmsrc":', self.build({"version": 1, "items": {}}))
        page = self.build(synthetic_heatmap(14342))
        self.assertIn('"hmsrc":"data/hourly_heatmap.json?v=', page)

    def test_craft_output_name_only_for_transmutes(self):
        p = bd.build_payload(self.d, None)
        outs = [r for r in p["crafts"] if r.get("out")]
        self.assertTrue(outs)
        self.assertTrue(all(r["out"] != r["recipe"] for r in outs))
        self.assertTrue(any(r["recipe"].startswith("Transmute") for r in outs))

    def test_page_size_budget(self):
        page = self.build(None)
        js = re.findall(r"<script>(.*?)</script>", page, re.S)[1]
        self.assertLess(len(js), 100_000, "page JS budget")
        self.assertLess(len(page.encode()), 460_000, "index.html budget")

    def test_verify_heatmap_checks(self):
        good = synthetic_heatmap(14342)
        self.assertEqual(verify.heatmap_problems(good), [])
        e = good["items"]["14342"]
        bad_cases = [
            {"version": 2, "items": {}},
            {"version": 1, "items": {"x": e}},
            {"version": 1, "items": {"1": dict(e, a=e["a"][:-1])}},
            {"version": 1, "items": {"1": dict(e, n=[-1] + e["n"][1:])}},
            {"version": 1, "items": {"1": dict(e, a=[0] + e["a"][1:])}},  # price without... n>0 but a=0
            {"version": 1, "items": {"1": dict(e, pts=e["pts"] + 1)}},
            {"version": 1, "items": {"1": dict(e, f="yesterday")}},
        ]
        for bad in bad_cases:
            self.assertTrue(verify.heatmap_problems(bad), bad)


# --------------------------------------------------------------------------- page JS in node

STUB = r"""
"use strict";
const fs = require("fs");
const SRC = fs.readFileSync(process.argv[2], "utf8");
const PAYLOAD = fs.readFileSync(process.argv[3], "utf8");
const MODE = process.argv[4];
const PRESET = JSON.parse(process.argv[5] || "{}");
const store = new Map(Object.entries(PRESET));
const writes = [];
global.localStorage = {
  getItem: k => { if (MODE === "blocked") throw new Error("SecurityError"); return store.has(k) ? store.get(k) : null; },
  setItem: (k, v) => { if (MODE === "blocked") throw new Error("SecurityError"); if (MODE === "full") { const e = new Error("QuotaExceededError"); e.name = "QuotaExceededError"; throw e; } writes.push(k); store.set(k, String(v)); },
  removeItem: k => store.delete(k)
};
global.window = {addEventListener(){}, getSelection: () => "", isSecureContext: false};
global.document = {readyState: "loading", getElementById: id => id === "payload" ? {textContent: PAYLOAD} : null,
  querySelectorAll: () => [], querySelector: () => null, addEventListener(){}, body: {classList: {add(){}, remove(){}}}};
eval(SRC);
const W = window.__fahd.w6;
const out = {mode: MODE};
out.load = JSON.parse(JSON.stringify({wl: W.wl(), fl: W.fl(), wlNote: W.wlNote(), flNote: W.flNote(), storageOk: W.storageOk()}));
out.added = W.wlToggle("13468", "Black Lotus");
out.afterToggle = {wl: W.wl().items.map(x => x.id), saved: store.has("fahd_my_watchlist_v1") ? JSON.parse(store.get("fahd_my_watchlist_v1")) : null};
out.backup = store.get("fahd_my_watchlist_v1_unreadable_backup") || null;
out.flBackup = store.get("fahd_flips_v1_unreadable_backup") || null;
if (MODE === "ok") {
  out.parse = ["12", "12.5", "12.3456", "12.05", "12g 50s", "1,234g 5s 3c", "50s", "75c", " 7 G ", "", "abc", "12.34567", "-5", "1e3"].map(W.parseCopper);
  out.input = [0, 1, 125000, 123456, 120000, 5, 10000].map(W.copperInput);
  let bad = [];
  for (let c = 1; c < 3000000; c += 997) { const s = W.aucGold(c); const v = Number(s) * 10000; if (!(v >= c && v < c + 1)) bad.push([c, s]); }
  [123456, 9999999, 1, 33, 7].forEach(c => { const s = W.aucGold(c); const v = Number(s) * 10000; if (!(v >= c && v < c + 1)) bad.push([c, s]); });
  out.aucBad = bad;
  out.terms = [W.aucTerm("Black Lotus", null), W.aucTerm("Black Lotus", 125000), W.aucTerm("Odd^Name;With\"Bits", 5), W.aucTerm(";^", null), W.aucTerm("Line\nBreak", 0)];
  out.list = W.aucList([{name: "Black Lotus", max: 125000}, {name: "Dreamfoil", max: null}, {name: "Black Lotus", max: 125000}, {name: "A;B", max: null}]);
  out.empty = W.aucList([]);
  out.cut = [0, 1, 9, 10, 19, 20, 29, 30, 100, 12345, 999999999999].map(W.cut5);
  const st = {v: 1, start: 2500000, goal: 9000000, flips: [
    {id: "a", item: "Black Lotus", qty: 3, buy: 400000, sell: 520000, date: "2026-12-20", status: "sold"},
    {id: "b", item: "Arcanite Bar", qty: 2, buy: 600000, sell: 610000, date: "2026-12-21", status: "sold"},
    {id: "c", item: "Dreamfoil", qty: 20, buy: 3000, sell: null, date: "2026-12-22", status: "open"},
    {id: "d", item: "Mooncloth", qty: 1, buy: 390000, sell: 450000, date: "2026-12-23", status: "open"}]};
  out.calc = st.flips.map(W.flipCalc);
  out.stats = W.flipStats(st);
  out.strictBad = [
    {v: 1, start: 1, goal: 2, flips: [{item: "x", qty: 1.5, buy: 1, sell: null, date: "2026-12-01", status: "open"}]},
    {v: 1, start: 1, goal: 2, flips: [{item: "x", qty: 1, buy: 1.5, sell: null, date: "2026-12-01", status: "open"}]},
    {v: 1, start: 1, goal: 2, flips: [{item: "x", qty: 1, buy: 1, sell: null, date: "2026-12-01", status: "sold"}]},
    {v: 1, start: 1, goal: 2, flips: [{item: "x", qty: 1, buy: 1, sell: null, date: "2026-02-30", status: "open"}]},
    {v: 1, start: 1, goal: 2, flips: [{item: " ", qty: 1, buy: 1, sell: null, date: "2026-12-01", status: "open"}]},
    {v: 2, start: 1, goal: 2, flips: []}, {v: 1, start: -1, goal: 2, flips: []}, {app: "other", v: 1, start: 1, goal: 2, flips: []},
    [], null
  ].map(o => o === null ? {error: "null"} : W.normFlipsStrict(o, true)).map(r => r.error || null);
  out.strictGood = W.normFlipsStrict({app: "fahd-flip-tracker", v: 1, start: 1, goal: 2, flips: [st.flips[0], st.flips[0]]}, true);
  out.importBad = W.importFlips("{not json");
  out.importGood = W.importFlips(JSON.stringify({v: 1, start: 2500000, goal: 9000000, flips: st.flips}));
  out.flAfterImport = W.fl().flips.length;
  out.esc = W.starBtn("13468", '<img src=x onerror=alert(1)>"');
  const pts = []; for (let i = 0; i < 24; i++) pts.push(i);
  const e = {f: "2026-12-28T04:00:00Z", t0: "2026-12-14T06:00:00Z", t1: "2026-12-28T03:00:00Z", pts: 48, med: 1000,
             a: new Array(168).fill(0).map((_, i) => i < 24 ? 900 + i * 10 : 0), n: new Array(168).fill(0).map((_, i) => i < 24 ? 2 : 0),
             ha: pts.map(h => 900 + h * 10), hn: pts.map(() => 14)};
  const g = W.gridFromHm(e);
  out.grid = g ? {src: g.src, filled: g.cells.filter(c => c.n).length} : null;
  out.gridBad = [W.gridFromHm(Object.assign({}, e, {a: e.a.slice(1)})), W.gridFromHm(Object.assign({}, e, {med: 0})), W.gridFromHm(Object.assign({}, e, {n: e.n.map(v => v + 0.5)})), W.gridFromHm(null)];
  const html = W.heatTable(g);
  out.heat = {tds: (html.match(/<td /g) || []).length, na: (html.match(/<td class="hm-na/g) || []).length, grid: html.includes('role="grid"'), tab0: (html.match(/tabindex="0"/g) || []).length,
              mon0: /Mon 12 AM CT: avg 9s, 10\.0% below the median, n=2 hourly samples/.test(html), cheapest: /Cheapest CT hour[^<]*<b>12 AM<\/b>/.test(html)};
  out.styles = [W.heatStyle(-30, 10), W.heatStyle(0, 10), W.heatStyle(30, 10)];
  // our scans fallback: Tue 2026-12-22 04:30 UTC = Mon 22:30 CST
  out.ct = [W.ctWdHour(Date.parse("2026-12-22T04:30:00Z")), W.ctWdHour(Date.parse("2026-07-01T04:30:00Z"))];
  const rg = W.gridFromRuns([{t: Date.parse("2026-12-22T04:30:00Z"), v: 100}, {t: Date.parse("2026-12-22T04:50:00Z"), v: 300}, {t: Date.parse("2026-12-23T15:00:00Z"), v: 200}]);
  out.runs = {med: rg.med, cell: rg.cells[0 * 24 + 22], pts: rg.pts};
}
console.log(JSON.stringify(out));
"""


def node_page_files(tmp: Path) -> tuple[Path, Path]:
    d, a, sc, hist = tw4.real_inputs()
    page = bd.build_page(d, a, sc, hist)[0]
    js = tmp / "page.js"
    js.write_text(re.findall(r"<script>(.*?)</script>", page, re.S)[1], encoding="utf-8")
    payload = tmp / "payload.json"
    payload.write_text(re.search(r'<script id="payload" type="application/json">(.*?)</script>', page, re.S).group(1), encoding="utf-8")
    (tmp / "stub.js").write_text(STUB, encoding="utf-8")
    return js, payload


def run_page_js(tmp: Path, js: Path, payload: Path, mode: str, preset: dict | None = None) -> dict:
    r = subprocess.run([NODE, str(tmp / "stub.js"), str(js), str(payload), mode, json.dumps(preset or {})],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr[-3000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class TestPageJsWave6(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.js, cls.payload = node_page_files(Path(cls.tmp.name))
        cls._ok = run_page_js(Path(cls.tmp.name), cls.js, cls.payload, "ok")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_js(self, mode: str, preset: dict | None = None) -> dict:
        return run_page_js(Path(self.tmp.name), self.js, self.payload, mode, preset)

    def ok_out(self) -> dict:
        return self._ok

    def test_gold_parsing_is_integer_copper(self):
        o = self.ok_out()
        self.assertEqual(o["parse"][:9], [120000, 125000, 123456, 120500, 125000, 12340503, 5000, 75, 70000])
        self.assertIsNone(o["parse"][9])
        self.assertTrue(all(v is None for v in o["parse"][10:]), o["parse"][10:])  # NaN -> null in JSON
        self.assertEqual(o["input"], ["0", "0.0001", "12.5", "12.3456", "12", "0.0005", "1"])

    def test_auctionator_format(self):
        o = self.ok_out()
        self.assertEqual(o["aucBad"], [], "exported max price x 10000 must be >= the copper max and < max + 1c")
        t = o["terms"]
        self.assertEqual(t[0], {"t": '"Black Lotus"', "exact": True, "priced": False})
        # 14 ";" fields as Auctionator's ReconstituteAdvancedSearch writes them; maxPrice (gold) is the 10th
        self.assertEqual(t[1]["t"], '"Black Lotus";;;;;;;;;12.5;;#;;')
        self.assertEqual(t[1]["t"].split(";")[9], "12.5")
        self.assertEqual(len(t[1]["t"].split(";")), 14)
        # separators in a name: its longest safe part becomes a non-exact (substring) search
        self.assertEqual(t[2], {"t": "Name;;;;;;;;;0.0005;;#;;", "exact": False, "priced": True})
        self.assertIsNone(t[3])
        self.assertEqual(t[4], {"t": '"Line Break"', "exact": True, "priced": False})
        self.assertEqual(o["list"]["text"], 'Forever AH Dashboard^"Black Lotus";;;;;;;;;12.5;;#;;^"Dreamfoil"^A')
        self.assertEqual((o["list"]["n"], o["list"]["priced"], o["list"]["partial"]), (3, 1, ["A;B"]))
        self.assertNotIn("\n", o["list"]["text"])
        self.assertEqual(o["empty"]["text"], "")

    def test_flip_math_integer_copper(self):
        o = self.ok_out()
        self.assertEqual(o["cut"], [0, 0, 0, 1, 1, 1, 1, 2, 5, 617, 50000000000])
        c = o["calc"]
        # 3 x 52g = 156g gross, cut 7g 80s, net 148g 20s, cost 120g -> +28g 20s
        self.assertEqual(c[0], {"cost": 1200000, "gross": 1560000, "cut": 78000, "net": 1482000, "profit": 282000})
        # 2 x 61g = 122g, cut 6g 10s, net 115g 90s, cost 120g -> -4g 10s
        self.assertEqual(c[1]["profit"], -41000)
        self.assertEqual(c[2], {"cost": 60000, "gross": None, "cut": None, "net": None, "profit": None})
        s = o["stats"]
        self.assertEqual((s["realized"], s["soldCost"], s["openCost"], s["wins"], s["sold"], s["open"]), (241000, 2400000, 450000, 1, 2, 2))
        self.assertEqual((s["bankroll"], s["cash"], s["toGoal"]), (2741000, 2291000, 6259000))
        self.assertAlmostEqual(s["roiPct"], 241000 * 100 / 2400000)
        self.assertEqual(s["winPct"], 50)
        self.assertAlmostEqual(s["progressPct"], 241000 * 100 / 6500000)
        for v in (s["realized"], s["bankroll"], s["cash"], s["openCost"]):
            self.assertIsInstance(v, int)

    def test_backup_validation(self):
        o = self.ok_out()
        self.assertTrue(all(o["strictBad"]), o["strictBad"])
        self.assertIn("quantity", o["strictBad"][0])
        self.assertIn("buy price", o["strictBad"][1])
        self.assertIn("sold flip needs a sell price", o["strictBad"][2])
        self.assertIn("date", o["strictBad"][3])
        good = o["strictGood"]["state"]["flips"]
        self.assertEqual(len(good), 2)
        self.assertNotEqual(good[0]["id"], good[1]["id"], "duplicate ids are renumbered")
        self.assertEqual(o["importBad"], {"error": "not valid JSON"})
        self.assertEqual(o["importGood"], {"n": 4, "replaced": 0})
        self.assertEqual(o["flAfterImport"], 4)

    def test_escaping(self):
        o = self.ok_out()
        self.assertNotIn("<img", o["esc"])
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;&quot;", o["esc"])

    def test_heatmap_grid(self):
        o = self.ok_out()
        self.assertEqual(o["grid"], {"src": "fah", "filled": 24})
        self.assertEqual(o["gridBad"], [None, None, None, None])
        h = o["heat"]
        self.assertEqual(h["tds"], 168 + 24)
        self.assertEqual(h["na"], 144)
        self.assertTrue(h["grid"] and h["mon0"] and h["cheapest"])
        self.assertEqual(h["tab0"], 1, "one roving tab stop")
        self.assertIn("rgb(57,135,229);color:#0b0c0e", o["styles"][0])
        self.assertIn("rgb(56,56,53);color:#ededf0", o["styles"][1])
        self.assertIn("rgb(230,103,103)", o["styles"][2])
        self.assertEqual(o["ct"], [[0, 22], [1, 23]])  # Mon 10 PM CST; Tue 11 PM CDT (summer: UTC-5)
        self.assertEqual(o["runs"], {"med": 200, "cell": {"a": 200, "n": 2}, "pts": 3})

    def test_storage_working_persists_versioned_key(self):
        o = self.ok_out()
        self.assertTrue(o["load"]["storageOk"])
        self.assertEqual(o["load"]["wlNote"], "")
        self.assertEqual(o["load"]["fl"]["start"], 2500000)
        self.assertEqual(o["load"]["fl"]["goal"], 9000000)
        self.assertTrue(o["added"])
        self.assertEqual(o["afterToggle"]["saved"]["v"], 1)
        self.assertEqual([x["id"] for x in o["afterToggle"]["saved"]["items"]], ["13468"])

    def test_corrupt_json_is_kept_aside_and_page_starts_empty(self):
        o = self.run_js("corrupt", {"fahd_my_watchlist_v1": "{oops", "fahd_flips_v1": json.dumps({"v": 99, "flips": []})})
        self.assertEqual(o["load"]["wl"]["items"], [])
        self.assertIn("could not be read", o["load"]["wlNote"])
        self.assertIn("could not be read", o["load"]["flNote"])
        self.assertEqual(o["backup"], "{oops")
        self.assertIn('"v": 99', o["flBackup"])
        self.assertTrue(o["added"])

    def test_partially_bad_entries_are_skipped(self):
        wl = {"v": 1, "items": [{"id": "1", "name": "<b>x</b>"}, {"id": "abc"}, None, {"id": "1"}, {"id": "2", "max": -5}]}
        o = self.run_js("lenient", {"fahd_my_watchlist_v1": json.dumps(wl)})
        self.assertEqual([(x["id"], x["max"]) for x in o["load"]["wl"]["items"]], [("1", None), ("2", None)])
        self.assertIn("3 unreadable watchlist entries were skipped", o["load"]["wlNote"])

    def test_blocked_storage_works_in_memory(self):
        o = self.run_js("blocked")
        self.assertFalse(o["load"]["storageOk"])
        self.assertIn("unavailable", o["load"]["wlNote"])
        self.assertTrue(o["added"])
        self.assertEqual(o["afterToggle"]["wl"], ["13468"])

    def test_full_storage_still_loads_saved_data(self):
        o = self.run_js("full", {"fahd_my_watchlist_v1": json.dumps({"v": 1, "items": [{"id": "7", "name": "Seven"}]})})
        self.assertTrue(o["load"]["storageOk"])
        self.assertEqual([x["id"] for x in o["load"]["wl"]["items"]], ["7"])
        self.assertEqual(o["afterToggle"]["wl"], ["7", "13468"])  # kept in memory; the write failure is reported on the page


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
let id = 0; const pend = new Map(); let errors = [];
ws.onmessage = e => { const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); }
  if (m.method === "Runtime.exceptionThrown") errors.push(m.params.exceptionDetails.exception ? m.params.exceptionDetails.exception.description : m.params.exceptionDetails.text);
  if (m.method === "Runtime.consoleAPICalled" && (m.params.type === "error" || m.params.type === "warning")) errors.push(m.params.type + ": " + m.params.args.map(a => a.value || a.description).join(" "));
  // api.github.com (Run Scan Now status, unauthenticated: 60 requests/hour) is external and rate-limited: ignore ONLY its
  // "Failed to load resource" network lines (e.g. 403); every other console/log error still fails the test.
  if (m.method === "Log.entryAdded" && m.params.entry.level === "error" && !/favicon/.test(m.params.entry.url || "") && !/cdn\.jsdelivr/.test(m.params.entry.url || "")
      && !(/^Failed to load resource/.test(m.params.entry.text || "") && /^https:\/\/api\.github\.com\//.test(m.params.entry.url || ""))) errors.push("log: " + m.params.entry.text + " " + (m.params.entry.url || ""));
};
const send = (method, params) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({id: i, method, params: params || {}})); });
const ev = async x => { const r = await send("Runtime.evaluate", {expression: x, awaitPromise: true, returnByValue: true}); if (r.result.exceptionDetails) throw new Error(x.slice(0, 80) + " -> " + JSON.stringify(r.result.exceptionDetails.exception && r.result.exceptionDetails.exception.description)); return r.result.result.value; };
await send("Runtime.enable"); await send("Page.enable"); await send("Log.enable");
await send("Emulation.setFocusEmulationEnabled", {enabled: true});
const url = process.argv[2], heatId = process.argv[4];
const out = {};
for (const [w, h, mobile] of [[1280, 900, false], [884, 1000, true], [390, 844, true], [344, 882, true]]) {
  errors = [];
  await send("Emulation.setDeviceMetricsOverride", {width: w, height: h, deviceScaleFactor: 1, mobile: mobile});
  await send("Page.navigate", {url: url});
  await sleep(900);
  await ev('localStorage.clear()');
  await send("Page.reload"); await sleep(1500);
  const o = {};
  o.overflow = await ev('document.documentElement.scrollWidth - window.innerWidth');
  o.star = await ev('(async () => { const b = document.querySelector("#watchlist .wl-star[data-iid=\'' + heatId + '\']"); const id = b.dataset.iid; b.click(); await new Promise(r => setTimeout(r, 50)); document.getElementById("t-watch").click(); document.getElementById("my-watchlist").scrollIntoView(); await new Promise(r => setTimeout(r, 500)); const saved = JSON.parse(localStorage.getItem("fahd_my_watchlist_v1")); return {pressed: b.getAttribute("aria-pressed"), saved: saved.items.map(x => x.id), id: id, rows: document.querySelectorAll("#mywl-body tbody tr").length, sameStars: [...document.querySelectorAll(".wl-star[data-iid=\'" + id + "\']")].every(s => s.getAttribute("aria-pressed") === "true")}; })()');
  o.max = await ev('(() => { const inp = document.querySelector("#mywl-body .wl-max"); inp.value = "12g 50s"; inp.dispatchEvent(new Event("change", {bubbles: true})); return JSON.parse(localStorage.getItem("fahd_my_watchlist_v1")).items[0].max; })()');
  o.exp = await ev('(async () => { document.getElementById("mywl-export").click(); await new Promise(r => setTimeout(r, 200)); return {text: document.getElementById("mywl-export-text").value, msg: document.getElementById("mywl-export-msg").textContent, shown: !document.getElementById("mywl-export-box").hidden}; })()');
  o.drawer = await ev(`(async () => { window.__fahd.openDrawer("${heatId}", "Heat Item"); await new Promise(r => setTimeout(r, 1500)); const d = document.getElementById("drawer"); const t = d.querySelector("table.hm"); const r = {open: !d.hidden, hmCells: t ? t.querySelectorAll("td").length : 0, chart: !!d.querySelector(".dr-chart[tabindex=\'0\'] svg"), overflow: d.scrollWidth - d.clientWidth, heatWidth: t ? Math.round(t.getBoundingClientRect().width) : 0, drawerWidth: d.clientWidth};
    const first = t.querySelector("td[tabindex=\'0\']"); first.focus(); first.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowRight", bubbles: true})); document.activeElement.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowDown", bubbles: true}));
    r.focusMoved = document.activeElement !== first && document.activeElement.tagName === "TD"; r.readout = d.querySelector(".hm-read").textContent;
    const ch = d.querySelector(".dr-chart"); ch.focus(); ch.dispatchEvent(new KeyboardEvent("keydown", {key: "End", bubbles: true})); r.chartLive = ch.querySelector(".sr").textContent;
    const ds = d.querySelector(".wl-star.wide"); r.drawerStar = ds ? ds.textContent : null; ds.click(); r.drawerStarAfter = ds.textContent;
    document.getElementById("dr-logflip").click(); await new Promise(r2 => setTimeout(r2, 400));
    r.closed = d.hidden; r.flipItem = document.getElementById("fl-item").value; r.flipBuy = document.getElementById("fl-buy").value; r.focus = document.activeElement.id; return r; })()`);
  o.flip = await ev(`(async () => { document.getElementById("fl-qty").value = "3"; document.getElementById("fl-buy").value = "40"; document.getElementById("fl-sell").value = "52"; document.getElementById("fl-status").value = "sold";
    document.getElementById("fl-save").click(); await new Promise(r => setTimeout(r, 100)); const s = JSON.parse(localStorage.getItem("fahd_flips_v1"));
    return {n: s.flips.length, f: s.flips[0], tiles: [...document.querySelectorAll("#fl-stats .sc-val")].map(x => x.textContent), rows: document.querySelectorAll("#fl-table tbody tr").length, overflow: document.documentElement.scrollWidth - window.innerWidth}; })()`);
  o.xss = await ev('(async () => { document.getElementById("fl-item").value = "<img src=x onerror=window.__pwn=1>"; document.getElementById("fl-buy").value = "1"; document.getElementById("fl-save").click(); await new Promise(r => setTimeout(r, 300)); return {pwn: !!window.__pwn, imgs: document.querySelectorAll("#fl-table img").length}; })()');
  o.del = await ev(`(async () => { const n = () => JSON.parse(localStorage.getItem("fahd_flips_v1")).flips.length; const before = n();
    document.querySelector("#fl-table .fl-del").click(); const armed = document.querySelector("#fl-table .fl-del").textContent;
    document.getElementById("fl-set").click();  /* re-render inside the 5 s window */
    document.querySelector("#fl-table .fl-del").click(); const afterOne = n();
    document.querySelector("#fl-table .fl-del").click(); return {before: before, armed: armed, afterOne: afterOne, afterTwo: n()}; })()`);
  await ev('localStorage.setItem("fahd_my_watchlist_v1", "{corrupt"); localStorage.setItem("fahd_flips_v1", "[]")');
  await send("Page.reload"); await sleep(1200);
  o.corrupt = await ev('(async () => { document.getElementById("t-watch").click(); document.getElementById("my-watchlist").scrollIntoView(); document.getElementById("flip-tracker").scrollIntoView(); await new Promise(r => setTimeout(r, 600)); return {wl: document.getElementById("mywl-note").textContent, fl: document.getElementById("flip-note").textContent, backup: localStorage.getItem("fahd_my_watchlist_v1_unreadable_backup"), empty: document.querySelector("#mywl-body .empty") !== null}; })()');
  o.errors = errors.slice();
  out[w] = o;
}
console.log(JSON.stringify(out));
ws.close(); chrome.kill(); process.exit(0);
})().catch(e => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(NODE and CHROME, "node + headless chrome not available")
class TestHeadlessChromeWave6(unittest.TestCase):
    def test_smoke_desktop_foldable_phone(self):
        d, a, sc, hist = tw4.real_inputs()
        heat_id = 14342  # Mooncloth: tracked card on the page
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "data").mkdir()
            hm_path = tmp / "data" / "hourly_heatmap.json"
            hm_path.write_text(json.dumps(synthetic_heatmap(heat_id)), encoding="utf-8")
            with mock.patch.object(bd, "HEATMAP_PATH", hm_path):
                page, drawer = bd.build_page(d, a, sc, hist)
            (tmp / "index.html").write_text(page, encoding="utf-8")
            (tmp / "data" / bd.DRAWER_HISTORY_NAME).write_text(json.dumps(drawer), encoding="utf-8")
            (tmp / "cdp.js").write_text(CDP, encoding="utf-8")
            handler = functools.partial(tw4.QuietHandler, directory=str(tmp))
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r = subprocess.run([NODE, str(tmp / "cdp.js"), f"http://127.0.0.1:{srv.server_port}/index.html", CHROME, str(heat_id)],
                                   capture_output=True, text=True, timeout=240)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        for w, o in out.items():
            with self.subTest(width=w):
                self.assertEqual(o["errors"], [])
                self.assertLessEqual(o["overflow"], 0, "no horizontal page scroll")
                self.assertEqual(o["star"]["pressed"], "true")
                self.assertEqual(o["star"]["saved"], [o["star"]["id"]])
                self.assertTrue(o["star"]["sameStars"])
                self.assertEqual(o["star"]["rows"], 1)
                self.assertEqual(o["max"], 125000)
                self.assertTrue(o["exp"]["shown"])
                self.assertRegex(o["exp"]["text"], r'^Forever AH Dashboard\^"[^"^;]+";;;;;;;;;12\.5;;#;;$')
                dr = o["drawer"]
                self.assertTrue(dr["open"] and dr["chart"])
                self.assertEqual(dr["hmCells"], 192)
                self.assertLessEqual(dr["overflow"], 0, "heatmap fits the drawer")
                self.assertTrue(dr["focusMoved"])
                self.assertRegex(dr["readout"], r"^Tue 1 AM CT: avg ")
                self.assertTrue(dr["chartLive"])
                self.assertEqual((dr["drawerStar"], dr["drawerStarAfter"]), ("★ In My Watchlist", "☆ Add to My Watchlist"))
                self.assertTrue(dr["closed"])
                self.assertTrue(dr["flipItem"])
                self.assertRegex(dr["flipBuy"], r"^\d+(\.\d+)?$")
                self.assertEqual(dr["focus"], "fl-qty")
                fl = o["flip"]
                self.assertEqual(fl["n"], 1)
                self.assertEqual((fl["f"]["qty"], fl["f"]["buy"], fl["f"]["sell"], fl["f"]["status"]), (3, 400000, 520000, "sold"))
                self.assertIn("+28g 20s", fl["tiles"])
                self.assertLessEqual(fl["overflow"], 0)
                self.assertEqual(o["xss"], {"pwn": False, "imgs": 0})
                d = o["del"]
                self.assertEqual((d["armed"], d["afterOne"], d["afterTwo"]), ("Confirm delete", d["before"], d["before"] - 1),
                                 "a re-render must not leave a delete armed")
                self.assertIn("could not be read", o["corrupt"]["wl"])
                self.assertIn("could not be read", o["corrupt"]["fl"])
                self.assertEqual(o["corrupt"]["backup"], "{corrupt")
                self.assertTrue(o["corrupt"]["empty"])


if __name__ == "__main__":
    unittest.main()
