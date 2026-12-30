#!/usr/bin/env python3
"""Sanity-check v3 hybrid pipeline artifacts: data/latest.json,
data/gemini_analysis.json, data/scorecard.json, index.html, and bnet_ah parser.

Exits 0 when everything passes, 1 otherwise. Stdlib only.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bnet_ah  # noqa: E402
import trap_filters  # noqa: E402
import pure_flip  # noqa: E402
import fah_history  # noqa: E402
import fah_trends  # noqa: E402

DATA_DIR = ROOT / "data"
LATEST = DATA_DIR / "latest.json"
ANALYSIS = DATA_DIR / "gemini_analysis.json"
SCORECARD = DATA_DIR / "scorecard.json"
TRACK_RECORD = DATA_DIR / "setup_track_record.json"
STRATEGY_EXP = DATA_DIR / "strategy_experiments.json"
EDGE_RESEARCH = DATA_DIR / "edge_research.json"
EDGE_AREAS = ("vendor", "intraday", "thin", "neutral", "snipe", "per_item")
BACKTEST = DATA_DIR / "backtest.json"
FULL_AH_HIST = DATA_DIR / "full_ah_history.json.gz"
HEATMAP = DATA_DIR / "hourly_heatmap.json"
INDEX = ROOT / "index.html"
ASK_AI = ROOT / "ask_ai.js"
FAH_HISTORY = DATA_DIR / fah_history.HISTORY_NAME
FAH_TRENDS = DATA_DIR / fah_trends.TRENDS_NAME
HIST_JS = ROOT / "hist_chart.js"
MAX_FAH_HISTORY_GZ_BYTES = 4 * 1024 * 1024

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
    "Buy before bed",
    'id="plays"',
    "Tonight&#39;s plan",
    'role="tablist"',
    'id="pipeline"',
    'id="backtest"',
    "Backtest / signal reliability",
    'id="my-watchlist"',
    "My Watchlist",
    'id="flip-tracker"',
    "Flip P&amp;L Tracker",
]
WORKFLOW_TEMPLATE = ROOT / "docs" / "update-ah.workflow.yml"
FORBIDDEN = ["SavedVariables", "WTF\\Account", "Account\\", "Authorization: Bearer", "BNET_CLIENT_SECRET="]
SECRET_REGEXES = [re.compile(r"AIza[0-9A-Za-z_\-]{25,}")]
ASK_AI_KEY_NOTE = "Your key is stored only in this browser (localStorage) and is sent only to Google's Gemini API."
ASK_AI_HOSTS = ("https://generativelanguage.googleapis.com/", "https://aistudio.google.com/")
MIN_HTML_BYTES = 12 * 1024
MAX_HTML_GZ_BYTES = 120_000  # transfer budget of the built page: gzip.compress(level 9) must stay below this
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


def _bad_number(v) -> bool:
    return isinstance(v, float) and (math.isnan(v) or math.isinf(v))


def backtest_problems(bt, sc_calls: int | None = None, low_n: int = 10) -> list[str]:
    """Consistency checks for data/backtest.json (pure; returns a list of problems)."""
    if not isinstance(bt, dict):
        return ["backtest.json is not an object"]
    probs: list[str] = []
    if bt.get("version") != 1:
        probs.append(f"backtest version {bt.get('version')!r} != 1")
    low_n = bt.get("low_sample_n", low_n)

    def walk(x, path="") -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]")
        elif _bad_number(x):
            probs.append(f"backtest{path} is {x}")

    walk(bt)

    def stats_ok(st: dict, where: str, snapshot: bool) -> None:
        hits, misses, resolved = st.get("hits", 0), st.get("misses", 0), st.get("resolved", 0)
        if min(hits, misses, resolved) < 0 or hits + misses != resolved:
            probs.append(f"{where}: hits {hits} + misses {misses} != resolved {resolved}")
        if snapshot:
            total = resolved + st.get("pending", 0) + st.get("unobserved", 0)
            if total != st.get("n_signals"):
                probs.append(f"{where}: resolved+pending+unobserved {total} != n_signals {st.get('n_signals')}")
        else:
            total = resolved + st.get("expired", 0) + st.get("open", 0)
            if total != st.get("calls"):
                probs.append(f"{where}: resolved+expired+open {total} != calls {st.get('calls')}")
        hr = st.get("hit_rate_pct")
        if resolved and (not isinstance(hr, (int, float)) or abs(hr - round(hits / resolved * 100.0, 1)) > 0.051):
            probs.append(f"{where}: hit_rate_pct {hr} != hits/resolved")
        if not resolved and hr is not None:
            probs.append(f"{where}: hit rate without resolved outcomes")
        if bool(st.get("low_sample")) != (resolved < low_n):
            probs.append(f"{where}: low_sample flag inconsistent with resolved={resolved}")
        for k in ("hit_rate_pct", "hit_rate_wilson_low_pct", "median_touch_rate_pct", "fill_rate_pct"):
            v = st.get(k)
            if v is not None and not (0.0 <= v <= 100.0):
                probs.append(f"{where}: {k}={v} outside 0-100")
        lo = st.get("hit_rate_wilson_low_pct")
        if isinstance(lo, (int, float)) and isinstance(hr, (int, float)) and lo > hr + 0.05:
            probs.append(f"{where}: Wilson lower bound {lo} above the hit rate {hr}")
        for k in ("median_net_roi_pct", "p25_net_roi_pct", "p75_net_roi_pct"):
            v = st.get(k)
            if v is not None and v < -100.0:
                probs.append(f"{where}: {k}={v} < -100% (cannot lose more than the stake)")
        p25, med, p75 = st.get("p25_net_roi_pct"), st.get("median_net_roi_pct"), st.get("p75_net_roi_pct")
        if None not in (p25, med, p75) and not (p25 <= med <= p75):
            probs.append(f"{where}: ROI quartiles out of order ({p25}, {med}, {p75})")
        if (st.get("roi_n") or 0) > resolved:
            probs.append(f"{where}: roi_n {st.get('roi_n')} > resolved {resolved}")

    scr = bt.get("scorecard_replay") or {}
    tot = scr.get("totals") or {}
    stats_ok(tot, "scorecard_replay.totals", snapshot=False)
    for key in ("by_strategy", "by_confidence", "by_strategy_confidence"):
        rows = scr.get(key) or []
        for r in rows:
            stats_ok(r, f"scorecard_replay.{key}[{r.get('strategy') or ''}{r.get('confidence') or ''}]", snapshot=False)
        if rows and sum(r.get("calls", 0) for r in rows) != tot.get("calls"):
            probs.append(f"scorecard_replay.{key} calls do not sum to totals ({tot.get('calls')})")
    if sc_calls is not None and tot.get("calls") != sc_calls:
        probs.append(f"scorecard_replay.totals.calls {tot.get('calls')} != scorecard.json calls {sc_calls}")
    for rule in (bt.get("snapshot_replay") or {}).get("rules") or []:
        name = rule.get("rule")
        a = rule.get("all") or {}
        stats_ok(a, f"snapshot_replay.{name}.all", snapshot=True)
        for key in ("by_tier", "by_discount_band"):
            rows = rule.get(key) or []
            for r in rows:
                stats_ok(r, f"snapshot_replay.{name}.{key}[{r.get('tier') or r.get('band')}]", snapshot=True)
            if rows and sum(r.get("n_signals", 0) for r in rows) != a.get("n_signals"):
                probs.append(f"snapshot_replay.{name}.{key} signals do not sum to all ({a.get('n_signals')})")
    return probs


def heatmap_problems(hm) -> list[str]:
    """Consistency checks for data/hourly_heatmap.json (pure; returns a list of problems). Per item: 168 CT
    weekday x hour cells and 24 hour totals, non-negative whole numbers, a price exactly where samples exist,
    cell and hour counts both summing to the points used, and a parseable fetch time."""
    if not isinstance(hm, dict) or hm.get("version") != 1 or not isinstance(hm.get("items"), dict):
        return ["hourly_heatmap.json: expected {version: 1, items: {...}}"]
    probs: list[str] = []

    def whole(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    for key, e in hm["items"].items():
        where = f"hourly_heatmap[{key}]"
        if not str(key).isdigit() or not isinstance(e, dict):
            probs.append(f"{where}: bad key or entry")
            continue
        a, n, ha, hn = e.get("a"), e.get("n"), e.get("ha"), e.get("hn")
        if not (isinstance(a, list) and isinstance(n, list) and len(a) == len(n) == 168
                and isinstance(ha, list) and isinstance(hn, list) and len(ha) == len(hn) == 24):
            probs.append(f"{where}: expected 168 cells and 24 hours")
            continue
        if not all(whole(v) for v in a + n + ha + hn) or not whole(e.get("pts")) or not (whole(e.get("med")) and e["med"] > 0):
            probs.append(f"{where}: values must be non-negative whole numbers (median > 0)")
            continue
        if any((x > 0) != (c > 0) for x, c in zip(a + ha, n + hn)):
            probs.append(f"{where}: a price without samples (or samples without a price)")
        if sum(n) != e["pts"] or sum(hn) != e["pts"]:
            probs.append(f"{where}: cell counts {sum(n)} / hour counts {sum(hn)} != points {e['pts']}")
        for k in ("f", "t0", "t1"):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(e.get(k) or "")):
                probs.append(f"{where}: {k} is not a UTC timestamp")
    return probs


def html_gzip_bytes(body: bytes) -> int:
    """Size of the page as served compressed: gzip.compress at level 9 (the page-size budget's measure)."""
    return len(gzip.compress(body, 9))


# advice blocks of the built page that must never push a cooldown craft (pure-flip rule); data sections may show them
COOLDOWN_FREE_BLOCKS = (
    ("kpi", r'<section class="kpis".*?</section>'),
    ("pattern action", r'<p class="paction">(.*?)</p>'),
    ("playbook target", r'<p class="pb-targets">(.*?)</p>'),
    ("capital bucket", r'<div class="alloc-head">(.*?)</div>'),
    ("capital play", r'<p class="alloc-play">(.*?)</p>'),
    ("capital tier", r'<div class="tier">(.*?)</div>'),
    ("watchout", r'<aside class="card watchouts".*?</aside>'),
    ("plan gate", r'<p class="muted small plan-gate">(.*?)</p>'),
    ("overnight pick", r'<tr class="has-ev"[^>]*? data-name="([^"]*)"'),
)


def cooldown_pick_problems(text: str) -> list[str]:
    """Pure-flip rule on the built page: the brief's top play, the Tonight's-plan cards (#plays), the overnight picks and the
    advice blocks (plan gate line, pattern-call actions, playbook targets, capital plan, watchouts) never name or push a cooldown craft
    (Mooncloth CD, transmutes, cooldown reagents, ...); [] when clean, else one line per offending item."""
    import html as _html
    out = []
    for label, rx in COOLDOWN_FREE_BLOCKS:
        for m in re.finditer(rx, text, re.S):
            t = _html.unescape(re.sub(r"<[^>]+>", " ", m.group(m.lastindex or 0)))
            if pure_flip.mentions_cooldown(t):
                out.append(f"{label}: {' '.join(t.split())[:80]}")
    hero = re.search(r'<p class="hero-top"[^>]*>(.*?)</p>', text, re.S)
    if hero and pure_flip.mentions_cooldown(_html.unescape(hero.group(1))):
        out.append(f"hero: {_html.unescape(hero.group(1))[:80]}")
    plays = re.search(r'<section id="plays".*?</section>', text, re.S)
    for cat, title in re.findall(r'<article class="action cat-([a-z]+)"[^>]*>.*?<h3[^>]*>(.*?)</h3>', plays.group(0) if plays else "", re.S):
        if cat == "cooldown" or pure_flip.mentions_cooldown(_html.unescape(title)):
            out.append(f"play: {_html.unescape(title)[:80]}")
    return out


def html_budget_problems(body: bytes, limit: int = MAX_HTML_GZ_BYTES) -> list[str]:
    """[] when the built index.html compresses below the gzip budget, else one problem line."""
    n = html_gzip_bytes(body)
    return [] if n < limit else [f"index.html is {n:,} bytes gzip -9 (budget < {limit:,}); compact the page payload/markup"]


def ask_ai_problems(page: str, js: str | None) -> list[tuple[str, str]]:
    """Ask AI panel checks as (label, problem or "") pairs: shell markup in the page, the lazy ask_ai.js present and
    referenced with its content-hash version, a password-type key input, the localStorage-only note, and only Google
    Gemini / AI Studio URLs in the script."""
    import hashlib
    out = []
    out.append(("index.html has the Ask AI panel shell (id=\"ask-ai\" + button)",
                "" if 'id="ask-ai"' in page and 'id="ask-ai-btn"' in page else "Ask AI markup missing"))
    m = re.search(r'id="ask-ai-btn" data-src="ask_ai\.js\?v=([0-9a-f]{10})"', page)
    want = hashlib.sha256(js.encode("utf-8")).hexdigest()[:10] if js is not None else None
    out.append(("ask_ai.js exists and index.html references it with its current version",
                "ask_ai.js missing" if js is None else "ask_ai.js not referenced" if not m
                else f"stale ask_ai.js version {m.group(1)} (file is {want}; rebuild index.html)" if m.group(1) != want else ""))
    js = js or ""
    out.append(("Ask AI key input is type=password",
                "" if re.search(r'<input id="ai-key" type="password"', js) else "key input is not type=password"))
    out.append(("Ask AI shows the localStorage-only key note", "" if ASK_AI_KEY_NOTE in js else "key storage note missing"))
    bad = sorted({u for u in re.findall(r"https?://[^\s\"'<>)]+", js) if not u.startswith(ASK_AI_HOSTS)})
    out.append(("ask_ai.js talks only to Google's Gemini API", f"other URLs: {bad[:3]}" if bad else ""))
    return out


TAB_DATA = DATA_DIR / "tab_data.json"


def tab_data_problems(page: str, text: str | None) -> list[str]:
    """Stats / More tab data: when the page points at data/tab_data.json ("xsrc") the file exists, parses, carries the
    crafts / cycles / movers tables and matches the page's content-hash version; [] when fine (or kept inline)."""
    import hashlib
    m = re.search(r'"xsrc":"data/tab_data\.json\?v=([0-9a-f]{10})"', page)
    if not m:
        return [] if '"crafts":' in page else ["page has neither inline crafts data nor a data/tab_data.json pointer"]
    if text is None:
        return ["data/tab_data.json missing"]
    probs = []
    if hashlib.sha256(text.encode("utf-8")).hexdigest()[:10] != m.group(1):
        probs.append("stale data/tab_data.json reference (rebuild index.html)")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        return probs + [f"tab_data.json does not parse ({e})"]
    missing = [k for k in ("crafts", "cycles", "movers", "cd", "trend") if k not in (obj if isinstance(obj, dict) else {})]
    return probs + ([f"tab_data.json lacks {missing}"] if missing else [])


def fah_history_problems(raw: dict) -> list[str]:
    """Structural problems of data/fah_history.json.gz (version, aligned columns, copper ints, fetch stamps)."""
    probs = []
    if not isinstance(raw, dict) or raw.get("v") != fah_history.VERSION:
        return [f"version {raw.get('v') if isinstance(raw, dict) else '?'} != {fah_history.VERSION}"]
    try:
        fah_history.day_num(str(raw.get("start")))
    except ValueError:
        probs.append(f"bad start {raw.get('start')!r}")
    for k, e in (raw.get("items") or {}).items():
        if not str(k).isdigit() or not isinstance(e, dict):
            probs.append(f"{k}: not an item entry")
            continue
        cols = [e.get(f) for f in fah_history.FIELDS]
        if e.get("d0") is None:
            if any(cols):
                probs.append(f"{k}: points without d0")
            continue
        if not isinstance(e["d0"], int) or e["d0"] < 0 or not all(isinstance(c, list) for c in cols) or len({len(c) for c in cols}) != 1:
            probs.append(f"{k}: misaligned columns / bad d0")
            continue
        if any(v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0) for c in cols for v in c):
            probs.append(f"{k}: values must be non-negative copper ints or null")
        if e.get("at") is not None and fah_history.parse_iso(e.get("at")) is None:
            probs.append(f"{k}: bad fetch time {e.get('at')!r}")
    return probs


