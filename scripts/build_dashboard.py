#!/usr/bin/env python3
"""Render index.html (v3 hybrid full-AH dashboard) from data/latest.json,
data/gemini_analysis.json, and data/scorecard.json.

Handles v1, v2, and v3 snapshots gracefully. Server-renders core strategy,
audit, cycle playbook, Full-AH scanner summary, and scorecard sections so
content is visible even without JavaScript; charts and interactive filterable
tables run client-side.

Pure Python 3.12 standard library.
"""

from __future__ import annotations

import html
import json
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import backtest  # noqa: E402
import bnet_ah  # noqa: E402
import highlights  # noqa: E402
import quant_engine  # noqa: E402
import scorecard as scorecard_mod  # noqa: E402

LATEST_PATH = ROOT / "data" / "latest.json"
ANALYSIS_PATH = ROOT / "data" / "gemini_analysis.json"
SCORECARD_PATH = ROOT / "data" / "scorecard.json"
OUT_PATH = ROOT / "index.html"

CHART_JS = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"
TITLE = "WoW: Forever Gold Dashboard v3 · US PvE Alliance (us-111)"

GH_REPO = "DylanJamesAlbers/wow-forever-ah-dashboard"
GH_WORKFLOW = "update-ah.yml"
GH_ACTIONS_URL = f"https://github.com/{GH_REPO}/actions/workflows/{GH_WORKFLOW}"
GH_PAT_NEW_URL = "https://github.com/settings/personal-access-tokens/new"
BUILD_MARKER_PATH = ROOT / "data" / "build.json"
BACKTEST_PATH = ROOT / "data" / "backtest.json"
# Drawer price series live next to build.json and are fetched on the first drawer open (keeps index.html lean)
DRAWER_HISTORY_NAME = "drawer_history.json"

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

CATEGORY_ICON = {
    "cooldown": "⏱",
    "craft": "⚗",
    "flip": "⇄",
    "shuffle": "♻",
    "timing": "◷",
    "farm": "⛏",
}
MARKET_CAT_LABEL = {
    "consumables": "Consumables",
    "enchanting": "Enchanting",
    "elementals": "Elementals",
    "metals": "Metals & Ore",
    "cloth_leather": "Cloth & Leather",
    "herbs": "Herbs",
    "event_mats": "Event Mats",
    "recipes": "Recipes",
    "other": "Other",
}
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
CONF_META = {"high": ("●", "good"), "medium": ("◆", "warning"), "low": ("○", "neutral")}
PHASE_META = {
    "buy": ("↓ Buy", "good"),
    "sell": ("↑ Sell", "info"),
    "hold": ("▬ Hold", "warning"),
    "cooldown": ("⏱ CD", "neutral"),
}
FLAG_LABEL = {
    "thin_liquidity": "Thin Liquidity",
    "falling_knife": "Falling Knife",
    "fake_wall": "Fake Wall / Outlier",
    "margin_after_cut": "Weak Margin (5% Cut)",
    "skill_lock": "Skill Lock",
    "overpriced_entry": "Overpriced Entry",
    "capital_trap": "Capital Trap",
}


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def fmt_gold(copper, signed: bool = False) -> str:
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


def fmt_pct(v, signed: bool = True) -> str:
    if not isinstance(v, (int, float)):
        return "—"
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def tone(v) -> str:
    if not isinstance(v, (int, float)) or v == 0:
        return ""
    return "pos" if v > 0 else "neg"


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


SIGNAL_META = {
    "underpriced_snipe": ("⚡ Snipe", "good"),
    "thin_supply_reset": ("◈ Thin Reset", "info"),
    "high_velocity_flip": ("⇄ Liquid Flip", "warning"),
    "buyout_wall_trap": ("⚠ Wall Trap", "critical"),
}


def render_source_badge(d: dict) -> str:
    fah = d.get("full_ah") or {}
    if isinstance(fah, dict) and fah.get("enabled"):
        u = int(fah.get("total_unique_items") or 0)
        aucs = int(fah.get("total_live_auctions") or 0)
        reg = int(fah.get("regular_auctions") or 0)
        comm = int(fah.get("commodity_auctions") or 0)
        days = int(fah.get("history_days_count") or 0)
        tip = (
            f"Ruleset {fah.get('ruleset_id')} ({fah.get('ruleset_name')}) · "
            f"House {fah.get('house_id')} · regular={reg:,}, commodities={comm:,} · "
            f"{days}d rolling history"
        )
        return (
            f'<span class="badge good src-badge" title="{esc(tip)}">● Battle.net 100% Full-AH + Forever AH</span>'
            f'<div class="engine small">{u:,} unique items · {aucs:,} live auctions scanned</div>'
        )
    return (
        '<span class="badge warning src-badge">◆ Forever AH 240-item scan (Battle.net Full-AH ready)</span>'
    )


def render_header(d: dict, a: dict) -> str:
    status = (a.get("status") or "fallback").lower()
    label = {"live": "Live", "cached": "Cached", "fallback": "Fallback"}.get(status, status.title())
    cls = {"live": "good", "cached": "warning", "fallback": "serious"}.get(status, "neutral")
    engine = a.get("engine") or "—"
    p1 = a.get("pass1_model")
    p2 = a.get("pass2_model")
    two_pass = a.get("two_pass_completed")
    screened = a.get("candidates_screened")
    rejected = a.get("traps_rejected")
    brief_time = a.get("generated_at_ct") or "—"

    scan = d.get("market_scan_stats") or {}
    fah = d.get("full_ah") or {}
    hist_n = scan.get("history_items_count") or len(d.get("cycle_metrics") or d.get("history") or {})
    hourly_n = scan.get("hourly_history_items_count") or 0
    dur = scan.get("fetch_duration_s")
    extra = f"{hourly_n} hourly" if hourly_n else "daily"
    dur_txt = f" · {dur:.0f}s" if isinstance(dur, (int, float)) else ""
    scan_badge = render_source_badge(d)
    if hist_n:
        scan_badge += f'<div class="engine small">{hist_n} cycle histories ({extra}){dur_txt}</div>'
    elif isinstance(fah, dict) and fah.get("enabled"):
        scan_badge += f'<div class="engine small">{dur_txt.lstrip(" · ")}</div>' if dur_txt else ""

    if a.get("analysis_mode") == "single_pass_audit" and status == "live":
        model_html = (
            f'<span class="badge good" title="Brief generated {esc(brief_time)}">● {esc(label)} · Screen + Audit</span> '
            f'<div class="engine small">Model: {esc(engine)}'
            f'{f" · {screened} screened, {rejected} rejected" if screened else ""}</div>'
        )
    elif p1 or p2:
        tp_cls = "good" if two_pass else "warning"
        tp_lbl = "2-Pass Audit" if two_pass else "Single-Pass"
        model_html = (
            f'<span class="badge {tp_cls}" title="Brief generated {esc(brief_time)}">● {esc(label)} · {tp_lbl}</span> '
            f'<div class="engine small">P1: {esc(p1 or "—")} → P2: {esc(p2 or "—")}'
            f'{f" · {screened} screened, {rejected} rejected" if screened else ""}</div>'
        )
    else:
        model_html = f'<span class="badge {cls}" title="Brief generated {esc(brief_time)}">● {esc(label)}</span> <span class="engine">{esc(engine)}</span>'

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
      <h1>WoW: Forever Gold Dashboard <span class="vpill">v3</span> <span class="realm">· US PvE Alliance (us-111)</span></h1>
      <p class="tag">Hybrid Battle.net 100% Full-AH + Forever AH · screen + adversarial-audit AI strategy · 14–30d cycle timing · self-grading scorecard</p>
    </div>
  </div>
  <dl class="meta">
    <div><dt>Last Updated</dt><dd>{esc(d.get("generated_at_ct") or "—")}</dd></div>
    <div><dt>AH Snapshot</dt><dd>{esc(d.get("as_of_ct") or d.get("as_of") or "—")}</dd></div>
    <div><dt>Data Source Mode</dt><dd>{scan_badge}</dd></div>
    <div><dt>Gemini Pipeline</dt><dd>{model_html}</dd></div>
  </dl>
  {render_scan_bar(d)}
  {stale_html}
</header>"""


def build_marker(d: dict) -> str:
    """Identifier of the data snapshot this page was built from (used to detect a newer deploy)."""
    return str(d.get("generated_at_utc") or d.get("as_of") or "")


def ct_label(s) -> str:
    """'2026-12-27 18:50 CST' -> '2026-12-27 18:50 CT'."""
    return re.sub(r"\s+C[SD]T$", " CT", str(s or "").strip()) or "—"


def render_scan_bar(d: dict) -> str:
    scan = d.get("market_scan_stats") or {}
    dur = scan.get("fetch_duration_s")
    dur_txt = f"{dur:.0f}s" if isinstance(dur, (int, float)) else "—"
    gen = build_marker(d)
    return f"""
  <div class="scanbar" id="scanbar">
    <div class="fresh" aria-label="Data freshness">
      <span>Last scan <b><time id="scan-last" datetime="{esc(gen)}">{esc(ct_label(d.get("generated_at_ct")))}</time></b></span>
      <span id="fresh-pill" class="badge neutral" title="Fresh &lt; 8h · Aging &lt; 16h · Stale older">◷ Freshness —</span>
      <span title="Data fetch duration for the last scan">Fetch <b>{esc(dur_txt)}</b></span>
      <span id="scan-lastrun" hidden title="Total GitHub Actions run duration of the last completed scan">Last run <b id="scan-lastrun-dur">—</b></span>
    </div>
    <div class="scan-actions">
      <button type="button" class="btn scan-btn" id="scan-run" aria-describedby="scan-status-text">▶ Run Scan Now</button>
      <button type="button" class="btn icon-btn" id="scan-gear" aria-haspopup="dialog" aria-controls="scan-settings" aria-label="Scan settings" title="Scan settings">⚙</button>
      <noscript><a class="btn" href="{GH_ACTIONS_URL}" rel="noopener">Open GitHub Actions</a></noscript>
    </div>
    <div class="scan-status" id="scan-status" hidden>
      <div class="scan-status-row">
        <span id="scan-pill" class="badge info">● Idle</span>
        <span id="scan-status-text" role="status" aria-live="polite"></span>
        <span class="scan-status-links">
          <a id="scan-run-link" href="{GH_ACTIONS_URL}" target="_blank" rel="noopener noreferrer" hidden>View run ↗</a>
          <button type="button" class="btn small-btn primary" id="scan-reload" hidden>Reload now</button>
          <button type="button" class="btn small-btn" id="scan-dismiss" aria-label="Dismiss scan status" hidden>Dismiss</button>
        </span>
      </div>
      <div class="scan-progress" id="scan-progress" role="progressbar" aria-label="Scan progress" aria-valuemin="0" aria-valuemax="100"><div id="scan-bar"></div></div>
    </div>
  </div>"""


def render_scan_settings() -> str:
    return f"""
<dialog class="modal" id="scan-settings" aria-labelledby="scan-settings-h" aria-describedby="scan-settings-desc">
  <div class="modal-inner">
    <div class="modal-head">
      <h2 id="scan-settings-h">Scan settings</h2>
      <button type="button" class="btn icon-btn" data-close aria-label="Close scan settings">✕</button>
    </div>
    <p class="notice" id="scan-settings-note" hidden></p>
    <p id="scan-settings-desc">“Run Scan Now” starts the <code>{GH_WORKFLOW}</code> GitHub Actions workflow through the GitHub API. It needs a fine-grained personal access token with access to this one repository:</p>
    <ol class="steps">
      <li><a href="{GH_PAT_NEW_URL}" target="_blank" rel="noopener noreferrer">Create a fine-grained token ↗</a> (pick any name and an expiry you are comfortable with).</li>
      <li><b>Repository access</b> → <i>Only select repositories</i> → <code>{GH_REPO}</code>.</li>
      <li><b>Permissions</b> → Repository permissions → <b>Actions: Read and write</b> (Metadata: Read-only is added automatically). Generate it, copy it and paste it below.</li>
    </ol>
    <label class="field-label" for="scan-token">GitHub token</label>
    <div class="token-row">
      <input id="scan-token" type="password" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Paste fine-grained token" aria-describedby="scan-token-state">
      <button type="button" class="btn" id="scan-token-toggle" aria-controls="scan-token" aria-pressed="false">Show</button>
    </div>
    <p id="scan-token-state" class="small muted" aria-live="polite">No token saved.</p>
    <div class="modal-actions">
      <button type="button" class="btn primary" id="scan-token-save">Save token</button>
      <button type="button" class="btn" id="scan-token-test">Test token</button>
      <button type="button" class="btn danger" id="scan-token-clear">Clear token</button>
    </div>
    <p class="small muted">🔒 The token stays in this browser only (localStorage) and is sent only to api.github.com. It is never committed, logged or shared. Clear it when using a shared computer.</p>
    <p class="fallback">No token? <a href="{GH_ACTIONS_URL}" target="_blank" rel="noopener noreferrer">Open GitHub Actions ↗</a> and click <b>Run workflow</b> → <code>main</code>.</p>
  </div>
</dialog>"""


def render_nav() -> str:
    return """<nav class="quicknav" aria-label="Jump to section">
  <a href="#highlights">Highlights</a>
  <a href="#overnight">Overnight</a>
  <a href="#plays">Top Plays</a>
  <a href="#audit">Audit Traps</a>
  <a href="#full-ah">Full-AH Scanner</a>
  <a href="#capital">Capital Plan</a>
  <a href="#cycles">Cycle Timing</a>
  <a href="#scorecard">Scorecard</a>
  <a href="#backtest">Backtest</a>
  <a href="#watchlist">Watchlist</a>
  <a href="#opportunity-radar">Opportunity Radar</a>
  <a href="#charts">Charts</a>
  <a href="#crafts">Crafts</a>
  <a href="#movers">Movers</a>
</nav>"""


def render_hero(d: dict, a: dict) -> str:
    mv = a.get("market_verdict") or {}
    sentiment = (mv.get("sentiment") or "neutral").lower()
    icon, cls = SENTIMENT_META.get(sentiment, SENTIMENT_META["neutral"])
    cached = f'<p class="cached-note">{esc(a.get("cached_note"))} (brief from {esc(a.get("generated_at_ct"))})</p>' if a.get("cached_note") else ""
    src_line = render_source_badge(d)
    return f"""
<section class="hero" aria-labelledby="hero-h">
  <div class="hero-play">
    <p class="eyebrow">★ Highest-conviction play right now</p>
    <p class="hero-top" id="hero-h">{esc(mv.get("top_play_now") or "No play available — check back after the next snapshot.")}</p>
    <div class="hero-src">{src_line}</div>
  </div>
  <div class="hero-verdict">
    <div class="verdict-head"><span class="badge {cls}">{icon} {esc(sentiment.title())}</span><h2>{esc(mv.get("headline") or "Market verdict")}</h2></div>
    <p>{esc(mv.get("summary") or "")}</p>
    {cached}
  </div>
</section>"""


def render_kpis(d: dict, sc: dict) -> str:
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

    # Compact v2 Scorecard / Scan Coverage KPI tile
    s = (sc.get("summary") or {}) if isinstance(sc, dict) else {}
    wr = s.get("win_rate_pct")
    wr_txt = f"{wr:.1f}%" if isinstance(wr, (int, float)) else "Grading…"
    fah = d.get("full_ah") or {}
    fah_on = bool(isinstance(fah, dict) and fah.get("enabled"))
    scan = d.get("market_scan_stats") or {}
    scanned_n = (
        int(fah.get("total_unique_items") or 0)
        if fah_on
        else (scan.get("total_unique_items_scanned") or len(d.get("expanded_market") or d.get("tracked_items") or []))
    )
    scope_lbl = "100% Full-AH" if fah_on else "Forever AH scan"
    tiles.append(
        f"""<div class="kpi kpi-accent">
  <p class="kpi-label">Scan &amp; Scorecard</p>
  <p class="kpi-value info-txt">{scanned_n:,} <span class="unit">items</span></p>
  <p class="kpi-item">{esc(scope_lbl)} · Win rate: {esc(wr_txt)}</p>
  <p class="kpi-sub"><span>{s.get("hits", 0)} hits · {s.get("misses", 0)} misses · {s.get("open_calls", 0)} open</span>
  <span>{len(d.get("cycle_metrics") or {})} items with cycle metrics</span></p>
