#!/usr/bin/env python3
"""Self-grading scorecard for WoW: Forever AH strategy recommendations.

Persists rolling recommendation calls in data/scorecard.json (max 60 days or
200 calls), grades them HONESTLY (scripts/honest_grade.py, the same grade as the flip
backtest) and produces summary stats fed back into the Gemini prompt.

Grading (HONEST_GRADING = "honest_v1"): a call = buy up to max_buy, relist at target_sell, 1 unit, made at its
created time, held hold_days. Once its window is covered by complete data days (data/fah_history.json.gz + the
Battle.net per-run / daily history), status = the FAIR grade: hit = fair net > 0 after the 5% cut and deposits
(filled at the buy on the creation day, sold only while the relist was the cheapest listing on 2+ scans/days);
miss = filled but net <= 0; expired = never fillable at the buy that day (no trade) or no market data to verify it;
open = window not complete. The STRICT grade and the legacy touch flag are stored alongside (call["honest"]). A call
with entry >= target can never be a hit (its net after the 5% cut is negative). Results of the older touch-based
grading are kept, labelled, under call["legacy_touch"] (nothing reads them for win rates).

Pure Python 3.12 standard library.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCORECARD_PATH = ROOT / "data" / "scorecard.json"
LATEST_PATH = ROOT / "data" / "latest.json"
ANALYSIS_PATH = ROOT / "data" / "gemini_analysis.json"
CT = ZoneInfo("America/Chicago")

MAX_AGE_DAYS = 60
MAX_CALLS = 200
DEFAULT_HOLD_DAYS = 7
AH_CUT = 0.95
STOP_LOSS_FACTOR = 0.75  # >25% below max_buy -> miss (stop-loss)
REALISTIC_GRADING = "realistic_v1"  # LEGACY touch grade (hits needed price/p10/min >= target once); see legacy_touch
HONEST_GRADING = "honest_v1"  # scripts/honest_grade.py fair grade (status) + strict alongside
ROI_CLEAN_RANGE = (-100.0, 500.0)  # graded ROIs outside this (reagent-vs-product ratios) are excluded from averages

# Strategy breakdown: map recorded call categories onto the dashboard's strategies. Categories come from the
# Gemini schema ("cooldown"|"craft"|"flip"|"shuffle"|"timing"|"farm"). "timing" calls are dip/reset swings
# (buy the late-night or mid-week dip, sell into prime time / Tue reset) = the Overnight strategy.
# "shuffle" (transmute/reagent conversions) is crafting. Anything else -> "Other".
STRATEGIES = ("Flips", "Overnight", "Cooldowns", "Crafting", "Other")
CATEGORY_TO_STRATEGY = {
    "flip": "Flips",
    "timing": "Overnight",
    "overnight": "Overnight",
    "cooldown": "Cooldowns",
    "craft": "Crafting",
    "shuffle": "Crafting",
}


def _now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def load_scorecard(path: Path = SCORECARD_PATH) -> dict:
    sc = load_json(path, {})
    if not isinstance(sc, dict):
        sc = {}
    calls = sc.get("calls")
    if not isinstance(calls, list):
        calls = []
    return {
        "version": 2,
        "updated_at_utc": sc.get("updated_at_utc"),
        "updated_at_ct": sc.get("updated_at_ct"),
        "calls": calls,
        "summary": sc.get("summary") or {},
    }


def save_scorecard(sc: dict, path: Path = SCORECARD_PATH, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    sc["version"] = 2
    sc["updated_at_utc"] = _now_iso(now)
    sc["updated_at_ct"] = now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z")
    sc["calls"] = prune_calls(sc.get("calls") or [], now)
    sc["summary"] = compute_summary(sc["calls"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return sc


def prune_calls(calls: list[dict], now: datetime) -> list[dict]:
    cutoff = now - timedelta(days=MAX_AGE_DAYS)
    kept = []
    for c in calls:
        if not isinstance(c, dict):
            continue
        created = _parse_iso(c.get("created_at_utc"))
        if created and created < cutoff:
            continue
        kept.append(c)
    kept.sort(key=lambda c: c.get("created_at_utc") or "")
    if len(kept) > MAX_CALLS:
        kept = kept[-MAX_CALLS:]
    return kept


# --------------------------------------------------------------------------- parsing helpers


def parse_gold_to_copper(value) -> int | None:
    """Extract a copper price from a numeric value or strings like '12.50g', '1.10g - 1.25g', '45s'."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # If passed explicitly as gold (small float or annotated), callers should pass copper or string.
        return int(round(value)) if value > 0 else None
    s = str(value or "").strip()
    if not s:
        return None
    # Match explicit gold values like "1,234.50g" or "12g 34s"
    m_gs = re.search(r"([\d,]+)\s*g\s*(\d+)\s*s", s, re.IGNORECASE)
    if m_gs:
        g = int(m_gs.group(1).replace(",", ""))
        sv = int(m_gs.group(2))
        return g * 10000 + sv * 100
    m_g = re.search(r"([\d,]+(?:\.\d+)?)\s*g\b", s, re.IGNORECASE)
    if m_g:
        try:
            val = float(m_g.group(1).replace(",", ""))
            return int(round(val * 10000)) if val > 0 else None
        except ValueError:
            return None
    m_s = re.search(r"([\d,]+(?:\.\d+)?)\s*s\b", s, re.IGNORECASE)
    if m_s:
        try:
            val = float(m_s.group(1).replace(",", ""))
            return int(round(val * 100)) if val > 0 else None
        except ValueError:
            return None
    return None


