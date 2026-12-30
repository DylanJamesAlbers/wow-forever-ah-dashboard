/* Forever AH dashboard: "Community" tab, the "Community & what's coming" section.
   Reads data/sentiment.json (scripts/sentiment.py: once a day, recent Forever news feed items read by Gemini, with Google
   Search grounding only as a fallback; merged with curated
   catalysts from data/catalysts.json). Community and news signals only: NOT backtested, and never part of Tonight's
   plan or the proven-setup gate. Display / buying advice only: nothing here buys, posts or bids. */
(function (root) {
  "use strict";

  var CSS =
    "#community .cs-head{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:baseline;justify-content:space-between}" +
    "#community .cs-label{display:inline-block;border:1px solid var(--warning,#c98500);color:var(--warning,#e0a526);border-radius:999px;padding:2px 10px;font-size:12px;font-weight:600}" +
    "#community .cs-fresh{font-size:12px;color:var(--muted)}" +
    "#community .cs-banner{border-left:3px solid var(--warning,#c98500);padding:6px 10px;margin:8px 0;background:rgba(201,133,0,.08);border-radius:6px}" +
    "#community .cs-tl{list-style:none;margin:8px 0 0;padding:0;display:grid;gap:8px}" +
    "#community .cs-tl li{border:1px solid var(--line);border-radius:10px;padding:8px 10px;display:grid;grid-template-columns:120px 1fr;gap:4px 12px}" +
    "#community .cs-tl li.past{opacity:.6}" +
    "#community .cs-when{font-variant-numeric:tabular-nums;font-weight:600}" +
    "#community .cs-conf{font-size:11px;border-radius:999px;padding:1px 8px;border:1px solid var(--line);margin-left:6px;font-weight:500;white-space:nowrap}" +
    "#community .cs-conf.confirmed{border-color:#199e70;color:#3cc08f}#community .cs-conf.rumored{border-color:#c98500;color:#e0a526}" +
    "#community .cs-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px;margin-top:8px}" +
    "#community .cs-item{border:1px solid var(--line);border-radius:10px;padding:10px 12px;min-width:0}" +
    "#community .cs-item h4{margin:0 0 4px;font-size:15px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;justify-content:space-between}" +
    "#community .cs-badge{font-size:11px;border-radius:999px;padding:1px 8px;border:1px solid var(--line);font-weight:600}" +
    "#community .cs-badge.high{border-color:#199e70;color:#3cc08f}#community .cs-badge.medium{border-color:#c98500;color:#e0a526}#community .cs-badge.low{color:var(--muted)}" +
    "#community .cs-kv{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:6px 0}" +
    "#community .cs-kv div{background:rgba(255,255,255,.03);border-radius:6px;padding:4px 6px;min-width:0}" +
    "#community .cs-kv span{display:block;font-size:11px;color:var(--muted)}#community .cs-kv b{font-variant-numeric:tabular-nums;font-size:13px}" +
    "#community .cs-src{font-size:12px;display:flex;flex-wrap:wrap;gap:4px 10px;margin-top:4px}" +
    "#community .cs-src a{overflow-wrap:anywhere}" +
    "#community .cs-hist{font-size:12px;margin-top:4px;color:var(--muted)}" +
    "#community .cs-past{margin-top:8px}#community .cs-past summary{cursor:pointer;color:var(--muted)}" +
    "#community .up{color:#3cc08f}#community .down{color:#e66767}" +
    "#community .cs-dm{overflow-x:auto;margin-top:6px}#community .cs-dmt{border-collapse:collapse;font-size:12px;width:100%}#community .cs-dmt th,#community .cs-dmt td{border-bottom:1px solid var(--line);padding:3px 6px;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}#community .cs-dmt th:first-child,#community .cs-dmt td:first-child{text-align:left}" +
    "@media (max-width:520px){#community .cs-tl li{grid-template-columns:1fr}#community .cs-grid{grid-template-columns:1fr}#community .cs-kv{grid-template-columns:repeat(2,minmax(0,1fr))}}";

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }

  function gold(c) {
    if (typeof c !== "number" || !isFinite(c)) return "—";
    var g = c / 10000;
    if (g >= 100) return Math.round(g).toLocaleString("en-US") + "g";
    if (g >= 1) return g.toFixed(2) + "g";
    var s = c / 100;
    if (s >= 1) return s.toFixed(s >= 10 ? 1 : 2) + "s";
    return Math.round(c) + "c";
  }

  function pct(v, signed) {
    if (typeof v !== "number" || !isFinite(v)) return "—";
    return (signed && v > 0 ? "+" : "") + (Math.abs(v) >= 10 ? Math.round(v) : v.toFixed(1)) + "%";
  }

  function num(v) {
    if (typeof v !== "number" || !isFinite(v)) return "—";
    return v >= 100 ? Math.round(v).toLocaleString("en-US") : v >= 10 ? v.toFixed(0) : v.toFixed(1);
  }

  function safeUrl(u) {
    return typeof u === "string" && /^https:\/\//i.test(u) ? u : null;
  }

  function hostOf(u) {
    var m = /^https:\/\/([^\/?#]+)/i.exec(u || "");
    return m ? m[1].replace(/^www./, "") : "source";
  }

  function srcLinks(list) {
    var out = [];
    (list || []).forEach(function (s, i) {
      var u = safeUrl(s && s.url);
      if (!u) return;
      var t = (s.title && hostOf(u) !== "vertexaisearch.cloud.google.com") ? s.title : hostOf(u);
      if (hostOf(u) === "vertexaisearch.cloud.google.com") t = s.title ? s.title + " (Google Search link)" : "Google Search source";
      out.push('<a href="' + esc(u) + '" target="_blank" rel="noopener noreferrer nofollow">' + esc(t) + "</a>");
    });
    return out.length ? '<div class="cs-src"><span class="muted">Sources:</span>' + out.join("") + "</div>" : "";
  }

  function fmtDate(d) {
    if (!d) return "Date unknown";
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(d);
    if (!m) return esc(d);
    var dt = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    return dt.toLocaleDateString("en-US", {month: "short", day: "numeric", year: "numeric", timeZone: "UTC"});
  }

  function timeline(cats) {
    if (!cats || !cats.length) return '<p class="muted">No upcoming catalysts found yet.</p>';
    return '<ol class="cs-tl">' + cats.map(function (c) {
      var conf = c.date_confidence || "unknown";
      var items = (c.items || []).map(function (it) {
        return '<span class="' + (it.expected === "down" ? "down" : "up") + '">' + (it.expected === "down" ? "▼ " : "▲ ") + esc(it.name) + "</span>";
      }).join(", ");
      var hc = c.history_check;
      return '<li class="' + (c.past ? "past" : "") + '"><div class="cs-when">' + fmtDate(c.date) +
        '<span class="cs-conf ' + esc(conf) + '">' + esc(conf) + "</span>" + (c.past ? ' <span class="muted small">past</span>' : "") + "</div>" +
        "<div><b>" + esc(c.title) + "</b>" + (c.origin === "curated" ? ' <span class="muted small">· curated</span>' : ' <span class="muted small">· community news</span>') +
        (c.summary ? '<div class="small">' + esc(c.summary) + "</div>" : "") +
        (items ? '<div class="small">Items: ' + items + "</div>" : "") +
        (hc ? '<div class="cs-hist">History check: ' + esc(hc.analog || "") + (hc.result ? " — " + esc(hc.result) : "") +
          (typeof hc.moved_pct === "number" ? " (" + pct(hc.moved_pct, true) + ")" : "") + "</div>" : "") +
        srcLinks(c.sources) + "</div></li>";
    }).join("") + "</ol>";
  }

  function kv(label, value, cls) {
    return "<div><span>" + esc(label) + '</span><b class="' + (cls || "") + '">' + value + "</b></div>";
  }

  function buyCard(b) {
    var vs = b.vs_typical_pct;
    var room = b.room_pct;
    var hc = b.history_check;
    return '<article class="cs-item"><h4><span>' + esc(b.name) + '</span><span class="cs-badge ' + esc(b.confidence || "low") + '">' +
      esc(b.confidence || "low") + " confidence</span></h4>" +
      (b.why ? '<div class="small">' + esc(b.why) + "</div>" : "") +
      '<div class="small muted">' + (b.catalyst ? "Catalyst: " + esc(b.catalyst) : "Community sentiment") +
      (b.catalyst_date ? " · " + fmtDate(b.catalyst_date) + " (" + esc(b.date_confidence || "unknown") + ")" : "") +
      (b.conflict ? " · ⚠ some sources expect a drop" : "") + "</div>" +
      (b.note ? '<div class="cs-hist">Note: ' + esc(b.note) + "</div>" : "") +
      '<div class="cs-kv">' + kv("Now (lowest)", gold(b.now_c)) +
      kv("Typical", gold(b.typical_c)) +
      kv("Vs typical", pct(vs, true), typeof vs === "number" ? (vs < 0 ? "up" : vs > 10 ? "down" : "") : "") +
      kv("Room to typical", typeof room === "number" ? (room > 0 ? "+" + pct(room) : "none (above typical)") : "—") +
      (typeof b.room_net_pct === "number" ? kv(b.room_net_deposit ? "Room, net of cut + deposit" : "Room, net of 5% cut", b.room_net_pct > 0 ? "+" + pct(b.room_net_pct) : "none", b.room_net_pct > 0 ? "up" : "down") : "") +
      (typeof b.sold_strict === "number" ? kv("Sold / day (est.)", num(b.sold_strict)) :
        typeof b.sold_per_day === "number" ? kv("Sold / day (Forever AH count, likely overstated)", num(b.sold_per_day)) : kv("Typical basis", esc(b.typical_src || "—"))) +
      kv("7d change", pct(b.c7_pct, true)) + "</div>" +
      (hc ? '<div class="cs-hist">History check: ' + esc(hc.analog || "") + (hc.result ? " — " + esc(hc.result) : "") +
        (typeof hc.moved_pct === "number" ? " (" + pct(hc.moved_pct, true) + ")" : "") + "</div>" : "") +
      srcLinks(b.sources) + "</article>";
  }

  function darkmoon(dm) {
    if (!dm || !dm.rows || !dm.rows.length) return "";
    function row(r) {
      function np(v) {
        if (typeof v !== "number") return "<td>—</td>";
        return '<td class="' + (v > 0 ? "up" : "down") + '">' + pct(v, true) + "</td>";
      }
      return "<tr><td>" + esc(r.name) + "</td><td>" + gold(r.now_c) + "</td><td>" + gold(r.faire_low_c) + "</td>" +
        np(r.net_low_pct) + "<td>" + gold(r.faire_median_c) + "</td>" + np(r.net_median_pct) +
        "<td>" + (typeof r.sold_strict === "number" ? num(r.sold_strict) : "—") + "</td><td>" + num(r.faire_units) + "</td><td>" + num(r.listed_now) + "</td></tr>";
    }
    var cards = dm.rows.filter(function (r) { return r.kind === "card"; });
    var decks = dm.rows.filter(function (r) { return r.kind === "deck"; });
    var head = "<thead><tr><th>Item</th><th>Now (lowest)</th><th>Last faire low</th><th>Net vs low</th><th>Last faire median</th><th>Net vs median</th><th title='Units leaving the AH per day (Forever AH count, includes expiries) minus units listed; never below the average daily drop in listed units. Rough.'>Sold/day (est.)</th><th>Listed/day, faire week</th><th>Listed now</th></tr></thead>";
    return '<h3 class="card-h" style="margin-top:14px">' + esc(dm.title || "Darkmoon cards") + "</h3>" +
      '<p class="small muted">Each card\'s current lowest listing against its price during the December faire (Dec 7-13), after the 5% AH cut and one 24h deposit. History only.</p>' +
      '<div class="cs-dm"><table class="cs-dmt">' + head + "<tbody>" + cards.map(row).join("") + "</tbody></table></div>" +
      (decks.length ? '<details class="cs-past"><summary class="small">Decks (' + decks.length + ')</summary><div class="cs-dm"><table class="cs-dmt">' + head + "<tbody>" + decks.map(row).join("") + "</tbody></table></div></details>" : "") +
      '<ul class="small cs-hist">' + (dm.notes || []).map(function (n) { return "<li>" + esc(n) + "</li>"; }).join("") + "</ul>" +
      (dm.source ? '<p class="cs-hist">Price history: ' + esc(dm.source) + "</p>" : "");
  }

  function render(d) {
    if (!d || typeof d !== "object") return '<p class="muted">Community sentiment is not available yet.</p>';
    var status = d.status || "unavailable";
    var fresh = d.gemini_ok_at_ct ? "Community read updated " + esc(d.gemini_ok_at_ct) : "The daily community read has not produced a result yet";
    if (d.gemini_ok_at_ct && d.route_label) fresh += " · source: " + esc(d.route_label);
    if (d.generated_at_ct) fresh += " · prices from the scan built " + esc(d.generated_at_ct);
    var banner = "";
    if (status === "stale") banner = '<div class="cs-banner">⚠ Stale: showing the last good community read' +
      (typeof d.age_h === "number" ? " from " + Math.round(d.age_h) + "h ago" : "") + ". A newer search failed or is overdue.</div>";
    if (status === "unavailable") banner = '<div class="cs-banner">The daily community read has no result yet' +
      (d.curated && d.curated.present ? "; curated upcoming events are shown below." : ".") + "</div>";
    var buy = d.buy_ahead || [];
    var avoid = d.avoid || [];
    var hf = d.curated && d.curated.history_findings;
    var hfText = typeof hf === "string" ? hf : hf && typeof hf === "object" ? (hf.summary || hf.text || "") : "";
    return '<section class="card" aria-labelledby="cs-h"><div class="cs-head"><h2 id="cs-h" class="card-h" style="margin:0">Community &amp; what\'s coming</h2>' +
      '<span class="cs-label">' + esc(d.label || "Not backtested: community and news signals") + "</span></div>" +
      '<p class="cs-fresh">' + fresh + "</p>" + banner +
      '<p class="small muted">What the WoW: Forever community expects to rise, and upcoming raids, phase unlocks, patches and holidays that could raise demand. ' +
      "Kept separate from Tonight's plan: these ideas are not backtested. Check prices in game; every purchase is your own click.</p>" +
      (d.summary ? '<p class="small"><b>Community mood:</b> ' + esc(d.summary) + "</p>" : "") +
      (function () {
        var fi = (d.feed_items || []).filter(function (f) { return f && f.cited && safeUrl(f.url); });
        if (!fi.length) return "";
        return '<details class="cs-past" open><summary class="small">News items behind the community read (' + fi.length + ')</summary><ul class="small">' +
          fi.map(function (f) {
            return '<li><a href="' + esc(f.url) + '" target="_blank" rel="noopener noreferrer nofollow">' + esc(f.title || hostOf(f.url)) + "</a>" +
              ' <span class="muted">' + esc(f.feed || "") + (f.date ? " · " + fmtDate(f.date) : "") + "</span></li>";
          }).join("") + "</ul></details>";
      })() +
      '<h3 class="card-h">Upcoming catalysts</h3>' + timeline((d.catalysts || []).filter(function (c) { return !c.past; })) +
      (function () {
        var past = (d.catalysts || []).filter(function (c) { return c.past; });
        return past.length ? '<details class="cs-past"><summary class="small">Past events and what prices did (' + past.length + ')</summary>' + timeline(past) + "</details>" : "";
      })() +
      (hfText ? '<p class="cs-hist">What history showed: ' + esc(hfText) + "</p>" : "") +
      darkmoon(d.darkmoon) +
      '<h3 class="card-h" style="margin-top:14px">Buy ahead</h3>' +
      (buy.length ? '<div class="cs-grid">' + buy.map(buyCard).join("") + "</div>" :
        '<p class="muted">No sourced buy-ahead ideas right now.</p>') +
      (avoid.length ? '<h3 class="card-h" style="margin-top:14px">Community expects lower (don\'t stock up)</h3><ul class="small">' +
        avoid.map(function (a) {
          var hc = a.history_check;
          return "<li><b>" + esc(a.name) + "</b>" + (a.why ? " — " + esc(a.why) : "") +
            (typeof a.now_c === "number" ? ' <span class="muted">now ' + gold(a.now_c) + "</span>" : "") +
            (a.catalyst ? ' <span class="muted">(' + esc(a.catalyst) + (a.catalyst_date ? ", " + fmtDate(a.catalyst_date) : "") + ")</span>" : "") +
            (a.note ? '<div class="cs-hist">Note: ' + esc(a.note) + "</div>" : "") +
            (hc && hc.result ? '<div class="cs-hist">History check: ' + esc(hc.result) + "</div>" : "") + "</li>";
        }).join("") + "</ul>" : "") +
      "</section>";
  }

  function mount() {
    var el = document.getElementById("sentiment-root");
    if (!el) return;
    var st = document.createElement("style");
    st.textContent = CSS;
    document.head.appendChild(st);
    var src = el.getAttribute("data-json") || "data/sentiment.json";
    fetch(src, {cache: "no-cache"}).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (d) {
      root.__fahdSentiment = d;
      el.innerHTML = render(d);
    }).catch(function () {
      el.innerHTML = '<section class="card"><h2 class="card-h">Community &amp; what\'s coming</h2>' +
        '<p class="muted">Community sentiment could not be loaded (offline, or not generated yet).</p></section>';
    });
  }

  root.__fahdSentimentRender = render;
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
    else mount();
  }
  if (typeof module !== "undefined" && module.exports) module.exports = {render: render, gold: gold};
})(typeof window !== "undefined" ? window : globalThis);