</div>"""
    )
    return f'<section class="kpis" aria-label="Key profit numbers">{"".join(tiles)}</section>'


def _fmt_g_num(v, signed: bool = False) -> str:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "—"
    return f"{v:+,.2f}g" if signed else f"{v:,.2f}g"


def _fmt_cap_g(v: float) -> str:
    return f"{int(v):,}g" if float(v).is_integer() else f"{v:,.2f}g"


# --------------------------------------------------------------------------- factual evidence (Wave 3)

EV_WR_TOKEN = "<!--WR-->"
CONF_BAND_CLS = {"high": ("●", "good"), "medium": ("◆", "warning"), "low": ("○", "neutral")}
SIGNAL_LABEL = {"value": "Value", "trend": "Trend", "margin": "Margin", "intraday": "Night dip", "zscore": "Z-score", "reset": "Reset"}
CONF_PART_LABEL = {"sample": "Samples", "depth": "Depth", "liquidity": "Liquidity", "volatility": "Volatility", "agreement": "Agreement", "track_record": "Track record"}


INTRADAY_SRC_SHORT = {"runs": "our scans", "fah_hourly": "Forever AH hourly", "fah_hourly+runs": "Forever AH hourly + our scans"}
INTRADAY_SRC_LONG = {"runs": "our per-run scans", "fah_hourly": "Forever AH 14d hourly",
                     "fah_hourly+runs": "Forever AH 14d hourly + our per-run scans (sample-weighted)"}


def _quant(d: dict) -> dict:
    q = d.get("quant")
    return q if isinstance(q, dict) and isinstance(q.get("items"), dict) else {"items": {}, "strategies": {}}


def _norm(name) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def quant_key(q: dict, item_id=None, name=None) -> int | None:
    """Item id under which quant_lookup finds the record (for the drawer / lazy evidence)."""
    items = q.get("items") or {}
    if isinstance(item_id, int) and str(item_id) in items:
        return item_id
    key = _norm(name)
    for k, rec in items.items():
        if key and _norm(rec.get("name")) == key and str(k).isdigit():
            return int(k)
    return None


def quant_lookup(q: dict, item_id=None, name=None) -> dict | None:
    items = q.get("items") or {}
    if isinstance(item_id, int) and str(item_id) in items:
        return items[str(item_id)]
    key = _norm(name)
    if key:
        for rec in items.values():
            if _norm(rec.get("name")) == key:
                return rec
    return None


def _chip(text: str, cls: str = "", title: str = "") -> str:
    t = f' title="{esc(title)}"' if title else ""
    return f'<span class="ev-chip {cls}"{t}>{text}</span>'


def _na(label: str, n_txt: str) -> str:
    return _chip(f"{esc(label)}: insufficient data ({esc(n_txt)})", "ev-na")


def _g(c) -> str:
    return esc(fmt_gold(c))


def _g_to_copper(g) -> int | None:
    return int(round(float(g) * 10000)) if isinstance(g, (int, float)) and not isinstance(g, bool) else None


def _cost_attr(copper) -> str:
    """data-cost (copper) read by the budget pills; rows without a known cost are never hidden."""
    return f' data-cost="{int(copper)}"' if isinstance(copper, (int, float)) and not isinstance(copper, bool) else ""


def _v(v) -> str:
    """data-v sort key for server-rendered numeric cells (static-sort tables)."""
    return f' data-v="{v:g}"' if isinstance(v, (int, float)) and not isinstance(v, bool) else ""


def _drawer_attrs(item_id, name) -> str:
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        return ""
    return f' data-iid="{item_id}" data-name="{esc(name)}"'


def _drawer_btn(item_id, name) -> str:
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        return ""
    return (f'<button type="button" class="dr-open" data-iid="{item_id}" aria-haspopup="dialog" aria-controls="drawer" '
            f'aria-label="Item details: {esc(name)}" title="Price history &amp; full math">⤢</button>')


def strategy_winrate_chip(stats: dict | None, strategy: str) -> str:
    """Scorecard hit rate for a strategy, e.g. 'Flips win 65% (24/37) · ROI +67.7%'."""
    st = (stats or {}).get(strategy) or {}
    hits, misses = int(st.get("hits") or 0), int(st.get("misses") or 0)
    if hits + misses == 0:
        return _na(f"{strategy} win rate", f"{int(st.get('graded') or 0)} hit/miss graded")
    roi = st.get("realized_roi_pct")
    roi_txt = f" · ROI {roi:+.1f}%" if isinstance(roi, (int, float)) else " · ROI n/a"
    title = (
        f"Scorecard {strategy}: {hits} hits / {misses} misses / {st.get('expired', 0)} expired / {st.get('open', 0)} open. "
        f"Realized ROI = mean graded net ROI after 5% cut (n={st.get('roi_n', 0)}, {st.get('roi_excluded', 0)} outliers excluded)."
    )
    return _chip(f"{esc(strategy)} win {st['win_rate_pct']:.0f}% ({hits}/{hits + misses}){esc(roi_txt)}", "ev-wr", title)


def _evidence_chips(r: dict) -> list[str]:
    chips: list[str] = []
    cur, ref = r.get("cur"), r.get("med14") if r.get("med14") is not None else r.get("med7")
    ref_lbl, ref_n = ("14d", r.get("n14")) if r.get("med14") is not None else ("7d", r.get("n7"))
    if cur is not None and ref is not None:
        pv = r.get("pct_vs_med")
        z = r.get("z")
        z_txt = f", z {z:+.1f}" if isinstance(z, (int, float)) else ""
        chips.append(_chip(f"Now <b>{_g(cur)}</b> vs {ref_lbl} med {_g(ref)} (<span class=\"{tone(-(pv or 0))}\">{esc(fmt_pct(pv))}</span>{esc(z_txt)}, n={esc(ref_n)})"))
    else:
        chips.append(_na("Now vs median", f"now {'—' if cur is None else fmt_gold(cur)}, n={r.get('n14', 0)} days"))
    tr = r.get("trend") or {}
    if isinstance(tr.get("slope_pct_d"), (int, float)):
        chips.append(_chip(f"Trend <b class=\"{tone(tr['slope_pct_d'])}\">{tr['slope_pct_d']:+.2f}%/d</b> (R² {tr.get('r2', 0):.2f}, n={tr.get('n')})"))
    else:
        chips.append(_na("Trend", f"n={tr.get('n', 0)} days"))
    it = r.get("intraday") or {}
    late, prime = it.get("late") or {}, it.get("prime") or {}
    if isinstance(it.get("late_vs_prime_pct"), (int, float)):
        lbl = "prime" if prime.get("label") == "5–10 PM" else esc(prime.get("label") or "prime")
        src = INTRADAY_SRC_SHORT.get(it.get("src"), "Forever AH hourly")
        chips.append(_chip(
            f"Night vs {lbl} <b class=\"{tone(-it['late_vs_prime_pct'])}\">{it['late_vs_prime_pct']:+.1f}%</b> (n={late.get('n')}/{prime.get('n')})",
            title=f"Late night 10 PM–2 AM CT avg {fmt_gold(late.get('avg'))} vs {prime.get('label')} CT avg {fmt_gold(prime.get('avg'))} · source: {src}",
        ))
    else:
        chips.append(_na("Night vs prime", f"n={late.get('n', 0)}/{prime.get('n', 0)}"))
    liq = r.get("liq") or {}
    if isinstance(liq.get("score"), (int, float)):
        spd = liq.get("sold_per_day")
        spd_txt = f" · {spd:,.0f} sold/d" if isinstance(spd, (int, float)) else " · sold/d n/a"
        chips.append(_chip(f"Liquidity <b>{liq['score']}</b>/100 ({esc(liq.get('auctions'))} auc · {esc(liq.get('qty'))} qty{esc(spd_txt)})"))
    else:
        chips.append(_na("Liquidity", "no live listing"))
    tg = r.get("targets") or {}
    if tg.get("sell") is not None:
        net = tg.get("net")
        chips.append(_chip(
            f"Buy ≤ <b>{_g(tg.get('buy'))}</b> → Sell <b>{_g(tg.get('sell'))}</b> = <b class=\"{tone(net)}\">{esc(fmt_gold(net, signed=True))}</b>/u net after 5% cut",
            "ev-tgt",
            f"sell = min(7d med, 14d med, now median); buy cap = sell × 0.95 / 1.10 = {fmt_gold(tg.get('buy_cap'))}; ROI {fmt_pct(tg.get('roi_pct'))}",
        ))
    else:
        chips.append(_na("Buy/sell targets", f"n={r.get('n7', 0)} days in 7d"))
    ci, ccls = CONF_BAND_CLS.get(r.get("conf_band") or "low", CONF_BAND_CLS["low"])
    agree = r.get("agree") or [0, 0]
    chips.append(f'<span class="badge {ccls}" title="Confidence 0–100 · signals agreeing {agree[0]}/{agree[1]}">{ci} Conf {esc(r.get("conf"))}</span>')
    return chips


def _ev_row(label: str, value: str) -> str:
    return f"<div><dt>{esc(label)}</dt><dd>{value}</dd></div>"


def _gn(v, n) -> str:
    return f"{_g(v)} <span class=\"muted\">(n={esc(n)})</span>" if v is not None else f'<span class="muted">insufficient data (n={esc(n)})</span>'


def _evidence_details(r: dict, stats: dict | None) -> str:
    rows: list[str] = []
    rows.append(_ev_row("Median 7d / 14d", f"{_gn(r.get('med7'), r.get('n7'))} · {_gn(r.get('med14'), r.get('n14'))}"))
    rows.append(_ev_row("SMA 7d / 14d", f"{_gn(r.get('sma7'), r.get('n7'))} · {_gn(r.get('sma14'), r.get('n14'))}"))
    rows.append(_ev_row("EMA 7 / 14", f"{_gn(r.get('ema7'), r.get('n_ema'))} · {_gn(r.get('ema14'), r.get('n_ema'))}"))
    bb = r.get("bb")
    z = r.get("z")
    bb_txt = (
        f"{_g(bb['lo'])} – {_g(bb['hi'])} <span class=\"muted\">(SMA{bb['win']} ± 2σ, n={bb['n']})</span>"
        if isinstance(bb, dict) else f'<span class="muted">insufficient data (n={esc(r.get("n14", 0))})</span>'
    )
    rows.append(_ev_row("Bands / z-score", bb_txt + (f" · z {z:+.2f}" if isinstance(z, (int, float)) else "")))
    vol = r.get("vol") or {}
    rows.append(_ev_row("Volatility", f"{vol['pct']:.1f}% daily <span class=\"muted\">(n={vol.get('n')} returns)</span>" if isinstance(vol.get("pct"), (int, float)) else f'<span class="muted">insufficient data (n={esc(vol.get("n", 0))} returns)</span>'))
    it = r.get("intraday") or {}
    src = INTRADAY_SRC_LONG.get(it.get("src"), "none yet")
    win_txt = " · ".join(
        f"{lbl} {_gn((it.get(k) or {}).get('avg'), (it.get(k) or {}).get('n', 0))}"
        for k, lbl in (("late", "10 PM–2 AM"), ("prime", (it.get("prime") or {}).get("label") or "5–10 PM"), ("morning", "8 AM–12 PM"))
    )
    rows.append(_ev_row("Intraday CT", f"{win_txt} <span class=\"muted\">· {esc(src)}</span>"))
    rs = r.get("reset") or {}
    rows.append(_ev_row(
        "Tue 9 AM CT reset",
        f"<b class=\"{tone(rs['pct'])}\">{rs['pct']:+.1f}%</b> 24h after vs before <span class=\"muted\">({rs.get('weeks')} reset(s), n={rs.get('n_pre')}/{rs.get('n_post')})</span>"
        if isinstance(rs.get("pct"), (int, float)) else f'<span class="muted">insufficient data (0 resets with n≥2 per side; n={esc(rs.get("n_pre", 0))}/{esc(rs.get("n_post", 0))})</span>',
    ))
    liq = r.get("liq") or {}
    wall = liq.get("wall_pct")
    rows.append(_ev_row(
        "Depth / wall",
        f"{esc(liq.get('q5') if liq.get('q5') is not None else '—')} within 5% of min"
        + (f" ({wall:.0f}% of supply)" if isinstance(wall, (int, float)) else "")
        + f" · {esc(liq.get('q15') if liq.get('q15') is not None else '—')} within 15%",
    ))
    tg = r.get("targets") or {}
    if tg.get("sell") is not None:
        rows.append(_ev_row("Targets", f"buy cap {_g(tg.get('buy_cap'))} · ROI {esc(fmt_pct(tg.get('roi_pct')))} · {'buy now (min ≤ cap)' if tg.get('buy_now') else 'wait for dip to cap'}"))
    sig = r.get("signals") or {}
    sig_txt = " ".join(
        f'<span class="{"pos" if v else "neg" if v is False else "muted"}">{"✓" if v else "✗" if v is False else "–"} {esc(SIGNAL_LABEL.get(k, k))}</span>'
        for k, v in sig.items()
    )
    agree = r.get("agree") or [0, 0]
    rows.append(_ev_row("Signals", f"{sig_txt} <span class=\"muted\">({agree[0]}/{agree[1]} agree)</span>"))
    _score, _band, parts = quant_engine.confidence_from_record(r, stats)
    parts_txt = " · ".join(f"{esc(CONF_PART_LABEL[k])} {v:g}/{quant_engine.CONF_WEIGHTS[k]}" for k, v in parts.items())
    rows.append(_ev_row("Confidence", f"<b>{esc(r.get('conf'))}</b>/100 = {parts_txt}"))
    rows.append(_ev_row("Data", f"{esc(r.get('days'))} days observed · {esc(r.get('runs'))} per-run snapshots · {esc(r.get('obs'))} obs in 14d"))
    return f'<dl class="ev-grid">{"".join(rows)}</dl>'


def evidence_body(r: dict | None, stats: dict | None, lazy_id: int | None = None) -> str:
    """Evidence block for one quant record with a win-rate placeholder (filled per section strategy).

    lazy_id (the record's item id) ships only the summary chips; the page JS fills the identical detail grid from the quant
    payload ("qx") on first expand, so ~20 server-rendered cards don't each carry ~2 KB of markup."""
    if not isinstance(r, dict):
        return '<div class="ev ev-none">Evidence: insufficient data (no quant record for this item yet)</div>'
    if isinstance(lazy_id, int) and not isinstance(lazy_id, bool):
        return (
            f'<details class="ev" data-ev-iid="{lazy_id}"><summary>{"".join(_evidence_chips(r))}{EV_WR_TOKEN}</summary>'
            '<dl class="ev-grid"><div><dd class="muted">Loading evidence…</dd></div></dl></details>'
        )
    return (
        f'<details class="ev"><summary>{"".join(_evidence_chips(r))}{EV_WR_TOKEN}</summary>'
        f"{_evidence_details(r, stats)}</details>"
    )


# Compact quant payload for the JS-rendered tables (Full-AH, Crafts): one value array per item in this
# field order; JS rebuilds the same nested record shape and renders it with evidenceHTML() (a mirror of
# evidence_body), so ~300 rows cost ~80 KB instead of ~1 MB of pre-rendered HTML.
QUANT_FIELDS = (
    "cur", "med7", "n7", "med14", "n14", "sma7", "sma14", "ema7", "ema14", "n_ema", "pct_vs_med", "z",
    "trend.slope_pct_d", "trend.r2", "trend.n", "vol.pct", "vol.n", "bb.lo", "bb.hi", "bb.win", "bb.n",
    "intraday.src", "intraday.late.avg", "intraday.late.n", "intraday.prime.avg", "intraday.prime.n",
    "intraday.prime.label", "intraday.morning.avg", "intraday.morning.n", "intraday.late_vs_prime_pct",
    "reset.pct", "reset.weeks", "reset.n_pre", "reset.n_post",
    "liq.score", "liq.auctions", "liq.qty", "liq.q5", "liq.q15", "liq.wall_pct", "liq.sold_per_day",
    "targets.buy", "targets.sell", "targets.buy_cap", "targets.net", "targets.roi_pct", "targets.buy_now",
    "signals", "agree", "conf", "conf_band", "days", "runs", "obs", "conf_parts",
    "strategy", "bb.mid", "span_d",
)


SIGNAL_STATE = {True: "1", False: "0", None: "-"}


def encode_signals(sig: dict | None) -> str:
    """{"value": True, "trend": None} -> "value:1,trend:-" (a handful of distinct strings across all items,
    so the payload packer dictionary-encodes the column); decoded by quantRec() in the page JS."""
    return ",".join(f"{k}:{SIGNAL_STATE.get(v, '-')}" for k, v in (sig or {}).items())


def slim_quant(r: dict, stats: dict | None) -> list:
    rec = dict(r)
    rec["conf_parts"] = list(quant_engine.confidence_from_record(r, stats)[2].values())
    rec["signals"] = encode_signals(r.get("signals"))
    out = []
    for path in QUANT_FIELDS:
        v = rec
        for key in path.split("."):
            v = v.get(key) if isinstance(v, dict) else None
        out.append(v)
    return out


def render_evidence(r: dict | None, stats: dict | None, strategy: str | None = None, lazy_id: int | None = None) -> str:
    strat = strategy or (r or {}).get("strategy") or "Other"
    return evidence_body(r, stats, lazy_id).replace(EV_WR_TOKEN, strategy_winrate_chip(stats, strat))


BUDGET_PILLS_G = (50, 100, 250, 500, 0)  # 0 = All
DEFAULT_BUDGET_G = 250  # the player's current gold


def render_budget_bar() -> str:
    pills = "".join(
        f'<button type="button" role="radio" data-budget="{g}" aria-checked="{"true" if g == DEFAULT_BUDGET_G else "false"}"'
        f'{" class=\"active\"" if g == DEFAULT_BUDGET_G else ""}>{f"≤ {g}g" if g else "All"}</button>'
        for g in BUDGET_PILLS_G
    )
    return f"""<div class="budget-bar" id="budget-bar">
  <span class="budget-lbl" id="budget-lbl">Budget</span>
  <div class="seg-toggle" role="radiogroup" aria-labelledby="budget-lbl">{pills}</div>
  <span class="muted small" title="Rows whose required buy cost exceeds the budget are hidden. Per unit: Opportunity Radar (price), Full-AH Scanner (min buyout), Flip Candidates (buy-below). Per suggested quantity / lot: Overnight (qty × buy max = max spend), Crafting (mat cost of one craft), Live Deals (whole-lot buyout). Rows with no known cost always show.">Hides rows whose required buy cost is over budget · per unit (radar, scanner, flips) · per suggested qty/lot (overnight max spend, craft mat cost, deal buyout) ⓘ</span>
</div>"""


def render_drawer() -> str:
    return """
<div class="drawer-scrim" id="drawer-scrim" hidden></div>
<aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-labelledby="dr-title" hidden tabindex="-1">
  <div class="drawer-head">
    <div><h2 id="dr-title">Item</h2><p class="muted small" id="dr-sub"></p></div>
    <button type="button" class="btn icon-btn" id="dr-close" aria-label="Close item details (Esc)">✕</button>
  </div>
  <div id="dr-body"></div>
</aside>"""


def _hl_fact(rec: dict | None) -> str:
    """Compact quant evidence line for a highlight row (observed numbers with n, or insufficient data)."""
    if not isinstance(rec, dict):
        return '<span class="ev-na">quant: insufficient data (no record)</span>'
    parts = []
    ref, lbl, n = (rec.get("med14"), "14d", rec.get("n14")) if rec.get("med14") is not None else (rec.get("med7"), "7d", rec.get("n7"))
    parts.append(f"{lbl} med {esc(fmt_gold(ref))} (n={esc(n)})" if ref is not None else f"median: insufficient data (n={esc(rec.get('n7') or 0)})")
    tr = rec.get("trend") or {}
    parts.append(f"trend {tr['slope_pct_d']:+.2f}%/d (R² {tr.get('r2') or 0:.2f}, n={tr.get('n')})" if isinstance(tr.get("slope_pct_d"), (int, float))
                 else f"trend: insufficient data (n={tr.get('n', 0)})")
    ci, ccls = CONF_BAND_CLS.get(rec.get("conf_band") or "low", CONF_BAND_CLS["low"])
    return f'{esc(" · ".join(parts))} <span class="badge {ccls}">{ci} Conf {esc(rec.get("conf"))}</span>'


def _hourly_age_note(cm: dict | None) -> str:
    """' · hourly fetched 3.2h ago (cached)' for a Forever AH hourly cycle metric with a known fetch time."""
    if not isinstance(cm, dict) or cm.get("resolution") != "hour" or not cm.get("fetched_at"):
        return ""
    age = cm.get("cache_age_h")
    if cm.get("source") == "forever_ah_hourly_cached" and isinstance(age, (int, float)):
        return f" · hourly fetched {age:.1f}h ago (cached, {cm['fetched_at']})"
    return f" · hourly fetched this run ({cm['fetched_at']})"


def render_highlights(d: dict) -> str:
    q = _quant(d)
    q_items = q.get("items") or {}
    craft_cards = []
    for prof in highlights.crafting_arbitrage(d, q_items):
        rows = []
        for r in prof["rows"]:
            rows.append(
                f'<li{_drawer_attrs(r["item_id"], r["name"]) if r["has_quant"] else ""}{_cost_attr(r["cost"])}>'
                f'<div class="hl-row"><b>{esc(r["recipe"])}</b>{_drawer_btn(r["item_id"], r["name"]) if r["has_quant"] else ""}'
                f'<span class="hl-net pos">{esc(fmt_gold(r["profit"], signed=True))}</span></div>'
                f'<div class="reag">mats {esc(fmt_gold(r["cost"]))} → value {esc(fmt_gold(r["value"]))} × 0.95 · ROI {r["roi_pct"]:+.1f}% · {r["spd"]:g} sold/day</div>'
                f'<div class="reag">{_hl_fact(q_items.get(str(r["item_id"])) if r["item_id"] else None)}</div></li>'
            )
        body = f'<ol class="hl-list">{"".join(rows)}</ol>' if rows else (
            f'<p class="empty">No profitable {esc(prof["prof"])} recipe selling ≥{highlights.MIN_CRAFT_SOLD_PER_DAY:g}/day in this snapshot '
            f'({prof["n_profitable"]} profitable of {prof["n_rows"]} complete rows).</p>')
        craft_cards.append(
            f'<div class="hl-sub"><h4>{esc(prof["prof"])} {prof["skill"]} <span class="muted small">· {prof["n_profitable"]} profitable of {prof["n_rows"]}</span></h4>{body}</div>'
        )
    cons = highlights.raid_consumables(q_items)
    c_rows = []

    def win_cell(avg, n) -> str:
        return (f'{esc(fmt_gold(avg))} <span class="muted">(n={n})</span>' if avg is not None
                else f'<span class="ev-na">insufficient data (n={n})</span>')

    cycles = d.get("cycle_metrics") or {}
    for c in cons:
        if c["verdict"]:
            win = (f'<span class="pos">Buy</span> {esc(c["buy_window"])} → <span class="info-txt">sell/use</span> {esc(c["sell_window"])}'
                   f'<div class="reag">spread {c["spread_pct"]:+.1f}% vs {highlights.CUT_BREAKEVEN_PCT:g}% cut breakeven: {esc(c["verdict"])}</div>')
        else:
            win = f'<span class="ev-na">not enough samples ({c["late_n"]}/{c["prime_n"]})</span>'
        if c["src"]:
            win += f'<div class="reag muted">source: {esc(INTRADAY_SRC_LONG.get(c["src"], c["src"]))}{esc(_hourly_age_note(cycles.get(str(c["item_id"]))))}</div>'
        c_rows.append(
            f'<tr{_drawer_attrs(c["item_id"], c["name"])}{_cost_attr(c["cur"])}><td><b>{esc(c["name"])}</b>{_drawer_btn(c["item_id"], c["name"])}'
            f'<div class="reag">{esc(c["role"])}</div></td><td class="num"{_v(c["cur"])}>{esc(fmt_gold(c["cur"]))}</td>'
            f'<td class="num">{win_cell(c["late_avg"], c["late_n"])}</td><td class="num">{win_cell(c["prime_avg"], c["prime_n"])}</td>'
            f'<td class="small">{win}</td></tr>'
        )
    missing = highlights.missing_raid_consumables(q_items)
    miss_txt = f'<p class="muted small">Not observed on this AH: {esc(", ".join(missing))}.</p>' if missing else ""
    rule = (f'<p class="muted small">A window needs ≥{quant_engine.HOURLY_MIN_PER_WINDOW} Forever AH 14-day hourly samples or '
            f'≥{quant_engine.RUNS_MIN_PER_WINDOW} of our scans in both the late-night and prime-time CT windows; when both exist they are '
            'blended, each source weighted by its smaller window count. Hourly histories are reused for up to '
            '24h (fetch time shown).</p>')
    cons_body = (
        '<div class="tbl-wrap"><table class="data sortable static-sort hl-table"><thead><tr><th>Consumable</th><th class="num">Now (min)</th>'
        '<th class="num">Late night 10 PM–2 AM CT</th><th class="num">Prime 5–10 PM CT</th><th>Window</th></tr></thead>'
        f'<tbody>{"".join(c_rows)}</tbody></table></div>{rule}'
        if c_rows else '<p class="empty">insufficient data (n=0): none of the caster consumables has observations yet.</p>'
    )
    return f"""
<section id="highlights" aria-labelledby="highlights-h">
  <div class="sec-head"><h2 id="highlights-h">Highlights</h2><p>From observed data only · net after the 5% AH cut · ⤢ opens price history &amp; the full math.</p></div>
  <div class="hl-grid">
    <div class="card hl-card">
      <h3 class="card-h">⚗ Alchemy 300 / Tailoring 240 crafting arbitrage</h3>
      <p class="muted small">Best net profit per craft (Forever AH market value × 0.95 − mats) among outputs selling ≥{highlights.MIN_CRAFT_SOLD_PER_DAY:g}/day. Verify you know the recipe at your skill.</p>
      <div class="budget-note muted small" data-for="hl-craft"></div>
      <div class="hl-split" data-budget="hl-craft">{"".join(craft_cards)}</div>
    </div>
    <div class="card hl-card">
      <h3 class="card-h">☾ Shadow Priest raid-night consumable cycle</h3>
      <p class="muted small">Caster flasks, elixirs, potions, runes, oils and food: observed late-night vs prime-time CT minimum buyouts with sample counts. Windows are suggested only when both sides have enough samples; a night→prime flip must beat the 5% cut.</p>
      <div class="budget-note muted small" data-for="hl-cons"></div>
      <div data-budget="hl-cons">{cons_body}</div>
      {miss_txt}
    </div>
  </div>
</section>"""


def render_watchlist(d: dict) -> str:
    q = _quant(d)
    stats = q.get("strategies") or {}
    cards = []
    for t in d.get("tracked_items") or []:
        if not isinstance(t, dict):
            continue
        rec = quant_lookup(q, t.get("item_id"), t.get("name"))
        cat = MARKET_CAT_LABEL.get(t.get("category") or "other", "Other")
        dr_id = t.get("item_id") if isinstance(t.get("item_id"), int) else None
        cards.append(
            f'<article class="wl-item"{_drawer_attrs(dr_id, t.get("name"))}><div class="wl-head"><b>{esc(t.get("name"))}</b>'
            f'<span class="wl-tags">{_drawer_btn(dr_id, t.get("name"))}<span class="prof-tag">{esc(cat)}</span></span></div>{render_evidence(rec, stats, lazy_id=quant_key(q, t.get("item_id"), t.get("name")))}</article>'
        )
    body = "".join(cards) or '<p class="empty">No tracked items in this snapshot.</p>'
    meta = (
        f"History {q.get('history_days', 0)}d daily rollups + {q.get('runs_available', 0)} per-run snapshots · "
        f"anchor {q.get('anchor_date') or '—'}"
    )
    return f"""
<section id="watchlist" aria-labelledby="watchlist-h">
  <div class="sec-head"><h2 id="watchlist-h">Tracked Watchlist — Factual Evidence</h2><p>Deterministic quant signals from observed snapshots only (no estimates). Tap the evidence line for medians, SMA/EMA, bands, volatility, intraday CT windows, reset momentum and the confidence breakdown; ⤢ (or the card) opens the price-history drawer. {esc(meta)}</p></div>
  <div class="card"><div class="wl-grid">{body}</div></div>
</section>"""


def render_overnight(d: dict, a: dict) -> str:
    oc = d.get("overnight_candidates") if isinstance(d.get("overnight_candidates"), dict) else {}
    oc_stats = oc.get("stats") if isinstance(oc.get("stats"), dict) else {}
    a_picks = a.get("overnight_buy_before_bed") if isinstance(a.get("overnight_buy_before_bed"), list) else []
    oc_picks = oc.get("candidates") if isinstance(oc.get("candidates"), list) else []

    if a_picks:
        raw_picks = a_picks
        is_gemini = str(a.get("overnight_source") or "gemini").lower() == "gemini"
        gem_lbl = "Gemini screen+audit" if a.get("analysis_mode") == "single_pass_audit" else "Gemini two-pass"
        badge_txt = gem_lbl if is_gemini else "Heuristic fallback"
        badge_cls = "good" if is_gemini else "warning"
    elif oc_picks:
        raw_picks = oc_picks
        badge_txt = "Heuristic fallback"
        badge_cls = "warning"
    else:
        raw_picks = []
        badge_txt = "Heuristic fallback" if str(a.get("overnight_source") or "").lower() == "heuristic" else "Awaiting scan"
        badge_cls = "neutral"

    a_traps = a.get("overnight_rejected_traps") if isinstance(a.get("overnight_rejected_traps"), list) else []
    oc_traps = oc.get("rejected") if isinstance(oc.get("rejected"), list) else []
    traps = (a_traps or oc_traps)[:6]

    as_of = d.get("as_of_ct") or oc.get("generated_at_ct") or d.get("generated_at_ct") or "—"
    buy_win = oc.get("buy_window_ct") or "10:00 PM–2:00 AM CT"
    sell_win = oc.get("sell_window_ct") or "Morning/Prime 10 AM–7 PM CT (Tue 9:00 AM CT reset)"
    bankroll_raw = oc.get("bankroll_g")
    bankroll = (
        float(bankroll_raw)
        if isinstance(bankroll_raw, (int, float)) and not isinstance(bankroll_raw, bool) and bankroll_raw > 0
        else 250.0
    )
    alloc_raw = oc_stats.get("overnight_allocation_g")
    allocation_g = (
        float(alloc_raw)
        if isinstance(alloc_raw, (int, float)) and not isinstance(alloc_raw, bool) and alloc_raw > 0
        else round(bankroll * 0.60, 2)
    )

    q_on = _quant(d)
    picks: list[dict] = []
    running_spend = 0.0
    for r in raw_picks:
        if not isinstance(r, dict):
            continue
        bud = r.get("max_budget_g")
        if not isinstance(bud, (int, float)) or isinstance(bud, bool) or bud < 0:
            buy_v = r.get("buy_max_g")
            qty_v = r.get("suggested_qty")
            bud = (
                float(buy_v) * float(qty_v)
                if (isinstance(buy_v, (int, float)) and not isinstance(buy_v, bool)
                    and isinstance(qty_v, (int, float)) and not isinstance(qty_v, bool))
                else 0.0
            )
        bud_f = float(bud)
        if running_spend + bud_f <= allocation_g + 1e-9:
            picks.append(r)
            running_spend = round(running_spend + bud_f, 2)
        if len(picks) >= 8:
            break

    if picks:
        total_spend = sum(float(r.get("max_budget_g") or 0) for r in picks if isinstance(r, dict))
        total_net = sum(float(r.get("est_net_profit_g") or 0) for r in picks if isinstance(r, dict))
        rows_html = []
        for r in picks:
            if not isinstance(r, dict):
                continue
            name = r.get("item_name") or r.get("name") or "Unknown"
            iid = r.get("item_id")
            id_tag = f' <span class="muted small">#{esc(iid)}</span>' if isinstance(iid, int) else ""
            conf = str(r.get("confidence") or "medium").lower()
            ci, ccls = CONF_META.get(conf, CONF_META["medium"])
            qty = r.get("suggested_qty")
            qty_txt = f"×{int(qty):,}" if isinstance(qty, (int, float)) else "—"
            budget_txt = _fmt_g_num(r.get("max_budget_g"))
            buy_txt = _fmt_g_num(r.get("buy_max_g"))
            sell_txt = _fmt_g_num(r.get("relist_target_g"))
            net_val = r.get("est_net_profit_g")
            net_txt = _fmt_g_num(net_val, signed=True)
            roi_val = r.get("est_net_roi_pct")
            roi_sub = f'<div class="reag">{fmt_pct(roi_val)} ROI</div>' if isinstance(roi_val, (int, float)) else ""
            dur = str(r.get("relist_duration") or "12h")
            swin = r.get("best_sell_window_ct") or sell_win
            reason = r.get("reason") or "—"
            rec_on = quant_lookup(q_on, iid, name)
            dr_id = quant_key(q_on, iid, name) or (iid if isinstance(iid, int) else None)
            ev_html = render_evidence(rec_on, q_on.get("strategies"), "Overnight", lazy_id=quant_key(q_on, iid, name))
            # Budget filter: an overnight pick needs its whole suggested quantity -> cost = max spend (copper)
            cost_attr = _cost_attr(_g_to_copper(r.get("max_budget_g")))
            rows_html.append(
                f"""<tr class="has-ev"{_drawer_attrs(dr_id, name)}{cost_attr}>
  <td data-label="Item"><div class="on-val"><b>{esc(name)}</b>{id_tag}{_drawer_btn(dr_id, name)}<div class="reag"><span class="badge {ccls}">{ci} {esc(conf.title())}</span></div></div></td>
  <td data-label="Buy Max (g)" class="num"{_v(r.get("buy_max_g"))}>{esc(buy_txt)}</td>
  <td data-label="Target Relist (g)" class="num"{_v(r.get("relist_target_g"))}>{esc(sell_txt)}</td>
  <td data-label="Qty / Max Spend" class="num"{_v(r.get("max_budget_g"))}><div class="on-val">{esc(qty_txt)}<div class="reag">{esc(budget_txt)} max</div></div></td>
  <td data-label="Est. Net Profit" class="num {tone(net_val)}"{_v(net_val)}><div class="on-val"><b>{esc(net_txt)}</b>{roi_sub}</div></td>
  <td data-label="Relist Timer" class="num"><span class="prof-tag">{esc(dur)}</span></td>
  <td data-label="Best Sell Window (CT)" class="small">{esc(swin)}</td>
  <td data-label="Why / Risk" class="small on-why">{esc(reason)}</td>
</tr>
<tr class="ev-row"><td colspan="8" data-label="Evidence">{ev_html}</td></tr>"""
            )
        body_html = f"""
    <div class="on-totals">
      <span>Total max spend: <b>{esc(_fmt_g_num(total_spend))}</b> <span class="muted small">(overnight allocation {esc(_fmt_cap_g(allocation_g))} of {esc(_fmt_cap_g(bankroll))} bankroll)</span></span>
      <span>Total est. net profit (after 5% cut): <b class="{tone(total_net)}">{esc(_fmt_g_num(total_net, signed=True))}</b></span>
      <span class="budget-note muted small" data-for="overnight"></span>
    </div>
    <div class="tbl-wrap">
      <table class="data on-table sortable static-sort" data-budget="overnight">
        <thead><tr>
          <th>Item</th>
          <th class="num">Buy Max (g)</th>
          <th class="num">Target Relist (g)</th>
          <th class="num">Qty / Max Spend</th>
          <th class="num">Est. Net Profit (after 5% cut)</th>
          <th class="num">Relist Timer</th>
          <th>Best Sell Window (CT)</th>
          <th>Why / Risk</th>
        </tr></thead>
        <tbody>{"".join(rows_html)}</tbody>
      </table>
    </div>"""
    else:
        body_html = (
            '<p class="empty">No overnight picks passed liquidity, margin (5% cut), and bankroll checks for this snapshot. '
            'Run the next scheduled 11:30 PM CT fetch or Gemini brief to refresh.</p>'
        )

    traps_html = ""
    if traps:
        t_items = []
        for t in traps:
            if not isinstance(t, dict) or not (t.get("item_name") or t.get("name")):
                continue
            t_items.append(
                f'<li><b>{esc(t.get("item_name") or t.get("name"))}</b>: {esc(t.get("reason") or t.get("flag") or "excluded")}</li>'
            )
        if t_items:
            traps_html = f'<div class="on-traps"><h4>⚠ Screened-Out Overnight Traps</h4><ul>{"".join(t_items)}</ul></div>'

    return f"""
<section id="overnight" aria-labelledby="overnight-h">
  <div class="sec-head">
    <h2 id="overnight-h">Overnight Buy-Before-Bed (Central Time)</h2>
    <p>Late-night dips sized for a ~{esc(_fmt_cap_g(bankroll))} bankroll · relist into morning/prime or Tue 9:00 AM CT reset after 5% AH cut.</p>
  </div>
  <div class="card on-card">
    <div class="on-meta">
      <div><span class="on-lbl">Snapshot (CT)</span><b>{esc(as_of)}</b></div>
      <div><span class="on-lbl">Buy Window</span><b>{esc(buy_win)}</b></div>
      <div><span class="on-lbl">Next Sell Window</span><b>{esc(sell_win)}</b></div>
      <div class="on-src"><span class="badge {badge_cls}">● {esc(badge_txt)}</span></div>
    </div>
    {body_html}
    {traps_html}
  </div>
</section>"""


def render_actions(a: dict) -> str:
    cards = []
    for i, x in enumerate(a.get("top_actions") or [], 1):
        cat = (x.get("category") or "craft").lower()
        conf = (x.get("confidence") or "").lower()
        conf_badge = ""
        if conf in CONF_META:
            ci, ccls = CONF_META[conf]
            conf_badge = f'<span class="badge {ccls}">{ci} {esc(conf.title())}</span>'
        max_buy = x.get("max_buy") or x.get("buy_target") or "—"
        target_sell = x.get("target_sell") or x.get("sell_target") or "—"
        buy_win = x.get("buy_window") or ""
        sell_win = x.get("sell_window") or x.get("posting_window") or "—"
        hold = x.get("hold_time") or ""
        win_extra = f'<div><dt>Buy window</dt><dd>{esc(buy_win)}</dd></div>' if buy_win else ""
        hold_extra = f'<div><dt>Hold time</dt><dd>{esc(hold)}</dd></div>' if hold else ""
        cards.append(
            f"""<article class="action cat-{esc(cat)}">
  <div class="action-top">
    <span class="rank">#{i}</span>
    <span class="action-badges">{conf_badge}<span class="cat">{CATEGORY_ICON.get(cat, "•")} {esc(cat.title())}</span></span>
  </div>
  <h3>{esc(x.get("title"))}</h3>
  <p class="profit-label">Expected net profit (after 5% cut)</p>
  <p class="profit">{esc(x.get("expected_profit"))}</p>
  <dl class="facts">
    <div><dt>Max buy</dt><dd>{esc(max_buy)}</dd></div>
    <div><dt>Target sell</dt><dd>{esc(target_sell)}</dd></div>
    <div><dt>Batch size</dt><dd>{esc(x.get("batch_size"))}</dd></div>
    {hold_extra}
    {win_extra}
    <div><dt>Sell window</dt><dd>{esc(sell_win)}</dd></div>
  </dl>
  <p class="roi">💡 {esc(x.get("roi_note"))}</p>
</article>"""
        )
    body = "".join(cards) or '<p class="empty">No plays in the current brief.</p>'
    return f"""
<section id="plays" aria-labelledby="plays-h">
  <div class="sec-head"><h2 id="plays-h">Audited High-Conviction Plays</h2><p>Gemini screens the full market, then stress-tests liquidity, trends, and 5% AH cut. NA reset: Tue 9:00 AM CT · peak 7 PM – 1 AM CT.</p></div>
  <div class="actions">{body}</div>
</section>"""


def render_full_ah_scanner(d: dict) -> str:
    fah = d.get("full_ah") or {}
    if not isinstance(fah, dict) or not fah.get("enabled"):
        reason = fah.get("fallback_reason") if isinstance(fah, dict) else None
        fb_note = (
            f'<p class="muted small" style="margin-top:8px">Last Battle.net attempt fell back cleanly to Forever AH v2 ({esc(reason)}).</p>'
            if reason
            else ""
        )
        return f"""
<section id="full-ah" aria-labelledby="full-ah-h">
  <div class="sec-head"><h2 id="full-ah-h">Full-AH Opportunity Scanner</h2><p>Blizzard Battle.net ruleset-based bulk scan (regular auctions + commodities) for US PvE Alliance (us-111).</p></div>
  <div class="card full-ah-ready">
    <div class="ready-row">
      <span class="badge warning">◆ Standby · Battle.net Full-AH Ready</span>
      <p>Adding <code>BNET_CLIENT_ID</code> and <code>BNET_CLIENT_SECRET</code> repository secrets activates <b>100% full-AH coverage</b> across all ~5,000–10,000+ listed items — unlocking underpriced snipes, thin-supply resets, high-velocity commodity flips, buyout-wall trap detection, and rolling 30-day gzipped history alongside Forever AH's 7-profession crafts and 14-day hourly cycles.</p>
    </div>
    {fb_note}
  </div>
</section>"""

    counts = fah.get("opportunity_counts") or {}
    stats = [
        ("Unique Items", f"{int(fah.get('total_unique_items') or 0):,}", "info-txt"),
        ("Live Auctions", f"{int(fah.get('total_live_auctions') or 0):,}", ""),
        ("Units Listed", f"{int(fah.get('total_units_listed') or 0):,}", ""),
        ("Reg / Comm", f"{int(fah.get('regular_auctions') or 0):,} / {int(fah.get('commodity_auctions') or 0):,}", ""),
        ("Snipes", str(counts.get("underpriced_snipes", 0)), "pos"),
        ("Resets / Flips", f"{counts.get('thin_supply_resets', 0)} / {counts.get('high_velocity_flips', 0)}", ""),
        ("Wall Traps", str(counts.get("buyout_wall_traps", 0)), "neg" if counts.get("buyout_wall_traps", 0) else ""),
        ("History Days", f"{int(fah.get('history_days_count') or 0)}d / 30d", ""),
    ]
    stat_html = "".join(
        f'<div class="sc-stat"><span class="sc-lbl">{esc(lbl)}</span><b class="sc-val sc-val-sm {cls}">{esc(val)}</b></div>'
        for lbl, val, cls in stats
    )
    meta_line = (
        f"Ruleset {fah.get('ruleset_id')} ({fah.get('ruleset_name')}) · "
        f"House {fah.get('house_id')} ({fah.get('house_name')}) · "
        f"Last-Modified: {fah.get('last_modified') or 'n/a'} · "
        f"Catalog: {int(fah.get('catalog_items_count') or 0):,} items"
    )
    return f"""
<section id="full-ah" aria-labelledby="full-ah-h">
  <div class="sec-head"><h2 id="full-ah-h">Full-AH Opportunity Scanner</h2><p>100% live Blizzard Battle.net AH scan (regular + commodities) · {esc(meta_line)}</p></div>
  <div class="card">
    <div class="fah-grid">{stat_html}</div>
    <div class="toolbar">
      <div class="seg-toggle" role="tablist" id="fah-tabs">
        <button type="button" class="active" data-sig="all">All Signals</button>
        <button type="button" data-sig="underpriced_snipe">Underpriced Snipes</button>
        <button type="button" data-sig="thin_supply_reset">Thin-Supply Resets</button>
        <button type="button" data-sig="high_velocity_flip">High-Velocity Flips</button>
        <button type="button" data-sig="buyout_wall_trap">Buyout-Wall Traps</button>
      </div>
      <input type="search" id="fah-search" placeholder="Search full-AH signals or #item_id…" aria-label="Search full-AH scanner">
      <span id="fah-count" class="muted"></span>
    </div>
    <div class="tbl-wrap tall">
      <table class="data sortable" id="fah-table">
        <thead><tr>
          <th data-key="name">Item</th>
          <th data-key="signal">Signal</th>
          <th data-key="min_buyout" class="num">Min Buyout</th>
          <th data-key="ref_price" class="num">Median / 14d Base</th>
          <th data-key="spread_pct" class="num sorted desc">Spread / Disc %</th>
          <th data-key="wall_ratio_5pct" class="num">Wall Depth (5% / 15%)</th>
          <th data-key="total_qty" class="num">Total Qty</th>
          <th data-key="net_unit_profit" class="num">Est. Net / Unit</th>
        </tr></thead>
        <tbody><tr><td colspan="8" class="empty">Enable JavaScript to browse Full-AH scanner rows ({counts.get("underpriced_snipes", 0)} snipes, {counts.get("thin_supply_resets", 0)} resets, {counts.get("buyout_wall_traps", 0)} traps).</td></tr></tbody>
      </table>
    </div>
  </div>
</section>"""


def render_audit_traps(a: dict) -> str:
    traps = a.get("rejected_traps") or []
    screened = a.get("candidates_screened") or 0
    if traps:
        cards = []
        for t in traps:
            flag = str(t.get("risk_flag") or "capital_trap").lower()
            flbl = FLAG_LABEL.get(flag, flag.replace("_", " ").title())
            cards.append(
                f"""<article class="trap">
  <div class="trap-head">
    <h3>{esc(t.get("item"))}</h3>
    <span class="badge critical">✕ {esc(flbl)}</span>
  </div>
  {f'<p class="trap-play"><b>Pitched:</b> {esc(t.get("candidate_play"))}</p>' if t.get("candidate_play") else ''}
  <p class="trap-reason"><b>Why the audit killed it:</b> {esc(t.get("rejection_reason"))}</p>
</article>"""
            )
        body = f'<div class="traps">{"".join(cards)}</div>'
    else:
        body = '<p class="empty">No rejected traps recorded in this brief (run the Gemini analyzer to populate adversarial audit findings).</p>'
    sub = (
        f"Screened {screened} candidates and rejected {len(traps)} trap(s) before allocating capital."
        if screened
        else "What the screen nominated and why the audit rejected it (thin supply, falling knives, fake buyout walls, weak net margins)."
    )
    return f"""
<section id="audit" aria-labelledby="audit-h">
  <div class="sec-head"><h2 id="audit-h">Two-Pass Adversarial Audit — Rejected Traps</h2><p>{esc(sub)}</p></div>
  <div class="card audit-card">{body}</div>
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

    tiers = []
    for lbl, field in (("250g Tier", "tier_250g"), ("500g Tier", "tier_500g"), ("1,000g+ Tier", "tier_1000g")):
        val = cp.get(field)
        if val:
            tiers.append(f'<div class="tier"><h4>{esc(lbl)}</h4><p>{esc(val)}</p></div>')
    tiers_html = f'<div class="tiers">{"".join(tiers)}</div>' if tiers else ""

    watch = "".join(f"<li>{esc(w)}</li>" for w in (a.get("watchouts") or [])) or "<li>No watchouts flagged.</li>"
    return f"""
<section id="capital" aria-labelledby="cap-h">
  <div class="sec-head"><h2 id="cap-h">Capital Deployment Plan</h2><p>~{esc(start_s)} starting capital → scaling through 500g and 1,000g+ tiers.</p></div>
  <div class="capital-grid">
    <div class="card capital">
      <div class="cap-summary">
        <div><p class="kpi-label">Starting capital</p><p class="big">{esc(start_s)}</p></div>
        <div><p class="kpi-label">Reserve (do not touch)</p><p class="big reserve-txt">{esc(cp.get("reserve_gold") or "—")}</p></div>
      </div>
      {stack}
      <div class="allocs">{"".join(cards) or '<p class="empty">No allocations in the current brief.</p>'}</div>
      {tiers_html}
      <div class="scale"><p class="kpi-label">Scale-up rule (500g / 1,000g+)</p><p>{esc(cp.get("scale_up_rule") or "—")}</p></div>
    </div>
    <aside class="card watchouts" aria-label="Watchouts">
      <h3>⚠ Watchouts</h3>
      <ul>{watch}</ul>
    </aside>
  </div>
</section>"""


def render_cycle_timing(d: dict, a: dict) -> str:
    playbook = a.get("cycle_timing_playbook") or []
    pb_cards = []
    for p in playbook:
        phase = str(p.get("phase") or "hold").lower()
        plbl, pcls = PHASE_META.get(phase, PHASE_META["hold"])
        pb_cards.append(
            f"""<div class="pb-card">
  <div class="pb-head"><h3>{esc(p.get("window"))}</h3><span class="badge {pcls}">{esc(plbl)}</span></div>
  <p class="pb-targets"><b>Targets:</b> {esc(p.get("targets"))}</p>
  <p class="pb-why">{esc(p.get("rationale"))}</p>
</div>"""
        )
    pb_html = (
        f'<div class="pb-grid">{"".join(pb_cards)}</div>'
        if pb_cards
        else '<p class="empty">No custom cycle playbook in this brief yet. Standard US CT rule: buy dips Wed–Fri off-peak, sell Mon 7 PM – Tue 9 AM CT reset window.</p>'
    )
    has_cycles = bool(d.get("cycle_metrics"))
    tbl_placeholder = (
        '<div class="tbl-wrap tall"><table class="data sortable" id="cycle-table">'
        '<thead><tr>'
        '<th data-key="name">Item</th>'
        '<th data-key="cat">Category</th>'
        '<th data-key="peak_prem" class="num sorted desc">Peak vs Off-Peak</th>'
        '<th data-key="reset_pct" class="num">Tue Reset / Midwk</th>'
        '<th data-key="t7" class="num">7d</th>'
        '<th data-key="t14" class="num">14d</th>'
        '<th data-key="t30" class="num">30d</th>'
        '<th data-key="iqr" class="num">IQR Vol</th>'
        '<th data-key="spd" class="num">Sold/Day</th>'
        '<th>Best Buy / Sell (CT)</th>'
        '</tr></thead><tbody><tr><td colspan="10" class="empty">Loading cycle metrics…</td></tr></tbody></table></div>'
        if has_cycles
        else '<p class="empty">Hourly/daily cycle_metrics will appear here after the next v2 fetch run.</p>'
    )
    return f"""
<section id="cycles" aria-labelledby="cycles-h">
  <div class="sec-head"><h2 id="cycles-h">14–30 Day Cycle Timing &amp; Raid-Night Playbook</h2><p>America/Chicago (CT) day-of-week patterns, 7 PM – 1 AM CT raid peak vs off-peak premiums, and Tue 9 AM CT reset ratios.</p></div>
  {pb_html}
  <div class="card">
    <div class="toolbar">
      <h3 class="card-h" style="margin:0;flex:1">Per-Item Cycle &amp; Volatility Metrics</h3>
      <input type="search" id="cycle-search" placeholder="Filter cycle items…" aria-label="Filter cycle items">
    </div>
    {tbl_placeholder}
  </div>
</section>"""


def render_scorecard(sc: dict, a: dict) -> str:
    summary = (sc.get("summary") or a.get("scorecard_snapshot") or {}) if isinstance(sc, dict) else (a.get("scorecard_snapshot") or {})
    calls = (sc.get("calls") or []) if isinstance(sc, dict) else []
    wr = summary.get("win_rate_pct")
    roi = summary.get("avg_net_roi_pct")
    wr_txt = f"{wr:.1f}%" if isinstance(wr, (int, float)) else "—"
    roi_txt = f"{roi:+.1f}%" if isinstance(roi, (int, float)) else "—"

    stats = [
        ("Total Calls", str(summary.get("total_calls", 0)), ""),
        ("Graded", str(summary.get("graded_calls", 0)), ""),
        ("Hits", str(summary.get("hits", 0)), "pos"),
        ("Misses", str(summary.get("misses", 0)), "neg" if summary.get("misses", 0) else ""),
        ("Open", str(summary.get("open_calls", 0)), ""),
        ("Win Rate", wr_txt, "pos" if isinstance(wr, (int, float)) and wr >= 50 else ""),
        ("Avg Net ROI", roi_txt, tone(roi)),
    ]
    stat_html = "".join(
        f'<div class="sc-stat"><span class="sc-lbl">{esc(lbl)}</span><b class="sc-val {cls}">{esc(val)}</b></div>'
        for lbl, val, cls in stats
    )

    by_strat = scorecard_mod.compute_strategy_breakdown(calls) if calls else (summary.get("by_strategy") or {})
    strat_rows = []
    for name in scorecard_mod.STRATEGIES:
        st = by_strat.get(name) or {}
        if not st.get("calls"):
            continue
        wr_s = st.get("win_rate_pct")
        roi_s = st.get("realized_roi_pct")
        hm = int(st.get("hits") or 0) + int(st.get("misses") or 0)
        wr_txt_s = f"{wr_s:.1f}%" if isinstance(wr_s, (int, float)) else "insufficient data (0 hit/miss)"
        roi_txt_s = (
            f"{roi_s:+.1f}% <span class=\"muted small\">(n={st.get('roi_n', 0)})</span>"
            if isinstance(roi_s, (int, float))
            else f'<span class="muted small">n/a (n={st.get("roi_n", 0)})</span>'
        )
        excl = f'<div class="reag">{st.get("roi_excluded")} outlier ROI(s) excluded</div>' if st.get("roi_excluded") else ""
        strat_rows.append(
            f"<tr><td><b>{esc(name)}</b></td><td class=\"num\">{st.get('calls', 0)}</td>"
            f"<td class=\"num pos\">{st.get('hits', 0)}</td><td class=\"num {'neg' if st.get('misses') else ''}\">{st.get('misses', 0)}</td>"
            f"<td class=\"num\">{st.get('expired', 0)}</td><td class=\"num\">{st.get('open', 0)}</td>"
            f"<td class=\"num {'pos' if isinstance(wr_s, (int, float)) and wr_s >= 50 else ''}\"><b>{esc(wr_txt_s)}</b><div class=\"reag\">{hm} graded hit/miss</div></td>"
            f"<td class=\"num {tone(roi_s)}\">{roi_txt_s}{excl}</td></tr>"
        )
    strat_html = (
        '<h3 class="card-h">By strategy</h3><div class="tbl-wrap"><table class="data sortable static-sort" id="sc-strategy"><thead><tr>'
        '<th>Strategy</th><th class="num">Calls</th><th class="num">Hits</th><th class="num">Misses</th>'
        '<th class="num">Expired</th><th class="num">Open</th><th class="num">Win Rate</th><th class="num">Realized ROI</th>'
        f'</tr></thead><tbody>{"".join(strat_rows)}</tbody></table></div>'
        '<p class="muted small">Mapping: flip → Flips · timing (dip/reset swings) → Overnight · cooldown → Cooldowns · craft &amp; shuffle → Crafting · other → Other. '
        'Win rate = hits / (hits + misses); realized ROI = mean graded net ROI after the 5% cut, excluding reagent-vs-product outliers outside −100…+500%.</p>'
        if strat_rows else ""
    )

    if calls:
        recent = sorted(calls, key=lambda c: c.get("graded_at_utc") or c.get("created_at_utc") or "", reverse=True)[:20]
        rows = []
        for c in recent:
            st = str(c.get("status") or "open").lower()
            scls = {"hit": "good", "miss": "critical", "expired": "warning", "open": "info"}.get(st, "neutral")
            roi_c = c.get("theoretical_net_roi_pct")
            roi_str = f"{roi_c:+.1f}%" if isinstance(roi_c, (int, float)) else "—"
            dt_str = (c.get("created_at_utc") or "")[:10]
            rows.append(
                f"""<tr>
  <td><b>{esc(c.get("item_name") or c.get("title"))}</b><div class="reag">{esc(c.get("title"))}</div></td>
  <td><span class="prof-tag">{esc(str(c.get("category") or "").title())}</span></td>
  <td><span class="badge {scls}">{esc(st.upper())}</span>{f'<div class="reag">{esc(c.get("grade_reason"))}</div>' if c.get("grade_reason") else ''}</td>
  <td class="num">{fmt_gold(c.get("max_buy_copper"))}</td>
  <td class="num">{fmt_gold(c.get("target_sell_copper"))}</td>
  <td class="num">{fmt_gold(c.get("last_price_copper"))}</td>
  <td class="num {tone(roi_c)}"><b>{esc(roi_str)}</b></td>
  <td class="num muted small">{esc(dt_str)}</td>
</tr>"""
            )
        tbl = (
            '<div class="tbl-wrap tall"><table class="data sortable static-sort"><thead><tr>'
            '<th>Item / Call</th><th>Type</th><th>Status</th>'
            '<th class="num">Max Buy</th><th class="num">Target Sell</th><th class="num">Last Price</th>'
            '<th class="num">Net ROI</th><th class="num">Date</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
        )
    else:
        tbl = '<p class="empty">Scorecard initialized — open calls will be tracked and graded automatically on subsequent runs.</p>'

    return f"""
<section id="scorecard" aria-labelledby="scorecard-h">
  <div class="sec-head"><h2 id="scorecard-h">Gemini Self-Grading Scorecard</h2><p>Tracks prior calls against live Forever AH prices (rolling 60d / 200 calls). Results feed back into the Gemini prompt.</p></div>
  <div class="card">
    <div class="sc-grid">{stat_html}</div>
    {strat_html}
    {tbl}
  </div>
</section>"""


def _bt_rate(st: dict) -> str:
    hr = st.get("hit_rate_pct")
    if not isinstance(hr, (int, float)):
        return f'<span class="ev-na">insufficient data (n={st.get("resolved", 0)})</span>'
    low = st.get("hit_rate_wilson_low_pct")
    flag = ' <span class="badge warning" title="fewer than 10 resolved outcomes">low sample</span>' if st.get("low_sample") else ""
    lo_txt = f'<div class="reag">95% lower bound {low:.1f}%</div>' if isinstance(low, (int, float)) else ""
    return f'<b>{hr:.1f}%</b> <span class="muted small">({st.get("hits", 0)}/{st.get("resolved", 0)})</span>{flag}{lo_txt}'


def _bt_roi(st: dict) -> str:
    med = st.get("median_net_roi_pct")
    if not isinstance(med, (int, float)):
        excl = st.get("roi_excluded")
        return f'<span class="muted small">n/a (n={st.get("roi_n", 0)}{f", {excl} outlier(s) excluded" if excl else ""})</span>'
    p25, p75 = st.get("p25_net_roi_pct"), st.get("p75_net_roi_pct")
    iqr = f'<div class="reag">IQR {p25:+.1f}% … {p75:+.1f}%</div>' if isinstance(p25, (int, float)) and isinstance(p75, (int, float)) else ""
    return f'<b class="{tone(med)}">{med:+.1f}%</b> <span class="muted small">(n={st.get("roi_n", 0)})</span>{iqr}'


def _bt_pct(v) -> str:
    return f"{v:.1f}%" if isinstance(v, (int, float)) else "—"


def render_backtest(bt: dict | None) -> str:
    """Backtest / signal reliability panel from data/backtest.json (scripts/backtest.py): verified counts only."""
    bt = bt if isinstance(bt, dict) else {}
    scr, snap = bt.get("scorecard_replay") or {}, bt.get("snapshot_replay") or {}
    low_n = bt.get("low_sample_n", backtest.LOW_SAMPLE_N)

    def sc_rows(rows: list[dict], key: str) -> str:
        out = []
        for r in rows:
            lbl = f"Confidence {r.get(key)}" if key == "confidence" else r.get(key)
            out.append(
                f'<tr><td><b>{esc(lbl)}</b></td><td class="num">{r.get("calls", 0)}</td><td class="num">{r.get("resolved", 0)}</td>'
                f'<td class="num">{r.get("expired", 0)}</td><td class="num">{r.get("open", 0)}</td>'
                f'<td class="num">{_bt_rate(r)}</td><td class="num">{_bt_roi(r)}</td></tr>'
            )
        return "".join(out)

    sc_head = ('<thead><tr><th>Group</th><th class="num">Calls</th><th class="num">Resolved</th><th class="num">Expired</th>'
               '<th class="num">Open (pending)</th><th class="num">Hit rate</th><th class="num">Median net ROI</th></tr></thead>')
    sw = scr.get("window") or {}
    sc_html = (
        f'<h3 class="card-h">Scorecard replay — recorded calls</h3>'
        f'<p class="muted small">{esc((sw.get("first_call_utc") or "—")[:16])} → {esc((sw.get("last_call_utc") or "—")[:16])} UTC · last graded {esc((sw.get("last_graded_utc") or "—")[:16])} UTC</p>'
        f'<div class="tbl-wrap"><table class="data static-sort" id="bt-scorecard">{sc_head}<tbody>'
        f'{sc_rows(scr.get("by_strategy") or [], "strategy")}{sc_rows(scr.get("by_confidence") or [], "confidence")}'
        f'</tbody></table></div><p class="muted small">{esc(scr.get("method") or "")}</p>'
        if scr.get("by_strategy") else '<p class="empty">No recorded scorecard calls yet (n=0).</p>'
    )

    rule_html = []
    for rule in snap.get("rules") or []:
        a = rule.get("all") or {}
        groups = [("All signals", a)] + [(f'Tier {t.get("tier")}', t) for t in rule.get("by_tier") or []] + \
                 [(f'Discount {b.get("band")}', b) for b in rule.get("by_discount_band") or []]
        rows = "".join(
            f'<tr><td><b>{esc(lbl)}</b></td><td class="num">{g.get("n_signals", 0)}</td><td class="num">{g.get("resolved", 0)}</td>'
            f'<td class="num">{g.get("pending", 0)}</td><td class="num">{_bt_rate(g)}</td>'
            f'<td class="num">{_bt_pct(g.get("median_touch_rate_pct"))}</td>'
            f'<td class="num">{_bt_roi(g)}</td></tr>'
            for lbl, g in groups
        )
        body = (
            f'<div class="tbl-wrap"><table class="data static-sort"><thead><tr><th>Group</th><th class="num">Signals</th>'
            f'<th class="num">Resolved</th><th class="num">Pending</th><th class="num">Hit rate (floor reached target)</th>'
            f'<th class="num">Median touched target</th><th class="num">Median net ROI</th></tr></thead><tbody>{rows}</tbody></table></div>'
            if a.get("n_signals") else
            f'<p class="empty">No signals yet (n=0): {esc("no late-night (10 PM–2 AM CT) per-run snapshots recorded yet" if rule.get("strategy") == "Overnight" else "not enough recorded history")}.</p>'
        )
        rule_html.append(
            f'<div class="bt-rule"><h4>{esc(rule.get("rule"))} <span class="prof-tag">{esc(rule.get("strategy"))}</span></h4>'
            f'<p class="muted small">{esc(rule.get("description") or "")}</p>{body}</div>'
        )
    w = snap.get("window") or {}
    snap_html = (
        '<h3 class="card-h">Snapshot replay — rules on recorded Battle.net snapshots</h3>'
        f'<p class="muted small">Data window: {w.get("daily_closes", 0)} daily closes {esc(w.get("daily_first") or "—")} → {esc(w.get("daily_last") or "—")} UTC '
        f'({w.get("items_with_daily_history", 0):,} items) + {w.get("runs", 0)} per-run snapshots '
        f'{esc((w.get("runs_first_utc") or "—")[:16])} → {esc((w.get("runs_last_utc") or "—")[:16])} UTC '
        f'({w.get("late_night_runs", 0)} late-night, {w.get("prime_time_runs", 0)} prime-time).</p>'
        + "".join(rule_html) + f'<p class="muted small">{esc(snap.get("method") or "")}</p>'
    )
    body = (sc_html + snap_html) if (scr or snap) else '<p class="empty">Backtest not computed yet (data/backtest.json missing).</p>'
    return f"""
<section id="backtest" aria-labelledby="backtest-h">
  <div class="sec-head"><h2 id="backtest-h">Backtest / signal reliability</h2><p>Deterministic replay of recorded data only (scripts/backtest.py): hit rates and median net ROI after the 5% AH cut with sample counts; groups with fewer than {esc(low_n)} resolved outcomes are flagged low sample; outcomes not yet observable are pending.</p></div>
  <div class="card">{body}</div>
</section>"""


def render_opportunity_radar(d: dict) -> str:
    has_exp = bool(d.get("expanded_market"))
    if not has_exp:
        body = '<p class="empty">Expanded market scan table (150–240 items) will populate after the next v2 fetch run.</p>'
    else:
        body = """
    <div class="toolbar">
      <div class="seg-toggle" role="tablist" id="opp-tabs">
        <button type="button" class="active" data-cat="all">All</button>
        <button type="button" data-cat="consumables">Consumables</button>
        <button type="button" data-cat="enchanting">Enchanting</button>
        <button type="button" data-cat="elementals">Elementals</button>
        <button type="button" data-cat="metals">Metals</button>
        <button type="button" data-cat="cloth_leather">Cloth/Leather</button>
        <button type="button" data-cat="herbs">Herbs</button>
        <button type="button" data-cat="event_mats">Event</button>
        <button type="button" data-cat="recipes">Recipes</button>
      </div>
      <label class="toggle-chk"><input type="checkbox" id="opp-flags"> Deals/Movers only</label>
      <input type="search" id="opp-search" placeholder="Search 200+ scanned items…" aria-label="Search expanded market">
      <span id="opp-count" class="muted"></span>
    </div>
    <div class="tbl-wrap tall">
      <table class="data sortable" id="opp-table">
        <thead><tr>
          <th data-key="name">Item</th>
          <th data-key="cat">Category</th>
          <th data-key="price" class="num">Price (p10)</th>
          <th data-key="mv" class="num">Market Value</th>
          <th data-key="disc" class="num">Discount</th>
          <th data-key="c24" class="num">24h</th>
          <th data-key="c7" class="num">7d</th>
          <th data-key="spd" class="num sorted desc">Sold/Day</th>
          <th data-key="qty" class="num">Listed Qty</th>
        </tr></thead>
        <tbody><tr><td colspan="9" class="empty">Enable JavaScript to view the opportunity radar.</td></tr></tbody>
      </table>
    </div>"""
    return f"""
<section id="opportunity-radar" aria-labelledby="opp-h">
  <div class="sec-head"><h2 id="opp-h">Expanded Market Opportunity Radar</h2><p>Full-market scan across consumables, enchanting mats, elementals, metals, cloth/leather, herbs, event mats, and recipes.</p></div>
  <div class="card">{body}</div>
</section>"""


def render_charts() -> str:
    return """
<section id="charts" aria-labelledby="charts-h">
  <div class="sec-head"><h2 id="charts-h">7-Day Price Charts</h2><p>Daily p10 prices from Forever AH (Battle.net daily median only where a series is marked so). Hover for exact values; click legend items to hide a series. Chart.js loads when this section scrolls into view.</p></div>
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


def render_crafts(d: dict) -> str:
    crafting = d.get("crafting") or {}
    profs = [p for p in ("alchemy", "tailoring", "enchanting", "blacksmithing", "leatherworking", "engineering", "cooking") if crafting.get(p)]
    if not profs:
        profs = ["alchemy", "tailoring"]
    buttons = ['<button type="button" class="active" data-prof="core">Alchemy + Tailoring</button>', '<button type="button" data-prof="all">All Profs</button>']
    for p in profs:
        buttons.append(f'<button type="button" data-prof="{esc(p.title())}">{esc(p.title())}</button>')
    return f"""
<section id="crafts" aria-labelledby="crafts-h">
  <div class="sec-head"><h2 id="crafts-h">Crafting Profits (Alchemy 300 / Tailoring 240 + Cross-Market)</h2><p>Complete-data recipes only. Net profit = market value × 0.95 − mat cost. Verify recipe skill reqs before buying mats (Mooncloth IS unlocked at Tailoring 230/240).</p></div>
  <div class="card">
    <div class="toolbar">
      <div class="seg-toggle" role="tablist" id="craft-tabs">{"".join(buttons)}</div>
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
            buy_g = parse_gold(f.get("buy_below"))
            # Budget filter: flip candidates are priced per unit (batch sizes are free text) -> cost = buy-below/unit
            rows.append(
                f"""<tr{_cost_attr(_g_to_copper(buy_g))}><td><b>{esc(f.get("item"))}</b><div class="muted small">{esc(f.get("note"))}</div></td>
<td class="num"{_v(buy_g)}>{esc(f.get("buy_below"))}</td><td class="num"{_v(parse_gold(f.get("target_sell")))}>{esc(f.get("target_sell"))}</td><td>{esc(f.get("batch_size"))}</td>
<td class="num pos">{esc(f.get("est_margin"))}</td><td>{esc(f.get("posting_window"))}</td><td><span class="badge {rcls}">{ricon} {esc(risk.title())}</span></td></tr>"""
            )
        flip_html = f"""<p class="budget-note muted small" data-for="flipcands"></p><div class="tbl-wrap"><table class="data sortable static-sort" data-budget="flipcands"><thead><tr><th>Item</th><th class="num">Buy Below</th><th class="num">Target Sell</th><th>Batch Size</th><th class="num">Est. Margin</th><th>Posting Window</th><th>Risk</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""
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
    <h3 class="card-h">Live Filtered Market Deals <span class="muted small">≥10 sold/day · 10–80% below market value · sorted by sellable profit · <span id="deal-count"></span></span></h3>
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
    <p class="muted small" id="mover-src"></p>
    <div class="movers">
      <div><h3 class="card-h">▲ Risers</h3><div class="tbl-wrap"><table class="data" id="risers"><tbody></tbody></table></div></div>
      <div><h3 class="card-h">▼ Fallers</h3><div class="tbl-wrap"><table class="data" id="fallers"><tbody></tbody></table></div></div>
    </div>
  </div>
</section>"""


def render_footer() -> str:
    return """
<footer>
  <p>Data from <a href="https://forever-ah.com" rel="noopener">Forever AH</a>, built on Blizzard's Battle.net API. Two-pass strategy brief generated by Google Gemini — not financial advice; verify prices in game before buying.</p>
  <p class="muted">World of Warcraft and Blizzard Entertainment are trademarks or registered trademarks of Blizzard Entertainment, Inc. in the U.S. and/or other countries. This is an unofficial fan project, not affiliated with or endorsed by Blizzard Entertainment.</p>
</footer>"""


# --------------------------------------------------------------------------- payload


DRAWER_HISTORY_DAYS = 30  # Battle.net daily rollups shipped per item for the drawer chart
DRAWER_RUN_DAYS = 14  # per-run snapshot window (same as the quant engine's intraday window)


def drawer_history(history: dict | None, item_ids) -> dict:
    """Observed series for the item drawer, compact: {"dates": [...], "runs": [ts...], "items": {id: [first
    date index, [daily median...], [daily min...], [run index...], [run min buyout...]]}}. Daily arrays are
    aligned from the first observed date (0 = no row that day)."""
    if not isinstance(history, dict) or not history:
        return {"dates": [], "runs": [], "items": {}}
    dates = list(history.get("dates") or [])[-DRAWER_HISTORY_DAYS:]
    d_idx = {dt: i for i, dt in enumerate(dates)}
    wanted = {int(i) for i in item_ids if str(i).isdigit()}
    metas, run_index = bnet_ah.build_run_index(history, item_ids=wanted)
    cutoff = ""
    if metas and metas[-1].get("ts"):
        last = bnet_ah._parse_iso(metas[-1]["ts"])
        if last is not None:
            cutoff = (last - timedelta(days=DRAWER_RUN_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    keep_runs = [i for i, m in enumerate(metas) if (m.get("ts") or "") >= cutoff]
    run_pos = {r: j for j, r in enumerate(keep_runs)}
    items: dict[str, list] = {}
    for iid in sorted(wanted):
        pts = [p for p in bnet_ah.get_item_history(history, iid) if p["date"] in d_idx and p["median"] > 0]
        runs = [(run_pos[idx], mn) for idx, mn, _med, _q, _a in run_index.get(iid) or [] if idx in run_pos and mn > 0]
        if not pts and not runs:
            continue
        first = d_idx[pts[0]["date"]] if pts else 0
        span = (d_idx[pts[-1]["date"]] - first + 1) if pts else 0
        med, mn = [0] * span, [0] * span
        for p in pts:
            med[d_idx[p["date"]] - first] = p["median"]
            mn[d_idx[p["date"]] - first] = p["min"]
        items[str(iid)] = [first, med, mn, [r for r, _ in runs], [m for _, m in runs]]
    return {"dates": dates, "runs": [metas[i].get("ts") for i in keep_runs], "items": items}


def build_payload(d: dict, history: dict | None = None, drawer_ids=()) -> dict:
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

    q = _quant(d)
    q_items = q.get("items") or {}
    ev_ids: set[str] = set()
    crafts = []
    crafting = d.get("crafting") or {}
    for prof_key, rows in crafting.items():
        if not isinstance(rows, list):
            continue
        limit = 100 if prof_key in ("alchemy", "tailoring") else 35
        for r in rows[:limit]:
            qty = r.get("crafted_quantity") or 1
            out_id = (r.get("item") or {}).get("item_id")
            rec = q_items.get(str(out_id)) if isinstance(out_id, int) else None
            if rec:
                ev_ids.add(str(out_id))
            crafts.append(
                {
                    "item_id": out_id if rec else None,
                    "strat": "Cooldowns" if (rec or {}).get("strategy") == "Cooldowns" else "Crafting",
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

    opp_rows = [
        {
            "id": it.get("item_id"),
            "name": it.get("name"),
            "cat": it.get("category") or "other",
            "cat_label": MARKET_CAT_LABEL.get(it.get("category") or "other", "Other"),
            "price": it.get("price"),
            "mv": it.get("market_value"),
            "disc": it.get("discount_pct"),
            "c24": it.get("change_24h_pct"),
            "c7": it.get("change_7d_pct"),
            "spd": it.get("sold_per_day"),
            "qty": it.get("quantity"),
            "in_deals": bool(it.get("in_deals")),
            "in_movers": bool(it.get("in_movers")),
            "is_tracked": bool(it.get("is_tracked")),
        }
        for it in (d.get("expanded_market") or [])
    ]

    cycle_rows = []
    for cm in (d.get("cycle_metrics") or {}).values():
        if not isinstance(cm, dict):
            continue
        pvo = cm.get("peak_vs_offpeak") or {}
        cycle_rows.append(
            {
                "name": cm.get("name"),
                "cat": MARKET_CAT_LABEL.get(cm.get("category") or "other", "Other"),
                "res": cm.get("resolution"),
                "days": cm.get("days_covered"),
                "peak_ratio": pvo.get("peak_to_offpeak_ratio"),
                "peak_prem": pvo.get("peak_premium_pct"),
                "reset_ratio": pvo.get("reset_vs_midweek_ratio"),
                "reset_pct": pvo.get("reset_vs_midweek_pct"),
                "t7": cm.get("trend_7d_pct"),
                "t14": cm.get("trend_14d_pct"),
                "t30": cm.get("trend_30d_pct"),
                "iqr": cm.get("volatility_iqr_pct"),
                "p25": cm.get("p25_copper"),
                "p50": cm.get("p50_copper"),
                "p75": cm.get("p75_copper"),
                "spd": cm.get("est_daily_volume"),
                "buy_win": cm.get("best_buy_window"),
                "age": cm.get("cache_age_h") if cm.get("source") == "forever_ah_hourly_cached" else None,
                "sell_win": cm.get("best_sell_window"),
            }
        )

    def slim_movers(m):
        keep = ("name", "median_change_pct", "median_unit", "prev_median_unit", "sold_per_day")
        out = {side: [{k: r.get(k) for k in keep} for r in (m or {}).get(side) or []] for side in ("risers", "fallers")}
        out["src"] = (m or {}).get("source") or "forever_ah"
        out["base"] = (m or {}).get("baseline")
        return out

    movers = d.get("movers") or {}
    fah = d.get("full_ah") or {}
    fah_rows = []
    if isinstance(fah, dict) and fah.get("enabled"):
        for bucket in ("underpriced_snipes", "thin_supply_resets", "high_velocity_flips", "buyout_wall_traps"):
            for r in fah.get(bucket) or []:
                sig = r.get("signal") or bucket.rstrip("s")
                sig_lbl, sig_cls = SIGNAL_META.get(sig, (sig.replace("_", " ").title(), "neutral"))
                if str(r.get("item_id")) in q_items and sig != "buyout_wall_trap":
                    ev_ids.add(str(r.get("item_id")))
                fah_rows.append(
                    {
                        "item_id": r.get("item_id"),
                        "name": r.get("name") or f"Item #{r.get('item_id')}",
                        "cat_label": MARKET_CAT_LABEL.get(r.get("category") or "other", "Other"),
                        "signal": sig,
                        "sig_label": sig_lbl,
                        "sig_cls": sig_cls,
                        "min_buyout": r.get("min_buyout"),
                        "ref_price": r.get("ref_price"),
                        "ref_source": r.get("ref_source"),
                        "spread_pct": r.get("discount_pct"),
                        "spread_ratio": r.get("spread_ratio"),
                        "net_unit_profit": r.get("net_unit_profit"),
                        "net_roi_pct": r.get("net_roi_pct"),
                        "qty_within_5pct": r.get("qty_within_5pct"),
                        "qty_within_15pct": r.get("qty_within_15pct"),
                        "wall_ratio_5pct": r.get("wall_ratio_5pct"),
                        "total_qty": r.get("total_qty"),
                        "auction_count": r.get("auction_count"),
                        "reason": r.get("reason") or "",
                    }
                )

    # Drawer: quant for server-rendered rows/cards (overnight, watchlist, highlights) not already in "q",
    # observed price series for every drawer-able item, Forever AH daily p10 for tracked items.
    qx_ids = sorted({str(i) for i in drawer_ids if str(i) in q_items} - ev_ids, key=int)
    hist_ids = set(ev_ids) | set(qx_ids) | {str(r["id"]) for r in opp_rows if isinstance(r.get("id"), int)}
    fah_daily = {}
    for k, h in hist.items():
        if isinstance(h, dict) and isinstance(h.get("item_id"), int):
            pts = [p for p in h.get("points") or [] if isinstance(p, dict) and p.get("price")]
            if pts:
                fah_daily[str(h["item_id"])] = [[p["date"] for p in pts], [p["price"] for p in pts], h.get("source") or "forever_ah_daily"]

    return {
        "colors": SERIES,
        "cd": cd_payload,
        "trend": trend_payload,
        "crafts": crafts,
        "deals": deals,
        "opp": opp_rows,
        "full_ah": fah_rows,
        "cycles": cycle_rows,
        "movers": {"h24": slim_movers(movers.get("h24")), "d7": slim_movers(movers.get("d7"))},
        # Factual evidence for JS-rendered rows: compact value arrays (QUANT_FIELDS order) + pre-rendered
        # per-strategy win-rate chips; rendered by evidenceHTML() in JS.
        "qf": list(QUANT_FIELDS),
        "q": {iid: slim_quant(q_items[iid], q.get("strategies")) for iid in sorted(ev_ids, key=int)},
        "qx": {iid: slim_quant(q_items[iid], q.get("strategies")) for iid in qx_ids},
        "cw": dict(quant_engine.CONF_WEIGHTS),
        "wr": {name: strategy_winrate_chip(q.get("strategies"), name) for name in scorecard_mod.STRATEGIES},
        "h": drawer_history(history, hist_ids),
        "fd": fah_daily,
        "tgt": quant_engine.TARGET_NET_ROI * 100,
    }


# --------------------------------------------------------------------------- payload compaction
# Lossless, generic: lists of same-keyed dicts become column tables ({"$t": keys, "c": columns}), dicts of
# equal-length arrays become column maps ({"$m": keys, "c": columns}), and string/bool columns with many
# repeats become dictionaries ({"$d": distinct values, "i": indices}). unpack() (and the JS mirror in the
# page) restores the exact original structure.
PACK_TABLE, PACK_MAP, PACK_DICT = "$t", "$m", "$d"


def _pack_col(vals: list):
    if len(vals) >= 6 and all(v is None or isinstance(v, (str, bool)) for v in vals) or (
            len(vals) >= 6 and len({json.dumps(v) for v in vals}) == 1 and not isinstance(vals[0], (dict, list))):
        uniq = list(dict.fromkeys(vals))
        if len(uniq) == 1:
            return {PACK_DICT: uniq, "n": len(vals)}
        if len(uniq) * 2 <= len(vals):
            idx = {v: i for i, v in enumerate(uniq)}
            return {PACK_DICT: uniq, "i": [idx[v] for v in vals]}
    return pack(vals)  # a column of same-keyed dicts becomes a nested table


def pack(obj):
    if isinstance(obj, float) and obj.is_integer() and abs(obj) < 2**53:
        return int(obj)  # 7.0 -> 7: identical once parsed by JS (and == in Python)
    if isinstance(obj, list):
        if len(obj) >= 3 and all(isinstance(r, dict) and r for r in obj):
            keys = list(obj[0])
            if all(list(r) == keys for r in obj):
                return {PACK_TABLE: keys, "c": [_pack_col([r[k] for r in obj]) for k in keys]}
        return [pack(v) for v in obj]
    if isinstance(obj, dict):
        vals = list(obj.values())
        if len(vals) >= 3 and all(isinstance(v, list) for v in vals):
            n = len(vals[0])
            if n and all(len(v) == n for v in vals):
                return {PACK_MAP: list(obj), "c": [_pack_col([v[i] for v in vals]) for i in range(n)]}
        return {k: pack(v) for k, v in obj.items()}
    return obj


def _unpack_col(c):
    if isinstance(c, dict) and PACK_DICT in c:
        return [c[PACK_DICT][0]] * c["n"] if "n" in c else [c[PACK_DICT][i] for i in c["i"]]
    return unpack(c)


def unpack(obj):
    if isinstance(obj, list):
        return [unpack(v) for v in obj]
    if isinstance(obj, dict):
        if PACK_TABLE in obj:
            cols = [_unpack_col(c) for c in obj["c"]]
            return [dict(zip(obj[PACK_TABLE], row)) for row in zip(*cols)]
        if PACK_MAP in obj:
            cols = [_unpack_col(c) for c in obj["c"]]
            return {k: [c[i] for c in cols] for i, k in enumerate(obj[PACK_MAP])}
        return {k: unpack(v) for k, v in obj.items()}
    return obj


def embed_json(obj) -> str:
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
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--gold-2)}
.wrap{max-width:1320px;margin:0 auto;padding:20px 18px 40px}
h1,h2,h3,h4{margin:0;line-height:1.25}
section{margin-top:30px}
.muted{color:var(--muted)}.small{font-size:12px}
.pos{color:var(--pos)}.neg{color:var(--neg)}.info-txt{color:#6aa8f0}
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
h1{font-size:21px;letter-spacing:-.01em}
.vpill{font-size:11px;vertical-align:middle;padding:2px 7px;border-radius:6px;background:#3987e522;border:1px solid #3987e588;color:#7bb5f7;font-weight:700}
.realm{color:var(--gold)}
.tag{margin:2px 0 0;color:var(--muted);font-size:13px}
.meta{display:flex;flex-wrap:wrap;gap:10px 22px;margin:0;justify-content:flex-end}
.meta div{min-width:0}
.meta dt{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.meta dd{margin:0;font-size:13px;font-variant-numeric:tabular-nums}
.engine{color:var(--ink-2);font-size:12px}

.quicknav{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.quicknav a{text-decoration:none;font-size:12px;font-weight:600;color:var(--ink-2);background:var(--surface);border:1px solid var(--line);padding:5px 11px;border-radius:999px}
.quicknav a:hover{border-color:var(--gold);color:var(--gold-2)}

/* badges */
.badge{display:inline-flex;align-items:center;gap:4px;font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;border:1px solid currentColor;white-space:nowrap;background:rgba(255,255,255,.03)}
.badge.good{color:var(--good)}.badge.warning{color:var(--warning)}.badge.serious{color:var(--serious)}
.badge.critical{color:#ef6262}.badge.info{color:#6aa8f0}.badge.neutral{color:var(--ink-2)}
.flag-mini{display:inline-block;font-size:10px;padding:1px 5px;border-radius:4px;margin-left:4px;font-weight:700;vertical-align:middle}
.flag-mini.deal{background:#199e7033;color:#4cd9a6;border:1px solid #199e7066}
.flag-mini.mover{background:#c9850033;color:#f5bf4f;border:1px solid #c9850066}
.flag-mini.trk{background:#3987e533;color:#7bb5f7;border:1px solid #3987e566}

/* hero */
.hero{display:grid;grid-template-columns:1.25fr 1fr;gap:0;margin-top:18px;border-radius:18px;overflow:hidden;border:1px solid #5a4512;background:linear-gradient(135deg,#2b2209 0%,#1a1a19 55%)}
.hero-play{padding:22px 26px;border-right:1px solid rgba(226,181,82,.22)}
.eyebrow{margin:0 0 8px;color:var(--gold);font-weight:700;font-size:12px;letter-spacing:.08em;text-transform:uppercase}
.hero-top{margin:0;font-size:21px;font-weight:700;line-height:1.35;color:#fff7dd}
.hero-verdict{padding:22px 26px}
.verdict-head{display:flex;flex-direction:column;gap:8px;align-items:flex-start}
.verdict-head h2{font-size:17px}
.hero-verdict p{margin:10px 0 0;color:var(--ink-2)}
.cached-note{font-size:12px;color:var(--warning)!important}

/* kpis */
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-top:16px}
.kpi{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:15px 16px;display:flex;flex-direction:column;gap:4px;min-width:0}
.kpi-accent{border-color:#2e4a6e;background:linear-gradient(180deg,#151e29,#1a1a19)}
.kpi-label{margin:0;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.kpi-value{margin:0;font-size:25px;font-weight:700;letter-spacing:-.01em}
.kpi-value .unit{font-size:14px;font-weight:500;color:var(--muted)}
.kpi-item{margin:0;color:var(--gold-2);font-weight:600;font-size:14px}
.kpi-sub{margin:0;display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}
.delta{font-weight:600}
.formula{font-size:11px}
.spark{display:block;margin:2px 0}

/* overnight buy-before-bed */
.on-card{border-color:#5a4512;background:linear-gradient(180deg,#1e1a11,#1a1a19)}
.on-meta{display:flex;flex-wrap:wrap;gap:10px 24px;align-items:center;padding-bottom:12px;border-bottom:1px solid var(--line)}
.on-lbl{display:block;font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.on-meta b{font-size:13px;font-variant-numeric:tabular-nums}
.on-src{margin-left:auto}
.on-totals{display:flex;flex-wrap:wrap;gap:8px 24px;margin:12px 0;font-size:13px;color:var(--ink-2)}
.on-totals b{color:var(--gold-2)}
.on-totals b.pos{color:var(--pos)}
.on-totals b.neg{color:var(--neg)}
.on-why{min-width:170px;color:var(--ink-2)}
.on-traps{margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.on-traps h4{font-size:12px;color:var(--serious);text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px}
.on-traps ul{margin:0;padding-left:18px;display:flex;flex-wrap:wrap;gap:4px 20px;font-size:12px;color:var(--ink-2)}

/* actions */
.actions{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px;margin-top:14px}
.action{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:16px 18px;display:flex;flex-direction:column;gap:6px;border-top:3px solid var(--c,#3987e5)}
.cat-cooldown{--c:#3987e5}.cat-craft{--c:#d95926}.cat-flip{--c:#199e70}.cat-shuffle{--c:#9b5de5}.cat-timing{--c:#c98500}.cat-farm{--c:#d55181}
.action-top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.action-badges{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.rank{font-weight:800;color:var(--muted)}
.cat{font-size:11px;font-weight:700;padding:2px 9px;border-radius:999px;background:var(--c);color:#fff}
.cat-timing .cat{color:#0b0b0b}
.action h3{font-size:16px}
.profit-label{margin:4px 0 0;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.profit{margin:0;font-size:19px;font-weight:800;color:var(--pos)}
.facts{display:grid;grid-template-columns:1fr 1fr;gap:8px 12px;margin:6px 0 0}
.facts dt{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.facts dd{margin:0;font-size:13px;color:var(--ink)}
.roi{margin:6px 0 0;padding-top:8px;border-top:1px solid var(--line);font-size:13px;color:var(--ink-2)}

.hero-src{margin-top:12px;display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center}
.src-badge{font-size:11px}

/* full-AH opportunity scanner */
.fah-grid{display:grid;grid-template-columns:repeat(8,1fr);gap:10px;margin-bottom:14px}
.sc-val-sm{font-size:16px}
.full-ah-ready{border-color:#5a4a1c;background:linear-gradient(135deg,#211c10,#1a1a19)}
.ready-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px}
.ready-row p{margin:0;flex:1;min-width:260px;font-size:13px;color:var(--ink-2)}
.ready-row code{background:rgba(255,255,255,.08);padding:1px 5px;border-radius:4px;font-size:12px;color:var(--gold-2)}

/* adversarial audit traps */
.audit-card{border-color:#5a2626;background:linear-gradient(180deg,#211414,#1a1a19)}
.traps{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:12px}
.trap{background:rgba(0,0,0,.25);border:1px solid #4a2626;border-left:3px solid #d03b3b;border-radius:10px;padding:13px 15px}
.trap-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.trap-head h3{font-size:15px;color:#ffd3d3}
.trap-play,.trap-reason{margin:7px 0 0;font-size:13px;color:var(--ink-2)}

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
.alloc-amt{font-weight:800;color:var(--gold-2);font-size:16px}
.swatch{width:10px;height:10px;border-radius:3px;flex:none}
.bar{height:6px;background:var(--line);border-radius:3px;margin:8px 0;overflow:hidden}
.bar span{display:block;height:100%;border-radius:3px}
.alloc-play{margin:0;font-size:13px;color:var(--ink-2)}
.alloc-foot{margin:8px 0 0;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.alloc-foot b{color:var(--pos)}
.tiers{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px}
.tier{background:#181816;border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.tier h4{font-size:12px;color:var(--gold-2);text-transform:uppercase;letter-spacing:.05em}
.tier p{margin:4px 0 0;font-size:13px;color:var(--ink-2)}
.scale{margin-top:14px;padding:12px 14px;border:1px dashed #5a4512;border-radius:12px;background:#1f1b10}
.scale p:last-child{margin:4px 0 0}
.watchouts{align-self:start;border-color:#5a3a1c;background:linear-gradient(180deg,#2a1d12,#1a1a19)}
.watchouts h3{color:var(--serious);font-size:16px}
.watchouts ul{margin:10px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:10px;color:var(--ink-2);font-size:14px}

/* cycle playbook */
.pb-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px;margin-top:14px}
.pb-card{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:14px 16px}
.pb-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.pb-head h3{font-size:15px}
.pb-targets{margin:8px 0 0;font-size:13px}
.pb-why{margin:5px 0 0;font-size:12px;color:var(--muted)}

/* scorecard */
.bt-rule{margin-top:14px}.bt-rule h4{margin:0 0 4px;font-size:14px}
.sc-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:10px;margin-bottom:14px}
.sc-stat{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;text-align:center}
.sc-lbl{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.sc-val{display:block;font-size:20px;font-weight:800;margin-top:2px;font-variant-numeric:tabular-nums}

/* charts */
.charts{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.chart-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px}
.chart-head h3{font-size:16px}
.chart-box{position:relative;height:320px;margin-top:12px}
.table-view{margin-top:10px;font-size:13px}
.table-view summary{cursor:pointer;color:var(--muted)}

/* controls */
.seg-toggle{display:inline-flex;background:var(--page);border:1px solid var(--line);border-radius:10px;padding:3px;gap:2px;flex-wrap:wrap}
.seg-toggle button{font:inherit;font-size:12px;background:transparent;color:var(--ink-2);border:0;border-radius:7px;padding:5px 10px;cursor:pointer}
.seg-toggle button:hover{background:rgba(255,255,255,.05)}
.seg-toggle button.active{background:var(--surface-2);color:var(--ink);box-shadow:inset 0 0 0 1px var(--ring);font-weight:600}
.seg-toggle button:focus-visible,input:focus-visible,th:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.toolbar{display:flex;flex-wrap:wrap;gap:10px 12px;align-items:center;margin-bottom:12px}
.toggle-chk{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--ink-2);cursor:pointer;white-space:nowrap}
input[type=search]{font:inherit;font-size:13px;background:var(--page);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:7px 12px;min-width:190px;flex:1;max-width:320px}

/* tables */
.tbl-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
.tbl-wrap.tall{max-height:540px;overflow-y:auto}
table.data{width:100%;border-collapse:collapse;font-size:13px}
table.data th{position:sticky;top:0;background:var(--surface);text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;padding:8px 10px;border-bottom:1px solid var(--axis);white-space:nowrap;z-index:1}
table.data td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
table.data td:first-child{min-width:150px}
table.data tr:hover td{background:rgba(255,255,255,.025)}
.num{text-align:right!important;font-variant-numeric:tabular-nums;white-space:nowrap}
table.sortable th{cursor:pointer;user-select:none}
table.sortable th::after{content:" ⇅";opacity:.35}
table.sortable th.sorted.desc::after{content:" ▼";opacity:1;color:var(--gold)}
table.sortable th.sorted.asc::after{content:" ▲";opacity:1;color:var(--gold)}
.reag{color:var(--muted);font-size:11px;margin-top:2px}
/* factual evidence (Wave 3) */
.ev{margin-top:6px;font-size:12px;color:var(--ink-2)}
.ev>summary{list-style:none;cursor:pointer;display:flex;flex-wrap:wrap;gap:4px 6px;align-items:center}
.ev>summary::-webkit-details-marker{display:none}
.ev>summary::before{content:"▸";color:var(--gold);font-size:11px}
.ev[open]>summary::before{content:"▾"}
.ev-chip{display:inline-block;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:1px 7px;line-height:1.5;white-space:normal}
.ev-chip b{color:var(--ink)}
.ev-chip b.pos{color:var(--pos)}.ev-chip b.neg{color:var(--neg)}
.ev-na{color:var(--muted);font-style:italic}
.ev-wr{border-color:#3b4f6b;color:#9cc3f5}
.ev-tgt{border-color:#4d4320}
.ev-none{font-style:italic;color:var(--muted)}
.ev-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:6px 16px;margin:8px 0 2px;padding:8px 10px;background:#151514;border:1px solid var(--line);border-radius:10px}
.ev-grid dt{font-size:10px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.ev-grid dd{margin:0}
.on-table tr.has-ev td{border-bottom:0}
.on-table tr.ev-row td{padding-top:0}
.on-table tr.ev-row:hover td{background:none}
#fah-table td:first-child,#craft-table td:first-child{min-width:300px}
.wl-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:10px}
.wl-item{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;min-width:0}
.wl-head{display:flex;justify-content:space-between;gap:8px;align-items:center}
.prof-tag{font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);color:var(--ink-2);white-space:nowrap}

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

/* Wave 4: budget pills, highlights, drawer, lazy sections */
.budget-bar{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin-top:10px;padding:8px 10px;background:rgba(13,13,13,.92);backdrop-filter:blur(6px);border:1px solid var(--line);border-radius:12px}
.budget-lbl{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:var(--gold)}
.budget-bar .muted{flex:1;min-width:220px}
.budget-note:empty{display:none}
[data-cost][hidden],tr.ev-row[hidden]{display:none!important}
main>section:not(.hero):not(#highlights):not(#overnight){content-visibility:auto;contain-intrinsic-size:auto 900px}
.hl-grid{display:grid;grid-template-columns:1.15fr 1fr;gap:14px}
.hl-card{margin-top:14px}
.hl-grid>*,.hl-split>*{min-width:0}
.hl-split{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.hl-sub h4{font-size:13px;color:var(--gold-2);margin-bottom:6px}
.hl-list{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:8px;font-size:13px}
.hl-list li[data-iid]{cursor:pointer}
.hl-table td:first-child{min-width:170px}
.hl-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px}
.hl-net{margin-left:auto;font-weight:700;font-variant-numeric:tabular-nums}
.wl-tags{display:inline-flex;gap:6px;align-items:center}
tr[data-iid],.wl-item[data-iid]{cursor:pointer}
.dr-open{font:inherit;font-size:12px;line-height:1;margin-left:6px;padding:3px 6px;min-width:26px;min-height:24px;border-radius:7px;border:1px solid var(--line);background:var(--surface-2);color:var(--gold-2);cursor:pointer;vertical-align:middle}
.dr-open:hover{border-color:var(--gold)}
.dr-open:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.drawer-scrim{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:40}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(760px,100%);overflow-y:auto;z-index:41;background:var(--surface);border-left:1px solid var(--ring);box-shadow:-20px 0 60px rgba(0,0,0,.5);padding:16px 20px 28px;overscroll-behavior:contain}
.drawer[hidden],.drawer-scrim[hidden]{display:none}
.drawer:focus{outline:none}
body.drawer-open{overflow:hidden}
.drawer-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;position:sticky;top:-16px;background:var(--surface);padding:6px 0 10px;z-index:2;border-bottom:1px solid var(--line)}
.drawer-head h2{font-size:18px}
.drawer-head p{margin:2px 0 0}
.dr-h{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:16px 0 8px}
.dr-chart{position:relative}
.dr-chart svg{width:100%;height:auto;display:block;touch-action:pan-y}
.dr-grid-l{stroke:var(--line);stroke-width:1}
.dr-ax{fill:var(--muted);font-size:10px;font-variant-numeric:tabular-nums}
.dr-lbl{fill:var(--ink-2);font-size:10px}
.dr-ref{stroke:var(--ink-2);stroke-width:1;stroke-dasharray:2 3;opacity:.7}
.dr-band{fill:rgba(255,255,255,.05)}
.dr-cross{stroke:var(--axis);stroke-width:1}
.dr-tip{position:absolute;top:6px;min-width:150px;background:#0d0d0d;border:1px solid rgba(255,255,255,.12);border-radius:8px;padding:6px 9px;font-size:12px;pointer-events:none}
.dr-legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--ink-2);margin-top:6px}
.sw{display:inline-block;width:14px;height:0;border-top:2px solid var(--c);margin-right:5px;vertical-align:middle}
.sw.dash{border-top-style:dashed}
.sw.dot{width:8px;height:8px;border:0;border-radius:50%;background:var(--c)}
.dr-grid{grid-template-columns:1fr}
@media (max-width:1100px){.hl-grid{grid-template-columns:1fr}}
@media (max-width:700px){.hl-split{grid-template-columns:1fr}.drawer{padding:12px 14px 24px}.budget-bar{position:static}}

footer{margin-top:40px;padding-top:18px;border-top:1px solid var(--line);font-size:13px;color:var(--ink-2)}
footer p{margin:6px 0}

/* run scan now + freshness */
.scanbar{grid-column:1/-1;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px 16px;padding:10px 14px;background:var(--surface);border:1px solid var(--ring);border-radius:12px}
.fresh{display:flex;flex-wrap:wrap;align-items:center;gap:6px 16px;font-size:13px;color:var(--ink-2);font-variant-numeric:tabular-nums}
.fresh b{color:var(--ink);font-weight:600}
.scan-actions{display:flex;gap:8px;align-items:center}
.btn{font:inherit;font-size:13px;font-weight:600;color:var(--ink);background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:8px 14px;min-height:40px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;gap:6px}
.btn:hover{border-color:var(--gold)}
.btn:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.btn[disabled]{opacity:.65;cursor:progress}
.btn.primary,.scan-btn{background:linear-gradient(180deg,#f3d27a,#e2b552);color:#2b1f04;border-color:#a77a1c}
.scan-btn{font-size:14px;padding:9px 18px;box-shadow:0 2px 14px rgba(226,181,82,.25)}
.btn.danger{color:#ef6262}
.icon-btn{width:40px;padding:0;font-size:17px}
.small-btn{min-height:30px;padding:4px 10px;font-size:12px}
.scan-status{flex-basis:100%;display:flex;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--line)}
.scanbar [hidden],.modal [hidden]{display:none!important}
.scan-status-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;font-size:13px}
.scan-status-links{display:flex;gap:8px;align-items:center;margin-left:auto}
.scan-progress{height:6px;background:var(--surface-2);border-radius:999px;overflow:hidden}
.scan-progress>div{height:100%;width:0;background:var(--gold);border-radius:999px;transition:width .4s}
.scan-progress.indet>div{width:30%;animation:scan-indet 1.4s ease-in-out infinite}
.scan-progress.ok>div{background:var(--good)}.scan-progress.bad>div{background:var(--critical)}
@keyframes scan-indet{from{transform:translateX(-100%)}to{transform:translateX(340%)}}
@media (prefers-reduced-motion:reduce){.scan-progress.indet>div{animation:none;width:100%;opacity:.5}}
dialog.modal{width:min(580px,calc(100% - 24px));max-height:calc(100% - 24px);overflow:auto;padding:0;background:var(--surface);color:var(--ink);border:1px solid var(--ring);border-radius:16px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
dialog.modal::backdrop{background:rgba(0,0,0,.65)}
.modal-inner{padding:18px 20px;font-size:14px}
.modal-inner p{margin:10px 0}
.modal-head{display:flex;align-items:center;justify-content:space-between;gap:12px}
.modal-head h2{font-size:18px}
.steps{margin:8px 0 14px;padding-left:22px;color:var(--ink-2)}.steps li{margin:6px 0}
.modal-inner code{font-size:12px;background:var(--surface-2);padding:1px 5px;border-radius:5px;word-break:break-all}
.field-label{display:block;font-weight:600;font-size:13px;margin-bottom:6px}
.token-row{display:flex;gap:8px}
.token-row input{flex:1;min-width:0;font:inherit;font-size:14px;color:var(--ink);background:var(--page);border:1px solid var(--line);border-radius:10px;padding:8px 12px;min-height:40px}
.modal-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:4px}
.fallback{padding-top:10px;border-top:1px solid var(--line)}
@media (max-width:1100px){
  .kpis{grid-template-columns:repeat(3,1fr)}
  .sc-grid,.fah-grid{grid-template-columns:repeat(4,1fr)}
  .charts,.capital-grid,.hero{grid-template-columns:1fr}
  .hero-play{border-right:0;border-bottom:1px solid rgba(226,181,82,.22)}
  .tiers{grid-template-columns:1fr}
}
@media (max-width:700px){
  .wrap{padding:14px 12px 30px}
  .top{grid-template-columns:1fr}
  .scan-actions{width:100%}
  .scan-btn{flex:1}
  .scan-status-links{margin-left:0}
  .meta{justify-content:flex-start}
  h1{font-size:18px}
  .hero-top{font-size:17px}
  .kpis{grid-template-columns:1fr 1fr;gap:10px}
  .kpi-value{font-size:21px}
  .sc-grid,.fah-grid{grid-template-columns:repeat(2,1fr)}
  .movers{grid-template-columns:1fr}
  .facts{grid-template-columns:1fr}
  .on-src{margin-left:0}
  .on-table thead{display:none}
  .on-table,.on-table tbody,.on-table tr,.on-table td{display:block;width:100%}
  .on-table tr{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:10px}
  .on-table td{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;padding:4px 0;border-bottom:1px solid rgba(255,255,255,.04);text-align:right}
  .on-table td:last-child{border-bottom:0}
  .on-table td:first-child{min-width:0;padding-bottom:6px;margin-bottom:2px;border-bottom:1px solid var(--line)}
  .on-table td::before{content:attr(data-label);font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);text-align:left;flex:none}
  .on-val{text-align:right;min-width:0}
  .on-table td[data-label="Why / Risk"]{flex-direction:column;align-items:flex-start;text-align:left;min-width:0}
  .on-table tr.has-ev{border-radius:10px 10px 0 0;margin-bottom:0;border-bottom:0}
  .on-table tr.ev-row{border-radius:0 0 10px 10px;border-top:0;margin-top:-1px;padding-top:0}
  .on-table tr.ev-row td{display:block;text-align:left}
  .on-table tr.ev-row td::before{content:none}
  .wl-grid{grid-template-columns:1fr}
  .chart-box{height:280px}
  input[type=search]{max-width:none}
}
@media (max-width:400px){.kpis{grid-template-columns:1fr}}
@media print{.scan-actions,.scan-status{display:none}body{background:#fff;color:#000}.card,.kpi,.action,.trap{break-inside:avoid}}
"""

JS = r"""
(function(){
  "use strict";
  /* ---------------- payload (compact columnar encoding, see build_dashboard.pack) ---------------- */
  function unpackCol(c){
    if (c && !Array.isArray(c) && c.$d) return c.i ? c.i.map(i => c.$d[i]) : new Array(c.n).fill(c.$d[0]);
    return unpack(c);
  }
  function unpack(o){
    if (Array.isArray(o)) return o.map(unpack);
    if (o && typeof o === "object") {
      if (o.$t) {
        const cols = o.c.map(unpackCol), n = cols.length ? cols[0].length : 0, out = new Array(n);
        for (let i = 0; i < n; i++) { const r = {}; o.$t.forEach((k, j) => { r[k] = cols[j][i]; }); out[i] = r; }
        return out;
      }
      if (o.$m) {
        const cols = o.c.map(unpackCol), out = {};
        o.$m.forEach((k, i) => { out[k] = cols.map(c => c[i]); });
        return out;
      }
      const r = {};
      for (const k in o) r[k] = unpack(o[k]);
      return r;
    }
    return o;
  }
  const P = unpack(JSON.parse(document.getElementById("payload").textContent));
  const C = P.colors;
  P.q = P.q || {}; P.qx = P.qx || {};
  let histPromise = null;
  function loadHist(){
    // drawer price series: data/drawer_history.json, fetched once on the first drawer open
    if (P.h) return Promise.resolve(P.h);
    if (!histPromise) histPromise = fetch(P.hsrc, {cache: "force-cache"})
      .then(r => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(h => { P.h = h; return h; })
      .catch(e => { histPromise = null; throw e; });
    return histPromise;
  }

  /* ---------------- perf helpers: debounce + lazy (render near viewport, idle fallback) ---------------- */
  function debounce(fn, ms){
    let t = null;
    return function(){ const a = arguments, self = this; clearTimeout(t); t = setTimeout(() => fn.apply(self, a), ms); };
  }
  const SEARCH_DEBOUNCE_MS = 150;
  function onSearch(id, fn){
    const el = document.getElementById(id);
    if (el) el.addEventListener("input", debounce(e => fn(e.target.value.trim()), SEARCH_DEBOUNCE_MS));
  }
  const lazyQueue = [];
  function whenVisible(id, fn){
    const el = document.getElementById(id);
    if (!el) return;
    let done = false;
    const run = () => { if (done) return; done = true; try { fn(); } catch (e) { console.error(e); } };
    lazyQueue.push(run);
    if (!("IntersectionObserver" in window)) { run(); return; }
    const io = new IntersectionObserver(entries => {
      if (entries.some(en => en.isIntersecting)) { io.disconnect(); run(); }
    }, {rootMargin: "600px 0px"});
    io.observe(el);
  }
  function drainLazy(){
    // safe fallback: render whatever is still pending, one section per idle slot
    const idle = window.requestIdleCallback || (cb => setTimeout(cb, 200));
    const next = () => { const f = lazyQueue.shift(); if (!f) return; f(); idle(next, {timeout: 2000}); };
    idle(next, {timeout: 2000});
  }
  if (document.readyState === "complete") setTimeout(drainLazy, 1500);
  else window.addEventListener("load", () => setTimeout(drainLazy, 1500));

  /* ---------------- budget pills (copper; 0 = All) ---------------- */
  const BUDGET_KEY = "fahd_budget_g";
  let budgetG = 250;
  try { const v = localStorage.getItem(BUDGET_KEY); if (v !== null && /^\d+$/.test(v)) budgetG = +v; } catch (e) { /* storage off */ }
  const budgetRenders = [];
  function overBudget(cost){ return budgetG > 0 && typeof cost === "number" && isFinite(cost) && cost > budgetG * 10000; }
  function budgetNote(hidden){ return hidden ? hidden + " over the " + budgetG + "g budget hidden" : ""; }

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
  function tone(v){ return (v === null || v === undefined || isNaN(v) || !v) ? "" : (v > 0 ? "pos" : "neg"); }
  function esc(s){ return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch])); }
  function dayLabel(d){
    const dt = new Date(d + "T12:00:00Z");
    return dt.toLocaleDateString("en-US", {weekday:"short", month:"short", day:"numeric", timeZone:"UTC"});
  }
  function num(v){ return (typeof v === "number" && isFinite(v)) ? v : null; }
  /* ---------------- factual evidence (mirror of build_dashboard.evidence_body) ---------------- */
  function quantRec(id){
    const vals = P.q[String(id)] || P.qx[String(id)];
    if (!vals) return null;
    const r = {};
    P.qf.forEach((path, i) => {
      const keys = path.split("."); let o = r;
      keys.slice(0, -1).forEach(k => { o = o[k] = o[k] || {}; });
      o[keys[keys.length - 1]] = vals[i];
    });
    if (typeof r.signals === "string") {  // "value:1,trend:-" (see build_dashboard.encode_signals)
      const sg = {};
      r.signals.split(",").filter(Boolean).forEach(kv => { const p = kv.split(":"); sg[p[0]] = p[1] === "1" ? true : p[1] === "0" ? false : null; });
      r.signals = sg;
    }
    return r;
  }
  const EVN = v => (v === null || v === undefined) ? "—" : esc(v);
  function chip(text, cls, title){ return '<span class="ev-chip ' + (cls || "") + '"' + (title ? ' title="' + esc(title) + '"' : "") + ">" + text + "</span>"; }
  function na(label, n){ return chip(esc(label) + ": insufficient data (" + esc(n) + ")", "ev-na"); }
  function gn(v, n){ return num(v) !== null ? gold(v) + ' <span class="muted">(n=' + EVN(n) + ")</span>" : '<span class="muted">insufficient data (n=' + EVN(n) + ")</span>"; }
  function sgn(v, d){ return (v > 0 ? "+" : "") + v.toFixed(d); }
  function evRow(l, v){ return "<div><dt>" + esc(l) + "</dt><dd>" + v + "</dd></div>"; }
  const SIG = {value: "Value", trend: "Trend", margin: "Margin", intraday: "Night dip", zscore: "Z-score", reset: "Reset"};
  const CPL = {sample: "Samples", depth: "Depth", liquidity: "Liquidity", volatility: "Volatility", agreement: "Agreement", track_record: "Track record"};
  const BAND = {high: ["●", "good"], medium: ["◆", "warning"], low: ["○", "neutral"]};
  function evidenceHTML(r, strat){
    const c = [];
    const useMed14 = num(r.med14) !== null;
    const ref = useMed14 ? r.med14 : r.med7, refL = useMed14 ? "14d" : "7d", refN = useMed14 ? r.n14 : r.n7;
    if (num(r.cur) !== null && num(ref) !== null) {
      const z = num(r.z) !== null ? ", z " + sgn(r.z, 1) : "";
      c.push(chip("Now <b>" + gold(r.cur) + "</b> vs " + refL + " med " + gold(ref) + ' (<span class="' + tone(-(r.pct_vs_med || 0)) + '">' + pct(r.pct_vs_med) + "</span>" + z + ", n=" + EVN(refN) + ")"));
    } else c.push(na("Now vs median", "now " + gold(r.cur) + ", n=" + (r.n14 || 0) + " days"));
    const tr = r.trend || {};
    if (num(tr.slope_pct_d) !== null) c.push(chip('Trend <b class="' + tone(tr.slope_pct_d) + '">' + sgn(tr.slope_pct_d, 2) + "%/d</b> (R² " + (tr.r2 || 0).toFixed(2) + ", n=" + EVN(tr.n) + ")"));
    else c.push(na("Trend", "n=" + (tr.n || 0) + " days"));
    const it = r.intraday || {}, late = it.late || {}, prime = it.prime || {};
    if (num(it.late_vs_prime_pct) !== null) {
      const lbl = prime.label === "5–10 PM" ? "prime" : esc(prime.label || "prime");
      const src = {runs: "our scans", "fah_hourly+runs": "Forever AH hourly + our scans"}[it.src] || "Forever AH hourly";
      c.push(chip("Night vs " + lbl + ' <b class="' + tone(-it.late_vs_prime_pct) + '">' + sgn(it.late_vs_prime_pct, 1) + "%</b> (n=" + EVN(late.n) + "/" + EVN(prime.n) + ")", "",
        "Late night 10 PM–2 AM CT avg " + gold(late.avg) + " vs " + prime.label + " CT avg " + gold(prime.avg) + " · source: " + src));
    } else c.push(na("Night vs prime", "n=" + (late.n || 0) + "/" + (prime.n || 0)));
    const lq = r.liq || {};
    if (num(lq.score) !== null) c.push(chip("Liquidity <b>" + lq.score + "</b>/100 (" + EVN(lq.auctions) + " auc · " + EVN(lq.qty) + " qty" + (num(lq.sold_per_day) !== null ? " · " + Math.round(lq.sold_per_day).toLocaleString("en-US") + " sold/d" : " · sold/d n/a") + ")"));
    else c.push(na("Liquidity", "no live listing"));
    const tg = r.targets || {};
    if (num(tg.sell) !== null) c.push(chip("Buy ≤ <b>" + gold(tg.buy) + "</b> → Sell <b>" + gold(tg.sell) + '</b> = <b class="' + tone(tg.net) + '">' + gold(tg.net, true) + "</b>/u net after 5% cut", "ev-tgt",
      "sell = min(7d med, 14d med, now median); buy cap = sell × 0.95 / 1.10 = " + gold(tg.buy_cap) + "; ROI " + pct(tg.roi_pct)));
    else c.push(na("Buy/sell targets", "n=" + (r.n7 || 0) + " days in 7d"));
    const b = BAND[r.conf_band] || BAND.low, ag = r.agree || [0, 0];
    c.push('<span class="badge ' + b[1] + '" title="Confidence 0–100 · signals agreeing ' + ag[0] + "/" + ag[1] + '">' + b[0] + " Conf " + EVN(r.conf) + "</span>");
    return '<details class="ev"><summary>' + c.join("") + ((P.wr && P.wr[strat]) || "") + '</summary><dl class="ev-grid">' + evidenceRows(r).join("") + "</dl></details>";
  }
  function evidenceRows(r){
    const tr = r.trend || {}, it = r.intraday || {}, prime = it.prime || {}, lq = r.liq || {}, tg = r.targets || {};
    const ag = r.agree || [0, 0];
    const d = [];
    d.push(evRow("Median 7d / 14d", gn(r.med7, r.n7) + " · " + gn(r.med14, r.n14)));
    d.push(evRow("SMA 7d / 14d", gn(r.sma7, r.n7) + " · " + gn(r.sma14, r.n14)));
    d.push(evRow("EMA 7 / 14", gn(r.ema7, r.n_ema) + " · " + gn(r.ema14, r.n_ema)));
    const bb = r.bb || {};
    d.push(evRow("Bands / z-score", (num(bb.lo) !== null ? gold(bb.lo) + " – " + gold(bb.hi) + ' <span class="muted">(SMA' + bb.win + " ± 2σ, n=" + bb.n + ")</span>" : '<span class="muted">insufficient data (n=' + EVN(r.n14 || 0) + ")</span>") + (num(r.z) !== null ? " · z " + sgn(r.z, 2) : "")));
    const vol = r.vol || {};
    d.push(evRow("Volatility", num(vol.pct) !== null ? vol.pct.toFixed(1) + '% daily <span class="muted">(n=' + EVN(vol.n) + " returns)</span>" : '<span class="muted">insufficient data (n=' + EVN(vol.n || 0) + " returns)</span>"));
    const srcL = {runs: "our per-run scans", fah_hourly: "Forever AH 14d hourly", "fah_hourly+runs": "Forever AH 14d hourly + our per-run scans (sample-weighted)"}[it.src] || "none yet";
    d.push(evRow("Intraday CT", [["late", "10 PM–2 AM"], ["prime", prime.label || "5–10 PM"], ["morning", "8 AM–12 PM"]].map(([k, l]) => esc(l) + " " + gn((it[k] || {}).avg, (it[k] || {}).n || 0)).join(" · ") + ' <span class="muted">· ' + esc(srcL) + "</span>"));
    const rs = r.reset || {};
    d.push(evRow("Tue 9 AM CT reset", num(rs.pct) !== null ? '<b class="' + tone(rs.pct) + '">' + sgn(rs.pct, 1) + '%</b> 24h after vs before <span class="muted">(' + rs.weeks + " reset(s), n=" + rs.n_pre + "/" + rs.n_post + ")</span>"
      : '<span class="muted">insufficient data (0 resets with n≥2 per side; n=' + EVN(rs.n_pre || 0) + "/" + EVN(rs.n_post || 0) + ")</span>"));
    d.push(evRow("Depth / wall", EVN(lq.q5) + " within 5% of min" + (num(lq.wall_pct) !== null ? " (" + Math.round(lq.wall_pct) + "% of supply)" : "") + " · " + EVN(lq.q15) + " within 15%"));
    if (num(tg.sell) !== null) d.push(evRow("Targets", "buy cap " + gold(tg.buy_cap) + " · ROI " + pct(tg.roi_pct) + " · " + (tg.buy_now ? "buy now (min ≤ cap)" : "wait for dip to cap")));
    const sg = r.signals || {};
    d.push(evRow("Signals", Object.keys(sg).map(k => '<span class="' + (sg[k] === true ? "pos" : sg[k] === false ? "neg" : "muted") + '">' + (sg[k] === true ? "✓" : sg[k] === false ? "✗" : "–") + " " + esc(SIG[k] || k) + "</span>").join(" ") + ' <span class="muted">(' + ag[0] + "/" + ag[1] + " agree)</span>"));
    const cp = r.conf_parts || [];
    d.push(evRow("Confidence", "<b>" + EVN(r.conf) + "</b>/100 = " + Object.keys(P.cw).map((k, i) => CPL[k] + " " + (+(cp[i] || 0).toFixed(1)) + "/" + P.cw[k]).join(" · ")));
    d.push(evRow("Data", EVN(r.days) + " days observed · " + EVN(r.runs) + " per-run snapshots · " + EVN(r.obs) + " obs in 14d"));
    return d;
  }
  document.addEventListener("toggle", e => {
    const det = e.target;
    if (!det.matches || !det.matches("details.ev[data-ev-iid]") || !det.open || det.dataset.filled) return;
    const r = quantRec(det.dataset.evIid), dl = det.querySelector("dl");
    if (dl) dl.innerHTML = r ? evidenceRows(r).join("") : '<div><dd class="ev-na">insufficient data (no quant record)</dd></div>';
    det.dataset.filled = "1";
  }, true);
  function evidence(id, strat){
    if (id === null || id === undefined) return "";
    const r = quantRec(id);
    return r ? evidenceHTML(r, strat) : "";
  }

  /* ---------------- chart data tables ---------------- */
  function dataTable(el, labels, series, fmt){
    if (!el) return;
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
  function chartsOffline(){
    const off = document.getElementById("chart-offline");
    if (off) off.hidden = false;
    document.querySelectorAll(".chart-box").forEach(b => { b.innerHTML = '<p class="empty">Chart unavailable offline — open “View data table”.</p>'; b.style.height = "auto"; });
  }
  function initCharts(){
    if (typeof window.Chart === "undefined") { chartsOffline(); return; }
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

    const cdModes = {
      margin: {sets: P.cd.margin.map((s, i) => ds(s, i)), tip: ctx => " " + ctx.dataset.label + ": " + gold(ctx.parsed.y, true) + " net"},
      price: {sets: P.cd.price.map((s, i) => ds(s, i)), tip: ctx => " " + ctx.dataset.label + ": " + gold(ctx.parsed.y)}
    };
    const cdChart = new Chart(document.getElementById("chart-cd"), {
      type: "line",
      data: {labels: P.cd.labels.map(dayLabel), datasets: cdModes.margin.sets},
      options: baseOpts(goldTick, cdModes.margin.tip)
    });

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

  whenVisible("charts", () => {
    if (typeof window.Chart !== "undefined") { initCharts(); return; }
    const sc = document.createElement("script");
    sc.src = "__CHART_JS__";
    sc.async = true;
    sc.onload = initCharts;
    sc.onerror = chartsOffline;
    document.head.appendChild(sc);
  });

  /* ---------------- sortable helper ---------------- */
  function markSorted(table, th, dir){
    table.querySelectorAll("th").forEach(x => { x.classList.remove("sorted", "asc", "desc"); if (x.hasAttribute("aria-sort")) x.setAttribute("aria-sort", "none"); });
    th.classList.add("sorted", dir);
    th.setAttribute("aria-sort", dir === "asc" ? "ascending" : "descending");
  }
  function sortable(table, state, render){
    if (!table) return;
    table.querySelectorAll("th[data-key]").forEach(th => {
      th.tabIndex = 0;
      th.setAttribute("aria-sort", th.dataset.key === state.key ? (state.dir === "asc" ? "ascending" : "descending") : "none");
      const go = () => {
        const k = th.dataset.key;
        state.dir = (state.key === k && state.dir === "desc") ? "asc" : "desc";
        state.key = k;
        markSorted(table, th, state.dir);
        render();
      };
      th.addEventListener("click", go);
      th.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
    });
  }
  function cmpVals(x, y, dir){
    const nx = x === null || x === undefined || x === "" || (typeof x === "number" && !isFinite(x));
    const ny = y === null || y === undefined || y === "" || (typeof y === "number" && !isFinite(y));
    if (nx || ny) return nx === ny ? 0 : (nx ? 1 : -1);  // missing values sort last in both directions
    const r = (typeof x === "number" && typeof y === "number") ? x - y : String(x).localeCompare(String(y), "en", {numeric: true, sensitivity: "base"});
    return dir === "asc" ? r : -r;
  }
  function cmp(key, dir){ return (a, b) => cmpVals(a[key], b[key], dir); }
  function drBtn(id, name){
    return (id === null || id === undefined) ? "" : '<button type="button" class="dr-open" data-iid="' + esc(id) + '" aria-haspopup="dialog" aria-controls="drawer" aria-label="Item details: ' + esc(name) + '" title="Price history &amp; full math">⤢</button>';
  }
  function drAttrs(id, name){ return (id === null || id === undefined) ? "" : ' data-iid="' + esc(id) + '" data-name="' + esc(name) + '"'; }

  /* ---------------- full-AH opportunity scanner ---------------- */
  const fahTable = document.getElementById("fah-table");
  if (fahTable && P.full_ah && P.full_ah.length) whenVisible("full-ah", () => {
    const fahState = {key: "spread_pct", dir: "desc", sig: "all", q: ""};
    const fahBody = fahTable.querySelector("tbody");
    function renderFah(){
      const q = fahState.q.toLowerCase();
      let hidden = 0;
      const rows = P.full_ah.filter(r =>
        (fahState.sig === "all" || r.signal === fahState.sig) &&
        (!q || (r.name + " " + r.cat_label + " #" + r.item_id + " " + r.reason).toLowerCase().includes(q))
      ).filter(r => overBudget(r.min_buyout) ? (hidden++, false) : true).sort(cmp(fahState.key, fahState.dir));
      fahBody.innerHTML = rows.length ? rows.map(r => {
        const refLbl = r.ref_source === "14d_median" ? "14d med" : "AH med";
        const w5p = num(r.wall_ratio_5pct) !== null ? (r.wall_ratio_5pct * 100).toFixed(0) + "%" : "—";
        const wallCls = (num(r.wall_ratio_5pct) >= 0.55) ? "neg" : (num(r.wall_ratio_5pct) <= 0.2 ? "pos" : "");
        return "<tr" + drAttrs(r.item_id, r.name) + "><td><b>" + esc(r.name) + '</b> <span class="muted small">#' + esc(r.item_id) + '</span>' + drBtn(r.item_id, r.name) +
          '<div class="reag">' + esc(r.cat_label) + " · " + esc(r.reason) + "</div>" + evidence(r.signal === "buyout_wall_trap" ? null : r.item_id, "Flips") + "</td>" +
          '<td><span class="badge ' + esc(r.sig_cls) + '">' + esc(r.sig_label) + "</span></td>" +
          '<td class="num">' + gold(r.min_buyout) + "</td>" +
          '<td class="num">' + gold(r.ref_price) + '<div class="reag">' + esc(refLbl) + "</div></td>" +
          '<td class="num ' + (num(r.spread_pct) >= 15 ? "pos" : "") + '">' + pct(r.spread_pct) + '<div class="reag">' + (num(r.spread_ratio) !== null ? r.spread_ratio.toFixed(2) + "x" : "") + "</div></td>" +
          '<td class="num ' + wallCls + '">' + esc(r.qty_within_5pct) + " / " + esc(r.qty_within_15pct) + '<div class="reag">' + esc(w5p) + " within 5%</div></td>" +
          '<td class="num">' + (num(r.total_qty) !== null ? r.total_qty.toLocaleString("en-US") : "—") + '<div class="reag">' + esc(r.auction_count) + " auc</div></td>" +
          '<td class="num ' + tone(r.net_unit_profit) + '"><b>' + gold(r.net_unit_profit, true) + '</b><div class="reag">' + pct(r.net_roi_pct) + "</div></td></tr>";
      }).join("") : '<tr><td colspan="8" class="empty">No Full-AH signals match this filter.</td></tr>';
      const cnt = document.getElementById("fah-count");
      if (cnt) cnt.textContent = rows.length + " signals" + (hidden ? " · " + budgetNote(hidden) : "");
    }
    budgetRenders.push(renderFah);
    sortable(fahTable, fahState, renderFah);
    const ftabs = document.getElementById("fah-tabs");
    if (ftabs) ftabs.addEventListener("click", e => {
      const btn = e.target.closest("button"); if (!btn) return;
      ftabs.querySelectorAll("button").forEach(b => b.classList.toggle("active", b === btn));
      fahState.sig = btn.dataset.sig; renderFah();
    });
    onSearch("fah-search", v => { fahState.q = v; renderFah(); });
    renderFah();
  });

  /* ---------------- cycle timing table ---------------- */
  const cycleTable = document.getElementById("cycle-table");
  if (cycleTable && P.cycles && P.cycles.length) whenVisible("cycles", () => {
    const cycleState = {key: "peak_prem", dir: "desc", q: ""};
    const cycleBody = cycleTable.querySelector("tbody");
    function renderCycles(){
      const q = cycleState.q.toLowerCase();
      const rows = P.cycles.filter(r => !q || (r.name + " " + r.cat + " " + (r.buy_win || "") + " " + (r.sell_win || "")).toLowerCase().includes(q))
        .sort(cmp(cycleState.key, cycleState.dir));
      cycleBody.innerHTML = rows.length ? rows.map(r => {
        const pk = num(r.peak_prem) !== null ? (pct(r.peak_prem) + '<div class="reag">' + (num(r.peak_ratio) !== null ? r.peak_ratio.toFixed(2) + "x" : "") + "</div>") : "—";
        const rst = num(r.reset_pct) !== null ? (pct(r.reset_pct) + '<div class="reag">' + (num(r.reset_ratio) !== null ? r.reset_ratio.toFixed(2) + "x" : "") + "</div>") : "—";
        const band = (num(r.p25) !== null && num(r.p75) !== null) ? ('<div class="reag">p25 ' + gold(r.p25) + " · p75 " + gold(r.p75) + "</div>") : "";
        return "<tr><td><b>" + esc(r.name) + '</b><div class="reag">' + esc(r.res) + " · " + esc(r.days) + "d" + (num(r.age) !== null ? " · cached " + r.age.toFixed(1) + "h" : "") + "</div>" + band + "</td>" +
          '<td><span class="prof-tag">' + esc(r.cat) + "</span></td>" +
          '<td class="num ' + tone(r.peak_prem) + '">' + pk + "</td>" +
          '<td class="num ' + tone(r.reset_pct) + '">' + rst + "</td>" +
          '<td class="num ' + tone(r.t7) + '">' + pct(r.t7) + "</td>" +
          '<td class="num ' + tone(r.t14) + '">' + pct(r.t14) + "</td>" +
          '<td class="num ' + tone(r.t30) + '">' + pct(r.t30) + "</td>" +
          '<td class="num">' + (num(r.iqr) !== null ? r.iqr.toFixed(1) + "%" : "—") + "</td>" +
          '<td class="num">' + (num(r.spd) !== null ? r.spd.toFixed(0) : "—") + "</td>" +
          '<td class="small"><div><span class="pos">Buy:</span> ' + esc(r.buy_win || "—") + '</div><div><span class="info-txt">Sell:</span> ' + esc(r.sell_win || "—") + "</div></td></tr>";
      }).join("") : '<tr><td colspan="10" class="empty">No cycle items match.</td></tr>';
    }
    sortable(cycleTable, cycleState, renderCycles);
    onSearch("cycle-search", v => { cycleState.q = v; renderCycles(); });
    renderCycles();
  });

  /* ---------------- expanded market opportunity radar ---------------- */
  const oppTable = document.getElementById("opp-table");
  if (oppTable && P.opp && P.opp.length) whenVisible("opportunity-radar", () => {
    const oppState = {key: "spd", dir: "desc", cat: "all", q: "", flagsOnly: false};
    const oppBody = oppTable.querySelector("tbody");
    function renderOpp(){
      const q = oppState.q.toLowerCase();
      let hidden = 0;
      const rows = P.opp.filter(r =>
        (oppState.cat === "all" || r.cat === oppState.cat) &&
        (!oppState.flagsOnly || r.in_deals || r.in_movers) &&
        (!q || (r.name + " " + r.cat_label).toLowerCase().includes(q))
      ).filter(r => overBudget(r.price) ? (hidden++, false) : true).sort(cmp(oppState.key, oppState.dir));
      oppBody.innerHTML = rows.length ? rows.map(r => {
        const flags = (r.is_tracked ? '<span class="flag-mini trk">CORE</span>' : "") +
          (r.in_deals ? '<span class="flag-mini deal">DEAL</span>' : "") +
          (r.in_movers ? '<span class="flag-mini mover">MOVER</span>' : "");
        return "<tr" + drAttrs(r.id, r.name) + "><td><b>" + esc(r.name) + "</b>" + flags + drBtn(r.id, r.name) + "</td>" +
          '<td><span class="prof-tag">' + esc(r.cat_label) + "</span></td>" +
          '<td class="num">' + gold(r.price) + "</td>" +
          '<td class="num">' + gold(r.mv) + "</td>" +
          '<td class="num ' + (num(r.disc) >= 10 ? "pos" : num(r.disc) <= -15 ? "neg" : "") + '">' + (num(r.disc) !== null ? r.disc.toFixed(0) + "%" : "—") + "</td>" +
          '<td class="num ' + tone(r.c24) + '">' + pct(r.c24) + "</td>" +
          '<td class="num ' + tone(r.c7) + '">' + pct(r.c7) + "</td>" +
          '<td class="num">' + (num(r.spd) !== null ? r.spd.toLocaleString("en-US", {maximumFractionDigits: 1}) : "—") + "</td>" +
          '<td class="num">' + (num(r.qty) !== null ? r.qty.toLocaleString("en-US") : "—") + "</td></tr>";
      }).join("") : '<tr><td colspan="9" class="empty">No scanned items match.</td></tr>';
      const cnt = document.getElementById("opp-count");
      if (cnt) cnt.textContent = rows.length + " items" + (hidden ? " · " + budgetNote(hidden) : "");
    }
    budgetRenders.push(renderOpp);
    sortable(oppTable, oppState, renderOpp);
    const tabs = document.getElementById("opp-tabs");
    if (tabs) tabs.addEventListener("click", e => {
      const btn = e.target.closest("button"); if (!btn) return;
      tabs.querySelectorAll("button").forEach(b => b.classList.toggle("active", b === btn));
      oppState.cat = btn.dataset.cat; renderOpp();
    });
    const flg = document.getElementById("opp-flags");
    if (flg) flg.addEventListener("change", e => { oppState.flagsOnly = e.target.checked; renderOpp(); });
    onSearch("opp-search", v => { oppState.q = v; renderOpp(); });
    renderOpp();
  });

  /* ---------------- crafts ---------------- */
  if (document.getElementById("craft-table")) whenVisible("crafts", () => {
  const craftState = {key: "profit", dir: "desc", prof: "core", q: ""};
  const craftBody = document.querySelector("#craft-table tbody");
  function renderCrafts(){
    const q = craftState.q.toLowerCase();
    let hidden = 0;
    const rows = P.crafts.filter(r => {
      if (craftState.prof === "core" && r.prof !== "Alchemy" && r.prof !== "Tailoring") return false;
      if (craftState.prof !== "core" && craftState.prof !== "all" && r.prof !== craftState.prof) return false;
      return !q || (r.recipe + " " + r.reagents + " " + (r.cat || "")).toLowerCase().includes(q);
    }).filter(r => overBudget(r.cost) ? (hidden++, false) : true).sort(cmp(craftState.key, craftState.dir));
    craftBody.innerHTML = rows.length ? rows.map(r =>
      "<tr" + drAttrs(r.item_id, r.recipe) + "><td><b>" + esc(r.recipe) + "</b>" + (r.qty > 1 ? ' <span class="muted small">×' + r.qty + "</span>" : "") + drBtn(r.item_id, r.recipe) +
      '<div class="reag">' + esc(r.cat || "") + (r.reagents ? " · " + esc(r.reagents) : "") + "</div>" + evidence(r.item_id, r.strat) + "</td>" +
      '<td><span class="prof-tag">' + esc(r.prof) + "</span></td>" +
      '<td class="num">' + gold(r.cost) + '</td><td class="num">' + gold(r.value) + "</td>" +
      '<td class="num ' + tone(r.profit) + '"><b>' + gold(r.profit, true) + "</b></td>" +
      '<td class="num">' + (num(r.spd) !== null ? r.spd.toLocaleString("en-US", {maximumFractionDigits: 1}) : "—") + "</td></tr>").join("")
      : '<tr><td colspan="6" class="empty">No recipes match.</td></tr>';
    document.getElementById("craft-count").textContent = rows.length + " recipes" + (hidden ? " · " + budgetNote(hidden) : "");
  }
  budgetRenders.push(renderCrafts);
  sortable(document.getElementById("craft-table"), craftState, renderCrafts);
  document.getElementById("craft-tabs").addEventListener("click", e => {
    const btn = e.target.closest("button"); if (!btn) return;
    document.querySelectorAll("#craft-tabs button").forEach(b => b.classList.toggle("active", b === btn));
    craftState.prof = btn.dataset.prof; renderCrafts();
  });
  onSearch("craft-search", v => { craftState.q = v; renderCrafts(); });
  renderCrafts();
  });

  /* ---------------- deals ---------------- */
  if (document.getElementById("deal-table")) whenVisible("radar", () => {
  const dealState = {key: "profit", dir: "desc"};
  const dealBody = document.querySelector("#deal-table tbody");
  function renderDeals(){
    let hidden = 0;
    const rows = P.deals.filter(r => overBudget(r.buyout) ? (hidden++, false) : true).sort(cmp(dealState.key, dealState.dir));
    const dn = document.getElementById("deal-count");
    if (dn) dn.textContent = budgetNote(hidden);
    dealBody.innerHTML = rows.length ? rows.map(r =>
      "<tr><td><b>" + esc(r.name) + "</b>" + (r.time_left ? '<div class="reag">' + esc(r.time_left.replace("_", " ").toLowerCase()) + " time left</div>" : "") + "</td>" +
      '<td class="num">' + esc(r.quantity) + '</td><td class="num">' + gold(r.buyout) + '</td><td class="num">' + gold(r.unit) + "</td>" +
      '<td class="num">' + gold(r.mv) + '</td><td class="num">' + (num(r.disc) !== null ? r.disc.toFixed(0) + "%" : "—") + "</td>" +
      '<td class="num pos"><b>' + gold(r.profit, true) + "</b></td>" +
      '<td class="num">' + (num(r.spd) !== null ? r.spd.toFixed(0) : "—") + '</td><td class="num">' + (num(r.dts) !== null ? r.dts.toFixed(1) + "d" : "—") + "</td></tr>").join("")
      : '<tr><td colspan="9" class="empty">No liquid deals passed the filters in this snapshot.</td></tr>';
  }
  budgetRenders.push(renderDeals);
  sortable(document.getElementById("deal-table"), dealState, renderDeals);
  renderDeals();
  });

  /* ---------------- movers ---------------- */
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
    const src = document.getElementById("mover-src");
    if (src) src.textContent = m.src === "bnet_full_ah"
      ? "Source: Battle.net 100% AH scan median now vs " + (m.base || "baseline snapshot") + "; sold/day from Forever AH."
      : "Source: Forever AH movers endpoint.";
  }
  if (document.getElementById("mover-tabs")) whenVisible("movers", () => {
    document.getElementById("mover-tabs").addEventListener("click", e => {
      const btn = e.target.closest("button"); if (!btn) return;
      document.querySelectorAll("#mover-tabs button").forEach(b => b.classList.toggle("active", b === btn));
      renderMovers(btn.dataset.win);
    });
    renderMovers("h24");
  });

  /* ---------------- server-rendered tables: accessible, numeric-aware sort ---------------- */
  function cellKey(td){
    if (!td) return null;
    if (td.dataset.v !== undefined) return +td.dataset.v;
    const t = td.textContent.trim();
    if (!t || t === "—") return null;
    if (/^\d{4}-\d{2}-\d{2}/.test(t)) return t;
    const g = t.match(/^([+-])?\s*(?:([\d,]+)g)?\s*(?:(\d+)s)?\s*(?:(\d+)c)?(?=\s|$)/);
    if (g && (g[2] || g[3] || g[4])) {
      const v = (+(g[2] || "0").replace(/,/g, "")) * 10000 + (+(g[3] || 0)) * 100 + (+(g[4] || 0));
      return g[1] === "-" ? -v : v;
    }
    const n = t.match(/^[×x]?([+-]?[\d,]*\.?\d+)/);
    if (n) return parseFloat(n[1].replace(/,/g, ""));
    return t.toLowerCase();
  }
  function enhanceStatic(table){
    const head = table.tHead && table.tHead.rows[0];
    if (!head) return;
    const state = {col: -1, dir: "desc"};
    Array.from(head.cells).forEach((th, ci) => {
      th.tabIndex = 0;
      th.setAttribute("aria-sort", "none");
      const go = () => {
        state.dir = (state.col === ci && state.dir === "desc") ? "asc" : "desc";
        state.col = ci;
        markSorted(table, th, state.dir);
        const body = table.tBodies[0];
        if (!body) return;
        const groups = [];
        Array.from(body.rows).forEach(tr => {
          if (tr.classList.contains("ev-row") && groups.length) groups[groups.length - 1].push(tr);  // evidence row follows its item
          else groups.push([tr]);
        });
        groups.sort((a, b) => cmpVals(cellKey(a[0].cells[ci]), cellKey(b[0].cells[ci]), state.dir));
        const frag = document.createDocumentFragment();
        groups.forEach(gr => gr.forEach(tr => frag.appendChild(tr)));
        body.appendChild(frag);
      };
      th.addEventListener("click", go);
      th.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
    });
  }
  document.querySelectorAll("table.static-sort").forEach(enhanceStatic);

  /* ---------------- budget pills: static rows + JS tables ---------------- */
  function applyStaticBudget(){
    document.querySelectorAll("[data-budget]:not(button)").forEach(scope => {
      let hidden = 0;
      scope.querySelectorAll("[data-cost]").forEach(row => {
        const over = overBudget(+row.dataset.cost);
        row.hidden = over;
        if (over) hidden++;
        const nx = row.nextElementSibling;
        if (nx && nx.classList.contains("ev-row")) nx.hidden = over;
      });
      const note = document.querySelector('.budget-note[data-for="' + scope.dataset.budget + '"]');
      if (note) note.textContent = budgetNote(hidden);
    });
  }
  const budgetBar = document.getElementById("budget-bar");
  const pills = budgetBar ? Array.from(budgetBar.querySelectorAll("button[data-budget]")) : [];
  if (!pills.some(b => +b.dataset.budget === budgetG)) budgetG = 250;
  function setBudget(g, save){
    budgetG = g;
    pills.forEach(b => {
      const on = +b.dataset.budget === g;
      b.classList.toggle("active", on);
      b.setAttribute("aria-checked", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
    if (save) { try { localStorage.setItem(BUDGET_KEY, String(g)); } catch (e) { /* storage off */ } }
    applyStaticBudget();
    budgetRenders.forEach(f => f());
  }
  if (budgetBar) {
    budgetBar.addEventListener("click", e => { const b = e.target.closest("button[data-budget]"); if (b) setBudget(+b.dataset.budget, true); });
    budgetBar.addEventListener("keydown", e => {
      const i = pills.indexOf(document.activeElement);
      if (i < 0) return;
      const step = (e.key === "ArrowRight" || e.key === "ArrowDown") ? 1 : (e.key === "ArrowLeft" || e.key === "ArrowUp") ? -1 : 0;
      if (!step) return;
      e.preventDefault();
      const nb = pills[(i + step + pills.length) % pills.length];
      setBudget(+nb.dataset.budget, true);
      nb.focus();
    });
  }
  setBudget(budgetG, false);

  /* ---------------- item drawer: real history chart + full factual math ---------------- */
  const SER = {med: C[0], fd: C[1], min: C[2], run: C[3]};
  function drawerSeries(id){
    const H = P.h || {dates: [], runs: [], items: {}, fd: {}};
    const h = H.items[String(id)], fd = (H.fd || {})[String(id)];
    const out = {med: [], min: [], run: [], fd: [], fdSrc: fd ? fd[2] : null};
    const ts = d => Date.parse(d + "T12:00:00Z");
    if (h) {
      const first = h[0];
      h[1].forEach((v, i) => { const d = H.dates[first + i]; if (v > 0 && d) out.med.push({t: ts(d), v: v, d: d}); });
      h[2].forEach((v, i) => { const d = H.dates[first + i]; if (v > 0 && d) out.min.push({t: ts(d), v: v, d: d}); });
      h[3].forEach((ri, j) => { const r = H.runs[ri]; if (r) out.run.push({t: Date.parse(r), v: h[4][j], d: r.replace("T", " ").replace(/:\d\dZ$/, " UTC")}); });
    }
    if (fd) fd[0].forEach((d, i) => { if (num(fd[1][i]) !== null) out.fd.push({t: ts(d), v: fd[1][i], d: d}); });
    return out;
  }
  function chartSVG(s, r, width){
    const all = s.med.concat(s.min, s.run, s.fd);
    const n = all.length;
    if (n < 2) return '<p class="ev-na">Price history: insufficient data (n=' + n + " observations)</p>";
    const tg = (r && r.targets) || {}, bb = (r && r.bb) || {};
    const refs = [];
    if (num(tg.buy) !== null) refs.push({v: tg.buy, l: "buy ≤ " + gold(tg.buy)});
    if (num(tg.sell) !== null) refs.push({v: tg.sell, l: "sell " + gold(tg.sell)});
    const vals = all.map(p => p.v).concat(refs.map(x => x.v), num(bb.lo) !== null ? [bb.lo, bb.hi] : []);
    let lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    if (hi === lo) { hi += 1; lo = Math.max(0, lo - 1); }
    const padV = (hi - lo) * 0.08; lo = Math.max(0, lo - padV); hi += padV;
    let t0 = Math.min.apply(null, all.map(p => p.t)), t1 = Math.max.apply(null, all.map(p => p.t));
    if (t1 === t0) { t0 -= 43200000; t1 += 43200000; }
    // drawn at the drawer's real width so 10px labels stay 10px on phones
    const W = Math.round(Math.max(300, Math.min(720, width || 640))), H = W < 480 ? 210 : 230, L = 52, R = W < 480 ? 74 : 92, T = 12, B = 26;
    const x = t => L + (t - t0) / (t1 - t0) * (W - L - R), y = v => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
    const line = pts => pts.map((p, i) => (i ? "L" : "M") + x(p.t).toFixed(1) + " " + y(p.v).toFixed(1)).join(" ");
    let g = "";
    for (let i = 0; i <= 3; i++) {  // recessive grid + y ticks
      const v = lo + (hi - lo) * i / 3, yy = y(v).toFixed(1);
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + yy + '" y2="' + yy + '" class="dr-grid-l"/><text x="' + (L - 6) + '" y="' + yy + '" class="dr-ax" text-anchor="end" dy="3">' + esc(goldTick(v)) + "</text>";
    }
    if (num(bb.lo) !== null) g += '<rect x="' + L + '" width="' + (W - L - R) + '" y="' + y(bb.hi).toFixed(1) + '" height="' + Math.max(1, y(bb.lo) - y(bb.hi)).toFixed(1) + '" class="dr-band"><title>Bollinger SMA' + esc(bb.win) + " ± 2σ: " + esc(gold(bb.lo)) + " – " + esc(gold(bb.hi)) + "</title></rect>";
    refs.forEach(rf => { const yy = y(rf.v).toFixed(1); g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + yy + '" y2="' + yy + '" class="dr-ref"/><text x="' + (W - R + 4) + '" y="' + yy + '" dy="3" class="dr-ax">' + esc(rf.l) + "</text>"; });
    const ends = [];
    const ser = (pts, key, dash, label) => {
      if (!pts.length) return "";
      let out = pts.length > 1 ? '<path d="' + line(pts) + '" fill="none" stroke="' + SER[key] + '" stroke-width="2"' + (dash ? ' stroke-dasharray="5 4"' : "") + ' stroke-linejoin="round" stroke-linecap="round"/>' : "";
      const last = pts[pts.length - 1];
      out += '<circle cx="' + x(last.t).toFixed(1) + '" cy="' + y(last.v).toFixed(1) + '" r="4" fill="' + SER[key] + '" stroke="#1a1a19" stroke-width="2"/>';
      ends.push({y: y(last.v), l: label});
      return out;
    };
    g += ser(s.med, "med", false, "median");
    g += ser(s.min, "min", true, "min");
    g += ser(s.fd, "fd", false, "FAH p10");
    s.run.forEach(p => { g += '<circle cx="' + x(p.t).toFixed(1) + '" cy="' + y(p.v).toFixed(1) + '" r="4" fill="' + SER.run + '" stroke="#1a1a19" stroke-width="2"/>'; });
    ends.sort((a, b) => a.y - b.y);  // direct end labels, nudged apart
    for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 12) ends[i].y = ends[i - 1].y + 12;
    if (!refs.length) ends.forEach(e => { g += '<text x="' + (W - R + 8) + '" y="' + e.y.toFixed(1) + '" dy="3" class="dr-lbl">' + esc(e.l) + "</text>"; });
    const fmtD = t => new Date(t).toLocaleDateString("en-US", {month: "short", day: "numeric", timeZone: "America/Chicago"});
    g += '<text x="' + L + '" y="' + (H - 6) + '" class="dr-ax">' + esc(fmtD(t0)) + '</text><text x="' + (W - R) + '" y="' + (H - 6) + '" class="dr-ax" text-anchor="end">' + esc(fmtD(t1)) + "</text>";
    g += '<line class="dr-cross" x1="0" x2="0" y1="' + T + '" y2="' + (H - B) + '" visibility="hidden"/>';
    g += '<rect class="dr-hit" x="' + L + '" y="' + T + '" width="' + (W - L - R) + '" height="' + (H - T - B) + '" fill="transparent"/>';
    const legend = [["med", "Battle.net daily median", ""], ["min", "Battle.net daily min buyout", "dash"], ["run", "Per-run min buyout (scans)", "dot"], ["fd", "Forever AH daily p10" + (s.fdSrc && s.fdSrc !== "forever_ah_daily" ? " (" + s.fdSrc.replace(/_/g, " ") + ")" : ""), ""]]
      .filter(l => s[l[0]].length).map(l => '<span class="dr-leg"><i class="sw ' + l[2] + '" style="--c:' + SER[l[0]] + '"></i>' + esc(l[1]) + " (n=" + s[l[0]].length + ")</span>").join("");
    const pts = all.slice().sort((a, b) => a.t - b.t).map(p => ({t: p.t, px: x(p.t)}));
    return {html: '<div class="dr-chart"><svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Observed price history">' + g + '</svg><div class="dr-tip" hidden></div></div><div class="dr-legend">' + legend + "</div>", pts: pts, x: x, W: W};
  }
  function tipFor(s, t){
    const rows = [];
    [["med", "Daily median"], ["min", "Daily min"], ["fd", "FAH p10"], ["run", "Scan min"]].forEach(([k, l]) => {
      const p = s[k].find(q => Math.abs(q.t - t) < (k === "run" ? 60000 : 43200001));
      if (p) rows.push("<div><i class='sw' style='--c:" + SER[k] + "'></i>" + esc(l) + " <b>" + esc(gold(p.v)) + "</b></div>");
    });
    const p0 = s.med.concat(s.min, s.fd, s.run).find(q => q.t === t);
    return "<div class='muted'>" + esc(p0 ? p0.d : "") + "</div>" + rows.join("");
  }
  function dataTableHTML(s){
    const dates = Array.from(new Set(s.med.concat(s.min, s.fd).map(p => p.d))).sort();
    const at = (arr, d) => { const p = arr.find(q => q.d === d); return p ? gold(p.v) : "—"; };
    let h = '<table class="data"><thead><tr><th>Date (UTC)</th><th class="num">Median</th><th class="num">Min</th><th class="num">FAH p10</th></tr></thead><tbody>';
    dates.forEach(d => { h += "<tr><td>" + esc(d) + '</td><td class="num">' + at(s.med, d) + '</td><td class="num">' + at(s.min, d) + '</td><td class="num">' + at(s.fd, d) + "</td></tr>"; });
    s.run.forEach(p => { h += "<tr><td>Scan " + esc(p.d) + '</td><td class="num">—</td><td class="num">' + gold(p.v) + '</td><td class="num">—</td></tr>'; });
    return h + "</tbody></table>";
  }
  function drawerRows(r){
    const d = [], tr = r.trend || {}, tg = r.targets || {}, lq = r.liq || {}, it = r.intraday || {}, bb = r.bb || {};
    const ins = n => '<span class="muted">insufficient data (n=' + EVN(n) + ")</span>";
    d.push(evRow("Now (min buyout)", num(r.cur) !== null ? "<b>" + gold(r.cur) + "</b>" : ins("0 live listings")));
    d.push(evRow("Trend 14d (log-linear)", num(tr.slope_pct_d) !== null ? '<b class="' + tone(tr.slope_pct_d) + '">' + sgn(tr.slope_pct_d, 2) + "%/day</b> · R² " + (tr.r2 || 0).toFixed(2) + ' <span class="muted">(n=' + EVN(tr.n) + " days)</span>" : ins((tr.n || 0) + " days")));
    d.push(evRow("Z-score vs median", num(r.z) !== null ? sgn(r.z, 2) + ' <span class="muted">(now ' + pct(r.pct_vs_med) + " vs " + (num(r.med14) !== null ? "14d" : "7d") + " median)</span>" : ins(r.n14 || 0)));
    d.push(evRow("Bollinger mid / bands", num(bb.mid) !== null ? gold(bb.mid) + " · " + gold(bb.lo) + " – " + gold(bb.hi) + ' <span class="muted">(SMA' + EVN(bb.win) + " ± 2σ, n=" + EVN(bb.n) + ")</span>" : ins(r.n14 || 0)));
    d.push(evRow("Intraday CT spread", num(it.late_vs_prime_pct) !== null ? '<b class="' + tone(-it.late_vs_prime_pct) + '">' + sgn(it.late_vs_prime_pct, 1) + "%</b> late night 10 PM–2 AM vs " + esc((it.prime || {}).label || "5–10 PM") + ' CT <span class="muted">(n=' + EVN((it.late || {}).n) + "/" + EVN((it.prime || {}).n) + ")</span>" : ins(((it.late || {}).n || 0) + "/" + ((it.prime || {}).n || 0))));
    d.push(evRow("Liquidity", num(lq.score) !== null ? "<b>" + lq.score + "</b>/100 · " + EVN(lq.auctions) + " auctions · " + EVN(lq.qty) + " qty · " + (num(lq.sold_per_day) !== null ? Math.round(lq.sold_per_day).toLocaleString("en-US") + " sold/day" : "sold/day n/a") : ins("0 live listings")));
    // net identity uses the stored integers: round(sell × 0.95) = net + buy exactly (no JS re-rounding)
    d.push(evRow("Net after 5% AH cut", num(tg.sell) !== null && num(tg.net) !== null
      ? "sell " + gold(tg.sell) + " × 0.95 = " + gold(tg.net + tg.buy) + " − buy " + gold(tg.buy) + ' = <b class="' + tone(tg.net) + '">' + gold(tg.net, true) + "</b>/unit · ROI " + pct(tg.roi_pct)
      : ins((r.n7 || 0) + " days in 7d")));
    const b = BAND[r.conf_band] || BAND.low;
    d.push(evRow("Confidence band", '<span class="badge ' + b[1] + '">' + b[0] + " " + esc(r.conf_band || "low") + " · " + EVN(r.conf) + "/100</span> " + '<span class="muted">(high ≥70, medium ≥45)</span>'));
    d.push(evRow("Strategy win rate", (P.wr && P.wr[r.strategy || "Other"]) || ins(0)));
    d.push(evRow("Observation span", num(r.span_d) !== null ? EVN(r.span_d) + " days between first and last observation" : ins(0)));
    return d.concat(evidenceRows(r));
  }
  const drawer = document.getElementById("drawer"), scrim = document.getElementById("drawer-scrim");
  let drawerReturn = null;
  let drawerSeq = 0;
  function openDrawer(id, name){
    if (!drawer || id === null || id === undefined || id === "") return;
    const seq = ++drawerSeq;
    if (!P.h) {
      renderDrawer(id, name, "loading");
      loadHist().then(() => { if (seq === drawerSeq && !drawer.hidden) renderDrawer(id, name); })
        .catch(() => { if (seq === drawerSeq && !drawer.hidden) renderDrawer(id, name, "failed"); });
    } else renderDrawer(id, name);
  }
  function renderDrawer(id, name, histState){
    const r = quantRec(id), s = drawerSeries(id);
    document.getElementById("dr-title").textContent = name || (P.names && P.names[id]) || ("Item #" + id);
    document.getElementById("dr-sub").textContent = "#" + id + (r ? " · strategy " + (r.strategy || "Other") + " · " + EVN(r.days) + " days · " + EVN(r.runs) + " scans" : " · no quant record yet");
    const ch = histState === "loading" ? '<p class="muted">Loading observed price history…</p>'
      : histState === "failed" ? '<p class="ev-na">Price history could not be loaded (' + esc(P.hsrc.split("?")[0]) + " — offline?). The math below is from the embedded quant data.</p>"
      : chartSVG(s, r, drawer.clientWidth ? drawer.clientWidth - 40 : (window.innerWidth < 760 ? window.innerWidth - 30 : 700));
    const chartHTML = typeof ch === "string" ? ch : ch.html;
    const nObs = s.med.length + s.min.length + s.run.length + s.fd.length;
    document.getElementById("dr-body").innerHTML =
      '<h3 class="dr-h">Price history (observed)</h3>' + chartHTML +
      (nObs ? '<details class="table-view"><summary>View data table</summary><div class="tbl-wrap">' + dataTableHTML(s) + "</div></details>" : "") +
      '<h3 class="dr-h">Full math</h3>' +
      (r ? '<dl class="ev-grid dr-grid">' + drawerRows(r).join("") + "</dl>" : '<p class="ev-none">Quant: insufficient data (no quant record for this item yet)</p>');
    if (typeof ch !== "string") {
      const wrap = drawer.querySelector(".dr-chart"), svg = wrap.querySelector("svg"), tip = wrap.querySelector(".dr-tip"), cross = svg.querySelector(".dr-cross");
      const move = ev => {
        const box = svg.getBoundingClientRect(), px = (ev.clientX - box.left) / box.width * ch.W;
        let best = ch.pts[0];
        ch.pts.forEach(p => { if (Math.abs(p.px - px) < Math.abs(best.px - px)) best = p; });
        cross.setAttribute("x1", best.px); cross.setAttribute("x2", best.px); cross.setAttribute("visibility", "visible");
        tip.innerHTML = tipFor(s, best.t); tip.hidden = false;
        const left = best.px / ch.W * box.width;
        tip.style.left = Math.min(Math.max(0, left + 10), box.width - 170) + "px";
      };
      svg.addEventListener("pointermove", move);
      svg.addEventListener("pointerdown", move);
      svg.addEventListener("pointerleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); });
    }
    if (drawer.hidden) {
      drawerReturn = document.activeElement;
      drawer.hidden = false; scrim.hidden = false;
      document.body.classList.add("drawer-open");
      drawer.scrollTop = 0;
      document.getElementById("dr-close").focus();
    }
  }
  function closeDrawer(){
    if (!drawer || drawer.hidden) return;
    drawer.hidden = true; scrim.hidden = true;
    document.body.classList.remove("drawer-open");
    if (drawerReturn && document.contains(drawerReturn) && drawerReturn.focus) drawerReturn.focus();
  }
  if (drawer) {
    document.getElementById("dr-close").addEventListener("click", closeDrawer);
    scrim.addEventListener("click", closeDrawer);
    document.addEventListener("keydown", e => {
      if (drawer.hidden) return;
      if (e.key === "Escape") { e.preventDefault(); closeDrawer(); return; }
      if (e.key === "Tab") {  // keep focus inside the open drawer
        const f = Array.from(drawer.querySelectorAll("button,summary,a[href],[tabindex]:not([tabindex='-1'])")).filter(el => el.offsetParent !== null);
        if (!f.length) return;
        if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
      }
    });
    document.addEventListener("click", e => {
      const btn = e.target.closest(".dr-open");
      if (btn) {
        e.preventDefault();
        const host = btn.closest("[data-iid]:not(.dr-open)");
        openDrawer(btn.dataset.iid, host ? host.dataset.name : btn.getAttribute("aria-label").replace(/^Item details: /, ""));
        return;
      }
      if (e.target.closest("a,button,input,select,textarea,label,summary,details,dialog,.drawer")) return;
      if (window.getSelection && String(window.getSelection()).length) return;  // selecting text, not opening
      const row = e.target.closest("[data-iid]");
      if (row) openDrawer(row.dataset.iid, row.dataset.name);
    });
  }
  window.__fahd = {unpack: unpack, cmpVals: cmpVals, cellKey: cellKey, overBudget: c => overBudget(c), setBudget: setBudget,
                   debounce: debounce, openDrawer: openDrawer, closeDrawer: closeDrawer, drawerSeries: drawerSeries, quantRec: quantRec};
})();
"""


SCAN_JS = r"""
(function(){
  "use strict";
  /* Run Scan Now: dispatch update-ah.yml via the GitHub REST API, track the run, detect the new deploy.
     The token lives only in this browser's localStorage and is only ever sent to api.github.com. */
  const REPO = "__GH_REPO__", WF = "__GH_WORKFLOW__";
  const API = "https://api.github.com/repos/" + REPO + "/actions";
  const ACTIONS_URL = "https://github.com/" + REPO + "/actions/workflows/" + WF;
  const TOKEN_KEY = "fahd_gh_pat", RUN_KEY = "fahd_scan_run";
  const POLL_MS = 6000, MAX_TRACK_MS = 25 * 60 * 1000, DEPLOY_POLL_MS = 10000, DEPLOY_MAX_MS = 6 * 60 * 1000;
  const FIND_SLACK_MS = 2 * 60 * 1000, AUTO_RELOAD_S = 10;
  const FRESH_H = 8, AGING_H = 16;

  const $ = id => document.getElementById(id);
  const metaEl = document.querySelector('meta[name="fahd-generated-at"]');
  const BUILD = metaEl ? metaEl.content : "";
  const btn = $("scan-run"), gear = $("scan-gear"), dlg = $("scan-settings");
  if (!btn || !dlg) return;

  /* ---------------- storage ---------------- */
  function lsGet(k){ try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v){ try { localStorage.setItem(k, v); return true; } catch (e) { return false; } }
  function lsDel(k){ try { localStorage.removeItem(k); } catch (e) {} }
  const getToken = () => (lsGet(TOKEN_KEY) || "").trim();

  /* ---------------- formatting ---------------- */
  let ctFmt = null;
  try { ctFmt = new Intl.DateTimeFormat("en-US", {timeZone: "America/Chicago", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}); } catch (e) {}
  const fmtCT = d => ctFmt ? ctFmt.format(d) + " CT" : d.toISOString().slice(0, 16).replace("T", " ") + " UTC";
  const pad = n => String(n).padStart(2, "0");
  function fmtDur(ms){
    const t = Math.max(0, Math.round(ms / 1000)), h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
    return h ? h + "h " + pad(m) + "m" : m ? m + "m " + pad(s) + "s" : s + "s";
  }
  function fmtAgo(ms){
    const m = Math.floor(ms / 60000);
    if (m < 1) return "just now";
    if (m < 60) return m + "m ago";
    const h = Math.floor(m / 60);
    return h < 48 ? h + "h " + pad(m % 60) + "m ago" : Math.floor(h / 24) + "d " + (h % 24) + "h ago";
  }
  const ts = s => { const t = Date.parse(s || ""); return isNaN(t) ? null : t; };

  /* ---------------- freshness ---------------- */
  function renderFreshness(){
    const t = ts(BUILD), pill = $("fresh-pill");
    if (t === null || !pill) return;
    const age = Date.now() - t, h = age / 3600000;
    const [cls, label] = h < FRESH_H ? ["good", "Fresh"] : h < AGING_H ? ["warning", "Aging"] : ["critical", "Stale"];
    pill.className = "badge " + cls;
    pill.textContent = "● " + label + " · " + fmtAgo(age);
    pill.title = "Data age " + fmtDur(age) + " · Fresh < " + FRESH_H + "h · Aging < " + AGING_H + "h · Stale older";
    const last = $("scan-last");
    if (last) last.textContent = fmtCT(new Date(t));
  }

  /* ---------------- GitHub API ---------------- */
  class GhError extends Error {
    constructor(status, message, fatal){ super(message); this.status = status; this.fatal = fatal; }
  }
  function explain(res, data){
    const msg = data && data.message ? " GitHub says: “" + data.message + "”." : "";
    const remaining = res.headers.get("x-ratelimit-remaining"), reset = Number(res.headers.get("x-ratelimit-reset"));
    if (res.status === 429 || (res.status === 403 && remaining === "0")) {
      return {fatal: false, text: "GitHub API rate limit reached" + (reset ? "; resets at " + fmtCT(new Date(reset * 1000)) : "") + ". Will keep retrying."};
    }
    switch (res.status) {
      case 401: return {fatal: true, text: "Token rejected (401): it is invalid, expired or revoked. Paste a new token in Scan settings."};
      case 403: return {fatal: true, text: "Permission denied (403): the token needs Repository permissions → Actions: Read and write on " + REPO + "." + msg};
      case 404: return {fatal: true, text: "Not found (404): the token cannot see " + REPO + " (Repository access must include it) or the workflow " + WF + " is missing." + msg};
      case 422: return {fatal: true, text: "GitHub refused the request (422): the workflow may lack a workflow_dispatch trigger or the ref “main” is invalid." + msg};
      default: return {fatal: false, text: "GitHub API error " + res.status + "." + msg};
    }
  }
  async function gh(path, opts){
    opts = opts || {};
    const headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"};
    const tok = getToken();
    if (tok) headers["Authorization"] = "Bearer " + tok;
    if (opts.body) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = await fetch(API + path, {method: opts.method || "GET", headers: headers, body: opts.body ? JSON.stringify(opts.body) : undefined, cache: "no-store", credentials: "omit"});
    } catch (e) {
      throw new GhError(0, "Network/CORS error reaching api.github.com: check your connection, VPN or any extension blocking GitHub.", false);
    }
    if (res.status === 204) return null;
    let data = null;
    try { data = await res.json(); } catch (e) {}
    if (res.ok) return data;
    const ex = explain(res, data);
    throw new GhError(res.status, ex.text, ex.fatal);
  }
  const listRuns = () => gh("/workflows/" + WF + "/runs?per_page=5").then(r => (r && r.workflow_runs) || []);

  /* ---------------- status UI ---------------- */
  const statusBox = $("scan-status"), pillEl = $("scan-pill"), textEl = $("scan-status-text"), prog = $("scan-progress"), bar = $("scan-bar");
  const runLink = $("scan-run-link"), reloadBtn = $("scan-reload"), dismissBtn = $("scan-dismiss");
  function setStatus(o){
    statusBox.hidden = false;
    pillEl.className = "badge " + (o.tone || "info");
    pillEl.textContent = "● " + o.label;
    textEl.textContent = o.text || "";
    prog.classList.toggle("indet", o.pct === null || o.pct === undefined);
    prog.classList.toggle("ok", o.tone === "good");
    prog.classList.toggle("bad", o.tone === "critical");
    if (o.pct === null || o.pct === undefined) { bar.style.width = ""; prog.removeAttribute("aria-valuenow"); }
    else { const p = Math.max(0, Math.min(100, Math.round(o.pct))); bar.style.width = p + "%"; prog.setAttribute("aria-valuenow", p); }
    runLink.hidden = !o.link;
    if (o.link) { runLink.href = o.link; runLink.textContent = o.linkText || "View run ↗"; }
    reloadBtn.hidden = !o.reload;
    dismissBtn.hidden = !o.dismiss;
  }
  function setBusy(busy){
    btn.disabled = busy;
    btn.setAttribute("aria-busy", busy ? "true" : "false");
    btn.textContent = busy ? "⏳ Scan running…" : "▶ Run Scan Now";
  }
  function showLastRun(run){
    const wrap = $("scan-lastrun"), out = $("scan-lastrun-dur");
    if (!wrap || !run) return;
    const start = ts(run.run_started_at || run.created_at), end = ts(run.updated_at);
    if (start === null || end === null || end < start) return;
    out.textContent = fmtDur(end - start) + (run.conclusion && run.conclusion !== "success" ? " (" + run.conclusion + ")" : "");
    wrap.title = "Total GitHub Actions run duration · finished " + fmtCT(new Date(end));
    wrap.hidden = false;
  }

  /* ---------------- tracking state (persisted so a reload resumes) ---------------- */
  let state = null, timer = null, errCount = 0, reloadTimer = null;
  function save(){ if (state) lsSet(RUN_KEY, JSON.stringify(state)); }
  function finish(){ state = null; lsDel(RUN_KEY); clearTimeout(timer); timer = null; setBusy(false); }
  function schedule(ms){ clearTimeout(timer); timer = setTimeout(tick, ms); }
  function fail(e){
    finish();
    setStatus({tone: "critical", label: e.status ? "Error " + e.status : "Error", text: e.message, pct: 0,
               link: ACTIONS_URL, linkText: "Open GitHub Actions ↗", dismiss: true});
  }

  async function tick(){
    if (!state) return;
    const age = Date.now() - state.clickedAt;
    if ((state.phase === "finding" || state.phase === "tracking") && age > MAX_TRACK_MS) {
      const link = state.runUrl || ACTIONS_URL;
      finish();
      setStatus({tone: "warning", label: "Stopped", text: "Stopped tracking after 25 min. Check the run on GitHub.", pct: null, link: link, dismiss: true});
      prog.classList.remove("indet");
      return;
    }
    try {
      if (state.phase === "finding") await findRun();
      else if (state.phase === "tracking") await trackRun();
      else if (state.phase === "deploying") await checkDeploy();
      errCount = 0;
    } catch (e) {
      if (e.fatal) { fail(e); return; }
      errCount++;
      textEl.textContent = e.message + " Retrying (attempt " + errCount + ")…";
    }
    if (state) schedule((state.phase === "deploying" ? DEPLOY_POLL_MS : POLL_MS) * Math.min(1 + errCount, 4));
  }

  async function findRun(){
    const runs = await listRuns();
    const known = new Set(state.knownIds || []);
    const ours = runs
      .filter(r => r.event === "workflow_dispatch" && !known.has(r.id) && (ts(r.created_at) || 0) >= state.clickedAt - FIND_SLACK_MS)
      .sort((a, b) => ts(a.created_at) - ts(b.created_at))[0];
    if (ours) {
      state.runId = ours.id; state.phase = "tracking"; save();
      return trackRun(ours);
    }
    const busy = runs.find(r => r.status === "in_progress" || r.status === "queued");
    const waited = Date.now() - state.clickedAt;
    setStatus({tone: "info", label: "Dispatched", pct: null, link: ACTIONS_URL, linkText: "Open GitHub Actions ↗",
               text: "Waiting for GitHub to create the run (" + fmtDur(waited) + ")" +
                     (busy ? " · another scan is already " + busy.status.replace("_", " ") + "; ours will queue behind it." : "") +
                     (waited > 90000 ? " GitHub is slow to list it; still checking." : "")});
  }

  async function trackRun(run){
    if (!run) run = await gh("/runs/" + state.runId);
    state.runUrl = run.html_url || state.runUrl;
    state.runCreated = run.created_at;
    save();
    const created = ts(run.created_at) || state.clickedAt;
    if (run.status === "completed") {
      showLastRun(run);
      const took = (ts(run.updated_at) || Date.now()) - (ts(run.run_started_at) || created);
      if (run.conclusion === "success") {
        state.phase = "deploying"; state.completedAt = Date.now(); save();
        setStatus({tone: "info", label: "Publishing", pct: null, link: state.runUrl,
                   text: "Scan succeeded in " + fmtDur(took) + ". Waiting for GitHub Pages to publish the new build (usually 30–60s)…"});
        return;
      }
      const link = state.runUrl;
      finish();
      const cancelled = run.conclusion === "cancelled";
      setStatus({tone: cancelled ? "warning" : "critical", label: cancelled ? "Cancelled" : "Failed", pct: 100, link: link, dismiss: true,
                 text: "Scan " + (run.conclusion || "ended") + " after " + fmtDur(took) + "." +
                       (cancelled ? " A newer queued run may have replaced it (concurrency)." : " Open the run for logs.")});
      return;
    }
    if (run.status !== "in_progress") {
      setStatus({tone: "warning", label: "Queued", pct: null, link: state.runUrl,
                 text: (run.status === "pending" ? "Waiting for the previous scan to finish" : "Waiting for a GitHub runner") +
                       " · queued " + fmtDur(Date.now() - created)});
      return;
    }
    const started = ts(run.run_started_at) || created;
    let stepTxt = "", pct = 5;
    try {
      const jr = await gh("/runs/" + state.runId + "/jobs?per_page=10");
      const job = ((jr && jr.jobs) || []).find(j => j.status === "in_progress") || ((jr && jr.jobs) || [])[0];
      const steps = (job && job.steps) || [];
      if (steps.length) {
        const done = steps.filter(s => s.status === "completed").length;
        const cur = steps.find(s => s.status === "in_progress") || steps.find(s => s.status !== "completed");
        pct = Math.max(5, (done / steps.length) * 100);
        if (cur) stepTxt = " · step " + Math.min(done + 1, steps.length) + "/" + steps.length + ": " + cur.name;
      }
    } catch (e) { if (e.fatal) throw e; }
    setStatus({tone: "warning", label: "Running", pct: pct, link: state.runUrl,
               text: "Scan in progress · " + fmtDur(Date.now() - started) + " elapsed" + stepTxt});
  }

  /* ---------------- deploy detection ---------------- */
  async function liveMarker(){
    const cb = "cb=" + Date.now();
    try {
      const r = await fetch(new URL("data/build.json?" + cb, location.href), {cache: "no-store"});
      if (r.ok) { const j = await r.json(); if (j && j.generated_at_utc) return j.generated_at_utc; }
    } catch (e) {}
    try {
      const r = await fetch(new URL("index.html?" + cb, location.href), {cache: "no-store"});
      if (r.ok) { const m = (await r.text()).match(/<meta name="fahd-generated-at" content="([^"]*)"/); if (m) return m[1]; }
    } catch (e) {}
    throw new GhError(0, "Could not check the published site yet.", false);
  }
  function isNewBuild(marker){
    if (!marker || marker === state.buildBefore) return false;
    const m = ts(marker), c = ts(state.runCreated);
    return m === null || c === null ? true : m >= c - 60000;
  }
  async function checkDeploy(){
    const since = Date.now() - (state.completedAt || Date.now());
    let marker = null;
    try { marker = await liveMarker(); } catch (e) { if (since < DEPLOY_MAX_MS) throw e; }
    if (marker && isNewBuild(marker)) {
      const link = state.runUrl;
      finish();
      newBuildLive(link);
      return;
    }
    if (since > DEPLOY_MAX_MS) {
      const link = state.runUrl;
      finish();
      setStatus({tone: "info", label: "Done", pct: 100, link: link, reload: true, dismiss: true,
                 text: "Scan finished, but no newer build is live yet: Pages may still be deploying, or the run found no data changes. Try reloading in a minute."});
      return;
    }
    setStatus({tone: "info", label: "Publishing", pct: null, link: state.runUrl,
               text: "Scan succeeded · waiting for GitHub Pages (" + fmtDur(since) + " since the run finished; usually 30–60s)…"});
  }
  function newBuildLive(link){
    let left = AUTO_RELOAD_S;
    const render = () => setStatus({tone: "good", label: "New data live", pct: 100, link: link, reload: true, dismiss: true,
                                    text: "The new scan is published. Reloading in " + left + "s… (Dismiss to stay)"});
    render();
    clearInterval(reloadTimer);
    reloadTimer = setInterval(() => { left--; if (left <= 0) { clearInterval(reloadTimer); hardReload(); } else render(); }, 1000);
  }
  function hardReload(){
    fetch(location.href.split("#")[0], {cache: "reload"}).catch(() => {}).finally(() => location.reload());
  }

  /* ---------------- run scan now ---------------- */
  async function runScanNow(){
    if (state) { statusBox.hidden = false; return; }
    if (!getToken()) {
      openSettings("Save a GitHub token to start scans from this page, or use “Open GitHub Actions” below and click Run workflow there.");
      return;
    }
    clearInterval(reloadTimer);
    setBusy(true);
    setStatus({tone: "info", label: "Dispatching", pct: null, text: "Asking GitHub to start the " + WF + " workflow…"});
    let knownIds = [];
    try { knownIds = (await listRuns()).map(r => r.id); }
    catch (e) { if (e.fatal) { fail(e); return; } }
    const clickedAt = Date.now();
    let resp;
    try { resp = await gh("/workflows/" + WF + "/dispatches", {method: "POST", body: {ref: "main"}}); }
    catch (e) { fail(e); return; }
    state = {phase: "finding", clickedAt: clickedAt, knownIds: knownIds, runId: null, buildBefore: BUILD};
    if (resp && resp.workflow_run_id) { state.runId = resp.workflow_run_id; state.phase = "tracking"; }
    save();
    setStatus({tone: "info", label: "Dispatched", pct: null, link: ACTIONS_URL, linkText: "Open GitHub Actions ↗",
               text: "GitHub accepted the request. Looking for the new run…"});
    schedule(3000);
  }

  function resume(){
    let s = null;
    try { s = JSON.parse(lsGet(RUN_KEY) || "null"); } catch (e) {}
    if (!s || typeof s.clickedAt !== "number") { lsDel(RUN_KEY); return false; }
    if (Date.now() - s.clickedAt > MAX_TRACK_MS + DEPLOY_MAX_MS) { lsDel(RUN_KEY); return false; }
    state = s;
    if (state.phase === "deploying" && isNewBuild(BUILD)) {
      const link = state.runUrl;
      finish();
      setStatus({tone: "good", label: "Up to date", pct: 100, link: link, dismiss: true, text: "You are viewing the data from your latest scan."});
      return true;
    }
    setBusy(true);
    setStatus({tone: "info", label: "Resuming", pct: null, link: state.runUrl || ACTIONS_URL, text: "Resuming tracking of your scan…"});
    tick();
    return true;
  }

  async function loadLastRun(){
    try {
      const runs = await listRuns();
      const done = runs.find(r => r.status === "completed");
      if (done) showLastRun(done);
      const live = runs.find(r => r.status === "in_progress" || r.status === "queued");
      if (live && !state) {
        setStatus({tone: "warning", label: live.status === "queued" ? "Queued" : "Running", pct: null, link: live.html_url, dismiss: true,
                   text: "A " + (live.event === "schedule" ? "scheduled" : live.event.replace("_", " ")) + " scan is already " +
                         live.status.replace("_", " ") + " (started " + fmtAgo(Date.now() - (ts(live.run_started_at || live.created_at) || Date.now())) + "). Reload after it finishes."});
      }
    } catch (e) {}
  }

  /* ---------------- settings modal ---------------- */
  const tokInput = $("scan-token"), tokState = $("scan-token-state"), tokToggle = $("scan-token-toggle"), note = $("scan-settings-note");
  let opener = null;
  function renderTokenState(msg){
    const t = getToken();
    tokState.textContent = msg || (t ? "Saved in this browser: ••••••••" + t.slice(-4) + " (" + t.length + " chars)." : "No token saved.");
  }
  function openSettings(message){
    opener = document.activeElement;
    note.hidden = !message;
    note.textContent = message || "";
    tokInput.value = "";
    tokInput.type = "password"; tokToggle.textContent = "Show"; tokToggle.setAttribute("aria-pressed", "false");
    renderTokenState();
    if (typeof dlg.showModal === "function") { if (!dlg.open) dlg.showModal(); }
    else dlg.setAttribute("open", "");
    tokInput.focus();
  }
  function closeSettings(){
    if (typeof dlg.close === "function") dlg.close(); else dlg.removeAttribute("open");
  }
  dlg.addEventListener("close", () => { tokInput.value = ""; if (opener && opener.focus) opener.focus(); });
  dlg.addEventListener("click", e => { if (e.target === dlg) closeSettings(); });
  dlg.addEventListener("keydown", e => { if (e.key === "Escape" && typeof dlg.showModal !== "function") closeSettings(); });
  dlg.querySelectorAll("[data-close]").forEach(b => b.addEventListener("click", closeSettings));
  tokToggle.addEventListener("click", () => {
    const show = tokInput.type === "password";
    tokInput.type = show ? "text" : "password";
    tokToggle.textContent = show ? "Hide" : "Show";
    tokToggle.setAttribute("aria-pressed", show ? "true" : "false");
  });
  function saveToken(){
    const t = tokInput.value.trim();
    if (!t) { renderTokenState("Paste a token first."); tokInput.focus(); return; }
    if (/\s/.test(t) || t.length < 20) { renderTokenState("That does not look like a GitHub token (no spaces, usually 40+ characters)."); return; }
    if (!lsSet(TOKEN_KEY, t)) { renderTokenState("Could not save: this browser blocks localStorage (private mode?)."); return; }
    tokInput.value = "";
    renderTokenState("Saved in this browser: ••••••••" + t.slice(-4) + ". You can now use Run Scan Now.");
    note.hidden = true;
  }
  $("scan-token-save").addEventListener("click", saveToken);
  tokInput.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); saveToken(); } });
  $("scan-token-clear").addEventListener("click", () => { lsDel(TOKEN_KEY); tokInput.value = ""; renderTokenState("Token cleared from this browser."); });
  $("scan-token-test").addEventListener("click", async () => {
    if (tokInput.value.trim()) saveToken();
    if (!getToken()) { renderTokenState("No token saved to test."); return; }
    renderTokenState("Testing…");
    try {
      await gh("/workflows/" + WF);
      renderTokenState("✓ Token can read the " + WF + " workflow. Write access is confirmed on the first Run Scan Now.");
    } catch (e) { renderTokenState("✗ " + e.message); }
  });

  /* ---------------- wire up ---------------- */
  btn.addEventListener("click", runScanNow);
  gear.addEventListener("click", () => openSettings());
  reloadBtn.addEventListener("click", hardReload);
  dismissBtn.addEventListener("click", () => { clearInterval(reloadTimer); statusBox.hidden = true; btn.focus(); });
  renderFreshness();
  setInterval(renderFreshness, 60000);
  if (!resume()) loadLastRun();
})();
""".replace("__GH_REPO__", GH_REPO).replace("__GH_WORKFLOW__", GH_WORKFLOW)


def minify_js(src: str) -> str:
    """Strip indentation, blank lines and whole-line /* ... */ comments. Newlines are kept, so automatic
    semicolon insertion behaves exactly as in the source (the page JS has no template literals)."""
    out = []
    for line in src.splitlines():
        t = line.strip()
        if not t or (t.startswith("/*") and t.endswith("*/")):
            continue
        out.append(t)
    return "\n".join(out)


JS_MIN = minify_js(JS.replace("__CHART_JS__", CHART_JS))
SCAN_JS_MIN = minify_js(SCAN_JS)
CSS_MIN = minify_js(CSS)  # same line rules are safe for this stylesheet (no multi-line strings)


def build_html(d: dict, a: dict, sc: dict, history: dict | None = None, bt: dict | None = None) -> str:
    return build_page(d, a, sc, history, bt)[0]


def build_page(d: dict, a: dict, sc: dict, history: dict | None = None, bt: dict | None = None) -> tuple[str, dict]:
    """(index.html text, drawer history dict for data/drawer_history.json)."""
    main_html = f"""{render_hero(d, a)}
{render_highlights(d)}
{render_kpis(d, sc)}
{render_overnight(d, a)}
{render_actions(a)}
{render_audit_traps(a)}
{render_full_ah_scanner(d)}
{render_capital(a)}
{render_cycle_timing(d, a)}
{render_scorecard(sc, a)}
{render_backtest(bt)}
{render_watchlist(d)}
{render_opportunity_radar(d)}
{render_charts()}
{render_crafts(d)}
{render_patterns_flips(a)}
{render_movers()}"""
    drawer_ids = set(re.findall(r'data-(?:ev-)?iid="(\d+)"', main_html))
    payload_obj = build_payload(d, history, drawer_ids)
    drawer_hist = payload_obj.pop("h")
    drawer_hist["fd"] = payload_obj.pop("fd")
    payload_obj["hsrc"] = f"data/{DRAWER_HISTORY_NAME}?v={re.sub(r'[^0-9A-Za-z]', '', build_marker(d))}"
    payload_obj["hn"] = len(drawer_hist["items"])
    payload = embed_json(pack(payload_obj))
    desc = "WoW: Forever v3 hybrid gold dashboard for US PvE Alliance (us-111): Battle.net 100% Full-AH + Forever AH, Gemini screen + adversarial audit, 14-30d cycle timing, and self-grading scorecard."
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#0d0d0d">
<meta name="description" content="{esc(desc)}">
<meta name="fahd-generated-at" content="{esc(build_marker(d))}">
<title>{esc(TITLE)}</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<style>{CSS_MIN}</style>
</head>
<body>
<div class="wrap">
{render_header(d, a)}
{render_nav()}
{render_budget_bar()}
<main>
{main_html}
</main>
{render_footer()}
</div>
{render_scan_settings()}
{render_drawer()}
<script>{SCAN_JS_MIN}</script>
<script id="payload" type="application/json">{payload}</script>
<script>{JS_MIN}</script>
</body>
</html>
""", drawer_hist


def main() -> int:
    d = load(LATEST_PATH, None)
    if not isinstance(d, dict):
        print("[build] ERROR data/latest.json missing or invalid", file=sys.stderr)
        return 1
    a = load(ANALYSIS_PATH, {}) or {}
    sc = load(SCORECARD_PATH, {}) or {}
    try:
        # Snapshots from before Wave 3 lack it (computed in memory, not written back); the track-record
        # term follows the scorecard as graded by the analyze step.
        history = bnet_ah.load_full_ah_history()
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN full-AH history unavailable ({e})", file=sys.stderr)
        history = {}
    try:
        d["quant"] = quant_engine.refresh_track_record(quant_engine.ensure_quant(d, history=history or None, sc=sc), sc)
        # Raid-consumable highlight items missing from an older stored quant block: same offline engine
        quant_engine.add_missing_records(d["quant"], d, [i for i, _n, _r in quant_engine.RAID_CONSUMABLES], history)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN quant evidence unavailable ({e})", file=sys.stderr)
    bt = None
    try:
        # Deterministic replay of the recorded history + scorecard (< 1s); data/backtest.json only changes with its inputs
        bt = backtest.run(history, sc)
        backtest.write(bt, BACKTEST_PATH)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN backtest unavailable ({e})", file=sys.stderr)
    page, drawer_hist = build_page(d, a, sc, history, bt)
    OUT_PATH.write_text(page, encoding="utf-8")
    (BUILD_MARKER_PATH.parent / DRAWER_HISTORY_NAME).write_text(json.dumps(drawer_hist, separators=(",", ":")) + "\n", encoding="utf-8")
    marker = {"generated_at_utc": build_marker(d), "generated_at_ct": d.get("generated_at_ct")}
    BUILD_MARKER_PATH.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    print(f"[build] wrote index.html ({OUT_PATH.stat().st_size // 1024} KB)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