def parse_hold_days(hold_time: str | None) -> int:
    """Convert hold_time hints like '48h', '3-5 days', '1 week' into integer days [2..14]."""
    s = str(hold_time or "").lower()
    if not s:
        return DEFAULT_HOLD_DAYS
    m_wk = re.search(r"(\d+(?:\.\d+)?)\s*(?:w|week)", s)
    if m_wk:
        return max(2, min(14, int(round(float(m_wk.group(1)) * 7))))
    m_d = re.search(r"(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?))?\s*(?:d|day)", s)
    if m_d:
        hi = float(m_d.group(2) or m_d.group(1))
        return max(2, min(14, int(round(hi))))
    m_h = re.search(r"(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?))?\s*(?:h|hr|hour)", s)
    if m_h:
        hi = float(m_h.group(2) or m_h.group(1))
        return max(2, min(14, int(round(max(48.0, hi) / 24.0))))
    return DEFAULT_HOLD_DAYS


def _norm_name(name: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]+", " ", str(name or "").lower())).strip()


def build_price_index(latest: dict) -> tuple[dict[int, dict], dict[str, dict]]:
    """Index current market prices by item_id and normalized item name."""
    by_id: dict[int, dict] = {}
    by_name: dict[str, dict] = {}

    def register(item_id, name, price, median=None, min_p=None, p10=None, mv=None, spd=None, priority=0):
        iid = int(item_id) if isinstance(item_id, (int, float)) and not isinstance(item_id, bool) and item_id > 0 else None
        nm = str(name or "").strip()
        p = _num(price) or _num(p10) or _num(median) or _num(min_p)
        if not p or p <= 0:
            return
        rec = {
            "item_id": iid,
            "name": nm,
            "price": int(round(p)),
            "p10_unit": int(round(p10)) if _num(p10) else None,
            "median_unit": int(round(median)) if _num(median) else None,
            "min_unit": int(round(min_p)) if _num(min_p) else None,
            "market_value": int(round(mv)) if _num(mv) else None,
            "sold_per_day": round(float(spd), 2) if _num(spd) else None,
            "_priority": priority,
        }
        if iid is not None and (iid not in by_id or priority >= by_id[iid]["_priority"]):
            by_id[iid] = rec
        if nm:
            key = _norm_name(nm)
            if key and (key not in by_name or priority >= by_name[key]["_priority"]):
                by_name[key] = rec

    # Lower priority sources first
    for d in latest.get("deals") or []:
        if isinstance(d, dict):
            register(
                d.get("item_id"), d.get("name"),
                d.get("unit_buyout"), d.get("market_value"), d.get("unit_buyout"), None,
                d.get("market_value"), d.get("sold_per_day"), priority=1,
            )

    movers = latest.get("movers") or {}
    for win in ("d7", "h24"):
        for side in ("risers", "fallers"):
            for m in (movers.get(win) or {}).get(side) or []:
                if isinstance(m, dict):
                    register(
                        m.get("item_id"), m.get("name"),
                        m.get("median_unit"), m.get("median_unit"), m.get("min_unit"), None,
                        m.get("market_value"), m.get("sold_per_day"), priority=2,
                    )

    crafting = latest.get("crafting") or {}
    for prof_rows in crafting.values():
        if not isinstance(prof_rows, list):
            continue
        for r in prof_rows:
            if not isinstance(r, dict):
                continue
            item = r.get("item") or {}
            register(
                item.get("item_id"), item.get("name"),
                r.get("unit_value"), r.get("unit_value"), None, None,
                r.get("unit_value"), r.get("sold_per_day"), priority=2,
            )

    # Expanded market scan items (higher priority than deals/movers)
    for it in (latest.get("expanded_market") or latest.get("market_items") or []):
        if isinstance(it, dict):
            register(
                it.get("item_id"), it.get("name"),
                it.get("price"), it.get("median_unit"), it.get("min_unit"), it.get("p10_unit"),
                it.get("market_value"), it.get("sold_per_day"), priority=3,
            )

    # Core tracked items (highest priority)
    for it in latest.get("tracked_items") or []:
        if isinstance(it, dict):
            register(
                it.get("item_id"), it.get("name"),
                it.get("price"), it.get("median_unit"), it.get("min_unit"), it.get("p10_unit"),
                it.get("market_value"), it.get("sold_per_day"), priority=4,
            )

    return by_id, by_name


