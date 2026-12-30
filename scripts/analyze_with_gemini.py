#!/usr/bin/env python3
"""Deep-analysis WoW: Forever AH strategist via Gemini + Scorecard.

Pipeline:
  0. Grade prior open calls in data/scorecard.json against data/latest.json.
  1. Default: ONE merged "screen + adversarial audit" call. The model silently screens
     10-15 candidate plays from a compact pipe-table digest (tracked items, cooldowns,
     overnight screener, Battle.net full-AH buckets, cycle metrics, crafting, movers,
     deals, expanded market), audits each against thin supply, fake buyout walls,
     falling knives, 5% AH cut + deposits and daily sell-through, then outputs the
     audited `top_actions`, `rejected_traps`, `capital_plan`, `cycle_timing_playbook`,
     overnight picks, etc. (same output schema as the legacy Pass 2).
     Set GEMINI_TWO_PASS=1 to use the legacy Pass 1 (screener) -> Pass 2 (auditor) flow.
  2. Record new top recommendations into data/scorecard.json.

Backends, tried in order:
  1. Gemini REST API (env GEMINI_API_KEY). Live model discovery from
     /v1beta/models, filtering out non-text and known-dead models (DEAD_MODELS,
     e.g. gemini-4-argon), ranked strongest-first (gemini-4-helium first).
     Up to 10 candidates tried (+ flash fallback at tail if absent); one short
     retry (5s) on a 5xx, immediate failover on a timeout, 403/404/quota 429.
  2. `agy` CLI ("Gemini Helium (Medium)")
  3. `gemini` CLI

The whole step runs inside one wall-clock budget (GEMINI_STEP_BUDGET_S, default 230s): every request's timeout is
clamped to what is left (a hard total bound, not urllib's per-read timeout), low-thinking calls get a short slice
(TUNED_GENERATE_TIMEOUT) and default-thinking calls a long one (GENERATE_TIMEOUT), non-flash models keep
FLASH_RESERVE_S in reserve for the flash fallbacks, and models that cannot get a useful time slice are skipped. When
nothing succeeds in time the prior brief is preserved as "cached" (or the rule-based fallback is used), never
relabelled as new.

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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import quant_engine  # noqa: E402
import trap_filters  # noqa: E402
import fah_trends  # noqa: E402
import flip_setups  # noqa: E402
import pure_flip  # noqa: E402
import scorecard  # noqa: E402

LATEST_PATH = ROOT / "data" / "latest.json"
OUT_PATH = ROOT / "data" / "gemini_analysis.json"
SCORECARD_PATH = ROOT / "data" / "scorecard.json"
CT = ZoneInfo("America/Chicago")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
LIST_TIMEOUT = 30
GENERATE_TIMEOUT = 150  # default-thinking (legacy body) slice: those successes took ~110s
TUNED_GENERATE_TIMEOUT = 60  # low-thinking slice: see the step budget note below
LIST_MAX_PAGES = 5
MAX_API_CANDIDATES = 10
TRANSIENT_STATUS = {500, 502, 503, 504}
TRANSIENT_RETRY_DELAYS = (5,)  # one short retry on a 5xx; a timeout fails over at once (no retry)

# Step budget (live run 52228668333 spent 17m47s here: 503s, 150s read timeouts and 429s across 9 models). Non-flash
# models only get what is left above FLASH_RESERVE_S and are skipped below MIN_MODEL_ATTEMPT_S, so the flash
# fallbacks always fit. Worst case ~ GEMINI_STEP_BUDGET_S + a few seconds of scorecard/quant work.
# Slice per call, from only two live low-thinking samples, so deliberately simple: run 52232653801 (gemini-4-helium,
# thinking=low) succeeded in 20.2s; run 52236561559 hung on the same model for its whole 150s slice, so every other
# strong model was skipped and gemini-3.8-flash hung for the last 80s (the brief stayed cached after 230s). A tuned call
# now gets TUNED_GENERATE_TIMEOUT (~3x the one success), which in 230s leaves room for two strong models
# (60 + 60) and two flash models (60 + ~50) even if every one of them hangs. A legacy-body call (default thinking,
# ~110s) keeps the GENERATE_TIMEOUT cap and gets it whenever the budget above the reserve allows.
GEMINI_STEP_BUDGET_S = float(os.environ.get("GEMINI_STEP_BUDGET_S") or 150)  # was 230 (see README: step budget)
FLASH_RESERVE_S = 85.0  # one full tuned flash slice + a second flash try of >= MIN_FLASH_ATTEMPT_S
MIN_MODEL_ATTEMPT_S = 60.0  # a non-flash call shorter than this would almost surely time out
MIN_FLASH_ATTEMPT_S = 25.0
DISCOVERY_MAX_S = 15.0  # models.list normally takes ~1s; never let it eat the call budget
JOIN_GRACE_S = 2.0

# Wave 5 speed: the 110s brief (run 52205538399) was one generateContent call with the model's default (dynamic)
# thinking and ~4k output tokens. The quant engine already does the arithmetic the brief cites, so a low thinking
# level is enough for the screen + audit; maxOutputTokens is a generous safety cap (JSON ~4k tokens). Any HTTP 400,
# a MAX_TOKENS cut-off or unparsable JSON with these fields retries the SAME model once with the pre-Wave-5 body
# (no thinkingConfig, no maxOutputTokens), so a field the model does not accept can never break the brief.
# GEMINI_THINKING_LEVEL=off disables the tuned body.
GEMINI_THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "low").strip().lower()
GEMINI_MAX_OUTPUT_TOKENS = 12288  # was 16384; live answers use ~5-6K output + ~2.5K thought tokens
_TUNED_REJECTED: set[str] = set()  # models that rejected the tuned body in this process
LAST_CALL: dict = {}  # metadata of the last successful generateContent call (logged + stored in the brief)
CALL_LOG: list[dict] = []  # LAST_CALL of every stage that produced the brief, in order

# Models that are known dead (HTTP 404) and must never be attempted, even if
# models.list discovery or GEMINI_MODEL still mention them.
DEAD_MODELS = frozenset({"gemini-4-argon"})

# Priority order (strongest working models first; gemini-4-helium preferred).
PRIORITY_MODELS = [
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
SINGLE_PASS_SUMMARY_MAX_BYTES = 18000  # was 21000; -3 KB of the lowest-priority tail (expanded highlights) pays for the honest-backtest block
PASS1_SUMMARY_MAX_BYTES = 21000
PASS2_SUMMARY_MAX_BYTES = 14000
QUANT_DIGEST_ROWS = 22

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
OVERNIGHT_DURATIONS = {"2h", "8h", "24h"}  # Forever / Classic-era listing lengths
PATTERNS = {"dip_rebound", "steady_floor", "falling_knife", "breakout", "range_bound"}
RISKS = {"low", "medium", "high"}


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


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


class StepBudget:
    """Wall-clock budget shared by discovery, every API attempt, retries and the CLI fallbacks of one run."""

    def __init__(self, total_s: float, clock=None, sleep=None):
        self._clock = clock or time.monotonic
        self._sleep = sleep
        self.total_s = float(total_s)
        self.start = self._clock()
        self.failed_models: set[str] = set()

    def now(self) -> float:
        return self._clock()

    def elapsed(self) -> float:
        return self._clock() - self.start

    def remaining(self) -> float:
        return max(0.0, self.total_s - self.elapsed())

    def sleep(self, s: float) -> None:
        (self._sleep or time.sleep)(s)


def http_request(req: urllib.request.Request, timeout: float) -> bytes:
    """urlopen + read with a TOTAL wall-clock bound of `timeout` (+ JOIN_GRACE_S).

    urllib's timeout applies to each socket operation, so a server that trickles bytes can hold a request far past
    it. The request runs in a daemon thread that only fills a local box (no shared state, no side effects); if it
    is still running at the bound it is abandoned and dies with the process."""
    box: dict = {}

    def work() -> None:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                box["body"] = resp.read()
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller's thread
            box["err"] = e

    th = threading.Thread(target=work, name="gemini-http", daemon=True)
    th.start()
    th.join(timeout + JOIN_GRACE_S)
    if th.is_alive():
        raise TimeoutError(f"no complete response within {timeout:.0f}s")
    if "err" in box:
        raise box["err"]
    return box["body"]


def is_flash(model: str) -> bool:
    return "flash" in model.lower()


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


def gv(copper) -> str:
    """Compact gold value for tables (no unit; legend says gold)."""
    if not isinstance(copper, (int, float)) or isinstance(copper, bool):
        return "-"
    v = copper / 10000
    return f"{v:.2f}" if abs(v) < 100 else f"{v:.0f}"


def pv(v, signed: bool = True) -> str:
    """Percent without the % sign: 1 decimal under 10, whole numbers above."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "-"
    prec = 1 if abs(v) < 10 else 0
    return f"{v:+.{prec}f}" if signed else f"{v:.{prec}f}"


def nv(v) -> str:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "-"
    return f"{v:.0f}"


def _cell(v, limit: int = 40) -> str:
    s = "-" if v is None or v == "" else str(v)
    return s.replace("|", "/").replace("\n", " ")[:limit]


