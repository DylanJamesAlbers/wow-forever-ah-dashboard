#!/usr/bin/env python3
"""Two-pass deep-analysis WoW: Forever AH strategist via Gemini + Scorecard.

Pipeline:
  0. Grade prior open calls in data/scorecard.json against data/latest.json.
  1. Pass 1 (Market Screener): feeds expanded market scan, 14-30d cycle_metrics,
     multi-profession crafting/shuffle spreads, and scorecard track record to
     nominate 10-15 high-potential plays.
  2. Pass 2 (Adversarial Risk Auditor & Capital Allocator): stress-tests every
     Pass 1 candidate against thin supply, fake buyout walls, falling knives,
     5% AH cut + deposits, and daily sell-through. Rejects traps into
     `rejected_traps` and outputs high-conviction `top_actions`, `capital_plan`
     (250g / 500g / 1,000g+), and `cycle_timing_playbook`.
  3. Record new top recommendations into data/scorecard.json.

Backends, tried in order:
  1. Gemini REST API (env GEMINI_API_KEY). Live model discovery from
     /v1beta/models, filtering out non-text models, ranked strongest-first
     (Gemini 4 priority list -> Gemini Pro/Flash 3.x -> rest). Up to 10
     candidates tried (+ flash fallback at tail if absent); 2 short retries
     (5s, 15s) on 5xx/timeouts, prompt failover on 403 / quota-exhausted 429.
  2. `agy` CLI ("Gemini Helium (Medium)")
  3. `gemini` CLI

Pure Python 3.12 standard library. Never prints, logs, or commits any API key.
Output: data/gemini_analysis.json (and updates data/scorecard.json).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import scorecard  # noqa: E402

LATEST_PATH = ROOT / "data" / "latest.json"
OUT_PATH = ROOT / "data" / "gemini_analysis.json"
SCORECARD_PATH = ROOT / "data" / "scorecard.json"
CT = ZoneInfo("America/Chicago")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
LIST_TIMEOUT = 30
GENERATE_TIMEOUT = 150
LIST_MAX_PAGES = 5
MAX_API_CANDIDATES = 10
TRANSIENT_STATUS = {500, 502, 503, 504}
TRANSIENT_RETRY_DELAYS = (5, 15)  # 2 retries before falling over to next model

# Exact priority order requested for v2 (strongest advanced models first).
PRIORITY_MODELS = [
    "gemini-4-argon",
    "gemini-4-helium",
    "gemini-helium",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-pro-latest",
    "gemini-3.1-pro-preview",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
]
STATIC_MODELS = list(PRIORITY_MODELS) + [
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
]

# Filter out non-text models from /v1beta/models discovery.
EXCLUDED_MODEL_TERMS = (
    "nano-banana",
    "image",
    "imagen",
    "tts",
    "audio",
    "live",
    "veo",
    "lyria",
    "embedding",
    "embed",
    "aqa",
    "robotics",
    "computer-use",
    "native",
    "dialog",
    "transcribe",
    "translate",
    "vision",
    "gemma",
    "learnlm",
    "omni",
    "duplex",
    "research",
    "customtools",
)

AGY_MODEL = "Gemini Helium (Medium)"
PASS1_SUMMARY_MAX_BYTES = 24000
PASS2_SUMMARY_MAX_BYTES = 16000

ANALYSIS_KEYS = [
    "market_verdict",
    "top_actions",
    "rejected_traps",
    "capital_plan",
    "cycle_timing_playbook",
    "pattern_calls",
    "flip_candidates",
    "flip_market_note",
    "watchouts",
    "overnight_buy_before_bed",
    "overnight_rejected_traps",
]
SENTIMENTS = {"bullish", "neutral", "cautious", "bearish"}
CATEGORIES = {"cooldown", "craft", "flip", "shuffle", "timing", "farm"}
CONFIDENCES = {"high", "medium", "low"}
OVERNIGHT_CONFIDENCES = {"high", "medium"}
OVERNIGHT_DURATIONS = {"12h", "24h"}
PATTERNS = {"dip_rebound", "steady_floor", "falling_knife", "breakout", "range_bound"}
RISKS = {"low", "medium", "high"}


def log(msg: str) -> None:
    print(f"[gemini] {msg}", file=sys.stderr, flush=True)


def sanitize(text, limit: int = 260) -> str:
    """Single-line, truncated message with any API keys or secrets redacted."""
    s = str(text)
    for env_name in ("GEMINI_API_KEY", "BNET_CLIENT_ID", "BNET_CLIENT_SECRET"):
        val = os.environ.get(env_name, "").strip()
        if val and len(val) >= 4:
            s = s.replace(val, "[REDACTED]")
    s = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[REDACTED]", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", s)
    s = re.sub(r"(?i)(key=)[^&\s\"']+", r"\1[REDACTED]", s)
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit] + "..."


def describe_http_error(e: urllib.error.HTTPError) -> str:
    """Short HTTP status plus Google's error.status / error.message."""
    parts = [f"HTTP {e.code}"]
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        body = ""
    try:
        err = json.loads(body).get("error") or {}
        if err.get("status"):
            parts.append(str(err["status"]))
        if err.get("message"):
            parts.append(str(err["message"])[:160])
    except (ValueError, AttributeError):
        if e.reason:
            parts.append(str(e.reason))
    return sanitize(": ".join(parts) if len(parts) > 1 else parts[0])