def _match_item_in_text(text: str, by_name: dict[str, dict]) -> dict | None:
    norm = _norm_name(text)
    if not norm:
        return None
    if norm in by_name:
        return by_name[norm]
    # Prefer longest matching known item name inside text
    best_rec = None
    best_len = 0
    for key, rec in by_name.items():
        if len(key) < 4:
            continue
        if key in norm and len(key) > best_len:
            best_rec = rec
            best_len = len(key)
    return best_rec


def _copper_from_gold_field(raw) -> int | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return int(round(float(raw) * 10000))
    return parse_gold_to_copper(raw)


def _action_to_call(action: dict, by_id: dict[int, dict], by_name: dict[str, dict], created_utc: str, source_engine: str) -> dict | None:
    title = str(action.get("title") or "").strip()
    if not title:
        return None
    cat = str(action.get("category") or "craft").lower()
    if cat == "timing":
        # Pure timing advice without a specific single item is not meaningfully price-gradable
        if not action.get("item_id") and not action.get("item_name"):
            return None

    matched = None
    raw_iid = action.get("item_id")
    if isinstance(raw_iid, int) and raw_iid in by_id:
        matched = by_id[raw_iid]
    if not matched and action.get("item_name"):
        matched = _match_item_in_text(str(action.get("item_name")), by_name)
    if not matched:
        # Try matching target/sell text first (especially for crafts/cooldowns), then title, then buy text
        for candidate_text in (action.get("sell_target") or "", title, action.get("buy_target") or ""):
            matched = _match_item_in_text(candidate_text, by_name)
            if matched:
                break

    item_id = int(raw_iid) if isinstance(raw_iid, int) else (matched["item_id"] if matched else None)
    item_name = str(action.get("item_name") or (matched["name"] if matched else "") or title).strip()

    # Determine max_buy_copper and target_sell_copper
    max_buy = _copper_from_gold_field(action.get("max_buy_gold")) or parse_gold_to_copper(action.get("max_buy") or action.get("buy_target"))
    target_sell = _copper_from_gold_field(action.get("target_sell_gold")) or parse_gold_to_copper(action.get("target_sell") or action.get("sell_target"))

    # For cooldowns/crafts, "buy_target" is often a reagent unit price while "sell_target" is product price;
    # if we matched the finished product and sell_target exists, keep both but ensure max_buy isn't absurdly small
    # compared to target_sell (still store exact parsed values for transparency).
    cur_price = matched["price"] if matched else None
    if max_buy is None and cur_price:
        max_buy = cur_price
    if target_sell is None and max_buy:
        # No explicit sell target -> cannot grade meaningfully
        return None
    if max_buy is None or max_buy <= 0 or target_sell is None or target_sell <= 0:
        return None

    hold_days = int(action.get("hold_days")) if isinstance(action.get("hold_days"), int) else parse_hold_days(action.get("hold_time"))
    hold_days = max(2, min(14, hold_days))
    created_dt = _parse_iso(created_utc) or datetime.now(timezone.utc)
    expires_dt = created_dt + timedelta(days=hold_days)

    sig = f"{created_utc[:10]}|{item_id or _norm_name(item_name)}|{cat}|{_norm_name(title)[:40]}"
    call_id = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]

    return {
        "call_id": call_id,
        "title": title[:120],
        "category": cat,
        "item_id": item_id,
        "item_name": item_name[:80],
        "max_buy_copper": max_buy,
        "target_sell_copper": target_sell,
        "buy_text": str(action.get("max_buy") or action.get("buy_target") or "")[:120],
        "sell_text": str(action.get("target_sell") or action.get("sell_target") or "")[:120],
        "hold_time": str(action.get("hold_time") or f"{hold_days}d")[:40],
        "hold_days": hold_days,
        "confidence": str(action.get("confidence") or "medium").lower(),
        "source_engine": source_engine[:80],
        "created_at_utc": _now_iso(created_dt),
        "expires_at_utc": _now_iso(expires_dt),
        "entry_price_copper": cur_price,
        "min_observed_copper": cur_price,
        "max_observed_copper": cur_price,
        "max_after_buy_copper": cur_price if (cur_price is not None and cur_price <= max_buy) else None,
        "max_realistic_copper": cur_price,
        "max_realistic_after_buy_copper": cur_price if (cur_price is not None and cur_price <= max_buy) else None,
        "ever_hit_buy": bool(cur_price is not None and cur_price <= max_buy),
        "last_price_copper": cur_price,
        "last_checked_utc": _now_iso(created_dt) if cur_price is not None else None,
        "status": "open",
        "graded_at_utc": None,
        "grade_reason": None,
        "theoretical_net_roi_pct": None,
    }