def long_history_problems(page: str, hist: bytes | None, trends_text: str | None, js: str | None) -> list[tuple[str, str]]:
    """Full Forever AH history wiring: with data/fah_history.json.gz the page references it, data/fah_trends.json and
    hist_chart.js by their current content hashes and the trend stats match the history; without it the page
    references none of them (the drawer keeps its 8-day chart)."""
    import hashlib

    def sha(b: bytes) -> str:
        return hashlib.sha256(b).hexdigest()[:10]
    refs = {k: (m.group(1) if (m := re.search(rx + r"\?v=([0-9a-f]{10})", page)) else None) for k, rx in
            (("h", r"data/fah_history\.json\.gz"), ("t", r"data/fah_trends\.json"), ("js", r"hist_chart\.js"))}
    if hist is None:
        return [("no full-history references without data/fah_history.json.gz",
                 f"page references {[k for k, v in refs.items() if v]}" if any(refs.values()) else "")]
    out = []
    try:
        raw = json.loads(gzip.decompress(hist).decode("utf-8"))
        probs = fah_history_problems(raw)
    except (OSError, ValueError, EOFError) as e:
        raw, probs = None, [f"unreadable ({e})"]
    n = len((raw or {}).get("items") or {}) if isinstance(raw, dict) else 0
    out.append((f"fah_history.json.gz: {n} item(s), aligned columns, copper ints", "; ".join(probs[:4])))
    out.append((f"fah_history.json.gz size {len(hist) // 1024} KB <= {MAX_FAH_HISTORY_GZ_BYTES // 1024} KB",
                "" if len(hist) <= MAX_FAH_HISTORY_GZ_BYTES else "too large"))
    out.append(("index.html references the current fah_history.json.gz",
                "" if refs["h"] == sha(hist) else f"reference {refs['h']} != file {sha(hist)} (rebuild index.html)"))
    out.append(("index.html references the current hist_chart.js",
                "hist_chart.js missing" if js is None else "" if refs["js"] == sha(js.encode("utf-8")) else f"stale reference {refs['js']}"))
    bad = sorted(set(re.findall(r"https?://[^\s\"'<>)]+", js or "")))
    out.append(("hist_chart.js makes no cross-origin requests", f"URLs: {bad[:3]}" if bad else ""))
    if raw is not None and not probs:
        want = fah_trends.trends_file(fah_trends.compute_trends(fah_history.normalize(raw)))
        ok = trends_text == want if want and raw.get("items") else trends_text is None
        out.append(("fah_trends.json matches the history (rebuilt by build_dashboard.py)", "" if ok else "stale or missing trend stats"))
        if trends_text:
            out.append(("index.html references the current fah_trends.json",
                        "" if refs["t"] == sha(trends_text.encode("utf-8")) else f"stale reference {refs['t']}"))
    return out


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


