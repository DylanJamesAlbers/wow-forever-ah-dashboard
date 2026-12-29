#!/usr/bin/env python3
"""Tests for the "My profits" tab (profits.js): the Lua SavedVariables parser, the ledger profit math against the
addon's own Ledger.Analyze on a fake fixture, malformed input, and page checks (no eval, lazy script referenced).

Run: python3 scripts/test_my_profits.py   (needs node; the fixture comes from scripts/fixtures, regenerate with
scripts/fixtures/gen_ledger_fixture.py if lua5.1 is installed)
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "profits.js"
FIX = ROOT / "scripts" / "fixtures" / "ledger_fixture.txt"
EXP = ROOT / "scripts" / "fixtures" / "ledger_fixture_expected.txt"

NODE_TEST = r'''
const fs = require("fs");
const P = require(process.argv[2]);
let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) pass++; else { fail++; console.log("FAIL " + msg); } }
function eq(a, b, msg) { ok(JSON.stringify(a) === JSON.stringify(b), msg + " (got " + JSON.stringify(a) + ", want " + JSON.stringify(b) + ")"); }
function near(a, b, msg) { ok(typeof a === "number" && Math.abs(a - b) < 1e-6, msg + " (got " + a + ", want " + b + ")"); }
function throws(fn, msg) { let threw = false; try { fn(); } catch (e) { threw = true; } ok(threw, msg); }

// ---- parser
let env = P.parseSavedVariables('\r\nA = {\r\n["s"] = "a\\"b\\\\c\\n\\009d",\r\n[1] = 5,\r\n[2] = -3.5,\r\nneg = -12,\r\nexp = 1.5e3,\r\nnested = {\r\n{\r\n1,\r\nfalse,\r\n},\r\n},\r\nx = true,\r\nn = nil,\r\n}\r\nB = 7\r\n');
eq(env.A.s, 'a"b\\c\n\td', "string escapes: quote, backslash, newline, decimal");
eq(env.A[1], 5, "[1] key");
eq(env.A[2], -3.5, "negative float value with [2] key");
eq(env.A.neg, -12, "negative integer");
eq(env.A.exp, 1500, "exponent");
eq(env.A.nested[1], {"1": 1, "2": false}, "nested array table, bare values, false");
eq(env.A.x, true, "boolean");
ok(!("n" in env.A), "nil value is absent, as in Lua");
eq(env.B, 7, "second assignment");
env = P.parseSavedVariables('T = { "a\\\\b", \'single\', ["kk"] = 1 }');
eq(env.T[1], "a\\b", "escaped backslash");
eq(env.T[2], "single", "single-quoted string");
eq(env.T.kk, 1, "string key beside bare values");
env = P.parseSavedVariables('-- comment\nT = { 1, 2, --[[ long ]] 3 } -- tail\n');
eq(env.T, {"1": 1, "2": 2, "3": 3}, "comments skipped");
env = P.parseSavedVariables('T = {[3] = "three", "one", "two"}');
eq([env.T[1], env.T[2], env.T[3]], ["one", "two", "three"], "mixed keyed and bare values keep array order");
env = P.parseSavedVariables('T = { [=[long "quoted" string]=] }');
eq(env.T[1], 'long "quoted" string', "long bracket string");
env = P.parseSavedVariables('T = { utf = "D\\195\\161rth", e = "\\226\\130\\172" }');
eq(env.T.utf, "D\u00e1rth", "UTF-8 decimal escapes in a name");
eq(env.T.e, "\u20ac", "three-byte UTF-8 decimal escapes");

// ---- malformed input
throws(() => P.parseSavedVariables('T = { ["a"] = '), "unterminated table throws");
throws(() => P.parseSavedVariables('T = { "abc }'), "unterminated string throws");
throws(() => P.parseSavedVariables('T = { 1 + 2 }'), "expression throws (no evaluation)");
throws(() => P.parseSavedVariables('T = os.exit()'), "function call throws (no evaluation)");
throws(() => P.parseSavedVariables('T = { ["a" = 1 }'), "missing ] throws");
throws(() => P.parseSavedVariables('return 1'), "not an assignment throws");
throws(() => P.parseSavedVariables('T = { "\\999" }'), "decimal escape > 255 throws");
throws(() => P.extractLedger(P.parseSavedVariables("")), "empty file: no AuctionTrendsDB");
throws(() => P.extractLedger(P.parseSavedVariables('AuctionTrendsCharDB = { recipes = {} }')), "character file is rejected with a hint");
throws(() => P.extractLedger(P.parseSavedVariables('AuctionTrendsDB = { settings = {} }')), "file without a ledger is rejected");
throws(() => P.extractLedger(P.parseSavedVariables('AuctionTrendsDB = { ledger = {} }')), "empty ledger is rejected");
let hint = "";
try { P.extractLedger({ AuctionTrendsCharDB: {} }); } catch (e) { hint = e.message; }
ok(/character/.test(hint) && /account/.test(hint), "character-file error says to pick the account file");

// ---- money format
eq(P.fmtMoney(1234567), "123g 45s 67c", "g/s/c");
eq(P.fmtMoney(-5200, { signed: true }), "-52s", "negative");
eq(P.fmtMoney(5200, { signed: true }), "+52s", "signed positive");
eq(P.fmtMoney(0), "0c", "zero");
eq(P.fmtMoney(45), "45c", "copper only");

// ---- fixture: profit math equals the addon's own analysis
const fixture = fs.readFileSync(process.argv[3], "utf8");
const expectedText = fs.readFileSync(process.argv[4], "utf8");
const NOW = Number((expectedText.match(/NOW\s+(\d+)/) || [])[1]);
ok(NOW > 0, "expected file names its NOW");
ok(fixture.indexOf('"\\"Mage-Eye\\" Blunderbuss \\\\ test"') >= 0, "fixture has escaped quotes and backslash in a name");
const realms = P.extractLedger(P.parseSavedVariables(fixture));
eq(Object.keys(realms).sort(), ["PvE Alliance", "PvE Horde"], "two realms in the fixture");
const blocks = {};
let cur = null;
expectedText.split(/\r?\n/).forEach(line => {
  let m = line.match(/^== (.*)$/);
  if (m) { cur = blocks[m[1]] = { totals: {}, items: {}, crafts: {}, sales: {} }; return; }
  if (!cur) return;
  const kv = (s) => { const o = {}; s.trim().split(" ").forEach(p => { const [k, v] = p.split("="); o[k] = v; }); return o; };
  m = line.match(/^(\w+): (.*)$/);
  if (m && /profit=/.test(line)) { cur.totals[m[1]] = kv(m[2]); return; }
  m = line.match(/^item (\S+) (.*?) (bought=.*)$/);
  if (m) { const o = kv(m[3]); o.name = m[2]; cur.items[m[1]] = o; return; }
  m = line.match(/^craft (\d+) (.*)$/);
  if (m) { cur.crafts[m[1]] = kv(m[2]); return; }
  m = line.match(/^sale (\d+) (.*)$/);
  if (m) { cur.sales[m[1]] = kv(m[2]); }
});
for (const rk of Object.keys(realms)) {
  const a = P.analyzeRealm(realms[rk], { now: NOW, tz: -6 * 3600 });
  const e = blocks[rk];
  ok(e && Object.keys(e.totals).length === 4, rk + ": expected totals parsed");
  if (!e) continue;
  for (const p of ["today", "7d", "30d", "all"]) {
    const t = a.totals[p], x = e.totals[p];
    for (const k of ["profit", "craftProfit", "estProfit", "flipProfit", "deposits", "pnl", "sales", "craftSales", "estSales", "crafts", "made", "costUnknown"]) {
      near(t[k], Number(x[k]), rk + " " + p + " " + k + " matches the addon");
    }
  }
  for (const [id, c] of Object.entries(e.crafts)) {
    const r = a.crafts[id];
    ok(!!r, rk + " craft " + id + " analysed");
    if (!r) continue;
    if (c.cost === "nil") ok(r.cost === null, rk + " craft " + id + " unknown cost");
    else near(r.cost, Number(c.cost), rk + " craft " + id + " cost matches the addon");
    eq(String(r.est), c.est, rk + " craft " + id + " estimated flag matches the addon");
  }
  for (const [id, s] of Object.entries(e.sales)) {
    const r = a.sales[id];
    ok(!!r, rk + " sale " + id + " analysed");
    if (!r) continue;
    near(r.profit, Number(s.profit), rk + " sale " + id + " profit matches the addon");
    if (s.craftProfit !== "nil") near(r.craftProfit, Number(s.craftProfit), rk + " sale " + id + " crafted profit matches");
    if (s.estProfit !== "nil") near(r.estProfit, Number(s.estProfit), rk + " sale " + id + " estimated profit matches");
    eq(r.unknown, Number(s.unknown), rk + " sale " + id + " unknown-cost units match");
  }
  for (const [key, it] of Object.entries(e.items)) {
    const r = a.items[key];
    ok(!!r, rk + " item " + key);
    if (!r) continue;
    near(r.made, Number(it.made), rk + " item " + key + " made");
    near(r.craftProfit, Number(it.craftProfit), rk + " item " + key + " craft profit");
    near(r.estProfit, Number(it.estProfit), rk + " item " + key + " est profit");
    near(r.openQty, Number(it.open), rk + " item " + key + " open qty");
  }
}
const vm = P.viewModel(realms["PvE Alliance"], { now: NOW, tz: -6 * 3600 });
ok(vm.rows.some(r => r.name === '"Mage-Eye" Blunderbuss \\ test'), "escaped name round-trips into the view");
eq(vm.craftItems.map(i => i.name).sort(), ["Flask of Supreme Power", "Mageweave Bag", "Thorium Bar"], "crafted items listed");
const bar = vm.stock.find(i => i.name === "Thorium Bar");
ok(bar && bar.openCrafted === 8, "unsold crafted Thorium Bars: 8");
ok(vm.rows.some(r => r.kind === "craftsale") && vm.rows.some(r => r.kind === "craft"), "recent rows include crafts and craft sales");
const flask = vm.craftItems.find(i => i.name === "Flask of Supreme Power");
ok(flask && flask.madeEst > 0, "flask cost marked estimated (market-value reagents)");
const sum = JSON.parse(JSON.stringify(P.buildSummary(realms, { fileName: "x" })));
const a2 = P.analyzeRealm(sum.realms["PvE Alliance"], { now: NOW, tz: -6 * 3600 });
near(a2.totals.all.craftProfit, vm.analysis.totals.all.craftProfit, "stored summary reproduces the totals");
throws(() => P.parseSavedVariables(fixture.slice(0, Math.floor(fixture.length / 2))), "truncated file throws");

console.log("node: " + pass + " passed, " + fail + " failed");
process.exit(fail ? 1 : 0);
'''


def main() -> int:
    node = shutil.which("node")
    if not node:
        print("test_my_profits: node not found")
        return 1
    res = subprocess.run([node, "-", str(JS), str(FIX), str(EXP)], input=NODE_TEST, capture_output=True, text=True)
    print(res.stdout, end="")
    if res.stderr:
        print(res.stderr, end="")
    fails = 0 if res.returncode == 0 else 1
    checks = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal fails, checks
        checks += 1
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            fails += 1

    js = JS.read_text(encoding="utf-8")
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    code = re.sub(r"(^|[^:])//[^\n]*", r"\1", code)
    check(not re.search(r"\beval\s*\(", code) and not re.search(r"\bnew\s+Function\b|\bFunction\s*\(", code), "profits.js has no eval / Function")
    check("fetch(" not in code and "XMLHttpRequest" not in code and "sendBeacon" not in code, "profits.js never sends the file or its data anywhere")
    check('id="t-profits"' in html and 'id="profits"' in html and "profits.js?v=" in html, "index.html has the My profits tab and loads profits.js")
    check("showOpenFilePicker" in js and "indexedDB" in js and 'type="file"' in js, "profits.js uses the file picker + IndexedDB handle, with a file-input fallback")
    check("stays on this device" in js and "/reload" in js, "profits.js says the file stays on this device and to /reload first")
    ask = (ROOT / "ask_ai.js").read_text(encoding="utf-8")
    check('getItem("fahd_my_profits_ai") === "1"' in ask, "Ask AI includes my profits only when the opt-in flag is on")
    m = re.search(r"profits\.js\?v=([0-9a-f]+)", html)
    check(bool(m) and m.group(1) == hashlib.sha256(JS.read_bytes()).hexdigest()[:10], "index.html references the current profits.js")
    print(f"test_my_profits: {'PASS' if not fails else 'FAIL'} ({checks} page checks)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