def _flip_to_call(flip: dict, by_id: dict[int, dict], by_name: dict[str, dict], created_utc: str, source_engine: str) -> dict | None:
    item_name = str(flip.get("item") or "").strip()
    if not item_name:
        return None
    action = {
        "title": f"Flip: {item_name}",
        "category": "flip",
        "item_name": item_name,
        "buy_target": flip.get("buy_below") or "",
        "sell_target": flip.get("target_sell") or "",
        "hold_time": "5d",
        "confidence": "high" if flip.get("risk") == "low" else "medium",
    }
    return _action_to_call(action, by_id, by_name, created_utc, source_engine)


# --------------------------------------------------------------------------- grading


def track_observations(sc: dict, latest: dict, now: datetime | None = None) -> None:
    """Update the observed-price fields of open calls from this run's prices (last / min / max observed, legacy
    "realistic" highs): transparency only, they never decide a grade."""
    now = now or datetime.now(timezone.utc)
    now_iso = _now_iso(now)
    by_id, by_name = build_price_index(latest)
    for call in sc.get("calls") or []:
        if call.get("status") != "open":
            continue
        iid = call.get("item_id")
        rec = by_id.get(int(iid)) if isinstance(iid, int) else None
        if not rec:
            rec = _match_item_in_text(call.get("item_name") or "", by_name)
        if rec and rec.get("item_id") and not call.get("item_id"):
            call["item_id"] = rec["item_id"]
        if not rec:
            continue
        price, min_unit, median_unit, p10_unit = rec["price"], rec.get("min_unit"), rec.get("median_unit"), rec.get("p10_unit")
        low_obs = min(v for v in (price, min_unit) if isinstance(v, (int, float)) and v > 0)
        high_obs = max(v for v in (price, median_unit) if isinstance(v, (int, float)) and v > 0)
        real_obs = int(max(v for v in (price, p10_unit, min_unit) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0))
        max_buy = call.get("max_buy_copper") or 0
        call["last_price_copper"] = price
        call["last_checked_utc"] = now_iso
        if call.get("min_observed_copper") is None or low_obs < call["min_observed_copper"]:
            call["min_observed_copper"] = low_obs
        if call.get("max_observed_copper") is None or high_obs > call["max_observed_copper"]:
            call["max_observed_copper"] = high_obs
        if max_buy > 0 and call["min_observed_copper"] <= max_buy:
            call["ever_hit_buy"] = True
        if call.get("ever_hit_buy") and (call.get("max_after_buy_copper") is None or high_obs > call["max_after_buy_copper"]):
            call["max_after_buy_copper"] = high_obs
        if call.get("max_realistic_copper") is None or real_obs > call["max_realistic_copper"]:
            call["max_realistic_copper"] = real_obs
        if call.get("ever_hit_buy") and (call.get("max_realistic_after_buy_copper") is None or real_obs > call["max_realistic_after_buy_copper"]):
            call["max_realistic_after_buy_copper"] = real_obs


