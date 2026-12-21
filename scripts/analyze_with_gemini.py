#!/usr/bin/env python3
"""Turn data/latest.json into an actionable gold-making brief via Gemini.

Backends, tried in order:
  1. Gemini REST API (env GEMINI_API_KEY). Text models are discovered via
     models.list and ranked; the top few are tried in turn. Env GEMINI_MODEL
     (optional) is tried first. A static list is used if discovery fails.
  2. `agy` CLI ("Gemini Helium (Medium)")
  3. `gemini` CLI

If every backend fails, a previous live/cached brief is preserved (status
"cached"); otherwise a rule-based brief built from the data is written
(status "fallback"). Output: data/gemini_analysis.json. Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
LATEST_PATH = ROOT / "data" / "latest.json"
OUT_PATH = ROOT / "data" / "gemini_analysis.json"
CT = ZoneInfo("America/Chicago")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
LIST_TIMEOUT = 30
GENERATE_TIMEOUT = 120
LIST_MAX_PAGES = 5
MAX_API_CANDIDATES = 3
# Used only when model discovery fails; tried in this order.
STATIC_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"]
# Substrings that mark models unsuitable for a plain text-JSON generateContent call.
EXCLUDED_MODEL_TERMS = (
    "tts", "image", "embedding", "embed", "audio", "live", "native", "dialog", "transcribe",
    "translate", "robotics", "computer-use", "vision", "veo", "imagen", "gemma", "learnlm",
    "aqa", "omni", "duplex", "exp", "research", "customtools",
)
# "thinking" only disqualifies realtime variants; those already match "live"/"audio" above,
# so plain text models with a -thinking suffix stay eligible.
# Known deprecated / shut-down models: ranked below everything stable.
DEPRECATED_MODELS = {"gemini-4-argon", "gemini-2.5-flash"}
# Gemini 4 family uses element names (e.g. gemini-helium, gemini-4-neon). Lower = preferred;
# helium is the balanced default (same family agy uses), unknown elements rank after these.
GEN4_ELEMENT_RANK = {"helium": 0, "neon": 1, "carbon": 2, "hydrogen": 2, "argon": 3}
AGY_MODEL = "Gemini Helium (Medium)"
SUMMARY_MAX_BYTES = 9000

ANALYSIS_KEYS = [
    "market_verdict",
    "top_actions",
    "capital_plan",
    "pattern_calls",
    "flip_candidates",
    "flip_market_note",
    "watchouts",
]
SENTIMENTS = {"bullish", "neutral", "cautious", "bearish"}
CATEGORIES = {"cooldown", "craft", "flip", "timing", "farm"}
PATTERNS = {"dip_rebound", "steady_floor", "falling_knife", "breakout", "range_bound"}
RISKS = {"low", "medium", "high"}


def log(msg: str) -> None:
    print(f"[gemini] {msg}", file=sys.stderr, flush=True)


def sanitize(text, limit: int = 300) -> str:
    """Single-line, truncated message with any API key redacted."""
    s = str(text)
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        s = s.replace(key, "[REDACTED]")
    s = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[REDACTED]", s)
    s = re.sub(r"(?i)(key=)[^&\s\"']+", r"\1[REDACTED]", s)
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit] + "..."


def describe_http_error(e: urllib.error.HTTPError) -> str:
    """HTTP status plus Google's error.status / error.message, if the body is JSON."""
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
            parts.append(str(err["message"]))
    except (ValueError, AttributeError):
        if e.reason:
            parts.append(str(e.reason))
    return sanitize(": ".join(parts) if len(parts) > 1 else parts[0])


