#!/usr/bin/env python3
"""Render index.html from data/latest.json + data/gemini_analysis.json.

The gold-making sections (hero, KPIs, plays, capital plan, pattern calls,
flips) are rendered server-side so they show even without JavaScript.
Charts and the interactive tables are drawn client-side from a JSON payload
embedded in the page. Stdlib only.
"""

from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LATEST_PATH = ROOT / "data" / "latest.json"
ANALYSIS_PATH = ROOT / "data" / "gemini_analysis.json"
OUT_PATH = ROOT / "index.html"

CHART_JS = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"
TITLE = "WoW: Forever Gold Dashboard · US PvE Alliance (us-111)"

# Categorical slots (dark-mode steps, validated as a set against #1a1a19).
SERIES = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300"]

CD_CHART = [("mooncloth", "Mooncloth"), ("arcanite_bar", "Arcanite Bar"), ("legionite_bar", "Legionite Bar")]
CD_MARGIN_KEYS = [("mooncloth", "Mooncloth CD"), ("arcanite", "Arcanite CD"), ("legionite", "Legionite CD")]
TREND_CHART = [
    "black_lotus",
    "dreamfoil",
    "mountain_silversage",
    "flask_supreme_power",
    "flask_natural_swiftness",
    "flask_natural_precision",
]

CATEGORY_ICON = {"cooldown": "⏱", "craft": "⚗", "flip": "⇄", "timing": "◷", "farm": "⛏"}
PATTERN_META = {
    "dip_rebound": ("↗", "Dip → Rebound", "good"),
    "steady_floor": ("▬", "Steady Floor", "neutral"),
    "falling_knife": ("⚠", "Falling Knife", "critical"),
    "breakout": ("⇧", "Breakout", "info"),
    "range_bound": ("↔", "Range-Bound", "warning"),
}
SENTIMENT_META = {
    "bullish": ("▲", "good"),
    "neutral": ("●", "neutral"),
    "cautious": ("◆", "warning"),
    "bearish": ("▼", "critical"),
}
RISK_META = {"low": ("●", "good"), "medium": ("◆", "warning"), "high": ("▲", "critical")}


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def fmt_gold(copper, signed: bool = False) -> str:
    """Copper -> '38g 00s', '+12g 44s', '-45s', '24s 50c'."""
    if not isinstance(copper, (int, float)):
        return "—"
    c = int(round(copper))
    sign = "-" if c < 0 else ("+" if signed and c > 0 else "")
    c = abs(c)
    gold, silver, cop = c // 10000, (c % 10000) // 100, c % 100
    if gold:
        body = f"{gold:,}g {silver:02d}s"
    elif silver:
        body = f"{silver}s" if not cop else f"{silver}s {cop:02d}c"
    else:
        body = f"{cop}c"
    return sign + body


def tone(copper) -> str:
    if not isinstance(copper, (int, float)) or copper == 0:
        return ""
    return "pos" if copper > 0 else "neg"


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[build] WARN cannot read {path.name}: {e}", file=sys.stderr)
        return default


def parse_gold(s) -> float | None:
    m = re.search(r"([\d,]+(?:\.\d+)?)\s*g", str(s or ""))
    if not m:
        m = re.search(r"([\d,]+(?:\.\d+)?)", str(s or ""))
    try:
        return float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def sparkline(values: list, color: str = "#e2b552") -> str:
    vals = [v for v in values if isinstance(v, (int, float))]
    if len(vals) < 2:
        return ""
    w, h, pad = 132, 34, 3
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    pts = [
        (pad + i * (w - 2 * pad) / (len(vals) - 1), pad + (h - 2 * pad) * (1 - (v - lo) / span))
        for i, v in enumerate(vals)
    ]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    lx, ly = pts[-1]
    return (
        f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
        f'<polyline points="{poly}" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3" fill="{color}" stroke="#1a1a19" stroke-width="2"/></svg>'
    )


# --------------------------------------------------------------------------- sections


def render_header(d: dict, a: dict) -> str:
    status = (a.get("status") or "fallback").lower()
    label = {"live": "Live", "cached": "Cached", "fallback": "Fallback"}.get(status, status.title())
    cls = {"live": "good", "cached": "warning", "fallback": "serious"}.get(status, "neutral")
    engine = a.get("engine") or "—"
    brief_time = a.get("generated_at_ct") or "—"
    stale = d.get("stale_sections") or []
    stale_html = (
        f'<p class="stale">⚠ Some endpoints were unavailable this run; reused previous data for: {esc(", ".join(stale))}</p>'
        if stale
        else ""
    )
    return f"""
<header class="top">
  <div class="brand">
    <div class="coin" aria-hidden="true">g</div>
    <div>
      <h1>WoW: Forever Gold Dashboard <span class="realm">· US PvE Alliance (us-111)</span></h1>
      <p class="tag">Actionable AH plays for Alchemy 300 / Tailoring 240 · every profit shown after the 5% AH cut</p>
    </div>
  </div>
  <dl class="meta">
    <div><dt>Last Updated</dt><dd>{esc(d.get("generated_at_ct") or "—")}</dd></div>
    <div><dt>AH Snapshot</dt><dd>{esc(d.get("as_of_ct") or d.get("as_of") or "—")}</dd></div>
    <div><dt>Gemini Brief</dt><dd><span class="badge {cls}" title="Brief generated {esc(brief_time)}">● {esc(label)}</span> <span class="engine">{esc(engine)}</span></dd></div>
  </dl>
  {stale_html}
</header>"""


def render_hero(a: dict) -> str:
    mv = a.get("market_verdict") or {}
    sentiment = (mv.get("sentiment") or "neutral").lower()
    icon, cls = SENTIMENT_META.get(sentiment, SENTIMENT_META["neutral"])
    cached = f'<p class="cached-note">{esc(a.get("cached_note"))} (brief from {esc(a.get("generated_at_ct"))})</p>' if a.get("cached_note") else ""
    return f"""
<section class="hero" aria-labelledby="hero-h">
  <div class="hero-play">
    <p class="eyebrow">★ Highest-ROI play right now</p>
    <p class="hero-top" id="hero-h">{esc(mv.get("top_play_now") or "No play available — check back after the next snapshot.")}</p>
  </div>
  <div class="hero-verdict">
    <div class="verdict-head"><span class="badge {cls}">{icon} {esc(sentiment.title())}</span><h2>{esc(mv.get("headline") or "Market verdict")}</h2></div>
    <p>{esc(mv.get("summary") or "")}</p>
    {cached}
  </div>
</section>"""