def load_market():
    """(honest_grade.Market over data/fah_history.json.gz + data/full_ah_history.json.gz, {item id: vendor copper});
    (None, {}) when the histories are unavailable."""
    try:
        import bnet_ah  # noqa: PLC0415  (lazy: keeps quant_engine -> scorecard imports light)
        import fah_history  # noqa: PLC0415
        import honest_grade  # noqa: PLC0415
        fah = fah_history.load(ROOT / "data" / fah_history.HISTORY_NAME)
        bnet = bnet_ah.load_full_ah_history()
        if not fah and not (bnet or {}).get("items"):
            return None, {}
        cat = load_json(ROOT / "data" / "item_catalog.json", {})
        vendor = {int(k): int(v["vendor_sell"]) for k, v in (cat.items() if isinstance(cat, dict) else [])
                  if str(k).isdigit() and isinstance(v, dict) and isinstance(v.get("vendor_sell"), (int, float)) and v["vendor_sell"] > 0}
        latest = load_json(ROOT / "data" / "latest.json", {})
        return honest_grade.Market(fah or {}, bnet or {}, honest_grade.turnover_ratios(latest)), vendor
    except Exception as e:  # noqa: BLE001  (grading must never break the run)
        print(f"[scorecard] WARN honest grading unavailable ({e})", file=sys.stderr)
        return None, {}


def _slim_grade(g: dict) -> dict:
    return {k: g.get(k) for k in ("status", "filled", "sold", "net_c", "dep_c", "win", "held_obs", "q_obs", "q_days") if k in g}


def honest_grade_calls(sc: dict, market, vendor: dict | None = None, now: datetime | None = None) -> int:
    """Grade every call that is open or not yet honestly graded (module docstring). Touch-based results of the older
    grader move to call["legacy_touch"] first. Returns the number of calls that got a final honest grade now."""
    import honest_grade  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    vendor = vendor or {}
    done = 0
    for c in sc.get("calls") or []:
        if not isinstance(c, dict) or (c.get("grading") == HONEST_GRADING and c.get("status") != "open"):
            continue
        if c.get("status") in ("hit", "miss", "expired") and "legacy_touch" not in c:
            suspect = (c.get("status") == "hit" and c.get("grading") is None and isinstance(c.get("last_price_copper"), (int, float))
                       and isinstance(c.get("target_sell_copper"), (int, float)) and c["last_price_copper"] < c["target_sell_copper"])
            c["legacy_touch"] = {"status": c["status"], "grade_reason": c.get("grade_reason"), "grading": c.get("grading") or "touch",
                                 "theoretical_net_roi_pct": c.get("theoretical_net_roi_pct"), "graded_at_utc": c.get("graded_at_utc"),
                                 "median_touch_suspect": bool(c.get("median_touch_suspect") or suspect)}
            c.pop("median_touch_suspect", None)
        iid, buy, sell = c.get("item_id"), c.get("max_buy_copper"), c.get("target_sell_copper")
        created = c.get("created_at_utc")
        hold_h = 24 * max(2, min(14, int(c.get("hold_days") or DEFAULT_HOLD_DAYS)))
        expires = _parse_iso(c.get("expires_at_utc"))
        prev = c.get("status")
        c["grading"] = HONEST_GRADING
        known = market is not None and isinstance(iid, int) and market.known(iid)
        if not known or not created or not isinstance(buy, (int, float)) or not isinstance(sell, (int, float)) or buy <= 0 or sell <= 0:
            if expires and now >= expires:
                c.update(status="expired", grade_reason="no_market_data", theoretical_net_roi_pct=None,
                         graded_at_utc=c.get("expires_at_utc"))
            else:
                c.update(status="open", grade_reason=None, theoretical_net_roi_pct=None, graded_at_utc=None)
            done += prev != c["status"] and c["status"] != "open"
            continue
        g = honest_grade.grade_both(market, iid, created, hold_h, int(buy), int(sell), 1, vendor.get(iid))
        fair, strict = g["fair"], g["strict"]
        c["honest"] = {"fair": _slim_grade(fair), "strict": _slim_grade(strict), "touch": strict.get("touch"),
                       "unit": 1, "hold_h": hold_h}
        _fill, days = honest_grade.window_days(created, hold_h)
        closed = (days[-1] + "T23:59:59Z") if days else created
        if fair["status"] == "graded":
            c.update(status="hit" if fair["win"] else "miss", grade_reason="honest_fair_win" if fair["win"] else "honest_fair_loss",
                     theoretical_net_roi_pct=round(fair["net_c"] / buy * 100.0, 1), graded_at_utc=closed)
        elif fair["status"] == "unfilled":
            c.update(status="expired", grade_reason="never_fillable_at_buy", theoretical_net_roi_pct=None, graded_at_utc=closed)
        elif fair["status"] in ("unobserved", "invalid") and g["complete"]:
            c.update(status="expired", grade_reason="no_market_data", theoretical_net_roi_pct=None, graded_at_utc=closed)
        else:
            c.update(status="open", grade_reason=None, theoretical_net_roi_pct=None, graded_at_utc=None)
        done += c["status"] != "open" and (prev == "open" or prev != c["status"])
    return int(done)


