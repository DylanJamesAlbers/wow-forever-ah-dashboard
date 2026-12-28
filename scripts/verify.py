#!/usr/bin/env python3
"""Sanity-check v3 hybrid pipeline artifacts: data/latest.json,
data/gemini_analysis.json, data/scorecard.json, index.html, and bnet_ah parser.

Exits 0 when everything passes, 1 otherwise. Stdlib only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bnet_ah  # noqa: E402

DATA_DIR = ROOT / "data"
LATEST = DATA_DIR / "latest.json"
ANALYSIS = DATA_DIR / "gemini_analysis.json"
SCORECARD = DATA_DIR / "scorecard.json"
FULL_AH_HIST = DATA_DIR / "full_ah_history.json.gz"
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
    "Full-AH Opportunity Scanner",
    "Data Source Mode",
    'id="overnight"',
    'id="watchlist"',
    "Tracked Watchlist — Factual Evidence",
    "Overnight Buy-Before-Bed (Central Time)",
]
WORKFLOW_TEMPLATE = ROOT / "docs" / "update-ah.workflow.yml"
FORBIDDEN = ["SavedVariables", "WTF\\Account", "Account\\", "Authorization: Bearer", "BNET_CLIENT_SECRET="]
SECRET_REGEXES = [re.compile(r"AIza[0-9A-Za-z_\-]{25,}")]
MIN_HTML_BYTES = 12 * 1024
MAX_HISTORY_GZ_BYTES = 3 * 1024 * 1024
MAX_DATA_DIR_BYTES = 10 * 1024 * 1024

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


def verify_bnet_fixture() -> None:
    """Quick in-process sanity check of bnet_ah parser, aggregator & scanner."""
    reg = [
        {"id": 1, "item": {"id": 9001}, "buyout": 200000, "quantity": 1},
        {"id": 2, "item": {"id": 9001}, "buyout": 400000, "quantity": 1},
        {"id": 3, "item": {"id": 9001}, "buyout": 420000, "quantity": 1},
        {"id": 4, "item": {"id": 9001}, "buyout": 440000, "quantity": 1},
        {"id": 5, "item": {"id": 9001}, "buyout": 450000, "quantity": 1},
        {"id": 6, "item": {"id": 9001}, "bid": 150000, "quantity": 1},
    ]
    comm = [
        {"id": 10, "item": {"id": 13468}, "quantity": 5, "unit_price": 100000},
        {"id": 11, "item": {"id": 13468}, "quantity": 15, "unit_price": 120000},
    ]
    agg = bnet_ah.aggregate_auctions(reg, comm)
    stats = bnet_ah.summarize_auction_counts(reg, comm, agg)
    check(9001 in agg and 13468 in agg, "bnet_ah.aggregate_auctions parses regular + commodity fixtures")
    check(agg[9001]["bid_only_count"] == 1 and stats["bid_only_auctions"] == 1, "bnet_ah skips bid-only from price stats while counting totals")
    check(agg[13468]["p25"] == 100000 and agg[13468]["median"] == 120000, "bnet_ah computes quantity-weighted percentiles")
    hist = bnet_ah.update_full_ah_history({}, agg, snapshot_date="2026-12-21")
    scan = bnet_ah.scan_full_ah_opportunities(agg, hist, {"9001": {"name": "Fixture Item", "category": "other"}}, ah_stats=stats)
    check(scan.get("enabled") is True and len(scan.get("underpriced_snipes") or []) == 1, "bnet_ah scanner classifies fixture snipe")


def main() -> int:
    # 1. data/latest.json (v1/v2 backward-compat + v3 full_ah fields)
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

        # v3 optional hybrid fields (gracefully tolerate pre-v3 snapshots too)
        if "data_source_mode" in latest:
            check(
                latest.get("data_source_mode") in ("bnet_full_ah_hybrid", "forever_ah_v2"),
                f"latest.data_source_mode valid ({latest.get('data_source_mode')})",
            )
        if "full_ah" in latest:
            fah = latest.get("full_ah")
            check(isinstance(fah, dict) and isinstance(fah.get("enabled"), bool), "latest.full_ah has boolean enabled")
            if isinstance(fah, dict) and fah.get("enabled"):
                for k in (
                    "total_unique_items",
                    "total_live_auctions",
                    "total_units_listed",
                    "regular_auctions",
                    "commodity_auctions",
                    "ruleset_id",
                    "house_id",
                    "underpriced_snipes",
                    "thin_supply_resets",
                    "buyout_wall_traps",
                    "high_velocity_flips",
                ):
                    check(k in fah, f"latest.full_ah.{k} present")

        # Overnight Buy-Before-Bed optional key (tolerate older snapshots without it)
        if "overnight_candidates" in latest:
            oc = latest.get("overnight_candidates")
            check(isinstance(oc, dict), "latest.overnight_candidates is a dict")
            if isinstance(oc, dict):
                check(isinstance(oc.get("candidates"), list), "latest.overnight_candidates.candidates is a list")
                check(isinstance(oc.get("rejected"), list), "latest.overnight_candidates.rejected is a list")
                check(isinstance(oc.get("stats"), dict), "latest.overnight_candidates.stats is a dict")
                check(bool(oc.get("buy_window_ct")), "latest.overnight_candidates.buy_window_ct present")
                check(bool(oc.get("sell_window_ct")), "latest.overnight_candidates.sell_window_ct present")
                cands = oc.get("candidates") or []
                if cands:
                    c0 = cands[0]
                    check(
                        isinstance(c0, dict) and all(
                            k in c0 for k in ("item_name", "buy_max_g", "relist_target_g", "suggested_qty", "max_budget_g", "est_net_profit_g")
                        ),
                        "latest.overnight_candidates.candidates[0] has expected keys",
                    )
        # Wave 3 quant block (optional: older snapshots are computed offline by the dashboard build)
        if "quant" in latest:
            q = latest.get("quant")
            items = q.get("items") if isinstance(q, dict) else None
            check(isinstance(items, dict), "latest.quant.items is a dict")
            if isinstance(items, dict):
                bad = [k for k, r in items.items() if not (isinstance(r, dict) and isinstance(r.get("conf"), int) and 0 <= r["conf"] <= 100)]
                check(not bad, f"latest.quant: {len(items)} items with confidence in 0-100" + (f" (bad: {bad[:5]})" if bad else ""))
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

    # 4. index.html checks (including v3 badge & Full-AH section)
    if INDEX.exists():
        text = INDEX.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        check(size > MIN_HTML_BYTES, f"index.html size {size // 1024} KB > {MIN_HTML_BYTES // 1024} KB")
        for needle in REQUIRED_HTML:
            check(needle in text, f"index.html contains {needle!r}")
        fah_enabled = bool(isinstance(latest, dict) and (latest.get("full_ah") or {}).get("enabled"))
        expected_badge = (
            "Battle.net 100% Full-AH + Forever AH"
            if fah_enabled
            else "Forever AH 240-item scan (Battle.net Full-AH ready)"
        )
        check(expected_badge in text, f"index.html displays mode badge {expected_badge!r}")
    else:
        errors.append("index.html missing")

    # 5. Data footprint check
    if DATA_DIR.exists():
        total_bytes = sum(p.stat().st_size for p in DATA_DIR.iterdir() if p.is_file())
        check(total_bytes <= MAX_DATA_DIR_BYTES, f"data/ size {total_bytes // 1024} KB <= {MAX_DATA_DIR_BYTES // 1024} KB")
    if FULL_AH_HIST.exists():
        gz_bytes = FULL_AH_HIST.stat().st_size
        check(gz_bytes <= MAX_HISTORY_GZ_BYTES, f"full_ah_history.json.gz size {gz_bytes // 1024} KB <= {MAX_HISTORY_GZ_BYTES // 1024} KB")
        hist = bnet_ah.load_full_ah_history(FULL_AH_HIST)
        ver = hist.get("version")
        check(ver in (3, 4), f"full_ah_history version {ver} readable (v3 daily / v4 daily rollups + per-run snapshots)")
        runs = bnet_ah.get_runs(hist)
        check(all(isinstance(r.get("ct_hour"), int) and isinstance(r.get("ct_wd"), int) for r in runs), f"full_ah_history per-run snapshots carry CT hour/weekday ({len(runs)} runs)")

    # 6. Privacy & secret check
    for path in (LATEST, ANALYSIS, SCORECARD, INDEX):
        if path.exists():
            body = path.read_text(encoding="utf-8", errors="replace")
            hits = [f for f in FORBIDDEN if f in body]
            for rx in SECRET_REGEXES:
                if rx.search(body):
                    hits.append(f"regex:{rx.pattern}")
            check(not hits, f"{path.relative_to(ROOT)} free of private/secret strings" + (f" (found {hits})" if hits else ""))

    # 6b. Workflow template cron check (11:30 PM CT schedule)
    if WORKFLOW_TEMPLATE.exists():
        wf_text = WORKFLOW_TEMPLATE.read_text(encoding="utf-8")
        check('"30 5 * * *"' in wf_text or "'30 5 * * *'" in wf_text or "30 5 * * *" in wf_text, 'docs/update-ah.workflow.yml contains "30 5 * * *" cron')
    else:
        errors.append("docs/update-ah.workflow.yml missing")

    # 7. In-process bnet_ah fixture check
    verify_bnet_fixture()

    if errors:
        print(f"verify: FAIL ({len(errors)} problem(s), {len(passes)} checks passed)")
        for e in errors:
            print(f"  ✗ {e}")
        return 1
    status = analysis.get("status") if isinstance(analysis, dict) else "?"
    mode = (latest or {}).get("data_source_mode") or ("bnet_full_ah_hybrid" if ((latest or {}).get("full_ah") or {}).get("enabled") else "forever_ah_v2")
    scanned = ((latest or {}).get("market_scan_stats") or {}).get("total_unique_items_scanned", "?")
    print(f"verify: PASS ({len(passes)} checks) · mode={mode} · brief={status} · scanned={scanned} · index.html {INDEX.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
