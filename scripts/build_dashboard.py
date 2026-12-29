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

import hashlib
import html
import itertools
import json
import math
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
import trap_filters  # noqa: E402
import pure_flip  # noqa: E402
import fah_history  # noqa: E402
import fah_trends  # noqa: E402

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
# Wave 6: CT weekday x hour aggregates written by fetch_ah_data (lazily loaded on the first drawer open)
HEATMAP_PATH = ROOT / "data" / "hourly_heatmap.json"
ASK_AI_PATH = ROOT / "ask_ai.js"  # hand-written Ask AI panel, lazy-loaded by the page; read (hashed) here, never written
# Full Forever AH history (fetch / backfill write it), its trend stats (written here) and the lazy chart script
# (hand-written, hashed here, never written): all three are fetched on the first drawer / Ask AI open
FAH_HISTORY_PATH = ROOT / "data" / fah_history.HISTORY_NAME
FAH_TRENDS_PATH = ROOT / "data" / fah_trends.TRENDS_NAME
HIST_JS_PATH = ROOT / "hist_chart.js"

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
  <a href="#my-watchlist">My Watchlist</a>
  <a href="#flip-tracker">Flip Tracker</a>
  <a href="#plays">Top Plays</a>
  <a href="#audit">Audit Traps</a>
  <a href="#trap-shield">Trap Shield</a>
  <a href="#full-ah">Full-AH Scanner</a>
  <a href="#capital">Capital Plan</a>
  <a href="#cycles">Cycle Timing</a>
  <a href="#scorecard">Scorecard</a>
  <a href="#backtest">Backtest</a>
  <a href="#watchlist">Tracked Watchlist</a>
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
    {f'<p class="small">{pf_ev(mv.get("ev"))}</p>' if mv.get("ev") else ""}
    <div class="hero-src">{src_line}</div>
  </div>
  <div class="hero-verdict">
    <div class="verdict-head"><span class="badge {cls}">{icon} {esc(sentiment.title())}</span><h2>{esc(mv.get("headline") or "Market verdict")}</h2></div>
    <p>{esc(mv.get("summary") or "")}</p>
    {cached}
  </div>
</section>"""


def render_kpis(d: dict, sc: dict, a: dict | None = None) -> str:
    """Pure-flip picks (data-gated, counted from the lists shown below), top flask and scan/scorecard. Cooldown
    margins are not headline numbers: they live in the Highlights side note and the charts."""
    a = a if isinstance(a, dict) else {}
    oc = d.get("overnight_candidates") if isinstance(d.get("overnight_candidates"), dict) else {}
    acts = [x for x in a.get("top_actions") or [] if isinstance(x, dict) and x.get("ev")]
    flips = [x for x in a.get("flip_candidates") or [] if isinstance(x, dict)]
    a_on = [x for x in a.get("overnight_buy_before_bed") or [] if isinstance(x, dict)]
    on = a_on or [c for c in oc.get("candidates") or [] if isinstance(c, dict) and c.get("fits_overnight_budget") is not False]
    held = sum(pure_flip.removed_total(d, a).values())
    n = len(acts) + len(flips) + len(on)
    tiles = [
        f"""<div class="kpi">
  <p class="kpi-label">Pure-Flip Picks</p>
  <p class="kpi-value {"pos" if n else "muted"}">{n}</p>
  <p class="kpi-item">{len(acts)} plays · {len(flips)} flips · {len(on)} overnight</p>
  <p class="kpi-sub"><span>{held} held back by the data gate</span><span>≥{pure_flip.PF_MIN_DAYS}d history · ≥{pure_flip.PF_MIN_SPD:g} sold/d · ≤ median</span></p>