def grade_open_calls(sc: dict, latest: dict, now: datetime | None = None, market=None, vendor: dict | None = None) -> int:
    """Track this run's prices on open calls, then grade every call honestly (honest_grade_calls) from the stored
    histories (market: an honest_grade.Market; default: the repo's data files). Returns count newly graded."""
    track_observations(sc, latest, now)
    if market is None:
        market, vendor = load_market()
    return honest_grade_calls(sc, market, vendor, now)


def record_new_calls(sc: dict, analysis: dict, latest: dict, now: datetime | None = None) -> int:
    """Append new calls from analysis['top_actions'] (and top flip_candidates not already listed)."""
    now = now or datetime.now(timezone.utc)
    created_utc = str(analysis.get("generated_at_utc") or _now_iso(now))
    engine = str(analysis.get("pass2_model") or analysis.get("engine") or "unknown")
    by_id, by_name = build_price_index(latest)

    calls = sc.setdefault("calls", [])
    existing_ids = {c.get("call_id") for c in calls}
    open_keys = {
        (c.get("item_id") or _norm_name(c.get("item_name")), c.get("category"))
        for c in calls
        if c.get("status") == "open"
    }

    added = 0
    for act in analysis.get("top_actions") or []:
        if not isinstance(act, dict):
            continue
        call = _action_to_call(act, by_id, by_name, created_utc, engine)
        if not call:
            continue
        key = (call.get("item_id") or _norm_name(call.get("item_name")), call.get("category"))
        if call["call_id"] in existing_ids or key in open_keys:
            continue
        calls.append(call)
        existing_ids.add(call["call_id"])
        open_keys.add(key)
        added += 1

    for fl in (analysis.get("flip_candidates") or [])[:3]:
        if not isinstance(fl, dict):
            continue
        call = _flip_to_call(fl, by_id, by_name, created_utc, engine)
        if not call:
            continue
        key = (call.get("item_id") or _norm_name(call.get("item_name")), call.get("category"))
        if call["call_id"] in existing_ids or key in open_keys:
            continue
        calls.append(call)
        existing_ids.add(call["call_id"])
        open_keys.add(key)
        added += 1

    return added


def strategy_for_call(call: dict) -> str:
    cat = str((call or {}).get("category") or "").strip().lower()
    return CATEGORY_TO_STRATEGY.get(cat, "Other")


def _clean_rois(calls: list[dict]) -> tuple[list[float], int]:
    rois = [float(c["theoretical_net_roi_pct"]) for c in calls if isinstance(c.get("theoretical_net_roi_pct"), (int, float))]
    lo, hi = ROI_CLEAN_RANGE
    clean = [r for r in rois if lo <= r <= hi]
    return clean, len(rois) - len(clean)