def render_kpis(d: dict) -> str:
    cds = d.get("cooldown_margins") or {}
    tiles = []
    for key, label in CD_MARGIN_KEYS:
        cd = cds.get(key) or {}
        series = [s.get("net") for s in cd.get("series", [])]
        net = cd.get("current_net")
        if net is None and series:
            net = series[-1]
        nums = [s for s in series if isinstance(s, (int, float))]
        avg = sum(nums) / len(nums) if nums else None
        delta = ""
        if isinstance(net, (int, float)) and avg:
            diff = net - avg
            arrow = "▲" if diff > 0 else "▼" if diff < 0 else "●"
            delta = f'<span class="delta {tone(diff)}">{arrow} {fmt_gold(diff, True)} vs 7d avg</span>'
        tiles.append(
            f"""<div class="kpi">
  <p class="kpi-label">{esc(label)} Net Profit</p>
  <p class="kpi-value {tone(net)}">{fmt_gold(net, True)}</p>
  {sparkline(series)}
  <p class="kpi-sub">{delta}<span class="formula">{esc(cd.get("formula") or "")}</span></p>
</div>"""
        )
    alch = (d.get("crafting") or {}).get("alchemy") or []
    flasks = [r for r in alch if "flask" in (r.get("recipe_name") or "").lower()]
    best = max(flasks, key=lambda r: r.get("profit") or float("-inf"), default=None)
    if best:
        tiles.append(
            f"""<div class="kpi">
  <p class="kpi-label">Top Flask Net Profit</p>
  <p class="kpi-value {tone(best.get("profit"))}">{fmt_gold(best.get("profit"), True)}</p>
  <p class="kpi-item">{esc(best.get("recipe_name"))}</p>
  <p class="kpi-sub"><span>Sells {fmt_gold(best.get("unit_value"))} · mats {fmt_gold(best.get("cost"))} · ~{(best.get("sold_per_day") or 0):.0f}/day</span></p>
</div>"""
        )
    else:
        tiles.append('<div class="kpi"><p class="kpi-label">Top Flask Net Profit</p><p class="kpi-value">—</p></div>')
    return f'<section class="kpis" aria-label="Key profit numbers">{"".join(tiles)}</section>'


def render_actions(a: dict) -> str:
    cards = []
    for i, x in enumerate(a.get("top_actions") or [], 1):
        cat = (x.get("category") or "craft").lower()
        cards.append(
            f"""<article class="action cat-{esc(cat)}">
  <div class="action-top"><span class="rank">#{i}</span><span class="cat">{CATEGORY_ICON.get(cat, "•")} {esc(cat.title())}</span></div>
  <h3>{esc(x.get("title"))}</h3>
  <p class="profit-label">Expected net profit (after 5% cut)</p>
  <p class="profit">{esc(x.get("expected_profit"))}</p>
  <dl class="facts">
    <div><dt>Buy target</dt><dd>{esc(x.get("buy_target"))}</dd></div>
    <div><dt>Sell target</dt><dd>{esc(x.get("sell_target"))}</dd></div>
    <div><dt>Batch size</dt><dd>{esc(x.get("batch_size"))}</dd></div>
    <div><dt>Posting window</dt><dd>{esc(x.get("posting_window"))}</dd></div>
  </dl>
  <p class="roi">💡 {esc(x.get("roi_note"))}</p>
</article>"""
        )
    body = "".join(cards) or '<p class="empty">No plays in the current brief.</p>'
    return f"""
<section id="plays" aria-labelledby="plays-h">
  <div class="sec-head"><h2 id="plays-h">Highest-ROI Gold Plays Right Now</h2><p>Exact buy/sell targets, batch sizes and posting windows. NA reset: Tue 9:00 AM CT · peak sales 7 PM – 1 AM CT.</p></div>
  <div class="actions">{body}</div>
</section>"""


def render_capital(a: dict) -> str:
    cp = a.get("capital_plan") or {}
    start_s = cp.get("starting_capital") or "250g"
    start = parse_gold(start_s) or 250.0
    allocs = cp.get("allocations") or []
    reserve = parse_gold(cp.get("reserve_gold"))

    segs, cards = [], []
    for i, al in enumerate(allocs):
        amt = parse_gold(al.get("amount_gold")) or 0
        color = SERIES[i % len(SERIES)]
        width = max(0.0, min(100.0, amt / start * 100)) if start else 0
        if width:
            segs.append(f'<span class="seg" style="flex:{amt:.2f};background:{color}" title="{esc(al.get("bucket"))}: {esc(al.get("amount_gold"))}"></span>')
        risk = (al.get("risk") or "medium").lower()
        ricon, rcls = RISK_META.get(risk, RISK_META["medium"])
        cards.append(
            f"""<div class="alloc">
  <div class="alloc-head"><span class="swatch" style="background:{color}"></span><h3>{esc(al.get("bucket"))}</h3><span class="alloc-amt">{esc(al.get("amount_gold"))}</span></div>
  <div class="bar"><span style="width:{width:.1f}%;background:{color}"></span></div>
  <p class="alloc-play">{esc(al.get("play"))}</p>
  <p class="alloc-foot"><span>Expected: <b>{esc(al.get("expected_return"))}</b></span><span class="badge {rcls}">{ricon} {esc(risk.title())} risk</span></p>
</div>"""
        )
    if reserve:
        segs.append(f'<span class="seg reserve" style="flex:{reserve:.2f}" title="Reserve: {esc(cp.get("reserve_gold"))}"></span>')
    stack = f'<div class="stack" role="img" aria-label="Capital allocation across buckets">{"".join(segs)}</div>' if segs else ""

    watch = "".join(f"<li>{esc(w)}</li>" for w in (a.get("watchouts") or [])) or "<li>No watchouts flagged.</li>"
    return f"""
<section id="capital" aria-labelledby="cap-h">
  <div class="sec-head"><h2 id="cap-h">Capital Deployment Plan</h2><p>~{esc(start_s)} starting capital → scaling up. Never get trapped holding falling knives.</p></div>
  <div class="capital-grid">
    <div class="card capital">
      <div class="cap-summary">
        <div><p class="kpi-label">Starting capital</p><p class="big">{esc(start_s)}</p></div>
        <div><p class="kpi-label">Reserve (do not touch)</p><p class="big reserve-txt">{esc(cp.get("reserve_gold") or "—")}</p></div>
      </div>
      {stack}
      <div class="allocs">{"".join(cards) or '<p class="empty">No allocations in the current brief.</p>'}</div>
      <div class="scale"><p class="kpi-label">Scale-up rule (500g / 1,000g+)</p><p>{esc(cp.get("scale_up_rule") or "—")}</p></div>
    </div>
    <aside class="card watchouts" aria-label="Watchouts">
      <h3>⚠ Watchouts</h3>
      <ul>{watch}</ul>
    </aside>
  </div>
</section>"""


