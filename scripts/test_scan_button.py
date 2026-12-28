#!/usr/bin/env python3
"""Offline tests for the Wave 2 "Run Scan Now" button, scan settings modal and live status.

Static checks on the generated HTML (button, modal, dispatch endpoint, localStorage, build
marker, no token-looking strings), plus -- when node is available -- a syntax check of every
inline script and a behavioural run of the scan JS against a tiny fake DOM with a mocked
fetch (dispatch -> find run -> queued -> in_progress -> completed -> new build live).

Run:  python3 scripts/test_scan_button.py
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as bd  # noqa: E402

NODE = shutil.which("node")
REPO = "DylanJamesAlbers/wow-forever-ah-dashboard"
TOKEN_RX = re.compile(r"ghp_|gho_[A-Za-z0-9]{20,}|ghs_[A-Za-z0-9]{20,}|github_pat_")
FAKE_TOKEN = "test-token-not-real-0123456789abcdefABCDEF"


def sample_data() -> dict:
    return {
        "generated_at_utc": "2026-12-28T00:50:11Z",
        "generated_at_ct": "2026-12-27 18:50 CST",
        "as_of_ct": "2026-12-27 18:16 CST",
        "market_scan_stats": {"fetch_duration_s": 92.3, "history_items_count": 3},
        "tracked_items": {},
        "history": {},
    }


def build(d: dict | None = None) -> str:
    return bd.build_html(d if d is not None else sample_data(), {}, {})


def inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, re.S)


class StaticHtmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = build()

    def test_run_scan_button(self):
        self.assertIn('id="scan-run"', self.html)
        self.assertIn("Run Scan Now", self.html)
        self.assertRegex(self.html, r'<button type="button" class="btn scan-btn" id="scan-run"')

    def test_settings_modal_and_gear(self):
        h = self.html
        self.assertIn('<dialog class="modal" id="scan-settings" aria-labelledby="scan-settings-h"', h)
        self.assertIn('id="scan-gear" aria-haspopup="dialog" aria-controls="scan-settings" aria-label="Scan settings"', h)
        self.assertIn('id="scan-token" type="password"', h)
        for needle in ('id="scan-token-save"', 'id="scan-token-clear"', 'id="scan-token-test"'):
            self.assertIn(needle, h)
        self.assertIn("https://github.com/settings/personal-access-tokens/new", h)
        self.assertIn("Actions: Read and write", h)
        self.assertIn(f"<code>{REPO}</code>", h)
        self.assertIn("this browser only", h)
        self.assertIn(f"https://github.com/{REPO}/actions/workflows/update-ah.yml", h)

    def test_dispatch_endpoint_and_headers(self):
        js = bd.SCAN_JS
        self.assertIn(f'"https://api.github.com/repos/" + REPO + "/actions"', js)
        self.assertIn(f'const REPO = "{REPO}", WF = "update-ah.yml"', js)
        self.assertIn('"/workflows/" + WF + "/dispatches", {method: "POST", body: {ref: "main"}}', js)
        self.assertIn('"/workflows/" + WF + "/runs?per_page=5"', js)
        self.assertIn('"/runs/" + state.runId + "/jobs', js)
        self.assertIn('"Accept": "application/vnd.github+json"', js)
        self.assertIn('"X-GitHub-Api-Version": "2022-11-28"', js)
        self.assertIn('"Bearer " + tok', js)
        self.assertNotIn("__GH_", self.html)

    def test_local_storage_usage(self):
        js = bd.SCAN_JS
        self.assertIn('TOKEN_KEY = "fahd_gh_pat"', js)
        self.assertIn('RUN_KEY = "fahd_scan_run"', js)
        self.assertIn("localStorage.getItem", js)
        self.assertIn("localStorage.setItem", js)
        self.assertIn("localStorage.removeItem", js)

    def test_no_token_like_strings(self):
        self.assertIsNone(TOKEN_RX.search(self.html), "token-looking string in index.html")
        self.assertNotIn("ghp_", self.html)
        self.assertNotIn("github_pat_", self.html)
        # verify.py forbids this literal in index.html
        self.assertNotIn("Authorization: Bearer", self.html)

    def test_token_only_sent_to_api_github(self):
        js = bd.SCAN_JS
        # every absolute URL in the scan JS points at GitHub; the authorised helper prefixes API.
        for url in re.findall(r"https?://[^\s\"']+", js):
            self.assertTrue(url.startswith(("https://api.github.com/", "https://github.com/")), url)
        self.assertEqual(js.count('headers["Authorization"]'), 1)
        self.assertIn("fetch(API + path", js)

    def test_build_marker_and_freshness(self):
        h = self.html
        self.assertIn('<meta name="fahd-generated-at" content="2026-12-28T00:50:11Z">', h)
        self.assertIn('<time id="scan-last" datetime="2026-12-28T00:50:11Z">2026-12-27 18:50 CT</time>', h)
        self.assertIn('id="fresh-pill"', h)
        self.assertIn("Fetch <b>92s</b>", h)
        self.assertIn('timeZone: "America/Chicago"', bd.SCAN_JS)
        self.assertIn("FRESH_H = 8, AGING_H = 16", bd.SCAN_JS)

    def test_live_status_markup(self):
        h = self.html
        self.assertIn('id="scan-status-text" role="status" aria-live="polite"', h)
        self.assertIn('role="progressbar"', h)
        self.assertIn(".scanbar [hidden],.modal [hidden]{display:none!important}", h)
        self.assertIn('id="scan-reload"', h)

    def test_ct_label(self):
        self.assertEqual(bd.ct_label("2026-07-01 08:00 CDT"), "2026-07-01 08:00 CT")
        self.assertEqual(bd.ct_label("2026-12-27 18:50 CST"), "2026-12-27 18:50 CT")
        self.assertEqual(bd.ct_label(None), "—")

    def test_minimal_snapshot_renders(self):
        h = build({"tracked_items": {}, "history": {}})
        self.assertIn('id="scan-run"', h)
        self.assertIn('<meta name="fahd-generated-at" content="">', h)
        self.assertIn("Fetch <b>—</b>", h)

    def test_scan_script_independent_of_chart_script(self):
        scripts = inline_scripts(self.html)
        self.assertEqual(len(scripts), 2)
        self.assertIn("fahd_gh_pat", scripts[0])
        self.assertNotIn("fahd_gh_pat", scripts[1])

    def test_main_writes_build_json(self):
        with tempfile.TemporaryDirectory() as td:
            out, marker = Path(td) / "index.html", Path(td) / "build.json"
            # every path main() writes points into the temp dir (the real data/backtest.json must never change)
            orig = (bd.OUT_PATH, bd.BUILD_MARKER_PATH, bd.BACKTEST_PATH, bd.load)
            data = sample_data()
            try:
                bd.OUT_PATH, bd.BUILD_MARKER_PATH, bd.BACKTEST_PATH = out, marker, Path(td) / "backtest.json"
                bd.load = lambda path, default: data if path == bd.LATEST_PATH else default
                self.assertEqual(bd.main(), 0)
            finally:
                bd.OUT_PATH, bd.BUILD_MARKER_PATH, bd.BACKTEST_PATH, bd.load = orig
            self.assertEqual(json.loads(marker.read_text())["generated_at_utc"], "2026-12-28T00:50:11Z")
            self.assertIn('id="scan-run"', out.read_text())


# --------------------------------------------------------------------------- node harness

HARNESS = r"""
"use strict";
const fs = require("fs");
const SRC = fs.readFileSync(process.argv[2], "utf8");
const SCENARIO = process.argv[3];
const TOKEN = process.argv[4];
const BUILD = "2026-12-28T00:50:11Z";

