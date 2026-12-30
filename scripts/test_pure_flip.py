#!/usr/bin/env python3
"""Pure-flip focus + Trap Shield v2 gap fixes (offline; no network, no Gemini calls).

  1. Trap Shield audit rows open the item drawer (markup, the page's drawerRow() in node with a stub DOM, and a
     headless-Chrome click test when node + Chrome exist): chips only filter, the summary only toggles, text
     selection and rows without an item id never open it.
  2. The overnight allocation is re-fitted after bankroll-safe sizing (screener and Gemini picks): freed gold lets
     later picks in, totals never exceed allocation <= bankroll, qty never grows, idempotent.
  3. Cooldown crafts (Mooncloth, transmutes, ...) never appear as hero / highlights / top actions / flip candidates /
     overnight picks / capital-plan priority; they live in one compact "Cooldown crafts" note.
  4. The data gate (history, sold/day, median-backed target, ROI, net) per reason, the evidence line on headline
     picks, the deterministic flip fallback and the reason counts.
"""

from __future__ import annotations

import copy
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import analyze_with_gemini as gem  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard as bd  # noqa: E402
import flip_setups  # noqa: E402
import highlights  # noqa: E402
import pure_flip as pf  # noqa: E402
import quant_engine as qe  # noqa: E402
import trap_filters as tf  # noqa: E402
import verify  # noqa: E402

NODE = shutil.which("node")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
_REAL = {}


def real_pipeline():
    """(latest, analysis, scorecard, history) from data/ after exactly the build step's in-memory pipeline."""
    if not _REAL:
        d = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        a = json.loads((ROOT / "data" / "gemini_analysis.json").read_text(encoding="utf-8"))
        sc = json.loads((ROOT / "data" / "scorecard.json").read_text(encoding="utf-8"))
        hist = bnet_ah.load_full_ah_history()
        _REAL["raw"] = (copy.deepcopy(d), copy.deepcopy(a))
        d["quant"] = qe.refresh_track_record(qe.ensure_quant(d, history=hist, sc=sc), sc)
        qe.add_missing_records(d["quant"], d, [i for i, _n, _r in qe.RAID_CONSUMABLES], hist)
        tf.ensure_trap_shield(d, history=hist)
        tf.filter_analysis(a, d)
        pf.finalize(d)
        pf.apply(a, d)
        _REAL["v"] = (d, a, sc, hist)
    d, a, sc, hist = _REAL["v"]
    return copy.deepcopy(d), copy.deepcopy(a), sc, hist


def rec(obs=20, days=7, med7=5000, n7=7, spd=400.0, med14=None, n14=7) -> dict:
    return {"obs": obs, "days": days, "med7": med7, "n7": n7, "med14": med14, "n14": n14, "liq": {"sold_per_day": spd}}


# --------------------------------------------------------------------------- 1. audit rows -> drawer