def render_charts() -> str:
    return """
<section id="charts" aria-labelledby="charts-h">
  <div class="sec-head"><h2 id="charts-h">7-Day Price Charts</h2><p>Daily p10 prices from Forever AH. Hover for exact values; click legend items to hide a series.</p></div>
  <div class="charts">
    <div class="card chart-card">
      <div class="chart-head">
        <h3>Cooldown Prices &amp; Net Margins</h3>
        <div class="seg-toggle" role="tablist" data-chart="cd">
          <button type="button" class="active" data-mode="margin" role="tab" aria-selected="true">Net CD Margin (after 5% cut)</button>
          <button type="button" data-mode="price" role="tab" aria-selected="false">Item Prices</button>
        </div>
      </div>
      <div class="chart-box"><canvas id="chart-cd" aria-label="Cooldown margins over 7 days"></canvas></div>
      <details class="table-view"><summary>View data table</summary><div id="table-cd" class="tbl-wrap"></div></details>
    </div>
    <div class="card chart-card">
      <div class="chart-head">
        <h3>Herbs &amp; Flasks 7-Day Trend</h3>
        <div class="seg-toggle" role="tablist" data-chart="trend">
          <button type="button" class="active" data-mode="pct" role="tab" aria-selected="true">% Change vs Day 1</button>
          <button type="button" data-mode="price" role="tab" aria-selected="false">Price</button>
        </div>
      </div>
      <div class="chart-box"><canvas id="chart-trend" aria-label="Herb and flask prices over 7 days"></canvas></div>
      <details class="table-view"><summary>View data table</summary><div id="table-trend" class="tbl-wrap"></div></details>
    </div>
  </div>
  <p id="chart-offline" class="notice" hidden>Charts need Chart.js from the jsDelivr CDN, which could not be loaded (offline?). The data tables below each chart still work.</p>
</section>"""


def render_crafts() -> str:
    return """
<section id="crafts" aria-labelledby="crafts-h">
  <div class="sec-head"><h2 id="crafts-h">Alchemy 300 &amp; Tailoring 240 Craft Profits</h2><p>Complete-data recipes only. Net profit = market value × 0.95 − mat cost. Verify each recipe's skill requirement before buying mats.</p></div>
  <div class="card">
    <div class="toolbar">
      <div class="seg-toggle" role="tablist" id="craft-tabs">
        <button type="button" class="active" data-prof="all">All</button>
        <button type="button" data-prof="Alchemy">Alchemy</button>
        <button type="button" data-prof="Tailoring">Tailoring</button>
      </div>
      <input type="search" id="craft-search" placeholder="Search recipe or reagent…" aria-label="Search crafts">
      <span id="craft-count" class="muted"></span>
    </div>
    <div class="tbl-wrap tall">
      <table class="data sortable" id="craft-table">
        <thead><tr>
          <th data-key="recipe">Recipe</th>
          <th data-key="prof">Profession</th>
          <th data-key="cost" class="num">Mat Cost</th>
          <th data-key="value" class="num">Market Value</th>
          <th data-key="profit" class="num sorted desc">Net Profit (after 5% cut)</th>
          <th data-key="spd" class="num">Est. Sold/Day</th>
        </tr></thead>
        <tbody><tr><td colspan="6" class="empty">Enable JavaScript to view the craft table.</td></tr></tbody>
      </table>
    </div>
  </div>
</section>"""


def render_patterns_flips(a: dict) -> str:
    pcards = []
    for p in a.get("pattern_calls") or []:
        pat = (p.get("pattern") or "range_bound").lower()
        icon, label, cls = PATTERN_META.get(pat, PATTERN_META["range_bound"])
        pcards.append(
            f"""<div class="pattern">
  <div class="pattern-head"><h3>{esc(p.get("item"))}</h3><span class="badge {cls}">{icon} {esc(label)}</span></div>
  <p class="signal">{esc(p.get("signal"))}</p>
  <p class="paction"><b>Action:</b> {esc(p.get("action"))}</p>
</div>"""
        )
    flips = a.get("flip_candidates") or []
    if flips:
        rows = []
        for f in flips:
            risk = (f.get("risk") or "medium").lower()
            ricon, rcls = RISK_META.get(risk, RISK_META["medium"])
            rows.append(
                f"""<tr><td><b>{esc(f.get("item"))}</b><div class="muted small">{esc(f.get("note"))}</div></td>
<td class="num">{esc(f.get("buy_below"))}</td><td class="num">{esc(f.get("target_sell"))}</td><td>{esc(f.get("batch_size"))}</td>
<td class="num pos">{esc(f.get("est_margin"))}</td><td>{esc(f.get("posting_window"))}</td><td><span class="badge {rcls}">{ricon} {esc(risk.title())}</span></td></tr>"""
            )
        flip_html = f"""<div class="tbl-wrap"><table class="data"><thead><tr><th>Item</th><th class="num">Buy Below</th><th class="num">Target Sell</th><th>Batch Size</th><th class="num">Est. Margin</th><th>Posting Window</th><th>Risk</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""
    else:
        flip_html = '<p class="empty">No flip candidates cleared the bar this snapshot — don\'t force flips.</p>'
    note = f'<p class="flip-note">{esc(a.get("flip_market_note"))}</p>' if a.get("flip_market_note") else ""
    return f"""