function el(id){
  const cls = new Set();
  return {id, hidden: false, disabled: false, value: "", type: "password", textContent: "", href: "", style: {}, attrs: {}, listeners: {},
    open: false,
    classList: {toggle(c, on){ if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); }, remove(c){ cls.delete(c); }, contains(c){ return cls.has(c); }},
    set className(v){ cls.clear(); String(v).split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    get className(){ return [...cls].join(" "); },
    setAttribute(k, v){ this.attrs[k] = String(v); }, removeAttribute(k){ delete this.attrs[k]; },
    addEventListener(t, fn){ (this.listeners[t] = this.listeners[t] || []).push(fn); },
    dispatch(t, ev){ (this.listeners[t] || []).forEach(fn => fn(ev || {target: this, preventDefault(){}})); },
    querySelectorAll(){ return []; }, focus(){ global.document.activeElement = this; }};
}
const els = {};
const ids = ["scan-run","scan-gear","scan-settings","fresh-pill","scan-last","scan-lastrun","scan-lastrun-dur","scan-status","scan-pill",
  "scan-status-text","scan-progress","scan-bar","scan-run-link","scan-reload","scan-dismiss","scan-token","scan-token-state",
  "scan-token-toggle","scan-settings-note","scan-token-save","scan-token-clear","scan-token-test"];