def compute_strategy_breakdown(calls: list[dict]) -> dict:
    """Per-strategy hit rate and realized ROI from existing (already graded) records; never re-grades.

    win_rate_pct = hits / (hits + misses) (expired = never reached max buy, excluded like the summary).
    realized_roi_pct = mean graded net ROI (theoretical_net_roi_pct of hit/miss calls, after 5% AH cut)
    over values inside ROI_CLEAN_RANGE; roi_n counts the values used, roi_excluded the outliers dropped."""
    out: dict[str, dict] = {}
    for strat in STRATEGIES:
        group = [c for c in calls if isinstance(c, dict) and strategy_for_call(c) == strat]
        hits = [c for c in group if c.get("status") == "hit"]
        misses = [c for c in group if c.get("status") == "miss"]
        expired = sum(1 for c in group if c.get("status") == "expired")
        opens = sum(1 for c in group if c.get("status") == "open")
        hm = len(hits) + len(misses)
        clean, excluded = _clean_rois(hits + misses)
        out[strat] = {
            "calls": len(group),
            "hits": len(hits),
            "misses": len(misses),
            "expired": expired,
            "open": opens,
            "graded": hm + expired,
            "win_rate_pct": round(len(hits) / hm * 100.0, 1) if hm else None,
            "realized_roi_pct": round(sum(clean) / len(clean), 1) if clean else None,
            "roi_n": len(clean),
            "roi_excluded": excluded,
        }
    return out


def compute_summary(calls: list[dict]) -> dict:
    total = len(calls)
    hits = [c for c in calls if c.get("status") == "hit"]
    misses = [c for c in calls if c.get("status") == "miss"]
    expired = [c for c in calls if c.get("status") == "expired"]
    opens = [c for c in calls if c.get("status") == "open"]

    graded_hits_misses = len(hits) + len(misses)
    win_rate = round(len(hits) / graded_hits_misses * 100.0, 1) if graded_hits_misses else None

    # Cap insane craft-reagent ratios out of average ROI if extreme (>500%)
    clean_rois, _excluded = _clean_rois(hits + misses)
    avg_roi = round(sum(clean_rois) / len(clean_rois), 1) if clean_rois else None

    def slim(c: dict) -> dict:
        return {
            "call_id": c.get("call_id"),
            "title": c.get("title"),
            "item_name": c.get("item_name"),
            "category": c.get("category"),
            "status": c.get("status"),
            "max_buy_copper": c.get("max_buy_copper"),
            "target_sell_copper": c.get("target_sell_copper"),
            "last_price_copper": c.get("last_price_copper"),
            "theoretical_net_roi_pct": c.get("theoretical_net_roi_pct"),
            "grade_reason": c.get("grade_reason"),
            "created_at_utc": c.get("created_at_utc"),
            "graded_at_utc": c.get("graded_at_utc"),
        }

    recent_hits = [slim(c) for c in sorted(hits, key=lambda x: x.get("graded_at_utc") or "", reverse=True)[:5]]
    recent_misses = [slim(c) for c in sorted(misses + expired, key=lambda x: x.get("graded_at_utc") or "", reverse=True)[:5]]

    return {
        "total_calls": total,
        "graded_calls": graded_hits_misses + len(expired),
        "hits": len(hits),
        "misses": len(misses),
        "expired": len(expired),
        "open_calls": len(opens),
        "win_rate_pct": win_rate,
        "avg_net_roi_pct": avg_roi,
        "recent_hits": recent_hits,
        "recent_misses": recent_misses,
        "median_touch_suspect_hits": sum(1 for c in calls if (c.get("legacy_touch") or {}).get("median_touch_suspect")
                                         or (c.get("status") == "hit" and c.get("median_touch_suspect"))),
        "by_strategy": compute_strategy_breakdown(calls),
        "grading": HONEST_GRADING,
        "strict_wins": sum(1 for c in hits + misses if (((c.get("honest") or {}).get("strict") or {}).get("win"))),
        "legacy_touch": _legacy_summary(calls),
    }


def _legacy_summary(calls: list[dict]) -> dict:
    """LEGACY touch grade (the old scorecard rule, before honest_v1), for comparison only."""
    lt = [c["legacy_touch"] for c in calls if isinstance(c.get("legacy_touch"), dict)]
    h = sum(1 for x in lt if x.get("status") == "hit")
    m = sum(1 for x in lt if x.get("status") == "miss")
    return {"label": "legacy touch grade (old rule: a price observation reached the target)", "hits": h, "misses": m,
            "win_rate_pct": round(h / (h + m) * 100.0, 1) if h + m else None}