def describe_error(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return describe_http_error(e)
    return sanitize(f"{type(e).__name__}: {e}")


class GeminiAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, prompt_failover: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.prompt_failover = prompt_failover


# --------------------------------------------------------------------------- formatting


def g(copper) -> str:
    if not isinstance(copper, (int, float)):
        return "n/a"
    return f"{copper / 10000:.2f}g"


def pct(v) -> str:
    return f"{v:+.1f}%" if isinstance(v, (int, float)) else "n/a"


def spd(v) -> str:
    return f"{v:.0f}/d" if isinstance(v, (int, float)) else "n/a"


# --------------------------------------------------------------------------- market summaries


def _trim_lines(lines: list[str], max_bytes: int) -> str:
    text = "\n".join(lines)
    while len(text.encode("utf-8")) > max_bytes and len(lines) > 25:
        lines.pop(-1)
        text = "\n".join(lines)
    return text


def format_full_ah_digest(full_ah: dict | None, bucket_limits: dict[str, int] | None = None) -> list[str]:
    """Render compact Battle.net 100% Full-AH Opportunity Scanner digest for Gemini."""
    if not isinstance(full_ah, dict) or not full_ah.get("enabled"):
        mode = (full_ah or {}).get("mode") or "forever_ah_v2"
        return [f"Data source mode: {mode} (240-item Forever AH scan; Battle.net Full-AH disabled this run)"]

    limits = bucket_limits or {
        "underpriced_snipes": 10,
        "thin_supply_resets": 8,
        "high_velocity_flips": 8,
        "buyout_wall_traps": 8,
    }
    counts = full_ah.get("opportunity_counts") or {}
    lines = [
        "\n## Battle.net 100% Full-AH Scanner (US PvE Alliance)",
        (
            f"Coverage: {full_ah.get('total_unique_items', 0):,} unique items | "
            f"{full_ah.get('total_live_auctions', 0):,} live auctions "
            f"(reg={full_ah.get('regular_auctions', 0):,}, comm={full_ah.get('commodity_auctions', 0):,}, "
            f"bid_only={full_ah.get('bid_only_auctions', 0):,}) | "
            f"{full_ah.get('total_units_listed', 0):,} units listed | "
            f"ruleset={full_ah.get('ruleset_id')} house={full_ah.get('house_id')} | "
            f"history={full_ah.get('history_days_count', 0)}d | "
            f"signals: snipes={counts.get('underpriced_snipes', 0)} resets={counts.get('thin_supply_resets', 0)} "
            f"flips={counts.get('high_velocity_flips', 0)} traps={counts.get('buyout_wall_traps', 0)}"
        ),
    ]

    def _fmt_bucket(title: str, key: str) -> None:
        rows = (full_ah.get(key) or [])[: limits.get(key, 8)]
        if not rows:
            return
        lines.append(f"### {title}")
        for r in rows:
            wall_pct = (r.get("wall_ratio_5pct") or 0) * 100.0
            spd_txt = f" | {spd(r.get('sold_per_day'))}" if isinstance(r.get("sold_per_day"), (int, float)) else ""
            ref_lbl = "14d" if r.get("ref_source") == "14d_median" else "med"
            lines.append(
                f"- {r.get('name')} (#{r.get('item_id')}, {r.get('category')}): "
                f"min {g(r.get('min_buyout'))} vs {ref_lbl} {g(r.get('ref_price'))} "
                f"(disc {r.get('discount_pct')}%, net {g(r.get('net_unit_profit'))} / {pct(r.get('net_roi_pct'))}) | "
                f"qty {r.get('total_qty')} (w5={r.get('qty_within_5pct')}/{wall_pct:.0f}%, w15={r.get('qty_within_15pct')}, auc={r.get('auction_count')})"
                f"{spd_txt} | {r.get('reason')}"
            )

    _fmt_bucket("Full-AH Underpriced Snipes (potential buys — verify walls & velocity!)", "underpriced_snipes")
    _fmt_bucket("Full-AH Thin-Supply Resets (potential squeeze/reset targets)", "thin_supply_resets")
    _fmt_bucket("Full-AH High-Velocity Flips (liquid commodities/markets)", "high_velocity_flips")
    _fmt_bucket("Full-AH Buyout-Wall Traps (AVOID / DO NOT CHASE)", "buyout_wall_traps")
    return lines


def format_overnight_digest(oc: dict | None, limit: int = 12) -> list[str]:
    """Render compact Overnight Buy-Before-Bed (CT) screener digest for Gemini."""
    if not isinstance(oc, dict):
        return []
    cands = (oc.get("candidates") or [])[:limit]
    rejs = (oc.get("rejected") or [])[:5]
    if not cands and not rejs:
        return []
    lines = [
        "\n## Overnight Buy-Before-Bed Screener (Central Time)",
        (
            f"Window: buy {oc.get('buy_window_ct') or '10 PM-2 AM CT'} -> "
            f"sell {oc.get('sell_window_ct') or 'Morning/Prime 10 AM-7 PM CT'} | "
            f"bankroll {oc.get('bankroll_g') or 250}g | candidates={len(cands)}"
        ),
    ]
    for r in cands:
        if not isinstance(r, dict):
            continue
        spd_txt = f" | {spd(r.get('sold_per_day'))}" if isinstance(r.get("sold_per_day"), (int, float)) else ""
        dip_txt = f" | night={pct(r.get('overnight_dip_pct'))}" if isinstance(r.get("overnight_dip_pct"), (int, float)) else ""
        lines.append(
            f"- {r.get('item_name')} (#{r.get('item_id')}, {r.get('category')}): "
            f"buy<={r.get('buy_max_g')}g -> sell {r.get('relist_target_g')}g "
            f"x{r.get('suggested_qty')} (budget {r.get('max_budget_g')}g, net +{r.get('est_net_profit_g')}g / {pct(r.get('est_net_roi_pct'))}) | "
            f"{r.get('relist_duration') or '12h'} | {r.get('best_sell_window_ct') or ''} | "
            f"{r.get('confidence') or 'medium'}{spd_txt}{dip_txt} | {r.get('reason') or ''}"
        )
    if rejs:
        lines.append("### Screener-Rejected Overnight Traps")
        for r in rejs:
            if isinstance(r, dict) and r.get("item_name"):
                lines.append(f"- {r.get('item_name')}: {r.get('reason') or r.get('flag') or 'rejected'}")
    return lines


def build_summary(
    d: dict,
    max_bytes: int = PASS1_SUMMARY_MAX_BYTES,
    include_expanded: bool = True,
    include_full_ah: bool = True,
    full_ah_limits: dict[str, int] | None = None,
    include_overnight: bool = True,
    overnight_limit: int = 12,
) -> str:
    lines: list[str] = []
    scan = d.get("market_scan_stats") or {}
    mode = d.get("data_source_mode") or ("bnet_full_ah_hybrid" if (d.get("full_ah") or {}).get("enabled") else "forever_ah_v2")
    lines.append(
        f"Snapshot: {d.get('as_of_ct') or d.get('as_of')} | realm {d.get('realm')} | mode={mode} | prices in gold (p10 unit unless noted)"
    )
    if scan:
        cats = ", ".join(f"{k}:{v}" for k, v in (scan.get("category_counts") or {}).items())
        lines.append(
            f"Scan coverage: {scan.get('total_unique_items_scanned', 0)} unique items ({cats}) | "
            f"cycle history items: {scan.get('history_items_count', 0)}"
        )

    lines.append("\n## Core tracked items (p10 | med | 7d | sold/d | listed qty)")
    for it in d.get("tracked_items", []):
        lines.append(
            f"- {it.get('name')}: {g(it.get('price'))} | med {g(it.get('median_unit'))} | 7d {pct(it.get('change_7d_pct'))}"
            f" | {spd(it.get('sold_per_day'))} | qty {it.get('quantity')}"
        )

    lines.append("\n## Cooldown net margins after 5% AH cut (7d daily series, gold)")
    for cd in (d.get("cooldown_margins") or {}).values():
        series = ", ".join(f"{s['net'] / 10000:.1f}" for s in cd.get("series", []))
        lines.append(f"- {cd.get('label')} [{cd.get('formula')}]: now {g(cd.get('current_net'))}; 7d: {series}")

    if include_overnight:
        lines.extend(format_overnight_digest(d.get("overnight_candidates"), limit=overnight_limit))

    if include_full_ah:
        lines.extend(format_full_ah_digest(d.get("full_ah"), bucket_limits=full_ah_limits))

    lines.append("\n## 7-day daily p10 series (oldest->newest, gold)")
    for key, h in (d.get("history") or {}).items():
        pts = [p.get("price") for p in h.get("points", []) if p.get("price")]
        if pts:
            lines.append(f"- {h.get('name')}: " + ", ".join(f"{p / 10000:.2f}" for p in pts))

    # 14-30d hourly cycle & raid-night timing metrics
    cycles = d.get("cycle_metrics") or {}
    if cycles:
        lines.append("\n## 14-30d Cycle & Raid-Night Timing (CT; peak=7PM-1AM CT, reset=Tue 6AM-12PM CT vs Wed-Fri)")
        items_sorted = sorted(
            cycles.values(),
            key=lambda x: x.get("est_daily_volume") or 0,
            reverse=True,
        )
        for cm in items_sorted[:24]:
            pvo = cm.get("peak_vs_offpeak") or {}
            pk_str = (
                f"pk/off={pvo.get('peak_to_offpeak_ratio'):.2f}x ({pct(pvo.get('peak_premium_pct'))})"
                if isinstance(pvo.get("peak_to_offpeak_ratio"), (int, float))
                else "pk/off=n/a"
            )
            rst_str = (
                f"reset/midwk={pvo.get('reset_vs_midweek_ratio'):.2f}x"
                if isinstance(pvo.get("reset_vs_midweek_ratio"), (int, float))
                else ""
            )
            dow = cm.get("day_of_week_avg") or {}
            dow_short = " ".join(
                f"{day}:{dow[day]['rel_pct']:+.0f}%"
                for day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
                if day in dow and isinstance(dow[day].get("rel_pct"), (int, float))
            )
            lines.append(
                f"- {cm.get('name')} [{cm.get('resolution')},{cm.get('days_covered')}d]: "
                f"p25={g(cm.get('p25_copper'))} p50={g(cm.get('p50_copper'))} p75={g(cm.get('p75_copper'))} "
                f"IQR={cm.get('volatility_iqr_pct')}% | 7d={pct(cm.get('trend_7d_pct'))} "
                f"14d={pct(cm.get('trend_14d_pct'))} 30d={pct(cm.get('trend_30d_pct'))} | "
                f"{pk_str} {rst_str} | {spd(cm.get('est_daily_volume'))} | "
                f"buy={cm.get('best_buy_window')} sell={cm.get('best_sell_window')} | {dow_short}"
            )

    def craft_lines(rows, n):
        for r in rows[:n]:
            reag = "; ".join(f"{x.get('quantity')}x {x.get('name')} @{g(x.get('unit_price'))}" for x in r.get("reagents", []))
            lines.append(
                f"- {r.get('recipe_name')} ({r.get('category')}): val {g(r.get('unit_value'))}, cost {g(r.get('cost'))},"
                f" net {g(r.get('profit'))}, {spd(r.get('sold_per_day'))} | {reag}"
            )

    crafting = d.get("crafting") or {}
    lines.append("\n## Top Alchemy crafts (Alchemy 300, net after 5% cut)")
    craft_lines(crafting.get("alchemy", []), 10)
    lines.append("\n## Top Tailoring crafts (player Tailoring 240 — verify reqs!)")
    craft_lines(crafting.get("tailoring", []), 8)

    if include_expanded:
        other_profs = [k for k in crafting.keys() if k not in ("alchemy", "tailoring") and crafting.get(k)]
        if other_profs:
            lines.append("\n## Cross-profession shuffle / market-spread signals (other profs — for input/output demand)")
            for pk in other_profs[:5]:
                top_rows = [r for r in (crafting.get(pk) or []) if (r.get("profit") or 0) > 0 and (r.get("sold_per_day") or 0) >= 5][:4]
                for r in top_rows:
                    lines.append(
                        f"- [{pk.title()}] {r.get('recipe_name')}: val {g(r.get('unit_value'))}, cost {g(r.get('cost'))}, "
                        f"net {g(r.get('profit'))}, {spd(r.get('sold_per_day'))}"
                    )

    movers = d.get("movers") or {}
    for label, key in (("24h", "h24"), ("7d", "d7")):
        m = movers.get(key) or {}
        for side in ("risers", "fallers"):
            rows = (m.get(side) or [])[:6]
            if rows:
                lines.append(f"\n## {label} {side} (med chg, med, sold/d)")
                for r in rows:
                    lines.append(f"- {r.get('name')}: {pct(r.get('median_change_pct'))}, {g(r.get('median_unit'))}, {spd(r.get('sold_per_day'))}")

    deals = d.get("deals") or []
    lines.append("\n## Liquid market deals (buyout below mkt value, >=10 sold/d)")
    if not deals:
        lines.append("- none passed filters")
    for r in deals[:15]:
        lines.append(
            f"- {r.get('name')} x{r.get('quantity')}: unit {g(r.get('unit_buyout'))} vs mkt {g(r.get('market_value'))}"
            f" ({r.get('discount_pct')}% off), est profit {g(r.get('sellable_profit'))}, {spd(r.get('sold_per_day'))},"
            f" ~{(r.get('days_to_sell') or 0):.1f}d to sell"
        )

    if include_expanded:
        exp = d.get("expanded_market") or []
        if exp:
            by_cat: dict[str, list[dict]] = {}
            for it in exp:
                c = it.get("category") or "other"
                by_cat.setdefault(c, []).append(it)
            lines.append("\n## Expanded market scan highlights by category (top liquid items)")
            for cat in ("consumables", "enchanting", "elementals", "metals", "cloth_leather", "herbs", "event_mats", "recipes"):
                rows = sorted(by_cat.get(cat) or [], key=lambda x: x.get("sold_per_day") or 0, reverse=True)[:8]
                if not rows:
                    continue
                lines.append(f"### {cat}")
                for it in rows:
                    disc = f" disc={it.get('discount_pct'):.0f}%" if isinstance(it.get("discount_pct"), (int, float)) else ""
                    tr = f" trend={pct(it.get('trend_pct'))}" if isinstance(it.get("trend_pct"), (int, float)) else ""
                    lines.append(
                        f"- {it.get('name')}: {g(it.get('price'))} (mv {g(it.get('market_value'))}), "
                        f"{spd(it.get('sold_per_day'))}, qty {it.get('quantity')}{disc}{tr}"
                    )

    return _trim_lines(lines, max_bytes)


# --------------------------------------------------------------------------- prompts

FOREVER_RULES = """VERIFIED WoW: FOREVER RULES (these differ from Classic Era; override anything you remember)
1. Mooncloth requires ONLY Tailoring 230 in WoW: Forever (NOT 250). Dylan is Tailoring 240, so Mooncloth is
   ALREADY UNLOCKED. It costs 2 Felcloth and has a 95-hour cooldown (~4 days). NEVER tell Dylan to level
   Tailoring to 250 to unlock Mooncloth.
2. Transmute: Arcanite and Transmute: Legionite share ONE 47-hour cooldown (~2 days), NOT a 24-hour daily
   cooldown. Only one can be done per cooldown; pick the higher-margin transmute.
3. There are NO Alchemy specializations and NO craft procs in WoW: Forever. Never assume extra output per craft.
4. Player professions: Alchemy 300, Tailoring 240. ~250g liquid capital today (goal: 900g+ fast).
5. Faction AH cut is 5% (+ listing deposit fees). NA weekly raid reset is Tuesday 9:00 AM CT.
   Peak Americas AH sales are 7 PM - 1 AM CT. Best weekly sell window: Monday evening through Tuesday reset;
   buy dips mid-week (Wed-Fri) when raiders are stocked."""


PASS1_PROMPT_TEMPLATE = """You are Pass 1 (Market Screener) in a two-pass World of Warcraft: Forever gold-making engine.
Your job: cast a wide, sharp net across the entire scanned market and nominate 10-15 high-potential candidate plays
for Pass 2 (the Adversarial Risk Auditor) to stress-test.

{rules}

PAST SCORECARD TRACK RECORD (learn from hits & avoid repeating misses)
{scorecard}

MARKET DATA (live Forever AH, US PvE Alliance us-111)
{summary}

INSTRUCTIONS
- Nominate 10-15 DISTINCT candidate plays spanning: cooldowns, Alchemy/Tailoring crafts, liquid flips,
  reagent shuffles/transmutes, cross-market demand plays, and weekly cycle/raid-night timing plays.
- Also nominate 5-10 Overnight Buy-Before-Bed candidates (buy 10 PM-2 AM CT dip, relist into next morning/prime
  10 AM-7 PM CT or Tue 9 AM CT reset) in "overnight_buy_before_bed" using liquid consumables/herbs/mats only.
- Include exact gold numbers (buy_price, sell_price, expected_profit AFTER 5% AH cut), batch sizes, and CT timing windows.
- Be ambitious enough to surface non-obvious plays from the expanded market scan (enchanting, elementals,
  metals, cloth/leather, herbs, consumables, recipes), while flagging any risks you notice in risk_notes.
- Keep strings concise (<= 180 chars).

Respond with STRICT JSON only (no markdown, no prose outside the object):
{{
  "market_overview": str,
  "cycle_observations": [2-4 str],
  "candidates": [
    {{
      "title": str,
      "item_name": str,
      "category": "cooldown"|"craft"|"flip"|"shuffle"|"timing"|"farm",
      "buy_price": str,
      "sell_price": str,
      "batch_size": str,
      "expected_profit": str,
      "buy_window": str,
      "sell_window": str,
      "hold_time": str,
      "reasoning": str,
      "risk_notes": str
    }}
  ],
  "overnight_buy_before_bed": [
    {{
      "item_name": str,
      "item_id": int|null,
      "buy_max_g": number,
      "relist_target_g": number,
      "suggested_qty": int,
      "max_budget_g": number,
      "est_net_profit_g": number,
      "relist_duration": "12h"|"24h",
      "best_sell_window_ct": str,
      "confidence": "high"|"medium",
      "reason": str
    }}
  ]
}}
"""


PASS2_PROMPT_TEMPLATE = """You are Pass 2 (Adversarial Risk Auditor & Capital Allocator) in a two-pass WoW: Forever gold-making engine.
Your job: ruthlessly stress-test EVERY candidate nominated by Pass 1, reject weak/trap plays, and allocate capital
only into the highest-conviction plays with realistic fill rates and positive net ROI after the 5% AH cut + deposits.

{rules}

PAST SCORECARD TRACK RECORD (pay special attention to misses & expired calls!)
{scorecard}

PASS 1 CANDIDATES TO AUDIT
{pass1_json}

RAW MARKET, LIQUIDITY & CYCLE DATA (verify Pass 1's claims directly against this!)
{summary}

ADVERSARIAL AUDIT CHECKLIST (apply to EVERY Pass 1 candidate)
1. Thin supply / illiquidity: is sold_per_day too low to exit within hold_time?
2. Fake buyout walls / outlier discount illusions: is the discount just 1 overpriced market_value or weird stack?
3. Falling-knife risk: is the 7d/14d/30d trend falling sharply (herb/flask nerfs, patch shocks)?
4. Real net profit: after 5% AH cut + listing deposit fees, is the profit worth tying up capital?
5. Skill / cooldown accuracy: can Alchemy 300 / Tailoring 240 ACTUALLY craft it? Remember Mooncloth (230) IS unlocked!
6. Capital fit: can a ~250g bankroll execute this without starving cooldown uptime or reserve?
7. Overnight Buy-Before-Bed audit: stress-test Pass 1's overnight picks for late-night dip (10 PM-2 AM CT) ->
   next morning/prime (10 AM-7 PM CT) or Tuesday 9 AM CT reset rebound, high liquidity, low deposit risk,
   net profit after 5% AH cut, and per-item budget cap within ~250g total bankroll (<= ~55g per item).

Reject weak/risky/illiquid/mispriced candidates into "rejected_traps" (aim to catch at least 2-5 traps!).
Promote only the strongest 4-6 surviving plays into "top_actions" (ranked #1 = highest conviction right now).
Promote top 5-8 vetted overnight flips into "overnight_buy_before_bed" and put rejected overnight traps into "overnight_rejected_traps".

Respond with STRICT JSON only (no markdown, no prose outside the object):
{{
  "market_verdict": {{
    "headline": str,
    "summary": str,
    "sentiment": "bullish"|"neutral"|"cautious"|"bearish",
    "top_play_now": str
  }},
  "top_actions": [
    {{
      "title": str,
      "item_name": str,
      "category": "cooldown"|"craft"|"flip"|"shuffle"|"timing"|"farm",
      "max_buy": str,
      "target_sell": str,
      "expected_profit": str,
      "batch_size": str,
      "buy_window": str,
      "sell_window": str,
      "hold_time": str,
      "confidence": "high"|"medium"|"low",
      "roi_note": str
    }}
  ],
  "rejected_traps": [
    {{
      "item": str,
      "candidate_play": str,
      "rejection_reason": str,
      "risk_flag": "thin_liquidity"|"falling_knife"|"fake_wall"|"margin_after_cut"|"skill_lock"|"overpriced_entry"|"capital_trap"
    }}
  ],
  "capital_plan": {{
    "starting_capital": "250g",
    "reserve_gold": str,
    "allocations": [
      {{"bucket": str, "amount_gold": str, "play": str, "expected_return": str, "risk": "low"|"medium"|"high"}}
    ],
    "tier_250g": str,
    "tier_500g": str,
    "tier_1000g": str,
    "scale_up_rule": str
  }},
  "cycle_timing_playbook": [
    {{
      "window": str,
      "phase": "buy"|"sell"|"hold"|"cooldown",
      "targets": str,
      "rationale": str
    }}
  ],
  "pattern_calls": [
    {{"item": str, "pattern": "dip_rebound"|"steady_floor"|"falling_knife"|"breakout"|"range_bound", "signal": str, "action": str}}
  ],
  "flip_candidates": [
    {{"item": str, "buy_below": str, "target_sell": str, "batch_size": str, "est_margin": str,
      "posting_window": str, "risk": "low"|"medium"|"high", "note": str}}
  ],
  "flip_market_note": str,
  "watchouts": [3-4 str],
  "overnight_buy_before_bed": [
    {{
      "item_name": str,
      "item_id": int|null,
      "buy_max_g": number,
      "relist_target_g": number,
      "suggested_qty": int,
      "max_budget_g": number,
      "est_net_profit_g": number,
      "relist_duration": "12h"|"24h",
      "best_sell_window_ct": str,
      "confidence": "high"|"medium",
      "reason": str
    }}
  ],
  "overnight_rejected_traps": [
    {{ "item_name": str, "reason": str }}
  ]
}}
"""


# --------------------------------------------------------------------------- parsing & validation


def extract_json(text: str) -> dict:
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in response")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : i + 1])
    end = text.rfind("}")
    return json.loads(text[start : end + 1])


def _s(v) -> str:
    return v.strip() if isinstance(v, str) else ("" if v is None else str(v))


def _parse_gold_num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if (v == v and v not in (float("inf"), float("-inf"))) else None
    s = str(v).strip().replace(",", "")
    if not s:
        return None
    neg = s.startswith("-")
    mg = re.search(r"(\d+(?:\.\d+)?)\s*g\b", s, flags=re.IGNORECASE)
    ms = re.search(r"(\d+(?:\.\d+)?)\s*s\b", s, flags=re.IGNORECASE)
    mc = re.search(r"(\d+(?:\.\d+)?)\s*c\b", s, flags=re.IGNORECASE)
    if mg or ms or mc:
        total = (float(mg.group(1)) if mg else 0.0) + (float(ms.group(1)) / 100.0 if ms else 0.0) + (float(mc.group(1)) / 10000.0 if mc else 0.0)
        return -total if neg else total
    m = re.match(r"^\$?\s*(-?\d+(?:\.\d+)?)\s*$", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_int_num(v) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(round(v)) if (v == v and v not in (float("inf"), float("-inf"))) else None
    m = re.search(r"(-?\d+)", str(v).replace(",", ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _normalize_overnight_list(raw, max_items: int = 8) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        name = _s(row.get("item_name") or row.get("item") or row.get("name"))[:80]
        if not name or name.lower() in seen:
            continue
        buy_g = _parse_gold_num(row.get("buy_max_g") if row.get("buy_max_g") is not None else row.get("buy_max"))
        sell_g = _parse_gold_num(row.get("relist_target_g") if row.get("relist_target_g") is not None else row.get("relist_target"))
        qty = _parse_int_num(row.get("suggested_qty") if row.get("suggested_qty") is not None else row.get("qty"))
        if buy_g is None or sell_g is None or qty is None:
            continue
        if buy_g <= 0 or sell_g <= 0 or sell_g <= buy_g or qty < 1:
            continue
        budget_g = _parse_gold_num(row.get("max_budget_g") if row.get("max_budget_g") is not None else row.get("max_budget"))
        if budget_g is None or budget_g <= 0:
            budget_g = buy_g * qty
        net_g = _parse_gold_num(row.get("est_net_profit_g") if row.get("est_net_profit_g") is not None else row.get("est_net_profit"))
        if net_g is None:
            net_g = (sell_g * 0.95 - buy_g) * qty
        if net_g <= 0 or (sell_g * 0.95 - buy_g) <= 0:
            continue
        iid = row.get("item_id")
        if isinstance(iid, bool) or not isinstance(iid, int) or iid <= 0:
            iid_parsed = _parse_int_num(iid) if isinstance(iid, str) and iid.strip().isdigit() else None
            iid = iid_parsed if (iid_parsed and iid_parsed > 0) else None
        dur_raw = _s(row.get("relist_duration")).lower()
        dur = "24h" if "24" in dur_raw else "12h"
        conf_raw = _s(row.get("confidence")).lower()
        conf = "high" if conf_raw == "high" else "medium"
        sell_win = _s(row.get("best_sell_window_ct") or row.get("best_sell_window"))[:80] or "Morning/Prime 10 AM–7 PM CT"
        reason = _s(row.get("reason") or row.get("why"))[:220]
        seen.add(name.lower())
        item_out = {
            "item_name": name,
            "item_id": iid,
            "buy_max_g": round(buy_g, 2),
            "relist_target_g": round(sell_g, 2),
            "suggested_qty": int(qty),
            "max_budget_g": round(budget_g, 2),
            "est_net_profit_g": round(net_g, 2),
            "relist_duration": dur,
            "best_sell_window_ct": sell_win,
            "confidence": conf,
            "reason": reason,
        }
        if isinstance(row.get("est_net_roi_pct"), (int, float)) and not isinstance(row.get("est_net_roi_pct"), bool):
            item_out["est_net_roi_pct"] = round(float(row["est_net_roi_pct"]), 1)
        if isinstance(row.get("fits_overnight_budget"), bool):
            item_out["fits_overnight_budget"] = row["fits_overnight_budget"]
        out.append(item_out)
        if len(out) >= max_items:
            break
    return out


def _normalize_overnight_rejected(raw, max_items: int = 8) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        name = _s(row.get("item_name") or row.get("item") or row.get("name"))[:80]
        reason = _s(row.get("reason") or row.get("rejection_reason"))[:220]
        if not name or not reason or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"item_name": name, "reason": reason})
        if len(out) >= max_items:
            break
    return out


def validate_pass1(obj: dict) -> dict:
    if not isinstance(obj, dict):
        raise ValueError("pass1 output is not an object")
    cands = obj.get("candidates")
    if not isinstance(cands, list) or not cands:
        raise ValueError("pass1 candidates empty")
    clean = []
    for c in cands[:18]:
        if not isinstance(c, dict) or not _s(c.get("title")):
            continue
        cat = _s(c.get("category")).lower()
        clean.append(
            {
                "title": _s(c.get("title"))[:140],
                "item_name": _s(c.get("item_name"))[:80],
                "category": cat if cat in CATEGORIES else "craft",
                "buy_price": _s(c.get("buy_price"))[:140],
                "sell_price": _s(c.get("sell_price"))[:140],
                "batch_size": _s(c.get("batch_size"))[:100],
                "expected_profit": _s(c.get("expected_profit"))[:120],
                "buy_window": _s(c.get("buy_window"))[:100],
                "sell_window": _s(c.get("sell_window"))[:100],
                "hold_time": _s(c.get("hold_time"))[:60],
                "reasoning": _s(c.get("reasoning"))[:240],
                "risk_notes": _s(c.get("risk_notes"))[:200],
            }
        )
    if not clean:
        raise ValueError("pass1 has no valid candidates")
    return {
        "market_overview": _s(obj.get("market_overview"))[:400],
        "cycle_observations": [_s(x)[:200] for x in (obj.get("cycle_observations") or []) if _s(x)][:5],
        "candidates": clean,
        "overnight_buy_before_bed": _normalize_overnight_list(obj.get("overnight_buy_before_bed"), max_items=10),
    }


def _normalize_action(x: dict) -> dict | None:
    if not isinstance(x, dict) or not _s(x.get("title")):
        return None
    cat = _s(x.get("category")).lower()
    cat = cat if cat in CATEGORIES else "craft"
    max_buy = _s(x.get("max_buy") or x.get("buy_target"))
    target_sell = _s(x.get("target_sell") or x.get("sell_target"))
    buy_win = _s(x.get("buy_window"))
    sell_win = _s(x.get("sell_window") or x.get("posting_window"))
    posting_win = _s(x.get("posting_window") or sell_win or buy_win)
    conf = _s(x.get("confidence")).lower()
    return {
        "title": _s(x.get("title"))[:140],
        "item_name": _s(x.get("item_name"))[:80],
        "category": cat,
        "max_buy": max_buy[:160],
        "target_sell": target_sell[:160],
        "expected_profit": _s(x.get("expected_profit"))[:160],
        "batch_size": _s(x.get("batch_size"))[:120],
        "buy_window": buy_win[:120],
        "sell_window": sell_win[:120],
        "hold_time": _s(x.get("hold_time"))[:60] or "3-5d",
        "confidence": conf if conf in CONFIDENCES else "medium",
        "roi_note": _s(x.get("roi_note"))[:220],
        # Legacy compatibility fields
        "buy_target": max_buy[:160],
        "sell_target": target_sell[:160],
        "posting_window": posting_win[:160],
    }


def validate(a: dict) -> dict:
    if not isinstance(a, dict):
        raise ValueError("analysis is not an object")

    mv = a.get("market_verdict")
    if not isinstance(mv, dict) or not all(_s(mv.get(k)) for k in ("headline", "summary", "top_play_now")):
        raise ValueError("market_verdict incomplete")
    sentiment = _s(mv.get("sentiment")).lower()
    mv_clean = {
        "headline": _s(mv.get("headline"))[:200],
        "summary": _s(mv.get("summary"))[:450],
        "sentiment": sentiment if sentiment in SENTIMENTS else "neutral",
        "top_play_now": _s(mv.get("top_play_now"))[:260],
    }

    raw_actions = a.get("top_actions")
    if not isinstance(raw_actions, list) or not raw_actions:
        raise ValueError("top_actions empty")
    actions = [norm for norm in (_normalize_action(x) for x in raw_actions[:6]) if norm]
    if not actions:
        raise ValueError("top_actions has no valid entries")

    rejected = []
    for r in (a.get("rejected_traps") if isinstance(a.get("rejected_traps"), list) else [])[:10]:
        if not isinstance(r, dict):
            continue
        item = _s(r.get("item") or r.get("title"))
        reason = _s(r.get("rejection_reason") or r.get("reason"))
        if not item or not reason:
            continue
        rejected.append(
            {
                "item": item[:100],
                "candidate_play": _s(r.get("candidate_play") or r.get("play"))[:180],
                "rejection_reason": reason[:260],
                "risk_flag": _s(r.get("risk_flag") or "capital_trap")[:40],
            }
        )

    cp = a.get("capital_plan")
    if not isinstance(cp, dict) or not isinstance(cp.get("allocations"), list) or not cp["allocations"]:
        raise ValueError("capital_plan incomplete")
    tier_500 = _s(cp.get("tier_500g"))
    tier_1000 = _s(cp.get("tier_1000g"))
    scale_rule = _s(cp.get("scale_up_rule"))
    if not scale_rule and (tier_500 or tier_1000):
        scale_rule = f"At 500g: {tier_500} At 1,000g+: {tier_1000}".strip()
    cp_clean = {
        "starting_capital": _s(cp.get("starting_capital")) or "250g",
        "reserve_gold": _s(cp.get("reserve_gold")) or "45g",
        "allocations": [
            {
                "bucket": _s(x.get("bucket"))[:80],
                "amount_gold": _s(x.get("amount_gold"))[:40],
                "play": _s(x.get("play"))[:200],
                "expected_return": _s(x.get("expected_return"))[:100],
                "risk": _s(x.get("risk")).lower() if _s(x.get("risk")).lower() in RISKS else "medium",
            }
            for x in cp["allocations"][:5]
            if isinstance(x, dict) and _s(x.get("bucket"))
        ],
        "tier_250g": _s(cp.get("tier_250g"))[:220],
        "tier_500g": tier_500[:220],
        "tier_1000g": tier_1000[:220],
        "scale_up_rule": scale_rule[:360],
    }

    playbook = []
    for t in (a.get("cycle_timing_playbook") if isinstance(a.get("cycle_timing_playbook"), list) else [])[:6]:
        if not isinstance(t, dict) or not _s(t.get("window")):
            continue
        phase = _s(t.get("phase")).lower()
        playbook.append(
            {
                "window": _s(t.get("window"))[:100],
                "phase": phase if phase in ("buy", "sell", "hold", "cooldown") else "hold",
                "targets": _s(t.get("targets"))[:180],
                "rationale": _s(t.get("rationale"))[:220],
            }
        )

    patterns = [
        {
            "item": _s(x.get("item"))[:80],
            "pattern": _s(x.get("pattern")).lower() if _s(x.get("pattern")).lower() in PATTERNS else "range_bound",
            "signal": _s(x.get("signal"))[:200],
            "action": _s(x.get("action"))[:200],
        }
        for x in (a.get("pattern_calls") if isinstance(a.get("pattern_calls"), list) else [])[:6]
        if isinstance(x, dict) and _s(x.get("item"))
    ]

    flips = []
    for x in (a.get("flip_candidates") if isinstance(a.get("flip_candidates"), list) else [])[:6]:
        if not isinstance(x, dict) or not _s(x.get("item")):
            continue
        risk = _s(x.get("risk")).lower()
        flips.append(
            {
                "item": _s(x.get("item"))[:80],
                "buy_below": _s(x.get("buy_below"))[:60],
                "target_sell": _s(x.get("target_sell"))[:60],
                "batch_size": _s(x.get("batch_size"))[:60],
                "est_margin": _s(x.get("est_margin"))[:80],
                "posting_window": _s(x.get("posting_window"))[:100],
                "risk": risk if risk in RISKS else "medium",
                "note": _s(x.get("note"))[:180],
            }
        )

    watchouts = [_s(w)[:240] for w in (a.get("watchouts") if isinstance(a.get("watchouts"), list) else []) if _s(w)][:4]
    overnight = _normalize_overnight_list(a.get("overnight_buy_before_bed"), max_items=8)
    overnight_rejected = _normalize_overnight_rejected(a.get("overnight_rejected_traps"), max_items=8)

    return {
        "market_verdict": mv_clean,
        "top_actions": actions,
        "rejected_traps": rejected,
        "capital_plan": cp_clean,
        "cycle_timing_playbook": playbook,
        "pattern_calls": patterns,
        "flip_candidates": flips,
        "flip_market_note": _s(a.get("flip_market_note"))[:260],
        "watchouts": watchouts,
        "overnight_buy_before_bed": overnight,
        "overnight_rejected_traps": overnight_rejected,
    }


def build_overnight_fallback(data: dict, max_items: int = 8) -> list[dict]:
    """Deterministically convert latest.json overnight_candidates into overnight_buy_before_bed."""
    if not isinstance(data, dict):
        return []
    oc = data.get("overnight_candidates")
    if not isinstance(oc, dict):
        return []
    raw = [r for r in (oc.get("candidates") or []) if isinstance(r, dict)]
    fitting = [r for r in raw if r.get("fits_overnight_budget") is True]
    ordered = fitting if fitting else raw
    return _normalize_overnight_list(ordered, max_items=max_items)


def build_overnight_traps_fallback(data: dict, max_items: int = 5) -> list[dict]:
    """Extract top screener-rejected overnight traps from latest.json."""
    if not isinstance(data, dict):
        return []
    oc = data.get("overnight_candidates")
    if not isinstance(oc, dict):
        return []
    return _normalize_overnight_rejected(oc.get("rejected") or [], max_items=max_items)


def _apply_overnight_fallback(analysis: dict, data: dict, preferred_source: str = "gemini") -> str:
    """Fill missing overnight picks/traps from latest.json heuristic screener."""
    picks = _normalize_overnight_list(analysis.get("overnight_buy_before_bed"), max_items=8)
    if picks:
        analysis["overnight_buy_before_bed"] = picks
        source = preferred_source
    else:
        analysis["overnight_buy_before_bed"] = build_overnight_fallback(data, max_items=8)
        source = "heuristic"
    traps = _normalize_overnight_rejected(analysis.get("overnight_rejected_traps"), max_items=8)
    if not traps:
        traps = build_overnight_traps_fallback(data, max_items=5)
    analysis["overnight_rejected_traps"] = traps
    return source


def pass1_to_fallback_analysis(p1: dict, data: dict) -> dict:
    """Gracefully convert Pass 1 candidates into a valid v2 analysis if Pass 2 fails."""
    fb = build_fallback(data)
    actions = []
    for c in p1.get("candidates", [])[:5]:
        actions.append(
            _normalize_action(
                {
                    "title": c["title"],
                    "item_name": c.get("item_name"),
                    "category": c["category"],
                    "max_buy": c["buy_price"],
                    "target_sell": c["sell_price"],
                    "expected_profit": c["expected_profit"],
                    "batch_size": c["batch_size"],
                    "buy_window": c["buy_window"],
                    "sell_window": c["sell_window"],
                    "hold_time": c["hold_time"],
                    "confidence": "medium",
                    "roi_note": c["reasoning"],
                }
            )
        )
    actions = [x for x in actions if x]
    if actions:
        fb["top_actions"] = actions
        fb["market_verdict"]["headline"] = "Pass 1 brief (Pass 2 audit unavailable)"
        fb["market_verdict"]["summary"] = p1.get("market_overview") or fb["market_verdict"]["summary"]
        fb["market_verdict"]["top_play_now"] = f"{actions[0]['title']}: {actions[0]['expected_profit']}"
    if p1.get("overnight_buy_before_bed"):
        fb["overnight_buy_before_bed"] = p1["overnight_buy_before_bed"][:8]
    return validate(fb)


# --------------------------------------------------------------------------- Gemini API discovery & ranking


def list_gemini_models(key: str) -> list[dict]:
    models: list[dict] = []
    token = ""
    for _ in range(LIST_MAX_PAGES):
        query = {"pageSize": "1000"}
        if token:
            query["pageToken"] = token
        req = urllib.request.Request(
            f"{GEMINI_API_BASE}/models?{urllib.parse.urlencode(query)}",
            headers={"x-goog-api-key": key},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=LIST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models.extend(m for m in data.get("models") or [] if isinstance(m, dict))
        token = data.get("nextPageToken") or ""
        if not token:
            break
    return models


def strip_model_prefix(name: str) -> str:
    name = name.strip()
    return name[len("models/") :] if name.startswith("models/") else name


def is_text_model(name: str) -> bool:
    n = name.lower()
    return n.startswith("gemini") and not any(t in n for t in EXCLUDED_MODEL_TERMS)


def model_rank_key(m: dict) -> tuple:
    """Rank strongest advanced models FIRST using the exact v2 priority list."""
    name = m["name"].lower()
    if name in PRIORITY_MODELS:
        return (0, PRIORITY_MODELS.index(name), 0, name)
    # Match prefix variants (e.g. gemini-3.8-flash-001) just after exact match
    for idx, p in enumerate(PRIORITY_MODELS):
        if name.startswith(p + "-"):
            return (0, idx, 1, name)

    # Other text models sorted: Gemini 4 -> Gemini 3.x -> Gemini 2.5 -> others; pro before flash before lite
    tokens = name.split("-")
    num = re.match(r"gemini-(\d+(?:\.\d+)?)(?:-|$)", name)
    if num:
        gen = float(num.group(1))
    elif any(t in tokens for t in ("argon", "helium", "neon", "carbon", "hydrogen")):
        gen = 4.0
    else:
        gen = 0.0

    if 4.0 <= gen < 5.0:
        family = 1
    elif 3.0 <= gen < 4.0:
        family = 2
    elif gen == 2.5:
        family = 3
    else:
        family = 4

    if "pro" in tokens or "ultra" in tokens:
        tier = 0
    elif "flash" in tokens and "lite" not in tokens:
        tier = 1
    elif "lite" in tokens:
        tier = 2
    else:
        tier = 3

    preview = 1 if "preview" in tokens else 0
    return (1, family, -gen, tier, preview, name)


def rank_models(models: list[dict]) -> list[str]:
    usable: dict[str, dict] = {}
    for m in models:
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        name = strip_model_prefix(str(m.get("name") or ""))
        if name and is_text_model(name):
            usable[name] = {**m, "name": name}
    return [m["name"] for m in sorted(usable.values(), key=model_rank_key)]


def api_candidates(key: str) -> list[str]:
    override = strip_model_prefix(os.environ.get("GEMINI_MODEL", ""))
    try:
        ranked = rank_models(list_gemini_models(key))
        log(f"discovered {len(ranked)} text model(s); top 10: {', '.join(ranked[:10]) or 'none'}")
        if not ranked:
            ranked = list(STATIC_MODELS)
    except Exception as e:  # noqa: BLE001
        log(f"model discovery failed ({describe_error(e)}); using static priority list")
        ranked = list(STATIC_MODELS)

    picks: list[str] = []
    if override:
        log(f"GEMINI_MODEL override: {override}")
        picks.append(override)
    for m in ranked:
        if m not in picks:
            picks.append(m)
        if len(picks) >= MAX_API_CANDIDATES:
            break
    if not any("flash" in m.lower() for m in picks):
        flash_fb = next((m for m in ranked if "flash" in m.lower() and m not in picks), None)
        if flash_fb:
            picks.append(flash_fb)
    log(f"candidate order ({len(picks)}): {', '.join(picks)}")
    return picks


def call_gemini_api(prompt: str, key: str, model: str, temperature: float = 0.4) -> str:
    """Call Gemini REST generateContent with 2 short retries on 5xx/timeouts."""
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
    }
    url = f"{GEMINI_API_BASE}/models/{urllib.parse.quote(model, safe='.-_')}:generateContent"

    last_err: Exception | None = None
    for attempt in range(len(TRANSIENT_RETRY_DELAYS) + 1):
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=GENERATE_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
            text = "".join(p.get("text", "") for p in parts)
            if not text:
                raise ValueError(f"empty Gemini response: {sanitize(str(data)[:220])}")
            return text
        except urllib.error.HTTPError as e:
            msg = describe_http_error(e)
            if e.code in (403, 429, 404, 400):
                # Prompt failover to next ranked model without burning retry delays
                raise GeminiAPIError(msg, status_code=e.code, prompt_failover=True) from None
            if e.code in TRANSIENT_STATUS and attempt < len(TRANSIENT_RETRY_DELAYS):
                delay = TRANSIENT_RETRY_DELAYS[attempt]
                log(f"{model} transient {msg}; retry {attempt + 1}/{len(TRANSIENT_RETRY_DELAYS)} in {delay}s")
                time.sleep(delay)
                last_err = GeminiAPIError(msg, status_code=e.code)
                continue
            raise GeminiAPIError(msg, status_code=e.code) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as e:
            msg = describe_error(e)
            if attempt < len(TRANSIENT_RETRY_DELAYS):
                delay = TRANSIENT_RETRY_DELAYS[attempt]
                log(f"{model} timeout/net ({msg}); retry {attempt + 1}/{len(TRANSIENT_RETRY_DELAYS)} in {delay}s")
                time.sleep(delay)
                last_err = GeminiAPIError(msg)
                continue
            raise GeminiAPIError(msg) from None
    raise GeminiAPIError(str(last_err or "request failed"))


def run_cli(cmd: list[str], timeout: int) -> str:
    with tempfile.TemporaryDirectory(prefix="wow-ah-gemini-") as tmp:
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if proc.returncode != 0 and "{" not in proc.stdout:
        raise RuntimeError(f"exit {proc.returncode}: {sanitize(proc.stderr, 240)}")
    return proc.stdout


def find_bin(name: str, preferred: str | None = None) -> str | None:
    if preferred and Path(preferred).is_file() and os.access(preferred, os.X_OK):
        return preferred
    return shutil.which(name)


def run_with_backends(prompt: str, candidates: list[str], key: str, validator, stage: str, temperature: float = 0.4):
    """Try API candidates first (up to MAX_API_CANDIDATES), then agy CLI, then gemini CLI."""
    if key:
        for model in candidates:
            engine = f"{model} (API)"
            try:
                log(f"[{stage}] trying {engine}")
                raw = call_gemini_api(prompt, key, model, temperature=temperature)
                parsed = validator(extract_json(raw))
                log(f"[{stage}] succeeded via {engine}")
                return engine, parsed
            except GeminiAPIError as e:
                tag = "failover" if e.prompt_failover else "failed"
                log(f"[{stage}] {engine} {tag}: {sanitize(e)}")
                continue
            except Exception as e:  # noqa: BLE001
                log(f"[{stage}] {engine} parse/error: {describe_error(e)}")
                continue

    agy = find_bin("agy", "/home/box/.local/bin/agy")
    if agy:
        engine = f"agy · {AGY_MODEL}"
        try:
            log(f"[{stage}] trying {engine}")
            raw = run_cli([agy, "--model", AGY_MODEL, "--dangerously-skip-permissions", f"-p={prompt}"], 180)
            parsed = validator(extract_json(raw))
            log(f"[{stage}] succeeded via {engine}")
            return engine, parsed
        except Exception as e:  # noqa: BLE001
            log(f"[{stage}] {engine} failed: {describe_error(e)}")

    gem = find_bin("gemini")
    if gem:
        engine = "gemini-cli"
        try:
            log(f"[{stage}] trying {engine}")
            raw = run_cli([gem, "--skip-trust", "-p", prompt], 150)
            parsed = validator(extract_json(raw))
            log(f"[{stage}] succeeded via {engine}")
            return engine, parsed
        except Exception as e:  # noqa: BLE001
            log(f"[{stage}] {engine} failed: {describe_error(e)}")

    return None, None


# --------------------------------------------------------------------------- rule-based fallback


def gold_str(copper) -> str:
    if not isinstance(copper, (int, float)):
        return "n/a"
    return f"{copper / 10000:,.2f}g"


def classify_pattern(prices: list) -> tuple[str, str]:
    if len(prices) < 3:
        return "range_bound", "not enough history"
    first, last, lo, hi = prices[0], prices[-1], min(prices), max(prices)
    chg = (last - first) / first * 100 if first else 0
    falling_streak = len(prices) >= 4 and all(b <= a for a, b in zip(prices[-4:], prices[-3:]))
    if chg <= -8 and falling_streak:
        return "falling_knife", f"{chg:+.1f}% over 7d, lower every recent day"
    if chg >= 8 and last >= hi * 0.98:
        return "breakout", f"{chg:+.1f}% over 7d, closing at the week high"
    if lo < first * 0.95 and last >= lo * 1.04 and prices.index(lo) < len(prices) - 1:
        return "dip_rebound", f"bounced {((last - lo) / lo * 100):.1f}% off the 7d low"
    if (hi - lo) / (lo or 1) < 0.06:
        return "steady_floor", f"7d range only {((hi - lo) / (lo or 1) * 100):.1f}%"
    return "range_bound", f"{chg:+.1f}% over 7d within a {((hi - lo) / (lo or 1) * 100):.0f}% band"


def build_fallback(d: dict) -> dict:
    items = {it.get("key"): it for it in d.get("tracked_items", []) if it.get("key")}
    cds = d.get("cooldown_margins") or {}
    alch = (d.get("crafting") or {}).get("alchemy") or []

    def price(key):
        return (items.get(key) or {}).get("price")

    actions = []
    cd_defs = [
        ("mooncloth", "Mooncloth Cooldown (Tailoring 240 Unlocked)", "Mooncloth", "2x Felcloth <= " + gold_str((price("felcloth") or 0) * 1.05), "mooncloth", "95h"),
        ("arcanite", "Transmute: Arcanite (Shared 47h CD)", "Arcanite Bar", "Arcane Crystal <= " + gold_str((price("arcane_crystal") or 0) * 1.03), "arcanite_bar", "47h"),
        ("legionite", "Transmute: Legionite (Shared 47h CD)", "Legionite Bar", "Fel Crystal <= " + gold_str((price("fel_crystal") or 0) * 1.03), "legionite_bar", "47h"),
    ]
    ranked = sorted(cd_defs, key=lambda c: (cds.get(c[0]) or {}).get("current_net") or -1e12, reverse=True)
    for cd_key, title, item_name, buy, prod, hold in ranked:
        net = (cds.get(cd_key) or {}).get("current_net")
        if not isinstance(net, (int, float)) or net <= 0:
            continue
        sell = f"{gold_str(price(prod))} or higher"
        actions.append(
            _normalize_action(
                {
                    "title": title,
                    "item_name": item_name,
                    "category": "cooldown",
                    "max_buy": buy,
                    "target_sell": sell,
                    "expected_profit": f"{gold_str(net)} per {hold} cycle after 5% cut",
                    "batch_size": "1 per cooldown",
                    "buy_window": "Wed-Fri off-peak dips",
                    "sell_window": "Mon 7 PM - Tue 1 AM CT",
                    "hold_time": hold,
                    "confidence": "high",
                    "roi_note": "Verified WoW: Forever cooldown margin after 5% cut.",
                }
            )
        )

    flasks = [r for r in alch if (r.get("category") == "Flasks" or "Flask" in (r.get("recipe_name") or "")) and (r.get("profit") or 0) > 0]
    if flasks:
        f = flasks[0]
        cost = f.get("cost") or 0
        batch = max(1, min(8, int(80_0000 // cost))) if cost else 3
        actions.append(
            _normalize_action(
                {
                    "title": f"Craft {f.get('recipe_name')}",
                    "item_name": f.get("recipe_name"),
                    "category": "craft",
                    "max_buy": f"mats <= {gold_str(cost)} per flask",
                    "target_sell": gold_str(f.get("unit_value")),
                    "expected_profit": f"{gold_str(f.get('profit'))} each after cut",
                    "batch_size": f"{batch} flasks (~{gold_str(batch * cost)})",
                    "buy_window": "Wed-Fri mid-week",
                    "sell_window": "Mon evening - Tue 9 AM CT",
                    "hold_time": "3-5d",
                    "confidence": "medium",
                    "roi_note": f"~{(f.get('sold_per_day') or 0):.0f} sold/day",
                }
            )
        )

    # Identify traps automatically (falling knives & low-velocity deals)
    rejected = []
    for key, h in (d.get("history") or {}).items():
        pts = [p["price"] for p in h.get("points", []) if p.get("price")]
        if len(pts) >= 4:
            pat, sig = classify_pattern(pts)
            if pat == "falling_knife":
                rejected.append(
                    {
                        "item": h.get("name") or key,
                        "candidate_play": "Stockpile / flip rebound",
                        "rejection_reason": f"Falling knife ({sig}); avoid holding overnight.",
                        "risk_flag": "falling_knife",
                    }
                )
    for r in (d.get("deals") or [])[5:]:
        if (r.get("sold_per_day") or 0) < 15:
            rejected.append(
                {
                    "item": r.get("name") or "Unknown",
                    "candidate_play": f"Buyout {r.get('quantity')}x deal",
                    "rejection_reason": f"Thin liquidity ({(r.get('sold_per_day') or 0):.0f}/d) risks slow exit and relist fees.",
                    "risk_flag": "thin_liquidity",
                }
            )
            if len(rejected) >= 5:
                break

    flip_rows = (d.get("deals") or [])[:5]
    flips = [
        {
            "item": r.get("name"),
            "buy_below": gold_str(r.get("unit_buyout")),
            "target_sell": gold_str(r.get("resale_unit") or r.get("market_value")),
            "batch_size": f"{r.get('quantity')} (listed stack)",
            "est_margin": f"{gold_str(r.get('sellable_profit'))} after cut",
            "posting_window": "7 PM - 1 AM CT",
            "risk": "low" if (r.get("sold_per_day") or 0) >= 30 else "medium",
            "note": f"{r.get('discount_pct')}% under market, ~{(r.get('sold_per_day') or 0):.0f} sold/d",
        }
        for r in flip_rows
    ]

    calls = []
    for key in ("black_lotus", "flask_supreme_power", "arcane_crystal", "felcloth", "fel_crystal"):
        h = (d.get("history") or {}).get(key) or {}
        prices = [p["price"] for p in h.get("points", []) if p.get("price")]
        if not prices:
            continue
        pattern, signal = classify_pattern(prices)
        action = {
            "falling_knife": "Do not stockpile; buy only what today's crafts need.",
            "breakout": "Sell into strength; don't chase with new buys.",
            "dip_rebound": "Rebound confirmed; small buys OK for next raid prep.",
            "steady_floor": "Reliable input; buy at floor as needed.",
            "range_bound": "Buy near the low end of the range, sell near the top.",
        }[pattern]
        calls.append({"item": h.get("name"), "pattern": pattern, "signal": signal, "action": action})

    best_cd = actions[0] if actions else None
    return validate(
        {
            "market_verdict": {
                "headline": "Rule-based brief: harvest every cooldown, avoid falling knives",
                "summary": "Live Gemini backends were unavailable; this brief is computed directly from Forever AH data.",
                "sentiment": "neutral",
                "top_play_now": f"{best_cd['title']}: {best_cd['expected_profit']}" if best_cd else "Hold gold until spreads widen.",
            },
            "top_actions": [x for x in actions if x][:5],
            "rejected_traps": rejected[:5],
            "capital_plan": {
                "starting_capital": "250g",
                "reserve_gold": "50g (repairs, deposits, surprise dips)",
                "allocations": [
                    {"bucket": "Cooldown reagents", "amount_gold": "80g", "play": "Pre-buy 2-3 cycles of Mooncloth/Arcanite mats on dips", "expected_return": "Highest margin/gold", "risk": "low"},
                    {"bucket": "Alchemy crafting", "amount_gold": "80g", "play": "Best positive-margin flask/elixir batch for Mon-Tue raid prep", "expected_return": "20-35% per week", "risk": "medium"},
                    {"bucket": "Liquid flips", "amount_gold": "40g", "play": "Only filtered deals with >= 10 sold/day", "expected_return": "10-30% in 1-3d", "risk": "medium"},
                ],
                "tier_250g": "Prioritize 100% cooldown uptime + 1 liquid flip at a time; keep 50g reserve.",
                "tier_500g": "Double flask batch sizes and hold 4 cooldown cycles of reagents.",
                "tier_1000g": "Keep 20% reserve; diversify across raid consumables, enchanting mats, and Wed-Fri dip buys.",
                "scale_up_rule": "At 500g: double flask batches & 4 CD cycles. At 1,000g+: keep 20% reserve and add multi-category dip buying.",
            },
            "cycle_timing_playbook": [
                {"window": "Wed-Fri (off-peak)", "phase": "buy", "targets": "Herbs, Felcloth, Arcane Crystals, raid mats", "rationale": "Post-reset raiders are stocked; sellers undercut for liquidity."},
                {"window": "Sat-Sun afternoon", "phase": "hold", "targets": "Craft consumables & pre-stage cooldown outputs", "rationale": "Build stock ahead of Monday night raid-prep surge."},
                {"window": "Mon 7 PM - Tue 1 AM CT", "phase": "sell", "targets": "Flasks, elixirs, Mooncloth, Arcanite Bar", "rationale": "Peak Americas raid prep window before Tuesday 9 AM CT reset."},
                {"window": "Every 47h / 95h", "phase": "cooldown", "targets": "Arcanite/Legionite (47h) + Mooncloth (95h)", "rationale": "Cooldowns are highest ROI per gold invested; never sit idle."},
            ],
            "pattern_calls": calls,
            "flip_candidates": flips,
            "flip_market_note": "Deals filtered to >= 10 sold/day and 10-80% below market value." if flips else "No liquid deals passed filters.",
            "watchouts": [
                "Herb/flask prices remain volatile after nerfs; never stockpile falling knives.",
                "Peak undercut wars (7 PM - 1 AM CT): cancel/relist selectively rather than dumping below cost.",
                "Verify skill requirements before buying mats (Mooncloth IS unlocked at Tailoring 230/240).",
            ],
        }
    )


# --------------------------------------------------------------------------- main


def write(obj: dict) -> None:
    OUT_PATH.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    try:
        data = json.loads(LATEST_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log(f"ERROR cannot read {LATEST_PATH}: {sanitize(e)}")
        return 1

    # Step 0: Load & grade prior scorecard calls against fresh latest.json
    sc = scorecard.initialize_if_missing(SCORECARD_PATH, LATEST_PATH, OUT_PATH)
    newly_graded = scorecard.grade_open_calls(sc, data)
    scorecard.save_scorecard(sc, SCORECARD_PATH)
    sc_summary = scorecard.format_summary_for_prompt(sc)
    log(f"scorecard graded={newly_graded} summary: {sanitize(sc_summary, 180)}")

    key = os.environ.get("GEMINI_API_KEY", "").strip()
    candidates = api_candidates(key) if key else []

    p1_summary = build_summary(
        data,
        max_bytes=PASS1_SUMMARY_MAX_BYTES,
        include_expanded=True,
        include_full_ah=True,
        full_ah_limits={
            "underpriced_snipes": 10,
            "thin_supply_resets": 8,
            "high_velocity_flips": 8,
            "buyout_wall_traps": 8,
        },
        include_overnight=True,
        overnight_limit=12,
    )
    p1_prompt = PASS1_PROMPT_TEMPLATE.format(rules=FOREVER_RULES, scorecard=sc_summary, summary=p1_summary)
    log(f"Pass 1 prompt {len(p1_prompt.encode('utf-8'))} bytes")

    p1_engine, p1_result = run_with_backends(p1_prompt, candidates, key, validate_pass1, stage="pass1", temperature=0.5)

    final_analysis = None
    pass1_model = p1_engine or "none"
    pass2_model = "none"
    two_pass_completed = False
    candidates_screened = 0
    status = "fallback"
    engine = "rule-based"
    overnight_source = "heuristic"

    if p1_result:
        candidates_screened = len(p1_result["candidates"])
        p2_summary = build_summary(
            data,
            max_bytes=PASS2_SUMMARY_MAX_BYTES,
            include_expanded=False,
            include_full_ah=True,
            full_ah_limits={
                "underpriced_snipes": 8,
                "thin_supply_resets": 6,
                "high_velocity_flips": 6,
                "buyout_wall_traps": 8,
            },
            include_overnight=True,
            overnight_limit=8,
        )
        p2_prompt = PASS2_PROMPT_TEMPLATE.format(
            rules=FOREVER_RULES,
            scorecard=sc_summary,
            pass1_json=json.dumps(p1_result, ensure_ascii=False, indent=1),
            summary=p2_summary,
        )
        log(f"Pass 2 prompt {len(p2_prompt.encode('utf-8'))} bytes ({candidates_screened} candidates)")
        p2_engine, p2_result = run_with_backends(p2_prompt, candidates, key, validate, stage="pass2", temperature=0.3)

        if p2_result:
            final_analysis = p2_result
            pass2_model = p2_engine
            two_pass_completed = True
            status = "live"
            engine = f"{pass2_model}"
            overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="gemini")
        else:
            log("Pass 2 failed on all backends; gracefully converting Pass 1 candidates")
            final_analysis = pass1_to_fallback_analysis(p1_result, data)
            pass2_model = "pass1-fallback"
            two_pass_completed = False
            status = "live"
            engine = f"{pass1_model} (Pass 1 only)"
            overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="gemini")

    if final_analysis is None:
        # Preserve prior valid brief if available (cached), else rule-based fallback
        prev = None
        try:
            prev = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        if isinstance(prev, dict) and prev.get("status") in ("live", "cached") and prev.get("top_actions"):
            try:
                final_analysis = validate(prev)
                prev_on_src = prev.get("overnight_source") if prev.get("overnight_source") in ("gemini", "heuristic") else "gemini"
                overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source=prev_on_src)
                now = datetime.now(timezone.utc)
                out = {
                    **prev,
                    **final_analysis,
                    "status": "cached",
                    "overnight_source": overnight_source,
                    "cached_note": "Preserved prior Gemini brief; live charts and tables updated.",
                    "checked_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "checked_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
                    "scorecard_snapshot": sc.get("summary") or {},
                }
                write(out)
                log(f"all backends failed; preserved prior brief (cached, overnight_source={overnight_source})")
                return 0
            except ValueError as e:
                log(f"prior brief unusable: {sanitize(e)}")

        final_analysis = build_fallback(data)
        overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="heuristic")
        pass1_model = "rule-based"
        pass2_model = "rule-based"
        status = "fallback"
        engine = "rule-based"

    now = datetime.now(timezone.utc)
    out = {
        "status": status,
        "engine": engine,
        "pass1_model": pass1_model,
        "pass2_model": pass2_model,
        "two_pass_completed": two_pass_completed,
        "candidates_screened": candidates_screened,
        "traps_rejected": len(final_analysis.get("rejected_traps") or []),
        "overnight_source": overnight_source,
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
        **final_analysis,
    }

    # Step 3: Record new recommendations in scorecard & embed compact snapshot
    if status == "live":
        added = scorecard.record_new_calls(sc, out, data, now=now)
        log(f"scorecard recorded {added} new call(s)")
    scorecard.save_scorecard(sc, SCORECARD_PATH, now=now)
    s = sc.get("summary") or {}
    out["scorecard_snapshot"] = {
        "total_calls": s.get("total_calls", 0),
        "graded_calls": s.get("graded_calls", 0),
        "hits": s.get("hits", 0),
        "misses": s.get("misses", 0),
        "open_calls": s.get("open_calls", 0),
        "win_rate_pct": s.get("win_rate_pct"),
        "avg_net_roi_pct": s.get("avg_net_roi_pct"),
    }

    write(out)
    log(
        f"wrote {OUT_PATH.relative_to(ROOT)} status={status} two_pass={two_pass_completed} "
        f"pass1={pass1_model} pass2={pass2_model} screened={candidates_screened} traps={out['traps_rejected']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