def track_record_problems(t, page: str | None) -> list[str]:
    """data/setup_track_record.json (scripts/flip_backtest.py): class stats consistent (wins <= n, Wilson LB <= win rate,
    the proven flag = honest_grade.is_proven), and the gate held on the page: without a proven class there is no
    Tonight's-plan card and no Buy-before-bed row, and the page says why."""
    import honest_grade  # noqa: PLC0415
    probs: list[str] = []
    if not isinstance(t, dict) or not isinstance(t.get("classes"), dict):
        return ["setup_track_record.json has no classes table"]
    for k, st in t["classes"].items():
        n, w = st.get("n", 0), st.get("wins", 0)
        if not (0 <= w <= n):
            probs.append(f"{k}: wins {w} outside 0..n {n}")
        if n and st.get("lb") is not None and st.get("wr") is not None and st["lb"] > st["wr"] + 1e-9:
            probs.append(f"{k}: Wilson LB above the win rate")
        if bool(st.get("proven")) != honest_grade.is_proven(st):
            probs.append(f"{k}: proven flag disagrees with the PROVEN rule")
    if sorted(t.get("proven") or []) != sorted(k for k, st in t["classes"].items() if st.get("proven")):
        probs.append("proven list disagrees with the class flags")
    if page is not None and not t.get("proven"):
        plays = re.search(r'<section id="plays".*?</section>', page, re.S)
        on = re.search(r'<section id="overnight".*?</section>', page, re.S)
        if plays and '<article class="action' in plays.group(0):
            probs.append("plan cards shown although no setup class is proven")
        if plays and "No confident flips tonight" not in plays.group(0):
            probs.append("Tonight's plan does not explain that no setup is proven")
        if on and '<tr class="has-ev"' in on.group(0):
            probs.append("Buy-before-bed rows shown although no setup class is proven")
    return probs