def table(title: str, header: str, rows: list[list]) -> list[str]:
    """Pipe-separated table block: '### title', header row, data rows."""
    if not rows:
        return []
    return [f"### {title}", header] + ["|".join(_cell(c) for c in r) for r in rows]


SELL_WINDOW_ABBR = (
    ("tue 9:00 am", "RESET"),
    ("raid peak", "PEAK"),
    ("morning/prime", "AM"),
)


def _abbr_window(text) -> str:
    t = str(text or "").lower()
    for needle, abbr in SELL_WINDOW_ABBR:
        if needle in t:
            return abbr
    return _cell(text, 24)


TABLE_LEGEND = (
    "Format: pipe-separated tables with a header row. Prices in gold (g). '-' = not available (do NOT guess it). "
    "%=percent. sold/d=units sold per day. Sell windows: AM=Morning/Prime 10AM-7PM CT, RESET=Tue 9AM-12PM CT reset, "
    "PEAK=Raid Peak 7PM-1AM CT."
)


def format_full_ah_digest(full_ah: dict | None, bucket_limits: dict[str, int] | None = None) -> list[str]:
    """Compact Battle.net 100% Full-AH Opportunity Scanner digest (pipe tables)."""
    if not isinstance(full_ah, dict) or not full_ah.get("enabled"):
        mode = (full_ah or {}).get("mode") or "forever_ah_v2"
        return [f"Data source mode: {mode} (240-item Forever AH scan; Battle.net Full-AH disabled this run)"]

    limits = bucket_limits or {
        "underpriced_snipes": 8,
        "thin_supply_resets": 6,
        "high_velocity_flips": 8,
        "buyout_wall_traps": 6,
    }
    counts = full_ah.get("opportunity_counts") or {}
    lines = [
        "\n## Battle.net 100% Full-AH Scanner (US PvE Alliance)",
        (
            f"Coverage: {full_ah.get('total_unique_items', 0):,} items, {full_ah.get('total_live_auctions', 0):,} auctions, "
            f"{full_ah.get('total_units_listed', 0):,} units | history={full_ah.get('history_days_count', 0)}d | "
            f"signals: snipes={counts.get('underpriced_snipes', 0)} resets={counts.get('thin_supply_resets', 0)} "
            f"flips={counts.get('high_velocity_flips', 0)} traps={counts.get('buyout_wall_traps', 0)}"
        ),
        "ref=14d median when history>=3d else snapshot median (src 14d/snap). w5/w15=units within 5%/15% of min; "
        "wall%=w5 share of supply.",
    ]
    header = "item|id|cat|min|ref|src|disc%|net/u|roi%|qty|w5|wall%|w15|auc|sold/d"

    def _bucket(title: str, key: str) -> None:
        rows = []
        for r in (full_ah.get(key) or [])[: limits.get(key, 8)]:
            rows.append([
                _cell(r.get("name"), 36), r.get("item_id"), r.get("category"),
                gv(r.get("min_buyout")), gv(r.get("ref_price")),
                "14d" if r.get("ref_source") == "14d_median" else "snap",
                pv(r.get("discount_pct"), False), gv(r.get("net_unit_profit")), pv(r.get("net_roi_pct")),
                r.get("total_qty"), r.get("qty_within_5pct"), pv((r.get("wall_ratio_5pct") or 0) * 100, False),
                r.get("qty_within_15pct"), r.get("auction_count"), nv(r.get("sold_per_day")),
            ])
        lines.extend(table(title, header, rows))

    _bucket("Full-AH Underpriced Snipes (potential buys - verify walls & velocity)", "underpriced_snipes")
    _bucket("Full-AH Thin-Supply Resets", "thin_supply_resets")
    _bucket("Full-AH High-Velocity Flips", "high_velocity_flips")
    _bucket("Full-AH Buyout-Wall Traps (AVOID / DO NOT CHASE)", "buyout_wall_traps")
    return lines


def _trap_cell(t) -> str:
    """Trap Shield verdict for a digest cell: ok / warn:code+code / '-' (not checked)."""
    if not isinstance(t, dict) or not t.get("v"):
        return "-"
    codes = [c for c in t.get("codes") or []][:2]
    return t["v"] if t["v"] == "ok" or not codes else f"{t['v']}:{'+'.join(codes)}"


def format_overnight_digest(oc: dict | None, limit: int = 12) -> list[str]:
    """Compact Overnight Buy-Before-Bed (CT) screener digest (pipe tables)."""
    if not isinstance(oc, dict):
        return []
    cands = [r for r in (oc.get("candidates") or [])[:limit] if isinstance(r, dict)]
    rejs = [r for r in (oc.get("rejected") or [])[:5] if isinstance(r, dict) and r.get("item_name")]
    if not cands and not rejs:
        return []
    st = oc.get("stats") or {}
    lines = [
        "\n## Overnight Buy-Before-Bed Screener (Central Time)",
        (
            f"buy {oc.get('buy_window_ct') or '10 PM-2 AM CT'} -> sell {oc.get('sell_window_ct') or 'AM'} | "
            f"bankroll {oc.get('bankroll_g') or 250}g, per-item cap {st.get('per_item_cap_g', '-')}g, "
            f"overnight allocation {st.get('overnight_allocation_g', '-')}g | found={st.get('candidates_found', len(cands))} "
            f"(with hourly cycle data: {st.get('with_cycle_metrics_count', 0)})"
        ),
    ]
    rows = []
    for r in cands:
        rows.append([
            _cell(r.get("item_name"), 36), r.get("item_id"), r.get("category"),
            r.get("buy_max_g"), r.get("relist_target_g"), r.get("suggested_qty"), r.get("max_budget_g"),
            r.get("est_net_profit_g"), pv(r.get("est_net_roi_pct")), r.get("relist_duration") or "8h",
            _abbr_window(r.get("best_sell_window_ct")), r.get("confidence") or "medium",
            nv(r.get("sold_per_day")), pv(r.get("discount_vs_baseline_pct"), False),
            "14d" if r.get("baseline_source") == "14d_median" else "snap",
            pv(r.get("overnight_dip_pct")), "Y" if r.get("fits_overnight_budget") else "N",
            _trap_cell(r.get("trap")),
        ])
    lines.extend(table(
        "Screener candidates (buy<=/relist/budget/net in gold; relist = realistic target after Trap Shield caps)",
        "item|id|cat|buy<=|relist|qty|budget|net|roi%|dur|sell|conf|sold/d|disc%|base|night_vs_day%|fits_budget|trap",
        rows,
    ))
    if rejs:
        lines.append("### Screener-Rejected Overnight Traps")
        for r in rejs:
            lines.append(f"- {r.get('item_name')}: {r.get('reason') or r.get('flag') or 'rejected'}")
    return lines


# Row budget per context: flips first; cooldown crafts are not flips (pure-flip rule), so they get no rows of their own
QUANT_CTX_SHARE = (("overnight", 0.40), ("flip", 0.37), ("craft", 0.13), ("tracked", 0.10))


def _nv_n(v, n, money: bool = True) -> str:
    """Value with its sample count, e.g. '0.45(n7)'; '-' plus the count when the value is unknown."""
    val = gv(v) if money else pv(v)
    return f"{val}(n{n})" if isinstance(n, int) else val