<section id="radar" aria-labelledby="radar-h">
  <div class="sec-head"><h2 id="radar-h">Pattern Calls &amp; Flip Radar</h2><p>Chart patterns to act on, exact flip entries/exits, and live discounted listings.</p></div>
  <div class="patterns">{"".join(pcards) or '<p class="empty">No pattern calls in the current brief.</p>'}</div>
  <div class="card">
    <h3 class="card-h">Flip Candidates</h3>
    {note}
    {flip_html}
  </div>
  <div class="card">
    <h3 class="card-h">Live Filtered Market Deals <span class="muted small">≥10 sold/day · 10–80% below market value · sorted by sellable profit</span></h3>
    <div class="tbl-wrap">
      <table class="data sortable" id="deal-table">
        <thead><tr>
          <th data-key="name">Item</th>
          <th data-key="quantity" class="num">Qty</th>
          <th data-key="buyout" class="num">Buyout</th>
          <th data-key="unit" class="num">Unit Buyout</th>
          <th data-key="mv" class="num">Market Value</th>
          <th data-key="disc" class="num">Discount</th>
          <th data-key="profit" class="num sorted desc">Est. Profit</th>
          <th data-key="spd" class="num">Sold/Day</th>
          <th data-key="dts" class="num">Days to Sell</th>
        </tr></thead>
        <tbody><tr><td colspan="9" class="empty">Enable JavaScript to view live deals.</td></tr></tbody>
      </table>
    </div>
  </div>
</section>"""


def render_movers() -> str:
    return """
<section id="movers" aria-labelledby="movers-h">
  <div class="sec-head"><h2 id="movers-h">Market Movers</h2><p>Median price change for liquid items (≥5 sold/day, previous median ≥5s).</p></div>
  <div class="card">
    <div class="toolbar">
      <div class="seg-toggle" role="tablist" id="mover-tabs">
        <button type="button" class="active" data-win="h24">24h</button>
        <button type="button" data-win="d7">7d</button>
      </div>
    </div>
    <div class="movers">
      <div><h3 class="card-h">▲ Risers</h3><div class="tbl-wrap"><table class="data" id="risers"><tbody></tbody></table></div></div>
      <div><h3 class="card-h">▼ Fallers</h3><div class="tbl-wrap"><table class="data" id="fallers"><tbody></tbody></table></div></div>
    </div>
  </div>
</section>"""


def render_footer() -> str:
    return """
<footer>
  <p>Data from <a href="https://forever-ah.com" rel="noopener">Forever AH</a>, built on Blizzard's Battle.net API. Strategy brief generated by Google Gemini — not financial advice; verify prices in game before buying.</p>
  <p class="muted">World of Warcraft and Blizzard Entertainment are trademarks or registered trademarks of Blizzard Entertainment, Inc. in the U.S. and/or other countries. This is an unofficial fan project, not affiliated with or endorsed by Blizzard Entertainment.</p>
</footer>"""


# --------------------------------------------------------------------------- payload


def build_payload(d: dict) -> dict:
    hist = d.get("history") or {}
    cds = d.get("cooldown_margins") or {}

    dates = sorted({p["date"] for k, _ in CD_CHART for p in (hist.get(k) or {}).get("points", [])})
    dates = sorted(set(dates) | {s["date"] for cd in cds.values() for s in cd.get("series", [])})

    def aligned(points, field):
        m = {p["date"]: p.get(field) for p in points}
        return [m.get(dt) for dt in dates]

    cd_payload = {
        "labels": dates,
        "margin": [{"name": label, "data": aligned((cds.get(k) or {}).get("series", []), "net")} for k, label in CD_MARGIN_KEYS],
        "price": [{"name": name, "data": aligned((hist.get(k) or {}).get("points", []), "price")} for k, name in CD_CHART],
    }

    tdates = sorted({p["date"] for k in TREND_CHART for p in (hist.get(k) or {}).get("points", [])})
    trend_payload = {
        "labels": tdates,
        "series": [
            {
                "name": (hist.get(k) or {}).get("name") or k,
                "data": [
                    {p["date"]: p.get("price") for p in (hist.get(k) or {}).get("points", [])}.get(dt) for dt in tdates
                ],
            }
            for k in TREND_CHART
        ],
    }

    crafts = []
    for prof_key in ("alchemy", "tailoring"):
        for r in (d.get("crafting") or {}).get(prof_key) or []:
            qty = r.get("crafted_quantity") or 1
            crafts.append(
                {
                    "recipe": r.get("recipe_name"),
                    "cat": r.get("category"),
                    "prof": r.get("profession") or prof_key.title(),
                    "cost": r.get("cost"),
                    "value": round((r.get("unit_value") or 0) * qty),
                    "qty": qty,
                    "profit": r.get("profit"),
                    "spd": round(r.get("sold_per_day") or 0, 1),
                    "reagents": "; ".join(f"{g.get('quantity')}× {g.get('name')}" for g in r.get("reagents") or []),
                }
            )

    deals = [
        {
            "name": r.get("name"),
            "quantity": r.get("quantity"),
            "buyout": r.get("buyout"),
            "unit": r.get("unit_buyout"),
            "mv": r.get("market_value"),
            "disc": r.get("discount_pct"),
            "profit": r.get("sellable_profit"),
            "spd": r.get("sold_per_day"),
            "dts": r.get("days_to_sell"),
            "time_left": r.get("time_left"),
        }
        for r in d.get("deals") or []
    ]

    def slim_movers(m):
        keep = ("name", "median_change_pct", "median_unit", "prev_median_unit", "sold_per_day")
        return {side: [{k: r.get(k) for k in keep} for r in (m or {}).get(side) or []] for side in ("risers", "fallers")}

    movers = d.get("movers") or {}
    return {
        "colors": SERIES,
        "cd": cd_payload,
        "trend": trend_payload,
        "crafts": crafts,
        "deals": deals,
        "movers": {"h24": slim_movers(movers.get("h24")), "d7": slim_movers(movers.get("d7"))},
    }


def embed_json(obj) -> str:
    """JSON safe to inline inside <script>: no '<' can close the tag or open a comment."""
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


# --------------------------------------------------------------------------- static assets

CSS = r"""
:root{
  color-scheme:dark;
  --page:#0d0d0d;--surface:#1a1a19;--surface-2:#222220;--line:#2c2c2a;--axis:#383835;
  --ink:#f0efec;--ink-2:#c3c2b7;--muted:#898781;--ring:rgba(255,255,255,.10);
  --gold:#e2b552;--gold-2:#f3d27a;
  --good:#0ca30c;--warning:#fab219;--serious:#ec835a;--critical:#d03b3b;--info:#3987e5;
  --pos:#2fc22f;--neg:#e66767;
  --radius:14px;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--gold-2)}
