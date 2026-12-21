#!/usr/bin/env python3
"""Sanity-check data/latest.json, data/gemini_analysis.json and index.html.

Exits 0 when everything passes, 1 otherwise. Stdlib only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LATEST = ROOT / "data" / "latest.json"
ANALYSIS = ROOT / "data" / "gemini_analysis.json"
INDEX = ROOT / "index.html"

CHART_JS = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"
REQUIRED_HTML = [CHART_JS, "Forever AH", "Battle.net API", "us-111", "Capital"]
FORBIDDEN = ["SavedVariables", "WTF\\Account", "Account\\"]
MIN_HTML_BYTES = 8 * 1024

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
    latest = load(LATEST)
    if isinstance(latest, dict):
        check(bool(latest.get("tracked_items")), "latest.tracked_items non-empty")
        check(bool(latest.get("history")), "latest.history non-empty")
        crafting = latest.get("crafting") or {}
        check(bool(crafting.get("alchemy")), "latest.crafting.alchemy non-empty")
        check(bool(crafting.get("tailoring")), "latest.crafting.tailoring non-empty")
        check(bool(latest.get("generated_at_utc")), "latest.generated_at_utc present")
    elif latest is not None:
        errors.append("latest.json is not an object")

    analysis = load(ANALYSIS)
    if isinstance(analysis, dict):
        check(analysis.get("status") in ("live", "cached", "fallback"), f"analysis.status valid ({analysis.get('status')})")
        cp = analysis.get("capital_plan") or {}
        check(bool(cp) and bool(cp.get("allocations")), "analysis.capital_plan non-empty")
        check(bool(analysis.get("top_actions")), "analysis.top_actions non-empty")
        check(bool((analysis.get("market_verdict") or {}).get("top_play_now")), "analysis.market_verdict.top_play_now present")
    elif analysis is not None:
        errors.append("gemini_analysis.json is not an object")

    if INDEX.exists():
        text = INDEX.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        check(size > MIN_HTML_BYTES, f"index.html size {size // 1024} KB > 8 KB")
        for needle in REQUIRED_HTML:
            check(needle in text, f"index.html contains {needle!r}")
    else:
        errors.append("index.html missing")

    # No personal/private strings anywhere we publish.
    for path in (LATEST, ANALYSIS, INDEX):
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
    print(f"verify: PASS ({len(passes)} checks) · brief={status} · index.html {INDEX.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