ids.forEach(i => els[i] = el(i));
els["scan-status"].hidden = true;
let modalShown = 0;
els["scan-settings"].showModal = function(){ this.open = true; modalShown++; };
els["scan-settings"].close = function(){ this.open = false; this.dispatch("close"); };
global.document = {activeElement: null, getElementById: id => els[id] || null,
  querySelector: sel => sel.includes("fahd-generated-at") ? {content: BUILD} : null};
const store = new Map();
global.localStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)};
global.location = {href: "https://dylanjamesalbers.github.io/wow-forever-ah-dashboard/", reload(){ reloaded++; }};
let reloaded = 0;

// manual timers
let timers = [], tid = 0;
global.setTimeout = (fn) => { const id = ++tid; timers.push({id, fn}); return id; };
global.clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
global.setInterval = () => 0; global.clearInterval = () => {};
const flush = async () => { for (let i = 0; i < 30; i++) await new Promise(r => setImmediate(r)); };
async function runTimer(){ const t = timers.shift(); if (!t) throw new Error("no pending timer"); t.fn(); await flush(); }

// mocked fetch
const calls = [];
let now = Date.now();
const iso = ms => new Date(ms).toISOString().replace(/\.\d+Z$/, "Z");
let phase = 0;
const runBase = {id: 2, event: "workflow_dispatch", html_url: "https://github.com/x/actions/runs/2"};
function respond(status, body, headers){
  return Promise.resolve({status, ok: status >= 200 && status < 300, headers: {get: k => (headers || {})[k.toLowerCase()] || null},
    json: () => body === undefined ? Promise.reject(new Error("no body")) : Promise.resolve(body), text: () => Promise.resolve(String(body))});
}
global.fetch = (url, opts) => {
  url = String(url); opts = opts || {};
  calls.push({url, method: opts.method || "GET", auth: (opts.headers || {})["Authorization"] || null, headers: opts.headers || {}});
  if (url.includes("/dispatches")) {
    if (SCENARIO === "forbidden") return respond(403, {message: "Resource not accessible by personal access token"}, {"x-ratelimit-remaining": "4999"});
    return respond(204);
  }
  if (url.endsWith("/runs?per_page=5")) {
    const old = {id: 1, event: "schedule", status: "completed", conclusion: "success", created_at: iso(now - 3600e3), run_started_at: iso(now - 3600e3), updated_at: iso(now - 3300e3)};
    if (phase === 0) return respond(200, {workflow_runs: [old]});
    return respond(200, {workflow_runs: [Object.assign({}, runBase, {status: "queued", created_at: iso(now)}), old]});
  }
  if (/\/runs\/2$/.test(url)) {
    if (phase < 3) return respond(200, Object.assign({}, runBase, {status: "in_progress", created_at: iso(now - 20e3), run_started_at: iso(now - 15e3), updated_at: iso(now)}));
    return respond(200, Object.assign({}, runBase, {status: "completed", conclusion: "success", created_at: iso(now - 300e3), run_started_at: iso(now - 290e3), updated_at: iso(now)}));
  }
  if (/\/runs\/2\/jobs/.test(url)) {
    return respond(200, {jobs: [{status: "in_progress", steps: [
      {name: "Set up job", status: "completed"}, {name: "Run actions/checkout@v4", status: "completed"},
      {name: "Fetch Forever AH data", status: "in_progress"}, {name: "Build dashboard", status: "queued"}]}]});
  }
  if (url.includes("data/build.json")) {
    return respond(200, {generated_at_utc: phase >= 5 ? iso(now) : BUILD});
  }
  return respond(404, {message: "unexpected " + url});
};