.wrap{max-width:1280px;margin:0 auto;padding:20px 18px 40px}
h1,h2,h3{margin:0;line-height:1.25}
section{margin-top:30px}
.muted{color:var(--muted)}.small{font-size:12px}
.pos{color:var(--pos)}.neg{color:var(--neg)}
.card{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:18px;margin-top:14px}
.card-h{font-size:15px;margin-bottom:10px}
.sec-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 16px}
.sec-head h2{font-size:21px}
.sec-head p{margin:0;color:var(--muted);font-size:13px}
.empty{color:var(--muted);font-style:italic;padding:8px 0;margin:0}
.notice{background:#2a2414;border:1px solid #5a4a1c;color:var(--gold-2);padding:10px 14px;border-radius:10px}
.stale{grid-column:1/-1;margin:4px 0 0;color:var(--warning);font-size:13px}

/* header */
.top{display:grid;grid-template-columns:1fr auto;gap:14px 24px;align-items:center;padding-bottom:16px;border-bottom:1px solid var(--line)}
.brand{display:flex;gap:14px;align-items:center}
.coin{flex:none;width:44px;height:44px;border-radius:50%;display:grid;place-items:center;font-weight:800;font-size:22px;color:#3a2a05;background:radial-gradient(circle at 35% 30%,#fff1b8,#e2b552 45%,#a77a1c);box-shadow:0 0 0 2px #5a4512,0 4px 18px rgba(226,181,82,.25)}
h1{font-size:22px;letter-spacing:-.01em}
.realm{color:var(--gold)}
.tag{margin:2px 0 0;color:var(--muted);font-size:13px}
.meta{display:flex;flex-wrap:wrap;gap:8px 22px;margin:0}
.meta div{min-width:0}
.meta dt{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.meta dd{margin:0;font-size:14px;font-variant-numeric:tabular-nums}
.engine{color:var(--ink-2);font-size:12px}

/* badges */
.badge{display:inline-flex;align-items:center;gap:4px;font-size:12px;font-weight:600;padding:2px 9px;border-radius:999px;border:1px solid currentColor;white-space:nowrap;background:rgba(255,255,255,.03)}
.badge.good{color:var(--good)}.badge.warning{color:var(--warning)}.badge.serious{color:var(--serious)}
.badge.critical{color:#ef6262}.badge.info{color:#6aa8f0}.badge.neutral{color:var(--ink-2)}

/* hero */
.hero{display:grid;grid-template-columns:1.25fr 1fr;gap:0;margin-top:22px;border-radius:18px;overflow:hidden;border:1px solid #5a4512;background:linear-gradient(135deg,#2b2209 0%,#1a1a19 55%)}
.hero-play{padding:24px 26px;border-right:1px solid rgba(226,181,82,.22)}
.eyebrow{margin:0 0 8px;color:var(--gold);font-weight:700;font-size:12px;letter-spacing:.08em;text-transform:uppercase}
.hero-top{margin:0;font-size:22px;font-weight:700;line-height:1.35;color:#fff7dd}
.hero-verdict{padding:24px 26px}
.verdict-head{display:flex;flex-direction:column;gap:8px;align-items:flex-start}
.verdict-head h2{font-size:18px}
.hero-verdict p{margin:10px 0 0;color:var(--ink-2)}
.cached-note{font-size:12px;color:var(--warning)!important}

/* kpis */
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-top:16px}
.kpi{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:16px 18px;display:flex;flex-direction:column;gap:4px;min-width:0}
.kpi-label{margin:0;font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.kpi-value{margin:0;font-size:28px;font-weight:700;letter-spacing:-.01em}
.kpi-item{margin:0;color:var(--gold-2);font-weight:600}
.kpi-sub{margin:0;display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}
.delta{font-weight:600}
.formula{font-size:11px}
.spark{display:block;margin:2px 0}

/* actions */
.actions{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px;margin-top:14px}
.action{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:16px 18px;display:flex;flex-direction:column;gap:6px;border-top:3px solid var(--c,#3987e5)}
.cat-cooldown{--c:#3987e5}.cat-craft{--c:#d95926}.cat-flip{--c:#199e70}.cat-timing{--c:#c98500}.cat-farm{--c:#d55181}
.action-top{display:flex;justify-content:space-between;align-items:center}
.rank{font-weight:800;color:var(--muted)}
.cat{font-size:12px;font-weight:700;padding:2px 10px;border-radius:999px;background:var(--c);color:#fff}
.cat-timing .cat{color:#0b0b0b}
.action h3{font-size:17px}
.profit-label{margin:4px 0 0;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.profit{margin:0;font-size:20px;font-weight:800;color:var(--pos)}
.facts{display:grid;grid-template-columns:1fr 1fr;gap:8px 12px;margin:6px 0 0}
.facts dt{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.facts dd{margin:0;font-size:13px;color:var(--ink)}
.roi{margin:6px 0 0;padding-top:8px;border-top:1px solid var(--line);font-size:13px;color:var(--ink-2)}

/* capital */
.capital-grid{display:grid;grid-template-columns:2.2fr 1fr;gap:14px}
.capital{margin-top:14px}
.cap-summary{display:flex;gap:40px;flex-wrap:wrap}
.big{margin:0;font-size:26px;font-weight:800;color:var(--gold-2)}
.reserve-txt{font-size:18px;color:var(--ink)}
.stack{display:flex;gap:2px;height:14px;margin:16px 0 4px;border-radius:7px;overflow:hidden}
.seg{display:block;min-width:4px}
.seg.reserve{background:repeating-linear-gradient(45deg,#4a4a46 0 4px,#33332f 4px 8px)}
.allocs{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-top:14px}
.alloc{background:var(--surface-2);border-radius:12px;padding:12px 14px}
.alloc-head{display:flex;align-items:center;gap:8px}
.alloc-head h3{font-size:14px;flex:1}
.alloc-amt{font-weight:800;color:var(--gold-2);font-size:17px}
.swatch{width:10px;height:10px;border-radius:3px;flex:none}
.bar{height:6px;background:var(--line);border-radius:3px;margin:8px 0;overflow:hidden}
.bar span{display:block;height:100%;border-radius:3px}
.alloc-play{margin:0;font-size:13px;color:var(--ink-2)}
.alloc-foot{margin:8px 0 0;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.alloc-foot b{color:var(--pos)}
.scale{margin-top:14px;padding:12px 14px;border:1px dashed #5a4512;border-radius:12px;background:#1f1b10}
.scale p:last-child{margin:4px 0 0}
.watchouts{align-self:start;border-color:#5a3a1c;background:linear-gradient(180deg,#2a1d12,#1a1a19)}
.watchouts h3{color:var(--serious);font-size:16px}
.watchouts ul{margin:10px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:10px;color:var(--ink-2);font-size:14px}

/* charts */
.charts{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.chart-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px}
.chart-head h3{font-size:16px}
.chart-box{position:relative;height:320px;margin-top:12px}
.table-view{margin-top:10px;font-size:13px}
.table-view summary{cursor:pointer;color:var(--muted)}

/* controls */
.seg-toggle{display:inline-flex;background:var(--page);border:1px solid var(--line);border-radius:10px;padding:3px;gap:2px;flex-wrap:wrap}
.seg-toggle button{font:inherit;font-size:13px;background:transparent;color:var(--ink-2);border:0;border-radius:7px;padding:5px 12px;cursor:pointer}
.seg-toggle button:hover{background:rgba(255,255,255,.05)}
.seg-toggle button.active{background:var(--surface-2);color:var(--ink);box-shadow:inset 0 0 0 1px var(--ring);font-weight:600}
.seg-toggle button:focus-visible,input:focus-visible,th:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.toolbar{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;margin-bottom:12px}
input[type=search]{font:inherit;font-size:14px;background:var(--page);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:7px 12px;min-width:220px;flex:1;max-width:360px}

/* tables */
.tbl-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
.tbl-wrap.tall{max-height:560px;overflow-y:auto}
table.data{width:100%;border-collapse:collapse;font-size:13px}
table.data th{position:sticky;top:0;background:var(--surface);text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;padding:8px 10px;border-bottom:1px solid var(--axis);white-space:nowrap}
table.data td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
table.data td:first-child{min-width:150px}
table.data tr:hover td{background:rgba(255,255,255,.025)}
.num{text-align:right!important;font-variant-numeric:tabular-nums;white-space:nowrap}
table.sortable th{cursor:pointer;user-select:none}
table.sortable th::after{content:" ⇅";opacity:.35}
table.sortable th.sorted.desc::after{content:" ▼";opacity:1;color:var(--gold)}
table.sortable th.sorted.asc::after{content:" ▲";opacity:1;color:var(--gold)}
.reag{color:var(--muted);font-size:11px;margin-top:2px}
.prof-tag{font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);color:var(--ink-2)}

/* patterns & flips */
.patterns{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px;margin-top:14px}
.pattern{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:14px 16px}
.pattern-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.pattern-head h3{font-size:15px}
.signal{margin:8px 0 0;font-size:13px;color:var(--ink-2)}
.paction{margin:6px 0 0;font-size:13px}
.flip-note{margin:0 0 10px;color:var(--ink-2);font-size:13px}

/* movers */
.movers{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.chg{font-weight:700}

footer{margin-top:40px;padding-top:18px;border-top:1px solid var(--line);font-size:13px;color:var(--ink-2)}
footer p{margin:6px 0}

@media (max-width:1000px){
  .kpis{grid-template-columns:repeat(2,1fr)}
  .charts,.capital-grid,.hero{grid-template-columns:1fr}
  .hero-play{border-right:0;border-bottom:1px solid rgba(226,181,82,.22)}
}
@media (max-width:640px){
  .wrap{padding:14px 12px 30px}
  .top{grid-template-columns:1fr}
  h1{font-size:19px}
  .hero-top{font-size:18px}
  .kpis{grid-template-columns:1fr 1fr;gap:10px}
  .kpi-value{font-size:22px}
  .movers{grid-template-columns:1fr}
  .facts{grid-template-columns:1fr}
  .chart-box{height:280px}
  input[type=search]{max-width:none}
}
@media (max-width:380px){.kpis{grid-template-columns:1fr}}
@media print{body{background:#fff;color:#000}.card,.kpi,.action{break-inside:avoid}}
"""

JS = r"""
(function(){
  "use strict";
  const P = JSON.parse(document.getElementById("payload").textContent);
  const C = P.colors;

  function gold(c, signed){
    if (c === null || c === undefined || isNaN(c)) return "—";
    c = Math.round(c);
    const sign = c < 0 ? "-" : (signed && c > 0 ? "+" : "");
    c = Math.abs(c);
    const g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), cp = c % 100;
    let body;
    if (g) body = g.toLocaleString("en-US") + "g " + String(s).padStart(2, "0") + "s";
    else if (s) body = cp ? s + "s " + String(cp).padStart(2, "0") + "c" : s + "s";
    else body = cp + "c";
    return sign + body;
  }
  function goldTick(v){
    const a = Math.abs(v);
    if (a >= 10000) return (v / 10000).toFixed(a >= 100000 ? 0 : 1) + "g";
    if (a >= 100) return Math.round(v / 100) + "s";
    return Math.round(v) + "c";
  }
  function pct(v){ return (v === null || v === undefined || isNaN(v)) ? "—" : (v > 0 ? "+" : "") + v.toFixed(1) + "%"; }
  function tone(v){ return !v ? "" : (v > 0 ? "pos" : "neg"); }
  function esc(s){ return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch])); }
  function dayLabel(d){
    const dt = new Date(d + "T12:00:00Z");
    return dt.toLocaleDateString("en-US", {weekday:"short", month:"short", day:"numeric", timeZone:"UTC"});
  }
  function num(v){ return (typeof v === "number" && isFinite(v)) ? v : null; }

  /* ---------------- chart data tables (always available) ---------------- */
  function dataTable(el, labels, series, fmt){
    let h = '<table class="data"><thead><tr><th>Series</th>' + labels.map(l => '<th class="num">' + esc(dayLabel(l)) + "</th>").join("") + "</tr></thead><tbody>";
    series.forEach(s => { h += "<tr><td>" + esc(s.name) + "</td>" + s.data.map(v => '<td class="num">' + fmt(v) + "</td>").join("") + "</tr>"; });
    el.innerHTML = h + "</tbody></table>";
  }
  function indexed(data){
    const base = data.find(v => num(v) !== null && v > 0);
    return data.map(v => (num(v) === null || !base) ? null : +(((v - base) / base) * 100).toFixed(2));
  }
  dataTable(document.getElementById("table-cd"), P.cd.labels, P.cd.margin.map(s => ({name: s.name + " net margin", data: s.data})).concat(P.cd.price.map(s => ({name: s.name + " price", data: s.data}))), v => gold(v));
  dataTable(document.getElementById("table-trend"), P.trend.labels, P.trend.series, v => gold(v));

  /* ---------------- charts ---------------- */
  if (typeof window.Chart === "undefined") {
    document.getElementById("chart-offline").hidden = false;
    document.querySelectorAll(".chart-box").forEach(b => { b.innerHTML = '<p class="empty">Chart unavailable offline — open “View data table”.</p>'; b.style.height = "auto"; });
  } else {
    Chart.defaults.color = "#c3c2b7";
    Chart.defaults.font.family = 'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif';
    Chart.defaults.borderColor = "#2c2c2a";

    const baseOpts = (yTick, tip) => ({
      responsive: true, maintainAspectRatio: false, animation: {duration: 300},
      interaction: {mode: "index", intersect: false},
      plugins: {
        legend: {position: "top", align: "start", labels: {usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 14, color: "#c3c2b7"}},
        tooltip: {backgroundColor: "#0d0d0d", borderColor: "rgba(255,255,255,.12)", borderWidth: 1, titleColor: "#f0efec", bodyColor: "#f0efec", padding: 10, usePointStyle: true, boxPadding: 4, callbacks: {label: tip}}
      },
      scales: {
        x: {grid: {display: false}, border: {color: "#383835"}, ticks: {color: "#898781", maxRotation: 0, autoSkipPadding: 12}},
        y: {grid: {color: "#2c2c2a"}, border: {display: false}, ticks: {color: "#898781", callback: yTick}}
      },
      elements: {line: {borderWidth: 2, tension: 0.25}, point: {radius: 3, hoverRadius: 6, borderWidth: 2, borderColor: "#1a1a19", hoverBorderColor: "#1a1a19"}}
    });
    const ds = (s, i, data) => ({label: s.name, data: data || s.data, borderColor: C[i], backgroundColor: C[i], pointBackgroundColor: C[i], spanGaps: true});

    // Chart 1: cooldown margins / prices
    const cdModes = {
      margin: {sets: P.cd.margin.map((s, i) => ds(s, i)), tip: ctx => " " + ctx.dataset.label + ": " + gold(ctx.parsed.y, true) + " net"},
      price: {sets: P.cd.price.map((s, i) => ds(s, i)), tip: ctx => " " + ctx.dataset.label + ": " + gold(ctx.parsed.y)}
    };
    const cdChart = new Chart(document.getElementById("chart-cd"), {
      type: "line",
      data: {labels: P.cd.labels.map(dayLabel), datasets: cdModes.margin.sets},
      options: baseOpts(goldTick, cdModes.margin.tip)
    });

    // Chart 2: herbs & flasks (indexed to day 1 by default -> one comparable axis)
    const trendModes = {
      pct: {sets: P.trend.series.map((s, i) => ds(s, i, indexed(s.data))), tick: v => (v > 0 ? "+" : "") + v + "%",
            tip: ctx => " " + ctx.dataset.label + ": " + pct(ctx.parsed.y) + " (" + gold(P.trend.series[ctx.datasetIndex].data[ctx.dataIndex]) + ")"},
      price: {sets: P.trend.series.map((s, i) => ds(s, i)), tick: goldTick, tip: ctx => " " + ctx.dataset.label + ": " + gold(ctx.parsed.y)}
    };
    const trendChart = new Chart(document.getElementById("chart-trend"), {
      type: "line",
      data: {labels: P.trend.labels.map(dayLabel), datasets: trendModes.pct.sets},
      options: baseOpts(trendModes.pct.tick, trendModes.pct.tip)
    });

    document.querySelectorAll(".seg-toggle[data-chart]").forEach(group => {
      group.addEventListener("click", e => {
        const btn = e.target.closest("button"); if (!btn) return;
        group.querySelectorAll("button").forEach(b => { b.classList.toggle("active", b === btn); b.setAttribute("aria-selected", b === btn); });
        const mode = btn.dataset.mode;
        if (group.dataset.chart === "cd") {
          const m = cdModes[mode];
          cdChart.data.datasets = m.sets; cdChart.options.plugins.tooltip.callbacks.label = m.tip; cdChart.update();
        } else {
          const m = trendModes[mode];
          trendChart.data.datasets = m.sets; trendChart.options.scales.y.ticks.callback = m.tick;
          trendChart.options.plugins.tooltip.callbacks.label = m.tip; trendChart.update();
        }
      });
    });
  }

  /* ---------------- sortable tables ---------------- */
  function sortable(table, state, render){
    table.querySelectorAll("th[data-key]").forEach(th => {
      th.tabIndex = 0;
      const go = () => {
        const k = th.dataset.key;
        state.dir = (state.key === k && state.dir === "desc") ? "asc" : "desc";
        state.key = k;
        table.querySelectorAll("th").forEach(x => x.classList.remove("sorted", "asc", "desc"));
        th.classList.add("sorted", state.dir);
        render();
      };
      th.addEventListener("click", go);
      th.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
    });
  }
  function cmp(key, dir){
    return (a, b) => {
      const x = a[key], y = b[key];
      let r;
      if (typeof x === "number" || typeof y === "number") r = (num(x) ?? -Infinity) - (num(y) ?? -Infinity);
      else r = String(x || "").localeCompare(String(y || ""));
      return dir === "asc" ? r : -r;
    };
  }

  // Crafts
  const craftState = {key: "profit", dir: "desc", prof: "all", q: ""};
  const craftBody = document.querySelector("#craft-table tbody");
  function renderCrafts(){
    const q = craftState.q.toLowerCase();
    const rows = P.crafts.filter(r => (craftState.prof === "all" || r.prof === craftState.prof) &&
      (!q || (r.recipe + " " + r.reagents + " " + (r.cat || "")).toLowerCase().includes(q))).sort(cmp(craftState.key, craftState.dir));
    craftBody.innerHTML = rows.length ? rows.map(r =>
      "<tr><td><b>" + esc(r.recipe) + "</b>" + (r.qty > 1 ? ' <span class="muted small">×' + r.qty + "</span>" : "") +
      '<div class="reag">' + esc(r.cat || "") + (r.reagents ? " · " + esc(r.reagents) : "") + "</div></td>" +
      '<td><span class="prof-tag">' + esc(r.prof) + "</span></td>" +
      '<td class="num">' + gold(r.cost) + '</td><td class="num">' + gold(r.value) + "</td>" +
      '<td class="num ' + tone(r.profit) + '"><b>' + gold(r.profit, true) + "</b></td>" +
      '<td class="num">' + (num(r.spd) !== null ? r.spd.toLocaleString("en-US", {maximumFractionDigits: 1}) : "—") + "</td></tr>").join("")
      : '<tr><td colspan="6" class="empty">No recipes match.</td></tr>';
    document.getElementById("craft-count").textContent = rows.length + " recipes";
  }
  sortable(document.getElementById("craft-table"), craftState, renderCrafts);
  document.getElementById("craft-tabs").addEventListener("click", e => {
    const btn = e.target.closest("button"); if (!btn) return;
    document.querySelectorAll("#craft-tabs button").forEach(b => b.classList.toggle("active", b === btn));
    craftState.prof = btn.dataset.prof; renderCrafts();
  });
  document.getElementById("craft-search").addEventListener("input", e => { craftState.q = e.target.value.trim(); renderCrafts(); });
  renderCrafts();

  // Deals
  const dealState = {key: "profit", dir: "desc"};
  const dealBody = document.querySelector("#deal-table tbody");
  function renderDeals(){
    const rows = P.deals.slice().sort(cmp(dealState.key, dealState.dir));
    dealBody.innerHTML = rows.length ? rows.map(r =>
      "<tr><td><b>" + esc(r.name) + "</b>" + (r.time_left ? '<div class="reag">' + esc(r.time_left.replace("_", " ").toLowerCase()) + " time left</div>" : "") + "</td>" +
      '<td class="num">' + esc(r.quantity) + '</td><td class="num">' + gold(r.buyout) + '</td><td class="num">' + gold(r.unit) + "</td>" +
      '<td class="num">' + gold(r.mv) + '</td><td class="num">' + (num(r.disc) !== null ? r.disc.toFixed(0) + "%" : "—") + "</td>" +
      '<td class="num pos"><b>' + gold(r.profit, true) + "</b></td>" +
      '<td class="num">' + (num(r.spd) !== null ? r.spd.toFixed(0) : "—") + '</td><td class="num">' + (num(r.dts) !== null ? r.dts.toFixed(1) + "d" : "—") + "</td></tr>").join("")
      : '<tr><td colspan="9" class="empty">No liquid deals passed the filters in this snapshot.</td></tr>';
  }
  sortable(document.getElementById("deal-table"), dealState, renderDeals);
  renderDeals();

  // Movers
  function moverRows(rows){
    if (!rows || !rows.length) return '<tr><td class="empty">No liquid movers in this window.</td></tr>';
    return "<thead><tr><th>Item</th><th class='num'>Change</th><th class='num'>Median</th><th class='num'>Sold/Day</th></tr></thead><tbody>" +
      rows.map(r => {
        const c = r.median_change_pct;
        return "<tr><td>" + esc(r.name) + '</td><td class="num chg ' + tone(c) + '">' + (c > 0 ? "▲ " : c < 0 ? "▼ " : "") + pct(c) + "</td>" +
          '<td class="num">' + gold(r.median_unit) + '<div class="reag">was ' + gold(r.prev_median_unit) + "</div></td>" +
          '<td class="num">' + (num(r.sold_per_day) !== null ? r.sold_per_day.toFixed(0) : "—") + "</td></tr>";
      }).join("") + "</tbody>";
  }
  function renderMovers(win){
    const m = P.movers[win] || {};
    document.getElementById("risers").innerHTML = moverRows(m.risers);
    document.getElementById("fallers").innerHTML = moverRows(m.fallers);
  }
  document.getElementById("mover-tabs").addEventListener("click", e => {
    const btn = e.target.closest("button"); if (!btn) return;
    document.querySelectorAll("#mover-tabs button").forEach(b => b.classList.toggle("active", b === btn));
    renderMovers(btn.dataset.win);
  });
  renderMovers("h24");
})();
"""


def build_html(d: dict, a: dict) -> str:
    payload = embed_json(build_payload(d))
    desc = "Actionable WoW: Forever auction-house gold plays for US PvE Alliance (us-111): cooldown margins, craft profits, flips and a capital plan."
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#0d0d0d">
<meta name="description" content="{esc(desc)}">
<title>{esc(TITLE)}</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
{render_header(d, a)}
<main>
{render_hero(a)}
{render_kpis(d)}
{render_actions(a)}
{render_capital(a)}
{render_charts()}
{render_crafts()}
{render_patterns_flips(a)}
{render_movers()}
</main>
{render_footer()}
</div>
<script id="payload" type="application/json">{payload}</script>
<script src="{CHART_JS}"></script>
<script>{JS}</script>
</body>
</html>
"""


def main() -> int:
    d = load(LATEST_PATH, None)
    if not isinstance(d, dict):
        print("[build] ERROR data/latest.json missing or invalid", file=sys.stderr)
        return 1
    a = load(ANALYSIS_PATH, {}) or {}
    OUT_PATH.write_text(build_html(d, a), encoding="utf-8")
    print(f"[build] wrote index.html ({OUT_PATH.stat().st_size // 1024} KB)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