</div>"""
    ]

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
    """⤢ button; its aria-haspopup / aria-controls / aria-label ("Item details: <name>", from the host's
    data-name) and title are added by the page JS (the drawer itself needs JS) to keep ~45 copies out of the HTML."""
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        return ""
    return f'<button type="button" class="dr-open" data-iid="{item_id}">⤢</button>'


def pf_ev(ev: dict | None) -> str:
    """Compact pure-flip data-gate evidence of a headline pick (pure_flip.ev_text): history n / days, sold/day and the
    observed median its sell target is backed by."""
    t = pure_flip.ev_text(ev)
    return f'<span class="pf-ev" title="Data gate: observations · days · sold/day · median the target is backed by">✓ {esc(t)}</span>' if t else ""


def pf_removed(counts: dict | None, what: str) -> str:
    """'Pure flips only: 2 cooldown craft · 3 net <1g removed' (pure_flip.DROP_LABEL) or ''."""
    if not counts:
        return ""
    parts = " · ".join(f"{v} {pure_flip.DROP_LABEL.get(k, k)}" for k, v in counts.items())
    return f'<p class="muted small">Pure flips only — {esc(what)} held back: {esc(parts)}.</p>'


def trap_badge(t: dict | None) -> str:
    """Trap Shield badge: ✓ Trap-checked (ok) / ⚠ soft warnings / ✕ hard block (reason on hover)."""
    if not isinstance(t, dict) or t.get("v") not in ("ok", "warn", "block"):
        return ""
    if t["v"] == "ok":
        return '<span class="badge good" title="Trap Shield: no supply wall, inflated anchor, bait listing, illiquidity, falling knife or deposit bleed found">✓ Trap-checked</span>'
    labels = ", ".join(trap_filters.TRAP_LABEL.get(c, c) for c in (t.get("codes") or [])[:2])
    if t["v"] == "warn":
        return f'<span class="badge warning" title="Trap Shield: {esc(t.get("reason"))}">⚠ {esc(labels or "warning")}</span>'
    return f'<span class="badge critical" title="Trap Shield: {esc(t.get("reason"))}">✕ Trap: {esc(labels or "blocked")}</span>'


def trap_line(t: dict | None) -> str:
    """Wall depth / liquidity / deposit-adjusted net (+ warning text) under a card or row."""
    if not isinstance(t, dict):
        return ""
    parts = []
    w = t.get("wall") if isinstance(t.get("wall"), dict) else {}
    if isinstance(w.get("units"), int):
        parts.append(f"wall {w['units']:,}u / {w.get('gold_g') or 0:g}g below target"
                     + (f" = {w['days']:g}d of sales" if isinstance(w.get("days"), (int, float)) else "") + (" (est.)" if w.get("est") else ""))
    if isinstance(t.get("spd"), (int, float)):
        parts.append(f"{t['spd']:,.0f} sold/d")
    if isinstance(t.get("net_g"), (int, float)):
        parts.append(f"net after cut + deposits {t['net_g']:+.2f}g")
    pt, rt = t.get("paper_target"), t.get("realistic_target")
    if isinstance(pt, int) and isinstance(rt, int) and rt < pt:
        parts.append(f"target capped {fmt_gold(pt)} → {fmt_gold(rt)}")
    if isinstance(t.get("effective_cost"), int):
        parts.append(f"order-book mats {fmt_gold(t['effective_cost'])}")
    if t.get("v") == "warn" and t.get("reason"):
        parts.append(str(t["reason"]))
    return f'<div class="reag">🛡 {esc(" · ".join(parts))}</div>' if parts else ""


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
    pen = (r.get("trap") or {}).get("penalty") if isinstance(r.get("trap"), dict) else None
    if isinstance(pen, int) and pen > 0:
        parts_txt += f" − Trap Shield {pen}"
    rows.append(_ev_row("Confidence", f"<b>{esc(r.get('conf'))}</b>/100 = {parts_txt}"))
    rows.append(_ev_row("Data", f"{esc(r.get('days'))} days observed · {esc(r.get('runs'))} per-run snapshots · {esc(r.get('obs'))} obs in 14d"))
    return f'<dl class="ev-grid">{"".join(rows)}</dl>'


def evidence_body(r: dict | None, stats: dict | None, lazy_id: int | None = None) -> str:
    """Evidence block for one quant record with a win-rate placeholder (filled per section strategy).

    lazy_id (the record's item id) ships only the strategy win-rate chip: the page JS renders the factual summary chips
    (evidenceChips, the mirror of _evidence_chips) from the quant payload ("q"/"qx") on load and fills the identical
    detail grid on first expand, so the ~30 server-rendered cards and rows don't each carry ~1-3 KB of markup."""
    if not isinstance(r, dict):
        return '<div class="ev ev-none">Evidence: insufficient data (no quant record for this item yet)</div>'
    if isinstance(lazy_id, int) and not isinstance(lazy_id, bool):
        return (
            f'<details class="ev" data-ev-iid="{lazy_id}"><summary>{EV_WR_TOKEN}</summary></details>'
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
    "strategy", "bb.mid", "span_d", "trap.penalty",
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


def _js_round(v: float) -> int:
    """JavaScript Math.round (ties toward +Infinity), bit-exact for the page-side re-derivations."""
    r = math.floor(v)
    return int(r + 1 if v - r >= 0.5 else r)


def _isnum(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _isint(v) -> bool:
    return _isnum(v) and float(v).is_integer()  # JS Number.isInteger


def _pct_ref(g):
    ref = g("med14") if g("med14") is not None else g("med7")
    return ref if _isnum(ref) and ref else None


# Quant fields the page JS re-derives from other shipped fields (quantRec, same order and formulas): (field,
# Python mirror of the JS formula returning None when its inputs are missing). Python's round() and the fetch-time
# floats do not always agree with the JS formula, so derive_quant only drops the values it reproduces exactly.
# Each input guard is at least as wide as the JS one, so a row the JS would fill in is always checked here first.
QUANT_DERIVED = (
    ("targets.net", lambda g: _js_round(g("targets.sell") * 0.95) - g("targets.buy")
        if _isnum(g("targets.sell")) and _isnum(g("targets.buy")) else None),
    ("targets.buy_cap", lambda g: math.floor(g("targets.sell") * 0.95 / 1.1) if _isnum(g("targets.sell")) else None),
    ("targets.roi_pct", lambda g: _js_round(g("targets.net") / g("targets.buy") * 100 * 10) / 10
        if _isnum(g("targets.net")) and _isnum(g("targets.buy")) and g("targets.buy") else None),
    ("targets.buy_now", lambda g: g("cur") <= g("targets.buy_cap") if _isnum(g("cur")) and _isnum(g("targets.buy_cap")) else None),
    ("bb.hi", lambda g: 2 * g("bb.mid") - g("bb.lo") if _isint(g("bb.mid")) and _isint(g("bb.lo")) else None),
    ("liq.wall_pct", lambda g: _js_round(g("liq.q5") / g("liq.qty") * 100 * 10) / 10
        if _isnum(g("liq.q5")) and _isnum(g("liq.qty")) and g("liq.qty") else None),
    ("intraday.late_vs_prime_pct", lambda g: _js_round((g("intraday.late.avg") / g("intraday.prime.avg") - 1) * 100 * 10) / 10
        if _isnum(g("intraday.late.avg")) and _isnum(g("intraday.prime.avg")) and g("intraday.prime.avg") else None),
    ("conf_band", lambda g: ("high" if g("conf") >= 70 else "medium" if g("conf") >= 45 else "low") if _isnum(g("conf")) else None),
    ("pct_vs_med", lambda g: _js_round((g("cur") / _pct_ref(g) - 1) * 100 * 10) / 10
        if _isnum(g("cur")) and _pct_ref(g) is not None else None),
)


def derive_quant(*tables: dict) -> list[str]:
    """Null every QUANT_DERIVED value the page JS reproduces exactly from the other fields (in place, on slim_quant
    rows); returns the derived field names (payload "qd"). A field whose value is missing while its inputs are known
    would be wrongly filled in by the JS, so such a field is not derived at all."""
    idx = {f: i for i, f in enumerate(QUANT_FIELDS)}
    rows = [v for t in tables for v in t.values()]
    drop: dict[str, list] = {}
    for field, fn in QUANT_DERIVED:
        hits = []
        for v in rows:
            want = fn(lambda k, v=v: v[idx[k]])
            if want is None:
                continue
            if v[idx[field]] is None:
                hits = None
                break
            if isinstance(v[idx[field]], bool) == isinstance(want, bool) and v[idx[field]] == want:
                hits.append(v)
        if hits is not None:
            drop[field] = hits
    for field, hits in drop.items():
        for v in hits:
            v[idx[field]] = None
    return list(drop)


def _conf_parts_js(g, trp: dict):
    """Python mirror of the page's conf_parts re-derivation (quantRec): the six confidence terms from obs, span_d,
    liq.score, vol.pct, agree and the strategy's shipped track-record term, rounded like JS Math.round. Literal
    constants on purpose: they mirror the JS, so a change in quant_engine makes rows differ (kept) instead of
    being re-derived wrongly."""
    obs, span, ag = g("obs"), g("span_d"), g("agree")
    if not (_isnum(obs) and _isnum(span) and isinstance(ag, list) and len(ag) == 2 and all(_isnum(x) for x in ag)):
        return None
    vol, liq = g("vol.pct"), g("liq.score")

    def pr(w, x):
        return _js_round(w * min(1, max(0, x)) * 10) / 10
    return [pr(15, obs / 28), pr(10, span / 14), pr(20, (liq or 0) / 100), pr(15, 1 - vol / 30 if _isnum(vol) else 0),
            pr(25, ag[0] / ag[1] if ag[1] else 0), trp.get(g("strategy") or "Other", 0)]


CONF_PARTS_DERIVE_MIN_ROWS = 40


def derive_conf_parts(payload: dict) -> int:
    """Payload compaction (build_payload, real-size tables): null every conf_parts list the page re-derives exactly (_conf_parts_js;
    the per-strategy track-record term ships once as "trp") and list it in "qd". All or nothing like derive_quant:
    a row whose conf_parts is missing while the JS would fill it in disables the derivation. Returns rows nulled."""
    idx = {f: i for i, f in enumerate(QUANT_FIELDS)}
    rows = [v for t in (payload.get("q") or {}, payload.get("qx") or {}) for v in t.values()]
    trp: dict = {}
    for v in rows:
        cp = v[idx["conf_parts"]]
        if isinstance(cp, list) and len(cp) == 6:
            trp.setdefault(v[idx["strategy"]] or "Other", []).append(cp[5])
    trp = {k: xs[0] for k, xs in trp.items() if all(x == xs[0] for x in xs)}
    hits = []
    for v in rows:
        want = _conf_parts_js(lambda k, v=v: v[idx[k]], trp)
        if want is None:
            continue
        if v[idx["conf_parts"]] is None:
            return 0
        if v[idx["conf_parts"]] == want:
            hits.append(v)
    for v in hits:
        v[idx["conf_parts"]] = None
    if hits:
        payload["qd"] = list(payload.get("qd") or []) + ["conf_parts"]
        payload["trp"] = trp
    return len(hits)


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
                f'<div class="reag">{trap_badge(r.get("trap"))} mats {esc(fmt_gold(r["cost"]))}'
                f'{" (listed " + esc(fmt_gold(r["paper_cost"])) + ")" if r.get("trap") and r.get("paper_cost") != r["cost"] else ""}'
                f' → value {esc(fmt_gold(r["value"]))} × 0.95 · ROI {r["roi_pct"]:+.1f}% · {r["spd"]:g} sold/day</div>'
                f'{trap_line(r.get("trap")) if (r.get("trap") or {}).get("v") == "warn" else ""}'
                f'<div class="reag">{_hl_fact(q_items.get(str(r["item_id"])) if r["item_id"] else None)}</div></li>'
            )
        n_trap = prof.get("n_trapped") or 0
        trap_txt = f" · {n_trap} filtered by Trap Shield" if n_trap else ""
        body = f'<ol class="hl-list">{"".join(rows)}</ol>' if rows else (
            f'<p class="empty">No profitable {esc(prof["prof"])} recipe selling ≥{highlights.MIN_CRAFT_SOLD_PER_DAY:g}/day in this snapshot '
            f'({prof["n_profitable"]} profitable of {prof["n_rows"]} complete rows{esc(trap_txt)}).</p>')
        craft_cards.append(
            f'<div class="hl-sub"><h4>{esc(prof["prof"])} {prof["skill"]} <span class="muted small">· {prof["n_profitable"]} profitable of {prof["n_rows"]}{esc(trap_txt)}</span></h4>{body}</div>'
        )
    cdn = highlights.cooldown_note(d)
    cd_bits = [f"{lbl} {fmt_gold(net, signed=True)}" for lbl, net in cdn["margins"]]
    if cdn["other"]:
        cd_bits.append(f'{cdn["other"]} more profitable transmute/CD recipes in Craft profits')
    cd_note = (f'<p class="muted small">⏱ <b>Cooldown crafts</b> (side note — not flips, never ranked as picks): {esc(" · ".join(cd_bits))}.</p>'
               if cd_bits else "")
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
      <p class="muted small">Best net profit per craft (realistic output value × 0.95 − mats bought off the live order book when Trap Shield ran, else Forever AH prices) among outputs selling ≥{highlights.MIN_CRAFT_SOLD_PER_DAY:g}/day; illiquid, unaffordable (&gt;40% of bankroll) or no-margin crafts are filtered, so fewer than 3 can show. Verify you know the recipe at your skill.</p>
      <div class="budget-note muted small" data-for="hl-craft"></div>
      <div class="hl-split" data-budget="hl-craft">{"".join(craft_cards)}</div>
      {cd_note}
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
  <div class="sec-head"><h2 id="watchlist-h">Tracked Watchlist — Factual Evidence</h2><p>The dashboard's fixed list of core items (your own starred items are in <a href="#my-watchlist">My Watchlist</a>). Deterministic quant signals from observed snapshots only (no estimates). Tap the evidence line for medians, SMA/EMA, bands, volatility, intraday CT windows, reset momentum and the confidence breakdown; ⤢ (or the card) opens the price-history drawer. {esc(meta)}</p></div>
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
    vi = trap_filters.verdict_index(d) if isinstance(d.get("trap_shield"), dict) else None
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
        fits = r.get("fits_overnight_budget")  # post-sizing allocation (trap_filters.allocate_overnight)
        if fits if isinstance(fits, bool) else running_spend + bud_f <= allocation_g + 1e-9:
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
            sz_html = sizing_html(pick_sizing(r))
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
            tr = r.get("trap") if isinstance(r.get("trap"), dict) else (trap_filters.lookup(vi, iid, name) if vi else None)
            # Budget filter: an overnight pick needs its whole suggested quantity -> cost = max spend (copper)
            cost_attr = _cost_attr(_g_to_copper(r.get("max_budget_g")))
            rows_html.append(
                f"""<tr class="has-ev"{_drawer_attrs(dr_id, name)}{cost_attr}>
  <td data-label="Item"><div class="on-val"><b>{esc(name)}</b>{id_tag}{_drawer_btn(dr_id, name)}<div class="reag"><span class="badge {ccls}">{ci} {esc(conf.title())}</span> {trap_badge(tr)}</div>{trap_line(tr)}{f'<div class="reag">{pf_ev(r.get("ev"))}</div>' if r.get("ev") else ""}</div></td>
  <td data-label="Buy Max (g)" class="num"{_v(r.get("buy_max_g"))}>{esc(buy_txt)}</td>
  <td data-label="Target Relist (g)" class="num"{_v(r.get("relist_target_g"))}>{esc(sell_txt)}</td>
  <td data-label="Qty / Max Spend" class="num"{_v(r.get("max_budget_g"))}><div class="on-val">{sz_html or f'{esc(qty_txt)}<div class="reag">{esc(budget_txt)} max</div>'}</div></td>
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

    # screener picks the pure-flip data gate held back (pure_flip.finalize), with the first few names
    names = ", ".join(str(x.get("item_name")) for x in (oc.get("data_gated") or [])[:6] if isinstance(x, dict))
    traps_html = pf_removed(oc_stats.get("data_gate"), "screener picks").replace(".</p>", f" ({esc(names)}).</p>" if names else ".</p>")
    if traps:
        t_items = []
        for t in traps:
            if not isinstance(t, dict) or not (t.get("item_name") or t.get("name")):
                continue
            t_items.append(
                f'<li><b>{esc(t.get("item_name") or t.get("name"))}</b>: {esc(t.get("reason") or t.get("flag") or "excluded")}</li>'
            )
        if t_items:
            traps_html += f'<div class="on-traps"><h4>⚠ Screened-Out Overnight Traps</h4><ul>{"".join(t_items)}</ul></div>'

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


def render_my_watchlist() -> str:
    """Personal watchlist shell: the page JS fills it from this browser's localStorage (never sent anywhere)."""
    return """
<section id="my-watchlist" aria-labelledby="mywl-h">
  <div class="sec-head"><h2 id="mywl-h">☆ My Watchlist</h2><p>Your own starred items, saved only in this browser. Star (☆) any item row, card or the item drawer. Prices and targets come from this snapshot; net is after the 5% AH cut.</p></div>
  <div class="card">
    <p class="notice" id="mywl-note" role="status" hidden></p>
    <div id="mywl-body"><p class="empty">Enable JavaScript to use My Watchlist.</p></div>
    <div class="toolbar wl-export">
      <button type="button" class="btn" id="mywl-export" disabled>Copy Auctionator shopping list</button>
      <label class="toggle-chk"><input type="checkbox" id="mywl-tgt"> Use the buy target as max price when you set none</label>
      <span class="small muted" id="mywl-export-msg" role="status" aria-live="polite"></span>
    </div>
    <div id="mywl-export-box" hidden>
      <label class="field-label" for="mywl-export-text">Auctionator import text (Shopping tab → Import, paste)</label>
      <textarea id="mywl-export-text" class="wl-ta" rows="3" readonly spellcheck="false"></textarea>
    </div>
    <p class="small muted">Format checked against Auctionator's own import code: one list line <code>List name^search^search</code>; each search is an exact <code>"Item Name"</code>, plus the max price in gold per unit (10th <code>;</code> field) when one is set. Importing replaces a list of the same name. Analysis only: nothing here buys, posts or bids — you search and buy by hand in game.</p>
  </div>
</section>"""


def render_flip_tracker() -> str:
    """250g -> 900g flip P&L tracker shell (manual records in localStorage, integer copper math in the page JS)."""
    return """
<section id="flip-tracker" aria-labelledby="flip-h">
  <div class="sec-head"><h2 id="flip-h">Flip P&amp;L Tracker · 250g → 900g</h2><p>Your own manual records of flips you made by hand in game, saved only in this browser. Net = sale × qty − 5% AH cut (rounded to the copper), all in whole copper.</p></div>
  <div class="card">
    <p class="notice" id="flip-note" role="status" hidden></p>
    <div id="flip-body"><p class="empty">Enable JavaScript to use the flip tracker.</p></div>
  </div>
</section>"""


def render_actions(a: dict, d: dict | None = None) -> str:
    vi = trap_filters.verdict_index(d) if isinstance((d or {}).get("trap_shield"), dict) else None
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
        sz = sizing_html(x.get("sizing"))
        if sz:
            hold_extra += f'<div><dt>Size</dt><dd>{sz}</dd></div>'
        if x.get("trap_capped") and x.get("paper_target_sell"):
            target_sell = f"{target_sell} (capped from {x['paper_target_sell']})"
        tr = trap_filters.lookup(vi, x.get("item_id"), x.get("item_name")) if vi else None
        if x.get("ev"):
            hold_extra += f'<div><dt>Data</dt><dd>{pf_ev(x["ev"])}</dd></div>'
        cards.append(
            f"""<article class="action cat-{esc(cat)}">
  <div class="action-top">
    <span class="rank">#{i}</span>
    <span class="action-badges">{trap_badge(tr)}{conf_badge}<span class="cat">{CATEGORY_ICON.get(cat, "•")} {esc(cat.title())}</span></span>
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
    pf = a.get("pure_flip") if isinstance(a.get("pure_flip"), dict) else {}
    gone = {k: v for k, v in (pf.get("removed") or {}).items()}
    return f"""
<section id="plays" aria-labelledby="plays-h">
  <div class="sec-head"><h2 id="plays-h">Audited High-Conviction Plays</h2><p>Gemini screens the full market, then stress-tests liquidity, trends, and 5% AH cut. Pure buy-low/sell-high flips only, each backed by ≥{pure_flip.PF_MIN_DAYS}d / {pure_flip.PF_MIN_OBS} obs of history, ≥{pure_flip.PF_MIN_SPD:g} sold/day, a target ≤ the observed median, ≥{pure_flip.PF_MIN_ROI_PCT:g}% ROI and ≥{pure_flip.PF_MIN_NET_G:g}g net. NA reset: Tue 9:00 AM CT · peak 7 PM – 1 AM CT.</p></div>
  {pf_removed(gone, "brief picks")}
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


TRAP_AUDIT_ROWS = 25  # most tempting blocked items (by paper profit) shown under "All"; the rest via the reason chips


def _conc_html(items: list) -> str:
    """Soft concentration warnings (trap_filters.concentration) as a short list; a Gemini-scope warning on the same
    bucket and the same picks as an earlier (screener) one is the same exposure and is listed once."""
    lis, seen = [], set()
    for c in items:
        sig = (c.get("key"), frozenset(c.get("picks") or [])) if isinstance(c, dict) else None
        if sig in seen:
            continue
        seen.add(sig)
        if isinstance(c, dict) and c.get("detail"):
            lis.append(f'<li><span class="badge warning">⚠ concentration</span> {esc(c["detail"])}: {esc(", ".join(c.get("picks") or []))}</li>')
    return f'<ul class="conc">{"".join(lis)}</ul>' if lis else ""


def render_trap_shield(d: dict, a: dict | None = None) -> str:
    """Trap Shield transparency: what was checked, soft concentration warnings and a collapsible "Traps Filtered
    Out (N)" audit table of EVERY blocked item with reason filter chips (All = the top 25 by paper profit; a reason
    chip shows every row carrying that flag code, read from data-flags)."""
    ts = d.get("trap_shield")
    if not isinstance(ts, dict):
        return ""
    blocked = [e for e in ts.get("blocked") or [] if isinstance(e, dict)]
    n = int(ts.get("blocked_count") or len(blocked))
    counts = " · ".join(f"{trap_filters.TRAP_LABEL.get(k, k)} {v}" for k, v in (ts.get("counts_by_flag") or {}).items())
    ordered = sorted(blocked, key=lambda e: -(e.get("paper_profit_g") or 0) if isinstance(e.get("paper_profit_g"), (int, float)) else 0)
    rows, by_flag = [], {}
    for i, e in enumerate(ordered):
        pp = e.get("paper_profit_g")
        codes = [c for c in dict.fromkeys(e.get("flags") or []) if isinstance(c, str)] or ["other"]
        for c in codes:
            by_flag[c] = by_flag.get(c, 0) + 1
        iid = e.get("item_id")
        attrs = (f' data-iid="{iid}"' if isinstance(iid, int) and not isinstance(iid, bool) else "") + f' data-flags="{esc(" ".join(codes))}"'
        attrs += ' class="tx" hidden' if i >= TRAP_AUDIT_ROWS else ""
        rows.append(
            f'<tr{attrs}><td>{esc(trap_filters.SECTION_LABEL.get(e.get("section"), e.get("section")))}</td>'
            f'<td>{esc(e.get("name"))}</td><td class="num">{esc(_fmt_g_num(pp, signed=True) if isinstance(pp, (int, float)) else "—")}</td>'
            f'<td>{esc(e.get("reason"))}</td></tr>'
        )
    chips = "".join(
        f'<button type="button" data-tf="{esc(k)}" aria-pressed="false">{esc(trap_filters.TRAP_LABEL.get(k, k))} <b>{v}</b></button>'
        for k, v in sorted(by_flag.items(), key=lambda x: (-x[1], x[0])))
    more = (f'<p class="muted small" id="trap-more">All shows the top {TRAP_AUDIT_ROWS} of {len(rows)} by paper profit; pick a reason to see every row with it.</p>'
            if len(rows) > TRAP_AUDIT_ROWS else "")
    if n > len(rows):
        more += f'<p class="muted small">{n - len(rows)} more blocked item(s) were not stored in this snapshot.</p>'
    table = (
        f'<div class="seg-toggle trap-chips" role="group" aria-label="Filter blocked items by reason"><button type="button" class="active" data-tf="" aria-pressed="true">All <b>{len(rows)}</b></button>{chips}</div>'
        '<div class="tbl-wrap"><table class="data sortable static-sort"><thead><tr><th>Section</th><th>Item</th>'
        f'<th class="num">Paper profit</th><th>Why it was rejected</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>{more}'
        if rows else '<p class="empty">No item was hard-blocked in this snapshot.</p>'
    )
    conc = _conc_html(list(ts.get("concentration") or []) + list((a or {}).get("trap_concentration") or []))
    conc_card = f'<div class="card"><h3 class="card-h">Correlated exposure (soft warning)</h3>{conc}</div>' if conc else ""
    return f"""
<section id="trap-shield" aria-labelledby="trap-shield-h">
  <div class="sec-head"><h2 id="trap-shield-h">Trap Shield</h2><p>Overnight picks, live deals, crafts, flip targets and the Gemini brief are checked against the live Battle.net order book: supply walls below the sell target, inflated listing-median anchors (vs market value / p10; for BoE gear without one, the cheap cluster of a bimodal book), bait &amp; penny listings, thin or illiquid BoE markets, falling knives, deposit bleed, crafting mirages and thin margins (realistic net below the 1s / 8% ROI / 0.50g screener floor; deep liquid commodities above 4% ROI stay as warned picks). Flip and Gemini targets are capped at the realistic price; picks are sized to ≤22% of the bankroll, the book depth and liquidity. Hard blocks are removed; soft warnings lower confidence. Checked {esc(ts.get("checked_count", 0))} · blocked {esc(n)} · warned {esc(ts.get("warned_count", 0))} · {esc(ts.get("generated_at_ct") or "")} ({esc(ts.get("mode") or "")}).</p></div>
  {conc_card}
  <div class="card"><details class="trap-audit"><summary><b>Traps Filtered Out ({esc(n)})</b> <span class="muted small">{esc(counts)}</span></summary>{table}</details></div>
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


def render_patterns_flips(a: dict, d: dict | None = None) -> str:
    vi = trap_filters.verdict_index(d) if isinstance((d or {}).get("trap_shield"), dict) else None
    pcards = []
    for p in a.get("pattern_calls") or []:
        pat = (p.get("pattern") or "range_bound").lower()
        icon, label, cls = PATTERN_META.get(pat, PATTERN_META["range_bound"])
        pcards.append(
            f"""<div class="pattern">
  <div class="pattern-head"><h3>{esc(p.get("item"))}</h3><span class="badge {cls}">{icon} {esc(label)}</span></div>
  <p class="signal">{esc(p.get("signal"))}</p>
  {f'<p class="paction"><b>Action:</b> {esc(p.get("action"))}</p>' if p.get("action") else ""}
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
            tr = trap_filters.lookup(vi, None, f.get("item")) if vi else None
            rows.append(
                f"""<tr{_cost_attr(_g_to_copper(buy_g))}><td><b>{esc(f.get("item"))}</b> {trap_badge(tr)}<div class="muted small">{esc(f.get("note"))}</div>{f'<div class="reag">{pf_ev(f.get("ev"))}</div>' if f.get("ev") else ""}</td>
<td class="num"{_v(buy_g)}>{esc(f.get("buy_below"))}</td><td class="num"{_v(parse_gold(f.get("target_sell")))}>{esc(f.get("target_sell"))}{f'<div class="reag">capped from {esc(f["paper_target_sell"])}</div>' if f.get("trap_capped") and f.get("paper_target_sell") else ""}</td><td>{esc(f.get("batch_size"))}{f'<div class="reag">{sizing_html(f.get("sizing"))}</div>' if f.get("sizing") else ""}</td>
<td class="num pos">{esc(f.get("est_margin"))}</td><td>{esc(f.get("posting_window"))}</td><td><span class="badge {rcls}">{ricon} {esc(risk.title())}</span></td></tr>"""
            )
        flip_html = f"""<p class="budget-note muted small" data-for="flipcands"></p><div class="tbl-wrap"><table class="data sortable static-sort" data-budget="flipcands"><thead><tr><th>Item</th><th class="num">Buy Below</th><th class="num">Target Sell</th><th>Batch Size</th><th class="num">Est. Margin</th><th>Posting Window</th><th>Risk</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""
    else:
        flip_html = '<p class="empty">No flip candidates cleared the bar this snapshot — don\'t force flips.</p>'
    note = f'<p class="flip-note">{esc(a.get("flip_market_note"))}</p>' if a.get("flip_market_note") else ""
    removed = (d or {}).get("deals_removed") if isinstance((d or {}).get("deals_removed"), list) else []
    deal_trap = (f' · <a href="#trap-shield">{len(removed)} removed by Trap Shield</a> (stale/phantom, thin, illiquid BoE)'
                 if (d or {}).get("deals_trap_checked") else "")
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
    <h3 class="card-h">Live Filtered Market Deals <span class="muted small">≥10 sold/day · 10–80% below market value · sorted by sellable profit{deal_trap} · <span id="deal-count"></span></span></h3>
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


def ask_ai_src() -> str:
    """Relative URL of the lazy Ask AI script with a content-hash cache buster (changes only when ask_ai.js does)."""
    try:
        v = hashlib.sha256(ASK_AI_PATH.read_bytes()).hexdigest()[:10]
    except OSError:
        v = "missing"
    return f"{ASK_AI_PATH.name}?v={v}"


def _sha10(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:10]


def long_history_srcs(trends_text: str | None) -> dict | None:
    """Payload "lt": content-hashed URLs of the history file, the trend stats and hist_chart.js, or None while
    data/fah_history.json.gz does not exist (the drawer then keeps its 8-day chart)."""
    try:
        hist = FAH_HISTORY_PATH.read_bytes()
        js = HIST_JS_PATH.read_bytes()
    except OSError:
        return None
    out = {"h": f"data/{FAH_HISTORY_PATH.name}?v={_sha10(hist)}", "js": f"{HIST_JS_PATH.name}?v={_sha10(js)}"}
    if trends_text:
        out["t"] = f"data/{FAH_TRENDS_PATH.name}?v={_sha10(trends_text.encode('utf-8'))}"
    return out


def render_ask_ai() -> str:
    """Ask AI shell: a floating button and an empty panel; ask_ai.js (loaded on the first click) fills the panel."""
    return (f'<button type="button" class="btn primary ai-fab" id="ask-ai-btn" data-src="{esc(ask_ai_src())}" aria-controls="ask-ai" '
            'aria-expanded="false">✦ Ask AI</button>\n<aside class="ai-panel" id="ask-ai" aria-label="Ask AI" hidden></aside>')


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
    crafts, craft_reagents = [], []
    crafting = d.get("crafting") or {}
    for prof_key, rows in crafting.items():
        if not isinstance(rows, list):
            continue
        limit = 100 if prof_key in ("alchemy", "tailoring") else 35
        for r in rows[:limit]:
            qty = r.get("crafted_quantity") or 1
            out_id = (r.get("item") or {}).get("item_id")
            out_name = (r.get("item") or {}).get("name")
            rec = q_items.get(str(out_id)) if isinstance(out_id, int) else None
            if rec:
                ev_ids.add(str(out_id))
            crafts.append(
                {
                    "item_id": out_id if rec else None,
                    # output item name only where it differs from the recipe (transmutes): star / Auctionator search name
                    "out": out_name if rec and out_name != r.get("recipe_name") else None,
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
            craft_reagents.append(r.get("reagents") or [])

    # reagent text "N× Name; ..." ships as [N, index into the "rn" name list, ...] (rebuilt by the page JS) where
    # every quantity is a whole number, so the rebuilt text is identical; other rows keep the text
    reagent_names: dict[str, int] = {}
    for c, gs in zip(crafts, craft_reagents):
        if gs and all(isinstance(g, dict) and type(g.get("quantity")) is int and abs(g["quantity"]) < 2**53
                      and isinstance(g.get("name"), str) for g in gs):
            c["reagents"] = [v for g in gs for v in (g["quantity"], reagent_names.setdefault(g["name"], len(reagent_names)))]

    # profit is floor(value x 0.95 - cost) on every Forever AH row: derived by the page JS (P.cpd) instead of shipped
    if crafts and all(isinstance(c["profit"], int) and isinstance(c["value"], int) and isinstance(c["cost"], int)
                      and c["profit"] == math.floor(c["value"] * 0.95 - c["cost"]) for c in crafts):
        for c in crafts:
            del c["profit"]
        crafts_derived = 1
    else:
        crafts_derived = 0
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
            **({"tv": r["trap"].get("v"), "tr": r["trap"].get("reason")} if isinstance(r.get("trap"), dict) else {}),
            "sz": sizing_attr(r.get("sizing") if isinstance(r.get("sizing"), dict) else trap_filters.position_size(
                r.get("unit_buyout"), None, r.get("sold_per_day"), "deals", DEFAULT_BUDGET_G, lot=r.get("quantity") or 1)),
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

    q_rows = {iid: slim_quant(q_items[iid], q.get("strategies")) for iid in sorted(ev_ids, key=int)}
    qx_rows = {iid: slim_quant(q_items[iid], q.get("strategies")) for iid in qx_ids}
    trap_ids = set(drawer_ids) | set(ev_ids) | set(qx_ids)
    derived = derive_quant(q_rows, qx_rows)  # nulls the re-derivable values in q_rows / qx_rows in place
    # Key order is a gzip choice (32 KB window; the payload follows the page markup): the pre-rendered win-rate chips
    # and small scalars first, the trap lines, the chart series, then the text tables with item names next to each
    # other (deals, crafts + reagent names, opp, movers, full_ah, cycles), then the quant value maps.
    out = {
        "wr": {name: strategy_winrate_chip(q.get("strategies"), name) for name in scorecard_mod.STRATEGIES},
        "cw": dict(quant_engine.CONF_WEIGHTS),
        "tgt": quant_engine.TARGET_NET_ROI * 100,
        "cpd": crafts_derived,
        "ts": trap_payload(d, trap_ids),
        "cd": cd_payload,
        "trend": trend_payload,
        "deals": deals,
        "crafts": crafts,
        "rn": list(reagent_names),
        "opp": opp_rows,
        "movers": {"h24": slim_movers(movers.get("h24")), "d7": slim_movers(movers.get("d7"))},
        "full_ah": fah_rows,
        "cycles": cycle_rows,
        # Factual evidence for JS-rendered rows: compact value arrays (QUANT_FIELDS order; "qd" = fields nulled
        # because quantRec re-derives them) + the "wr" win-rate chips above; rendered by evidenceHTML() in JS.
        "q": q_rows,
        "sz": sizing_payload(d, trap_ids),
        "qx": qx_rows,
        "qd": derived,
        "qf": list(QUANT_FIELDS),
        "colors": SERIES,
        "h": drawer_history(history, hist_ids),
        "fd": fah_daily,
    }
    if len(q_rows) + len(qx_rows) >= CONF_PARTS_DERIVE_MIN_ROWS:
        derive_conf_parts(out)  # ~1.2 KB gzip on the real page; small tables keep their explicit values
    return out


def trap_payload(d: dict, ids) -> dict:
    """Drawer Trap Shield lines: {item_id: [verdict, reason, net_g, wall_units, wall_gold_g, sold_per_day]} for
    the drawer-able items that were trap-checked in any section (empty without a trap_shield block). Sparse: an
    "ok" verdict carries no reason (the drawer says "no trap found") and trailing missing values are dropped."""
    if not isinstance(d.get("trap_shield"), dict):
        return {}
    vi = trap_filters.verdict_index(d)
    # a blocked item's reason is already in its Traps Filtered Out row: null here, read from the row by the drawer
    audit: dict[int, set] = {}
    for e in d["trap_shield"].get("blocked") or []:
        if isinstance(e, dict) and isinstance(e.get("item_id"), int):
            audit.setdefault(e["item_id"], set()).add(str(e.get("reason") or ""))
    out = {}
    for k in sorted({str(i) for i in ids if str(i).isdigit()}, key=int):
        t = vi["id"].get(int(k))
        if not t:
            continue
        w = t.get("wall") if isinstance(t.get("wall"), dict) else {}
        spd = t.get("spd")
        reason = "" if t.get("v") == "ok" else str(t.get("reason") or "")[:120]
        rows = audit.get(int(k)) or set()
        if t.get("v") == "block" and len(rows) == 1 and next(iter(rows)).startswith(reason):
            reason = None
        row = [t.get("v"), reason, t.get("net_g"), w.get("units"),
               w.get("gold_g"), round(spd) if isinstance(spd, (int, float)) and not isinstance(spd, bool) else None]
        while row and row[-1] is None:
            row.pop()
        out[k] = row
    return out


def sizing_attr(sz: dict | None) -> list | None:
    """[unit, depth, liq, cap, lot] (the inputs the page JS sizeFor() rescales to the active budget pill)."""
    if not isinstance(sz, dict) or not isinstance(sz.get("unit_c"), int):
        return None
    return [sz.get(k) if isinstance(sz.get(k), int) else None for k in ("unit_c", "depth", "liq", "cap", "lot")]


def sizing_html(sz: dict | None) -> str:
    """'Buy N · up to Xg (Y% of bankroll)' at the default bankroll; rescaled client-side from data-sz."""
    a = sizing_attr(sz)
    if not a:
        return ""
    return f'<span class="sz" data-sz="{",".join("" if v is None else str(v) for v in a)}">{esc(trap_filters.sizing_text(sz))}</span>'


def pick_sizing(r: dict, section: str = "overnight") -> dict | None:
    """Stored "sizing" of a pick, else a conservative one from its own buy price and quantity (older snapshots)."""
    if isinstance(r.get("sizing"), dict):
        return r["sizing"]
    buy = r.get("buy_max_copper") if isinstance(r.get("buy_max_copper"), int) else _g_to_copper(r.get("buy_max_g"))
    qty = r.get("suggested_qty")
    if not isinstance(buy, (int, float)) or not isinstance(qty, (int, float)) or isinstance(qty, bool) or qty <= 0:
        return None
    return trap_filters.position_size(buy, None, None, section, DEFAULT_BUDGET_G, qty_cap=int(qty))


def sizing_payload(d: dict, ids) -> dict:
    """Drawer sizing {item_id: sizing_attr} for drawer-able items with a sized pick (overnight > deal > quant flip)."""
    want = {int(i) for i in ids if str(i).isdigit()}
    out: dict[str, list] = {}

    def put(iid, sz) -> None:
        a = sizing_attr(sz)
        if isinstance(iid, int) and iid in want and a and str(iid) not in out:
            out[str(iid)] = a

    for c in (d.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance(c, dict):
            put(c.get("item_id"), c.get("sizing"))
    for x in d.get("deals") or []:
        if isinstance(x, dict):
            put(x.get("item_id"), x.get("sizing"))
    for k, rec in (_quant(d).get("items") or {}).items():
        if isinstance(rec, dict) and str(k).isdigit():
            put(int(k), rec.get("sizing"))
    return {k: out[k] for k in sorted(out, key=int)}  # id order (as JS iterates it): packs as "$k" gaps


# --------------------------------------------------------------------------- payload compaction
# Lossless, generic: lists of same-keyed dicts become column tables ({"$t": keys, "c": columns}), dicts of
# equal-length arrays become column maps ({"$m": keys, "c": columns}), and string/bool columns with many
# repeats become dictionaries ({"$d": distinct values, "i": indices}), and a numeric column that mostly
# repeats an earlier column of the same table becomes a sparse delta ({"$b": base column, "p": positions,
# "v": values}; e.g. sma7 vs ema7, or bb.mid vs sma14) or, for integer columns tracking an earlier one, an
# arithmetic delta ({"$a": base column, "d": [value - base, or [value] where either side is null]}). A column
# of same-length number tuples is stored transposed ({"$z": [first members, second members, ...]}), and the
# ascending item-id keys of a map are stored as gaps ({"$k": [first id, id - previous id, ...]}, either as the
# "$m" keys of a column map or as {"$k": gaps, "v": values} for any other dict).
# unpack() (and the JS mirror in the page) restores the exact original structure.
PACK_TABLE, PACK_MAP, PACK_DICT, PACK_BASE, PACK_ADD = "$t", "$m", "$d", "$b", "$a"
PACK_ZIP, PACK_KEYS = "$z", "$k"
DELTA_ADD_GAIN = 0.85  # an arithmetic delta must be <= 85% of the column's JSON length
DELTA_MAX_DIFF = 0.4  # at most 40% of the positions may differ from the base column
DELTA_MIN_LEN = 20


def _plain_nums(c) -> bool:
    return isinstance(c, list) and DELTA_MIN_LEN <= len(c) <= 20000 and all(
        v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)) for v in c)


def _ints(c) -> bool:
    return _plain_nums(c) and all(v is None or isinstance(v, int) for v in c)


def _jlen(o) -> int:
    return len(json.dumps(o, separators=(",", ":"), ensure_ascii=False))


def _delta_cols(cols: list) -> list:
    """Replace numeric columns that mostly equal an earlier numeric column with sparse deltas against it, and
    integer columns that track an earlier integer column with arithmetic deltas (whichever is shorter)."""
    out = list(cols)
    for j, c in enumerate(cols):
        if not _plain_nums(c):
            continue
        best = None
        limit = int(len(c) * DELTA_MAX_DIFF)
        for i in range(j):
            b = cols[i]
            if not _plain_nums(b) or len(b) != len(c):
                continue
            diff = [k for k, (x, y) in enumerate(zip(b, c)) if type(x) is not type(y) or x != y]
            if len(diff) <= limit and (best is None or len(diff) < len(best[1])):
                best = (i, diff)
        if best:
            out[j] = {PACK_BASE: best[0], "p": best[1], "v": [c[k] for k in best[1]]}
            continue
        if not _ints(c):
            continue
        cur = _jlen(c) * DELTA_ADD_GAIN
        for i in range(j):
            b = cols[i]
            if not _ints(b) or len(b) != len(c):
                continue
            d = [(y - x) if (x is not None and y is not None) else [y] for x, y in zip(b, c)]
            n = _jlen(d)
            if n < cur:
                cur, out[j] = n, {PACK_ADD: i, "d": d}
    return out


def _num_tuples(vals: list) -> bool:
    n = len(vals[0]) if vals and isinstance(vals[0], list) else 0
    return len(vals) >= 6 and 2 <= n <= 16 and all(isinstance(v, list) and len(v) == n and all(
        x is None or (isinstance(x, (int, float)) and not isinstance(x, bool)) for x in v) for v in vals)


def _key_gaps(keys: list) -> dict | None:
    """{"$k": gaps} for >= 3 canonical, strictly ascending integer-string keys (item ids), else None."""
    if len(keys) < 3 or not all(isinstance(k, str) and k.isdigit() and str(int(k)) == k and int(k) < 2**53 for k in keys):
        return None
    ids = [int(k) for k in keys]
    gaps = [ids[0]] + [b - a for a, b in zip(ids, ids[1:])]
    return {PACK_KEYS: gaps} if all(g > 0 for g in gaps[1:]) else None


def _unkey(k) -> list:
    if isinstance(k, dict):
        return [str(v) for v in itertools.accumulate(k[PACK_KEYS])]
    return k


def _pack_col(vals: list):
    if _num_tuples(vals):
        return {PACK_ZIP: [pack(list(c)) for c in zip(*vals)]}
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
                return {PACK_TABLE: keys, "c": _delta_cols([_pack_col([r[k] for r in obj]) for k in keys])}
        return [pack(v) for v in obj]
    if isinstance(obj, dict):
        vals = list(obj.values())
        if len(vals) >= 3 and all(isinstance(v, list) for v in vals):
            n = len(vals[0])
            if n and all(len(v) == n for v in vals):
                return {PACK_MAP: _key_gaps(list(obj)) or list(obj), "c": _delta_cols([_pack_col([v[i] for v in vals]) for i in range(n)])}
        gaps = _key_gaps(list(obj))
        if gaps:
            return {**gaps, "v": [pack(v) for v in vals]}
        return {k: pack(v) for k, v in obj.items()}
    return obj


def _unpack_col(c):
    if isinstance(c, dict) and PACK_ZIP in c:
        return [list(t) for t in zip(*(unpack(m) for m in c[PACK_ZIP]))]
    if isinstance(c, dict) and PACK_DICT in c:
        return [c[PACK_DICT][0]] * c["n"] if "n" in c else [c[PACK_DICT][i] for i in c["i"]]
    return unpack(c)


def _unpack_cols(cs: list) -> list:
    cols: list = []
    for c in cs:
        if isinstance(c, dict) and PACK_BASE in c:
            col = list(cols[c[PACK_BASE]])
            for k, v in zip(c["p"], c["v"]):
                col[k] = v
            cols.append(col)
        elif isinstance(c, dict) and PACK_ADD in c:
            cols.append([d[0] if isinstance(d, list) else x + d for x, d in zip(cols[c[PACK_ADD]], c["d"])])
        else:
            cols.append(_unpack_col(c))
    return cols


def unpack(obj):
    if isinstance(obj, list):
        return [unpack(v) for v in obj]
    if isinstance(obj, dict):
        if PACK_TABLE in obj:
            cols = _unpack_cols(obj["c"])
            return [dict(zip(obj[PACK_TABLE], row)) for row in zip(*cols)]
        if PACK_MAP in obj:
            cols = _unpack_cols(obj["c"])
            return {k: [c[i] for c in cols] for i, k in enumerate(_unkey(obj[PACK_MAP]))}
        if PACK_KEYS in obj:
            return {k: unpack(v) for k, v in zip(_unkey(obj), obj["v"])}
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
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:16px}
.kpi{background:var(--surface);border:1px solid var(--ring);border-radius:var(--radius);padding:15px 16px;display:flex;flex-direction:column;gap:4px;min-width:0}
.kpi-accent{border-color:#2e4a6e;background:linear-gradient(180deg,#151e29,#1a1a19)}
.kpi-label{margin:0;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.kpi-value{margin:0;font-size:25px;font-weight:700;letter-spacing:-.01em}
.kpi-value .unit{font-size:14px;font-weight:500;color:var(--muted)}
.kpi-item{margin:0;color:var(--gold-2);font-weight:600;font-size:14px}
.kpi-sub{margin:0;display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}
.delta{font-weight:600}
.formula{font-size:11px}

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
.trap-audit td:nth-child(2){font-weight:600}.trap-audit td:nth-child(4){font-size:12px}
.trap-chips{margin:10px 0}
.conc{margin:6px 0 0;padding-left:18px;font-size:13px}.conc li{margin:4px 0}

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
.ev-na{color:var(--muted);font-style:italic}.pf-ev{color:#8fd18f;font-size:11px}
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

/* Wave 6: my watchlist, flip tracker, drawer tools + CT heatmap */
.sr{position:absolute!important;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.wl-star{font:inherit;font-size:13px;line-height:1;margin-left:4px;padding:3px 6px;min-width:26px;min-height:24px;border-radius:7px;border:1px solid var(--line);background:var(--surface-2);color:var(--muted);cursor:pointer;vertical-align:middle}
.wl-star[aria-pressed="true"]{color:var(--gold);border-color:#5a4512}
.wl-star:hover{border-color:var(--gold)}
.wl-star:focus-visible,.dr-chart:focus-visible,.hm td:focus-visible,.fl-form :focus-visible,.wl-max:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.wl-star.wide{margin-left:0;color:var(--ink);min-height:34px}
.wl-star.wide[aria-pressed="true"]{color:var(--gold-2)}
.dr-tools{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-top:12px}
.wl-max,.fl-form input,.fl-form select,.wl-ta{font:inherit;font-size:13px;color:var(--ink);background:var(--page);border:1px solid var(--line);border-radius:8px;padding:6px 9px;min-height:34px}
.wl-max{width:110px}
.wl-max[aria-invalid="true"],.fl-form [aria-invalid="true"]{border-color:var(--critical)}
.wl-ta{width:100%;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;resize:vertical}
.wl-export{margin:12px 0 0}
.fl-form{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px 12px;align-items:end;margin:14px 0}
.fl-form label{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin-bottom:4px}
.fl-form input,.fl-form select{width:100%;min-width:0}
.fl-act{display:flex;gap:8px;flex-wrap:wrap}
.fl-err{grid-column:1/-1;margin:0;color:#ef6262;font-size:13px}
.fl-err:empty{display:none}
.fl-grid{grid-template-columns:repeat(auto-fit,minmax(130px,1fr))}
.fl-grid .reag{display:block}
.fl-prog{margin:4px 0 8px}
.fl-prog-lbl{display:flex;justify-content:space-between;gap:8px;color:var(--ink-2);margin-bottom:4px}
.fl-btns{display:inline-flex;gap:6px}
.fl-file:focus-within{outline:2px solid var(--gold);outline-offset:2px}
.fl-more{margin-top:14px}.fl-more>summary{cursor:pointer;color:var(--ink-2);font-size:13px}
.hm-wrap{max-width:560px}
table.hm{border-collapse:separate;border-spacing:2px;width:100%;table-layout:fixed;font-size:11px;font-variant-numeric:tabular-nums}
table.hm th{font-weight:600;color:var(--muted);font-size:10px;padding:2px 0;text-align:center}
table.hm tbody th{text-align:right;padding-right:4px;width:30px}
table.hm thead th:first-child{width:30px}
table.hm td{height:20px;text-align:center;border-radius:3px;padding:0;cursor:default;font-weight:600}
table.hm td:hover{box-shadow:inset 0 0 0 2px rgba(255,255,255,.55)}
table.hm .hm-all{border-left:2px solid var(--surface)}
.hm-na{background:repeating-linear-gradient(45deg,#222220 0 3px,#1a1a19 3px 6px);color:var(--muted)}
.hm-legend{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;color:var(--ink-2);margin:6px 0}
.hm-ramp{display:inline-block;width:110px;height:10px;border-radius:3px;background:linear-gradient(90deg,#3987e5,#383835 50%,#e66767)}
.hm-key{display:inline-block;width:14px;height:12px;border-radius:3px;text-align:center;line-height:12px;margin-left:8px}
.hm-read{min-height:1.5em;color:var(--ink-2);margin:6px 0 2px}
@media (max-width:700px){.mywl-table td[data-label=""]::before{content:none}.wl-max{width:100%}.fl-form{grid-template-columns:1fr 1fr}.dr-tools .btn{flex:1}}
@media (max-width:380px){.fl-form{grid-template-columns:1fr}table.hm{font-size:10px}table.hm tbody th,table.hm thead th:first-child{width:24px}}
@media (forced-colors:active){table.hm td{border:1px solid CanvasText}}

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
#my-watchlist [hidden],#flip-tracker [hidden],.drawer [hidden]{display:none!important}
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
.ai-fab{position:fixed;right:16px;bottom:16px;z-index:30;box-shadow:0 6px 24px rgba(0,0,0,.5)}.ai-fab[hidden]{display:none}
@media print{.scan-actions,.scan-status,.ai-fab{display:none}body{background:#fff;color:#000}.card,.kpi,.action,.trap{break-inside:avoid}}
"""

JS = r"""
(function(){
  "use strict";
  /* ---------------- payload (compact columnar encoding, see build_dashboard.pack) ---------------- */
  function unkey(k){
    if (Array.isArray(k)) return k;
    let id = 0;
    return k.$k.map(g => String(id += g));
  }
  function unpackCol(c){
    if (c && !Array.isArray(c) && c.$z) { const m = c.$z.map(unpack); return m[0].map((_, i) => m.map(x => x[i])); }
    if (c && !Array.isArray(c) && c.$d) return c.i ? c.i.map(i => c.$d[i]) : new Array(c.n).fill(c.$d[0]);
    return unpack(c);
  }
  function unpackCols(cs){
    const cols = [];
    cs.forEach(c => {
      if (c && !Array.isArray(c) && c.$b !== undefined) { const col = cols[c.$b].slice(); c.p.forEach((k, j) => { col[k] = c.v[j]; }); cols.push(col); }
      else if (c && !Array.isArray(c) && c.$a !== undefined) cols.push(cols[c.$a].map((x, k) => Array.isArray(c.d[k]) ? c.d[k][0] : x + c.d[k]));
      else cols.push(unpackCol(c));
    });
    return cols;
  }
  function unpack(o){
    if (Array.isArray(o)) return o.map(unpack);
    if (o && typeof o === "object") {
      if (o.$t) {
        const cols = unpackCols(o.c), n = cols.length ? cols[0].length : 0, out = new Array(n);
        for (let i = 0; i < n; i++) { const r = {}; o.$t.forEach((k, j) => { r[k] = cols[j][i]; }); out[i] = r; }
        return out;
      }
      if (o.$m) {
        const cols = unpackCols(o.c), out = {};
        unkey(o.$m).forEach((k, i) => { out[k] = cols.map(c => c[i]); });
        return out;
      }
      if (o.$k) {
        const out = {};
        unkey(o).forEach((k, i) => { out[k] = unpack(o.v[i]); });
        return out;
      }
      const r = {};
      for (const k in o) r[k] = unpack(o[k]);
      return r;
    }
    return o;
  }
  const P = unpack(JSON.parse(document.getElementById("payload").textContent));
  if (P.cpd) (P.crafts || []).forEach(r => { r.profit = Math.floor(r.value * 0.95 - r.cost); });
  (P.crafts || []).forEach(r => {
    const a = r.reagents, s = [];
    if (!Array.isArray(a)) return;
    for (let i = 0; i < a.length; i += 2) s.push(a[i] + "× " + P.rn[a[i + 1]]);
    r.reagents = s.join("; ");
  });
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
  /* bankroll-safe sizing, mirror of trap_filters.position_size + sizing_text (same IEEE ops, whole copper):
     a = [unit, depth, liq, cap, lot]; "All" = no bankroll cap; per-item cap = SZ_CAP_BP copper per gold of bankroll */
  const SZ_CAP_BP = __SZ_CAP_BP__;
  function sizeFor(a, bank){
    const u = a && a[0];
    if (!(u > 0)) return "";
    const b = bank === undefined ? budgetG : bank, lim = b > 0 ? b * SZ_CAP_BP : null, lot = a[4];
    let q;
    if (lot > 0) q = (lim === null || u * lot <= lim + 1e-6) ? lot : 0;
    else {
      const caps = [a[1], a[2], a[3]].filter(v => typeof v === "number" && isFinite(v));
      if (lim !== null) caps.push(Math.floor(lim / u));
      q = caps.length ? Math.max(0, Math.min.apply(null, caps)) : 1;
    }
    if (q <= 0) return "Skip · " + (lot > 0 ? "lot" : "1 unit") + " over the " + SZ_CAP_BP / 100 + "% per-item cap";
    const sp = q * u, s = Math.floor((sp + 50) / 100);
    return "Buy " + q.toLocaleString("en-US") + " · up to " + Math.floor(s / 100).toLocaleString("en-US") + "." + String(s % 100).padStart(2, "0") + "g" +
      (b > 0 ? " (" + Math.round(sp / (b * 10000) * 1000) / 10 + "% of bankroll)" : "");
  }
  function applySizing(){
    document.querySelectorAll(".sz[data-sz]").forEach(el => { el.textContent = sizeFor(el.dataset.sz.split(",").map(v => v === "" ? null : +v)); });
  }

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
  /* ---------------- Wave 6: personal data, this browser only (localStorage, versioned keys, corruption-safe) ---------------- */
  const LS = (function(){
    let ok = false;
    // a read probe: full storage still loads what is saved (only writes then fail, and say so)
    try { localStorage.getItem("fahd_my_watchlist_v1"); ok = typeof localStorage.setItem === "function"; } catch (e) { /* blocked or unavailable */ }
    return {
      ok: () => ok,
      read(key){
        if (!ok) return {state: "off"};
        let raw;
        try { raw = localStorage.getItem(key); } catch (e) { return {state: "off"}; }
        if (raw === null || raw === undefined) return {state: "empty"};
        try { return {state: "ok", data: JSON.parse(raw), raw: raw}; } catch (e) { return {state: "bad", raw: raw}; }
      },
      write(key, obj){
        if (!ok) return "Browser storage is unavailable here (private mode or blocked), so changes last only until you reload.";
        try { localStorage.setItem(key, JSON.stringify(obj)); return ""; }
        catch (e) { return "Could not save: browser storage is full or blocked. Changes last only until you reload."; }
      },
      keep(key, raw){ try { localStorage.setItem(key + "_unreadable_backup", raw); return true; } catch (e) { return false; } }
    };
  })();
  function loadUserData(key, norm, label){
    // norm(null) = empty default; norm(obj) = [state, dropped entries] or null when unreadable
    const r = LS.read(key);
    const empty = norm(null)[0];
    if (r.state === "off") return {data: empty, note: "Browser storage is unavailable here (private mode or blocked), so your " + label + " lasts only until you reload."};
    if (r.state === "empty") return {data: empty, note: ""};
    const got = r.state === "ok" ? norm(r.data) : null;
    if (got) return {data: got[0], note: got[1] ? got[1] + " unreadable " + label + " entr" + (got[1] === 1 ? "y was" : "ies were") + " skipped." : ""};
    const kept = LS.keep(key, r.raw);
    return {data: empty, note: "Your saved " + label + " could not be read (damaged or from another version)" + (kept ? "; the old text was kept under " + key + "_unreadable_backup" : "") + ". Starting empty."};
  }
  const COPPER_MAX = 1e11, PRICE_MAX = 1e9, QTY_MAX = 100000;
  function isCopper(v, max){ return Number.isSafeInteger(v) && v >= 0 && v <= (max || COPPER_MAX); }
  function cleanName(s){ return String(s === null || s === undefined ? "" : s).replace(/[\u0000-\u001f\u007f]+/g, " ").trim().slice(0, 100); }
  function parseCopper(s){
    // "12" / "12.5" / "12g 50s" / "50s" / "75c" / "1,234g 5s 3c" -> whole copper; null = blank, NaN = invalid
    s = String(s === null || s === undefined ? "" : s).trim().toLowerCase().replace(/,/g, "");
    if (!s) return null;
    let m = s.match(/^(\d{1,7})(?:\.(\d{1,4}))?\s*g?$/);
    if (m) return (+m[1]) * 10000 + (m[2] ? +(m[2] + "000").slice(0, 4) : 0);
    m = s.match(/^(?:(\d{1,7})\s*g)?\s*(?:(\d{1,5})\s*s)?\s*(?:(\d{1,7})\s*c)?$/);
    if (m && (m[1] || m[2] || m[3])) return (+(m[1] || 0)) * 10000 + (+(m[2] || 0)) * 100 + (+(m[3] || 0));
    return NaN;
  }
  function copperInput(c){
    // exact decimal gold, e.g. 125000 -> "12.5", 123456 -> "12.3456"
    if (!isCopper(c)) return "";
    const r = c % 10000;
    return String((c - r) / 10000) + (r ? "." + String(r).padStart(4, "0").replace(/0+$/, "") : "");
  }
  function today(){ const d = new Date(); return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"); }

  /* My Watchlist (personal; not the server-side Tracked Watchlist) */
  const WL_KEY = "fahd_my_watchlist_v1", WL_MAX = 200;
  function normWl(o){
    if (o === null) return [{v: 1, items: []}, 0];
    if (!o || typeof o !== "object" || o.v !== 1 || !Array.isArray(o.items)) return null;
    const seen = new Set(), items = [];
    let dropped = 0;
    o.items.forEach(x => {
      const id = x && typeof x === "object" ? String(x.id) : "";
      if (!/^\d{1,9}$/.test(id) || seen.has(id) || items.length >= WL_MAX) { dropped++; return; }
      seen.add(id);
      items.push({id: id, name: cleanName(x.name) || "Item #" + id, added: /^\d{4}-\d{2}-\d{2}$/.test(x.added) ? x.added : "",
                  max: isCopper(x.max, PRICE_MAX) && x.max > 0 ? x.max : null});
    });
    return [{v: 1, items: items}, dropped];
  }
  const wlLoaded = loadUserData(WL_KEY, normWl, "watchlist");
  let wl = wlLoaded.data, wlNote = wlLoaded.note;
  function wlGet(id){ id = String(id); return wl.items.find(x => x.id === id) || null; }
  function starBtn(id, name, wide){
    if (id === null || id === undefined || id === "") return "";
    const on = !!wlGet(id), nm = name || "item #" + id;
    return '<button type="button" class="wl-star' + (wide ? " wide btn small-btn" : "") + '" data-iid="' + esc(id) + '" data-name="' + esc(nm) + '" aria-pressed="' + on + '" aria-label="' + (on ? "Remove " : "Add ") + esc(nm) + (on ? " from" : " to") + ' My Watchlist" title="My Watchlist (saved in this browser)">' + starText(on, wide) + "</button>";
  }
  function starText(on, wide){ return wide ? (on ? "★ In My Watchlist" : "☆ Add to My Watchlist") : (on ? "★" : "☆"); }

  /* Flip P&L tracker: manual records, whole copper only */
  const FL_KEY = "fahd_flips_v1", FL_MAX = 5000, FL_START = 2500000, FL_GOAL = 9000000;
  function validDate(s){
    if (typeof s !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
    const d = new Date(s + "T00:00:00Z");
    return !isNaN(d.getTime()) && d.toISOString().slice(0, 10) === s;
  }
  function checkFlip(x, i){
    const p = "Entry " + (i + 1) + ": ";
    if (!x || typeof x !== "object") return [null, p + "not an object"];
    const item = cleanName(x.item);
    if (!item) return [null, p + "item name is required"];
    if (!Number.isSafeInteger(x.qty) || x.qty < 1 || x.qty > QTY_MAX) return [null, p + "quantity must be a whole number from 1 to " + QTY_MAX.toLocaleString("en-US")];
    if (!isCopper(x.buy, PRICE_MAX)) return [null, p + "buy price must be whole copper, 0 to 100,000g"];
    const sell = (x.sell === null || x.sell === undefined) ? null : x.sell;
    if (sell !== null && !isCopper(sell, PRICE_MAX)) return [null, p + "sell price must be whole copper, 0 to 100,000g"];
    if (x.status !== "open" && x.status !== "sold") return [null, p + 'status must be "open" or "sold"'];
    if (x.status === "sold" && sell === null) return [null, p + "a sold flip needs a sell price"];
    if (!validDate(x.date)) return [null, p + "date must be a real YYYY-MM-DD date"];
    return [{id: typeof x.id === "string" && /^[a-z0-9]{1,24}$/.test(x.id) ? x.id : "", item: item, qty: x.qty, buy: x.buy, sell: sell, date: x.date, status: x.status}, ""];
  }
  let flipSeq = 0;
  function newFlipId(taken){
    let id;
    do { id = "f" + Date.now().toString(36) + (flipSeq++).toString(36); } while (taken.has(id));
    return id;
  }
  function normFlipsStrict(o, strict){
    // -> {state, dropped} or {error}; strict (backup import) rejects the whole file on the first bad entry
    if (o === null) return {state: {v: 1, start: FL_START, goal: FL_GOAL, flips: []}, dropped: 0};
    if (!o || typeof o !== "object" || Array.isArray(o)) return {error: "not a flip tracker backup (expected a JSON object)"};
    if (o.app !== undefined && o.app !== "fahd-flip-tracker") return {error: "this file is not a flip tracker backup"};
    if (o.v !== 1 || !Array.isArray(o.flips)) return {error: 'unsupported backup version (expected "v": 1 with a "flips" list)'};
    if (!isCopper(o.start) || !isCopper(o.goal)) return {error: "starting bankroll and goal must be whole copper amounts"};
    if (o.flips.length > FL_MAX) return {error: "more than " + FL_MAX + " flips"};
    const flips = [], ids = new Set();
    let dropped = 0;
    for (let i = 0; i < o.flips.length; i++) {
      const res = checkFlip(o.flips[i], i), f = res[0];
      if (!f) { if (strict) return {error: res[1]}; dropped++; continue; }
      if (!f.id || ids.has(f.id)) f.id = newFlipId(ids);
      ids.add(f.id);
      flips.push(f);
    }
    return {state: {v: 1, start: o.start, goal: o.goal, flips: flips}, dropped: dropped};
  }
  function normFlips(o){ const r = normFlipsStrict(o, false); return r.error ? null : [r.state, r.dropped]; }
  function cut5(gross){ const t = gross * 5 + 50; return (t - t % 100) / 100; }  // 5% AH cut, rounded half-up to the copper
  function flipCalc(f){
    const cost = f.qty * f.buy;
    if (f.sell === null) return {cost: cost, gross: null, cut: null, net: null, profit: null};
    const gross = f.qty * f.sell, cut = cut5(gross), net = gross - cut;
    return {cost: cost, gross: gross, cut: cut, net: net, profit: net - cost};
  }
  function flipStats(st){
    let realized = 0, soldCost = 0, openCost = 0, wins = 0, sold = 0, open = 0;
    st.flips.forEach(f => {
      const c = flipCalc(f);
      if (f.status === "sold") { sold++; realized += c.profit; soldCost += c.cost; if (c.profit > 0) wins++; }
      else { open++; openCost += c.cost; }
    });
    const bankroll = st.start + realized;
    return {realized: realized, soldCost: soldCost, openCost: openCost, wins: wins, sold: sold, open: open,
            bankroll: bankroll, cash: bankroll - openCost, toGoal: st.goal - bankroll,
            roiPct: soldCost > 0 ? realized * 100 / soldCost : null, winPct: sold ? wins * 100 / sold : null,
            progressPct: st.goal > st.start ? (bankroll - st.start) * 100 / (st.goal - st.start) : null};
  }
  const flLoaded = loadUserData(FL_KEY, normFlips, "flip log");
  let fl = flLoaded.data, flNote = flLoaded.note;

  /* Auctionator shopping list (format verified against Auctionator's Source/Shopping/ImportExport.lua + Source/Search/Advanced.lua):
     one list per line "List name^search^search"; a search splits on ";" as query;category;minIlvl;maxIlvl;minLvl;maxLvl;
     minCraftedLvl;maxCraftedLvl;minPrice;maxPrice;quality;tier;expansion;quantity, prices in gold (x 10000 on import),
     a query in double quotes is an exact name search. */
  const AUC_LIST = "Forever AH Dashboard", AUC_BAD = /[\^;"\r\n]/;
  function aucGold(c){
    // exact decimal gold whose (double) x 10000 is >= c, so a listing at exactly the max still matches ("max >= price")
    let s = copperInput(c);
    if (Number(s) * 10000 < c) s += (s.indexOf(".") < 0 ? "." : "") + "0001";
    return s;
  }
  function aucTerm(name, maxC){
    let q = cleanName(name), exact = true;
    if (AUC_BAD.test(q)) {  // a separator in the name would break the list: search its longest safe part instead
      exact = false;
      q = q.split(/[\^;"\r\n]+/).map(x => x.trim()).reduce((a, b) => b.length > a.length ? b : a, "");
    }
    if (!q) return null;
    const query = exact ? '"' + q + '"' : q;
    if (!(isCopper(maxC, PRICE_MAX) && maxC > 0)) return {t: query, exact: exact, priced: false};
    return {t: [query, "", "", "", "", "", "", "", "", aucGold(maxC), "", "#", "", ""].join(";"), exact: exact, priced: true};
  }
  function aucList(entries){
    const terms = [], seen = new Set(), partial = [];
    let priced = 0;
    entries.forEach(e => {
      const t = aucTerm(e.name, e.max);
      if (!t || seen.has(t.t)) return;
      seen.add(t.t); terms.push(t.t);
      if (t.priced) priced++;
      if (!t.exact) partial.push(cleanName(e.name));
    });
    return {text: terms.length ? AUC_LIST + "^" + terms.join("^") : "", n: terms.length, priced: priced, partial: partial};
  }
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
    /* values nulled by build_dashboard.derive_quant: same formulas, same order */
    const qd = P.qd || [], tg = r.targets, ok = v => typeof v === "number" && isFinite(v), nil = v => v === null || v === undefined;
    if (qd.includes("targets.net") && nil(tg.net) && ok(tg.sell) && ok(tg.buy)) tg.net = Math.round(tg.sell * 0.95) - tg.buy;
    if (qd.includes("targets.buy_cap") && nil(tg.buy_cap) && ok(tg.sell)) tg.buy_cap = Math.floor(tg.sell * 0.95 / 1.1);
    if (qd.includes("targets.roi_pct") && nil(tg.roi_pct) && ok(tg.net) && ok(tg.buy) && tg.buy) tg.roi_pct = Math.round(tg.net / tg.buy * 100 * 10) / 10;
    if (qd.includes("targets.buy_now") && nil(tg.buy_now) && ok(r.cur) && ok(tg.buy_cap)) tg.buy_now = r.cur <= tg.buy_cap;
    if (qd.includes("bb.hi") && nil(r.bb.hi) && Number.isInteger(r.bb.mid) && Number.isInteger(r.bb.lo)) r.bb.hi = 2 * r.bb.mid - r.bb.lo;
    const lq = r.liq, it = r.intraday;
    if (qd.includes("liq.wall_pct") && nil(lq.wall_pct) && ok(lq.q5) && ok(lq.qty) && lq.qty) lq.wall_pct = Math.round(lq.q5 / lq.qty * 100 * 10) / 10;
    if (qd.includes("intraday.late_vs_prime_pct") && nil(it.late_vs_prime_pct) && ok(it.late.avg) && ok(it.prime.avg) && it.prime.avg) it.late_vs_prime_pct = Math.round((it.late.avg / it.prime.avg - 1) * 100 * 10) / 10;
    if (qd.includes("conf_parts") && nil(r.conf_parts) && ok(r.obs) && ok(r.span_d) && Array.isArray(r.agree)) {
      const pr = (w, x) => Math.round(w * Math.min(1, Math.max(0, x)) * 10) / 10, a = r.agree;
      r.conf_parts = [pr(15, r.obs / 28), pr(10, r.span_d / 14), pr(20, (r.liq.score || 0) / 100), pr(15, ok(r.vol.pct) ? 1 - r.vol.pct / 30 : 0), pr(25, a[1] ? a[0] / a[1] : 0), P.trp[r.strategy || "Other"] || 0];
    }
    if (qd.includes("conf_band") && nil(r.conf_band) && ok(r.conf)) r.conf_band = r.conf >= 70 ? "high" : r.conf >= 45 ? "medium" : "low";
    const ref = r.med14 !== null && r.med14 !== undefined ? r.med14 : r.med7;
    if (qd.includes("pct_vs_med") && nil(r.pct_vs_med) && ok(r.cur) && ok(ref) && ref) r.pct_vs_med = Math.round((r.cur / ref - 1) * 100 * 10) / 10;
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
  function evidenceChips(r){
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
    return c.join("");
  }
  function evidenceHTML(r, strat){
    return '<details class="ev"><summary>' + evidenceChips(r) + ((P.wr && P.wr[strat]) || "") + '</summary><dl class="ev-grid">' + evidenceRows(r).join("") + "</dl></details>";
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
    const tp = (r.trap || {}).penalty;
    d.push(evRow("Confidence", "<b>" + EVN(r.conf) + "</b>/100 = " + Object.keys(P.cw).map((k, i) => CPL[k] + " " + (+(cp[i] || 0).toFixed(1)) + "/" + P.cw[k]).join(" · ") + (tp > 0 ? " − Trap Shield " + tp : "")));
    d.push(evRow("Data", EVN(r.days) + " days observed · " + EVN(r.runs) + " per-run snapshots · " + EVN(r.obs) + " obs in 14d"));
    return d;
  }
  document.addEventListener("toggle", e => {
    const det = e.target;
    if (!det.matches || !det.matches("details.ev[data-ev-iid]") || !det.open || det.dataset.filled) return;
    const r = quantRec(det.dataset.evIid);
    let dl = det.querySelector("dl");
    if (!dl) { det.insertAdjacentHTML("beforeend", '<dl class="ev-grid"></dl>'); dl = det.querySelector("dl"); }
    dl.innerHTML = r ? evidenceRows(r).join("") : '<div><dd class="ev-na">insufficient data (no quant record)</dd></div>';
    det.dataset.filled = "1";
  }, true);
  /* server-rendered cards/rows ship only the win-rate chip: prepend the factual chips from the quant payload */
  document.querySelectorAll("details.ev[data-ev-iid]").forEach(det => {
    const r = quantRec(det.dataset.evIid), sm = det.querySelector("summary");
    if (r && sm) sm.insertAdjacentHTML("afterbegin", evidenceChips(r));
  });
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
  function drBtn(id, name, starName){
    return (id === null || id === undefined) ? "" : '<button type="button" class="dr-open" data-iid="' + esc(id) + '" aria-haspopup="dialog" aria-controls="drawer" aria-label="Item details: ' + esc(name) + '" title="Price history &amp; full math">⤢</button>' + starBtn(id, starName || name);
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
      "<tr" + drAttrs(r.item_id, r.recipe) + "><td><b>" + esc(r.recipe) + "</b>" + (r.qty > 1 ? ' <span class="muted small">×' + r.qty + "</span>" : "") + drBtn(r.item_id, r.recipe, r.out) +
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
      "<tr><td><b>" + esc(r.name) + "</b>" + (r.tv ? " " + trapBadge(r.tv, r.tr) : "") + (r.time_left ? '<div class="reag">' + esc(r.time_left.replace("_", " ").toLowerCase()) + " time left</div>" : "") + (r.sz ? '<div class="reag">' + esc(sizeFor(r.sz)) + "</div>" : "") + "</td>" +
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
    applySizing();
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
  function chartSVG(s, r, width, extraRefs){
    const all = s.med.concat(s.min, s.run, s.fd);
    const n = all.length;
    if (n < 2) return '<p class="ev-na">Price history: insufficient data (n=' + n + " observations)</p>";
    const tg = (r && r.targets) || {}, bb = (r && r.bb) || {};
    const refs = [];
    if (num(tg.buy) !== null) refs.push({v: tg.buy, l: "buy ≤ " + gold(tg.buy)});
    if (num(tg.sell) !== null) refs.push({v: tg.sell, l: "sell " + gold(tg.sell)});
    (extraRefs || []).forEach(x => { if (num(x.v) !== null) refs.push(x); });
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
    const kbd = "Price history chart, " + n + " observations from " + fmtD(t0) + " to " + fmtD(t1) + ". Left and Right arrow keys step through them; the data table below lists every value.";
    return {html: '<div class="dr-chart" tabindex="0" role="group" aria-label="' + esc(kbd) + '"><svg viewBox="0 0 ' + W + " " + H + '" aria-hidden="true">' + g + '</svg><div class="dr-tip" hidden></div><p class="sr" aria-live="polite"></p></div><div class="dr-legend">' + legend + "</div>", pts: pts, x: x, W: W};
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
  function trapBadge(v, why){
    return v === "ok" ? '<span class="badge good">✓ Trap-checked</span>' : '<span class="badge ' + (v === "block" ? "critical" : "warning") + '" title="' + esc(why || "") + '">' + (v === "block" ? "✕ Trap" : "⚠ Trap warning") + "</span>";
  }
  function auditReason(id){
    const td = document.querySelector('#trap-shield tr[data-iid="' + id + '"] td:last-child');
    return td ? td.textContent : "blocked";
  }
  function trapHTML(id){
    const t = (P.ts || {})[String(id)], z = (P.sz || {})[String(id)];
    const sz = z ? '<p class="muted small">Size: ' + esc(sizeFor(z)) + "</p>" : "";
    if (!t) return sz ? '<h3 class="dr-h">Position size</h3>' + sz : "";
    if (t[1] === null || t[1] === undefined) t[1] = t[0] === "block" ? auditReason(id) : "";
    const x = [];
    if (num(t[3]) !== null) x.push("wall " + t[3].toLocaleString("en-US") + "u / " + t[4] + "g below target");
    if (num(t[5]) !== null) x.push(Math.round(t[5]).toLocaleString("en-US") + " sold/d");
    if (num(t[2]) !== null) x.push("net after cut + deposits " + (t[2] > 0 ? "+" : "") + t[2].toFixed(2) + "g");
    return '<h3 class="dr-h">Trap Shield</h3><p>' + trapBadge(t[0], t[1]) + " " + esc(t[1] || "no trap found") + (x.length ? '<br><span class="muted small">' + esc(x.join(" · ")) + "</span>" : "") + "</p>" + sz;
  }
  /* Trap Shield audit: reason chips filter the rows by data-flags (All = the top 25 by paper profit) */
  document.querySelectorAll(".trap-chips").forEach(bar => bar.addEventListener("click", e => {
    const b = e.target.closest("button[data-tf]"), tb = bar.parentNode.querySelector("tbody");
    if (!b || !tb) return;
    const f = b.dataset.tf, more = document.getElementById("trap-more");
    bar.querySelectorAll("button").forEach(x => { x.classList.toggle("active", x === b); x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
    Array.from(tb.rows).forEach(tr => { tr.hidden = f ? !tr.dataset.flags.split(" ").includes(f) : tr.classList.contains("tx"); });
    if (more) more.hidden = !!f;
  }));
  /* the item row a click opens in the drawer, or null: controls, summaries and evidence <details> inside a row keep
     their own behaviour; rows of the Trap Shield audit list (inside details.trap-audit) open like any table row */
  function drawerRow(t){
    if (!t || !t.closest || t.closest("a,button,input,select,textarea,label,summary,dialog,.drawer")) return null;
    const dt = t.closest("details");
    if (dt && !dt.classList.contains("trap-audit")) return null;
    const row = t.closest("[data-iid]");
    return row && row.dataset.iid ? row : null;
  }
  const drawer = document.getElementById("drawer"), scrim = document.getElementById("drawer-scrim");
  let drawerReturn = null;
  let drawerSeq = 0;
  function openDrawer(id, name){
    if (!drawer || id === null || id === undefined || id === "") return;
    const seq = ++drawerSeq;
    if (P.lt) loadLong().then(() => { if (seq === drawerSeq && !drawer.hidden && P.h) renderDrawer(id, name); }, () => {});
    if (P.hm === undefined && P.hmsrc) loadHeat().then(() => { if (seq === drawerSeq && !drawer.hidden) fillHeat(id, ""); }, () => { if (seq === drawerSeq && !drawer.hidden) fillHeat(id, "failed"); });
    if (!P.h) {
      renderDrawer(id, name, "loading");
      loadHist().then(() => { if (seq === drawerSeq && !drawer.hidden) renderDrawer(id, name); })
        .catch(() => { if (seq === drawerSeq && !drawer.hidden) renderDrawer(id, name, "failed"); });
    } else renderDrawer(id, name);
  }
  let drawerCur = null, drawerW = 0;
  function fillHeat(id, state){
    const box = document.getElementById("dr-heat");
    if (!box) return;
    if (!state && drawerCur && drawerCur.hs === "loading") state = "loading";  // our-scan fallback needs the history file
    box.innerHTML = heatHTML(id, drawerSeries(id), state);
    wireHeat(box);
  }
  function renderDrawer(id, name, histState){
    const r = quantRec(id), s = drawerSeries(id), mine = wlGet(id), LG = window.__fahdLong, lg = !histState && LG && LG.has(id);  // lg: full history (hist_chart.js)
    drawerCur = {id: id, name: name, hs: histState};
    document.getElementById("dr-title").textContent = name || (P.names && P.names[id]) || ("Item #" + id);
    document.getElementById("dr-sub").textContent = "#" + id + (r ? " · strategy " + (r.strategy || "Other") + " · " + EVN(r.days) + " days · " + EVN(r.runs) + " scans" : " · no quant record yet");
    const ch = histState === "loading" ? '<p class="muted">Loading observed price history…</p>'
      : histState === "failed" ? '<p class="ev-na">Price history could not be loaded (' + esc(P.hsrc.split("?")[0]) + " — offline?). The math below is from the embedded quant data.</p>"
      : (lg ? LG.chart.bind(LG, id) : chartSVG)(s, r, drawer.clientWidth ? drawer.clientWidth - 40 : (window.innerWidth < 760 ? window.innerWidth - 30 : 700), mine && mine.max ? [{v: mine.max, l: "max " + gold(mine.max)}] : []);
    const chartHTML = typeof ch === "string" ? ch : ch.html;
    const nObs = s.med.length + s.min.length + s.run.length + s.fd.length;
    const rowStar = document.querySelector('.wl-star[data-iid="' + String(id).replace(/\D/g, "") + '"]:not(.wide)');
    const title = (mine && mine.name) || (rowStar && rowStar.dataset.name) || document.getElementById("dr-title").textContent;
    document.getElementById("dr-body").innerHTML =
      '<div class="dr-tools">' + starBtn(id, title, true) + '<button type="button" class="btn small-btn" id="dr-logflip">✎ Log this flip</button>' +
      '<button type="button" class="btn small-btn" id="dr-ask">✦ Ask about this item</button>' +
      (mine && mine.max ? '<span class="small muted">your max buy ' + gold(mine.max) + "</span>" : "") + "</div>" +
      '<h3 class="dr-h">Price history (observed)</h3>' + chartHTML +
      (nObs || lg ? '<details class="table-view"><summary>View data table</summary><div class="tbl-wrap">' + (lg ? ch.table : dataTableHTML(s)) + "</div></details>" : "") +
      '<h3 class="dr-h">Intraday CT heatmap (weekday × hour)</h3><div id="dr-heat"></div>' +
      trapHTML(id) +
      '<h3 class="dr-h">Full math</h3>' +
      (r ? '<dl class="ev-grid dr-grid">' + drawerRows(r).join("") + "</dl>" : '<p class="ev-none">Quant: insufficient data (no quant record for this item yet)</p>');
    if (typeof ch !== "string" && ch.pts.length) {
      const wrap = drawer.querySelector(".dr-chart"), svg = wrap.querySelector("svg"), tip = wrap.querySelector(".dr-tip"), cross = svg.querySelector(".dr-cross"), live = wrap.querySelector(".sr");
      let cur = -1;
      const showAt = (i, announce) => {
        const best = ch.pts[i], box = svg.getBoundingClientRect();
        cur = i;
        cross.setAttribute("x1", best.px); cross.setAttribute("x2", best.px); cross.setAttribute("visibility", "visible");
        tip.innerHTML = lg ? ch.tip(best.t) : tipFor(s, best.t); tip.hidden = false;
        const left = best.px / ch.W * box.width;
        tip.style.left = Math.min(Math.max(0, left + 10), Math.max(0, box.width - 170)) + "px";
        if (announce && live) live.textContent = Array.from(tip.children).map(el => el.textContent).join(", ");
      };
      const move = ev => {
        const box = svg.getBoundingClientRect(), px = (ev.clientX - box.left) / box.width * ch.W;
        let bi = 0;
        ch.pts.forEach((p, i) => { if (Math.abs(p.px - px) < Math.abs(ch.pts[bi].px - px)) bi = i; });
        showAt(bi, false);
      };
      const hide = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); };
      svg.addEventListener("pointermove", move);
      svg.addEventListener("pointerdown", move);
      svg.addEventListener("pointerleave", hide);
      wrap.addEventListener("keydown", ev => {
        const k = ev.key, last = ch.pts.length - 1;
        const i = k === "ArrowRight" ? Math.min(last, cur + 1) : k === "ArrowLeft" ? Math.max(0, cur < 0 ? last : cur - 1) : k === "Home" ? 0 : k === "End" ? last : -2;
        if (i === -2) return;
        ev.preventDefault();
        showAt(i, true);
      });
      wrap.addEventListener("blur", hide);
    }
    fillHeat(id, P.hm === undefined && P.hmsrc ? "loading" : "");
    const lf = document.getElementById("dr-logflip");
    if (lf) lf.addEventListener("click", () => logFlipFromDrawer(id, title));
    const ak = document.getElementById("dr-ask");
    if (ak) ak.addEventListener("click", () => { closeDrawer(); askAI({q: "Is " + cleanName(title) + " a trap? Should I flip it?", item: {id: id, name: cleanName(title)}}); });
    drawerW = drawer.clientWidth;
    if (drawer.hidden) {
      drawerReturn = document.activeElement;
      drawer.hidden = false; scrim.hidden = false;
      document.body.classList.add("drawer-open");
      drawer.scrollTop = 0;
      document.getElementById("dr-close").focus();
    }
  }
  window.addEventListener("resize", debounce(() => {
    // phone rotation / foldable open-close: redraw the drawer chart at its new width
    if (!drawer || drawer.hidden || !drawerCur || Math.abs(drawer.clientWidth - drawerW) < 24) return;
    const top = drawer.scrollTop, hadFocus = drawer.contains(document.activeElement);
    renderDrawer(drawerCur.id, drawerCur.name, drawerCur.hs);
    drawer.scrollTop = top;
    if (hadFocus) document.getElementById("dr-close").focus();
  }, 200));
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
        openDrawer(btn.dataset.iid, host ? host.dataset.name : (btn.getAttribute("aria-label") || "").replace(/^Item details: /, ""));
        return;
      }
      if (window.getSelection && String(window.getSelection()).length) return;  // selecting text, not opening
      const row = drawerRow(e.target);
      if (row) openDrawer(row.dataset.iid, row.dataset.name || (row.cells && row.cells[1] ? row.cells[1].textContent : ""));
    });
  }
  /* ---------------- Wave 6: intraday CT heatmap (weekday x hour) for the drawer ---------------- */
  const WD = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  let ctFmt = null;
  function ctWdHour(t){
    if (!ctFmt) ctFmt = new Intl.DateTimeFormat("en-US", {timeZone: "America/Chicago", weekday: "short", hour: "numeric", hourCycle: "h23"});
    let wd = -1, hr = -1;
    ctFmt.formatToParts(new Date(t)).forEach(p => { if (p.type === "weekday") wd = WD.indexOf(p.value); if (p.type === "hour") hr = (+p.value) % 24; });
    return [wd, hr];
  }
  function ctStamp(t, withTime){
    const o = {month: "short", day: "numeric", timeZone: "America/Chicago"};
    if (withTime) { o.hour = "numeric"; o.minute = "2-digit"; }
    return new Date(t).toLocaleString("en-US", o);
  }
  const okArr = (a, n) => Array.isArray(a) && a.length === n && a.every(v => Number.isSafeInteger(v) && v >= 0);
  function gridFromHm(e){
    // data/hourly_heatmap.json entry (fetch_ah_data.hourly_heatmap); anything malformed counts as no data
    if (!e || !okArr(e.a, 168) || !okArr(e.n, 168) || !okArr(e.ha, 24) || !okArr(e.hn, 24) || !(num(e.med) > 0)) return null;
    const t0 = Date.parse(e.t0), t1 = Date.parse(e.t1), f = Date.parse(e.f);
    return {src: "fah", med: e.med, cells: e.a.map((a, i) => ({a: a, n: e.n[i]})), hours: e.ha.map((a, i) => ({a: a, n: e.hn[i]})),
            pts: num(e.pts), t0: isNaN(t0) ? null : t0, t1: isNaN(t1) ? null : t1, f: isNaN(f) ? null : f, minN: 6};
  }
  function gridFromRuns(runs){
    // fallback: our own per-run Battle.net scans (min buyout) bucketed by CT weekday/hour
    if (!runs || runs.length < 2) return null;
    const sums = new Array(168).fill(0), ns = new Array(168).fill(0), hs = new Array(24).fill(0), hn = new Array(24).fill(0);
    let used = 0;
    runs.forEach(p => {
      const k = ctWdHour(p.t);
      if (k[0] < 0 || k[1] < 0 || !(p.v > 0)) return;
      sums[k[0] * 24 + k[1]] += p.v; ns[k[0] * 24 + k[1]]++; hs[k[1]] += p.v; hn[k[1]]++; used++;
    });
    if (used < 2) return null;
    const vs = runs.map(p => p.v).filter(v => v > 0).sort((a, b) => a - b), mid = vs.length >> 1;
    const med = vs.length % 2 ? vs[mid] : Math.round((vs[mid - 1] + vs[mid]) / 2);
    const ts = runs.map(p => p.t);
    return {src: "runs", med: med, cells: sums.map((s, i) => ({a: ns[i] ? Math.round(s / ns[i]) : 0, n: ns[i]})), hours: hs.map((s, i) => ({a: hn[i] ? Math.round(s / hn[i]) : 0, n: hn[i]})),
            pts: used, t0: Math.min.apply(null, ts), t1: Math.max.apply(null, ts), f: null, minN: 2};
  }
  const HM_NEU = [56, 56, 53], HM_LO = [57, 135, 229], HM_HI = [230, 103, 103];  // diverging: cheaper (blue) | median (gray) | pricier (red)
  function relLum(c){ return c.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }).reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0); }
  function heatStyle(rel, cap){
    const t = Math.min(1, Math.abs(rel) / cap), pole = rel < 0 ? HM_LO : HM_HI;
    const c = HM_NEU.map((v, i) => Math.round(v + (pole[i] - v) * t)), L = relLum(c);
    // text: whichever of the page ink / page black contrasts more with the cell
    return "background:rgb(" + c.join(",") + ");color:" + ((0.86 + 0.05) / (L + 0.05) >= (L + 0.05) / (0.004 + 0.05) ? "#f0efec" : "#0d0d0d");
  }
  const hourLbl = h => (h % 12 || 12) + (h < 12 ? "a" : "p"), hourLong = h => (h % 12 || 12) + (h < 12 ? " AM" : " PM");
  function heatTable(g){
    const rel = c => c.n && g.med ? (c.a - g.med) * 100 / g.med : null;
    let maxAbs = 0;
    g.cells.concat(g.hours).forEach(c => { const r = rel(c); if (r !== null) maxAbs = Math.max(maxAbs, Math.abs(r)); });
    const cap = Math.min(25, Math.max(5, Math.ceil(maxAbs))), unit = g.src === "fah" ? "hourly sample" : "scan";
    const cell = (c, day, h, first, cls) => {
      const r = rel(c), where = day + " " + hourLong(h) + " CT";
      cls = cls || "";
      if (r === null) return '<td class="hm-na ' + cls + '" tabindex="' + (first ? 0 : -1) + '" data-d="' + esc(where + ": no data (n=0)") + '"><span aria-hidden="true">·</span><span class="sr">' + esc(where) + ": no data</span></td>";
      const d = where + ": avg " + gold(c.a) + ", " + Math.abs(r).toFixed(1) + "% " + (r < 0 ? "below" : "above") + " the median, n=" + c.n + " " + unit + (c.n === 1 ? "" : "s");
      return '<td class="' + cls + '" tabindex="' + (first ? 0 : -1) + '" style="' + heatStyle(r, cap) + '" data-d="' + esc(d) + '"><span aria-hidden="true">' + (Math.round(r) > 0 ? "+" : Math.round(r) < 0 ? "−" : "") + Math.abs(Math.round(r)) + '</span><span class="sr">' + esc(d) + "</span></td>";
    };
    let rows = "";
    for (let h = 0; h < 24; h++) {
      rows += '<tr><th scope="row"><span aria-hidden="true">' + hourLbl(h) + '</span><span class="sr">' + hourLong(h) + "</span></th>";
      for (let w = 0; w < 7; w++) rows += cell(g.cells[w * 24 + h], WD[w], h, h === 0 && w === 0);
      rows += cell(g.hours[h], "All days", h, false, "hm-all") + "</tr>";
    }
    const ok = g.hours.map((c, h) => ({h: h, r: rel(c), n: c.n})).filter(x => x.r !== null && x.n >= g.minN);
    let best = "";
    if (ok.length >= 2) {
      const lo = ok.reduce((a, b) => b.r < a.r ? b : a), hi = ok.reduce((a, b) => b.r > a.r ? b : a);
      best = '<p class="small">Cheapest CT hour (all days, n≥' + g.minN + "): <b>" + hourLong(lo.h) + "</b> " + pct(lo.r) + " (n=" + lo.n + ") · priciest: <b>" + hourLong(hi.h) + "</b> " + pct(hi.r) + " (n=" + hi.n + ")</p>";
    } else best = '<p class="small ev-na">Cheapest/priciest hour: insufficient data (no hour with n≥' + g.minN + ")</p>";
    const ns = g.cells.map(c => c.n).filter(n => n > 0), filled = ns.length;
    const win = (g.t0 !== null ? esc(ctStamp(g.t0)) + " – " + esc(ctStamp(g.t1)) + " CT" : "window unknown") + " · " + EVN(g.pts) + " " + unit + "s" +
      (g.f !== null ? " · fetched " + esc(ctStamp(g.f, true)) + " CT" : "") + " · " + filled + "/168 cells with data" + (filled ? ", n per cell " + Math.min.apply(null, ns) + "–" + Math.max.apply(null, ns) : "");
    const srcTxt = g.src === "fah" ? "Forever AH 14-day hourly p10 price (else min), mean per CT weekday/hour" : "Our per-run Battle.net scans (min buyout), mean per CT weekday/hour — we scan only a few times a day, so most cells are empty";
    return '<p class="small muted">' + esc(srcTxt) + ". " + win + ". Cell = % vs the " + (g.src === "fah" ? "14-day median" : "median of these scans") + " " + gold(g.med) + ".</p>" +
      '<div class="hm-legend small" aria-hidden="true"><span>−' + cap + '% cheaper</span><i class="hm-ramp"></i><span>+' + cap + '% pricier</span><span class="hm-na hm-key">·</span><span>no data</span></div>' +
      '<div class="tbl-wrap hm-wrap"><table class="hm" role="grid" aria-label="Intraday CT price heatmap: rows are CT hours, columns are weekdays plus all days. Arrow keys move between cells."><thead><tr><th scope="col"><span class="sr">CT hour</span><span aria-hidden="true">CT</span></th>' +
      WD.map(d => '<th scope="col">' + d + "</th>").join("") + '<th scope="col" class="hm-all">All</th></tr></thead><tbody>' + rows + "</tbody></table></div>" +
      '<p class="hm-read small" aria-hidden="true">Hover, tap or focus a cell for its average, % vs median and sample count.</p>' + best;
  }
  let hmPromise = null;
  function loadHeat(){
    if (P.hm !== undefined) return Promise.resolve(P.hm);
    if (!P.hmsrc) { P.hm = null; return Promise.resolve(null); }
    if (!hmPromise) hmPromise = fetch(P.hmsrc, {cache: "force-cache"})
      .then(r => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(j => { P.hm = (j && j.version === 1 && j.items && typeof j.items === "object") ? j : null; return P.hm; })
      .catch(e => { hmPromise = null; throw e; });
    return hmPromise;
  }
  function heatHTML(id, s, state){
    const e = P.hm && P.hm.items ? P.hm.items[String(id)] : null;
    let g = null;
    try { g = gridFromHm(e) || (state === "loading" ? null : gridFromRuns(s.run)); } catch (err) { g = null; }
    if (g) return (g.src === "runs" ? '<p class="small ev-na">' + (state === "failed" ? "The Forever AH hourly heatmap file could not be loaded"
      : !P.hmsrc ? "No Forever AH hourly aggregates are stored yet (the next data run writes them)" : "No Forever AH hourly aggregate for this item in this snapshot") + "; showing our own scans instead.</p>" : "") + heatTable(g);
    if (state === "loading") return '<p class="muted">Loading hourly heatmap…</p>';
    const why = state === "failed" ? "the hourly heatmap file could not be loaded (offline?)"
      : !P.hmsrc ? "no Forever AH hourly aggregates are stored yet (the next data run writes data/hourly_heatmap.json)"
      : "this item has no Forever AH 14-day hourly history in this snapshot (hourly histories are fetched for screened candidates, raid consumables and tracked items, and kept while their 24h cache lasts)";
    return '<p class="ev-na">Intraday heatmap: no data — ' + esc(why) + ", and fewer than 2 of our own scans (n=" + (s.run || []).length + ").</p>";
  }
  function wireHeat(root){
    const tbl = root.querySelector("table.hm"), out = root.querySelector(".hm-read");
    if (!tbl) return;
    const show = td => { if (td && td.dataset.d && out) out.textContent = td.dataset.d; };
    tbl.addEventListener("pointerover", e => show(e.target.closest("td")));
    tbl.addEventListener("focusin", e => show(e.target.closest("td")));
    tbl.addEventListener("click", e => { const td = e.target.closest("td"); if (td) td.focus(); });
    tbl.addEventListener("keydown", e => {
      const td = e.target.closest("td");
      if (!td) return;
      const tr = td.parentElement, ci = td.cellIndex, ri = tr.rowIndex, rows = tbl.rows;
      let r = ri, c = ci;
      if (e.key === "ArrowRight") c++; else if (e.key === "ArrowLeft") c--; else if (e.key === "ArrowDown") r++; else if (e.key === "ArrowUp") r--;
      else if (e.key === "Home") c = 1; else if (e.key === "End") c = 8; else return;
      e.preventDefault();
      r = Math.max(1, Math.min(rows.length - 1, r)); c = Math.max(1, Math.min(8, c));
      const nx = rows[r].cells[c];
      if (nx) { td.tabIndex = -1; nx.tabIndex = 0; nx.focus(); show(nx); }
    });
  }
  /* ---------------- Wave 6 UI: My Watchlist, Auctionator export, flip tracker ---------------- */
  function showNote(id, text){ const n = document.getElementById(id); if (n) { n.textContent = text || ""; n.hidden = !text; } }
  function saveWl(){ const err = LS.write(WL_KEY, wl); if (err || !LS.ok()) showNote("mywl-note", err || wlNote); return err; }
  function saveFl(){ const err = LS.write(FL_KEY, fl); if (err || !LS.ok()) showNote("flip-note", err || flNote); return err; }
  function syncStars(id){
    // id: one item; null: every star on the page (single pass)
    const sel = id === null ? ".wl-star" : '.wl-star[data-iid="' + String(id).replace(/\D/g, "") + '"]';
    document.querySelectorAll(sel).forEach(b => {
      const on = !!wlGet(b.dataset.iid), wide = b.classList.contains("wide"), nm = b.dataset.name || "item";
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.setAttribute("aria-label", (on ? "Remove " : "Add ") + nm + (on ? " from" : " to") + " My Watchlist");
      b.textContent = starText(on, wide);
    });
  }
  function wlToggle(id, name){
    id = String(id);
    if (!/^\d{1,9}$/.test(id)) return false;
    const i = wl.items.findIndex(x => x.id === id);
    if (i >= 0) wl.items.splice(i, 1);
    else {
      if (wl.items.length >= WL_MAX) { showNote("mywl-note", "My Watchlist holds at most " + WL_MAX + " items; remove one first."); return false; }
      wl.items.push({id: id, name: cleanName(name) || "Item #" + id, added: today(), max: null});
    }
    saveWl(); syncStars(id); renderWl();
    return i < 0;
  }
  let mktIdx = null;
  function mktFacts(id){
    if (!mktIdx) {
      mktIdx = {};
      const put = (k, o) => { if (k !== null && k !== undefined) mktIdx[String(k)] = Object.assign(mktIdx[String(k)] || {}, o); };
      (P.opp || []).forEach(r => put(r.id, {p10: r.price, mv: r.mv}));
      (P.full_ah || []).forEach(r => put(r.item_id, {minb: r.min_buyout}));
      (P.crafts || []).forEach(r => put(r.item_id, {}));
    }
    const r = quantRec(id), m = mktIdx[String(id)] || null;
    return {inScan: !!(r || m), r: r, m: m || {}};
  }
  let wlShown = false;
  function renderWl(){
    const body = document.getElementById("mywl-body");
    if (!body || !wlShown) return;
    const exp = document.getElementById("mywl-export");
    if (exp) exp.disabled = !wl.items.length;
    if (!wl.items.length) { body.innerHTML = '<p class="empty">Your watchlist is empty. Tap ☆ on any item row, card or in the item drawer to add it; it is saved in this browser only.</p>'; return; }
    const act = document.activeElement, focusKey = act && act.dataset && act.dataset.iid && act.closest && act.closest("#mywl-body") ? act.className.split(" ")[0] + "|" + act.dataset.iid : "";
    let missing = 0;
    const rows = wl.items.map(it => {
      const f = mktFacts(it.id), r = f.r || {}, tg = r.targets || {}, m = f.m;
      if (!f.inScan) missing++;
      const nowV = num(r.cur) !== null ? r.cur : num(m.minb) !== null ? m.minb : num(m.p10);
      const nowSrc = num(r.cur) !== null || num(m.minb) !== null ? "min buyout" : num(m.p10) !== null ? "p10" : "";
      const useMed14 = num(r.med14) !== null, med = useMed14 ? r.med14 : num(r.med7) !== null ? r.med7 : num(m.mv);
      const medSrc = useMed14 ? "14d median (n=" + EVN(r.n14) + ")" : num(r.med7) !== null ? "7d median (n=" + EVN(r.n7) + ")" : num(m.mv) !== null ? "market value" : "";
      const hasT = num(tg.sell) !== null && num(tg.buy) !== null && num(tg.net) !== null;
      let mine = "";
      if (it.max !== null) {
        mine = hasT ? '<div class="reag">net at your max <b class="' + tone(tg.net + tg.buy - it.max) + '">' + gold(tg.net + tg.buy - it.max, true) + "</b>/u</div>" : '<div class="reag">no sell target to compare</div>';
        if (nowV !== null && nowV !== undefined) mine += nowV <= it.max ? '<div class="reag pos">✓ now at or below your max</div>' : '<div class="reag">now ' + gold(nowV - it.max) + " above your max</div>";
      }
      const badge = f.inScan ? "" : ' <span class="badge neutral" title="Not in this snapshot\'s dashboard data (quant records, market radar, full-AH signals). It stays on your list; values return when it reappears.">○ Not in this scan</span>';
      return "<tr" + drAttrs(it.id, it.name) + '><td data-label="Item"><div class="on-val"><b>' + esc(it.name) + "</b>" + badge + drBtn(it.id, it.name) +
        (it.added ? '<div class="reag">added ' + esc(it.added) + "</div>" : "") + "</div></td>" +
        '<td data-label="Now" class="num"><div class="on-val">' + (nowSrc ? gold(nowV) + '<div class="reag">' + nowSrc + "</div>" : "—") + "</div></td>" +
        '<td data-label="Median" class="num"><div class="on-val">' + (medSrc ? gold(med) + '<div class="reag">' + medSrc + "</div>" : "—") + "</div></td>" +
        '<td data-label="Buy → sell target" class="num"><div class="on-val">' + (hasT ? gold(tg.buy) + " → " + gold(tg.sell) : '<span class="ev-na">' + (f.r ? "insufficient data (n=" + EVN(r.n7 || 0) + " days in 7d)" : "—") + "</span>") + "</div></td>" +
        '<td data-label="Net / unit after 5% cut" class="num ' + (hasT ? tone(tg.net) : "") + '"><div class="on-val">' + (hasT ? "<b>" + gold(tg.net, true) + '</b><div class="reag">ROI ' + pct(tg.roi_pct) + "</div>" : "—") + "</div></td>" +
        '<td data-label="Your max buy"><div class="on-val"><input type="text" class="wl-max" inputmode="decimal" autocomplete="off" data-iid="' + esc(it.id) + '" value="' + esc(copperInput(it.max)) + '" placeholder="e.g. 12.5" aria-label="Your max buy price for ' + esc(it.name) + ' in gold per unit">' + mine + "</div></td>" +
        '<td data-label=""><button type="button" class="btn small-btn wl-rm" data-iid="' + esc(it.id) + '" aria-label="Remove ' + esc(it.name) + ' from My Watchlist">Remove</button></td></tr>';
    }).join("");
    body.innerHTML = '<div class="tbl-wrap"><table class="data on-table mywl-table"><thead><tr><th>Item</th><th class="num">Now</th><th class="num">Median</th><th class="num">Buy → sell target</th><th class="num">Net / unit (5% cut)</th><th>Your max buy (g)</th><th><span class="sr">Remove</span></th></tr></thead><tbody>' + rows + "</tbody></table></div>" +
      '<p class="small muted">' + wl.items.length + " item" + (wl.items.length === 1 ? "" : "s") + (missing ? " · " + missing + " not in this scan" : "") + " · max buy accepts 12.5, 12g 50s or 75s; net at your max = sell × 0.95 − your max.</p>";
    if (focusKey) {
      const parts = focusKey.split("|"), el = body.querySelector("." + parts[0] + '[data-iid="' + parts[1] + '"]');
      if (el) el.focus();
    }
  }
  function exportWl(){
    const useT = !!(document.getElementById("mywl-tgt") || {}).checked;
    const ex = aucList(wl.items.map(it => {
      let mx = it.max;
      if (mx === null && useT) { const r = quantRec(it.id), b = r && r.targets ? num(r.targets.buy) : null; if (b) mx = b; }
      return {name: it.name, max: mx};
    }));
    const box = document.getElementById("mywl-export-box"), ta = document.getElementById("mywl-export-text"), msg = document.getElementById("mywl-export-msg");
    if (!ta || !msg) return ex;
    ta.value = ex.text; box.hidden = !ex.text;
    const info = ex.n + " search" + (ex.n === 1 ? "" : "es") + " · " + ex.priced + " with a max price" + (ex.partial.length ? " · partial-name search (name contains ^ ; or \"): " + ex.partial.join(", ") : "");
    if (!ex.text) { msg.textContent = "Nothing to export."; return ex; }
    const fallback = () => {
      ta.focus(); ta.select();
      let ok = false;
      try { ok = document.execCommand && document.execCommand("copy"); } catch (e) { ok = false; }
      msg.textContent = (ok ? "Copied ✓ " : "Selected: press Ctrl+C / ⌘C (or long-press → Copy). ") + info;
    };
    if (typeof navigator !== "undefined" && navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(ex.text).then(() => { msg.textContent = "Copied ✓ " + info + ". In game: Auctionator → Shopping → Import → paste."; }, fallback);
    else fallback();
    return ex;
  }
  if (document.getElementById("mywl-body")) {
    whenVisible("my-watchlist", () => { wlShown = true; showNote("mywl-note", wlNote); renderWl(); });
    const wlBody = document.getElementById("mywl-body");
    wlBody.addEventListener("change", e => {
      const inp = e.target.closest ? e.target.closest(".wl-max") : null;
      if (!inp) return;
      const it = wlGet(inp.dataset.iid), c = parseCopper(inp.value);
      if (!it) return;
      if (c !== null && !(isCopper(c, PRICE_MAX))) { inp.setAttribute("aria-invalid", "true"); showNote("mywl-note", "Max buy: use gold like 12.5 or 12g 50s (up to 100,000g)."); return; }
      inp.removeAttribute("aria-invalid");
      it.max = c && c > 0 ? c : null;
      saveWl(); renderWl();
    });
    wlBody.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.classList && e.target.classList.contains("wl-max")) e.target.blur(); });
    wlBody.addEventListener("click", e => {
      const b = e.target.closest ? e.target.closest(".wl-rm") : null;
      if (b) { const it = wlGet(b.dataset.iid); if (it) wlToggle(it.id, it.name); }
    });
    const exb = document.getElementById("mywl-export");
    if (exb) exb.addEventListener("click", exportWl);
  }
  document.addEventListener("click", e => {
    const b = e.target.closest ? e.target.closest(".wl-star") : null;
    if (!b) return;
    e.preventDefault();
    wlToggle(b.dataset.iid, b.dataset.name);
  });
  // stars next to every server-rendered ⤢ button (JS-rendered rows get theirs from drBtn)
  document.querySelectorAll(".dr-open").forEach(b => {
    if (b.nextElementSibling && b.nextElementSibling.classList.contains("wl-star")) return;
    const host = b.closest("[data-iid]:not(.dr-open)"), nm = host ? host.dataset.name : (b.getAttribute("aria-label") || "").replace(/^Item details: /, "");
    if (!b.hasAttribute("aria-label")) {  // server-rendered buttons ship bare (see _drawer_btn)
      b.setAttribute("aria-haspopup", "dialog"); b.setAttribute("aria-controls", "drawer");
      b.setAttribute("aria-label", "Item details: " + (nm || "#" + b.dataset.iid)); b.title = "Price history & full math";
    }
    b.insertAdjacentHTML("afterend", starBtn(b.dataset.iid, nm));
  });

  /* flip tracker */
  let flShown = false, flEdit = "", flUndo = null, delTimers = {};
  const FL_FIELDS = '<form id="fl-form" class="fl-form" novalidate>' +
    '<div><label for="fl-item">Item</label><input id="fl-item" maxlength="100" autocomplete="off" required></div>' +
    '<div><label for="fl-qty">Qty</label><input id="fl-qty" inputmode="numeric" value="1" autocomplete="off"></div>' +
    '<div><label for="fl-buy">Buy each (g)</label><input id="fl-buy" inputmode="decimal" placeholder="12.5 or 12g 50s" autocomplete="off"></div>' +
    '<div><label for="fl-sell">Sell each (g) <span class="muted">optional</span></label><input id="fl-sell" inputmode="decimal" placeholder="blank while open" autocomplete="off"></div>' +
    '<div><label for="fl-date">Date</label><input id="fl-date" type="date"></div>' +
    '<div><label for="fl-status">Status</label><select id="fl-status"><option value="open">Open (holding)</option><option value="sold">Sold</option></select></div>' +
    '<div class="fl-act"><button type="submit" class="btn primary" id="fl-save">Add flip</button><button type="button" class="btn" id="fl-cancel" hidden>Cancel edit</button></div>' +
    '<p class="fl-err" id="fl-err" role="alert"></p></form>';
  function flipShell(){
    return '<div id="fl-stats"></div>' + FL_FIELDS + '<div id="fl-table"></div>' +
      '<details class="fl-more"><summary>Bankroll, goal &amp; backup</summary><div class="fl-form">' +
      '<div><label for="fl-start">Starting bankroll (g)</label><input id="fl-start" inputmode="decimal" autocomplete="off"></div>' +
      '<div><label for="fl-goal">Goal (g)</label><input id="fl-goal" inputmode="decimal" autocomplete="off"></div>' +
      '<div class="fl-act"><button type="button" class="btn" id="fl-set">Save bankroll &amp; goal</button></div></div>' +
      '<div class="toolbar"><button type="button" class="btn" id="fl-export">⇩ Export backup (JSON)</button>' +
      '<label class="btn fl-file">⇧ Import backup…<input type="file" id="fl-import" accept="application/json,.json" class="sr"></label>' +
      '<button type="button" class="btn" id="fl-undo" hidden>Undo import</button><span class="small muted" id="fl-io" role="status" aria-live="polite"></span></div>' +
      '<p class="small muted">The backup is a plain JSON file saved to your device; importing replaces this browser\'s flip log after checking every entry.</p></details>' +
      '<p class="small muted">These are your own manual records. The dashboard never buys, posts or bids; it only does the math on what you enter.</p>';
  }
  function statTile(lbl, val, cls, sub){ return '<div class="sc-stat"><span class="sc-lbl">' + lbl + '</span><b class="sc-val sc-val-sm ' + (cls || "") + '">' + val + "</b>" + (sub ? '<span class="reag">' + sub + "</span>" : "") + "</div>"; }
  function renderFlips(){
    if (!flShown) return;
    Object.keys(delTimers).forEach(k => clearTimeout(delTimers[k]));
    delTimers = {};  // fresh Delete buttons always need their own confirm click
    const st = flipStats(fl), statsEl = document.getElementById("fl-stats"), tbl = document.getElementById("fl-table");
    if (!statsEl || !tbl) return;
    const prog = st.progressPct, bar = prog === null ? 0 : Math.max(0, Math.min(100, prog));
    statsEl.innerHTML = '<div class="sc-grid fl-grid">' +
      statTile("Bankroll", gold(st.bankroll), "", "start " + gold(fl.start) + " + realized") +
      statTile("Cash on hand", gold(st.cash), st.cash < 0 ? "neg" : "", "bankroll − open positions") +
      statTile("Tied up (open)", gold(st.openCost), "", st.open + " open position" + (st.open === 1 ? "" : "s")) +
      statTile("Realized profit", gold(st.realized, true), tone(st.realized), "after the 5% AH cut") +
      statTile("ROI (sold)", st.roiPct === null ? "—" : pct(st.roiPct), tone(st.roiPct), "on " + gold(st.soldCost) + " cost") +
      statTile("Win rate", st.winPct === null ? "—" : st.winPct.toFixed(0) + "%", "", st.wins + "/" + st.sold + " sold flips (n=" + st.sold + ")") +
      statTile("To goal", st.toGoal > 0 ? gold(st.toGoal) : "Reached ✓", st.toGoal > 0 ? "" : "pos", "goal " + gold(fl.goal)) + "</div>" +
      '<div class="fl-prog"><div class="fl-prog-lbl small"><span>' + gold(fl.start) + " → " + gold(fl.goal) + '</span><b>' + (prog === null ? "goal must be above the starting bankroll" : prog.toFixed(1) + "%") + "</b></div>" +
      '<div class="scan-progress" role="progressbar" aria-label="Progress from starting bankroll to goal" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + bar.toFixed(1) + '"><div style="width:' + bar.toFixed(1) + '%"></div></div></div>';
    const list = fl.flips.map((f, i) => ({f: f, i: i})).sort((a, b) => a.f.date < b.f.date ? 1 : a.f.date > b.f.date ? -1 : b.i - a.i);
    tbl.innerHTML = list.length ? '<div class="tbl-wrap"><table class="data on-table fl-table"><thead><tr><th>Date</th><th>Item</th><th class="num">Qty</th><th class="num">Buy each</th><th class="num">Sell each</th><th class="num">Cost</th><th class="num">Net after cut</th><th class="num">Profit</th><th>Status</th><th><span class="sr">Actions</span></th></tr></thead><tbody>' +
      list.map(x => {
        const f = x.f, c = flipCalc(f), sold = f.status === "sold";
        return '<tr><td data-label="Date">' + esc(f.date) + '</td><td data-label="Item"><b>' + esc(f.item) + "</b></td>" +
          '<td data-label="Qty" class="num">' + f.qty.toLocaleString("en-US") + '</td><td data-label="Buy each" class="num">' + gold(f.buy) + "</td>" +
          '<td data-label="Sell each" class="num">' + (f.sell === null ? "—" : gold(f.sell)) + '</td><td data-label="Cost" class="num">' + gold(c.cost) + "</td>" +
          '<td data-label="Net after cut" class="num"><div class="on-val">' + (c.net === null ? "—" : gold(c.net) + '<div class="reag">cut ' + gold(c.cut) + "</div>") + "</div></td>" +
          '<td data-label="Profit" class="num ' + (c.profit === null ? "" : tone(c.profit)) + '"><div class="on-val">' + (c.profit === null ? "—" : "<b>" + gold(c.profit, true) + "</b>" + (sold ? "" : '<div class="reag">planned, not counted</div>')) + "</div></td>" +
          '<td data-label="Status"><span class="badge ' + (sold ? "good" : "info") + '">' + (sold ? "● Sold" : "◷ Open") + "</span></td>" +
          '<td data-label=""><span class="fl-btns"><button type="button" class="btn small-btn fl-ed" data-fid="' + esc(f.id) + '" aria-label="Edit ' + esc(f.item) + " flip of " + esc(f.date) + '">Edit</button>' +
          '<button type="button" class="btn small-btn danger fl-del" data-fid="' + esc(f.id) + '" aria-label="Delete ' + esc(f.item) + " flip of " + esc(f.date) + '">Delete</button></span></td></tr>';
      }).join("") + "</tbody></table></div>"
      : '<p class="empty">No flips logged yet. Add one above, or use “Log this flip” in an item drawer.</p>';
  }
  function flipForm(f){
    const v = (id, x) => { const el = document.getElementById(id); if (el) el.value = x; };
    v("fl-item", f.item || ""); v("fl-qty", String(f.qty || 1)); v("fl-buy", copperInput(f.buy)); v("fl-sell", f.sell === null || f.sell === undefined ? "" : copperInput(f.sell));
    v("fl-date", f.date || today()); v("fl-status", f.status || "open");
    flEdit = f.id || "";
    const save = document.getElementById("fl-save"), cancel = document.getElementById("fl-cancel");
    if (save) save.textContent = flEdit ? "Save changes" : "Add flip";
    if (cancel) cancel.hidden = !flEdit;
    const err = document.getElementById("fl-err"); if (err) err.textContent = "";
  }
  function readFlipForm(){
    const val = id => { const el = document.getElementById(id); return el ? el.value : ""; };
    const qtyS = val("fl-qty").trim(), buy = parseCopper(val("fl-buy")), sell = parseCopper(val("fl-sell"));
    if (buy === null || Number.isNaN(buy)) return [null, "Buy each: enter gold like 12.5 or 12g 50s."];
    if (Number.isNaN(sell)) return [null, "Sell each: enter gold like 14 or 14g 20s, or leave it blank."];
    const res = checkFlip({item: val("fl-item"), qty: /^\d{1,6}$/.test(qtyS) ? +qtyS : NaN, buy: buy, sell: sell, date: val("fl-date"), status: val("fl-status")}, 0);
    return res[0] ? res : [null, res[1].replace(/^Entry 1: /, "")];
  }
  function ensureFlips(){
    const body = document.getElementById("flip-body");
    if (!body || flShown) return !!body;
    flShown = true;
    body.innerHTML = flipShell();
    showNote("flip-note", flNote);
    flipForm({});
    const st = document.getElementById("fl-start"), gl = document.getElementById("fl-goal");
    if (st) st.value = copperInput(fl.start);
    if (gl) gl.value = copperInput(fl.goal);
    document.getElementById("fl-form").addEventListener("submit", e => {
      e.preventDefault();
      const res = readFlipForm(), err = document.getElementById("fl-err");
      if (!res[0]) { err.textContent = res[1]; return; }
      const f = res[0], i = flEdit ? fl.flips.findIndex(x => x.id === flEdit) : -1;
      if (i < 0 && fl.flips.length >= FL_MAX) { err.textContent = "The log holds at most " + FL_MAX + " flips; export and delete old ones first."; return; }
      if (i >= 0) { f.id = flEdit; fl.flips[i] = f; } else { f.id = newFlipId(new Set(fl.flips.map(x => x.id))); fl.flips.push(f); }
      saveFl(); flipForm({date: f.date}); renderFlips();
      document.getElementById("fl-io").textContent = (i >= 0 ? "Saved changes to " : "Logged ") + f.item + ".";
      document.getElementById("fl-item").focus();
    });
    document.getElementById("fl-cancel").addEventListener("click", () => flipForm({}));
    document.getElementById("fl-table").addEventListener("click", e => {
      const ed = e.target.closest(".fl-ed"), del = e.target.closest(".fl-del");
      if (ed) { const f = fl.flips.find(x => x.id === ed.dataset.fid); if (f) { flipForm(f); document.getElementById("fl-item").focus(); } return; }
      if (!del) return;
      const id = del.dataset.fid;
      if (!delTimers[id]) {  // two-step delete: no blocking confirm() dialog
        del.textContent = "Confirm delete";
        delTimers[id] = setTimeout(() => { delete delTimers[id]; if (document.contains(del)) del.textContent = "Delete"; }, 5000);
        return;
      }
      clearTimeout(delTimers[id]); delete delTimers[id];
      const i = fl.flips.findIndex(x => x.id === id);
      if (i >= 0) { const gone = fl.flips.splice(i, 1)[0]; saveFl(); if (flEdit === id) flipForm({}); renderFlips(); document.getElementById("fl-io").textContent = "Deleted " + gone.item + " (" + gone.date + ")."; }
    });
    document.getElementById("fl-set").addEventListener("click", () => {
      const s = parseCopper(st.value), g = parseCopper(gl.value), io = document.getElementById("fl-io");
      if (!isCopper(s) || !isCopper(g) || s === null || g === null) { io.textContent = "Bankroll and goal: enter gold like 250 or 900."; return; }
      fl.start = s; fl.goal = g; saveFl(); renderFlips();
      io.textContent = "Saved: " + gold(s) + " → " + gold(g) + (g > s ? "." : " (the goal should be above the starting bankroll).");
    });
    document.getElementById("fl-export").addEventListener("click", () => {
      const data = JSON.stringify({app: "fahd-flip-tracker", v: 1, exported_at: new Date().toISOString(), start: fl.start, goal: fl.goal, flips: fl.flips}, null, 1);
      try {
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([data], {type: "application/json"}));
        a.download = "fahd-flips-" + today() + ".json";
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 4000);
        document.getElementById("fl-io").textContent = "Backup saved (" + fl.flips.length + " flips).";
      } catch (e) { document.getElementById("fl-io").textContent = "Could not create the download in this browser."; }
    });
    document.getElementById("fl-import").addEventListener("change", e => {
      const file = e.target.files && e.target.files[0], io = document.getElementById("fl-io");
      e.target.value = "";
      if (!file) return;
      if (file.size > 2000000) { io.textContent = "Import rejected: file is larger than 2 MB."; return; }
      const rd = new FileReader();
      rd.onerror = () => { io.textContent = "Import failed: the file could not be read."; };
      rd.onload = () => {
        const res = importFlips(String(rd.result || ""));
        io.textContent = res.error ? "Import rejected, nothing changed: " + res.error + "." : "Imported " + res.n + " flips (replaced " + res.replaced + ").";
        document.getElementById("fl-undo").hidden = !!res.error || !flUndo;
      };
      rd.readAsText(file);
    });
    document.getElementById("fl-undo").addEventListener("click", e => {
      if (!flUndo) return;
      fl = flUndo; flUndo = null; saveFl(); renderFlips();
      st.value = copperInput(fl.start); gl.value = copperInput(fl.goal);
      e.target.hidden = true;
      document.getElementById("fl-io").textContent = "Import undone.";
    });
    renderFlips();
    return true;
  }
  function importFlips(text){
    let o;
    try { o = JSON.parse(text); } catch (e) { return {error: "not valid JSON"}; }
    const res = normFlipsStrict(o, true);
    if (res.error) return res;
    flUndo = fl;
    const replaced = fl.flips.length;
    fl = res.state; saveFl(); renderFlips();
    const st = document.getElementById("fl-start"), gl = document.getElementById("fl-goal");
    if (st) st.value = copperInput(fl.start);
    if (gl) gl.value = copperInput(fl.goal);
    return {n: fl.flips.length, replaced: replaced};
  }
  function logFlipFromDrawer(id, name){
    if (!ensureFlips()) return;
    const r = quantRec(id), b = r && r.targets ? num(r.targets.buy) : null;
    closeDrawer();
    flipForm({item: cleanName(name), qty: 1, buy: b === null ? undefined : b, date: today(), status: "open"});
    const sec = document.getElementById("flip-tracker");
    if (sec && sec.scrollIntoView) sec.scrollIntoView({block: "start"});
    const io = document.getElementById("fl-io");
    if (io) io.textContent = b === null ? "Prefilled " + cleanName(name) + " (no buy target in this snapshot: enter what you paid)." : "Prefilled " + cleanName(name) + " at the buy target " + gold(b) + "; change it to what you actually paid.";
    const q = document.getElementById("fl-qty");
    if (q) { q.focus(); if (q.select) q.select(); }
  }
  if (document.getElementById("flip-body")) whenVisible("flip-tracker", ensureFlips);
  window.addEventListener("storage", e => {  // another tab changed our data: reload it
    if (e.key === WL_KEY) { const r = loadUserData(WL_KEY, normWl, "watchlist"); wl = r.data; renderWl(); syncStars(null); }
    if (e.key === FL_KEY) { const r = loadUserData(FL_KEY, normFlips, "flip log"); fl = r.data; renderFlips(); }
  });
  /* Ask AI: ask_ai.js (Gemini chat with your own key, kept in this browser) is fetched on first use */
  const aiBtn = document.getElementById("ask-ai-btn");
  let aiLoad = null, ltLoad = null;
  const lazyJs = src => new Promise((ok, no) => { const s = document.createElement("script"); s.src = src; s.onload = ok; s.onerror = no; document.head.appendChild(s); });
  function loadLong(){
    // full Forever AH history + trend stats (hist_chart.js, data/fah_history.json.gz, data/fah_trends.json): first drawer / Ask AI use
    if (!P.lt) return Promise.reject(new Error("no long history"));
    if (!ltLoad) ltLoad = lazyJs(P.lt.js).then(() => window.__fahdLong.load(P.lt)).catch(e => { ltLoad = null; throw e; });
    return ltLoad;
  }
  function askAI(o){
    if (!aiBtn) return;
    if (!aiLoad) aiLoad = lazyJs(aiBtn.dataset.src);
    aiLoad.then(() => window.__askAI.open(o), () => { aiLoad = null; aiBtn.textContent = "✦ Ask AI (load failed, retry)"; });
  }
  if (aiBtn) aiBtn.addEventListener("click", () => askAI());
  window.__fahd = {P: P, unpack: unpack, bank: () => budgetG, cur: () => drawerCur, loadHist: loadHist, loadLong: loadLong, rd: renderDrawer, askAI: askAI, cmpVals: cmpVals, cellKey: cellKey, overBudget: c => overBudget(c), setBudget: setBudget,
                   debounce: debounce, openDrawer: openDrawer, closeDrawer: closeDrawer, drawerRow: drawerRow, drawerSeries: drawerSeries, quantRec: quantRec, sizeFor: sizeFor,
                   w6: {parseCopper: parseCopper, copperInput: copperInput, aucGold: aucGold, aucTerm: aucTerm, aucList: aucList, cut5: cut5,
                        flipCalc: flipCalc, flipStats: flipStats, normFlipsStrict: normFlipsStrict, normWl: normWl, importFlips: importFlips,
                        wl: () => wl, fl: () => fl, wlNote: () => wlNote, flNote: () => flNote, wlToggle: wlToggle, storageOk: LS.ok,
                        gridFromHm: gridFromHm, gridFromRuns: gridFromRuns, heatTable: heatTable, heatStyle: heatStyle, ctWdHour: ctWdHour, starBtn: starBtn, exportWl: exportWl}};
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


_TRAILING_LINE_COMMENT = re.compile(r"\s{2,}// [^\"'`]*$")


_JS_WORD = re.compile(r"[A-Za-z0-9_$\\]")
_JS_REGEX_PREV = frozenset("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_KW = ("return", "typeof", "case", "do", "else", "in", "of", "void", "throw", "delete", "new", "instanceof")
_JS_FUNC_HEAD = re.compile(r"function\s+[A-Za-z_$][\w$]*\s*\([^()\"'`/]*\)")


def squeeze_js_lines(lines: list[str]) -> list[str]:
    """Whitespace-only JS squeeze (newlines kept, so ASI is unchanged): drops /* */ comments (also multi-line)
    and every space/tab except between two identifier characters or between +/- signs ("a - -b"). String and
    regex literals are copied verbatim (a "/" after an operator, "(", "," ... or a keyword starts a regex), and so
    are named function headers ("function evidenceHTML(r, strat)": greppable signatures, ~50 bytes)."""
    out_lines, in_comment = [], False
    for line in lines:
        out: list[str] = []
        i, n = 0, len(line)
        if in_comment:
            end = line.find("*/")
            if end < 0:
                continue
            i, in_comment = end + 2, False
        while i < n:
            c = line[i]
            if c == "f" and (i == 0 or not _JS_WORD.match(line[i - 1])):
                m = _JS_FUNC_HEAD.match(line, i)
                if m:
                    out.append(m.group(0))
                    i = m.end()
                    continue
            if c in "\"'`":
                j = i + 1
                while j < n and line[j] != c:
                    j += 2 if line[j] == "\\" else 1
                out.append(line[i:j + 1])
                i = j + 1
                continue
            if c == "/" and line.startswith("/*", i):
                end = line.find("*/", i + 2)
                if end < 0:
                    in_comment = True
                    break
                i = end + 2
                continue
            if c == "/" and line.startswith("//", i):
                break
            if c == "/":
                prev = "".join(out).rstrip()
                if not prev or prev[-1] in _JS_REGEX_PREV or any(
                        prev.endswith(k) and (len(prev) == len(k) or not _JS_WORD.match(prev[-len(k) - 1])) for k in _JS_REGEX_KW):
                    j, cls = i + 1, False
                    while j < n:
                        ch = line[j]
                        if ch == "\\":
                            j += 2
                            continue
                        if ch == "[":
                            cls = True
                        elif ch == "]":
                            cls = False
                        elif ch == "/" and not cls:
                            break
                        j += 1
                    j += 1
                    while j < n and line[j].isalpha():
                        j += 1
                    out.append(line[i:j])
                    i = j
                    continue
            if c in " \t":
                j = i
                while j < n and line[j] in " \t":
                    j += 1
                a = next((ch for ch in reversed(out[-1]) if ch not in " \t"), "") if out else ""
                b = line[j] if j < n else ""
                if a and b and ((_JS_WORD.match(a) and _JS_WORD.match(b)) or (a in "+-" and b in "+-")):
                    out.append(" ")
                i = j
                continue
            out.append(c)
            i += 1
        t = "".join(out).strip()
        if t:
            out_lines.append(t)
    return out_lines


def minify_js(src: str, squeeze: bool = True) -> str:
    """Strip indentation, blank lines, whole-line /* ... */ and // comments, and quote-free trailing
    "  // ..." comments; then (squeeze=True) the whitespace-only squeeze_js_lines. Newlines are kept, so
    automatic semicolon insertion behaves exactly as in the source (the page JS has no template literals)."""
    out = []
    for line in src.splitlines():
        t = line.strip()
        if not t or (t.startswith("/*") and t.endswith("*/")) or t.startswith("// "):
            continue
        out.append(_TRAILING_LINE_COMMENT.sub("", t))
    return "\n".join(squeeze_js_lines(out) if squeeze else out)


JS_MIN = minify_js(JS.replace("__CHART_JS__", CHART_JS).replace("__SZ_CAP_BP__", str(int(round(trap_filters.PER_ITEM_BUDGET_PCT * 10000)))))
SCAN_JS_MIN = minify_js(SCAN_JS)
CSS_MIN = minify_js(CSS, squeeze=False)  # line rules only: CSS calc() needs the spaces around + / -


def build_html(d: dict, a: dict, sc: dict, history: dict | None = None, bt: dict | None = None) -> str:
    return build_page(d, a, sc, history, bt)[0]


def build_page(d: dict, a: dict, sc: dict, history: dict | None = None, bt: dict | None = None,
               long_srcs: dict | None = None) -> tuple[str, dict]:
    """(index.html text, drawer history dict for data/drawer_history.json)."""
    main_html = f"""{render_hero(d, a)}
{render_highlights(d)}
{render_kpis(d, sc, a)}
{render_overnight(d, a)}
{render_trap_shield(d, a)}
{render_my_watchlist()}
{render_flip_tracker()}
{render_actions(a, d)}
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
{render_patterns_flips(a, d)}
{render_movers()}"""
    drawer_ids = set(re.findall(r'data-(?:ev-)?iid="(\d+)"', main_html))
    payload_obj = build_payload(d, history, drawer_ids)
    drawer_hist = payload_obj.pop("h")
    drawer_hist["fd"] = payload_obj.pop("fd")
    payload_obj["hsrc"] = f"data/{DRAWER_HISTORY_NAME}?v={re.sub(r'[^0-9A-Za-z]', '', build_marker(d))}"
    payload_obj["hn"] = len(drawer_hist["items"])
    if long_srcs:
        payload_obj["lt"] = long_srcs
    hm = load(HEATMAP_PATH, None) if HEATMAP_PATH.exists() else None
    if isinstance(hm, dict) and isinstance(hm.get("items"), dict) and hm["items"]:
        payload_obj["hmsrc"] = f"data/{HEATMAP_PATH.name}?v={re.sub(r'[^0-9A-Za-z]', '', build_marker(d))}"
    payload = embed_json(pack(payload_obj))
    # The payload sits right after </main> (the scripts stay in scan -> page order at the end): its item names and
    # numbers then fall within gzip's 32 KB window of the server-rendered tables they repeat.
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
<script id="payload" type="application/json">{payload}</script>
{render_footer()}
</div>
{render_scan_settings()}
{render_drawer()}
{render_ask_ai()}
<script>{SCAN_JS_MIN}</script>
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
    trends: dict = {}
    try:
        # Trend stats from the full Forever AH daily history (none until scripts/backfill_fah_history.py ran)
        trends = fah_trends.compute_trends(fah_history.load(FAH_HISTORY_PATH))
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN Forever AH history unavailable ({e})", file=sys.stderr)
    try:
        d["quant"] = quant_engine.refresh_track_record(quant_engine.ensure_quant(d, history=history or None, sc=sc), sc)
        # Raid-consumable highlight items missing from an older stored quant block: same offline engine
        quant_engine.add_missing_records(d["quant"], d, [i for i, _n, _r in quant_engine.RAID_CONSUMABLES], history)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN quant evidence unavailable ({e})", file=sys.stderr)
    try:
        # Fetch-step Trap Shield, or computed in memory for older snapshots (never written back); the stored
        # Gemini brief is post-filtered the same way so a hard-blocked item can never render as a pick.
        trap_filters.ensure_trap_shield(d, history=history)
        if trends:
            try:
                # long Forever AH history: structural-downtrend blocks / warnings, long-run quant signals, order
                print(f"[build] long-run trends ({len(trends)} items): {fah_trends.apply(d, trends)}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                print(f"[build] WARN long-run trend pass failed ({e})", file=sys.stderr)
        trap_filters.filter_analysis(a, d)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN trap shield unavailable ({e})", file=sys.stderr)
    try:
        # Pure flips only (scripts/pure_flip.py): cooldown crafts and picks without enough data leave the overnight
        # list and the brief; the overnight allocation is re-fitted. Idempotent, in memory only.
        pure_flip.finalize(d)
        pure_flip.apply(a, d)
        if isinstance(d.get("trap_shield"), dict):
            # re-derived after the gate: gated overnight picks and cooldown crafts are not concentration exposure
            d["trap_shield"]["concentration"] = trap_filters.concentration(d)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN pure-flip filter unavailable ({e})", file=sys.stderr)
    bt = None
    try:
        # Deterministic replay of the recorded history + scorecard (< 1s); data/backtest.json only changes with its inputs
        bt = backtest.run(history, sc)
        backtest.write(bt, BACKTEST_PATH)
    except Exception as e:  # noqa: BLE001
        print(f"[build] WARN backtest unavailable ({e})", file=sys.stderr)
    trends_text = fah_trends.trends_file(trends) if trends else None
    if trends_text:
        FAH_TRENDS_PATH.write_text(trends_text, encoding="utf-8")
    else:
        FAH_TRENDS_PATH.unlink(missing_ok=True)  # never leave stats that no longer match a history file
    page, drawer_hist = build_page(d, a, sc, history, bt, long_history_srcs(trends_text))
    OUT_PATH.write_text(page, encoding="utf-8")
    (BUILD_MARKER_PATH.parent / DRAWER_HISTORY_NAME).write_text(json.dumps(drawer_hist, separators=(",", ":")) + "\n", encoding="utf-8")
    marker = {"generated_at_utc": build_marker(d), "generated_at_ct": d.get("generated_at_ct")}
    BUILD_MARKER_PATH.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    print(f"[build] wrote index.html ({OUT_PATH.stat().st_size // 1024} KB)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
