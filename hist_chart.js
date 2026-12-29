/* Full-history chart for the item drawer of the WoW: Forever AH dashboard (index.html).
 *
 * Loaded by the page only when the item drawer or Ask AI is first opened (see loadLong() in the page JS in
 * scripts/build_dashboard.py), together with two data files written by the pipeline:
 *   - data/fah_history.json.gz: Forever AH daily prices since launch (columnar, copper; scripts/fah_history.py)
 *   - data/fah_trends.json:     long-run trend stats per item (scripts/fah_trends.py)
 * It draws the Forever AH daily lowest and median since launch with the Battle.net daily points and our per-scan
 * points overlaid, a 7d / 14d / 30d / All range toggle, the trend stats and a data table. Plain, unminified JS;
 * no network access except those two same-origin files. Advice only: nothing here buys or posts.
 *
 * The pure helpers are exported (window.__fahdLong, or module.exports under node) for the tests.
 */
(function (root) {
  "use strict";

  var DAY = 86400000;
  var RANGES = [["7", "7d"], ["14", "14d"], ["30", "30d"], ["all", "All"]];
  var FIELDS = ["lo", "med", "p10", "q", "n"];
  var state = {h: null, t: null, range: "all"};

  /* ------------------------------------------------------------------ formatting */

  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }
  function isNum(v) { return typeof v === "number" && isFinite(v); }
  function gold(c) {
    // copper -> "12g 34s" / "5s 07c" / "9c" (the page's own format)
    if (!isNum(c)) return "—";
    c = Math.round(c);
    var sign = c < 0 ? "-" : "";
    c = Math.abs(c);
    var g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), cp = c % 100;
    if (g) return sign + g.toLocaleString("en-US") + "g " + (s < 10 ? "0" : "") + s + "s";
    if (s) return sign + (cp ? s + "s " + (cp < 10 ? "0" : "") + cp + "c" : s + "s");
    return sign + cp + "c";
  }
  function goldTick(v) {
    var a = Math.abs(v);
    if (a >= 10000) return (v / 10000).toFixed(a >= 100000 ? 0 : 1) + "g";
    if (a >= 100) return Math.round(v / 100) + "s";
    return Math.round(v) + "c";
  }
  function pct(v) { return isNum(v) ? (v > 0 ? "+" : "") + v.toFixed(1) + "%" : "—"; }
  function intl(v) { return isNum(v) ? Math.round(v).toLocaleString("en-US") : "—"; }
  function dayT(d) { return Date.parse(d + "T12:00:00Z"); }
  function dayStr(t) { return new Date(t).toISOString().slice(0, 10); }
  function fmtD(t) { return new Date(t).toLocaleDateString("en-US", {month: "short", day: "numeric", timeZone: "UTC"}); }

  /* ------------------------------------------------------------------ data files */

  function gunzipJSON(buf) {
    // GitHub Pages serves the .gz as-is (no Content-Encoding): inflate it here. If some server already decoded
    // it (no gzip magic bytes), parse the text directly.
    var b = new Uint8Array(buf);
    if (b[0] === 0x1f && b[1] === 0x8b) {
      if (typeof DecompressionStream !== "function") return Promise.reject(new Error("this browser cannot read gzip files"));
      return new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"))).text().then(JSON.parse);
    }
    return Promise.resolve(JSON.parse(new TextDecoder().decode(b)));
  }

  function getFile(url, gz) {
    return root.fetch(url, {cache: "force-cache"}).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status + " for " + url.split("?")[0]);
      return gz ? r.arrayBuffer().then(gunzipJSON) : r.json();
    });
  }

  function load(src) {
    // src: {h: history url, t: trends url}; resolves once both are in (a missing trends file only loses the stats)
    if (state.h) return Promise.resolve(state);
    return Promise.all([getFile(src.h, true), src.t ? getFile(src.t, false).catch(function () { return null; }) : null])
      .then(function (r) { setData(r[0], r[1]); return state; });
  }

  function setData(h, t) {
    state.h = h && h.items ? h : {start: "2026-11-13", items: {}};
    state.t = t && t.items ? t : {items: {}};
  }

  function series(id) {
    // [{d, t, lo, med, p10, q, n}] oldest first, days without a point left out
    var h = state.h, e = h && h.items ? h.items[String(id)] : null;
    if (!e || !isNum(e.d0)) return [];
    var t0 = dayT(h.start) + e.d0 * DAY, out = [];
    for (var i = 0; i < (e.lo || []).length; i++) {
      var p = {t: t0 + i * DAY}, any = false;
      FIELDS.forEach(function (f) { var v = (e[f] || [])[i]; p[f] = isNum(v) ? v : null; if (p[f] !== null) any = true; });
      if (!any) continue;
      p.d = dayStr(p.t);
      out.push(p);
    }
    return out;
  }

  function trend(id) { return state.t && state.t.items ? state.t.items[String(id)] || null : null; }
  function has(id) { return series(id).length > 0; }

  /* ------------------------------------------------------------------ chart */

  function colors() {
    var P = root && root.__fahd && root.__fahd.P;
    var c = (P && P.colors) || ["#3987e5", "#d95926", "#199e70", "#c98500"];
    // same hues as the 8-day chart: Battle.net median blue, Forever AH orange, Battle.net min green, scans amber
    return {med: c[0], fah: c[1], min: c[2], run: c[3]};
  }

  function inRange(list, from) { return list.filter(function (p) { return p.t >= from; }); }

  function view(id, s, range) {
    // the series shown for one range: {fl, fm, bm, bn, run, from, to}
    var f = series(id), bs = s || {med: [], min: [], run: []};
    var fl = [], fm = [];
    f.forEach(function (p) {
      var lo = isNum(p.lo) ? p.lo : null, md = isNum(p.med) ? p.med : null;
      if (lo !== null && lo > 0) fl.push({t: p.t, v: lo, d: p.d, p: p});
      if (md !== null && md > 0) fm.push({t: p.t, v: md, d: p.d, p: p});
    });
    var all = fl.concat(fm, bs.med || [], bs.min || [], bs.run || []);
    var last = all.length ? Math.max.apply(null, all.map(function (p) { return p.t; })) : 0;
    var from = range === "all" ? -Infinity : dayT(dayStr(last)) - (Number(range) - 1) * DAY - DAY / 2;
    return {fl: inRange(fl, from), fm: inRange(fm, from), bm: inRange(bs.med || [], from), bn: inRange(bs.min || [], from),
            run: inRange(bs.run || [], from), last: last, from: from, full: f};
  }

  function stat(label, main, detail, tip) {
    // short key, the main value first (big), secondary detail muted
    return "<div><dt>" + esc(label) + '</dt><dd' + (tip ? ' title="' + esc(tip) + '"' : "") + '><span class="st-v">' + main + "</span>" +
      (detail ? '<span class="st-d">' + detail + "</span>" : "") + "</dd></div>";
  }

  function statsHTML(t) {
    if (!t) return '<p class="muted small">Long-run trend stats: not computed for this item yet.</p>';
    var rows = [], thin = t.thin ? ' <span class="badge warning">thin: ' + esc(t.days) + " days (&lt; 14)</span>" : "";
    rows.push(stat("Since launch", esc(t.days) + " days" + thin, "Forever AH data " + esc(t.first) + " → " + esc(t.last)));
    rows.push(stat("Change 30d", pct(t.c30), "7d " + pct(t.c7) + " · 14d " + pct(t.c14) + " · all " + pct(t.call) +
      (isNum(t.s30) ? " · slope " + pct(t.s30) + "/day (R² " + t.r2.toFixed(2) + ")" : "")));
    rows.push(stat("Now", gold(t.now), "p" + (isNum(t.pctl) ? t.pctl.toFixed(0) : "—") + " of its daily prices · min " + gold(t.min) + " · median " +
      gold(t.med) + " · max " + gold(t.max), "Now vs min " + pct(t.vs_min) + " · vs median " + pct(t.vs_med) + " · vs max " + pct(t.vs_max)));
    rows.push(stat("Volatility", isNum(t.vol) ? t.vol.toFixed(1) + "%/day" : "—",
      "robust" + (t.band ? " · 30d normal band " + gold(t.band[0]) + " – " + gold(t.band[1]) : "")));
    rows.push(stat("Weekday (UTC)", t.wd ? "cheapest <b>" + esc(t.wd.cheap) + "</b>, dearest <b>" + esc(t.wd.dear) + "</b>" : '<span class="muted">' + esc(t.wd_note || "no reliable pattern") + "</span>",
      t.wd ? "spread " + pct(t.wd.spread).replace("+", "") + " · " + esc(t.wd.weeks) + " weeks" : ""));
    rows.push(stat("Supply 7d", "qty " + pct(t.q7), "listings " + pct(t.n7) + " · vs prior 21d"));
    var ev = [];
    if (t.crash) ev.push("crash " + pct(t.crash.pct) + " on " + esc(t.crash.d) + (t.crash.rec ? " (recovered)" : " (not recovered)"));
    if (t.shift) ev.push("regime shift " + pct(t.shift.pct) + " on " + esc(t.shift.d) + " (" + gold(t.shift.before) + " → " + gold(t.shift.after) + ")");
    rows.push(stat("Shocks", ev.length ? ev.length + (ev.length > 1 ? " events" : " event") : '<span class="muted">none detected</span>', ev.length ? ev.join(" · ") : "crash / regime shift"));
    var v = t.flag === "structural_downtrend" ? '<span class="badge critical">✕ Structural downtrend — not a dip</span>'
      : t.flag === "downtrend" ? '<span class="badge warning">⚠ Long-run downtrend</span>'
      : t.cheap ? '<span class="badge good">✓ Cheap vs since-launch range</span>' : '<span class="muted">' + esc(t.trend || "") + "</span>";
    rows.push(stat("Long-run verdict", v));
    return '<dl class="ev-grid dr-grid st-grid">' + rows.join("") + "</dl>";
  }

  function chart(id, s, r, width, extraRefs, range) {
    // -> {html, pts, x, W, tip(t), table} (the page wires hover / keyboard the same way as its 8-day chart)
    range = range || state.range;
    var C = colors(), v = view(id, s, range);
    var all = v.fl.concat(v.fm, v.bm, v.bn, v.run);
    var toggle = '<div class="seg-toggle fh-rng" role="radiogroup" aria-label="Chart range">' + RANGES.map(function (x) {
      var on = x[0] === range;
      return '<button type="button" role="radio" data-fhr="' + x[0] + '" aria-checked="' + on + '"' + (on ? ' class="active"' : ' tabindex="-1"') + ">" + x[1] + "</button>";
    }).join("") + "</div>";
    var foot = statsHTML(trend(id));
    if (all.length < 2) {
      return {html: toggle + '<p class="ev-na">Price history: insufficient data in this range (n=' + all.length + " observations)</p>" + foot,
              pts: [], x: function () { return 0; }, W: 0, tip: function () { return ""; }, table: tableHTML(v)};
    }
    var tg = (r && r.targets) || {}, refs = [];
    if (isNum(tg.buy)) refs.push({v: tg.buy, l: "buy ≤ " + gold(tg.buy)});
    if (isNum(tg.sell)) refs.push({v: tg.sell, l: "sell " + gold(tg.sell)});
    (extraRefs || []).forEach(function (x) { if (isNum(x.v)) refs.push(x); });
    var vals = all.map(function (p) { return p.v; }).concat(refs.map(function (x) { return x.v; }));
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    if (hi === lo) { hi += 1; lo = Math.max(0, lo - 1); }
    var pad = (hi - lo) * 0.08;
    lo = Math.max(0, lo - pad); hi += pad;
    var ts = all.map(function (p) { return p.t; });
    var t0 = Math.min.apply(null, ts), t1 = Math.max.apply(null, ts);
    if (t1 === t0) { t0 -= DAY / 2; t1 += DAY / 2; }
    var W = Math.round(Math.max(300, Math.min(720, width || 640))), H = W < 480 ? 220 : 250, L = 52, R = W < 480 ? 74 : 92, T = 12, B = 26;
    var x = function (t) { return L + (t - t0) / (t1 - t0) * (W - L - R); };
    var y = function (val) { return T + (1 - (val - lo) / (hi - lo)) * (H - T - B); };
    var g = "", i;
    for (i = 0; i <= 3; i++) {
      var tv = lo + (hi - lo) * i / 3, yy = y(tv).toFixed(1);
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + yy + '" y2="' + yy + '" class="dr-grid-l"/><text x="' + (L - 6) + '" y="' + yy + '" class="dr-ax" text-anchor="end" dy="3">' + esc(goldTick(tv)) + "</text>";
    }
    refs.forEach(function (rf) {
      var yy = y(rf.v).toFixed(1);
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + yy + '" y2="' + yy + '" class="dr-ref"/><text x="' + (W - R + 4) + '" y="' + yy + '" dy="3" class="dr-ax">' + esc(rf.l) + "</text>";
    });
    var ends = [];
    function path(pts) {
      // a gap in the daily series (a day without a point) breaks the line instead of bridging it
      var d = "";
      pts.forEach(function (p, k) { d += (k && p.t - pts[k - 1].t <= DAY * 1.5 ? "L" : "M") + x(p.t).toFixed(1) + " " + y(p.v).toFixed(1); });
      return d;
    }
    function line(pts, color, dash, label) {
      if (!pts.length) return "";
      var last = pts[pts.length - 1];
      ends.push({y: y(last.v), l: label});
      return (pts.length > 1 ? '<path d="' + path(pts) + '" fill="none" stroke="' + color + '" stroke-width="2"' + (dash ? ' stroke-dasharray="5 4"' : "") + ' stroke-linejoin="round" stroke-linecap="round"/>' : "") +
        '<circle cx="' + x(last.t).toFixed(1) + '" cy="' + y(last.v).toFixed(1) + '" r="4" fill="' + color + '" stroke="#1a1a19" stroke-width="2"/>';
    }
    function dots(pts, color, rad) {
      return pts.map(function (p) { return '<circle cx="' + x(p.t).toFixed(1) + '" cy="' + y(p.v).toFixed(1) + '" r="' + rad + '" fill="' + color + '" stroke="#1a1a19" stroke-width="2"/>'; }).join("");
    }
    g += line(v.fm, C.fah, false, "FAH median");
    g += line(v.fl, C.fah, true, "FAH lowest");
    g += dots(v.bm, C.med, 4) + dots(v.bn, C.min, 4) + dots(v.run, C.run, 3);
    ends.sort(function (a, b) { return a.y - b.y; });
    for (i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 12) ends[i].y = ends[i - 1].y + 12;
    if (!refs.length) ends.forEach(function (e) { g += '<text x="' + (W - R + 8) + '" y="' + e.y.toFixed(1) + '" dy="3" class="dr-lbl">' + esc(e.l) + "</text>"; });
    g += '<text x="' + L + '" y="' + (H - 6) + '" class="dr-ax">' + esc(fmtD(t0)) + '</text><text x="' + (W - R) + '" y="' + (H - 6) + '" class="dr-ax" text-anchor="end">' + esc(fmtD(t1)) + "</text>";
    if (t1 - t0 > DAY * 6) g += '<text x="' + ((L + W - R) / 2).toFixed(1) + '" y="' + (H - 6) + '" class="dr-ax" text-anchor="middle">' + esc(fmtD((t0 + t1) / 2)) + "</text>";
    g += '<line class="dr-cross" x1="0" x2="0" y1="' + T + '" y2="' + (H - B) + '" visibility="hidden"/>';
    g += '<rect class="dr-hit" x="' + L + '" y="' + T + '" width="' + (W - L - R) + '" height="' + (H - T - B) + '" fill="transparent"/>';
    var legend = [[v.fm, C.fah, "", "Forever AH daily median"], [v.fl, C.fah, "dash", "Forever AH daily lowest"],
      [v.bm, C.med, "dot", "Battle.net daily median"], [v.bn, C.min, "dot", "Battle.net daily min buyout"], [v.run, C.run, "dot", "Per-scan min buyout (our scans)"]]
      .filter(function (l) { return l[0].length; })
      .map(function (l) { return '<span class="dr-leg"><i class="sw ' + l[2] + '" style="--c:' + l[1] + '"></i>' + esc(l[3]) + " (n=" + l[0].length + ")</span>"; }).join("");
    var uniq = {}, pts = [];
    all.slice().sort(function (a, b) { return a.t - b.t; }).forEach(function (p) { if (!uniq[p.t]) { uniq[p.t] = 1; pts.push({t: p.t, px: x(p.t)}); } });
    var lbl = "Full price history chart (" + (range === "all" ? "all days since launch" : "last " + range + " days") + "), " + all.length + " observations from " + fmtD(t0) + " to " + fmtD(t1) +
      ", prices per unit in gold. Left and Right arrow keys step through them; the data table below lists every value.";
    var html = toggle + '<div class="dr-chart" tabindex="0" role="group" aria-label="' + esc(lbl) + '"><svg viewBox="0 0 ' + W + " " + H + '" aria-hidden="true">' + g +
      '</svg><div class="dr-tip" hidden></div><p class="sr" aria-live="polite"></p></div><div class="dr-legend">' + legend +
      '</div><p class="muted small">Prices per unit in gold (g/s/c) · Forever AH daily points are UTC days (lowest = daily min unit buyout) · Battle.net and per-scan points are our own scans.</p>' + foot;
    return {html: html, pts: pts, x: x, W: W, tip: function (t) { return tipHTML(v, t, C); }, table: tableHTML(v)};
  }

  function tipHTML(v, t, C) {
    var near = function (list, tol) { for (var k = 0; k < list.length; k++) if (Math.abs(list[k].t - t) < tol) return list[k]; return null; };
    var rows = [], fp = near(v.fm, DAY / 2) || near(v.fl, DAY / 2);
    var add = function (p, c, l) { if (p) rows.push("<div><i class='sw' style='--c:" + c + "'></i>" + esc(l) + " <b>" + esc(gold(p.v)) + "</b></div>"); };
    add(near(v.fl, DAY / 2), C.fah, "FAH lowest");
    add(near(v.fm, DAY / 2), C.fah, "FAH median");
    if (fp && fp.p && (isNum(fp.p.q) || isNum(fp.p.n))) rows.push("<div class='muted'>" + esc(intl(fp.p.q)) + " qty · " + esc(intl(fp.p.n)) + " listings</div>");
    add(near(v.bm, DAY / 2), C.med, "Bnet daily median");
    add(near(v.bn, DAY / 2), C.min, "Bnet daily min");
    add(near(v.run, 60000), C.run, "Scan min");
    var any = near(v.run, 60000);
    return "<div class='muted'>" + esc(any && Math.abs(any.t - t) < 60000 ? any.d : dayStr(t)) + "</div>" + rows.join("");
  }

  function tableHTML(v) {
    var by = {};
    function put(list, k) { list.forEach(function (p) { (by[p.d] = by[p.d] || {})[k] = p.v; }); }
    v.full.filter(function (p) { return p.t >= v.from; }).forEach(function (p) { by[p.d] = {lo: p.lo, med: p.med, p10: p.p10, q: p.q, n: p.n}; });
    put(v.bm, "bm"); put(v.bn, "bn");
    var dates = Object.keys(by).sort().reverse();
    var h = '<table class="data"><thead><tr><th>Date (UTC)</th><th class="num">FAH lowest</th><th class="num">FAH median</th><th class="num">FAH p10</th>' +
      '<th class="num">Qty</th><th class="num">Listings</th><th class="num">Bnet median</th><th class="num">Bnet min</th></tr></thead><tbody>';
    dates.forEach(function (d) {
      var o = by[d];
      h += "<tr><td>" + esc(d) + '</td><td class="num">' + gold(o.lo) + '</td><td class="num">' + gold(o.med) + '</td><td class="num">' + gold(o.p10) +
        '</td><td class="num">' + intl(o.q) + '</td><td class="num">' + intl(o.n) + '</td><td class="num">' + gold(o.bm) + '</td><td class="num">' + gold(o.bn) + "</td></tr>";
    });
    v.run.slice().reverse().forEach(function (p) { h += "<tr><td>Scan " + esc(p.d) + '</td><td class="num" colspan="6">—</td><td class="num">' + gold(p.v) + "</td></tr>"; });
    return h + "</tbody></table>";
  }

  /* ------------------------------------------------------------------ range toggle (event delegation) */

  function onRange(e) {
    var b = e.target && e.target.closest ? e.target.closest("[data-fhr]") : null;
    var f = root.__fahd;
    if (!b || !f || typeof f.rd !== "function") return;
    var bar = b.parentNode, keys = RANGES.map(function (x) { return x[0]; }), next = b.getAttribute("data-fhr");
    if (e.type === "keydown") {
      var k = e.key, i = keys.indexOf(state.range);
      if (k !== "ArrowRight" && k !== "ArrowLeft") return;
      e.preventDefault();
      next = keys[(i + (k === "ArrowRight" ? 1 : keys.length - 1)) % keys.length];
    }
    if (!bar || keys.indexOf(next) < 0) return;
    state.range = next;
    var cur = f.cur();
    if (!cur) return;
    f.rd(cur.id, cur.name);
    var nb = root.document.querySelector('.fh-rng [data-fhr="' + next + '"]');
    if (nb) nb.focus();
  }
  if (root && root.document && root.document.addEventListener) {
    root.document.addEventListener("click", onRange);
    root.document.addEventListener("keydown", onRange);
  }

  var api = {
    load: load, setData: setData, series: series, trend: trend, has: has, chart: chart, view: view, statsHTML: statsHTML,
    gunzipJSON: gunzipJSON, gold: gold, state: state, RANGES: RANGES
  };
  if (typeof module === "object" && module && module.exports) module.exports = api;
  if (root) root.__fahdLong = api;
})(typeof window !== "undefined" ? window : null);