def format_quant_digest(d: dict, limit: int = QUANT_DIGEST_ROWS) -> list[str]:
    """Verified deterministic quant signals (scripts/quant_engine.py) as one compact pipe table."""
    q = d.get("quant") if isinstance(d.get("quant"), dict) else None
    items = (q or {}).get("items") if isinstance((q or {}).get("items"), dict) else None
    if not items:
        return []

    # Row budget per context (overnight & flips first), highest confidence first inside each context
    chosen: list[str] = []
    for ctx, share in QUANT_CTX_SHARE:
        pool = sorted((k for k, r in items.items() if ctx in (r.get("ctx") or []) and k not in chosen),
                      key=lambda k: -(items[k].get("conf") or 0))
        chosen.extend(pool[: max(1, round(limit * share))])
    rows = []
    for iid in chosen[:limit]:
        r = items[iid]
        tr = r.get("trend") or {}
        intr = r.get("intraday") or {}
        rst = r.get("reset") or {}
        tg = r.get("targets") or {}
        liq = r.get("liq") or {}
        slope = f"{pv(tr.get('slope_pct_d'))}(R2 {tr['r2']:.2f})" if isinstance(tr.get("r2"), (int, float)) else f"-(n{tr.get('n', 0)})"
        night = (
            f"{pv(intr.get('late_vs_prime_pct'))}(n{(intr.get('late') or {}).get('n', 0)}/{(intr.get('prime') or {}).get('n', 0)}"
            f"{',day' if 'day' in str((intr.get('prime') or {}).get('label') or '') else ''}{',runs' if intr.get('src') == 'runs' else (',hourly+runs' if intr.get('src') == 'fah_hourly+runs' else '')})"
        )
        reset = f"{pv(rst.get('pct'))}(wk{rst.get('weeks', 0)})"
        agree = r.get("agree") or [0, 0]
        rows.append([
            _cell(r.get("name"), 30), iid, (r.get("strategy") or "-")[:5],
            gv(r.get("cur")), _nv_n(r.get("med14"), r.get("n14")), _nv_n(r.get("med7"), r.get("n7")),
            pv(r.get("pct_vs_med")), r.get("z") if r.get("z") is not None else "-", slope,
            pv((r.get("vol") or {}).get("pct"), False), night, reset, nv(liq.get("score")), nv(liq.get("sold_per_day")),
            gv(tg.get("buy")), gv(tg.get("sell")), gv(tg.get("net")), pv(tg.get("roi_pct")),
            f"{agree[0]}/{agree[1]}", r.get("conf"),
        ])
    strat = (q or {}).get("strategies") or {}
    bits = []
    for name in scorecard.STRATEGIES:
        st = strat.get(name) or {}
        if st.get("calls"):
            wr = f"{st['win_rate_pct']:.0f}%" if isinstance(st.get("win_rate_pct"), (int, float)) else "-"
            roi = pv(st.get("realized_roi_pct"))
            bits.append(f"{name} {wr} ({st.get('hits', 0)}/{st.get('hits', 0) + st.get('misses', 0)}) roi {roi}")
    lines = [
        "\n## VERIFIED QUANT SIGNALS (deterministic; computed from observed snapshots - cite only these)",
        (
            f"history {q.get('history_days', 0)}d daily + {q.get('runs_available', 0)} per-run snapshots. "
            "now=current min buyout; med14/med7=median of daily listing medians (n=days); vs_med%=now vs med14 (else 7d); "
            "z=(now-median)/stdev; slope=log-linear %/day (R2 fit); vol=stdev daily returns %; "
            "night_vs_prime%=10PM-2AM vs 5-10PM CT avg (n=late/prime samples; 'day'=10AM-9PM proxy); "
            "reset%=Tue 9AM CT 24h after vs before (wk=resets); liq=0-100 depth; buy=min(now, sell*0.95/1.10); "
            "sell=min(med7,med14,now median); net=sell*0.95-buy per unit; agree=signals agreeing/available; conf=0-100."
        ),
    ]
    if bits:
        lines.append("Strategy win rates (scorecard hits/(hits+misses), realized graded ROI): " + " | ".join(bits))
    lines.extend(table(
        "Quant evidence (gold; '-' = insufficient data)",
        "item|id|strat|now|med14|med7|vs_med%|z|slope%/d|vol%|night_vs_prime%|reset%|liq|sold/d|buy<=|sell|net/u|roi%|agree|conf",
        rows,
    ))
    return lines


LONG_RUN_ROWS = 16


