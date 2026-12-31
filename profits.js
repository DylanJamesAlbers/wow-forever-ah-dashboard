/* Forever AH dashboard: "My profits" tab. Reads the AuctionTrends addon's SavedVariables file
   (AuctionTrendsDB.ledger) that the user picks, IN THIS BROWSER ONLY. Nothing is uploaded or sent anywhere.
   The Lua table is read by a small parser below (no eval, no Function). The profit math follows the addon's
   Core/Ledger.lua, Core/LedgerAnalysis.lua and Core/LedgerCraft.lua (FIFO lots per character and item, the
   recorded AH cut, crafted lots, estimated "~" costs), so the numbers match the in-game Ledger tab.
   Display only: nothing here buys, posts or bids. */
(function (root) {
  "use strict";

  /* ------------------------------------------------------------------ Lua SavedVariables parser */
  function LuaError(msg, pos) { this.message = msg; this.pos = pos; }
  LuaError.prototype = Object.create(Error.prototype);

  function parseSavedVariables(text) {
    if (typeof text !== "string") throw new LuaError("not a text file", 0);
    if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
    var s = text, n = s.length, i = 0, depth = 0;
    var MAX_DEPTH = 200;

    function err(msg) { throw new LuaError(msg + " (at character " + i + ")", i); }
    function isNameStart(c) { return (c >= 65 && c <= 90) || (c >= 97 && c <= 122) || c === 95; }
    function isNameChar(c) { return isNameStart(c) || (c >= 48 && c <= 57); }
    function isDigit(c) { return c >= 48 && c <= 57; }

    function longBracket(at) {
      // returns the level (number of '=') if a long bracket opens at `at`, else -1
      if (s.charCodeAt(at) !== 91) return -1;
      var j = at + 1;
      while (s.charCodeAt(j) === 61) j++;
      return s.charCodeAt(j) === 91 ? j - at - 1 : -1;
    }
    function readLong(level) {
      var close = "]" + "=".repeat(level) + "]";
      var start = i + 2 + level;
      var end = s.indexOf(close, start);
      if (end < 0) err("unterminated long string");
      i = end + close.length;
      var body = s.slice(start, end);
      return body.charAt(0) === "\n" ? body.slice(1) : body;
    }
    function skip() {
      for (;;) {
        while (i < n) {
          var c = s.charCodeAt(i);
          if (c === 32 || c === 9 || c === 10 || c === 13 || c === 11 || c === 12) i++;
          else break;
        }
        if (s.charCodeAt(i) === 45 && s.charCodeAt(i + 1) === 45) {
          i += 2;
          var lvl = longBracket(i);
          if (lvl >= 0) { i += 2 + lvl; readLong(lvl); }
          else { while (i < n && s.charCodeAt(i) !== 10) i++; }
          continue;
        }
        return;
      }
    }
    function readString() {
      var quote = s.charCodeAt(i), out = [], bytes = null;
      i++;
      for (;;) {
        if (i >= n) err("unterminated string");
        var c = s.charCodeAt(i);
        if (c === quote) { i++; break; }
        if (c === 10 || c === 13) err("line break in a string");
        if (c !== 92) { out.push(s.charAt(i)); i++; continue; }
        i++;
        var e = s.charAt(i), code = s.charCodeAt(i);
        if (i >= n) err("unterminated escape");
        if (isDigit(code)) {
          var num = 0, k = 0;
          while (k < 3 && isDigit(s.charCodeAt(i))) { num = num * 10 + (s.charCodeAt(i) - 48); i++; k++; }
          if (num > 255) err("decimal escape too large");
          if (!bytes) bytes = [];
          // flush pending chars as UTF-8 later: keep a marker
          out.push({ b: num });
          continue;
        }
        i++;
        var map = { n: "\n", t: "\t", r: "\r", a: "\x07", b: "\b", f: "\f", v: "\v", "\\": "\\", '"': '"', "'": "'", "\n": "\n" };
        if (e === "\r") { if (s.charAt(i) === "\n") i++; out.push("\n"); }
        else if (Object.prototype.hasOwnProperty.call(map, e)) out.push(map[e]);
        else err("unknown escape \\" + e);
      }
      if (!bytes) return out.join("");
      // decimal escapes are bytes: decode the whole string as UTF-8
      var enc = new TextEncoder(), all = [];
      out.forEach(function (p) {
        if (typeof p === "string") { var u = enc.encode(p); for (var q = 0; q < u.length; q++) all.push(u[q]); }
        else all.push(p.b);
      });
      return new TextDecoder("utf-8").decode(new Uint8Array(all));
    }
    function readNumber() {
      var start = i;
      if (s.charAt(i) === "-" || s.charAt(i) === "+") i++;
      if (s.charAt(i) === "0" && (s.charAt(i + 1) === "x" || s.charAt(i + 1) === "X")) {
        i += 2;
        var hs = i;
        while (/[0-9a-fA-F]/.test(s.charAt(i)) && i < n) i++;
        if (i === hs) err("bad hex number");
        var hv = parseInt(s.slice(hs, i), 16);
        return s.charAt(start) === "-" ? -hv : hv;
      }
      while (isDigit(s.charCodeAt(i))) i++;
      if (s.charAt(i) === ".") { i++; while (isDigit(s.charCodeAt(i))) i++; }
      if (s.charAt(i) === "e" || s.charAt(i) === "E") {
        i++;
        if (s.charAt(i) === "-" || s.charAt(i) === "+") i++;
        if (!isDigit(s.charCodeAt(i))) err("bad exponent");
        while (isDigit(s.charCodeAt(i))) i++;
      }
      var v = Number(s.slice(start, i));
      if (!isFinite(v) || i === start) err("bad number");
      return v;
    }
    function readName() {
      var start = i;
      while (i < n && isNameChar(s.charCodeAt(i))) i++;
      return s.slice(start, i);
    }
    function readValue() {
      skip();
      if (i >= n) err("unexpected end of file");
      var c = s.charAt(i), code = s.charCodeAt(i);
      if (c === "{") return readTable();
      if (c === '"' || c === "'") return readString();
      var lvl = longBracket(i);
      if (lvl >= 0) return readLong(lvl);
      if (isDigit(code) || ((c === "-" || c === "+") && (isDigit(s.charCodeAt(i + 1)) || s.charAt(i + 1) === ".")) || (c === "." && isDigit(s.charCodeAt(i + 1)))) return readNumber();
      if (isNameStart(code)) {
        var w = readName();
        if (w === "true") return true;
        if (w === "false") return false;
        if (w === "nil") return null;
        err("unexpected name " + w);
      }
      err("unexpected character '" + c + "'");
    }
    function readTable() {
      if (++depth > MAX_DEPTH) err("table nested too deeply");
      i++; // {
      var t = {}, arr = 1;
      for (;;) {
        skip();
        if (i >= n) err("unterminated table");
        var c = s.charAt(i);
        if (c === "}") { i++; break; }
        if (c === "[" && longBracket(i) < 0) {
          i++;
          var k = readValue();
          skip();
          if (s.charAt(i) !== "]") err("expected ]");
          i++;
          skip();
          if (s.charAt(i) !== "=") err("expected =");
          i++;
          var v = readValue();
          if (typeof k !== "string" && typeof k !== "number") err("bad table key");
          if (v !== null) t[k] = v;
        } else if (isNameStart(s.charCodeAt(i))) {
          var save = i, name = readName();
          skip();
          if (s.charAt(i) === "=" && s.charAt(i + 1) !== "=") {
            i++;
            var v2 = readValue();
            if (v2 !== null) t[name] = v2;
          } else {
            i = save;
            var v3 = readValue();
            if (v3 !== null) t[arr] = v3;
            arr++;
          }
        } else {
          var v4 = readValue();
          if (v4 !== null) t[arr] = v4;
          arr++;
        }
        skip();
        if (s.charAt(i) === "," || s.charAt(i) === ";") i++;
      }
      depth--;
      return t;
    }
    var env = {};
    for (;;) {
      skip();
      if (i >= n) break;
      if (!isNameStart(s.charCodeAt(i))) err("expected a variable name");
      var name = readName();
      skip();
      if (s.charAt(i) !== "=" || s.charAt(i + 1) === "=") err("expected = after " + name);
      i++;
      env[name] = readValue();
      skip();
      if (s.charAt(i) === ";") i++;
    }
    return env;
  }

  /* ------------------------------------------------------------------ ledger helpers (addon rules) */
  var DAY = 86400;
  var CARRY_MAX_AGE_DAYS = 180;
  var VENDOR_MAX_RATIO = 2, VENDOR_UNCHECKED_MAX = 10000, BOUGHT_DAYS = 14;
  function isNum(v) { return typeof v === "number" && isFinite(v); }
  function known(v) { return v === false || v === null || v === undefined ? null : v; }
  function count(v) { return isNum(v) && v > 0 ? Math.floor(v + 0.5) : null; }
  function money(v) { return isNum(v) && v >= 0 ? Math.floor(v + 0.5) : null; }
  function arr(t) { // Lua array part as a JS array (1-based keys)
    var out = [];
    if (!t || typeof t !== "object") return out;
    for (var k = 1; t[k] !== undefined; k++) out.push(t[k]);
    return out;
  }
  function localOffset(t) { return -new Date(t * 1000).getTimezoneOffset() * 60; }
  function dayNumber(t, tz) { return Math.floor(((t || 0) + (tz === undefined || tz === null ? localOffset(t || 0) : tz)) / DAY); }
  function dayText(day) {
    var d = new Date(day * DAY * 1000);
    return d.getUTCFullYear() + "-" + String(d.getUTCMonth() + 1).padStart(2, "0") + "-" + String(d.getUTCDate()).padStart(2, "0");
  }

  function itemKey(realm, row) {
    var key = known(row[5]);
    if (typeof key === "string" && key !== "") return key;
    var id = known(row[4]);
    if (isNum(id) && id > 0) return String(Math.floor(id));
    var name = known(row[6]);
    if (typeof name === "string" && name !== "") {
      var lower = name.toLowerCase();
      return (realm.names && typeof realm.names[lower] === "string" && realm.names[lower]) || ("name:" + lower);
    }
    return "?";
  }

  // lot queue: list of {qty, unit (number|null), group, src}
  function Lots() { this.q = []; }
  Lots.prototype.push = function (qty, unit, group, src) { this.q.push({ qty: qty, unit: isNum(unit) ? unit : null, group: group, src: src || null }); };
  Lots.prototype.take = function (qty, fn) {
    while (qty > 0 && this.q.length) {
      var lot = this.q[0], used = lot.qty < qty ? lot.qty : qty;
      if (fn) fn(used, lot.unit, lot.group, lot.src);
      qty -= used;
      if (used >= lot.qty) this.q.shift(); else lot.qty -= used;
    }
    return qty;
  };

  function carrySource(realm, ch, key, t, unit) {
    var list = realm.craftLots && realm.craftLots[ch] && realm.craftLots[ch][key];
    if (!list) return null;
    var a = arr(list);
    unit = isNum(unit) ? unit : false;
    for (var i = 0; i + 3 < a.length + 1 && i < a.length; i += 4) {
      var u = a[i + 1] === false ? false : a[i + 1];
      if (a[i] === t && u === unit) return a[i + 3];
    }
    return null;
  }

  function validCraft(c) {
    function whole(v) { return isNum(v) && v >= 1 && v === Math.floor(v); }
    if (!c || typeof c !== "object" || !whole(c[1]) || !isNum(c[2]) || typeof c[3] !== "string"
      || !(isNum(c[4]) && c[4] >= 0 && c[4] === Math.floor(c[4])) || !whole(c[5]) || !whole(c[6]) || !whole(c[7])
      || !(c[8] === false || isNum(c[8])) || !(c[9] === false || typeof c[9] === "string")) return false;
    var len = 0;
    while (c[len + 1] !== undefined) len++;
    var extra = len - 10 + 1;
    if (extra % 4 !== 0 || extra / 4 > 12) return false;
    for (var i = 10; i <= len; i += 4) {
      var how = c[i + 3];
      if (!whole(c[i]) || !whole(c[i + 1]) || !(c[i + 2] === false || (isNum(c[i + 2]) && c[i + 2] >= 0))
        || !(how === false || how === "v" || how === "m")) return false;
    }
    return true;
  }

  /* ------------------------------------------------------------------ analysis */
  // opts: { now (unix s), tz (seconds east of UTC; default: this browser's local zone), estimate(key, time, char) }
  function analyzeRealm(realm, opts) {
    opts = opts || {};
    var now = opts.now || Math.floor(Date.now() / 1000);
    var tz = opts.tz;
    var today = dayNumber(now, tz);
    var starts = { today: today, "7d": today - 6, "30d": today - 29 };
    function newTotals() {
      return { spend: 0, purchases: 0, bought: 0, sales: 0, sold: 0, gross: 0, cut: 0, net: 0, profit: 0, costUnknown: 0,
        deposits: 0, expired: 0, cancelled: 0, pnl: 0, crafts: 0, made: 0, craftSales: 0, craftSold: 0, craftProfit: 0,
        estSales: 0, estSold: 0, estProfit: 0, flipProfit: 0, depositsEst: 0, depositsEstRows: 0, depositsNoEst: 0 };
    }
    var totals = { today: newTotals(), "7d": newTotals(), "30d": newTotals(), all: newTotals() };
    function addTotals(t, s) {
      t.purchases += s.pc || 0; t.bought += s.pq || 0; t.spend += s.spend || 0;
      t.sales += s.sc || 0; t.sold += s.sq || 0; t.gross += s.gross || 0; t.cut += s.cut || 0;
      t.net = t.gross - t.cut;
      t.profit += s.profit || 0; t.costUnknown += s.unk || 0;
      t.expired += s.ec || 0; t.cancelled += s.cc || 0; t.deposits += s.dep || 0;
      t.pnl = t.profit - t.deposits;
      t.crafts += s.kc || 0; t.made += s.km || 0;
      t.craftSales += s.kn || 0; t.craftSold += s.kq || 0; t.craftProfit += s.kp || 0;
      t.estSales += s.xn || 0; t.estSold += s.xq || 0; t.estProfit += s.xp || 0;
      t.flipProfit = t.profit - t.craftProfit;
    }
    var items = {}, sales = {}, crafts = {}, names = {}, lots = {}, flipSegs = [];
    var carryCutoff = now - CARRY_MAX_AGE_DAYS * DAY;

    function item(key, name, id) {
      var it = items[key];
      if (!it) it = items[key] = { key: key, name: null, itemID: null, bought: 0, sold: 0, net: 0, profit: 0, sales: 0,
        crafts: 0, made: 0, madeCost: 0, madeKnown: 0, madeEst: 0, craftSold: 0, craftProfit: 0, craftNet: 0, craftCost: 0,
        estSold: 0, estProfit: 0, estNet: 0, estCost: 0, flipProfit: 0, flipSold: 0, depositsLost: 0,
        openQty: 0, openCost: 0, openCrafted: 0, openCraftedCost: 0, openCraftedEst: 0, openCraftedUnknown: 0 };
      if (!it.name && typeof name === "string" && name) it.name = name;
      if (!it.itemID && isNum(id)) it.itemID = id;
      if (it.name && !names[key]) names[key] = it.name;
      return it;
    }
    function lotsFor(ch, key) {
      var byChar = lots[ch] || (lots[ch] = {});
      if (!byChar[key]) {
        var l = new Lots();
        byChar[key] = l;
        var carried = realm.carry && realm.carry[ch] && realm.carry[ch][key];
        if (carried && typeof carried === "object") {
          var a = arr(carried), h = isNum(carried.h) ? carried.h : 1;
          for (var p = h; p + 2 <= a.length; p += 3) {
            var qty = a[p - 1], unit = a[p], lt = a[p + 1];
            if (isNum(qty) && qty > 0 && !(isNum(lt) && lt < carryCutoff)) {
              var src = realm.craftLots ? carrySource(realm, ch, key, lt, unit) : null;
              l.push(qty, unit === false ? null : unit, false, src);
            }
          }
        }
      }
      return byChar[key];
    }

    // clears (Clear open)
    var clears = {}, clearIdx = {};
    if (realm.cleared && typeof realm.cleared === "object") {
      Object.keys(realm.cleared).forEach(function (ch) {
        var byKey = realm.cleared[ch];
        if (!byKey || typeof byKey !== "object") return;
        Object.keys(byKey).forEach(function (key) {
          var list = byKey[key];
          var l = isNum(list) ? [list] : arr(list).filter(isNum);
          if (l.length) { (clears[ch] || (clears[ch] = {}))[key] = l; (clearIdx[ch] || (clearIdx[ch] = {}))[key] = 0; }
        });
      });
    }
    function flushCleared(ch, key, maxId) {
      var list = clears[ch] && clears[ch][key];
      if (!list) return;
      var idx = clearIdx[ch][key];
      while (idx < list.length && list[idx] <= maxId) { lotsFor(ch, key).take(Infinity); idx++; }
      clearIdx[ch][key] = idx;
    }

    // rolled-up days and the archive (older than the kept rows)
    function eachSummary(fn) {
      var daily = realm.daily || {};
      Object.keys(daily).forEach(function (day) {
        var byChar = daily[day];
        if (!byChar || typeof byChar !== "object") return;
        Object.keys(byChar).forEach(function (ch) { fn(byChar[ch], day); });
      });
    }
    eachSummary(function (s, day) {
      if (!s || typeof s !== "object") return;
      addTotals(totals.all, s);
      ["today", "7d", "30d"].forEach(function (k) { if (day >= dayText(starts[k])) addTotals(totals[k], s); });
    });
    var archive = realm.archive || {};
    Object.keys(archive).forEach(function (ch) { if (archive[ch] && typeof archive[ch] === "object") addTotals(totals.all, archive[ch]); });
    // carried lots (rows older than the kept window) of every character and item, even when nothing touched them since
    if (realm.carry && typeof realm.carry === "object") {
      Object.keys(realm.carry).forEach(function (ch) {
        var byKey = realm.carry[ch];
        if (byKey && typeof byKey === "object") Object.keys(byKey).forEach(function (key) { lotsFor(ch, key); });
      });
    }

    function addPeriod(summary, t) {
      var d = dayNumber(t, tz);
      addTotals(totals.all, summary);
      ["today", "7d", "30d"].forEach(function (k) { if (d >= starts[k]) addTotals(totals[k], summary); });
    }

    // your purchases of each item (time, unit), for the vendor-price check
    var boughtIdx = null;
    function boughtBefore(rkey, t) {
      if (!boughtIdx) {
        boughtIdx = {};
        Object.keys(entriesAll).forEach(function (id) {
          var row = entriesAll[id];
          if (!row || typeof row !== "object" || row[3] !== "P") return;
          var q = count(known(row[7])), tot = money(known(row[9]));
          if (q && tot && tot > 0 && isNum(row[2])) { var k = itemKey(realm, row); (boughtIdx[k] || (boughtIdx[k] = [])).push([row[2], tot / q]); }
        });
      }
      var xs = (boughtIdx[rkey] || []).filter(function (x) { return x[0] <= t && x[0] >= t - BOUGHT_DAYS * DAY; }).map(function (x) { return x[1]; }).sort(function (x, y) { return x - y; });
      if (!xs.length) return null;
      var n = xs.length;
      return n % 2 ? xs[(n - 1) / 2] : (xs[n / 2 - 1] + xs[n / 2]) / 2;
    }
    // Ledger.CheckVendorPrice: returns [price to use, trusted]
    function checkVendor(rkey, vendor, t) {
      if (!(isNum(vendor) && vendor > 0)) return [null, false];
      var m = opts.marketNear ? opts.marketNear(rkey, t) : null;
      if (!(isNum(m) && m > 0)) m = null;
      var b = isNum(t) ? boughtBefore(rkey, t) : null;
      var ref = m;
      if (b && (!ref || b < ref)) ref = b;
      if (ref) {
        if (vendor <= VENDOR_MAX_RATIO * ref) return [vendor, true];
        return [b || m, false];
      }
      return [vendor, vendor <= VENDOR_UNCHECKED_MAX];
    }

    function onCraft(c) {
      var ch = c[3], after = c[4], pkey = String(c[5]);
      for (var r = 10; c[r] !== undefined; r += 4) flushCleared(ch, String(c[r]), after - 1);
      flushCleared(ch, pkey, after - 1);
      var res = { cost: 0, est: false, fromLots: 0, vendor: 0, market: 0, missing: false };
      var casts = c[7];
      for (var i = 10; c[i] !== undefined; i += 4) {
        var need = c[i + 1] * casts, rkey = String(c[i]);
        var covered = 0, lotCost = 0, lotEst = false;
        lotsFor(ch, rkey).take(need, function (nq, unit, g, src) {
          if (unit !== null) {
            covered += nq; lotCost += nq * unit;
            if (!src && realm.craftLots) src = carrySource(realm, ch, rkey, g, unit);
            if (src === "craft_est") lotEst = true;
          }
        });
        res.fromLots += lotCost;
        if (lotEst) res.est = true;
        var rest = need - covered;
        if (rest > 0) {
          var price = c[i + 2], how = c[i + 3];
          if (price === false || !isNum(price)) res.missing = true;
          else if (how === "v") {
            var cv = checkVendor(rkey, price, c[2]);
            if (cv[1]) res.vendor += rest * price;
            else { res.market += rest * (cv[0] === null ? price : cv[0]); res.est = true; }
          }
          else { res.market += rest * price; res.est = true; }
        }
      }
      res.units = c[6];
      if (res.missing) { res.cost = null; res.unit = null; }
      else { res.cost = res.fromLots + res.vendor + res.market; res.unit = res.cost / res.units; }
      lotsFor(ch, pkey).push(res.units, res.unit, false, res.est ? "craft_est" : "craft");
      crafts[c[1]] = res;
      addPeriod({ kc: casts, km: c[6] }, c[2]);
      var it = item(pkey, known(c[9]), c[5]);
      it.crafts += casts; it.made += c[6];
      if (res.cost !== null) { it.madeCost += res.cost; it.madeKnown += c[6]; }
      if (res.est || res.cost === null) it.madeEst += c[6];
    }

    var depSum = {}, depUnits = {}, depMissing = [];
    function noteDeposit(row, key) {
      var typ = row[3];
      if (typ !== "S" && typ !== "E" && typ !== "C") return;
      var q = count(known(row[7])), dep = money(known(row[11]));
      if (dep !== null && q) { depSum[key] = (depSum[key] || 0) + dep; depUnits[key] = (depUnits[key] || 0) + q; }
      else if (typ !== "S" && dep === null) depMissing.push([key, q, dayNumber(row[2], tz)]);
    }
    function estimateDeposits() {
      depMissing.forEach(function (m) {
        var key = m[0], q = m[1], dn = m[2];
        var est = q && depUnits[key] > 0 ? Math.floor(depSum[key] / depUnits[key] * q + 0.5) : null;
        ["all", "today", "7d", "30d"].forEach(function (k) {
          if (k !== "all" && !(dn >= starts[k])) return;
          var t = totals[k];
          if (est !== null) { t.depositsEst += est; t.depositsEstRows++; } else t.depositsNoEst++;
        });
      });
    }

    function onRow(row) {
      noteDeposit(row, itemKey(realm, row));
      var ch = typeof row[12] === "string" ? row[12] : "?";
      var key = itemKey(realm, row), typ = row[3];
      flushCleared(ch, key, row[1] - 1);
      var s = {};
      var qty = count(known(row[7])), total = money(known(row[9]));
      var sale = null;
      if (typ === "P") {
        s.pc = 1;
        if (qty) s.pq = qty;
        var unit = null;
        if (total !== null) { s.spend = total; if (qty) unit = total / qty; }
        if (qty) lotsFor(ch, key).push(qty, unit, row[1]);
      } else if (typ === "S") {
        s.sc = 1;
        var cut = money(known(row[10])) || 0;
        sale = { known: 0, unknown: 0, cost: 0, profit: 0, flipKnown: 0, flipCost: 0 };
        if (total !== null) { s.gross = total; s.cut = cut; sale.net = total - cut; }
        if (!qty) { s.unk = 1; sale.amountUnknown = true; }
        else {
          s.sq = qty;
          var perUnit = sale.net !== undefined ? sale.net / qty : undefined;
          var rest = lotsFor(ch, key).take(qty, function (nq, u, g, src) {
            if (!src && realm.craftLots) src = carrySource(realm, ch, key, g, u);
            if (u !== null && perUnit !== undefined && src === "craft_est") {
              sale.est = (sale.est || 0) + nq; sale.estCost = (sale.estCost || 0) + nq * u;
            } else if (u !== null && perUnit !== undefined) {
              sale.known += nq; sale.cost += nq * u;
              if (src) { sale.crafted = (sale.crafted || 0) + nq; sale.craftCost = (sale.craftCost || 0) + nq * u; }
              else {
                sale.flipKnown += nq; sale.flipCost += nq * u;
                var bRow = g && entriesAll[g];
                flipSegs.push({ key: key, sid: row[1], q: nq, p: nq * (perUnit - u), bt: bRow && isNum(bRow[2]) ? bRow[2] : null, st: row[2] });
              }
            } else sale.unknown += nq;
          });
          sale.unknown += rest;
          if (perUnit !== undefined) {
            sale.profit = sale.known * perUnit - sale.cost;
            s.profit = sale.profit;
            if (sale.crafted) {
              sale.craftProfit = sale.crafted * perUnit - sale.craftCost;
              s.kn = 1; s.kq = sale.crafted; s.kp = sale.craftProfit;
            }
            if (sale.est) {
              sale.estProfit = sale.est * perUnit - sale.estCost;
              s.xn = 1; s.xq = sale.est; s.xp = sale.estProfit;
            }
          } else {
            sale.amountUnknown = true; sale.known = 0; sale.unknown = qty;
            sale.est = undefined; sale.crafted = undefined;
          }
          if (sale.unknown > 0) s.unk = (s.unk || 0) + 1;
        }
        // recipe estimate for units with no cost (only when the caller supplies one)
        if (opts.estimate && sale.unknown > 0 && !sale.amountUnknown && sale.net !== undefined) {
          var u2 = opts.estimate(key, row[2], ch);
          if (isNum(u2) && u2 >= 0) {
            var nn = sale.unknown, pu = sale.net / qty, had = sale.est !== undefined;
            sale.est = (sale.est || 0) + nn; sale.estCost = (sale.estCost || 0) + nn * u2;
            sale.estProfit = sale.est * pu - sale.estCost; sale.estOld = nn; sale.unknown = 0;
            s.unk -= 1;
            if (!had) s.xn = (s.xn || 0) + 1;
            s.xq = (s.xq || 0) + nn; s.xp = (s.xp || 0) + nn * (pu - u2);
          }
        }
        sales[row[1]] = sale;
      } else if (typ === "E" || typ === "C") {
        s[typ === "E" ? "ec" : "cc"] = 1;
        var dep = money(known(row[11]));
        if (dep !== null) s.dep = dep;
      } else if (typ === "D") {
        s.dc = 1;
        var dep2 = money(known(row[11]));
        if (dep2 === null) dep2 = total;
        if (dep2 !== null) s.dep = dep2;
      }
      addPeriod(s, row[2]);
      var it = item(key, known(row[6]), known(row[4]));
      if (typ === "P") it.bought += s.pq || 0;
      else if (typ === "S") {
        it.sales += 1; it.sold += s.sq || 0; it.net += (s.gross || 0) - (s.cut || 0); it.profit += s.profit || 0;
        if (sale) {
          var pu2 = sale.net !== undefined && qty ? sale.net / qty : 0;
          it.craftSold += s.kq || 0; it.craftProfit += s.kp || 0;
          if (sale.crafted) { it.craftNet += sale.crafted * pu2; it.craftCost += sale.craftCost; }
          it.estSold += s.xq || 0; it.estProfit += s.xp || 0;
          if (sale.est) { it.estNet += sale.est * pu2; it.estCost += sale.estCost; }
          if (sale.flipKnown) { it.flipSold += sale.flipKnown; it.flipProfit += sale.flipKnown * pu2 - sale.flipCost; }
        }
      } else it.depositsLost += s.dep || 0;
    }

    // rows and crafts in recording order
    var entries = realm.entries && typeof realm.entries === "object" ? realm.entries : {};
    var entriesAll = entries;
    var first = isNum(realm.first) ? realm.first : 1;
    var nextId = isNum(realm.nextId) ? realm.nextId : 1;
    if (nextId - first > 200000) nextId = first; // corrupt ids: do not crawl
    var cl = realm.crafts && realm.crafts.v === 1 && realm.crafts.list && typeof realm.crafts.list === "object" ? realm.crafts.list : null;
    var craftIds = cl ? Object.keys(cl).map(Number).filter(function (x) { return isNum(x) && validCraft(cl[x]) && cl[x][1] === x; }).sort(function (a, b) { return a - b; }) : [];
    var ci = 0;
    function craftsBefore(id) {
      while (ci < craftIds.length) {
        var c = cl[craftIds[ci]];
        if (c[4] >= id) break;
        onCraft(c);
        ci++;
      }
    }
    for (var id = first; id <= nextId - 1; id++) {
      var row = entries[id];
      if (row && typeof row === "object") { craftsBefore(id); onRow(row); }
    }
    craftsBefore(Infinity);
    Object.keys(clears).forEach(function (ch) { Object.keys(clears[ch]).forEach(function (key) { flushCleared(ch, key, Infinity); }); });

    // open inventory
    estimateDeposits();
    Object.keys(lots).forEach(function (ch) {
      Object.keys(lots[ch]).forEach(function (key) {
        lots[ch][key].q.forEach(function (lot) {
          if (!(lot.qty > 0)) return;
          var it = item(key);
          it.openQty += lot.qty;
          if (lot.unit !== null) { it.openCost += lot.qty * lot.unit; }
          if (lot.src === "craft" || lot.src === "craft_est") {
            it.openCrafted += lot.qty;
            if (lot.unit === null) it.openCraftedUnknown += lot.qty; else it.openCraftedCost += lot.qty * lot.unit;
            if (lot.src === "craft_est") it.openCraftedEst += lot.qty;
          }
        });
      });
    });
    // names learned by the ledger (lower-case name -> key): fill unnamed items
    if (realm.names && typeof realm.names === "object") {
      Object.keys(realm.names).forEach(function (nm) {
        var k = realm.names[nm];
        if (typeof k === "string" && items[k] && !items[k].name) items[k].name = nm.replace(/\b\w/g, function (m) { return m.toUpperCase(); });
      });
    }
    return { totals: totals, items: items, sales: sales, crafts: crafts, entries: entries, craftList: cl, craftIds: craftIds, tz: tz, flipSegs: flipSegs };
  }

  /* ------------------------------------------------------------------ track record (aggregates of the user's own flips) */
  // Per resale of bought units (a sale): profit = net after the AH cut minus what was paid (oldest purchase first), as in
  // the Ledger's "Bought and resold". Hold = sale time minus the earliest matched purchase. Deposits are not per trade
  // (expiries are listed separately), so the card shows them beside the totals. Computed in the browser only.
  function median(xs) {
    if (!xs.length) return null;
    var a = xs.slice().sort(function (x, y) { return x - y; }), m = Math.floor(a.length / 2);
    return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
  }
  function trackRecord(a) {
    var segs = (a && a.flipSegs) || [], bySale = {}, order = [];
    segs.forEach(function (sg) {
      var x = bySale[sg.sid];
      if (!x) { x = bySale[sg.sid] = { key: sg.key, p: 0, q: 0, bt: null, st: sg.st }; order.push(sg.sid); }
      x.p += sg.p; x.q += sg.q;
      if (isNum(sg.bt) && (x.bt === null || sg.bt < x.bt)) x.bt = sg.bt;
    });
    var list = order.map(function (k) { return bySale[k]; });
    function agg(xs) {
      var net = 0, wins = 0;
      xs.forEach(function (x) { net += x.p; if (x.p > 0) wins++; });
      return { n: xs.length, wins: wins, winRate: xs.length ? wins / xs.length : null, net: net };
    }
    var all = agg(list);
    var holds = list.filter(function (x) { return x.bt !== null; }).map(function (x) { return (x.st - x.bt) / 3600; });
    var byItem = {};
    list.forEach(function (x) { var it = byItem[x.key] || (byItem[x.key] = { key: x.key, net: 0, n: 0 }); it.net += x.p; it.n++; });
    var items = Object.keys(byItem).map(function (k) { var it = byItem[k]; it.name = (a.items[k] && a.items[k].name) || ("Item " + k); return it; })
      .sort(function (x, y) { return y.net - x.net; });
    var top = items[0] || null;
    var rest = top ? agg(list.filter(function (x) { return x.key !== top.key; })) : null;
    var fast = agg(list.filter(function (x) { return x.bt !== null && x.st - x.bt < DAY; }));
    var slow = agg(list.filter(function (x) { return x.bt !== null && x.st - x.bt >= DAY; }));
    var t = a.totals.all;
    return { all: all, medianHoldH: median(holds), items: items.length, best: items.slice(0, 3).filter(function (x) { return x.net > 0; }),
      worst: items.slice(-3).reverse().filter(function (x) { return x.net < 0; }), top: top,
      topShare: top && all.net > 0 && top.net > 0 ? top.net / all.net : null, rest: rest, fast: fast, slow: slow,
      deposits: (t.deposits || 0) + (t.depositsEst || 0), depositsEst: t.depositsEst || 0 };
  }

  /* ------------------------------------------------------------------ view model */
  function extractLedger(env) {
    var db = env && env.AuctionTrendsDB;
    if (!db || typeof db !== "object") {
      if (env && env.AuctionTrendsCharDB) throw new LuaError("This is a character's AuctionTrends file, which has no ledger. Pick the account file: WTF / Account / <your account> / SavedVariables / AuctionTrends.lua.", 0);
      throw new LuaError("This file has no AuctionTrends data (AuctionTrendsDB). Pick AuctionTrends.lua from the account's SavedVariables folder.", 0);
    }
    var ledger = db.ledger;
    if (!ledger || typeof ledger !== "object") throw new LuaError("This AuctionTrends file has no ledger yet. Open the Ledger tab in game once, then /reload.", 0);
    var realms = {};
    Object.keys(ledger).forEach(function (k) {
      var r = ledger[k];
      if (r && typeof r === "object") realms[k] = r;
    });
    if (!Object.keys(realms).length) throw new LuaError("The ledger in this file is empty.", 0);
    return realms;
  }

  // Compact copy of what the analysis reads, so a reload can recompute (windows depend on today's date).
  function compactRealm(r) {
    var out = {};
    ["entries", "crafts", "carry", "craftLots", "cleared", "daily", "archive", "names", "first", "nextId"].forEach(function (k) {
      if (r[k] !== undefined) out[k] = r[k];
    });
    return out;
  }

  function buildSummary(realms, meta) {
    var out = { v: 1, savedAt: Date.now(), fileName: (meta && meta.fileName) || "", fileModified: (meta && meta.fileModified) || null, realms: {} };
    Object.keys(realms).forEach(function (k) { out.realms[k] = compactRealm(realms[k]); });
    return out;
  }

  var TYPE_LABEL = { P: "Purchase", S: "Sale", E: "Expired", C: "Cancelled", D: "Deposit" };

  function viewModel(realm, opts) {
    opts = opts || {};
    var a = analyzeRealm(realm, opts);
    var rows = [];
    var entries = a.entries;
    Object.keys(entries).forEach(function (id) {
      var row = entries[id];
      if (!row || typeof row !== "object") return;
      var typ = row[3], sale = a.sales[row[1]];
      var kind = typ === "S" && sale && (sale.crafted || sale.est) ? "craftsale" : typ === "S" ? "sale" : typ === "P" ? "purchase" : "other";
      var r = { kind: kind, id: row[1], time: row[2], type: typ, label: kind === "craftsale" ? "Craft sale" : (TYPE_LABEL[typ] || typ),
        key: itemKey(realm, row), name: known(row[19]) || known(row[6]), qty: count(known(row[7])), total: money(known(row[9])),
        cut: money(known(row[10])), deposit: money(known(row[11])) };
      if (!r.name) { var it = a.items[r.key]; r.name = (it && it.name) || ("Item " + r.key); }
      if (sale) {
        r.profit = sale.profit; r.known = sale.known; r.unknown = sale.unknown; r.amountUnknown = !!sale.amountUnknown;
        r.crafted = sale.crafted || 0; r.craftProfit = sale.craftProfit; r.est = sale.est || 0; r.estProfit = sale.estProfit;
        r.net = sale.net;
        r.flipProfit = sale.flipKnown ? sale.flipKnown * (sale.net / r.qty) - sale.flipCost : 0;
        r.flipKnown = sale.flipKnown;
      }
      rows.push(r);
    });
    if (a.craftList) {
      a.craftIds.forEach(function (cid) {
        var c = a.craftList[cid], res = a.crafts[cid] || {};
        rows.push({ kind: "craft", id: cid, time: c[2], label: "Crafted", key: String(c[5]), name: known(c[9]) || ((a.items[String(c[5])] || {}).name) || ("Item " + c[5]),
          qty: c[6], casts: c[7], cost: res.cost, unit: res.unit, est: !!res.est, missing: !!res.missing });
      });
    }
    rows.sort(function (x, y) { return y.time - x.time || (y.kind === "craft" ? 1 : 0) - (x.kind === "craft" ? 1 : 0); });
    var craftItems = Object.keys(a.items).map(function (k) { return a.items[k]; }).filter(function (it) {
      return it.crafts > 0 || it.craftSold > 0 || it.estSold > 0;
    });
    var stock = Object.keys(a.items).map(function (k) { return a.items[k]; }).filter(function (it) { return it.openCrafted > 0; });
    return { analysis: a, rows: rows, craftItems: craftItems, stock: stock, track: trackRecord(a) };
  }

  /* ------------------------------------------------------------------ formatting */
  function fmtMoney(c, opts) {
    opts = opts || {};
    if (c === null || c === undefined || !isFinite(c)) return "?";
    var neg = c < 0, v = Math.round(Math.abs(c));
    var g = Math.floor(v / 10000), s = Math.floor((v % 10000) / 100), cc = v % 100;
    var parts = [];
    if (g) parts.push(g.toLocaleString("en-US") + "g");
    if (s) parts.push(s + "s");
    if (cc || !parts.length) parts.push(cc + "c");
    var sign = neg ? "-" : (opts.signed && v > 0 ? "+" : "");
    return sign + parts.join(" ");
  }

  var api = { parseSavedVariables: parseSavedVariables, extractLedger: extractLedger, analyzeRealm: analyzeRealm, viewModel: viewModel,
    buildSummary: buildSummary, fmtMoney: fmtMoney, dayNumber: dayNumber, LuaError: LuaError, trackRecord: trackRecord };

  root.FahdProfits = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  /* ------------------------------------------------------------------ browser UI */
  if (typeof document === "undefined" || typeof window === "undefined") return;
  var LS_KEY = "fahd_my_profits_v1", AI_KEY = "fahd_my_profits_ai", REALM_KEY = "fahd_my_profits_realm";
  var panel = document.getElementById("profits");
  if (!panel) return;

  function esc(s) { return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v) { try { if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); return true; } catch (e) { return false; } }

  var state = { summary: null, handle: null, realm: null, sort: { key: "profit", dir: -1 }, error: "", note: "", busy: false };

  /* IndexedDB: the picked file's handle (Chrome / Edge), so Refresh can re-read it */
  function idb() {
    return new Promise(function (res, rej) {
      if (!window.indexedDB) return rej(new Error("no IndexedDB"));
      var rq = indexedDB.open("fahd-my-profits", 1);
      rq.onupgradeneeded = function () { rq.result.createObjectStore("handles"); };
      rq.onsuccess = function () { res(rq.result); };
      rq.onerror = function () { rej(rq.error); };
    });
  }
  function idbOp(mode, fn) {
    return idb().then(function (db) {
      return new Promise(function (res, rej) {
        var tx = db.transaction("handles", mode), rq = fn(tx.objectStore("handles"));
        tx.oncomplete = function () { res(rq && rq.result); };
        tx.onerror = function () { rej(tx.error); };
      });
    }).catch(function () { return undefined; });
  }
  var saveHandle = function (h) { return idbOp("readwrite", function (s) { return h ? s.put(h, "ledger") : s.delete("ledger"); }); };
  var loadHandle = function () { return idbOp("readonly", function (s) { return s.get("ledger"); }); };

  function loadStored() {
    try {
      var s = JSON.parse(lsGet(LS_KEY) || "null");
      if (s && s.v === 1 && s.realms && typeof s.realms === "object") state.summary = s;
    } catch (e) { state.summary = null; }
    state.realm = lsGet(REALM_KEY);
  }

  function acceptText(text, meta) {
    var env = parseSavedVariables(text);
    var realms = extractLedger(env);
    var sum = buildSummary(realms, meta);
    state.summary = sum;
    state.error = "";
    if (!lsSet(LS_KEY, JSON.stringify(sum))) state.note = "Loaded, but this browser could not remember it (storage blocked): load it again next visit.";
    render();
  }

  function readFile(file) {
    state.busy = true; render();
    return file.text().then(function (text) {
      state.busy = false;
      try { acceptText(text, { fileName: file.name, fileModified: file.lastModified }); }
      catch (e) { state.error = e && e.message ? e.message : String(e); render(); }
    }, function (e) { state.busy = false; state.error = "Could not read the file: " + (e && e.message || e); render(); });
  }

  var canPick = typeof window.showOpenFilePicker === "function";
  function pick() {
    state.note = "";
    if (!canPick) { var inp = document.getElementById("mp-file"); if (inp) inp.click(); return; }
    window.showOpenFilePicker({ multiple: false, types: [{ description: "AuctionTrends saved data", accept: { "text/plain": [".lua"] } }] })
      .then(function (hs) {
        var h = hs[0];
        state.handle = h;
        return saveHandle(h).then(function () { return h.getFile(); }).then(readFile);
      }, function (e) { if (!e || e.name !== "AbortError") { state.error = "Could not open the file picker: " + (e && e.message || e); render(); } });
  }
  function refresh() {
    var h = state.handle;
    if (!h) { pick(); return; }
    state.note = "";
    var opts = { mode: "read" };
    Promise.resolve(h.queryPermission ? h.queryPermission(opts) : "granted").then(function (p) {
      if (p === "granted") return p;
      return h.requestPermission ? h.requestPermission(opts) : "denied";
    }).then(function (p) {
      if (p !== "granted") { state.error = "The browser did not allow reading the file again. Click Load my ledger to pick it again."; render(); return; }
      return h.getFile().then(readFile);
    }).catch(function (e) { state.error = "Could not re-read the file: " + (e && e.message || e) + ". Click Load my ledger to pick it again."; render(); });
  }
  function forget() {
    state.summary = null; state.handle = null; state.error = ""; state.note = "";
    lsSet(LS_KEY, null); lsSet(AI_SUM_KEY, null); saveHandle(null);
    render();
  }

  /* market prices from the dashboard payload (copper per unit) */
  function market(id) {
    var f = window.__fahd, P = f && f.P;
    if (!P || !id) return null;
    var k = String(id);
    var q = (P.q && P.q[k]) || (P.qx && P.qx[k]);
    if (q && isNum(q[0]) && q[0] > 0) return { price: q[0], src: "current price" };
    var lists = [[P.full_ah, "item_id", "min_buyout"], [P.opp, "id", "price"]];
    for (var i = 0; i < lists.length; i++) {
      var L = lists[i][0];
      if (!Array.isArray(L)) continue;
      for (var j = 0; j < L.length; j++) {
        if (String(L[j][lists[i][1]]) === k) {
          var v = L[j][lists[i][2]];
          if (isNum(v) && v > 0) return { price: v, src: "lowest buyout" };
        }
      }
    }
    return null;
  }

  function when(t) {
    var d = new Date(t * 1000);
    return d.toLocaleDateString("en-US", { month: "short", day: "numeric" }) + " " + d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  }
  function cls(v) { return v > 0 ? "mp-pos" : v < 0 ? "mp-neg" : ""; }
  function signed(v, est) { return (est ? "~" : "") + fmtMoney(v, { signed: true }); }

  function saleProfitCell(r) {
    if (r.amountUnknown) return "cost ?";
    var star = r.unknown > 0 ? "*" : "";
    if (!r.known) {
      if (r.est) return "~" + fmtMoney(r.estProfit, { signed: true }) + star;
      return "cost ?";
    }
    var t = '<span class="' + cls(r.profit) + '">' + fmtMoney(r.profit, { signed: true }) + "</span>";
    if (r.est) t += ' <span class="' + cls(r.estProfit) + '">~' + fmtMoney(r.estProfit, { signed: true }) + "</span>";
    return t + star;
  }

  var HELP = '<div class="mp-help"><p><b>Where the file is:</b> in your WoW: Forever folder, open <code>WTF</code> › <code>Account</code> › <code>&lt;your account&gt;</code> › <code>SavedVariables</code> › <code>AuctionTrends.lua</code>. Use the one directly in the account folder, not the one inside a realm or character folder (those only hold character settings).</p>' +
    '<p><b>First type <code>/reload</code> in game or log out.</b> The game writes saved addon data only on reload or logout, so newer crafts and sales are not in the file until then.</p>' +
    '<p class="muted">The file stays on this device. It is read in your browser only: nothing is uploaded or sent anywhere, and Ask AI only sees it if you turn on "Include my profits".</p></div>';

  function totalsCards(t) {
    var periods = [["today", "Today"], ["7d", "Last 7 days"], ["all", "All time"]];
    return '<div class="mp-cards">' + periods.map(function (p) {
      var x = t[p[0]];
      var estLine = x.estSales ? '<div class="mp-sub">Crafted, estimated cost: <span class="' + cls(x.estProfit) + '">~' + fmtMoney(x.estProfit, { signed: true }) + "</span> (" + x.estSales + " sale" + (x.estSales === 1 ? "" : "s") + ", not in the total)</div>" : "";
      return '<div class="mp-card"><div class="mp-k">' + p[1] + '</div><div class="mp-v ' + cls(x.craftProfit) + '">' + fmtMoney(x.craftProfit, { signed: true }) + '</div>' +
        '<div class="mp-sub">' + x.craftSales + " craft sale" + (x.craftSales === 1 ? "" : "s") + " · " + x.crafts + " craft" + (x.crafts === 1 ? "" : "s") + ", " + x.made + " made</div>" + estLine + "</div>";
    }).join("") + "</div>";
  }

  var ITEM_COLS = [
    ["name", "Item"], ["made", "Crafted"], ["soldCraft", "Sold"], ["avgCost", "Avg cost"], ["avgSale", "Avg sale"], ["profit", "Profit"]
  ];
  function itemRows(vm) {
    return vm.craftItems.map(function (it) {
      var sold = it.craftSold + it.estSold;
      var soldCost = it.craftCost + it.estCost;
      var avgCost = sold ? soldCost / sold : (it.madeKnown ? it.madeCost / it.madeKnown : null);
      var avgSale = sold ? (it.craftNet + it.estNet) / sold : null;
      return { name: it.name || ("Item " + it.key), made: it.made, soldCraft: sold, avgCost: avgCost, avgSale: avgSale,
        profit: it.craftProfit, estProfit: it.estProfit, estSold: it.estSold, costEst: it.madeEst > 0 || it.estSold > 0, costUnknown: it.madeKnown < it.made };
    });
  }
  function itemTable(vm) {
    var rows = itemRows(vm), s = state.sort;
    rows.sort(function (a, b) {
      var x = a[s.key], y = b[s.key];
      if (s.key === "name") return s.dir * String(x).localeCompare(String(y));
      x = x === null ? -Infinity : x; y = y === null ? -Infinity : y;
      return s.dir * (x - y) || String(a.name).localeCompare(String(b.name));
    });
    if (!rows.length) return '<p class="muted">No crafts recorded on this realm yet. Open each profession window once in game so the addon learns your recipes, then craft.</p>';
    var head = ITEM_COLS.map(function (c) {
      var on = s.key === c[0];
      return '<th scope="col" aria-sort="' + (on ? (s.dir > 0 ? "ascending" : "descending") : "none") + '"><button type="button" class="mp-sort" data-sort="' + c[0] + '">' + c[1] + (on ? (s.dir > 0 ? " ▲" : " ▼") : "") + "</button></th>";
    }).join("");
    var body = rows.map(function (r) {
      var mark = r.costEst ? "~" : "";
      var prof = '<span class="' + cls(r.profit) + '">' + fmtMoney(r.profit, { signed: true }) + "</span>" +
        (r.estSold ? ' <span class="' + cls(r.estProfit) + '" title="Estimated reagent cost; not in the Ledger profit">~' + fmtMoney(r.estProfit, { signed: true }) + "</span>" : "");
      return '<tr><td class="mp-name">' + esc(r.name) + '</td><td data-l="Crafted">' + r.made + (r.costUnknown ? ' <span class="muted" title="Some crafts had a reagent with no price">?</span>' : "") +
        '</td><td data-l="Sold">' + r.soldCraft + '</td><td data-l="Avg cost">' + (r.avgCost === null ? "?" : mark + fmtMoney(r.avgCost)) +
        '</td><td data-l="Avg sale">' + (r.avgSale === null ? "–" : fmtMoney(r.avgSale)) + '</td><td data-l="Profit">' + prof + "</td></tr>";
    }).join("");
    return '<div class="tbl-wrap"><table class="data mp-table mp-items"><thead><tr>' + head + "</tr></thead><tbody>" + body + "</tbody></table></div>" +
      '<p class="muted small">Sold and averages count the crafted units that sold, after the AH cut. Profit is the Ledger\'s crafting profit; "~" marks an estimated reagent cost (market value instead of what you paid), shown beside the known profit and not added to it.</p>';
  }

  function recentTable(vm) {
    var rows = vm.rows.filter(function (r) { return r.kind === "craft" || r.kind === "craftsale"; }).slice(0, 30);
    if (!rows.length) return '<p class="muted">No crafts or craft sales recorded yet.</p>';
    var body = rows.map(function (r) {
      if (r.kind === "craft") {
        var cost = r.cost === null || r.cost === undefined ? "?" : (r.est ? "~" : "") + fmtMoney(r.cost);
        return '<tr><td data-l="When">' + esc(when(r.time)) + '</td><td data-l="What"><span class="mp-tag mp-craft">Crafted</span></td><td class="mp-name">' + esc(r.name) + (r.casts > 1 ? ' <span class="muted">(' + r.casts + " crafts)</span>" : "") +
          '</td><td data-l="Qty">' + r.qty + '</td><td data-l="Cost / net">' + cost + '</td><td data-l="Profit">–</td></tr>';
      }
      return '<tr><td data-l="When">' + esc(when(r.time)) + '</td><td data-l="What"><span class="mp-tag mp-sale">Craft sale</span></td><td class="mp-name">' + esc(r.name) +
        '</td><td data-l="Qty">' + (r.qty === null ? "?" : r.qty) + '</td><td data-l="Cost / net">' + (r.net === undefined ? "?" : fmtMoney(r.net)) + '</td><td data-l="Profit">' + saleProfitCell(r) + "</td></tr>";
    }).join("");
    return '<div class="tbl-wrap"><table class="data mp-table mp-recent"><thead><tr><th>When</th><th>What</th><th>Item</th><th>Qty</th><th>Cost / net</th><th>Profit</th></tr></thead><tbody>' + body + "</tbody></table></div>" +
      '<p class="muted small">Craft rows show the reagents\' cost. Craft sale rows show the net after the AH cut and the profit over the crafted units\' cost. "*" means some units had no known cost.</p>';
  }

  function pct(x) { return x === null || x === undefined ? "?" : Math.round(x * 100) + "%"; }
  function hoursText(h) { return h === null ? "?" : h < 48 ? Math.round(h) + " h" : (Math.round(h / 2.4) / 10) + " days"; }
  function trackCard(tr) {
    if (!tr || !tr.all.n) return "";
    var a = tr.all, names = function (xs) { return xs.map(function (x) { return esc(x.name) + " " + fmtMoney(x.net, { signed: true }); }).join(", "); };
    var h = '<div class="mp-track" id="mp-track"><h4 class="card-h">Your track record</h4><div class="mp-cards">' +
      '<div class="mp-card"><div class="mp-k">Resales that made money</div><div class="mp-v">' + pct(a.winRate) + '</div><div class="mp-sub">' + a.wins + " of " + a.n + " resales · " + tr.items + " items</div></div>" +
      '<div class="mp-card"><div class="mp-k">Net before deposits</div><div class="mp-v ' + cls(a.net) + '">' + fmtMoney(a.net, { signed: true }) + '</div><div class="mp-sub">Lost deposits, all listings: ~' + fmtMoney(tr.deposits) + "</div></div>" +
      '<div class="mp-card"><div class="mp-k">Median hold</div><div class="mp-v">' + hoursText(tr.medianHoldH) + '</div><div class="mp-sub">Sold within a day: ' + tr.fast.n + " (" + fmtMoney(tr.fast.net, { signed: true }) + ") · longer: " + tr.slow.n + " (" + fmtMoney(tr.slow.net, { signed: true }) + ")</div></div></div>";
    var lines = [];
    if (tr.top && tr.topShare !== null && tr.topShare >= 0.5) {
      lines.push("<b>Concentrated:</b> " + esc(tr.top.name) + " made " + fmtMoney(tr.top.net, { signed: true }) + (tr.topShare > 1 ? ", more than your whole flip net" : " (" + pct(tr.topShare) + " of the net)") + ". Everything else: " +
        tr.rest.wins + " of " + tr.rest.n + " won, " + '<span class="' + cls(tr.rest.net) + '">' + fmtMoney(tr.rest.net, { signed: true }) + "</span>.");
    }
    if (tr.best.length) lines.push("<b>Best:</b> " + names(tr.best) + ".");
    if (tr.worst.length) lines.push("<b>Worst:</b> " + names(tr.worst) + ".");
    h += lines.length ? '<p class="small">' + lines.join(" ") + "</p>" : "";
    return h + '<p class="muted small">Worked out in this browser from your file; nothing is uploaded or saved on the site. A resale is one sale of units you bought, net after the 5% cut minus what you paid (oldest purchase first). Expired listings cost deposits, which are shown as a total because they are not tied to one trade.</p></div>';
  }

  function flipsBlock(vm) {
    var t = vm.analysis.totals;
    var periods = [["today", "Today"], ["7d", "Last 7 days"], ["all", "All time"]];
    var cards = '<div class="mp-cards">' + periods.map(function (p) {
      var x = t[p[0]];
      return '<div class="mp-card"><div class="mp-k">' + p[1] + '</div><div class="mp-v ' + cls(x.flipProfit) + '">' + fmtMoney(x.flipProfit, { signed: true }) + '</div>' +
        '<div class="mp-sub">Lost deposits, all listings (crafted and bought): ' + fmtMoney(x.deposits) + (x.depositsEst ? " + ~" + fmtMoney(x.depositsEst) + " estimated" : "") + "</div></div>";
    }).join("") + "</div>";
    cards += trackCard(vm.track);
    var rows = vm.rows.filter(function (r) { return r.kind === "sale" && r.flipKnown > 0; }).slice(0, 15);
    var tbl = rows.length ? '<div class="tbl-wrap"><table class="data mp-table mp-recent"><thead><tr><th>When</th><th>Item</th><th>Qty</th><th>Net</th><th>Flip profit</th></tr></thead><tbody>' +
      rows.map(function (r) {
        return '<tr><td data-l="When">' + esc(when(r.time)) + '</td><td class="mp-name">' + esc(r.name) + '</td><td data-l="Qty">' + r.flipKnown + (r.flipKnown < r.qty ? " of " + r.qty : "") +
          '</td><td data-l="Net">' + fmtMoney(r.net) + '</td><td data-l="Flip profit"><span class="' + cls(r.flipProfit) + '">' + fmtMoney(r.flipProfit, { signed: true }) + "</span></td></tr>";
      }).join("") + "</tbody></table></div>" : '<p class="muted">No resales of bought items recorded yet.</p>';
    return cards + tbl + '<p class="muted small">Flip profit is the Ledger\'s "Bought and resold": sales of units you bought on the AH, net after the AH cut minus what you paid (oldest purchase first). Deposits lost on expired or cancelled auctions are shown separately; they cover every listing, crafted items included. An expired or cancelled listing with no recorded deposit is estimated from the deposit that item\'s own sales returned ("~"), like the Ledger.</p>';
  }

  function stockBlock(vm) {
    if (!vm.stock.length) return '<p class="muted">No unsold crafted items in the ledger.</p>';
    var total = 0, netTotal = 0, missing = 0;
    var body = vm.stock.map(function (it) {
      var id = /^\d+$/.test(it.key) ? it.key : it.itemID;
      var m = market(id);
      var val = m ? m.price * it.openCrafted : null;
      var net = m ? Math.floor(m.price * 0.95) * it.openCrafted : null;
      if (val !== null) { total += val; netTotal += net; } else missing++;
      var unitCost = it.openCrafted > it.openCraftedUnknown ? it.openCraftedCost / (it.openCrafted - it.openCraftedUnknown) : null;
      return '<tr><td class="mp-name">' + esc(it.name || ("Item " + it.key)) + '</td><td data-l="Unsold">' + it.openCrafted + '</td><td data-l="Craft cost">' +
        (unitCost === null ? "?" : (it.openCraftedEst ? "~" : "") + fmtMoney(unitCost * it.openCrafted)) + '</td><td data-l="Market each">' + (m ? fmtMoney(m.price) : "no price") +
        '</td><td data-l="Value">' + (val === null ? "–" : "~" + fmtMoney(val)) + '</td><td data-l="After 5% cut">' + (net === null ? "–" : "~" + fmtMoney(net)) + "</td></tr>";
    }).join("");
    return '<div class="tbl-wrap"><table class="data mp-table mp-stock"><thead><tr><th>Item</th><th>Unsold</th><th>Craft cost</th><th>Market each</th><th>Value</th><th>After 5% cut</th></tr></thead><tbody>' + body + "</tbody></table></div>" +
      '<p class="muted small">Estimate: unsold crafted units still in the ledger (not sold, not used in another craft) × the dashboard\'s current market price' +
      (total ? ". Total ~" + fmtMoney(total) + ", ~" + fmtMoney(netTotal) + " after the 5% AH cut" : "") + (missing ? " · " + missing + " item" + (missing === 1 ? "" : "s") + " without a dashboard price" : "") + ".</p>";
  }

  var AI_SUM_KEY = "fahd_my_profits_ai_summary";
  function aiSummary() {
    if (!state.summary) return null;
    var names = Object.keys(state.summary.realms);
    var rk = state.realm && state.summary.realms[state.realm] ? state.realm : names[0];
    var vm;
    try { vm = viewModel(state.summary.realms[rk], { now: Math.floor(Date.now() / 1000) }); } catch (e) { return null; }
    var t = vm.analysis.totals, g = function (c) { return Math.round(c / 100) / 100; };
    var per = function (x) { return { crafting_profit_g: g(x.craftProfit), crafting_estimated_g: g(x.estProfit), flip_profit_g: g(x.flipProfit), deposits_lost_g: g(x.deposits) }; };
    return { realm: rk, source: "AuctionTrends ledger loaded by the user in this browser", today: per(t.today), last_7_days: per(t["7d"]), all_time: per(t.all),
      flip_track_record: (function (tr) { return tr && tr.all.n ? { resales: tr.all.n, won: tr.all.wins, net_before_deposits_g: g(tr.all.net), deposits_lost_all_listings_g: g(tr.deposits),
        median_hold_hours: tr.medianHoldH === null ? null : Math.round(tr.medianHoldH), top_item: tr.top ? tr.top.name : null, top_item_share: tr.topShare === null ? null : Math.round(tr.topShare * 100) / 100,
        rest_net_g: tr.rest ? g(tr.rest.net) : null, rest_won: tr.rest ? tr.rest.wins + "/" + tr.rest.n : null } : null; })(vm.track),
      crafted_items: itemRows(vm).slice(0, 25).map(function (r) { return { item: r.name, crafted: r.made, sold: r.soldCraft, profit_g: g(r.profit), estimated_profit_g: g(r.estProfit) }; }) };
  }
  function saveAiSummary() {
    var a = state.summary ? aiSummary() : null;
    if (a) { a.as_of = new Date(state.summary.savedAt).toISOString(); lsSet(AI_SUM_KEY, JSON.stringify(a)); }
    else lsSet(AI_SUM_KEY, null);
  }

  function render() {
    var sum = state.summary;
    var h = '<section class="mp" aria-labelledby="mp-h"><div class="sec-head"><h2 id="mp-h">My profits</h2><p>Crafting and flip profit from your AuctionTrends ledger.</p></div>';
    h += '<div class="card mp-load"><div class="mp-actions"><button type="button" class="btn primary" id="mp-load">Load my ledger</button>';
    if (sum || state.handle) h += '<button type="button" class="btn" id="mp-refresh">Refresh</button>';
    if (sum) h += '<button type="button" class="btn" id="mp-forget">Forget</button>';
    h += '<input type="file" id="mp-file" accept=".lua,text/plain" hidden>';
    h += '</div><p class="muted small mp-privacy">The file stays on this device. It is read in your browser only and never uploaded.</p>';
    if (state.busy) h += '<p class="muted">Reading…</p>';
    if (state.error) h += '<p class="mp-err" role="alert">' + esc(state.error) + "</p>";
    if (state.note) h += '<p class="muted small">' + esc(state.note) + "</p>";
    if (!sum) { h += HELP + "</div></section>"; panel.innerHTML = h; bind(); return; }

    var names = Object.keys(sum.realms);
    var rk = state.realm && sum.realms[state.realm] ? state.realm : (names.indexOf("PvE Alliance") >= 0 ? "PvE Alliance" : names[0]);
    state.realm = rk;
    var loaded = new Date(sum.savedAt);
    h += '<p class="muted small">Loaded ' + esc(sum.fileName || "AuctionTrends.lua") + (sum.fileModified ? ", saved by the game " + esc(new Date(sum.fileModified).toLocaleString("en-US")) : "") +
      " · read " + esc(loaded.toLocaleString("en-US")) + ". After playing, <code>/reload</code> in game, then click Refresh.</p>";
    if (names.length > 1) {
      h += '<label class="mp-realm">Realm <select id="mp-realm">' + names.map(function (n) { return '<option' + (n === rk ? " selected" : "") + ">" + esc(n) + "</option>"; }).join("") + "</select></label>";
    }
    h += '<label class="mp-ai"><input type="checkbox" id="mp-ai"' + (lsGet(AI_KEY) === "1" ? " checked" : "") + '> Include my profits in Ask AI (off by default; sent to Gemini only when you ask a question)</label>';
    h += "</div>";
    var vm;
    try { vm = viewModel(sum.realms[rk], { now: Math.floor(Date.now() / 1000) }); }
    catch (e) { panel.innerHTML = h + '<p class="mp-err">Could not work out the ledger: ' + esc(e && e.message || e) + "</p></section>"; bind(); return; }
    var t = vm.analysis.totals.all;
    if (!vm.rows.length) h += '<div class="card"><p>This ledger has no rows yet.</p>' + HELP + "</div>";
    h += '<div class="card"><h3 class="card-h">Crafting profit</h3>' + totalsCards(vm.analysis.totals) +
      '<p class="muted small">Realized when crafted items sell: net after the AH cut minus reagent cost, as in the in-game Ledger ("Crafted"). Sales whose reagent cost is estimated are shown with "~" and kept out of the total, like the Ledger.</p></div>';
    h += '<div class="card"><h3 class="card-h">By crafted item</h3>' + itemTable(vm) + "</div>";
    h += '<div class="card"><h3 class="card-h">Recent crafts and craft sales</h3>' + recentTable(vm) + "</div>";
    h += '<div class="card"><h3 class="card-h">Flip profit (bought and resold)</h3>' + flipsBlock(vm) + "</div>";
    h += '<div class="card"><h3 class="card-h">Unsold crafted stock <span class="muted small">(estimate)</span></h3>' + stockBlock(vm) + "</div>";
    h += '<details class="card mp-helpbox"><summary>Where is the file?</summary>' + HELP + "</details>";
    h += "</section>";
    panel.innerHTML = h;
    bind();
    saveAiSummary();
  }

  function bind() {
    var b;
    if ((b = document.getElementById("mp-load"))) b.onclick = pick;
    if ((b = document.getElementById("mp-refresh"))) b.onclick = refresh;
    if ((b = document.getElementById("mp-forget"))) b.onclick = forget;
    if ((b = document.getElementById("mp-file"))) b.onchange = function (e) { var el = e.target; if (el.files && el.files[0]) readFile(el.files[0]); el.value = ""; };
    if ((b = document.getElementById("mp-realm"))) b.onchange = function (e) { state.realm = e.target.value; lsSet(REALM_KEY, b.value); render(); };
    if ((b = document.getElementById("mp-ai"))) b.onchange = function (e) { lsSet(AI_KEY, e.target.checked ? "1" : "0"); };
    panel.querySelectorAll("[data-sort]").forEach(function (btn) {
      btn.onclick = function () {
        var k = btn.getAttribute("data-sort");
        if (state.sort.key === k) state.sort.dir = -state.sort.dir; else state.sort = { key: k, dir: k === "name" ? 1 : -1 };
        render();
      };
    });
  }

  var CSS = ".mp-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.mp-actions .btn{font-size:13px;padding:8px 16px;min-height:40px}" +
    ".mp-cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:8px}.mp-card{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;min-width:0}" +
    ".mp-k{font-size:12px;color:var(--muted)}.mp-v{font-size:20px;font-weight:700;margin:2px 0;overflow-wrap:anywhere}.mp-sub{font-size:12px;color:var(--muted)}" +
    ".mp-track{margin-top:12px}.mp-track h4{margin:0}.mp-pos{color:var(--pos)}.mp-neg{color:var(--neg)}.mp-err{color:var(--neg)}.mp-help p{margin:6px 0}.mp code{font-size:.92em}" +
    ".mp-realm,.mp-ai{display:flex;gap:6px;align-items:center;margin-top:8px;font-size:13px;flex-wrap:wrap}.mp-ai input{width:18px;height:18px}" +
    ".mp-table td.mp-name{overflow-wrap:anywhere}.mp-sort{all:unset;cursor:pointer;font:inherit;color:inherit}.mp-sort:focus-visible{outline:2px solid var(--ring)}" +
    ".mp-tag{font-size:11px;padding:1px 6px;border-radius:6px;border:1px solid var(--line);white-space:nowrap}.mp-craft{color:var(--gold)}.mp-sale{color:var(--good)}" +
    ".mp-table td,.mp-table th{white-space:nowrap}.mp-table td.mp-name{white-space:normal}" +
    "@media (max-width:600px){.mp-cards{grid-template-columns:1fr}.mp-v{font-size:18px}" +
    ".mp-table thead{display:none}.mp-table,.mp-table tbody,.mp-table tr,.mp-table td{display:block;width:100%}.mp-table tr{border-bottom:1px solid var(--line);padding:6px 0}" +
    ".mp-table td{border:0;padding:2px 4px;display:flex;justify-content:space-between;gap:10px;white-space:normal}.mp-table td.mp-name{font-weight:600;display:block}" +
    ".mp-table td[data-l]::before{content:attr(data-l);color:var(--muted);font-size:12px}}";

  function start() {
    var st = document.createElement("style");
    st.textContent = CSS;
    document.head.appendChild(st);
    loadStored();
    render();
    loadHandle().then(function (hnd) { if (hnd) { state.handle = hnd; render(); } });
  }
  start();

})(typeof window !== "undefined" ? window : globalThis);