const out = {};
function snap(k){ out[k] = {pill: els["scan-pill"].textContent, text: els["scan-status-text"].textContent, busy: els["scan-run"].disabled,
  run: store.get("fahd_scan_run") || null, link: els["scan-run-link"].hidden ? null : els["scan-run-link"].href,
  reload: !els["scan-reload"].hidden, valuenow: els["scan-progress"].attrs["aria-valuenow"] || null}; }

(async () => {
  if (SCENARIO !== "notoken") store.set("fahd_gh_pat", TOKEN);
  if (SCENARIO === "resume") {
    phase = 2;
    store.set("fahd_scan_run", JSON.stringify({phase: "tracking", clickedAt: now - 60e3, knownIds: [1], runId: 2, buildBefore: BUILD}));
  } else if (SCENARIO === "resume_live") {
    store.set("fahd_scan_run", JSON.stringify({phase: "deploying", clickedAt: now - 600e3, knownIds: [1], runId: 2,
      buildBefore: "2026-12-27T12:00:00Z", runCreated: "2026-12-28T00:40:00Z", completedAt: now - 30e3}));
  }
  eval(SRC);
  await flush();
  if (SCENARIO.startsWith("resume")) {
    snap("resumed");
    out.pending = timers.length;
    out.calls = calls.map(c => ({url: c.url, method: c.method, auth: c.auth ? "set" : null}));
    console.log(JSON.stringify(out));
    return;
  }
  out.lastRun = els["scan-lastrun-dur"].textContent;
  out.lastRunHidden = els["scan-lastrun"].hidden;
  out.fresh = els["fresh-pill"].textContent;
  out.lastScan = els["scan-last"].textContent;
  els["scan-run"].dispatch("click"); await flush();
  if (SCENARIO === "notoken") {
    out.modalShown = modalShown; out.note = els["scan-settings-note"].textContent; out.noteHidden = els["scan-settings-note"].hidden;
    out.calls = calls.length;
    // save a token via the modal
    els["scan-token"].value = "  " + TOKEN + "  ";
    els["scan-token-save"].dispatch("click");
    out.saved = store.get("fahd_gh_pat"); out.tokState = els["scan-token-state"].textContent; out.inputCleared = els["scan-token"].value === "";
    els["scan-token-clear"].dispatch("click");
    out.afterClear = store.has("fahd_gh_pat");
  } else if (SCENARIO === "forbidden") {
    snap("err");
  } else {
    snap("dispatched");
    phase = 1; await runTimer(); snap("queued");                  // finds new run in list (queued)
    phase = 2; await runTimer(); snap("running");                 // in_progress + jobs
    // simulate a page reload mid-run: resume from localStorage
    out.persisted = JSON.parse(store.get("fahd_scan_run"));
    phase = 3; await runTimer(); snap("completed");               // success -> deploying
    phase = 4; await runTimer(); snap("deploy_wait");             // build.json unchanged
    phase = 5; await runTimer(); snap("live");                    // new marker live
  }
  out.calls = calls.map(c => ({url: c.url, method: c.method, auth: c.auth ? "set" : null}));
  out.authLeak = calls.some(c => c.auth && !c.url.startsWith("https://api.github.com/"));
  out.authOk = calls.filter(c => c.url.startsWith("https://api.github.com/")).every(c => c.auth === "Bearer " + TOKEN &&
                 c.headers["X-GitHub-Api-Version"] === "2022-11-28" && c.headers["Accept"] === "application/vnd.github+json");
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


@unittest.skipUnless(NODE, "node not available")
class NodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = build()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.scan_js = cls.dir / "scan.js"
        cls.scan_js.write_text(inline_scripts(cls.html)[0], encoding="utf-8")
        cls.harness = cls.dir / "harness.js"
        cls.harness.write_text(HARNESS, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_scenario(self, name: str) -> dict:
        r = subprocess.run([NODE, str(self.harness), str(self.scan_js), name, FAKE_TOKEN], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_inline_scripts_syntax(self):
        for i, src in enumerate(inline_scripts(self.html)):
            f = self.dir / f"inline{i}.js"
            f.write_text(src, encoding="utf-8")
            r = subprocess.run([NODE, "--check", str(f)], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, f"inline script {i}: {r.stderr}")

    def test_full_dispatch_flow(self):
        o = self.run_scenario("full")
        self.assertFalse(o["lastRunHidden"])
        self.assertEqual(o["lastRun"], "5m 00s")
        self.assertTrue(o["lastScan"].endswith(" CT"), o["lastScan"])
        self.assertRegex(o["fresh"], r"^● (Fresh|Aging|Stale) · ")

        self.assertIn("Dispatched", o["dispatched"]["pill"])
        self.assertTrue(o["dispatched"]["busy"])
        self.assertIn("Queued", o["queued"]["pill"])
        self.assertIn("Running", o["running"]["pill"])
        self.assertIn("step 3/4: Fetch Forever AH data", o["running"]["text"])
        self.assertEqual(o["running"]["valuenow"], "50")
        self.assertEqual(o["persisted"]["runId"], 2)
        self.assertEqual(o["persisted"]["phase"], "tracking")
        self.assertEqual(o["persisted"]["knownIds"], [1])
        self.assertIn("Publishing", o["completed"]["pill"])
        self.assertIn("Scan succeeded in 4m 50s", o["completed"]["text"])
        self.assertIn("Publishing", o["deploy_wait"]["pill"])
        self.assertIn("New data live", o["live"]["pill"])
        self.assertTrue(o["live"]["reload"])
        self.assertIsNone(o["live"]["run"], "tracking state cleared after completion")
        self.assertFalse(o["live"]["busy"])

        dispatches = [c for c in o["calls"] if c["url"].endswith("/actions/workflows/update-ah.yml/dispatches")]
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(dispatches[0]["method"], "POST")
        self.assertTrue(dispatches[0]["url"].startswith(f"https://api.github.com/repos/{REPO}/"))
        self.assertTrue(o["authOk"])
        self.assertFalse(o["authLeak"], "token sent to a non-API host")
        self.assertTrue(any("data/build.json?cb=" in c["url"] and c["auth"] is None for c in o["calls"]))

    def test_forbidden_dispatch(self):
        o = self.run_scenario("forbidden")
        self.assertIn("403", o["err"]["pill"])
        self.assertIn("Actions: Read and write", o["err"]["text"])
        self.assertIsNone(o["err"]["run"])
        self.assertFalse(o["err"]["busy"])

    def test_no_token_opens_settings(self):
        o = self.run_scenario("notoken")
        self.assertEqual(o["modalShown"], 1)
        self.assertFalse(o["noteHidden"])
        self.assertIn("Open GitHub Actions", o["note"])
        self.assertFalse(any("/dispatches" in c["url"] for c in o["calls"]))
        self.assertEqual(o["saved"], FAKE_TOKEN)
        self.assertTrue(o["inputCleared"])
        self.assertNotIn(FAKE_TOKEN, o["tokState"])
        self.assertIn(FAKE_TOKEN[-4:], o["tokState"])
        self.assertFalse(o["afterClear"])

    def test_reload_resumes_tracking(self):
        o = self.run_scenario("resume")
        self.assertIn("Running", o["resumed"]["pill"])
        self.assertTrue(o["resumed"]["busy"])
        self.assertEqual(o["pending"], 1, "polling continues after resume")
        self.assertFalse(any("/dispatches" in c["url"] for c in o["calls"]), "resume must not re-dispatch")

    def test_reload_onto_new_build_clears_state(self):
        o = self.run_scenario("resume_live")
        self.assertIn("Up to date", o["resumed"]["pill"])
        self.assertIsNone(o["resumed"]["run"])
        self.assertEqual(o["pending"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