def format_long_run_digest(d: dict, limit: int = LONG_RUN_ROWS) -> list[str]:
    """Since-launch Forever AH trend stats (scripts/fah_trends.py, in memory as d["fah_trends"]) for the overnight
    candidates, the quant flips/overnight records and the tracked items, as one compact pipe table."""
    tr = d.get("fah_trends") if isinstance(d.get("fah_trends"), dict) else None
    if not tr:
        return []
    ids: list[str] = []
    for c in (d.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance(c, dict):
            ids.append(str(c.get("item_id")))
    items = ((d.get("quant") or {}).get("items")) or {}
    flips = sorted((k for k, r in items.items() if isinstance(r, dict) and r.get("strategy") in ("Flips", "Overnight")),
                   key=lambda k: -(items[k].get("conf") or 0))
    ids += flips + [str(t.get("item_id")) for t in d.get("tracked_items") or [] if isinstance(t, dict)]
    rows, seen = [], set()
    for iid in ids:
        s = tr.get(iid)
        if iid in seen or not isinstance(s, dict):
            continue
        seen.add(iid)
        name = (items.get(iid) or {}).get("name") or next((t.get("name") for t in d.get("tracked_items") or [] if str(t.get("item_id")) == iid), None) \
            or next((c.get("item_name") for c in (d.get("overnight_candidates") or {}).get("candidates") or [] if str(c.get("item_id")) == iid), iid)
        wd = f"{s['wd']['cheap']}<{s['wd']['dear']}" if s.get("wd") else "-"
        ev = (f"crash{s['crash']['pct']:+.0f}%@{s['crash']['d'][5:]}" if s.get("crash") else "") + \
             (f" shift{s['shift']['pct']:+.0f}%@{s['shift']['d'][5:]}" if s.get("shift") else "")
        flag = {"structural_downtrend": "STRUCT", "downtrend": "down"}.get(s.get("flag"), "cheap" if s.get("cheap") else "-")
        rows.append([_cell(name, 28), iid, f"{s['days']}{'(thin)' if s.get('thin') else ''}", gv(s.get("now")), pv(s.get("c7")),
                     pv(s.get("c30")), pv(s.get("call")), nv(s.get("pctl")), gv(s.get("min")), gv(s.get("med")), gv(s.get("max")),
                     pv(s.get("vol"), False), wd, pv(s.get("q7")), ev.strip() or "-", flag])
        if len(rows) >= limit:
            break
    if not rows:
        return []
    return ["\n## LONG-RUN FOREVER AH HISTORY since launch (daily p10; judge 'cheap' against THIS range, not the last week)",
            "pctl=% of days priced <= now; all%=vs first days; flag STRUCT=structural downtrend (hard-blocked, never a dip buy), "
            "down=long-run downtrend (warn), cheap=low in its range and not falling; thin=<14 days (say so); "
            "wd=cheapest<dearest UTC weekday, only when supported; sup7d%=quantity 7d vs prior 21d"] + table(
        "Long-run stats (gold)", "item|id|days|now|7d%|30d%|all%|pctl|min|med|max|vol%/d|wd|sup7d%|event|flag", rows)


def _cycle_rows(d: dict, limit: int) -> list[list]:
    cycles = d.get("cycle_metrics") or {}
    if not cycles:
        return []
    # Overnight candidates & core tracked items first, then by daily volume
    oc_ids = {str(c.get("item_id")) for c in ((d.get("overnight_candidates") or {}).get("candidates") or []) if isinstance(c, dict)}
    tracked_ids = {str(t.get("item_id")) for t in d.get("tracked_items") or [] if isinstance(t, dict)}

    def rank(item):
        iid, cm = item
        return (iid in oc_ids, iid in tracked_ids, cm.get("resolution") == "hour", cm.get("est_daily_volume") or 0)

    rows = []
    for _iid, cm in sorted(cycles.items(), key=rank, reverse=True)[:limit]:
        pvo = cm.get("peak_vs_offpeak") or {}
        ow = cm.get("overnight_window") or {}
        rows.append([
            _cell(cm.get("name"), 32), (cm.get("resolution") or "-")[:1], cm.get("days_covered"),
            gv(cm.get("p25_copper")), gv(cm.get("p50_copper")), gv(cm.get("p75_copper")),
            pv(cm.get("volatility_iqr_pct"), False), pv(cm.get("trend_7d_pct")), pv(cm.get("trend_14d_pct")),
            pv(cm.get("trend_30d_pct")), pv(pvo.get("peak_premium_pct")), pv(pvo.get("reset_vs_midweek_pct")),
            pv(ow.get("late_night_vs_daytime_pct")), nv(cm.get("est_daily_volume")),
            _cell(cm.get("best_buy_window"), 30), _cell(cm.get("best_sell_window"), 30),
        ])
    return rows


def build_summary(
    d: dict,
    max_bytes: int = 18000,
    include_expanded: bool = True,
    include_full_ah: bool = True,
    full_ah_limits: dict[str, int] | None = None,
    include_overnight: bool = True,
    overnight_limit: int = 12,
    cycle_limit: int = 22,
    quant_limit: int = QUANT_DIGEST_ROWS,
) -> str:
    """Compact, fact-only market digest for Gemini (pipe tables, gold units)."""
    lines: list[str] = []
    scan = d.get("market_scan_stats") or {}
    mode = d.get("data_source_mode") or ("bnet_full_ah_hybrid" if (d.get("full_ah") or {}).get("enabled") else "forever_ah_v2")
    lines.append(f"Snapshot: {d.get('as_of_ct') or d.get('as_of')} | realm {d.get('realm')} | mode={mode}")
    lines.append(TABLE_LEGEND)
    lines.extend(trap_filters.prompt_section(d))
    if scan:
        lines.append(
            f"Scan coverage: {scan.get('total_unique_items_scanned', 0)} unique items | "
            f"cycle history items: {scan.get('history_items_count', 0)} ({scan.get('hourly_history_items_count', 0)} hourly)"
        )

    lines.append("\n## Core tracked items (Forever AH; p10 is the realistic unit price)")
    lines.extend(table("Tracked", "item|p10|median|7d%|sold/d|qty", [
        [it.get("name"), gv(it.get("price")), gv(it.get("median_unit")), pv(it.get("change_7d_pct")),
         nv(it.get("sold_per_day")), it.get("quantity")]
        for it in d.get("tracked_items", [])
    ]))

    cds = [f"{cd.get('label')} {gv(cd.get('current_net'))}" for cd in (d.get("cooldown_margins") or {}).values() if isinstance(cd, dict)]
    if cds:  # side note only (pure-flip rule): the 7d series stay on the page, not in the prompt
        lines.append("\n## Cooldown crafts net after 5% cut (side note only: NOT flips, never a pick): " + "; ".join(cds))

    if include_overnight:
        lines.extend(format_overnight_digest(d.get("overnight_candidates"), limit=overnight_limit))

    lines.extend(format_quant_digest(d, limit=quant_limit))
    long_run = format_long_run_digest(d)
    lines.extend(long_run)

    if include_full_ah:
        lines.extend(format_full_ah_digest(d.get("full_ah"), bucket_limits=full_ah_limits))

    if not long_run:  # the long-run table replaces the short series once the full history exists
        lines.append("\n## 7-day daily p10 series (gold, oldest->newest)")
        for _key, h in (d.get("history") or {}).items():
            pts = [p.get("price") for p in h.get("points", []) if p.get("price")]
            if pts:
                lines.append(f"- {h.get('name')}: " + ",".join(gv(p) for p in pts))

    cyc = _cycle_rows(d, cycle_limit)
    if cyc:
        lines.append("\n## 14-30d Cycle & Raid-Night Timing (CT; peak=7PM-1AM, reset=Tue 6AM-12PM vs Wed-Fri, night=10PM-2AM vs 10AM-9PM)")
        lines.extend(table(
            "Cycle metrics (res h=hourly d=daily)",
            "item|res|days|p25|p50|p75|iqr%|7d%|14d%|30d%|peak_prem%|reset_vs_midwk%|night_vs_day%|sold/d|best_buy|best_sell",
            cyc,
        ))

    crafting = d.get("crafting") or {}

    def craft_rows(rows, n):
        out = []
        for r in rows[:n]:
            reag = "; ".join(
                f"{x.get('quantity')}x {x.get('name')}@{gv(x.get('unit_price'))}" for x in r.get("reagents", [])
            )
            out.append([_cell(r.get("recipe_name"), 40), gv(r.get("unit_value")), gv(r.get("cost")),
                        gv(r.get("profit")), nv(r.get("sold_per_day")), _cell(reag, 120)])
        return out

    lines.append("\n## Crafting (net after 5% cut, gold)")
    lines.extend(table("Alchemy (player Alchemy 300)", "recipe|value|cost|net|sold/d|reagents", craft_rows(crafting.get("alchemy", []), 10)))
    lines.extend(table("Tailoring (player Tailoring 240 - verify reqs)", "recipe|value|cost|net|sold/d|reagents", craft_rows(crafting.get("tailoring", []), 8)))

    if include_expanded:
        other = []
        for pk in [k for k in crafting if k not in ("alchemy", "tailoring") and crafting.get(k)][:5]:
            for r in [r for r in (crafting.get(pk) or []) if (r.get("profit") or 0) > 0 and (r.get("sold_per_day") or 0) >= 5][:3]:
                other.append([pk, _cell(r.get("recipe_name"), 40), gv(r.get("unit_value")), gv(r.get("cost")),
                              gv(r.get("profit")), nv(r.get("sold_per_day"))])
        lines.extend(table("Other professions (demand signals for inputs/outputs)", "prof|recipe|value|cost|net|sold/d", other))

    movers = d.get("movers") or {}
    mrows = []
    for label, key in (("24h", "h24"), ("7d", "d7")):
        m = movers.get(key) or {}
        for side in ("risers", "fallers"):
            for r in (m.get(side) or [])[:5]:
                mrows.append([label, side[:-1], _cell(r.get("name"), 36), pv(r.get("median_change_pct")),
                              gv(r.get("median_unit")), nv(r.get("sold_per_day"))])
    if mrows:
        lines.append("\n## Market movers (median price change)")
        lines.extend(table("Movers", "window|side|item|chg%|median|sold/d", mrows))

    deals = d.get("deals") or []
    lines.append("\n## Liquid market deals (buyout below market value, >=10 sold/d)")
    if not deals:
        lines.append("- none passed filters")
    lines.extend(table("Deals", "item|qty|unit|mkt|disc%|est_profit|sold/d|days_to_sell", [
        [_cell(r.get("name"), 36), r.get("quantity"), gv(r.get("unit_buyout")), gv(r.get("market_value")),
         pv(r.get("discount_pct"), False), gv(r.get("sellable_profit")), nv(r.get("sold_per_day")),
         f"{r.get('days_to_sell'):.1f}" if isinstance(r.get("days_to_sell"), (int, float)) else "-"]
        for r in deals[:10]
    ]))

    if include_expanded:
        exp = d.get("expanded_market") or []
        if exp:
            by_cat: dict[str, list[dict]] = {}
            for it in exp:
                by_cat.setdefault(it.get("category") or "other", []).append(it)
            erows = []
            for cat in ("consumables", "enchanting", "elementals", "metals", "cloth_leather", "herbs", "event_mats", "recipes"):
                for it in sorted(by_cat.get(cat) or [], key=lambda x: x.get("sold_per_day") or 0, reverse=True)[:5]:
                    erows.append([cat, _cell(it.get("name"), 36), gv(it.get("price")), gv(it.get("market_value")),
                                  nv(it.get("sold_per_day")), it.get("quantity"), pv(it.get("discount_pct"), False),
                                  pv(it.get("trend_pct"))])
            lines.append("\n## Expanded market highlights (top liquid items per category)")
            lines.extend(table("Expanded", "cat|item|price|mkt|sold/d|qty|disc%|trend%", erows))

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


PURE_FLIP_RULES = """PURE FLIPS ONLY (Dylan's rule; a deterministic post-filter drops anything else)
- top_actions (category "flip"/"timing"), flip_candidates and overnight_buy_before_bed = pure buy-low/sell-high flips:
  buy below the observed median, relist higher. EXCLUDE Mooncloth, every Transmute (Arcanite, Legionite, element
  transmutes) and any other cooldown/profession craft (buy mats -> craft -> sell). The page shows cooldown margins
  in its own side note: never recommend them in top_play_now, capital_plan, tiers, playbook targets (no reagents
  bought for a cooldown), pattern_calls actions or watchouts. Buying a cooldown OUTPUT (e.g. Arcanite Bar) cheap
  and reselling it higher IS a normal flip.
- Each flip needs quant evidence: >=5 days and >=8 obs, sold/d >=20, sell <= med7 (else med14), >=10% ROI and
  >=1g net for the batch after the 5% cut. Cite n, sold/d, median. Fewer picks beat weak ones."""


GROUNDING_RULES = """DATA GROUNDING (mandatory)
- Cite ONLY numbers that appear in MARKET DATA below, or simple arithmetic on them (x0.95 AH cut, qty x price, sums).
- A '-' cell means the value is unknown: say so or skip the item; NEVER invent prices, sold/day, trends or quantities.
- Use exact item names from the data. Gold amounts as e.g. "12.50g".
- VERIFIED QUANT SIGNALS are the factual evidence layer (medians, trend slope, volatility, z-score, intraday
  CT spread, reset momentum, liquidity, buy/sell targets, confidence, strategy win rates). Explain and rank
  plays using ONLY those verified numbers; never invent or adjust a median, slope, spread, sample count,
  target, confidence or win rate. A '-' or a tiny n means insufficient data: say "insufficient data".
- Prefer the quant buy<= / sell targets; if you deviate, justify it with a cited number. In roi_note/reason,
  cite the evidence (e.g. "now 0.29g vs med14 0.45g(n7), night -8.7%(n44/126), conf 64, Flips 65% win")."""


OVERNIGHT_ITEM_SCHEMA = """{{"item_name": str, "item_id": int|null, "buy_max_g": number, "relist_target_g": number,
      "suggested_qty": int, "max_budget_g": number, "est_net_profit_g": number, "relist_duration": "8h"|"24h",
      "best_sell_window_ct": str, "confidence": "high"|"medium", "reason": str}}"""


ANALYSIS_SCHEMA = """{{
  "candidates_screened": int,
  "market_verdict": {{"headline": str, "summary": str, "sentiment": "bullish"|"neutral"|"cautious"|"bearish", "top_play_now": str}},
  "top_actions": [
    {{"title": str, "item_name": str, "category": "flip"|"timing",
      "max_buy": str, "target_sell": str, "expected_profit": str, "batch_size": str, "buy_window": str,
      "sell_window": str, "hold_time": str, "confidence": "high"|"medium"|"low", "roi_note": str}}
  ],
  "rejected_traps": [
    {{"item": str, "candidate_play": str, "rejection_reason": str,
      "risk_flag": "thin_liquidity"|"falling_knife"|"fake_wall"|"margin_after_cut"|"skill_lock"|"overpriced_entry"|"capital_trap"}}
  ],
  "capital_plan": {{"starting_capital": "250g", "reserve_gold": str,
    "allocations": [{{"bucket": str, "amount_gold": str, "play": str, "expected_return": str, "risk": "low"|"medium"|"high"}}],
    "tier_250g": str, "tier_500g": str, "tier_1000g": str, "scale_up_rule": str}},
  "cycle_timing_playbook": [{{"window": str, "phase": "buy"|"sell"|"hold", "targets": str, "rationale": str}}],
  "pattern_calls": [{{"item": str, "pattern": "dip_rebound"|"steady_floor"|"falling_knife"|"breakout"|"range_bound", "signal": str, "action": str}}],
  "flip_candidates": [{{"item": str, "buy_below": str, "target_sell": str, "batch_size": str, "est_margin": str,
      "posting_window": str, "risk": "low"|"medium"|"high", "note": str}}],
  "flip_market_note": str,
  "watchouts": [3-4 str],
  "overnight_buy_before_bed": [
    """ + OVERNIGHT_ITEM_SCHEMA + """
  ],
  "overnight_rejected_traps": [{{"item_name": str, "reason": str}}]
}}"""


AUDIT_CHECKLIST = """ADVERSARIAL AUDIT (apply to every candidate before promoting it)
1. Liquidity: can sold/d absorb the batch within hold_time? Unknown sold/d ('-') = treat as unproven.
2. Fake walls / outliers: is the discount one odd listing or a stacked wall (w5, wall%)?
3. Falling knife / structural downtrend: LONG-RUN flag, 30d/all% or 7d/14d trend sharply down?
4. Real net after 5% AH cut + deposits, worth the capital?
5. Pure flip? Reject cooldown/profession crafts (Mooncloth, transmutes) from every pick list; data-backed target
   (<= med7/med14), known sold/day >= 20, >= 5 days of history, >= 10% ROI and >= 1g net.
6. Capital fit within ~250g (<= ~55g per overnight item, keep a reserve); flips first, never cooldowns.
7. Overnight: late-night dip (10 PM-2 AM CT) -> morning/prime or Tue reset rebound, liquid, low deposit risk.
8. TRAP SHIELD: never promote a HARD-BLOCKED item (supply wall, inflated median anchor, bait/penny listing, stale deal,
   falling knife, illiquid BoE, crafting mirage); size down soft-warned ones. Sell targets = realistic clearing price
   (market value / p10), never the raw listing median."""


SINGLE_PASS_PROMPT_TEMPLATE = """You are a World of Warcraft: Forever gold-making strategist acting as BOTH market screener and
adversarial risk auditor in ONE response. Step 1 (silently): screen the data for 10-15 distinct candidate pure
buy-low/sell-high flips (liquid flips, dip rebounds, weekly/raid-night timing flips), plus overnight buy-before-bed
picks. Step 2: audit every candidate with the checklist, reject traps, and allocate capital
only to the strongest survivors. Output ONLY the audited result.

{rules}

{pure}

{grounding}

PAST SCORECARD TRACK RECORD (learn from hits; do not repeat misses)
{scorecard}

{honest}

MARKET DATA (live Forever AH + Battle.net full-AH, US PvE Alliance us-111)
{summary}

{checklist}

OUTPUT RULES
- "candidates_screened": how many candidate plays you screened in step 1 (10-15).
- 4-6 "top_actions" ranked #1 = highest conviction now; 2-5 "rejected_traps" (what step 1 pitched and why it fails).
- 5-8 vetted "overnight_buy_before_bed" picks (prefer the screener's candidates and its numbers) + overnight traps.
- Up to 5 each of cycle_timing_playbook, pattern_calls, flip_candidates. Strings <= 160 chars.

Respond with STRICT JSON only (no markdown, no prose outside the object):
""" + ANALYSIS_SCHEMA + "\n"


PASS1_PROMPT_TEMPLATE = """You are Pass 1 (Market Screener) in a two-pass World of Warcraft: Forever gold-making engine.
Nominate 10-15 high-potential candidate plays for Pass 2 (the Adversarial Risk Auditor) to stress-test.

{rules}

{pure}

{grounding}

PAST SCORECARD TRACK RECORD
{scorecard}

MARKET DATA (live Forever AH + Battle.net full-AH, US PvE Alliance us-111)
{summary}

INSTRUCTIONS
- 10-15 DISTINCT pure flip candidates (liquid flips, dip rebounds, weekly/raid-night timing flips; no cooldown
  or profession crafts); exact gold numbers (profit AFTER 5% AH cut), batch sizes, CT windows.
- 5-10 Overnight Buy-Before-Bed candidates (liquid consumables/herbs/mats only). Strings <= 160 chars.

Respond with STRICT JSON only:
{{
  "market_overview": str,
  "cycle_observations": [2-4 str],
  "candidates": [
    {{"title": str, "item_name": str, "category": "flip"|"timing",
      "buy_price": str, "sell_price": str, "batch_size": str, "expected_profit": str, "buy_window": str,
      "sell_window": str, "hold_time": str, "reasoning": str, "risk_notes": str}}
  ],
  "overnight_buy_before_bed": [
    """ + OVERNIGHT_ITEM_SCHEMA + """
  ]
}}
"""


PASS2_PROMPT_TEMPLATE = """You are Pass 2 (Adversarial Risk Auditor & Capital Allocator) in a two-pass WoW: Forever gold-making engine.
Stress-test EVERY Pass 1 candidate, reject weak/trap plays, and allocate capital only to the highest-conviction plays.

{rules}

{pure}

{grounding}

PAST SCORECARD TRACK RECORD (pay special attention to misses & expired calls)
{scorecard}

PASS 1 CANDIDATES TO AUDIT
{pass1_json}

RAW MARKET DATA (verify Pass 1's claims against this)
{summary}

{checklist}

Reject 2-5 traps into "rejected_traps"; promote the strongest 4-6 into "top_actions"; 5-8 vetted overnight picks.
"candidates_screened" = number of Pass 1 candidates audited.

Respond with STRICT JSON only (no markdown, no prose outside the object):
""" + ANALYSIS_SCHEMA + "\n"


def single_pass_prompt(data: dict, sc_summary: str) -> str:
    summary = build_summary(
        data,
        max_bytes=SINGLE_PASS_SUMMARY_MAX_BYTES,
        include_expanded=True,
        include_full_ah=True,
        include_overnight=True,
        overnight_limit=12,
    )
    return SINGLE_PASS_PROMPT_TEMPLATE.format(
        rules=FOREVER_RULES, pure=PURE_FLIP_RULES, grounding=GROUNDING_RULES, scorecard=sc_summary, summary=summary,
        checklist=AUDIT_CHECKLIST, honest=honest_backtest_block(),
    )


def honest_backtest_block(table: dict | None = None) -> str:
    """HONEST BACKTEST section of the prompt (<= ~900 bytes) from data/setup_track_record.json: the fair-grade headline
    and the PROVEN setup classes. The page shows only picks of proven classes (build_dashboard.setup_gate, Gemini picks
    included), so the model is told not to sell an unproven setup as a confident buy."""
    t = flip_setups.load_track_record() if table is None else table
    if not t:
        return "HONEST BACKTEST: no track record file yet; no setup is proven, so no pick will show as a confident buy."
    h = t.get("headline") or {}
    w = h.get("window") or {}
    cls = t.get("classes") or {}

    def c(k):
        st = cls.get(k) or {}
        return f"{k} (won {st.get('wins')}/{st.get('n')}, avg {st.get('mean_g') or 0:+.2f}g)"
    proven = [c(k) for k in t.get("proven") or []]
    return "\n".join([
        "HONEST BACKTEST (fair grade: filled at the buy, sold only while the relist was the cheapest listing on 2+ scans/days, "
        "after the 5% cut and deposits)",
        f"- The current pick logic replayed {w.get('first')}..{w.get('last')}: won {h.get('fair_win_pct')}% of {h.get('filled_fair')} "
        f"filled flips, avg {h.get('fair_mean_g')}g per flip (the old touch grade claimed {h.get('touch_win_pct')}%). Flips have no "
        "proven edge unless a setup class below is PROVEN.",
        f"- PROVEN setup classes (category x dip depth vs the 14-day snapshot-low median): {'; '.join(proven) or 'NONE'}. "
        f"Best: {'; '.join(c(k) for k in (t.get('best') or [])[:2]) or '-'}. Worst: {'; '.join(c(k) for k in (t.get('worst') or [])[:2]) or '-'}.",
        f"- Live rules: {t.get('rules_text') or '-'}. Only picks of a proven class reach Tonight's plan / Buy before bed; with none, the page "
        "says \"No confident flips tonight\". Keep confidence low for unproven setups; never call them safe or high conviction.",
    ])


def pass1_prompt(data: dict, sc_summary: str) -> str:
    summary = build_summary(data, max_bytes=PASS1_SUMMARY_MAX_BYTES, include_expanded=True)
    return PASS1_PROMPT_TEMPLATE.format(rules=FOREVER_RULES, pure=PURE_FLIP_RULES, grounding=GROUNDING_RULES,
                                        scorecard=sc_summary, summary=summary)


def pass2_prompt(data: dict, sc_summary: str, p1_result: dict) -> str:
    summary = build_summary(
        data,
        max_bytes=PASS2_SUMMARY_MAX_BYTES,
        include_expanded=False,
        full_ah_limits={"underpriced_snipes": 6, "thin_supply_resets": 5, "high_velocity_flips": 6, "buyout_wall_traps": 6},
        overnight_limit=8,
        cycle_limit=16,
        quant_limit=14,
    )
    return PASS2_PROMPT_TEMPLATE.format(
        rules=FOREVER_RULES,
        pure=PURE_FLIP_RULES,
        grounding=GROUNDING_RULES,
        scorecard=sc_summary,
        pass1_json=json.dumps(p1_result, ensure_ascii=False, separators=(",", ":")),
        summary=summary,
        checklist=AUDIT_CHECKLIST,
    )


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
        dur = "24h" if "24" in dur_raw else ("2h" if dur_raw.strip() == "2h" else "8h")  # no 12h listing in Forever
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


def validate_single(obj: dict) -> dict:
    """Validate a merged screen+audit response; keeps the audited candidate count."""
    clean = validate(obj)
    screened = _parse_int_num(obj.get("candidates_screened")) if isinstance(obj, dict) else None
    if screened is None or not 0 < screened <= 40:
        screened = len(clean["top_actions"]) + len(clean["rejected_traps"])
    clean["candidates_screened"] = screened
    return clean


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


def apply_trap_shield(analysis: dict, data: dict) -> dict:
    """Post-filter: hard-blocked items never survive in top_actions / flip_candidates / overnight_buy_before_bed
    (moved to rejected_traps / overnight_rejected_traps, listed in trap_filtered); then the pure-flip layer
    (scripts/pure_flip.py) removes cooldown crafts and non-flips and drops picks without enough data (history,
    sold/day, a median-backed target, >= 10% ROI and >= 1g net). If no top action survives, deterministic
    data-gated flips (or a single "hold gold" action) keep the brief usable."""
    try:
        trap_filters.filter_analysis(analysis, data)
    except Exception as e:  # noqa: BLE001
        log(f"WARN trap post-filter failed ({sanitize(e)})")
        return analysis
    try:
        pure_flip.apply(analysis, data)
        log(f"pure-flip filter removed {(analysis.get('pure_flip') or {}).get('removed') or {}}")
    except Exception as e:  # noqa: BLE001
        log(f"WARN pure-flip filter failed ({sanitize(e)})")
    if not analysis.get("top_actions"):
        try:
            fb = trap_filters.filter_analysis(build_fallback(data), data)
            analysis["top_actions"] = fb.get("top_actions") or []
            log(f"trap post-filter emptied top_actions; {len(analysis['top_actions'])} rule-based action(s) used instead")
        except (ValueError, TypeError, KeyError) as e:
            log(f"WARN trap post-filter left no top action and no rule-based fallback ({sanitize(e)})")
    return analysis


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


def list_gemini_models(key: str, budget: StepBudget | None = None) -> list[dict]:
    models: list[dict] = []
    token = ""
    limit = min(DISCOVERY_MAX_S, budget.remaining()) if budget else LIST_TIMEOUT
    t0 = budget.now() if budget else time.monotonic()
    for _ in range(LIST_MAX_PAGES):
        left = limit - ((budget.now() if budget else time.monotonic()) - t0)
        if left < 1:
            raise TimeoutError(f"model discovery exceeded {limit:.0f}s")
        query = {"pageSize": "1000"}
        if token:
            query["pageToken"] = token
        req = urllib.request.Request(
            f"{GEMINI_API_BASE}/models?{urllib.parse.urlencode(query)}",
            headers={"x-goog-api-key": key},
            method="GET",
        )
        data = json.loads(http_request(req, min(LIST_TIMEOUT, left)).decode("utf-8"))
        models.extend(m for m in data.get("models") or [] if isinstance(m, dict))
        token = data.get("nextPageToken") or ""
        if not token:
            break
    return models


def strip_model_prefix(name: str) -> str:
    name = name.strip()
    return name[len("models/") :] if name.startswith("models/") else name


def is_dead_model(name: str) -> bool:
    n = strip_model_prefix(str(name or "")).lower()
    return any(n == d or n.startswith(d + "-") for d in DEAD_MODELS)


def is_text_model(name: str) -> bool:
    n = name.lower()
    return n.startswith("gemini") and not any(t in n for t in EXCLUDED_MODEL_TERMS) and not is_dead_model(n)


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
    elif any(t in tokens for t in ("helium", "neon", "carbon", "hydrogen")):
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


def api_candidates(key: str, budget: StepBudget | None = None) -> list[str]:
    override = strip_model_prefix(os.environ.get("GEMINI_MODEL", ""))
    try:
        ranked = rank_models(list_gemini_models(key, budget))
        log(f"discovered {len(ranked)} text model(s); top 10: {', '.join(ranked[:10]) or 'none'}")
        if not ranked:
            ranked = list(STATIC_MODELS)
    except Exception as e:  # noqa: BLE001
        log(f"model discovery failed ({describe_error(e)}); using static priority list")
        ranked = list(STATIC_MODELS)

    ranked = [m for m in ranked if not is_dead_model(m)]
    picks: list[str] = []
    if override and is_dead_model(override):
        log(f"GEMINI_MODEL override {override} is a known-dead model; ignoring")
    elif override:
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


def tuned_enabled(model: str) -> bool:
    return GEMINI_THINKING_LEVEL not in ("", "off", "none", "default") and model not in _TUNED_REJECTED


def generation_config(temperature: float, tuned: bool) -> dict:
    cfg = {"responseMimeType": "application/json", "temperature": temperature}
    if tuned:
        cfg["maxOutputTokens"] = GEMINI_MAX_OUTPUT_TOKENS
        cfg["thinkingConfig"] = {"thinkingLevel": GEMINI_THINKING_LEVEL}
    return cfg


def usage_summary(data: dict) -> dict:
    """Token counts from generateContent usageMetadata (only the fields the API returned)."""
    um = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    keys = (("promptTokenCount", "prompt"), ("candidatesTokenCount", "output"), ("thoughtsTokenCount", "thoughts"),
            ("totalTokenCount", "total"))
    return {short: um[k] for k, short in keys if isinstance(um.get(k), int)}


def call_gemini_api(
    prompt: str, key: str, model: str, temperature: float = 0.4, tuned: bool | None = None,
    budget: StepBudget | None = None, reserve_s: float = 0.0,
) -> str:
    """Call Gemini REST generateContent inside the step budget.

    Each attempt's timeout = min(TUNED_GENERATE_TIMEOUT, or GENERATE_TIMEOUT for the legacy body, budget left -
    reserve_s) and is a hard total bound (http_request); below the model's minimum useful slice the model is given
    up (prompt failover). A 5xx gets one short retry, a timeout none, 403/404/429/400 fail over at once.
    tuned=None -> use the thinking-level/maxOutputTokens body unless disabled or already rejected by this model;
    a 400 or a MAX_TOKENS finish with the tuned body falls back to the legacy body (not counted as a retry, still
    inside the budget, with the legacy slice)."""
    budget = budget or StepBudget(GENERATE_TIMEOUT * (len(TRANSIENT_RETRY_DELAYS) + 2))
    tuned = tuned_enabled(model) if tuned is None else tuned
    url = f"{GEMINI_API_BASE}/models/{urllib.parse.quote(model, safe='.-_')}:generateContent"
    min_slice = MIN_FLASH_ATTEMPT_S if is_flash(model) else MIN_MODEL_ATTEMPT_S

    last_err: Exception | None = None
    attempt = 0
    while attempt <= len(TRANSIENT_RETRY_DELAYS):
        timeout = min(float(TUNED_GENERATE_TIMEOUT if tuned else GENERATE_TIMEOUT), budget.remaining() - reserve_s)
        if timeout < min_slice:
            why = f"step budget: {budget.remaining():.0f}s left ({reserve_s:.0f}s reserved), needs >= {min_slice:.0f}s"
            raise GeminiAPIError(f"{why}; last error: {last_err}" if last_err else why, prompt_failover=True)
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation_config(temperature, tuned),
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        t0 = budget.now()
        try:
            data = json.loads(http_request(req, timeout).decode("utf-8"))
            elapsed = round(budget.now() - t0, 1)
            cand0 = (data.get("candidates") or [{}])[0] or {}
            finish = cand0.get("finishReason")
            usage = usage_summary(data)
            log(
                f"{model} generateContent {elapsed:.1f}s finish={finish or '-'} "
                f"thinking={'level=' + GEMINI_THINKING_LEVEL if tuned else 'model default'} "
                f"maxOutputTokens={GEMINI_MAX_OUTPUT_TOKENS if tuned else 'default'} tokens={usage or 'n/a'}"
            )
            if tuned and finish == "MAX_TOKENS":
                log(f"{model} hit maxOutputTokens with the tuned body; retrying once with the legacy body")
                _TUNED_REJECTED.add(model)
                tuned = False
                continue
            parts = (cand0.get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if not text:
                raise ValueError(f"empty Gemini response: {sanitize(str(data)[:220])}")
            LAST_CALL.clear()
            LAST_CALL.update({
                "model": model, "elapsed_s": elapsed, "finish_reason": finish, "usage": usage,
                "thinking_level": GEMINI_THINKING_LEVEL if tuned else None,
                "max_output_tokens": GEMINI_MAX_OUTPUT_TOKENS if tuned else None,
                "tuned_fallback": model in _TUNED_REJECTED,
            })
            return text
        except urllib.error.HTTPError as e:
            msg = f"{describe_http_error(e)} after {budget.now() - t0:.0f}s"
            if e.code == 400 and tuned:
                log(f"{model} rejected thinkingConfig/maxOutputTokens ({msg}); retrying without them")
                _TUNED_REJECTED.add(model)
                tuned = False
                continue
            if e.code in (403, 429, 404, 400):
                # Prompt failover to next ranked model without burning retry delays
                raise GeminiAPIError(msg, status_code=e.code, prompt_failover=True) from None
            if e.code in TRANSIENT_STATUS and attempt < len(TRANSIENT_RETRY_DELAYS):
                delay = TRANSIENT_RETRY_DELAYS[attempt]
                if budget.remaining() - reserve_s - delay < min_slice:
                    raise GeminiAPIError(f"{msg}; no budget left for a retry", status_code=e.code) from None
                log(f"{model} transient {msg}; retry {attempt + 1}/{len(TRANSIENT_RETRY_DELAYS)} in {delay}s")
                budget.sleep(delay)
                last_err = GeminiAPIError(msg, status_code=e.code)
                attempt += 1
                continue
            raise GeminiAPIError(msg, status_code=e.code) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as e:
            # A model that timed out is overloaded or too slow for this budget: fail over, never retry it
            raise GeminiAPIError(f"timeout/net after {budget.now() - t0:.0f}s ({describe_error(e)})") from None
    raise GeminiAPIError(str(last_err or "request failed"))


def cli_timeout(cap: float, budget: StepBudget) -> float:
    """subprocess.run's timeout is a real total bound (the child is killed); clamp it to the step budget."""
    left = budget.remaining()
    if left < MIN_FLASH_ATTEMPT_S:
        raise TimeoutError(f"step budget: {left:.0f}s left")
    return min(float(cap), left)


def run_cli(cmd: list[str], timeout: float) -> str:
    with tempfile.TemporaryDirectory(prefix="wow-ah-gemini-") as tmp:
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if proc.returncode != 0 and "{" not in proc.stdout:
        raise RuntimeError(f"exit {proc.returncode}: {sanitize(proc.stderr, 240)}")
    return proc.stdout


def find_bin(name: str, preferred: str | None = None) -> str | None:
    if preferred and Path(preferred).is_file() and os.access(preferred, os.X_OK):
        return preferred
    return shutil.which(name)


def run_with_backends(
    prompt: str, candidates: list[str], key: str, validator, stage: str, temperature: float = 0.4,
    budget: StepBudget | None = None,
):
    """Try API candidates first (up to MAX_API_CANDIDATES), then agy CLI, then gemini CLI, all inside `budget`.

    Non-flash models keep FLASH_RESERVE_S in reserve while a flash candidate is still ahead; a model whose usable
    slice is below its minimum is skipped without a request. Models that hit quota (429), a timeout or a 5xx are
    remembered on the budget and not retried by a later stage (two-pass mode)."""
    budget = budget or StepBudget(GEMINI_STEP_BUDGET_S)
    if key:
        for i, model in enumerate(candidates):
            engine = f"{model} (API)"
            if model in budget.failed_models:
                log(f"[{stage}] skipping {engine}: failed earlier in this step")
                continue
            flash_ahead = any(is_flash(m) and m not in budget.failed_models for m in candidates[i + 1:])
            reserve = FLASH_RESERVE_S if flash_ahead and not is_flash(model) else 0.0
            min_slice = MIN_FLASH_ATTEMPT_S if is_flash(model) else MIN_MODEL_ATTEMPT_S
            if budget.remaining() - reserve < min_slice:
                log(f"[{stage}] skipping {engine}: {budget.remaining():.0f}s of the step budget left "
                    f"({reserve:.0f}s reserved for a flash fallback), needs >= {min_slice:.0f}s")
                continue
            try:
                log(f"[{stage}] trying {engine} ({budget.remaining():.0f}s of the step budget left)")
                LAST_CALL.clear()
                raw = call_gemini_api(prompt, key, model, temperature=temperature, budget=budget, reserve_s=reserve)
                try:
                    parsed = validator(extract_json(raw))
                except Exception as e:  # noqa: BLE001
                    if not (LAST_CALL.get("model") == model and LAST_CALL.get("thinking_level")):
                        raise
                    # Low-thinking output did not validate: one legacy-body retry on the preferred model
                    log(f"[{stage}] {engine} tuned output unusable ({describe_error(e)}); retrying with the legacy body")
                    _TUNED_REJECTED.add(model)
                    raw = call_gemini_api(prompt, key, model, temperature=temperature, tuned=False, budget=budget, reserve_s=reserve)
                    parsed = validator(extract_json(raw))
                log(f"[{stage}] succeeded via {engine}")
                if LAST_CALL:
                    CALL_LOG.append({"stage": stage, **LAST_CALL})
                return engine, parsed
            except GeminiAPIError as e:
                tag = "failover" if e.prompt_failover else "failed"
                log(f"[{stage}] {engine} {tag}: {sanitize(e)}")
                if e.status_code not in (400, 404) and not str(e).startswith("step budget"):
                    budget.failed_models.add(model)  # quota / overloaded / timed out: do not come back to it
                continue
            except Exception as e:  # noqa: BLE001
                log(f"[{stage}] {engine} parse/error: {describe_error(e)}")
                continue

    agy = find_bin("agy", "/home/box/.local/bin/agy")
    if agy:
        engine = f"agy · {AGY_MODEL}"
        try:
            log(f"[{stage}] trying {engine}")
            raw = run_cli([agy, "--model", AGY_MODEL, "--dangerously-skip-permissions", f"-p={prompt}"], cli_timeout(180, budget))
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
            raw = run_cli([gem, "--skip-trust", "-p", prompt], cli_timeout(150, budget))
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
    """Rule-based brief when no Gemini backend answers: pure data-gated flips only (pure_flip.flip_actions:
    fitted overnight screener picks, then trap-checked quant flips you can buy now); cooldown crafts are a side
    note on the page, never a top action or a capital-plan priority. Every pick (top actions, deal flips) passes
    the same gate as the post-filter (pure_flip.pick_reason) and the capital-plan buckets name those picks, so the
    brief survives its own post-filter unchanged."""
    look = pure_flip.Lookup(d)
    actions = [_normalize_action(x) | {k: x[k] for k in ("item_id", "ev", "sizing", "src") if k in x}
               for x in pure_flip.flip_actions(d)]
    actions = [x for x in actions if x] or [_normalize_action(dict(pure_flip.HOLD_ACTION)) | {"src": "rule"}]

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
    flips = [x for x in flips if not pure_flip.pick_reason("flip_candidates", dict(x), look)]
    # buckets name the picks themselves (pure_flip fills an empty play with the surviving picks of its kind)
    allocs = pure_flip._clean_allocations(
        [{"bucket": "Overnight flips", "amount_gold": "150g", "play": "", "expected_return": "see the picks", "risk": "medium"},
         {"bucket": "Liquid flips", "amount_gold": "50g", "play": "", "expected_return": "see the picks", "risk": "medium"}],
        [a for a in actions if a.get("item_name")], flips, [], look)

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

    best = actions[0]
    out = validate(
        {
            "market_verdict": {
                "headline": "Rule-based brief: pure data-backed flips, avoid falling knives",
                "summary": "Live Gemini backends were unavailable; this brief is computed directly from the AH data.",
                "sentiment": "neutral",
                "top_play_now": f"{best['title']}: {best['expected_profit']}" if best.get("item_name") else best["title"],
            },
            "top_actions": actions[:5],
            "rejected_traps": rejected[:5],
            "capital_plan": {
                "starting_capital": "250g",
                "reserve_gold": "50g (repairs, deposits, surprise dips)",
                "allocations": allocs,
                "tier_250g": "Pure flips only, one batch per item (<= 22% of bankroll); keep 50g reserve.",
                "tier_500g": "Scale flip batches with liquidity (<= 25% of a day's sales overnight).",
                "tier_1000g": "Keep 20% reserve; diversify flips across raid consumables, enchanting mats, and Wed-Fri dip buys.",
                "scale_up_rule": "At 500g: bigger flip batches where sold/day allows. At 1,000g+: keep 20% reserve and add multi-category dip buying.",
            },
            "cycle_timing_playbook": [
                {"window": "Wed-Fri (off-peak)", "phase": "buy", "targets": "Herbs, enchanting mats, raid mats", "rationale": "Post-reset raiders are stocked; sellers undercut for liquidity."},
                {"window": "10 PM - 2 AM CT", "phase": "buy", "targets": "Data-gated overnight dips", "rationale": "Late-night undercuts; relist into morning/prime."},
                {"window": "Mon 7 PM - Tue 1 AM CT", "phase": "sell", "targets": "Flasks, elixirs, raid consumables", "rationale": "Peak Americas raid prep window before Tuesday 9 AM CT reset."},
            ],
            "pattern_calls": calls,
            "flip_candidates": flips,
            "flip_market_note": "Deals filtered to >= 10 sold/day and 10-80% below market value." if flips else "No liquid deals passed filters.",
            "watchouts": [
                "Herb/flask prices remain volatile after nerfs; never stockpile falling knives.",
                "Peak undercut wars (7 PM - 1 AM CT): cancel/relist selectively rather than dumping below cost.",
                "A flip needs history, sold/day and a target at or below the observed median; skip anything without them.",
            ],
        }
    )
    for a, src in zip(out["top_actions"], actions):  # validate() keeps only the schema fields
        a.update({k: src[k] for k in ("item_id", "ev", "sizing", "src") if k in src})
    return out


# --------------------------------------------------------------------------- main


def write(obj: dict) -> None:
    OUT_PATH.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


BACKTEST_WAIT_S = 60.0  # the daily refresh (~25-30 s) runs while Gemini thinks; never wait past this from its start


def start_backtest_refresh():
    """Start `flip_backtest.py --daily` in the background (overlaps the Gemini call; it exits at once unless a new data
    day or new rules make data/flip_backtest.json + data/setup_track_record.json due). Only in the workflow
    (GITHUB_ACTIONS=true) or with FAHD_BACKTEST_REFRESH=1, and only on the repo's own data files. Returns
    (process, start time) or None; never raises."""
    on = os.environ.get("FAHD_BACKTEST_REFRESH", "1" if os.environ.get("GITHUB_ACTIONS") == "true" else "0").strip() == "1"
    if not on or LATEST_PATH != ROOT / "data" / "latest.json":
        return None
    try:
        proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "flip_backtest.py"), "--daily"], cwd=str(ROOT),
                                stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        log("backtest refresh started in the background (flip_backtest.py --daily)")
        return proc, time.monotonic()
    except OSError as e:
        log(f"WARN backtest refresh not started ({sanitize(e)}); the committed track record is used")
        return None