def strategy_experiment_problems(se, page: str | None) -> list[str]:
    """data/strategy_experiments.json (scripts/strategy_experiments.py): row count = variants tried, the passed list =
    the rows marked to ship, a shipping row passed the gate on VALIDATE (fair and realized net), and the Stats tab shows
    the card."""
    if not isinstance(se, dict) or not isinstance(se.get("rows"), list):
        return ["strategy_experiments.json has no rows"]
    probs = []
    if se.get("variants_tried") != len(se["rows"]):
        probs.append("variants_tried disagrees with the rows")
    if sorted(se.get("passed") or []) != sorted(r.get("name") for r in se["rows"] if r.get("ships")):
        probs.append("passed list disagrees with the rows marked to ship")
    for r in se["rows"]:
        v = r.get("validate") or {}
        if r.get("ships") and not ((v.get("proven") or r.get("proven_classes_validate")) and v.get("real_proven")):
            probs.append(f"{r.get('name')}: ships without passing the gate on VALIDATE")
    if page is not None and 'id="strat-exp"' not in page:
        probs.append("the Stats tab has no Strategy experiments card")
    return probs


def edge_research_problems(er, page: str | None, latest=None) -> list[str]:
    """data/edge_research.json (scripts/edge_research.py): one verdict per researched area, the Stats tab shows the
    Edge research card, and when the scan carries vendor flips the main page shows them (rows priced under vendor)."""
    if not isinstance(er, dict) or not isinstance(er.get("verdicts"), list):
        return ["edge_research.json has no verdicts"]
    probs = []
    areas = [v.get("area") for v in er["verdicts"] if isinstance(v, dict)]
    if sorted(areas) != sorted(EDGE_AREAS):
        probs.append(f"verdict areas {areas} != {list(EDGE_AREAS)}")
    if page is not None and 'id="edge-research"' not in page:
        probs.append("the Stats tab has no Edge research card")
    vf = ((latest or {}).get("full_ah") or {}).get("vendor_flips") if isinstance(latest, dict) else None
    if isinstance(vf, dict):
        for r in vf.get("rows") or []:
            if not (isinstance(r, dict) and 0 < (r.get("max_buy_c") or 0) < (r.get("vendor_c") or 0) and (r.get("profit_c") or 0) > 0):
                probs.append(f"vendor flip row not under its vendor price: {r}")
                break
        if page is not None and 'id="vendor-flips"' not in page:
            probs.append("latest.json has vendor_flips but the main page has no Vendor flips section")
        bad = set(er.get("suspect_vendor_ids") or []) | {1818, 1828, 273125, 273127, 273129, 273130, 273131}
        for r in list(vf.get("rows") or []):
            if isinstance(r, dict) and r.get("item_id") in bad:
                probs.append(f"vendor flip row uses an unverified vendor price: {r.get('name') or r.get('item_id')}")
                break
    if page is not None and 'id="vf-unverified"' in page:
        probs.append("the Vendor flips section shows unverified vendor prices")
    neu = next((v for v in er["verdicts"] if isinstance(v, dict) and v.get("area") == "neutral"), {})
    nt = str(neu.get("text") or "")
    if "blackwater 117 is the neutral house of the normal (pve) ruleset" not in nt.lower():
        probs.append("neutral verdict does not say Blackwater 117 is the Normal (PvE) neutral house")
    if "15% neutral cut" not in nt or "deposit" not in nt:
        probs.append("neutral verdict does not mention the 15% neutral cut and deposits")
    if page is not None and 'id="edge-research"' in page and "blackwater 117 is the neutral house of the normal (pve) ruleset" not in page.lower():
        probs.append("the Edge research card does not say Blackwater 117 is the Normal (PvE) neutral house")
    return probs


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
        # Trap Shield audit block (optional: older snapshots get it computed in memory by the build/analyze steps)
        if "trap_shield" in latest:
            ts = latest.get("trap_shield")
            ok_shape = isinstance(ts, dict) and isinstance(ts.get("blocked"), list) and isinstance(ts.get("counts_by_flag"), dict) \
                and isinstance(ts.get("blocked_count"), int) and ts["blocked_count"] >= len(ts["blocked"])
            check(ok_shape, "latest.trap_shield audit block well-formed")
            if ok_shape:
                kept = {c.get("item_id") for c in ((latest.get("overnight_candidates") or {}).get("candidates") or []) if isinstance(c, dict)}
                leaked = [e.get("name") for e in ts["blocked"] if e.get("section") == "overnight" and e.get("item_id") in kept]
                leaked += [x.get("name") for x in latest.get("deals") or [] if isinstance(x, dict) and (x.get("trap") or {}).get("v") == "block"]
                check(not leaked, "no hard-blocked item among overnight candidates / live deals" + (f" (leaked: {leaked[:5]})" if leaked else ""))
        # Wave 5 hourly reuse: cached hourly cycle metrics carry their fetch time and are < 24h old
        cyc = latest.get("cycle_metrics") or {}
        cached = {k: c for k, c in cyc.items() if isinstance(c, dict) and c.get("source") == "forever_ah_hourly_cached"}
        bad_cache = [k for k, c in cached.items() if not c.get("fetched_at") or not (isinstance(c.get("cache_age_h"), (int, float)) and 0 <= c["cache_age_h"] < 24)]
        check(not bad_cache, f"latest.cycle_metrics: {len(cached)} cached hourly metric(s) carry fetched_at and are < 24h old"
              + (f" (bad: {bad_cache[:5]})" if bad_cache else ""))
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
        if isinstance(latest, dict) and isinstance(latest.get("trap_shield"), dict):
            blocked = {trap_filters._norm(e.get("name")) for e in trap_filters.gemini_blocklist(latest)}
            picks = [x.get("item_name") for x in analysis.get("top_actions") or [] if isinstance(x, dict)]
            picks += [x.get("item") for x in analysis.get("flip_candidates") or [] if isinstance(x, dict)]
            picks += [x.get("item_name") for x in analysis.get("overnight_buy_before_bed") or [] if isinstance(x, dict)]
            leaked = [p for p in picks if trap_filters._norm(p) in blocked]
            check(not leaked, "analysis picks exclude Trap Shield hard-blocked items" + (f" (leaked: {leaked[:5]})" if leaked else ""))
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

    # 3b. data/backtest.json (scripts/backtest.py, written by the build step)
    bt = load(BACKTEST)
    if bt is not None:
        n_calls = len(sc["calls"]) if isinstance(sc, dict) and isinstance(sc.get("calls"), list) else None
        probs = backtest_problems(bt, n_calls)
        check(not probs, "backtest.json counts consistent, rates in range, no NaN" + (f" ({'; '.join(probs[:4])})" if probs else ""))

    # 3c. data/hourly_heatmap.json (Wave 6, written by the fetch step; absent until its first run)
    if HEATMAP.exists():
        hm = load(HEATMAP)
        if hm is not None:
            probs = heatmap_problems(hm)
            check(not probs, f"hourly_heatmap.json: {len((hm or {}).get('items') or {}) if isinstance(hm, dict) else 0} item(s), 168 CT cells each, counts consistent"
                  + (f" ({'; '.join(probs[:4])})" if probs else ""))
            cyc = (latest or {}).get("cycle_metrics") or {} if isinstance(latest, dict) else {}
            if isinstance(hm, dict) and isinstance(hm.get("items"), dict):
                orphan = [k for k, e in hm["items"].items() if not (isinstance(cyc.get(k), dict) and isinstance(e, dict) and cyc[k].get("fetched_at") == e.get("f"))]
                check(not orphan, "hourly_heatmap.json entries match their hourly cycle metric's fetch" + (f" (mismatch: {orphan[:5]})" if orphan else ""))

    # 4. index.html checks (including v3 badge & Full-AH section)
    if INDEX.exists():
        text = INDEX.read_text(encoding="utf-8")
        size = len(text.encode("utf-8"))
        check(size > MIN_HTML_BYTES, f"index.html size {size // 1024} KB > {MIN_HTML_BYTES // 1024} KB")
        probs = html_budget_problems(text.encode("utf-8"))
        check(not probs, probs[0] if probs else f"index.html {html_gzip_bytes(text.encode('utf-8')):,} bytes gzip -9 < {MAX_HTML_GZ_BYTES:,}")
        for needle in REQUIRED_HTML:
            check(needle in text, f"index.html contains {needle!r}")
        probs = cooldown_pick_problems(text)
        check(not probs, "index.html hero, plays and advice blocks are pure flips (no cooldown crafts)" + (f" ({'; '.join(probs[:3])})" if probs else ""))
        fah_enabled = bool(isinstance(latest, dict) and (latest.get("full_ah") or {}).get("enabled"))
        expected_badge = (
            "Battle.net 100% Full-AH + Forever AH"
            if fah_enabled
            else "Forever AH 240-item scan (Battle.net Full-AH ready)"
        )
        check(expected_badge in text, f"index.html displays mode badge {expected_badge!r}")
        probs = tab_data_problems(text, TAB_DATA.read_text(encoding="utf-8") if TAB_DATA.exists() else None)
        check(not probs, "Stats / More tab data (data/tab_data.json) present and referenced by its current version" + (f" ({'; '.join(probs)})" if probs else ""))
        for label, prob in ask_ai_problems(text, ASK_AI.read_text(encoding="utf-8") if ASK_AI.exists() else None):
            check(not prob, label + (f" ({prob})" if prob else ""))
        for label, prob in long_history_problems(
                text, FAH_HISTORY.read_bytes() if FAH_HISTORY.exists() else None,
                FAH_TRENDS.read_text(encoding="utf-8") if FAH_TRENDS.exists() else None,
                HIST_JS.read_text(encoding="utf-8") if HIST_JS.exists() else None):
            check(not prob, label + (f" ({prob})" if prob else ""))
    else:
        errors.append("index.html missing")

    # 4b. data/setup_track_record.json (scripts/flip_backtest.py) and the proven-setup gate on the page
    if TRACK_RECORD.exists():
        probs = track_record_problems(load(TRACK_RECORD), INDEX.read_text(encoding="utf-8") if INDEX.exists() else None)
        check(not probs, "setup_track_record.json consistent and the page shows only proven setups" + (f" ({'; '.join(probs[:4])})" if probs else ""))

    if EDGE_RESEARCH.exists():
        probs = edge_research_problems(load(EDGE_RESEARCH), INDEX.read_text(encoding="utf-8") if INDEX.exists() else None, load(LATEST))
        check(not probs, "edge_research.json consistent and shown (Stats card, vendor flips)" + (f" ({'; '.join(probs[:4])})" if probs else ""))
    if STRATEGY_EXP.exists():
        probs = strategy_experiment_problems(load(STRATEGY_EXP), INDEX.read_text(encoding="utf-8") if INDEX.exists() else None)
        check(not probs, "strategy_experiments.json consistent and shown on the Stats tab" + (f" ({'; '.join(probs[:4])})" if probs else ""))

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
    for path in (LATEST, ANALYSIS, SCORECARD, INDEX, HEATMAP, ASK_AI, HIST_JS, FAH_TRENDS, TAB_DATA):
        if path.exists():
            body = path.read_text(encoding="utf-8", errors="replace")
            hits = [f for f in FORBIDDEN if f in body]
            for rx in SECRET_REGEXES:
                if rx.search(body):
                    hits.append(f"regex:{rx.pattern}")
            check(not hits, f"{path.relative_to(ROOT)} free of private/secret strings" + (f" (found {hits})" if hits else ""))

    # 5b. My profits tab (profits.js reads the user's AuctionTrends ledger in the browser only)
    profits_js = ROOT / "profits.js"
    if profits_js.exists() and INDEX.exists():
        pjs = profits_js.read_text(encoding="utf-8")
        pcode = re.sub(r"/\*.*?\*/", "", pjs, flags=re.S)
        idx = INDEX.read_text(encoding="utf-8")
        check(not re.search(r"\beval\s*\(", pcode) and not re.search(r"\bnew\s+Function\b|\bFunction\s*\(", pcode),
              "profits.js parses the ledger without eval / Function")
        check('id="t-profits"' in idx and "profits.js?v=" in idx, "index.html has the My profits tab and loads profits.js")
        leaks = []
        for base in (ROOT, ROOT / "docs"):
            if not base.exists():
                continue
            for f in base.rglob("*"):
                if not f.is_file() or ".git" in f.parts:
                    continue
                rel = f.relative_to(ROOT).as_posix()
                # the fake test fixture lives in scripts/fixtures (not linked from the page); anywhere else a ledger file is a leak
                if rel.startswith("scripts/fixtures/"):
                    continue
                if f.suffix.lower() == ".lua" or "ledger_fixture" in f.name.lower() or f.name.lower().startswith("auctiontrends"):
                    leaks.append(rel)
                    continue
                if f.suffix.lower() in (".html", ".js", ".json", ".css", ".txt"):
                    try:
                        body = f.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if "AuctionTrendsDB = {" in body or "AuctionTrendsCharDB = {" in body:
                        leaks.append(rel)
        check(not leaks, "no ledger fixture or SavedVariables file in the site output or docs" + (f" (found {leaks[:5]})" if leaks else ""))
    else:
        check(False, "profits.js exists (My profits tab)")

    # 6b. Workflow template cron check (11:30 PM CT schedule)
    if WORKFLOW_TEMPLATE.exists():
        wf_text = WORKFLOW_TEMPLATE.read_text(encoding="utf-8")
        check('"30 5 * * *"' in wf_text or "'30 5 * * *'" in wf_text or "30 5 * * *" in wf_text, 'docs/update-ah.workflow.yml contains "30 5 * * *" cron')
    else:
        errors.append("docs/update-ah.workflow.yml missing")

    # 6c. Community & what's coming (data/sentiment.json from scripts/sentiment.py, lazy sentiment.js)
    sent_path = DATA_DIR / "sentiment.json"
    sent_js = ROOT / "sentiment.js"
    if INDEX.exists():
        idx = INDEX.read_text(encoding="utf-8")
        m = re.search(r'data-src="sentiment\.js\?v=([0-9a-f]{10})"', idx)
        want = hashlib.sha256(sent_js.read_bytes()).hexdigest()[:10] if sent_js.exists() else None
        check(sent_js.exists() and 'id="t-community"' in idx and m is not None and m.group(1) == want,
              "index.html has the Community tab and loads the current sentiment.js")
        plan = re.search(r'<section id="plays".*?</section>', idx, re.S)
        check(not plan or "sentiment" not in plan.group(0).lower(), "Tonight's plan does not use community sentiment")
    if sent_path.exists():
        try:
            sj = json.loads(sent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            sj = None
        probs = []
        if not isinstance(sj, dict):
            probs.append("sentiment.json does not parse")
        else:
            for k in ("schema", "label", "status", "claims", "catalysts", "buy_ahead", "generated_at_utc"):
                if k not in sj:
                    probs.append(f"missing {k}")
            if sj.get("status") not in ("ok", "stale", "unavailable"):
                probs.append("bad status")
            if "Not backtested" not in str(sj.get("label")):
                probs.append("missing not-backtested label")
            grounded = {g.get("url") for g in sj.get("grounded_sources") or [] if isinstance(g, dict)}
            for c in sj.get("claims") or []:
                srcs = [x.get("url") for x in (c.get("sources") or []) if isinstance(x, dict)]
                if not srcs or any(u not in grounded for u in srcs):
                    probs.append(f"claim {c.get('item')!r} lacks grounding sources")
                if c.get("direction") not in ("up", "down"):
                    probs.append("bad claim direction")
            for b in sj.get("buy_ahead") or []:
                if not b.get("sources"):
                    probs.append(f"buy-ahead {b.get('name')!r} has no sources")
        body = sent_path.read_text(encoding="utf-8", errors="replace")
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if (key and key in body) or any(rx.search(body) for rx in SECRET_REGEXES):
            probs.append("sentiment.json contains a key")
        check(not probs, "sentiment.json schema, sourced claims and no key" + (f" ({'; '.join(probs[:4])})" if probs else ""))
    cat_path = DATA_DIR / "catalysts.json"
    if cat_path.exists():
        try:
            import sentiment
            cp = sentiment.validate_catalysts(json.loads(cat_path.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            cp = [f"unreadable ({e})"]
        check(not cp, "catalysts.json matches the curated schema" + (f" ({'; '.join(cp[:3])})" if cp else ""))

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