def describe_error(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return describe_http_error(e)
    return sanitize(f"{type(e).__name__}: {e}")


class GeminiAPIError(RuntimeError):
    pass


# --------------------------------------------------------------------------- formatting


def g(copper) -> str:
    """Copper -> compact gold string, e.g. 38.25g."""
    if not isinstance(copper, (int, float)):
        return "n/a"
    return f"{copper / 10000:.2f}g"


def pct(v) -> str:
    return f"{v:+.1f}%" if isinstance(v, (int, float)) else "n/a"


def spd(v) -> str:
    return f"{v:.0f}/d" if isinstance(v, (int, float)) else "n/a"


# --------------------------------------------------------------------------- summary


def build_summary(d: dict) -> str:
    lines: list[str] = []
    lines.append(f"Snapshot: {d.get('as_of_ct') or d.get('as_of')} | realm {d.get('realm')} | prices in gold, p10 unit unless noted")

    lines.append("\n## Tracked prices (p10 | median | 7d change | sold/day | listed qty)")
    for it in d.get("tracked_items", []):
        lines.append(
            f"- {it.get('name')}: {g(it.get('price'))} | med {g(it.get('median_unit'))} | 7d {pct(it.get('change_7d_pct'))}"
            f" | {spd(it.get('sold_per_day'))} | qty {it.get('quantity')}"
        )

    lines.append("\n## 7-day daily p10 series (oldest->newest, gold)")
    for key, h in (d.get("history") or {}).items():
        pts = [p.get("price") for p in h.get("points", []) if p.get("price")]
        if pts:
            lines.append(f"- {h.get('name')}: " + ", ".join(f"{p / 10000:.2f}" for p in pts))

    lines.append("\n## Cooldown net margins after 5% AH cut (daily series, gold; current)")
    for cd in (d.get("cooldown_margins") or {}).values():
        series = ", ".join(f"{s['net'] / 10000:.1f}" for s in cd.get("series", []))
        lines.append(f"- {cd.get('label')} [{cd.get('formula')}]: now {g(cd.get('current_net'))}; 7d: {series}")

    def craft_lines(rows, n):
        for r in rows[:n]:
            reag = "; ".join(f"{x.get('quantity')}x {x.get('name')} @{g(x.get('unit_price'))}" for x in r.get("reagents", []))
            lines.append(
                f"- {r.get('recipe_name')} ({r.get('category')}): value {g(r.get('unit_value'))}, cost {g(r.get('cost'))},"
                f" net {g(r.get('profit'))}, sells {spd(r.get('sold_per_day'))} | {reag}"
            )

    crafting = d.get("crafting") or {}
    lines.append("\n## Top Alchemy crafts (net already after 5% cut)")
    craft_lines(crafting.get("alchemy", []), 12)
    lines.append("\n## Top Tailoring crafts (net already after 5% cut)")
    craft_lines(crafting.get("tailoring", []), 10)

    movers = d.get("movers") or {}
    for label, key in (("24h", "h24"), ("7d", "d7")):
        m = movers.get(key) or {}
        for side in ("risers", "fallers"):
            rows = (m.get(side) or [])[:5]
            if rows:
                lines.append(f"\n## {label} {side} (median change, now median, sold/day)")
                for r in rows:
                    lines.append(f"- {r.get('name')}: {pct(r.get('median_change_pct'))}, {g(r.get('median_unit'))}, {spd(r.get('sold_per_day'))}")

    deals = d.get("deals") or []
    lines.append("\n## Liquid market deals (buyout below market value, >=10 sold/day)")
    if not deals:
        lines.append("- none passed filters")
    for r in deals[:12]:
        lines.append(
            f"- {r.get('name')} x{r.get('quantity')}: unit {g(r.get('unit_buyout'))} vs mkt {g(r.get('market_value'))}"
            f" ({r.get('discount_pct')}% off), est profit {g(r.get('sellable_profit'))}, {spd(r.get('sold_per_day'))},"
            f" ~{(r.get('days_to_sell') or 0):.1f}d to sell"
        )

    text = "\n".join(lines)
    while len(text.encode("utf-8")) > SUMMARY_MAX_BYTES and len(lines) > 20:
        lines.pop(-1)  # trim from the least important tail (deals/movers)
        text = "\n".join(lines)
    return text


PROMPT_TEMPLATE = """You are an aggressive but disciplined World of Warcraft: Forever gold-making strategist.
Your ONLY job: help Dylan make a lot of gold, fast, without getting trapped in falling knives.

PLAYER PROFILE
- Realm: US PvE Alliance (us-111). Alchemy 300, Tailoring 240.
- ~250g liquid capital today. Goal: grow to 900g+ quickly, then keep compounding.
- 5% AH cut on every sale. Crafting "net" figures below are already after the cut; cooldown margins are too.
- Recent Blizzard herb/consumable nerfs have made herb and flask prices volatile; be skeptical of steady declines.
- Recipe skill requirements matter: only call a craft a current play if Tailoring 240 / Alchemy 300 can make it;
  otherwise frame it as a skill-up target.
- NA weekly raid reset is Tuesday 9:00 AM CT. Peak Americas AH sales are 7 PM - 1 AM CT.
  Best raid-prep sell window: Monday evening through Tuesday. Buy dips mid-week (Wed-Fri) when raiders are stocked.

VERIFIED WoW: FOREVER RULES (these differ from Classic Era; they override anything you remember)
1. Mooncloth requires ONLY Tailoring 230 in WoW: Forever (NOT 250). Dylan is Tailoring 240, so Mooncloth is
   ALREADY UNLOCKED. It costs 2 Felcloth and has a 95-hour cooldown (~4 days). NEVER tell Dylan to level
   Tailoring to 250 to unlock Mooncloth.
2. Transmute: Arcanite and Transmute: Legionite share ONE 47-hour cooldown (~2 days), NOT a 24-hour daily
   cooldown. Only one of the two can be done per cooldown; pick the higher-margin transmute.
3. There are NO Alchemy specializations and NO craft procs in WoW: Forever. Never assume extra output per craft.
4. Faction AH cut is 5%. NA weekly raid reset is Tuesday 9:00 AM CT.
Size cooldown profits and reagent buys per cooldown cycle using these timers, not per day.

MARKET DATA (live, Forever AH)
{summary}

INSTRUCTIONS
- Be concrete: exact gold prices (e.g. "buy Felcloth <= 1.05g"), exact batch sizes, exact posting windows.
- Every expected profit must be after the 5% AH cut and sized to fit ~250g capital.
- Prefer liquid items (high sold/day). Avoid items whose 7d series falls every day (falling knives) unless the
  play is a quick flip with a hard stop.
- Keep strings short and scannable (<= 200 chars each).

Respond with STRICT JSON only (no markdown, no prose outside the object) using exactly these keys:
{{
  "market_verdict": {{"headline": str, "summary": str, "sentiment": "bullish"|"neutral"|"cautious"|"bearish", "top_play_now": str}},
  "top_actions": [3-5 of {{"title": str, "category": "cooldown"|"craft"|"flip"|"timing"|"farm", "buy_target": str,
                   "sell_target": str, "expected_profit": str, "batch_size": str, "posting_window": str, "roi_note": str}}],
  "capital_plan": {{"starting_capital": "250g", "reserve_gold": str,
                   "allocations": [3-4 of {{"bucket": str, "amount_gold": str, "play": str, "expected_return": str, "risk": "low"|"medium"|"high"}}],
                   "scale_up_rule": str (what to change at 500g and at 1,000g+)}},
  "pattern_calls": [3-5 of {{"item": str, "pattern": "dip_rebound"|"steady_floor"|"falling_knife"|"breakout"|"range_bound", "signal": str, "action": str}}],
  "flip_candidates": [0-5 of {{"item": str, "buy_below": str, "target_sell": str, "batch_size": str, "est_margin": str,
                      "posting_window": str, "risk": "low"|"medium"|"high", "note": str}}],
  "flip_market_note": str,
  "watchouts": [2-3 str]
}}
"""


def build_prompt(d: dict) -> str:
    return PROMPT_TEMPLATE.format(summary=build_summary(d))


# --------------------------------------------------------------------------- parsing & validation


def extract_json(text: str) -> dict:
    """Strip code fences / surrounding prose and parse the outermost JSON object."""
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


def validate(a: dict) -> dict:
    """Check required keys/types; normalise enums. Raises ValueError if unusable."""
    if not isinstance(a, dict):
        raise ValueError("analysis is not an object")
    missing = [k for k in ANALYSIS_KEYS if k not in a]
    if missing:
        raise ValueError(f"missing keys: {missing}")

    mv = a["market_verdict"]
    if not isinstance(mv, dict) or not all(_s(mv.get(k)) for k in ("headline", "summary", "top_play_now")):
        raise ValueError("market_verdict incomplete")
    sentiment = _s(mv.get("sentiment")).lower()
    mv["sentiment"] = sentiment if sentiment in SENTIMENTS else "neutral"

    actions = a["top_actions"]
    if not isinstance(actions, list) or not actions:
        raise ValueError("top_actions empty")
    fields = ("title", "category", "buy_target", "sell_target", "expected_profit", "batch_size", "posting_window", "roi_note")
    a["top_actions"] = [{f: _s(x.get(f)) for f in fields} for x in actions[:5] if isinstance(x, dict) and _s(x.get("title"))]
    for x in a["top_actions"]:
        x["category"] = x["category"].lower() if x["category"].lower() in CATEGORIES else "craft"
    if not a["top_actions"]:
        raise ValueError("top_actions has no valid entries")

    cp = a["capital_plan"]
    if not isinstance(cp, dict) or not isinstance(cp.get("allocations"), list) or not cp["allocations"]:
        raise ValueError("capital_plan incomplete")
    cp["starting_capital"] = _s(cp.get("starting_capital")) or "250g"
    cp["reserve_gold"] = _s(cp.get("reserve_gold"))
    cp["scale_up_rule"] = _s(cp.get("scale_up_rule"))
    cp["allocations"] = [
        {
            "bucket": _s(x.get("bucket")),
            "amount_gold": _s(x.get("amount_gold")),
            "play": _s(x.get("play")),
            "expected_return": _s(x.get("expected_return")),
            "risk": _s(x.get("risk")).lower() if _s(x.get("risk")).lower() in RISKS else "medium",
        }
        for x in cp["allocations"][:4]
        if isinstance(x, dict)
    ]

    a["pattern_calls"] = [
        {
            "item": _s(x.get("item")),
            "pattern": _s(x.get("pattern")).lower() if _s(x.get("pattern")).lower() in PATTERNS else "range_bound",
            "signal": _s(x.get("signal")),
            "action": _s(x.get("action")),
        }
        for x in (a["pattern_calls"] if isinstance(a["pattern_calls"], list) else [])[:5]
        if isinstance(x, dict) and _s(x.get("item"))
    ]
    ffields = ("item", "buy_below", "target_sell", "batch_size", "est_margin", "posting_window", "risk", "note")
    a["flip_candidates"] = [
        {f: _s(x.get(f)) for f in ffields}
        for x in (a["flip_candidates"] if isinstance(a["flip_candidates"], list) else [])[:5]
        if isinstance(x, dict) and _s(x.get("item"))
    ]
    for x in a["flip_candidates"]:
        x["risk"] = x["risk"].lower() if x["risk"].lower() in RISKS else "medium"
    a["flip_market_note"] = _s(a["flip_market_note"])
    a["watchouts"] = [_s(w) for w in (a["watchouts"] if isinstance(a["watchouts"], list) else []) if _s(w)][:3]
    return {k: a[k] for k in ANALYSIS_KEYS}


# --------------------------------------------------------------------------- backends


def list_gemini_models(key: str) -> list[dict]:
    """models.list across pages; key goes only in the x-goog-api-key header."""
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
    """Sort key: stable > preview > deprecated, then generation family
    (3.x > 2.5 > Gemini 4 > older/unversioned), newest first, then flash > pro > flash-lite,
    with plain models just ahead of their -thinking variants.

    Gemini 4 ranks after 3.x/2.5 because it is not offered on the free tier."""
    name = m["name"].lower()
    desc = f"{m.get('displayName') or ''} {m.get('description') or ''}".lower()
    tokens = name.split("-")

    if name in DEPRECATED_MODELS or "deprecat" in desc:
        stability = 2
    elif "preview" in name or "preview" in desc:
        stability = 1
    else:
        stability = 0

    element = next((t for t in tokens if t in GEN4_ELEMENT_RANK), None)
    num = re.match(r"gemini-(\d+(?:\.\d+)?)(?:-|$)", name)
    if num:
        gen = float(num.group(1))
    elif element or (len(tokens) > 1 and tokens[1] not in ("flash", "pro", "ultra", "nano", "lite")):
        gen = 4.0  # element-named Gemini 4 family, e.g. gemini-helium
    else:
        gen = 0.0  # unversioned aliases like gemini-flash-latest

    if 3.0 <= gen < 4.0:
        family = 0
    elif gen == 2.5:
        family = 1
    elif 4.0 <= gen < 5.0:
        family = 2
    else:
        family = 3  # older numbered models, then unversioned aliases (gen 0)

    if family == 2 and element:
        tier = GEN4_ELEMENT_RANK[element]
    elif "lite" in tokens:
        tier = 2
    elif "flash" in tokens:
        tier = 0
    elif "pro" in tokens or "ultra" in tokens:
        tier = 1
    else:
        tier = 3

    thinking = 1 if "thinking" in tokens else 0
    alias = 1 if "latest" in tokens else 0
    version = tuple(-int(x) for x in re.findall(r"\d+", str(m.get("version") or "")))
    return (stability, family, -gen, tier, thinking, alias, version, name)


def rank_models(models: list[dict]) -> list[str]:
    usable: dict[str, dict] = {}
    for m in models:
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        name = strip_model_prefix(str(m.get("name") or ""))
        if name and is_text_model(name):
            usable[name] = {**m, "name": name}
    return [m["name"] for m in sorted(usable.values(), key=model_rank_key)]


def base_model(name: str) -> str:
    """Model name without variant suffixes (thinking/latest/preview/dates), e.g.
    gemini-3.8-flash-thinking and gemini-3.8-flash-preview-09-2025 -> gemini-3.8-flash."""
    tokens = name.lower().split("-")
    return "-".join(
        t for i, t in enumerate(tokens)
        if t not in ("thinking", "latest", "preview") and not (i >= 2 and t.isdigit())
    )


def pick_diverse(ranked: list[str], n: int, exclude: str = "") -> list[str]:
    """Top n of ranked, preferring one model per base; fills with the rest in rank order."""
    pool = [m for m in ranked if m != exclude]
    seen = {base_model(exclude)} if exclude else set()
    picks = []
    for m in pool:
        if len(picks) < n and base_model(m) not in seen:
            picks.append(m)
            seen.add(base_model(m))
    return picks + [m for m in pool if m not in picks][: n - len(picks)]


def api_candidates(key: str) -> list[str]:
    override = strip_model_prefix(os.environ.get("GEMINI_MODEL", ""))
    try:
        ranked = rank_models(list_gemini_models(key))
        log(f"discovered {len(ranked)} text model(s), ranked: {', '.join(ranked) or 'none'}")
        if not ranked:
            log(f"no usable models discovered; using static list: {', '.join(STATIC_MODELS)}")
            ranked = list(STATIC_MODELS)
    except Exception as e:  # noqa: BLE001
        log(f"model discovery failed ({describe_error(e)}); using static list: {', '.join(STATIC_MODELS)}")
        ranked = list(STATIC_MODELS)
    picks = pick_diverse(ranked, MAX_API_CANDIDATES, exclude=override)
    if override:
        log(f"GEMINI_MODEL override: {override}")
        picks.insert(0, override)
    log(f"will try: {', '.join(picks)}")
    return picks


def call_gemini_api(prompt: str, key: str, model: str) -> str:
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.5},
    }
    req = urllib.request.Request(
        f"{GEMINI_API_BASE}/models/{urllib.parse.quote(model, safe='.-_')}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=GENERATE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise GeminiAPIError(describe_http_error(e)) from None
    parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
    text = "".join(p.get("text", "") for p in parts)
    if not text:
        raise ValueError(f"empty Gemini response: {str(data)[:300]}")
    return text


def run_cli(cmd: list[str], timeout: int) -> str:
    # Run in a throwaway directory so an agentic CLI can never touch the repo.
    with tempfile.TemporaryDirectory(prefix="wow-ah-gemini-") as tmp:
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if proc.returncode != 0 and "{" not in proc.stdout:
        raise RuntimeError(f"exit {proc.returncode}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def find_bin(name: str, preferred: str | None = None) -> str | None:
    if preferred and Path(preferred).is_file() and os.access(preferred, os.X_OK):
        return preferred
    return shutil.which(name)


def backends(prompt: str):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        for model in api_candidates(key):
            yield f"{model} (API)", lambda model=model: call_gemini_api(prompt, key, model)
    agy = find_bin("agy", "/home/box/.local/bin/agy")
    if agy:
        yield f"agy · {AGY_MODEL}", lambda: run_cli(
            [agy, "--model", AGY_MODEL, "--dangerously-skip-permissions", f"-p={prompt}"], 180
        )
    gem = find_bin("gemini")
    if gem:
        yield "gemini-cli", lambda: run_cli([gem, "--skip-trust", "-p", prompt], 120)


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
    falling_streak = all(b <= a for a, b in zip(prices[-4:], prices[-3:]))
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
        ("mooncloth", "Mooncloth cooldown", "2x Felcloth <= " + gold_str((price("felcloth") or 0) * 1.05), "mooncloth"),
        ("arcanite", "Transmute: Arcanite", "Arcane Crystal <= " + gold_str((price("arcane_crystal") or 0) * 1.03), "arcanite_bar"),
        ("legionite", "Transmute: Legionite", "Fel Crystal <= " + gold_str((price("fel_crystal") or 0) * 1.03), "legionite_bar"),
    ]
    ranked = sorted(cd_defs, key=lambda c: (cds.get(c[0]) or {}).get("current_net") or -1e12, reverse=True)
    for cd_key, title, buy, prod in ranked:
        net = (cds.get(cd_key) or {}).get("current_net")
        if not isinstance(net, (int, float)) or net <= 0:
            continue
        actions.append(
            {
                "title": title,
                "category": "cooldown",
                "buy_target": buy,
                "sell_target": f"{gold_str(price(prod))} or higher",
                "expected_profit": f"{gold_str(net)} per cooldown after 5% cut",
                "batch_size": "1 per cooldown, every cooldown",
                "posting_window": "Mon 7 PM - Tue 1 AM CT",
                "roi_note": "Free daily margin; never skip a cooldown.",
            }
        )
    flasks = [r for r in alch if (r.get("category") == "Flasks" or "Flask" in (r.get("recipe_name") or "")) and (r.get("profit") or 0) > 0]
    if flasks:
        f = flasks[0]
        cost = f.get("cost") or 0
        batch = max(1, min(10, int(80_0000 // cost))) if cost else 3
        actions.append(
            {
                "title": f"Craft {f.get('recipe_name')}",
                "category": "craft",
                "buy_target": f"mats <= {gold_str(cost)} per flask",
                "sell_target": f"{gold_str(f.get('unit_value'))}",
                "expected_profit": f"{gold_str(f.get('profit'))} each after cut",
                "batch_size": f"{batch} flasks (~{gold_str(batch * cost)} mats)",
                "posting_window": "Mon evening - Tue morning raid prep",
                "roi_note": f"{((f.get('profit') or 0) / cost * 100):.0f}% ROI, ~{(f.get('sold_per_day') or 0):.0f} sold/day" if cost else "",
            }
        )
    actions.append(
        {
            "title": "Time the raid-prep window",
            "category": "timing",
            "buy_target": "Buy reagents Wed-Fri dips",
            "sell_target": "List Mon evening at p10 or slightly above",
            "expected_profit": "Better fills on goods you already hold",
            "batch_size": "Whole weekly inventory",
            "posting_window": "Mon 7 PM - Tue 9 AM CT",
            "roi_note": "Same goods, better price - zero extra capital.",
        }
    )

    best_cd = actions[0] if actions else None
    flip_rows = (d.get("deals") or [])[:5]
    flips = [
        {
            "item": r.get("name"),
            "buy_below": gold_str(r.get("unit_buyout")),
            "target_sell": gold_str(r.get("resale_unit") or r.get("market_value")),
            "batch_size": f"{r.get('quantity')} (the listed stack)",
            "est_margin": f"{gold_str(r.get('sellable_profit'))} after cut",
            "posting_window": "7 PM - 1 AM CT",
            "risk": "low" if (r.get("sold_per_day") or 0) >= 30 else "medium",
            "note": f"{r.get('discount_pct')}% under market, ~{(r.get('sold_per_day') or 0):.0f} sold/day",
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

    return {
        "market_verdict": {
            "headline": "Rule-based brief: run every cooldown, sell into Monday raid prep",
            "summary": "Gemini was unavailable, so this brief is computed directly from the live data: profitable cooldowns first, the best flask craft second, liquid discounted flips third.",
            "sentiment": "neutral",
            "top_play_now": f"{best_cd['title']}: {best_cd['expected_profit']}" if best_cd else "Hold gold until a margin opens up.",
        },
        "top_actions": actions[:5],
        "capital_plan": {
            "starting_capital": "250g",
            "reserve_gold": "50g (never spend: repairs, deposits, surprise dips)",
            "allocations": [
                {"bucket": "Cooldown reagents", "amount_gold": "80g", "play": "Pre-buy 2-3 cycles of transmute/Mooncloth mats on dips", "expected_return": "Highest margin per gold", "risk": "low"},
                {"bucket": "Flask crafting", "amount_gold": "80g", "play": "Best-margin flask batch for Mon-Tue raid prep", "expected_return": "20-35% per weekly cycle", "risk": "medium"},
                {"bucket": "Liquid flips", "amount_gold": "40g", "play": "Only filtered deals with >= 10 sold/day", "expected_return": "10-30% in 1-3 days", "risk": "medium"},
            ],
            "scale_up_rule": "At 500g: double flask batch sizes and hold 4 cooldown cycles of mats. At 1,000g+: keep 20% reserve, add a second flask line and larger dip-buys of falling-but-stabilizing reagents.",
        },
        "pattern_calls": calls,
        "flip_candidates": flips,
        "flip_market_note": "Deals are filtered to >= 10 sold/day and 10-80% below market value." if flips else "No liquid deals passed the filters this snapshot - don't force flips.",
        "watchouts": [
            "Herb and flask prices are volatile after recent nerfs - avoid stockpiling anything falling every day.",
            "Undercut wars at peak hours (7 PM - 1 AM CT): relist rather than dump below your cost.",
            "Verify recipe skill requirements before buying mats (Tailoring is 240).",
        ],
    }


# --------------------------------------------------------------------------- main


def stamp(status: str, engine: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "status": status,
        "engine": engine,
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
    }


def write(obj: dict) -> None:
    OUT_PATH.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    try:
        data = json.loads(LATEST_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log(f"ERROR cannot read {LATEST_PATH}: {sanitize(e)}")
        return 1

    prompt = build_prompt(data)
    log(f"prompt {len(prompt.encode('utf-8'))} bytes")

    for engine, call in backends(prompt):
        try:
            log(f"trying {engine}")
            analysis = validate(extract_json(call()))
        except (Exception, subprocess.TimeoutExpired) as e:  # noqa: BLE001
            log(f"{engine} failed: {type(e).__name__}: {sanitize(e)}")
            continue
        write({**stamp("live", engine), **analysis})
        log(f"live brief written via {engine}")
        return 0

    prev = None
    try:
        prev = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    if isinstance(prev, dict) and prev.get("status") in ("live", "cached"):
        try:
            analysis = validate({k: prev.get(k) for k in ANALYSIS_KEYS})
            now = datetime.now(timezone.utc)
            write(
                {
                    **prev,
                    **analysis,
                    "status": "cached",
                    "cached_note": "Preserved prior Gemini brief; live charts and tables updated.",
                    "checked_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "checked_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
                }
            )
            log("all backends failed; preserved prior brief (cached)")
            return 0
        except ValueError as e:
            log(f"prior brief unusable: {sanitize(e)}")

    write({**stamp("fallback", "rule-based"), **validate(build_fallback(data))})
    log("all backends failed; wrote rule-based fallback brief")
    return 0


if __name__ == "__main__":
    sys.exit(main())