STUB = r"""
"use strict";
const fs = require("fs");
const SRC = fs.readFileSync(process.argv[2], "utf8");
const PAYLOAD = fs.readFileSync(process.argv[3], "utf8");
global.setTimeout = () => 0; global.clearTimeout = () => {};
const store = new Map();
global.localStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)};
global.window = {addEventListener(){}, getSelection: () => ""};
global.document = {readyState: "loading", getElementById: id => id === "payload" ? {textContent: PAYLOAD} : null,
  querySelectorAll: () => [], querySelector: () => null, addEventListener(){}, body: {classList: {add(){}, remove(){}}}};
eval(SRC);
const F = window.__fahd;
// minimal element tree with closest() for the selectors drawerRow uses (tag, .class, [data-iid], comma lists)
function el(tag, opt, parent){
  const o = opt || {}, cls = new Set(o.cls || []);
  const e = {tagName: tag, parent: parent || null, dataset: o.data || {}, classList: {contains: c => cls.has(c)}};
  const one = sel => {
    const m = /^([a-z]*)((?:\.[\w-]+)*)(\[data-iid\])?$/.exec(sel.trim());
    if (!m) throw new Error("unsupported selector " + sel);
    return n => (!m[1] || n.tagName === m[1]) && (m[2] ? m[2].split(".").filter(Boolean).every(c => n.classList.contains(c)) : true)
      && (!m[3] || n.dataset.iid !== undefined);
  };
  e.closest = sel => { const ms = sel.split(",").map(one); for (let n = e; n; n = n.parent) if (ms.some(f => f(n))) return n; return null; };
  return e;
}
const sec = el("section");
const audit = el("details", {cls: ["trap-audit"]}, sec);
const summary = el("summary", {}, audit), sumB = el("b", {}, summary);
const chips = el("div", {cls: ["seg-toggle", "trap-chips"]}, audit), chip = el("button", {data: {tf: "supply_wall"}}, chips), chipB = el("b", {}, chip);
const tbody = el("tbody", {}, audit);
const row = el("tr", {data: {iid: "2770", flags: "supply_wall"}}, tbody), cell = el("td", {}, row);
const noId = el("tr", {data: {flags: "thin_market"}}, tbody), noIdCell = el("td", {}, noId);
const emptyId = el("tr", {data: {iid: ""}}, tbody), emptyCell = el("td", {}, emptyId);
const other = el("tr", {data: {iid: "13463"}}, el("tbody", {}, sec)), otherCell = el("td", {}, other);
const ev = el("details", {cls: ["ev"]}, otherCell), evSpan = el("span", {}, el("div", {}, ev)), evSum = el("summary", {}, ev);
const btn = el("button", {cls: ["dr-open"], data: {iid: "13463"}}, otherCell);
const R = t => { const r = F.drawerRow(t); return r ? r.dataset.iid : null; };
console.log(JSON.stringify({auditCell: R(cell), auditRow: R(row), chip: R(chip), chipText: R(chipB), summary: R(summary),
  summaryText: R(sumB), noId: R(noIdCell), emptyId: R(emptyCell), otherRow: R(otherCell), evidence: R(evSpan),
  evSummary: R(evSum), button: R(btn), nothing: R(null)}));
"""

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
};
const send = (method, params) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({id: i, method, params: params || {}})); });
const ev = async x => (await send("Runtime.evaluate", {expression: x, awaitPromise: true, returnByValue: true})).result.result.value;
await send("Runtime.enable"); await send("Page.enable");
await send("Page.navigate", {url: process.argv[2]});
await sleep(1500);
await ev('document.getElementById("t-traps").click()');  // the audit lives in the Traps tab
await sleep(200);
const out = {};
const open = 'document.getElementById("drawer").hidden === false';
const close = 'document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}))';
out.summary = await ev('(async () => { const d = document.querySelector("details.trap-audit"); d.querySelector("summary").click(); await new Promise(r => setTimeout(r, 100)); return {expanded: d.open, drawer: ' + open + '}; })()');
out.chip = await ev('(async () => { const b = document.querySelector(".trap-chips button[data-tf]:not([data-tf=\'\'])"); b.click(); await new Promise(r => setTimeout(r, 100)); const rows = Array.from(document.querySelectorAll("details.trap-audit tbody tr")); return {drawer: ' + open + ', pressed: b.getAttribute("aria-pressed"), visibleAllMatch: rows.filter(r => !r.hidden).every(r => r.dataset.flags.split(" ").includes(b.dataset.tf))}; })()');
await ev('document.querySelector(".trap-chips button[data-tf=\'\']").click()');
out.row = await ev('(async () => { const r = document.querySelector("details.trap-audit tbody tr[data-iid]:not([hidden])"); r.cells[3].click(); await new Promise(r => setTimeout(r, 900)); return {drawer: ' + open + ', title: document.getElementById("dr-title").textContent, name: r.cells[1].textContent, iid: r.dataset.iid}; })()');
await ev(close);
out.closed = await ev('document.getElementById("drawer").hidden');
out.selection = await ev('(async () => { const r = document.querySelector("details.trap-audit tbody tr[data-iid]:not([hidden])"); const s = window.getSelection(); s.removeAllRanges(); const rg = document.createRange(); rg.selectNodeContents(r.cells[3]); s.addRange(rg); r.cells[3].click(); await new Promise(r => setTimeout(r, 300)); const o = ' + open + '; s.removeAllRanges(); return o; })()');
out.errors = errors;
console.log(JSON.stringify(out));
ws.close(); chrome.kill(); process.exit(0);
})().catch(e => { console.error(e); process.exit(1); });
"""


class TestAuditRowsOpenDrawer(unittest.TestCase):
    def test_audit_markup_rows_carry_item_ids_only_when_known(self):
        d = {"trap_shield": {"version": tf.TRAP_VERSION, "blocked_count": 2, "counts_by_flag": {"supply_wall": 1, "thin_market": 1},
                             "blocked": [{"item_id": 2770, "name": "Copper Ore", "section": "flips", "flags": ["supply_wall"],
                                          "reason": "Supply wall", "paper_profit_g": 3.0},
                                         {"item_id": None, "name": "Mystery Box", "section": "deals", "flags": ["thin_market"],
                                          "reason": "Thin", "paper_profit_g": 1.0}]}}
        html = bd.render_trap_shield(d)
        self.assertIn('<details class="trap-audit">', html)
        self.assertRegex(html, r'<tr data-iid="2770" data-flags="supply_wall"><td>[^<]*</td><td>Copper Ore</td>')
        self.assertRegex(html, r'<tr data-flags="thin_market"><td>[^<]*</td><td>Mystery Box</td>')  # no id -> no drawer hook
        self.assertIn('<button type="button" data-tf="supply_wall" aria-pressed="false">', html)

    def test_page_js_no_longer_blocks_clicks_inside_details(self):
        self.assertNotIn('summary,details,dialog', bd.JS_MIN)
        self.assertIn("drawerRow", bd.JS_MIN)
        self.assertIn('trap-audit', bd.JS_MIN)

    @unittest.skipUnless(NODE, "node not available")
    def test_drawer_row_in_node(self):
        d, a, sc, hist = real_pipeline()
        page, _ = bd.build_page(d, a, sc, hist)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "page.js").write_text(re.findall(r"<script>(.*?)</script>", page, re.S)[1], encoding="utf-8")
            m = re.search(r'<script id="payload" type="application/json">(.*?)</script>', page, re.S)
            (tmp / "payload.json").write_text(m.group(1), encoding="utf-8")
            (tmp / "stub.js").write_text(STUB, encoding="utf-8")
            r = subprocess.run([NODE, str(tmp / "stub.js"), str(tmp / "page.js"), str(tmp / "payload.json")],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((o["auditCell"], o["auditRow"], o["otherRow"]), ("2770", "2770", "13463"))  # audit rows open like others
        for k in ("chip", "chipText", "summary", "summaryText", "noId", "emptyId", "evidence", "evSummary", "button", "nothing"):
            self.assertIsNone(o[k], k)  # chips filter, summary toggles, evidence details stay inline, no empty drawer

    @unittest.skipUnless(NODE and CHROME, "node + headless chrome not available")
    def test_headless_chrome_audit_row_click_opens_drawer(self):
        d, a, sc, hist = real_pipeline()
        page, drawer = bd.build_page(d, a, sc, hist)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "index.html").write_text(page, encoding="utf-8")
            (tmp / "data").mkdir()
            (tmp / "data" / bd.DRAWER_HISTORY_NAME).write_text(json.dumps(drawer), encoding="utf-8")
            (tmp / "cdp.js").write_text(CDP, encoding="utf-8")
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(tmp)))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                r = subprocess.run([NODE, str(tmp / "cdp.js"), f"http://127.0.0.1:{srv.server_port}/index.html", CHROME],
                                   capture_output=True, text=True, timeout=120)
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(o["errors"], [])
        self.assertEqual(o["summary"], {"expanded": True, "drawer": False})  # the summary still toggles, no drawer
        self.assertEqual(o["chip"], {"drawer": False, "pressed": "true", "visibleAllMatch": True})  # chips only filter
        self.assertTrue(o["row"]["drawer"], o)
        self.assertEqual(o["row"]["title"].strip(), o["row"]["name"].strip())
        self.assertTrue(o["closed"])
        self.assertFalse(o["selection"])  # selecting text in a row does not open it


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


# --------------------------------------------------------------------------- 2. allocation after sizing


def oc_cand(iid, name, buy, qty, spd, fits, mult=1.4) -> dict:
    return {"item_id": iid, "item_name": name, "category": "herbs", "is_commodity": True, "buy_max_copper": buy,
            "relist_target_copper": int(buy * mult), "buy_max_g": round(buy / 1e4, 2), "relist_target_g": round(buy * mult / 1e4, 2),
            "suggested_qty": qty, "max_budget_g": round(buy * qty / 1e4, 2),
            "est_net_profit_g": round((buy * mult * 0.95 - buy) * qty / 1e4, 2), "sold_per_day": spd,
            "fits_overnight_budget": fits, "trap": {"v": "ok"}, "confidence": "medium"}


def oc_latest() -> dict:
    # Alpha's screener size (200u = 50g) is above 25% of its 400/day sales (100u = 25g); Beta 55g; Gamma 50g did
    # not fit the 150g allocation before sizing (50 + 55 + 50 = 155g)
    return {"overnight_candidates": {"trap_checked": True, "bankroll_g": 250, "stats": {"overnight_allocation_g": 150.0},
                                     "sell_window_ct": "AM", "candidates": [
        oc_cand(1, "Alpha Herb", 2500, 200, 400.0, True), oc_cand(2, "Beta Herb", 5000, 110, 1000.0, True),
        oc_cand(3, "Gamma Herb", 5000, 100, 1000.0, False)]}}


class TestOvernightAllocationAfterSizing(unittest.TestCase):
    def test_sizing_shrinks_a_pick_and_a_later_candidate_then_fits(self):
        latest = oc_latest()
        tf.build_trap_shield(latest, history={}, catalog={})
        c = {x["item_name"]: x for x in latest["overnight_candidates"]["candidates"]}
        self.assertEqual((c["Alpha Herb"]["suggested_qty"], c["Alpha Herb"]["max_budget_g"]), (100, 25.0))  # sized down
        self.assertTrue(c["Gamma Herb"]["fits_overnight_budget"])  # the freed 25g let Gamma in (25 + 55 + 50 = 130g)
        spent = sum(x["max_budget_g"] for x in c.values() if x["fits_overnight_budget"])
        self.assertLessEqual(spent, 150.0)

    def test_freed_gold_is_redistributed_in_list_order_and_never_over_allocation(self):
        latest = oc_latest()
        latest["overnight_candidates"]["candidates"].insert(2, oc_cand(4, "Delta Ore", 6000, 75, 1000.0, False))  # 45g
        tf.build_trap_shield(latest, history={}, catalog={})
        fits = [(x["item_name"], x["fits_overnight_budget"]) for x in latest["overnight_candidates"]["candidates"]]
        # 25 + 55 + 45 = 125 fits, Gamma's 50g would make 175 > 150
        self.assertEqual(fits, [("Alpha Herb", True), ("Beta Herb", True), ("Delta Ore", True), ("Gamma Herb", False)])

    def test_invariants_totals_bankroll_qty_and_idempotence(self):
        latest = oc_latest()
        latest["overnight_candidates"]["stats"]["overnight_allocation_g"] = 400.0  # a bad stored allocation > bankroll
        for i in range(5, 12):
            latest["overnight_candidates"]["candidates"].append(oc_cand(i, f"Herb {i}", 4000 + 500 * i, 120, 300.0 + 40 * i, True))
        before = {x["item_id"]: x["suggested_qty"] for x in latest["overnight_candidates"]["candidates"]}
        tf.build_trap_shield(latest, history={}, catalog={})
        oc = latest["overnight_candidates"]
        alloc = tf.overnight_allocation(oc)
        self.assertEqual(alloc, 250.0)  # never above the bankroll
        spent = sum(tf.pick_spend_g(x) for x in oc["candidates"] if x["fits_overnight_budget"])
        self.assertLessEqual(spent, alloc + 1e-9)
        for x in oc["candidates"]:
            self.assertLessEqual(x["suggested_qty"], before[x["item_id"]])  # sizing never increases a pick
            self.assertLessEqual(x["max_budget_g"], 250 * tf.PER_ITEM_BUDGET_PCT + 1e-9)
        snap = copy.deepcopy(oc["candidates"])
        tf.build_trap_shield(latest, history={}, catalog={})  # re-run / offline recheck: same result
        tf._reallocate(oc, 250.0)
        keys = ("item_id", "suggested_qty", "max_budget_g", "est_net_profit_g", "fits_overnight_budget")
        self.assertEqual([[x[k] for k in keys] for x in snap], [[x[k] for k in keys] for x in oc["candidates"]])

    def test_gemini_overnight_picks_allocated_against_post_sizing_budgets(self):
        latest = oc_latest()
        tf.build_trap_shield(latest, history={}, catalog={})
        a = {"overnight_buy_before_bed": [
            {"item_id": 1, "item_name": "Alpha Herb", "buy_max_g": 0.25, "relist_target_g": 0.35, "suggested_qty": 200,
             "max_budget_g": 50.0, "est_net_profit_g": 16.5},
            {"item_id": 2, "item_name": "Beta Herb", "buy_max_g": 0.5, "relist_target_g": 0.7, "suggested_qty": 110,
             "max_budget_g": 55.0, "est_net_profit_g": 18.15},
            {"item_id": 3, "item_name": "Gamma Herb", "buy_max_g": 0.5, "relist_target_g": 0.7, "suggested_qty": 100,
             "max_budget_g": 50.0, "est_net_profit_g": 16.5}]}
        tf.filter_analysis(a, latest)
        p = {x["item_name"]: x for x in a["overnight_buy_before_bed"]}
        self.assertEqual((p["Alpha Herb"]["suggested_qty"], p["Alpha Herb"]["max_budget_g"]), (100, 25.0))
        self.assertEqual([x["fits_overnight_budget"] for x in a["overnight_buy_before_bed"]], [True, True, True])
        self.assertLessEqual(sum(x["max_budget_g"] for x in a["overnight_buy_before_bed"]), 150.0)
        # the page shows exactly the fitted picks and their totals
        page = bd.render_overnight(latest, a)
        self.assertIn("Total max spend: <b>130.00g</b>", page)
        self.assertEqual(page.count('<tr class="has-ev"'), 3)

    def test_pick_spend_respects_sizing_skip_and_cap(self):
        self.assertIsNone(tf.pick_spend_g({"max_budget_g": 5.0, "sizing": {"qty": 0, "max_g": 0.0}}))
        self.assertEqual(tf.pick_spend_g({"max_budget_g": 50.0, "sizing": {"qty": 10, "max_g": 20.0}}), 20.0)
        self.assertEqual(tf.pick_spend_g({"buy_max_g": 0.5, "suggested_qty": 10}), 5.0)
        picks = [{"max_budget_g": 100.0, "sizing": {"qty": 0, "max_g": 0}}, {"max_budget_g": 100.0}, {"max_budget_g": 60.0}]
        self.assertEqual(tf.allocate_overnight(picks, 150.0), 100.0)
        self.assertEqual([x["fits_overnight_budget"] for x in picks], [False, True, False])


# --------------------------------------------------------------------------- 3. cooldown crafts are not flips


CDS = {"mooncloth": {"label": "Mooncloth CD", "product": "Mooncloth", "reagents": [{"name": "Felcloth", "quantity": 2}], "current_net": 323013},
       "arcanite": {"label": "Arcanite CD", "product": "Arcanite Bar",
                    "reagents": [{"name": "Arcane Crystal", "quantity": 1}, {"name": "Thorium Bar", "quantity": 1}], "current_net": 86564}}


class TestCooldownCraftsAreNotFlips(unittest.TestCase):
    def test_cooldown_recipe_and_play_detection(self):
        info = pf.cooldown_info({"cooldown_margins": CDS})
        for name in ("Transmute: Arcanite", "Transmute: Legionite", "Transmute: Earth to Life", "Transmute: Iron to Gold", "Mooncloth"):
            self.assertTrue(pf.is_cooldown_recipe(name, None, info), name)
        for name in ("Mooncloth Gloves", "Flask of Supreme Power", "Felcloth Gloves"):
            self.assertFalse(pf.is_cooldown_recipe(name, None, info), name)
        cd_plays = [{"title": "Mooncloth 95h Cooldown", "item_name": "Mooncloth", "category": "flip"},
                    {"title": "Transmute: Arcanite (47h shared CD)", "item_name": "Arcanite Bar", "category": "flip"},
                    {"title": "x", "item_name": "Arcanite Bar", "category": "flip", "max_buy": "15.49g Crystal + 0.26g Thorium Bar"},
                    {"item": "Mooncloth", "buy_below": "1.66g/Felcloth"}, {"title": "Craft", "category": "cooldown"},
                    {"item_name": "Transmute: Earth to Life"}]
        for x in cd_plays:
            self.assertTrue(pf.is_cooldown_play(x, info), x)
        # buying a cooldown OUTPUT cheap and relisting it higher is a normal flip
        for x in ({"title": "Flip Arcanite Bar", "item_name": "Arcanite Bar", "category": "flip", "max_buy": "22.10g"},
                  {"item": "Mooncloth", "buy_below": "3.40g", "target_sell": "3.90g"}, {"item_name": "Essence of Air"}):
            self.assertFalse(pf.is_cooldown_play(x, info), x)

    def test_brief_post_filter_removes_cooldowns_and_rewrites_hero_and_plan(self):
        d = {"cooldown_margins": CDS, "overnight_candidates": {"bankroll_g": 250, "stats": {"overnight_allocation_g": 150.0}, "candidates": []},
             "quant": {"items": {"7082": dict(rec(med7=5449, spd=3052.2), name="Essence of Air"),
                                 "12360": dict(rec(med7=260000, spd=1077.0), name="Arcanite Bar")}}}
        a = {"market_verdict": {"headline": "Cooldowns rule while buyout walls cap flasks & Arcanite",
                                "summary": "Mooncloth CD nets 32.30g (100% CD win rate). Liquid overnight dips offer the best flips.",
                                "top_play_now": "Mooncloth 95h CD (32.30g net at 2x Felcloth)"},
             "top_actions": [
                 {"title": "Mooncloth 95h Cooldown", "item_name": "Mooncloth", "category": "cooldown", "max_buy": "1.66g/Felcloth", "target_sell": "37.49g"},
                 {"title": "Transmute: Arcanite (47h shared CD)", "item_name": "Arcanite Bar", "category": "cooldown"},
                 {"title": "Craft Flask of Supreme Power", "item_name": "Flask of Supreme Power", "category": "craft"},
                 {"title": "Overnight Essence of Air Flip", "item_name": "Essence of Air", "category": "flip", "max_buy": "0.39g",
                  "target_sell": "0.46g", "expected_profit": "6.58g total", "batch_size": "141"},
                 {"title": "Flip Arcanite Bar", "item_name": "Arcanite Bar", "category": "flip", "max_buy": "20.00g",
                  "target_sell": "25.00g", "expected_profit": "3.75g", "batch_size": "1"}],
             "flip_candidates": [{"item": "Transmute: Arcanite", "buy_below": "15.49g", "target_sell": "25.69g"}],
             "overnight_buy_before_bed": [{"item_name": "Mooncloth CD reagents", "buy_max_g": 1.66, "relist_target_g": 37.0, "suggested_qty": 2}],
             "capital_plan": {"allocations": [{"bucket": "Cooldowns (Mooncloth + Arcanite)", "amount_gold": "20g", "play": "2x Felcloth"},
                                              {"bucket": "Overnight Buy-Before-Bed", "amount_gold": "125g", "play": "Essence of Air"}],
                              "tier_250g": "Prioritize 95h Mooncloth + 47h Arcanite CDs, then cap overnight at 125-150g (<=55g/item).",
                              "tier_500g": "Keep 100g reserve.", "tier_1000g": "Goal reached: maintain CD uptime, add herb timing.",
                              "scale_up_rule": "Never exceed 55g per overnight item or starve CD reagent gold."},
             "cycle_timing_playbook": [{"window": "Every 47h / 95h", "phase": "cooldown", "targets": "Arcanite + Mooncloth", "rationale": "x"},
                                       {"window": "Mon 7 PM", "phase": "sell", "targets": "Flasks", "rationale": "raid prep"}],
             "watchouts": ["Felcloth surged +65% in 7d; buy only the 2 needed per Mooncloth CD, not for stockpiling.",
                           "Cooldowns are the highest ROI per gold; never sit idle."]}
        out = pf.apply(a, d)
        self.assertEqual([x["item_name"] for x in out["top_actions"]], ["Essence of Air", "Arcanite Bar"])  # output flips stay
        self.assertEqual(out["flip_candidates"], [])
        self.assertEqual(out["overnight_buy_before_bed"], [])
        self.assertEqual(out["pure_flip"]["removed"], {"cooldown": 4, "not_flip": 1})
        mv = out["market_verdict"]
        self.assertEqual(mv["top_play_now"], "Overnight Essence of Air Flip: 6.58g total")
        self.assertEqual(mv["paper_top_play_now"], "Mooncloth 95h CD (32.30g net at 2x Felcloth)")
        self.assertEqual(mv["ev"]["spd"], 3052.2)
        self.assertFalse(pf.mentions_cooldown(mv["headline"]) or pf.mentions_cooldown(mv["summary"]))
        self.assertEqual(mv["summary"], "Liquid overnight dips offer the best flips.")
        cp = out["capital_plan"]
        self.assertEqual([x["bucket"] for x in cp["allocations"]], ["Overnight Buy-Before-Bed"])
        self.assertEqual(cp["tier_250g"], "Cap overnight at 125-150g (<=55g/item).")
        self.assertEqual(cp["tier_1000g"], "Add herb timing.")
        self.assertEqual(pf.strip_cooldown("Felcloth surged +65% in 7d; buy only the 2 needed per Mooncloth CD, not for stockpiling."),
                         "Felcloth surged +65% in 7d.")  # the dangling ", not for stockpiling" goes with its clause
        self.assertFalse(pf.mentions_cooldown(cp["scale_up_rule"]))
        self.assertEqual([t["phase"] for t in out["cycle_timing_playbook"]], ["sell"])
        # observed facts stay, the cooldown advice goes (the side note is the Highlights one, not a watchout)
        self.assertEqual(out["watchouts"], ["Felcloth surged +65% in 7d."])
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), d), sort_keys=True), json.dumps(out, sort_keys=True))  # idempotent

    def test_deterministic_overnight_candidates_drop_cooldown_crafts(self):
        d = {"cooldown_margins": CDS, "overnight_candidates": {"bankroll_g": 250, "stats": {}, "candidates": [
            dict(oc_cand(1, "Transmute: Arcanite", 150000, 1, 900.0, True), relist_target_copper=250000)]},
             "quant": {"items": {"1": dict(rec(med7=260000), name="Transmute: Arcanite")}}}
        pf.finalize(d)
        self.assertEqual(d["overnight_candidates"]["candidates"], [])
        self.assertEqual(d["overnight_candidates"]["stats"]["data_gate"], {"cooldown": 1})

    def test_highlights_exclude_cooldowns_and_show_one_compact_note(self):
        rows = [{"recipe_name": n, "item": {"item_id": i, "name": o}, "cost": 10000, "profit": p, "sold_per_day": 500,
                 "unit_value": 40000, "crafted_quantity": 1}
                for i, n, o, p in ((1, "Transmute: Arcanite", "Arcanite Bar", 96000), (2, "Transmute: Earth to Life", "Essence of Life", 42000),
                                   (3, "Flask of the Titans", "Flask of the Titans", 20000), (4, "Mooncloth", "Mooncloth", 300000),
                                   (5, "Mooncloth Boots", "Mooncloth Boots", 9000))]
        d = {"cooldown_margins": CDS, "crafting": {"alchemy": rows[:3], "tailoring": rows[3:]}}
        out = {p["prof"]: p for p in highlights.crafting_arbitrage(d, {})}
        self.assertEqual([r["recipe"] for r in out["Alchemy"]["rows"]], ["Flask of the Titans"])
        self.assertEqual([r["recipe"] for r in out["Tailoring"]["rows"]], ["Mooncloth Boots"])
        self.assertEqual((out["Alchemy"]["n_cooldown"], out["Tailoring"]["n_cooldown"]), (2, 1))
        self.assertEqual(highlights.cooldown_note(d), {"margins": [("Mooncloth CD", 323013), ("Arcanite CD", 86564)], "other": 1})

    def test_prompt_tells_gemini_pure_flips_only(self):
        d, _a, _sc, _h = real_pipeline()
        for prompt in (gem.single_pass_prompt(d, "-"), gem.pass1_prompt(d, "-"), gem.pass2_prompt(d, "-", {})):
            self.assertIn("PURE FLIPS ONLY", prompt)
            self.assertIn("EXCLUDE Mooncloth, every Transmute", prompt)
            self.assertIn("Buying a cooldown OUTPUT", prompt)
            self.assertIn('"category": "flip"|"timing"', prompt)
            self.assertNotIn("never starve cooldown", prompt)
            self.assertNotIn("spanning cooldowns", prompt)
        self.assertNotIn("cooldown", [c for c, _s in gem.QUANT_CTX_SHARE])

    def test_rule_based_fallback_brief_has_no_cooldown_play_or_priority(self):
        d, _a, _sc, _h = real_pipeline()
        fb = gem.build_fallback(d)
        blob = json.dumps({k: fb[k] for k in ("market_verdict", "top_actions", "capital_plan", "cycle_timing_playbook")})
        self.assertFalse(pf.mentions_cooldown(blob), blob[:300])
        self.assertTrue(all(x["category"] == "flip" for x in fb["top_actions"]))
        self.assertTrue(all(x.get("ev") for x in fb["top_actions"]))
        out = gem.apply_trap_shield(gem.build_fallback(d), d)  # the fallback survives its own post-filter
        self.assertEqual([x["item_name"] for x in out["top_actions"]], [x["item_name"] for x in fb["top_actions"]])
        self.assertEqual(out["pure_flip"]["removed"], {})  # nothing in the rule-based brief is gated away
        self.assertEqual([x["item"] for x in out["flip_candidates"]], [x["item"] for x in fb["flip_candidates"]])
        self.assertEqual(out["capital_plan"]["allocations"], fb["capital_plan"]["allocations"])
        self.assertEqual(out["cycle_timing_playbook"], fb["cycle_timing_playbook"])
        named = {pf._norm(x["item_name"]) for x in fb["top_actions"]} | {pf._norm(x["item"]) for x in fb["flip_candidates"]} \
            | {pf._norm(c["item_name"]) for c in pf.Lookup(d).live_cands()}
        for x in fb["capital_plan"]["allocations"]:  # buckets name the picks, not generic "Data-gated ..." text
            self.assertTrue(x["play"] == pf._ALLOC_HOLD or all(pf._norm(n) in named for n in x["play"].split(", ")), x)

    def test_real_page_hero_plays_and_highlights_are_pure_flips(self):
        d, a, sc, hist = real_pipeline()
        raw_d, raw_a = _REAL["raw"]
        page, _ = bd.build_page(d, a, sc, hist)
        self.assertEqual(verify.cooldown_pick_problems(page), [])
        hl = re.search(r'<section id="highlights".*?</section>', page, re.S).group(0)
        self.assertNotIn("<b>Transmute", hl)
        self.assertNotIn("<b>Mooncloth</b>", hl)
        self.assertEqual(hl.count("Cooldown crafts</b> (side note"), 1)
        for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed"):
            self.assertFalse(any(pf.is_cooldown_play(x, pf.cooldown_info(d)) for x in a[k]), k)
        # the stored data is untouched: cooldown margins + scorecard history remain
        self.assertEqual(d["cooldown_margins"], raw_d["cooldown_margins"])
        self.assertTrue(any(c.get("category") == "cooldown" for c in sc["calls"]))

    def test_verify_flags_cooldown_plan_cards_and_overnight_picks(self):
        page = ('<section id="plays" class="plan"><article class="action cat-flip" data-iid="1" data-name="x"><div></div>'
                '<h3 class="q1">Transmute: Arcanite</h3></article></section>'
                '<section id="overnight"><tr class="has-ev" data-iid="12360" data-name="Transmute: Undeath to Water" data-cost="5"></tr></section>')
        probs = verify.cooldown_pick_problems(page)
        self.assertEqual([p.split(":")[0] for p in probs], ["overnight pick", "play"])
        self.assertEqual(verify.cooldown_pick_problems(page.replace("Transmute: Arcanite", "Fused Wiring").replace("Transmute: Undeath to Water", "Runecloth")), [])

    def test_verify_flags_a_cooldown_hero(self):
        page = '<p class="hero-top" id="hero-h">Mooncloth 95h CD (32.30g)</p><section id="plays"><article class="action cat-cooldown"><div></div><h3>Transmute: Arcanite</h3></article></section>'
        self.assertEqual(len(verify.cooldown_pick_problems(page)), 2)


# --------------------------------------------------------------------------- 4. data gate


class TestDataGate(unittest.TestCase):
    def test_each_gate_reason(self):
        ok = pf.evidence(rec(med7=5000, spd=400.0))
        self.assertEqual(pf.gate(ok, 4000, 5000, 10), "net")  # 5000 x .95 - 4000 = 750/u (18.8%), x 10 = 0.75g < 1g
        self.assertEqual(pf.gate(pf.evidence(rec(days=4)), 4000, 5000, 50), "history")
        self.assertEqual(pf.gate(pf.evidence(rec(obs=7)), 4000, 5000, 50), "history")
        self.assertEqual(pf.gate(pf.evidence(None), 4000, 5000, 50), "history")
        self.assertEqual(pf.gate(pf.evidence(rec(spd=None)), 4000, 5000, 50), "volume")
        self.assertEqual(pf.gate(pf.evidence(rec(spd=19.9)), 4000, 5000, 50), "volume")
        self.assertEqual(pf.gate(pf.evidence(rec(spd=None), spd=25.0), 4000, 5000, 50), None)  # screener sold/day counts
        self.assertEqual(pf.gate(ok, None, 5000, 50), "price")
        self.assertEqual(pf.gate(ok, 4000, 5100, 50), "target")  # above the 7d median (5000 x 1.005)
        self.assertEqual(pf.gate(pf.evidence(rec(med7=None, med14=None)), 4000, 5000, 50), "target")
        self.assertIsNone(pf.gate(pf.evidence(rec(med7=None, med14=5200)), 4000, 5100, 50))  # 14d median when no 7d
        self.assertEqual(pf.gate(ok, 4400, 5000, 50), "roi")  # 350/4400 = 8%
        self.assertEqual(pf.gate(ok, 4000, 5000, 50, net_unit_c=300), "roi")  # deposit-adjusted net decides
        self.assertIsNone(pf.gate(ok, 4000, 5000, 14))  # 750 x 14 = 1.05g

    def test_evidence_text(self):
        self.assertEqual(pf.ev_text(pf.evidence(rec(obs=20, days=7, med7=5449, spd=3052.2))), "n20 · 7d · 3,052 sold/d · ≤ 7d med 0.54g (n7)")
        self.assertEqual(pf.ev_text(None), "")

    def test_finalize_gates_counts_and_is_idempotent(self):
        d = {"overnight_candidates": {"bankroll_g": 250, "stats": {"overnight_allocation_g": 150.0}, "candidates": [
            oc_cand(1, "Good Herb", 4000, 100, 300.0, True, mult=1.25),  # 4000 -> 5000: 18.75% ROI, 7.5g
            oc_cand(2, "New Herb", 4000, 100, 300.0, True, mult=1.25),  # no history
            dict(oc_cand(3, "Quiet Ore", 4000, 100, None, True, mult=1.25)),  # sold/day unknown everywhere
            oc_cand(4, "Spiky Dust", 4000, 100, 300.0, True, mult=1.6),  # target 6400 > median 5000
            oc_cand(5, "Thin Cloth", 4000, 100, 300.0, True, mult=1.15),  # 9.25% ROI
            oc_cand(6, "Tiny Gem", 4000, 2, 300.0, True, mult=1.25)]},  # 0.15g
            "quant": {"items": {str(i): dict(rec(med7=5000, spd=None if i == 3 else 300.0), name=n)
                                for i, n in ((1, "Good Herb"), (3, "Quiet Ore"), (4, "Spiky Dust"), (5, "Thin Cloth"), (6, "Tiny Gem"))}}}
        self.assertEqual(pf.finalize(d), {"history": 1, "net": 1, "roi": 1, "target": 1, "volume": 1})
        oc = d["overnight_candidates"]
        self.assertEqual([c["item_name"] for c in oc["candidates"]], ["Good Herb"])
        self.assertEqual(oc["candidates"][0]["ev"], {"n": 20, "d": 7, "spd": 300.0, "med": 5000, "mw": 7, "mn": 7})
        self.assertEqual(oc["stats"]["candidates_returned"], 1)
        self.assertTrue(oc["candidates"][0]["fits_overnight_budget"])
        snap = copy.deepcopy(d)
        pf.finalize(d)
        self.assertEqual(d, snap)

    def test_gemini_picks_gated_with_reasons_and_untrusted_net(self):
        d = {"overnight_candidates": {"bankroll_g": 250, "stats": {}, "candidates": []},
             "quant": {"items": {"10": dict(rec(med7=5000, spd=300.0), name="Good Herb"),
                                 "11": dict(rec(med7=1000, spd=300.0), name="Ring"),
                                 "12": dict(rec(days=3), name="Fresh Item")}}}
        a = {"top_actions": [{"title": "Flip Ring", "item_name": "Ring", "category": "flip", "max_buy": "0.07g", "target_sell": "0.09g",
                              "batch_size": "1"},
                             {"title": "Flip Fresh Item", "item_name": "Fresh Item", "category": "flip", "max_buy": "1g", "target_sell": "2g"},
                             {"title": "Flip Mystery", "item_name": "Unknown Thing", "category": "flip", "max_buy": "cheap", "target_sell": "high"}],
             "flip_candidates": [{"item": "Good Herb", "buy_below": "0.40g", "target_sell": "0.50g", "batch_size": "20 units"},
                                 {"item": "Good Herb", "buy_below": "whatever", "target_sell": "0.50g"}],
             "overnight_buy_before_bed": [{"item_name": "Good Herb", "item_id": 10, "buy_max_g": 0.4, "relist_target_g": 0.5,
                                           "suggested_qty": 40, "max_budget_g": 16.0, "est_net_profit_g": 99.0}]}
        out = pf.apply(a, d)
        self.assertEqual(out["pure_flip"]["removed"], {"history": 2, "net": 1, "price": 1})
        self.assertEqual([x["item"] for x in out["flip_candidates"]], ["Good Herb"])
        self.assertEqual(out["flip_candidates"][0]["ev"]["med"], 5000)
        (p,) = out["overnight_buy_before_bed"]
        self.assertEqual((p["est_net_profit_g"], p["paper_est_net_profit_g"]), (3.0, 99.0))  # (0.5 x .95 - .4) x 40
        self.assertTrue(p["fits_overnight_budget"])
        # no Gemini top action survived and the screener has nothing -> deterministic quant flips, else "hold gold"
        self.assertEqual([x["title"] for x in out["top_actions"]], [pf.HOLD_ACTION["title"]])
        self.assertEqual(out["market_verdict"]["top_play_now"], pf.HOLD_ACTION["title"])

    def test_deterministic_flip_actions_from_quant_flips(self):
        d = {"overnight_candidates": {"candidates": []}, "quant": {"items": {
            "20": dict(rec(med7=5000, spd=300.0), name="Liquid Ring", strategy="Flips", trap={"v": "ok"}, conf_band="medium",
                       targets={"buy": 4000, "sell": 5000, "buy_now": True}, sizing={"qty": 30, "max_g": 12.0}),
            "21": dict(rec(med7=5000, spd=300.0), name="Pricey Ring", strategy="Flips", trap={"v": "ok"},
                       targets={"buy": 4000, "sell": 5000, "buy_now": False}, sizing={"qty": 30, "max_g": 12.0}),
            "22": dict(rec(med7=5000, spd=300.0), name="Blocked Ring", strategy="Flips", trap={"v": "block"},
                       targets={"buy": 4000, "sell": 5000, "buy_now": True}, sizing={"qty": 30, "max_g": 12.0})}}}
        acts = pf.flip_actions(d)
        self.assertEqual([(x["item_name"], x["category"], x["expected_profit"]) for x in acts],
                         [("Liquid Ring", "flip", "2.25g net (30u, +19% ROI)")])
        self.assertEqual(acts[0]["ev"]["n"], 20)

    def test_headline_picks_render_their_evidence(self):
        d, a, sc, hist = real_pipeline()
        page, _ = bd.build_page(d, a, sc, hist, track=flip_setups.proven_table())  # every pick proven: presentation only
        brief = re.search(r'<section id="brief".*?</section>', page, re.S).group(0)
        plays = re.search(r'<section id="plays".*?</section>', page, re.S).group(0)
        on = re.search(r'<section id="overnight".*?</section>', page, re.S).group(0)
        self.assertIn('class="pf-ev"', brief)
        # every Tonight's-plan card carries its data-gate evidence
        self.assertEqual(plays.count('class="pf-ev"'), sum(1 for x in a["top_actions"] if x.get("ev")))
        self.assertEqual(on.count('class="pf-ev"'), on.count('<tr class="has-ev"'))
        held = re.search(r"Pure flips only — screener picks held back: ([^.<]*)", on)
        self.assertIsNotNone(held, "the overnight section always states how many screener picks the data gate held back")
        # the stated per-reason counts add up to the data gate's own total (0 when nothing was held back)
        self.assertEqual(sum(int(n) for n in re.findall(r"(?:^|· )(\d+) ", held.group(1))),
                         sum(int(v) for v in (d["overnight_candidates"]["stats"].get("data_gate") or {}).values()))
        for x in a["top_actions"] + a["flip_candidates"] + a["overnight_buy_before_bed"]:
            if x.get("item_name") or x.get("item"):
                ev = x["ev"]
                self.assertGreaterEqual((ev["d"], ev["n"]), (pf.PF_MIN_DAYS, pf.PF_MIN_OBS))
                self.assertGreaterEqual(ev["spd"], pf.PF_MIN_SPD)
        for c in d["overnight_candidates"]["candidates"]:
            self.assertLessEqual(c["relist_target_copper"], c["ev"]["med"] * pf.PF_TARGET_TOL)
            self.assertGreaterEqual(c["est_net_profit_g"], pf.PF_MIN_NET_G)

    def test_held_back_line_shows_zero_when_nothing_was_held_back(self):
        d, a, sc, hist = real_pipeline()
        d["overnight_candidates"]["stats"]["data_gate"] = {}
        d["overnight_candidates"]["data_gated"] = []
        page, _ = bd.build_page(d, a, sc, hist, track=flip_setups.proven_table())
        on = re.search(r'<section id="overnight".*?</section>', page, re.S).group(0)
        self.assertIn("Pure flips only — screener picks held back: 0.", on)

    def test_removed_totals_report(self):
        d = {"overnight_candidates": {"stats": {"data_gate": {"volume": 3, "net": 2}}}}
        a = {"pure_flip": {"removed": {"net": 4, "cooldown": 2}}}
        self.assertEqual(pf.removed_total(d, a), {"volume": 3, "net": 6, "cooldown": 2})


# --------------------------------------------------------------------------- 5. review follow-ups: no cooldown advice anywhere


def brief_latest() -> dict:
    return {"cooldown_margins": CDS, "overnight_candidates": {"bankroll_g": 250, "stats": {"overnight_allocation_g": 150.0}, "candidates": []},
            "quant": {"items": {"7082": dict(rec(med7=5449, spd=3052.2), name="Essence of Air"),
                                "1": dict(rec(med7=5000, spd=400.0), name="Basalt Necklace"),
                                "2": dict(rec(med7=5000, spd=400.0), name="Amber Hoop"),
                                "3": dict(rec(med7=17000, spd=2699.0), name="Felcloth"),
                                "4": dict(rec(med7=90000, days=3), name="Waylaid Crate: Apprentice Parts")}}}


def brief() -> dict:
    return {"market_verdict": {"top_play_now": "Overnight Essence of Air Flip"},
            "top_actions": [{"title": "Overnight Essence of Air Flip", "item_name": "Essence of Air", "category": "flip", "max_buy": "0.39g",
                             "target_sell": "0.46g", "expected_profit": "6.58g net (141u)", "batch_size": "141"}],
            "flip_candidates": [{"item": "Basalt Necklace", "buy_below": "0.40g", "target_sell": "0.50g", "batch_size": "20 units"},
                                {"item": "Amber Hoop", "buy_below": "0.45g", "target_sell": "0.50g", "batch_size": "40"},
                                {"item": "Jacinth Circle", "buy_below": "0.70g", "target_sell": "0.99g", "batch_size": "3"}],
            "overnight_buy_before_bed": [{"item_name": "Waylaid Crate: Apprentice Parts", "buy_max_g": 6.0, "relist_target_g": 9.0, "suggested_qty": 2}]}


class TestReviewFollowups(unittest.TestCase):
    def test_plan_gate_line_has_no_cooldown_numbers(self):
        # the old KPI strip (cooldown margin tiles, flask profit) is gone: the plan shows only the pure-flip pick count
        d = {"cooldown_margins": {k: dict(v, series=[{"net": 300000}, {"net": 323013}], formula="round(x) - y") for k, v in CDS.items()},
             "crafting": {"alchemy": [{"recipe_name": "Flask of the Titans", "profit": 20000, "unit_value": 40000, "cost": 20000, "sold_per_day": 12}]},
             "overnight_candidates": {"stats": {"data_gate": {"volume": 3}}, "candidates": [{"item_name": "Fused Wiring"}, {"item_name": "x", "fits_overnight_budget": False}]}}
        a = {"top_actions": [{"title": "Flip A", "ev": {"n": 9}}, dict(pf.HOLD_ACTION)], "flip_candidates": [{"item": "B"}],
             "pure_flip": {"removed": {"cooldown": 2}}}
        html = bd.render_plan_gate(d, a)
        text = re.sub(r"<[^>]+>", " ", html)
        self.assertFalse(pf.mentions_cooldown(text), text)
        self.assertNotIn("CD Net Profit", html)
        self.assertNotIn("Mooncloth", html)
        self.assertNotIn("Flask", html)
        self.assertIn('<b class="pos">3</b> pure-flip picks', html)  # 1 gated play + 1 flip + 1 fitted overnight pick (hold excluded)
        self.assertIn("1 plays · 1 flips · 1 overnight", html)
        self.assertIn("5 held back by the data gate", html)  # 3 screener + 2 brief
        self.assertIn('<b class="muted">0</b> pure-flip picks', bd.render_plan_gate({}, {}))

    def test_pattern_calls_lose_cooldown_advice_but_keep_observed_signal(self):
        a = brief()
        a["pattern_calls"] = [
            {"item": "Felcloth", "pattern": "breakout", "signal": "7d +65% (1.01g -> 1.66g), 2699 sold/d",
             "action": "Buy 2x on late-night dips (-8.9%) strictly for Mooncloth CD."},
            {"item": "Arcanite Bar", "pattern": "steady_floor", "signal": "vol 2.4%, 96% buyout wall at 25.64g",
             "action": "Do not flip; only sell CD-transmuted bars."},
            {"item": "Mooncloth", "pattern": "steady_floor", "signal": "Mooncloth CD nets 32.30g every 95h", "action": "Run the Mooncloth CD."},
            {"item": "Transmute: Arcanite", "pattern": "breakout", "signal": "7d +3%", "action": "Transmute now"},
            {"item": "Essence of Air", "pattern": "dip_rebound", "signal": "now 0.39g vs med14 0.54g", "action": "Buy <=0.39g, relist 0.46g AM."}]
        out = pf.apply(a, brief_latest())
        calls = {c["item"]: c for c in out["pattern_calls"]}
        self.assertEqual(list(calls), ["Felcloth", "Arcanite Bar", "Essence of Air"])
        self.assertEqual(calls["Felcloth"]["signal"], "7d +65% (1.01g -> 1.66g), 2699 sold/d")
        self.assertEqual(calls["Felcloth"]["action"], "")
        self.assertEqual(calls["Arcanite Bar"]["action"], "Do not flip.")
        self.assertEqual(calls["Essence of Air"]["action"], "Buy <=0.39g, relist 0.46g AM.")
        for c in out["pattern_calls"]:
            self.assertFalse(pf.mentions_cooldown(c["signal"]) or pf.mentions_cooldown(c["action"]), c)
        html = bd.render_patterns(out) + bd.render_flip_list(out, brief_latest())
        self.assertNotIn("Mooncloth", html)
        self.assertEqual(html.count("<b>Action:</b>"), 2)  # an emptied action renders no "Action:" line
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), brief_latest()), sort_keys=True), json.dumps(out, sort_keys=True))

    def test_playbook_targets_lose_cooldown_reagents(self):
        self.assertTrue(pf.mentions_cooldown("Mooncloth reagents"))
        self.assertTrue(pf.mentions_cooldown("Felcloth for the Mooncloth"))
        self.assertFalse(pf.mentions_cooldown("Watch for Arcanite Bar dips"))
        self.assertFalse(pf.mentions_cooldown("Mooncloth Boots"))
        a = brief()
        a["cycle_timing_playbook"] = [
            {"window": "Mon 2AM-12PM CT", "phase": "buy", "targets": "Fused Wiring, Mooncloth reagents",
             "rationale": "Fused Wiring best buy Mon off-peak; Felcloth dips -8.9% late night."},
            {"window": "Wed-Fri Off-Peak", "phase": "buy", "targets": "Arcane Crystal, Thorium Bar",
             "rationale": "Arcane Crystal dips Wed off-peak; Thorium Bar low Fri."},
            {"window": "Mon 7PM-Tue 9AM CT", "phase": "sell", "targets": "Arcanite Bar, Essence of Air",
             "rationale": "Pre-reset peak; Essence of Air +36% reset vs midwk."},
            {"window": "Every 47h / 95h", "phase": "hold", "targets": "Arcanite Bar", "rationale": "x"},
            {"window": "Tue", "phase": "buy", "targets": "Felcloth + Arcanite mats", "rationale": "for Mooncloth uptime"}]
        out = pf.apply(a, brief_latest())
        pb = out["cycle_timing_playbook"]
        self.assertEqual([t["targets"] for t in pb], ["Fused Wiring", "Arcanite Bar, Essence of Air"])  # selling the output is a flip
        self.assertEqual(pb[0]["rationale"], "Fused Wiring best buy Mon off-peak.")
        self.assertEqual(pb[1]["rationale"], "Pre-reset peak; Essence of Air +36% reset vs midwk.")
        for t in pb:
            self.assertFalse(any(pf.mentions_cooldown(t[k]) for k in ("window", "targets", "rationale")), t)
        # a cooldown reagent that is itself a surviving flip pick stays a buy target
        a = brief()
        a["flip_candidates"].append({"item": "Felcloth", "buy_below": "1.30g", "target_sell": "1.70g", "batch_size": "10 units"})
        a["cycle_timing_playbook"] = [{"window": "Wed", "phase": "buy", "targets": "Felcloth, Arcane Crystal", "rationale": "Felcloth dips Wed."}]
        out = pf.apply(a, brief_latest())
        self.assertEqual(out["cycle_timing_playbook"], [{"window": "Wed", "phase": "buy", "targets": "Felcloth", "rationale": "Felcloth dips Wed."}])
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), brief_latest()), sort_keys=True), json.dumps(out, sort_keys=True))

    def test_capital_plan_names_only_surviving_picks(self):
        a = brief()
        a["capital_plan"] = {"allocations": [
            {"bucket": "Overnight Buy-Before-Bed", "amount_gold": "125g", "play": "Essence of Air, Waylaid Crates", "expected_return": "+25.73g est net"},
            {"bucket": "Liquid Flips & Resets", "amount_gold": "45g", "play": "Amber Hoop, Jacinth Circle small batches", "expected_return": "+12-20g"},
            {"bucket": "Overnight extras", "amount_gold": "20g", "play": "Jacinth Circle", "expected_return": "+3g"},
            {"bucket": "Reset buffer", "amount_gold": "10g", "play": "Keep for Tue reset dips", "expected_return": "—"}]}
        out = pf.apply(a, brief_latest())
        self.assertEqual({x["i"] for x in out["pure_flip"]["items"]}, {"Amber Hoop", "Jacinth Circle", "Waylaid Crate: Apprentice Parts"})
        al = out["capital_plan"]["allocations"]
        self.assertEqual([x["play"] for x in al], ["Essence of Air", "Basalt Necklace", pf._ALLOC_HOLD, "Keep for Tue reset dips"])
        self.assertEqual([x["expected_return"] for x in al], ["see the picks", "see the picks", "0g", "—"])
        self.assertEqual(al[1]["paper_play"], "Amber Hoop, Jacinth Circle small batches")
        self.assertNotIn("paper_play", al[3])
        for x in al:
            for gone in ("Amber Hoop", "Jacinth", "Waylaid"):
                self.assertNotIn(gone, x["play"])
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), brief_latest()), sort_keys=True), json.dumps(out, sort_keys=True))
        # deterministic: the same brief gives the same plan
        self.assertEqual(json.dumps(pf.apply(brief() | {"capital_plan": copy.deepcopy(a["capital_plan"])}, brief_latest())["capital_plan"]),
                         json.dumps(out["capital_plan"]))

    def test_watchouts_keep_the_fact_and_lose_the_cooldown_advice(self):
        a = brief()
        a["watchouts"] = ["Felcloth surged +65% in 7d; buy only the 2 needed per Mooncloth CD, not for stockpiling.",
                          "Cooldowns are the highest ROI per gold; never sit idle.",
                          "Arcanite Bar (96%) and Mooncloth (84%) have heavy buyout walls; never flip them from AH."]
        out = pf.apply(a, brief_latest())
        self.assertEqual(out["watchouts"], ["Felcloth surged +65% in 7d.",
                                            "Arcanite Bar (96%) and Mooncloth (84%) have heavy buyout walls; never flip them from AH."])

    def test_qty_never_reads_a_gold_amount(self):
        self.assertEqual(pf._qty_of({"expected_profit": "6.58g total"}, "batch_size", "expected_profit"), 1)
        self.assertEqual(pf._qty_of({"batch_size": "6.58g total"}, "batch_size", "expected_profit"), 1)
        self.assertEqual(pf._qty_of({"batch_size": "2g"}, "batch_size"), 1)
        self.assertEqual(pf._qty_of({"expected_profit": 6.58}, "batch_size", "expected_profit"), 1)
        self.assertEqual(pf._qty_of({"expected_profit": "+91% ROI, 1.5x"}, "batch_size", "expected_profit"), 1)
        self.assertEqual(pf._qty_of({"batch_size": "141"}, "batch_size", "expected_profit"), 141)
        self.assertEqual(pf._qty_of({"batch_size": 20}, "batch_size"), 20)
        self.assertEqual(pf._qty_of({"batch_size": "1,200 units"}, "batch_size"), 1200)
        self.assertEqual(pf._qty_of({"batch_size": "—", "expected_profit": "6.58g net (12u, +30% ROI)"}, "batch_size", "expected_profit"), 12)
        self.assertEqual(pf._qty_of({"batch_size": "20", "sizing": {"qty": 7}}, "batch_size"), 7)
        # a gold-only action is gated as ONE unit: 0.47s x 1 is far below the 1g net floor
        a = {"top_actions": [{"title": "Flip Essence of Air", "item_name": "Essence of Air", "category": "flip", "max_buy": "0.39g",
                              "target_sell": "0.46g", "expected_profit": "6.58g total"}]}
        out = pf.apply(a, brief_latest())
        self.assertEqual(out["pure_flip"]["removed"], {"net": 1})

    def test_concentration_ignores_cooldown_crafts(self):
        felcloth = [{"name": "Felcloth", "unit_price": 17000, "quantity": 2}]
        rows = [{"recipe_name": n, "item": {"name": n}, "cost": 40000, "profit": p, "sold_per_day": 5, "reagents": felcloth, "trap": {"v": "ok", "net_g": p / 1e4}}
                for n, p in (("Mooncloth", 300000), ("Felcloth Gloves", 150000), ("Felcloth Bag", 20000))]
        d = {"cooldown_margins": CDS, "crafting": {"tailoring": rows}}
        conc = [c for c in tf.concentration(d) if c["scope"] == "crafting"]
        self.assertTrue(conc)
        for c in conc:
            self.assertNotIn("Mooncloth", c["picks"])
            self.assertEqual(c["of"], 2)

    def test_verify_flags_cooldown_advice_blocks(self):
        page = ('<section class="kpis" aria-label="k"><div class="kpi"><p class="kpi-label">Mooncloth CD Net Profit</p></div></section>'
                '<p class="paction"><b>Action:</b> Buy 2x strictly for Mooncloth CD.</p>'
                '<p class="pb-targets"><b>Targets:</b> Fused Wiring, Mooncloth reagents</p>'
                '<div class="alloc-head"><h3>Cooldowns (Mooncloth + Arcanite)</h3></div>'
                '<p class="alloc-play">2x Felcloth for Mooncloth</p>')
        probs = verify.cooldown_pick_problems(page)
        self.assertEqual([p.split(":")[0] for p in probs], ["kpi", "pattern action", "playbook target", "capital bucket", "capital play"])
        clean = ('<section class="kpis"><p>Pure-Flip Picks</p></section><p class="paction"><b>Action:</b> Do not flip.</p>'
                 '<p class="pb-targets"><b>Targets:</b> Arcanite Bar, Essence of Air</p><p class="alloc-play">Essence of Air</p>')
        self.assertEqual(verify.cooldown_pick_problems(clean), [])

    def test_real_page_advice_blocks_are_cooldown_free(self):
        d, a, sc, hist = real_pipeline()
        page, _ = bd.build_page(d, a, sc, hist)
        self.assertEqual(verify.cooldown_pick_problems(page), [])
        plan = re.search(r'<section id="plays".*?</section>', page, re.S).group(0)
        self.assertIn("pure-flip picks", plan)
        self.assertNotIn("CD Net Profit", plan)
        self.assertFalse(pf.mentions_cooldown(re.sub(r"<[^>]+>", " ", plan)))
        # cooldown data stays: the compact side note and the margin chart
        self.assertIn("Cooldown crafts</b> (side note", page)
        self.assertIn("Net CD Margin", page)
        survivors = {pf._norm(x.get("item_name") or x.get("item")) for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed")
                     for x in a[k]} | {pf._norm(c["item_name"]) for c in d["overnight_candidates"]["candidates"]}
        for x in (a.get("capital_plan") or {}).get("allocations") or []:
            # the hold line and a reserve bucket that names no item ("Cash reserve: Hold cash ...") are not pick lists
            if x["play"] != pf._ALLOC_HOLD and not pf._RESERVE_RE.search(str(x.get("bucket") or "")):
                for piece in pf._LIST_RE.split(x["play"]):
                    self.assertTrue(not piece.strip() or any(s and s in pf._norm(piece) for s in survivors), (x["play"], piece))
        for p in a.get("pattern_calls") or []:
            self.assertFalse(pf.mentions_cooldown(p.get("action")), p)


# --------------------------------------------------------------------------- live-brief follow-ups (2026-12-28 17:44 data)


def rounding_latest() -> dict:
    """A screener candidate that clears 10% ROI only at its exact copper (1500c -> 1748c, 6c deposit loss: +10.3%) but
    not at the 0.01g prices the brief shows (0.15g -> 0.17g: +7.3%), plus a clean one."""
    d = brief_latest()
    d["overnight_candidates"]["candidates"] = [
        dict(oc_cand(18588, "Ez-Thro Dynamite II", 1500, 110, 1265.5, True), relist_target_copper=1748, relist_target_g=0.17,
             est_net_profit_g=1.71, trap={"deposit_loss_unit": 6}),
        dict(oc_cand(7082, "Essence of Air", 3900, 141, 3052.2, True), relist_target_copper=5200, relist_target_g=0.52, est_net_profit_g=14.69)]
    d["quant"]["items"]["18588"] = dict(rec(med7=1874, spd=1265.5), name="Ez-Thro Dynamite II")
    return d


class TestLiveBriefFollowups(unittest.TestCase):
    def test_deterministic_actions_pass_the_gate_at_their_shown_prices(self):
        d = rounding_latest()
        self.assertEqual(pf.gate(pf.evidence(pf.Lookup(d).rec(18588)), 1500, 1748, 110, 1748 * 0.95 - 1500 - 6), None)  # exact copper
        acts = pf.flip_actions(d)
        self.assertEqual([a["item_name"] for a in acts], ["Essence of Air"])
        self.assertEqual(pf.pick_reason("top_actions", pf._action("Ez-Thro Dynamite II", 18588, 1500, 1748, 110, 154.6, {}, "", "", "", "", None),
                                        pf.Lookup(d)), "roi")
        # used as the replacement top actions of a brief with no surviving flip: the result is idempotent
        out = pf.apply({"top_actions": [{"title": "Run Mooncloth CD", "item_name": "Mooncloth", "category": "cooldown"}]}, d)
        self.assertEqual([a["item_name"] for a in out["top_actions"]], ["Essence of Air"])
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), d), sort_keys=True), json.dumps(out, sort_keys=True))
        # the capital plan and a buy phase never name the candidate that fails at its shown prices
        self.assertEqual([c["item_name"] for c in pf.Lookup(d).live_cands()], ["Essence of Air"])

    def test_generic_capital_plan_play_is_replaced_by_the_surviving_picks(self):
        d = rounding_latest()
        a = brief() | {"overnight_buy_before_bed": []}
        a["capital_plan"] = {"allocations": [
            {"bucket": "Overnight Buy-Before-Bed", "amount_gold": "72g", "play": "Clean Trap-Shield crates, scales, dynamite + sized-down warns",
             "expected_return": "+11.55g est net"},
            {"bucket": "Liquid Flips", "amount_gold": "38g", "play": "Basalt Necklace, small batches", "expected_return": "+5g"},
            {"bucket": "Reset buffer", "amount_gold": "10g", "play": "Keep for Tue reset dips", "expected_return": "—"},
            {"bucket": "Extras", "amount_gold": "5g", "play": "Ez-Thro Dynamite II", "expected_return": "+1.71g"}]}
        out = pf.apply(a, d)
        al = out["capital_plan"]["allocations"]
        self.assertEqual([x["play"] for x in al], ["Essence of Air", "Basalt Necklace", "Keep for Tue reset dips", pf._ALLOC_HOLD])
        self.assertEqual([x["expected_return"] for x in al], ["see the picks", "see the picks", "—", "0g"])
        self.assertEqual(al[0]["paper_play"], "Clean Trap-Shield crates, scales, dynamite + sized-down warns")
        self.assertNotIn("paper_play", al[2])
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), d), sort_keys=True), json.dumps(out, sort_keys=True))  # idempotent
        # a family prefix alone is generic when one of its members was gated ("Waylaid Crates")
        a = brief()
        a["capital_plan"] = {"allocations": [{"bucket": "Overnight", "amount_gold": "9g", "play": "Waylaid Crates", "expected_return": "+3g"}]}
        self.assertNotIn("Waylaid", pf.apply(a, brief_latest())["capital_plan"]["allocations"][0]["play"])

    def test_cooldown_margin_comparisons_are_cooldown_promotion(self):
        for t in ("Arcanite wins on net margin (8.08g vs 7.45g) and velocity (1077 vs 177 sold/d).",
                  "Mooncloth beats Arcanite this week.", "Legionite over Arcanite", "Mooncloth margin is 32.62g per cycle."):
            self.assertTrue(pf.mentions_cooldown(t), t)
        for t in ("Mooncloth (88% wall) and Flask of Distilled Wisdom (76% wall) are not flip candidates.",
                  "Arcanite Bar (96%) and Mooncloth (84%) have heavy buyout walls; never flip them from AH.",
                  "Avoid high-supply buyout walls like Arcanite Bar (97%) and Mooncloth (88%).",
                  "Arcanite Bar now 6.1g vs 7g median.", "Arcanite Bar flip margin 12% after the cut.", "Mooncloth Bag margin 12%."):
            self.assertFalse(pf.mentions_cooldown(t), t)
        a = brief()
        a["market_verdict"] |= {"headline": "Cooldowns + High-Liquidity Overnight Crates Ahead of Tue Reset",
                                "summary": "Arcanite beats Legionite on margin. Deploy overnight capital ahead of the reset."}
        a["watchouts"] = ["Transmute: Arcanite and Legionite share ONE 47h CD; Arcanite wins on net margin (8.08g vs 7.45g) and velocity (1077 vs 177 sold/d).",
                          "Mooncloth (88% wall) and Flask of Distilled Wisdom (76% wall) are not flip candidates; only craft Mooncloth via CD."]
        a["capital_plan"] = {"allocations": [{"bucket": "Flips", "amount_gold": "9g", "play": "Essence of Air", "expected_return": "+3g"}],
                             "tier_250g": "Prioritize CDs (100% win) + <=75g overnight + <=40g flips; hold 120g+ cash reserve.",
                             "tier_500g": "Scale overnight to 150g across 6-8 clean items; add Flask of Natural Precision crafts.",
                             "tier_1000g": "Mooncloth outearns Arcanite; expand liquid flips to 200g."}
        a["cycle_timing_playbook"] = [{"window": "Wed", "phase": "buy", "targets": "Essence of Air",
                                       "rationale": "Mid-week dips; Arcanite wins over Legionite on margin."}]
        out = pf.apply(a, brief_latest())
        self.assertEqual(out["watchouts"], ["Mooncloth (88% wall) and Flask of Distilled Wisdom (76% wall) are not flip candidates."])
        self.assertEqual(out["market_verdict"]["headline"], "High-Liquidity Overnight Crates Ahead of Tue Reset")
        self.assertEqual(out["market_verdict"]["summary"], "Deploy overnight capital ahead of the reset.")
        cp = out["capital_plan"]
        self.assertEqual(cp["tier_250g"], "<=75g overnight + <=40g flips; hold 120g+ cash reserve.")
        self.assertEqual(cp["tier_500g"], "Scale overnight to 150g across 6-8 clean items.")  # tiers stay about flips
        self.assertEqual(cp["tier_1000g"], "Expand liquid flips to 200g.")
        self.assertEqual(out["cycle_timing_playbook"][0]["rationale"], "Mid-week dips.")
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), brief_latest()), sort_keys=True), json.dumps(out, sort_keys=True))

    def test_playbook_and_pattern_calls_never_push_a_gated_item(self):
        a = brief()
        a["cycle_timing_playbook"] = [{"window": "Tonight", "phase": "buy", "targets": "Essence of Air, Jacinth Circle, Arcane Crystals",
                                       "rationale": "Late-night dips."},
                                      {"window": "Tue", "phase": "sell", "targets": "Jacinth Circle, Essence of Air", "rationale": "Reset demand."}]
        a["pattern_calls"] = [{"item": "Jacinth Circle", "pattern": "dip_rebound", "signal": "now 0.55g vs med14 1.49g",
                               "action": "Buy small batch <=0.55g, sell 0.82g into reset."},
                              {"item": "Amber Hoop", "pattern": "falling_knife", "signal": "7d -25%", "action": "Avoid; do not buy."},
                              {"item": "Essence of Air", "pattern": "dip_rebound", "signal": "z -3", "action": "Buy <=0.39g."}]
        d = brief_latest()
        d["cooldown_margins"] = dict(CDS) | {"arcanite": {"product": "Arcanite Bar", "reagents": [{"name": "Arcane Crystal"}, {"name": "Thorium Bar"}]}}
        out = pf.apply(a, d)
        why = {x["i"]: x["r"] for x in out["pure_flip"]["items"]}
        self.assertEqual(why["Jacinth Circle"], "history")  # gated, so not a buy target / buy call (a sell target may stay)
        self.assertEqual([t["targets"] for t in out["cycle_timing_playbook"]], ["Essence of Air", "Jacinth Circle, Essence of Air"])
        calls = {p["item"]: p for p in out["pattern_calls"]}
        self.assertEqual(calls["Jacinth Circle"]["action"], "Not a pick: held back by the data gate (history <5d/8 obs).")
        self.assertEqual(calls["Jacinth Circle"]["signal"], "now 0.55g vs med14 1.49g")  # the observation stays
        self.assertEqual(calls["Amber Hoop"]["action"], "Avoid; do not buy.")  # a warning is not a buy call
        self.assertEqual(calls["Essence of Air"]["action"], "Buy <=0.39g.")
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), d), sort_keys=True), json.dumps(out, sort_keys=True))

    def test_leaky_live_brief_has_no_cooldown_comparison_or_stale_bucket(self):
        # the leaky parts of the 2026-12-28 17:44 live brief, verbatim (fixture: the live data has moved on since)
        a = brief()
        a["watchouts"] = [
            "Trap Shield hard-blocked 103 of 225 items; never chase inflated-anchor BoEs or Waylaid Crate: Earthly Expert Herbs.",
            "Transmute: Arcanite and Legionite share ONE 47h CD; Arcanite wins on net margin (8.08g vs 7.45g) and velocity (1077 vs 177 sold/d).",
            "Do NOT level Tailoring to 250 for Mooncloth—it unlocks at 230 in Forever and is already available at 240.",
            "Mooncloth (88% wall) and Flask of Distilled Wisdom (76% wall) are not flip candidates; only craft Mooncloth via CD."]
        a["capital_plan"] = {"starting_capital": "250g", "reserve_gold": "120g", "allocations": [
            {"bucket": "Cooldowns (Mooncloth + Arcanite)", "amount_gold": "20g", "play": "2x Felcloth + 1x Arcane Crystal + 1x Thorium Bar",
             "expected_return": "+40.70g net per cycle", "risk": "low"},
            {"bucket": "Overnight Buy-Before-Bed", "amount_gold": "72g", "play": "Clean Trap-Shield crates, scales, dynamite + sized-down warns",
             "expected_return": "+11.55g est net", "risk": "medium"},
            {"bucket": "Liquid Flips", "amount_gold": "38g", "play": "Jacinth Circle, Amber Hoop, Savannah Ring (thin-supply resets)",
             "expected_return": "+12-20g est net", "risk": "medium"}],
            "tier_250g": "Prioritize CDs (100% win) + <=75g overnight + <=40g flips; hold 120g+ cash reserve.",
            "tier_500g": "Scale overnight to 150g across 6-8 clean items; add Flask of Natural Precision crafts.",
            "tier_1000g": "Run max CDs on schedule, expand liquid flips to 200g, diversify into higher-ticket reagents.",
            "scale_up_rule": "Only raise per-item cap above 55g after 3 consecutive graded overnight hits."}
        a["cycle_timing_playbook"] = [
            {"window": "10 PM-2 AM CT (Tonight)", "phase": "buy", "targets": "Waylaid Crate: Expert Parts, Black Dragonscale, Ez-Thro Dynamite II",
             "rationale": "Capture late-night dip listings ahead of Tue 9 AM CT reset."},
            {"window": "Wed-Fri Off-Peak (2 AM-12 PM CT)", "phase": "buy", "targets": "Arcane Crystal, Dreamfoil, Felcloth",
             "rationale": "Mid-week restock dips after raid nights; best entry for CDs."},
            {"window": "On Cooldown (95h / 47h)", "phase": "cooldown", "targets": "Mooncloth (95h), Transmute: Arcanite (47h)",
             "rationale": "Guaranteed 32.62g + 8.08g net after 5% AH cut with 100% track record."}]
        # Ez-Thro Dynamite II at the brief's 0.01g prices fails the 10% ROI gate (see rounding_latest)
        a["overnight_buy_before_bed"].append({"item_name": "Ez-Thro Dynamite II", "item_id": 18588, "buy_max_g": 0.15,
                                              "relist_target_g": 0.17, "suggested_qty": 110})
        d = rounding_latest()
        pf.finalize(d)
        self.assertTrue(any(pf.compares_cooldowns(w) for w in a["watchouts"]))  # the leak this guards against
        out = pf.apply(copy.deepcopy(a), d)
        self.assertEqual(out["watchouts"], [a["watchouts"][0], "Mooncloth (88% wall) and Flask of Distilled Wisdom (76% wall) are not flip candidates."])
        cp = out["capital_plan"]
        self.assertEqual([x["bucket"] for x in cp["allocations"]], ["Overnight Buy-Before-Bed", "Liquid Flips"])  # cooldown bucket gone
        self.assertFalse(any("Clean Trap-Shield" in x["play"] or x["expected_return"] == "+11.55g est net" for x in cp["allocations"]))
        self.assertEqual({x["expected_return"] for x in cp["allocations"]}, {"see the picks"})
        self.assertNotIn("craft", cp["tier_500g"].lower())
        self.assertFalse(any(pf.mentions_cooldown(cp[k]) for k in ("tier_250g", "tier_500g", "tier_1000g")))
        pb = out["cycle_timing_playbook"]
        self.assertEqual([t["targets"] for t in pb], ["Waylaid Crate: Expert Parts, Black Dragonscale", "Dreamfoil"])
        self.assertFalse(any(pf.mentions_cooldown(t["rationale"]) for t in pb))
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(out), d), sort_keys=True), json.dumps(out, sort_keys=True))

    def test_real_live_brief_has_no_cooldown_comparison_or_stale_bucket(self):
        # data-independent invariants of whatever brief is in data/ after the build's pipeline
        d, a, _sc, _h = real_pipeline()
        mv = a.get("market_verdict") or {}
        texts = list(a.get("watchouts") or []) + [mv.get("headline"), mv.get("summary")]
        self.assertFalse([t for t in texts if pf.mentions_cooldown(t)])
        cp = a.get("capital_plan") or {}
        for x in cp.get("allocations") or []:
            self.assertFalse(pf.mentions_cooldown(x.get("bucket")) or pf.mentions_cooldown(x.get("play")), x)
            if "paper_play" in x:  # a rewritten bucket never keeps the brief's stale expected return
                self.assertIn(x["expected_return"], ("see the picks", "0g"), x)
        self.assertFalse([k for k in ("tier_250g", "tier_500g", "tier_1000g", "scale_up_rule") if pf._tier_drop(cp.get(k))])
        alive = {pf._norm(x.get("item_name") or x.get("item")) for k in ("top_actions", "flip_candidates", "overnight_buy_before_bed")
                 for x in a.get(k) or []}
        gated = {pf._norm(x["i"]) for x in a["pure_flip"]["items"] if x["r"] in pf.GATE_ORDER} - alive
        for t in a.get("cycle_timing_playbook") or []:
            self.assertNotEqual(str(t.get("phase")).lower(), "cooldown")
            if str(t.get("phase")).lower() == "buy":
                self.assertFalse({pf._norm(p) for p in pf._LIST_RE.split(t["targets"]) if p} & gated, t)
        self.assertEqual(json.dumps(pf.apply(copy.deepcopy(a), d), sort_keys=True), json.dumps(a, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