def _fmt_g(copper) -> str:
    if not isinstance(copper, (int, float)):
        return "n/a"
    return f"{copper / 10000:.2f}g"


def format_summary_for_prompt(sc: dict) -> str:
    s = sc.get("summary") or compute_summary(sc.get("calls") or [])
    if not s.get("total_calls"):
        return "No prior calls graded yet (first scorecard run)."
    wr = f"{s['win_rate_pct']:.1f}%" if isinstance(s.get("win_rate_pct"), (int, float)) else "n/a (0 hit/miss graded)"
    roi = f"{s['avg_net_roi_pct']:+.1f}%" if isinstance(s.get("avg_net_roi_pct"), (int, float)) else "n/a"
    lines = [
        "Graded honestly (fair grade: filled at the buy, sold only while the relist was the cheapest listing, after the 5% cut and deposits).",
        f"Track record: {s['total_calls']} total calls | {s['graded_calls']} graded ({s['hits']} hits, {s['misses']} misses, {s.get('expired', 0)} expired) | {s['open_calls']} open | Win rate: {wr} | Avg net ROI: {roi}"
    ]
    by_strat = s.get("by_strategy") or compute_strategy_breakdown(sc.get("calls") or [])
    strat_bits = []
    for name in STRATEGIES:
        st = by_strat.get(name) or {}
        if not st.get("calls"):
            continue
        wr_s = f"{st['win_rate_pct']:.0f}%" if isinstance(st.get("win_rate_pct"), (int, float)) else "n/a"
        roi_s = f"{st['realized_roi_pct']:+.0f}%" if isinstance(st.get("realized_roi_pct"), (int, float)) else "n/a"
        strat_bits.append(f"{name} {wr_s} win ({st['hits']}/{st['hits'] + st['misses']}), ROI {roi_s}")
    if strat_bits:
        lines.append("By strategy: " + " | ".join(strat_bits))
    if s.get("recent_hits"):
        lines.append("Recent hits:")
        for h in s["recent_hits"][:3]:  # 3 each keeps the Gemini prompt under its size budget
            lines.append(f"  - HIT [{h.get('category')}] {h.get('item_name')}: buy<={_fmt_g(h.get('max_buy_copper'))} -> sell {_fmt_g(h.get('target_sell_copper'))} ({h.get('theoretical_net_roi_pct')}% net)")
    if s.get("recent_misses"):
        lines.append("Recent misses/expired (AVOID repeating these mistakes):")
        for m in s["recent_misses"][:3]:
            lines.append(f"  - {str(m.get('status')).upper()} [{m.get('category')}] {m.get('item_name')}: reason={m.get('grade_reason')} buy<={_fmt_g(m.get('max_buy_copper'))} target={_fmt_g(m.get('target_sell_copper'))} last={_fmt_g(m.get('last_price_copper'))}")
    return "\n".join(lines)


def initialize_if_missing(
    scorecard_path: Path = SCORECARD_PATH,
    latest_path: Path = LATEST_PATH,
    analysis_path: Path = ANALYSIS_PATH,
) -> dict:
    """Create data/scorecard.json from existing latest.json + gemini_analysis.json if missing."""
    sc = load_scorecard(scorecard_path)
    latest = load_json(latest_path, {}) or {}
    analysis = load_json(analysis_path, {}) or {}
    if not scorecard_path.exists() and isinstance(latest, dict) and isinstance(analysis, dict) and analysis.get("top_actions"):
        record_new_calls(sc, analysis, latest)
        save_scorecard(sc, scorecard_path)
    elif scorecard_path.exists():
        grade_open_calls(sc, latest)
        save_scorecard(sc, scorecard_path)
    return sc


def main() -> int:
    sc = initialize_if_missing()
    s = sc.get("summary") or {}
    print(
        f"[scorecard] total={s.get('total_calls', 0)} open={s.get('open_calls', 0)} "
        f"hits={s.get('hits', 0)} misses={s.get('misses', 0)} win_rate={s.get('win_rate_pct')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