def finish_backtest_refresh(h) -> None:
    """Wait for the background refresh up to BACKTEST_WAIT_S from its start, else stop it: its files are written
    atomically, so a stopped refresh leaves the committed ones in place. Never raises."""
    if not h:
        return
    proc, t0 = h
    try:
        rc = proc.wait(timeout=max(1.0, BACKTEST_WAIT_S - (time.monotonic() - t0)))
        log(f"[phase] backtest refresh: exit {rc} after {time.monotonic() - t0:.1f}s (overlapped with the Gemini call)")
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        log(f"WARN backtest refresh stopped after {BACKTEST_WAIT_S:.0f}s; the committed track record is kept")
    except Exception as e:  # noqa: BLE001
        log(f"WARN backtest refresh: {sanitize(e)}")


def _sentiment_step() -> None:
    try:
        # Community & future sentiment (scripts/sentiment.py): at most one grounded Gemini call a day; never fails the step
        import sentiment
        sentiment.run_step()
    except Exception as e:  # noqa: BLE001
        log(f"WARN sentiment step failed ({sanitize(e)})")


def main() -> int:
    budget = StepBudget(GEMINI_STEP_BUDGET_S)  # one wall-clock budget for discovery, all calls and CLI fallbacks
    try:
        data = json.loads(LATEST_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log(f"ERROR cannot read {LATEST_PATH}: {sanitize(e)}")
        return 1

    # Step 0: Load & grade prior scorecard calls against fresh latest.json
    sc = scorecard.initialize_if_missing(SCORECARD_PATH, LATEST_PATH, OUT_PATH)
    newly_graded = scorecard.grade_open_calls(sc, data)
    scorecard.save_scorecard(sc, SCORECARD_PATH)
    bt_refresh = start_backtest_refresh()  # after the scorecard is saved: the replay reads it
    sc_summary = scorecard.format_summary_for_prompt(sc)
    log(f"scorecard graded={newly_graded} summary: {sanitize(sc_summary, 180)}")
    try:
        # Snapshots from before Wave 3 lack it; refresh the track-record term with the just-graded scorecard
        data["quant"] = quant_engine.refresh_track_record(quant_engine.ensure_quant(data, sc=sc), sc)
    except Exception as e:  # noqa: BLE001
        log(f"WARN quant signals unavailable for the prompt ({sanitize(e)})")
    try:
        # Fetch-step audit block, or computed in memory for older snapshots (deals/overnight filtered in `data`)
        ts = trap_filters.ensure_trap_shield(data)
        log(f"trap shield: blocked={ts.get('blocked_count')} warned={ts.get('warned_count')} ({ts.get('mode')})")
        # long Forever AH history (none until the backfill ran): trend stats for the prompt, structural-downtrend
        # blocks / warnings and long-run quant signals (in memory, like the rest of this block)
        trends = fah_trends.load_trends(LATEST_PATH.parent)
        if trends:
            data["fah_trends"] = trends
            log(f"long-run trends ({len(trends)} items): {fah_trends.apply(data, trends)}")
        # pure flips only: cooldown crafts and overnight picks without enough data leave the screener list
        log(f"pure-flip data gate (overnight): {pure_flip.finalize(data)}")
    except Exception as e:  # noqa: BLE001
        log(f"WARN trap shield unavailable for the prompt ({sanitize(e)})")

    key = os.environ.get("GEMINI_API_KEY", "").strip()
    candidates = api_candidates(key, budget) if key else []
    two_pass_mode = os.environ.get("GEMINI_TWO_PASS", "").strip().lower() in ("1", "true", "yes")

    final_analysis = None
    pass1_model = "none"
    pass2_model = "none"
    two_pass_completed = False
    candidates_screened = 0
    status = "fallback"
    engine = "rule-based"
    overnight_source = "heuristic"
    analysis_mode = "two_pass" if two_pass_mode else "single_pass_audit"
    t_start = time.monotonic()
    CALL_LOG.clear()

    if not two_pass_mode:
        # One merged screen + adversarial-audit call (same output schema as Pass 2)
        prompt = single_pass_prompt(data, sc_summary)
        log(f"single-pass prompt {len(prompt.encode('utf-8'))} bytes")
        sp_engine, sp_result = run_with_backends(prompt, candidates, key, validate_single, stage="screen+audit", temperature=0.35, budget=budget)
        if sp_result:
            candidates_screened = int(sp_result.pop("candidates_screened", 0) or 0)
            final_analysis = sp_result
            pass1_model = pass2_model = engine = sp_engine
            status = "live"
            overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="gemini")
    else:
        p1_prompt = pass1_prompt(data, sc_summary)
        log(f"Pass 1 prompt {len(p1_prompt.encode('utf-8'))} bytes")
        p1_engine, p1_result = run_with_backends(p1_prompt, candidates, key, validate_pass1, stage="pass1", temperature=0.5, budget=budget)
        pass1_model = p1_engine or "none"
        if p1_result:
            candidates_screened = len(p1_result["candidates"])
            p2_prompt = pass2_prompt(data, sc_summary, p1_result)
            log(f"Pass 2 prompt {len(p2_prompt.encode('utf-8'))} bytes ({candidates_screened} candidates)")
            p2_engine, p2_result = run_with_backends(p2_prompt, candidates, key, validate, stage="pass2", temperature=0.3, budget=budget)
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
                status = "live"
                engine = f"{pass1_model} (Pass 1 only)"
                overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="gemini")
    log(
        f"[phase] gemini ({analysis_mode}): {time.monotonic() - t_start:.1f}s "
        f"(step budget {budget.elapsed():.0f}s of {budget.total_s:.0f}s used)"
    )
    for c in CALL_LOG:
        u = c.get("usage") or {}
        log(
            f"[phase] gemini call {c['stage']}: {c['model']} {c['elapsed_s']:.1f}s thinking="
            f"{c.get('thinking_level') or 'model default'}{' (tuned body rejected -> legacy)' if c.get('tuned_fallback') else ''} "
            f"prompt={u.get('prompt', '-')} output={u.get('output', '-')} thoughts={u.get('thoughts', '-')} total={u.get('total', '-')} tokens"
        )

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
                out = apply_trap_shield(out, data)
                write(out)
                log(f"all backends failed; preserved prior brief (cached, overnight_source={overnight_source})")
                _sentiment_step()
                return 0
            except ValueError as e:
                log(f"prior brief unusable: {sanitize(e)}")

        final_analysis = build_fallback(data)
        overnight_source = _apply_overnight_fallback(final_analysis, data, preferred_source="heuristic")
        pass1_model = "rule-based"
        pass2_model = "rule-based"
        status = "fallback"
        engine = "rule-based"

    final_analysis = apply_trap_shield(final_analysis, data)
    now = datetime.now(timezone.utc)
    out = {
        "status": status,
        "engine": engine,
        "pass1_model": pass1_model,
        "pass2_model": pass2_model,
        "two_pass_completed": two_pass_completed,
        "analysis_mode": analysis_mode,
        "candidates_screened": candidates_screened,
        "traps_rejected": len(final_analysis.get("rejected_traps") or []),
        "overnight_source": overnight_source,
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
        **final_analysis,
    }
    if status == "live" and CALL_LOG:
        out["gemini_calls"] = [dict(c) for c in CALL_LOG]

    finish_backtest_refresh(bt_refresh)  # before the scorecard is rewritten: the replay may still be reading it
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
    _sentiment_step()
    log(
        f"wrote {_display_path(OUT_PATH)} status={status} two_pass={two_pass_completed} "
        f"pass1={pass1_model} pass2={pass2_model} screened={candidates_screened} traps={out['traps_rejected']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
