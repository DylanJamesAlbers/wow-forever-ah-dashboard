#!/usr/bin/env python3
"""Sanity-check v2 pipeline artifacts: data/latest.json, data/gemini_analysis.json,
data/scorecard.json, and index.html.

Exits 0 when everything passes, 1 otherwise. Stdlib only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LATEST = ROOT / "data" / "latest.json"
ANALYSIS = ROOT / "data" / "gemini_analysis.json"
SCORECARD = ROOT / "data" / "scorecard.json"
INDEX = ROOT / "index.html"

CHART_JS = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"
REQUIRED_HTML = [
    CHART_JS,
    "Forever AH",
    "Battle.net API",
    "us-111",
    "Capital",
    "Scorecard",
    "Rejected Traps",
    "Cycle Timing",
    "Opportunity Radar",
]
FORBIDDEN = ["SavedVariables", "WTF\\Account", "Account\\"]
MIN_HTML_BYTES = 12 * 1024

errors: list[str] = []
passes: list[str] = []


def check(ok: bool, msg: str) -> None:
    (passes if ok else errors).append(msg)


def load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        errors.append(f"{path.relative_to(ROOT)} missing")
    except json.JSONDecodeError as e:
        errors.append(f"{path.relative_to(ROOT)} invalid JSON: {e}")
    return None


def main() -> int:
    # 1. data/latest.json (v1 backward-compat + v2 scan & cycle metrics)
    latest = load(LATEST)
    if isinstance(latest, dict):
        check(bool(latest.get("tracked_items")), "latest.tracked_items non-empty")
        check(bool(latest.get("history")), "latest.history non-empty")
        crafting = latest.get("crafting") or {}
        check(bool(crafting.get("alchemy")), "latest.crafting.alchemy non-empty")
        check(bool(crafting.get("tailoring")), "latest.crafting.tailoring non-empty")
        check(bool(latest.get("generated_at_utc")), "latest.generated_at_utc present")

        # v2 expanded scan & cycle_metrics
        scan = latest.get("market_scan_stats")
        check(isinstance(scan, dict), "latest.market_scan_stats present")
        if isinstance(scan, dict):
            total_scanned = scan.get("total_unique_items_scanned") or 0
            check(total_scanned >= 1, f"latest.market_scan_stats.total_unique_items_scanned={total_scanned} >= 1")
            check(isinstance(scan.get("category_counts"), dict) and bool(scan.get("category_counts")), "latest.market_scan_stats.category_counts non-empty")
            check(isinstance(scan.get("history_items_count"), int), "latest.market_scan_stats.history_items_count is int")
            check(isinstance(scan.get("fetch_duration_s"), (int, float)), "latest.market_scan_stats.fetch_duration_s numeric")

        check(isinstance(latest.get("expanded_market"), list) and bool(latest.get("expanded_market")), "latest.expanded_market non-empty")
        check(isinstance(latest.get("cycle_metrics"), dict) and bool(latest.get("cycle_metrics")), "latest.cycle_metrics non-empty")
    elif latest is not None:
        errors.append("latest.json is not an object")

    # 2. data/gemini_analysis.json (two-pass audit fields)
    analysis = load(ANALYSIS)
    if isinstance(analysis, dict):
        check(analysis.get("status") in ("live", "cached", "fallback"), f"analysis.status valid ({analysis.get('status')})")
        cp = analysis.get("capital_plan") or {}
        check(bool(cp) and bool(cp.get("allocations")), "analysis.capital_plan non-empty")
        check(bool(analysis.get("top_actions")), "analysis.top_actions non-empty")
        check(bool((analysis.get("market_verdict") or {}).get("top_play_now")), "analysis.market_verdict.top_play_now present")

        # v2 two-pass audit schema
        check(isinstance(analysis.get("rejected_traps"), list), "analysis.rejected_traps is a list")
        has_models = bool(analysis.get("pass1_model") or analysis.get("pass2_model") or analysis.get("engine"))
        check(has_models, "analysis has pass1_model/pass2_model or engine")
    elif analysis is not None:
        errors.append("gemini_analysis.json is not an object")

    # 3. data/scorecard.json schema
    sc = load(SCORECARD)
    if isinstance(sc, dict):
        check(isinstance(sc.get("calls"), list), "scorecard.calls is a list")
        summary = sc.get("summary")
        check(isinstance(summary, dict), "scorecard.summary is a dict")
        if isinstance(summary, dict):
            req_keys = ("total_calls", "graded_calls", "hits", "misses", "open_calls", "win_rate_pct", "avg_net_roi_pct")
            missing = [k for k in req_keys if k not in summary]
            check(not missing, "scorecard.summary has required keys" + (f" (missing {missing})" if missing else ""))
    elif sc is not None:
        errors.append("scorecard.json is not an object")

    # 4. index.html checks
    if INDEX.exists():
        text = INDEX.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        check(size > MIN_HTML_BYTES, f"index.html size {size // 1024} KB > {MIN_HTML_BYTES // 1024} KB")
        for needle in REQUIRED_HTML:
            check(needle in text, f"index.html contains {needle!r}")
    else:
        errors.append("index.html missing")

    # 5. Privacy check: zero personal/private strings in published files
    for path in (LATEST, ANALYSIS, SCORECARD, INDEX):
        if path.exists():
            body = path.read_text(encoding="utf-8", errors="replace")
            hits = [f for f in FORBIDDEN if f in body]
            check(not hits, f"{path.relative_to(ROOT)} free of private strings" + (f" (found {hits})" if hits else ""))

    if errors:
        print(f"verify: FAIL ({len(errors)} problem(s), {len(passes)} checks passed)")
        for e in errors:
            print(f"  ✗ {e}")
        return 1
    status = analysis.get("status") if isinstance(analysis, dict) else "?"
    scanned = ((latest or {}).get("market_scan_stats") or {}).get("total_unique_items_scanned", "?")
    print(f"verify: PASS ({len(passes)} checks) · brief={status} · scanned={scanned} · index.html {INDEX.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
