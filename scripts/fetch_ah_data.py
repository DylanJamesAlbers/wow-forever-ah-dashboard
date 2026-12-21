#!/usr/bin/env python3
"""Fetch WoW: Forever auction-house data for US PvE Alliance (us-111).

Pure standard library. All requests go to the Forever AH REST API
sequentially, with >= 1.25s spacing, a 30s timeout and exponential
backoff on 429/503/transient network errors.

Output: data/latest.json (plus data/item_ids_cache.json for resolved IDs).
"""

from __future__ import annotations

import json
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://forever-ah.com/v1"
HOUSE_KEY = 3
REALM_LABEL = "US PvE Alliance (us-111)"
USER_AGENT = "wow-forever-ah-dashboard/1.0"
TIMEOUT_S = 30
MIN_INTERVAL_S = 1.25
MAX_RETRIES = 5
RETRY_STATUS = {429, 500, 502, 503, 504}  # 500/502/504 appear transiently under load
AH_CUT = 0.95
CT = ZoneInfo("America/Chicago")

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CACHE_PATH = DATA_DIR / "item_ids_cache.json"
OUT_PATH = DATA_DIR / "latest.json"

# key -> (item_id, display name)
TRACKED = {
    "mooncloth": (14342, "Mooncloth"),
    "felcloth": (14256, "Felcloth"),
    "arcanite_bar": (12360, "Arcanite Bar"),
    "arcane_crystal": (12363, "Arcane Crystal"),
    "thorium_bar": (12359, "Thorium Bar"),
    "legionite_bar": (251290, "Legionite Bar"),
    "fel_crystal": (248819, "Fel Crystal"),
    "black_lotus": (13468, "Black Lotus"),
    "dreamfoil": (13463, "Dreamfoil"),
    "mountain_silversage": (13465, "Mountain Silversage"),
    "flask_supreme_power": (13512, "Flask of Supreme Power"),
    "flask_distilled_wisdom": (13511, "Flask of Distilled Wisdom"),
    "flask_natural_swiftness": (274276, "Flask of Natural Swiftness"),
    "flask_natural_precision": (274275, "Flask of Natural Precision"),
    "flask_natural_aggression": (274274, "Flask of Natural Aggression"),
    "flask_natural_accuracy": (274273, "Flask of Natural Accuracy"),
}

EXTRA_ITEM_NAMES = ["Heavy Thorium Bar", "Marefoil", "Demonsage", "Death Lotus"]

# Every tracked item gets daily history (both charts + cooldown margins).
HISTORY_KEYS = list(TRACKED.keys())

PROFESSIONS = {"alchemy": 171, "tailoring": 197}

_last_request_at = 0.0


def log(msg: str) -> None:
    print(f"[fetch] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- HTTP


def _throttle() -> None:
    global _last_request_at
    wait = MIN_INTERVAL_S - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def api_get(path: str, params: dict | None = None):
    """GET a Forever AH endpoint, politely, with retries. Returns parsed JSON."""
    url = f"{BASE_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, safe=",")
    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        _throttle()
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        retry_after = 0.0
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and set(payload) == {"error"} and "busy" in str(payload["error"]).lower():
                raise RuntimeError(f"server busy: {payload['error']}")
            return payload
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS:
                raise
            last_err = e
            try:
                retry_after = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                retry_after = 0.0
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, RuntimeError) as e:
            last_err = e
        if attempt == MAX_RETRIES:
            break
        delay = min(max(2 ** (attempt + 1), retry_after), 60)
        log(f"retry {attempt + 1}/{MAX_RETRIES} in {delay:.0f}s for {path} ({last_err})")
        time.sleep(delay)
    raise RuntimeError(f"giving up on {url}: {last_err}")


def safe_get(path: str, params: dict | None = None, default=None):
    try:
        return api_get(path, params)
    except Exception as e:  # noqa: BLE001 - one failed endpoint should not kill the run
        log(f"WARN {path} failed: {e}")
        return default


# --------------------------------------------------------------------------- helpers


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def best_price(point: dict | None):
    """p10 first (what you can realistically buy/sell at), then min, then median."""
    if not point:
        return None
    for k in ("p10_unit", "min_unit", "median_unit"):
        v = num(point.get(k))
        if v is not None and v > 0:
            return v
    return None


def sold_per_day(row: dict):
    v = num(row.get("sold_per_day"))
    if v is None:
        v = num((row.get("stats") or {}).get("sold_per_day"))
    return v or 0.0


def pct_change(new, old):
    if new is None or not old:
        return None
    return round((new - old) / old * 100, 2)


# --------------------------------------------------------------------------- item IDs


def resolve_extra_items() -> dict:
    cache = load_json(CACHE_PATH, {})
    if not isinstance(cache, dict):
        cache = {}
    changed = False
    for name in EXTRA_ITEM_NAMES:
        if isinstance(cache.get(name), int):
            continue
        results = safe_get("/items/search", {"q": name}, default=[])
        if isinstance(results, dict):
            results = results.get("rows") or results.get("items") or []
        match = next(
            (r for r in results if isinstance(r, dict) and str(r.get("name", "")).lower() == name.lower()),
            None,
        )
        if match and isinstance(match.get("item_id"), int):
            cache[name] = match["item_id"]
            changed = True
            log(f"resolved {name} -> {match['item_id']}")
        else:
            log(f"could not resolve {name}; skipping")
    if changed:
        CACHE_PATH.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {k: v for k, v in cache.items() if k in EXTRA_ITEM_NAMES and isinstance(v, int)}


# --------------------------------------------------------------------------- market


def market_row_to_item(row: dict, key: str | None) -> dict:
    item = row.get("item") or {}
    cur = row.get("current") or {}
    stats = row.get("stats") or {}
    return {
        "key": key,
        "item_id": item.get("item_id"),
        "name": item.get("name"),
        "quality": item.get("quality"),
        "item_class": item.get("item_class"),
        "item_subclass": item.get("item_subclass"),
        "vendor_sell": item.get("sell_price"),
        "ts": cur.get("ts"),
        "min_unit": cur.get("min_unit"),
        "p10_unit": cur.get("p10_unit"),
        "median_unit": cur.get("median_unit"),
        "mean_unit": cur.get("mean_unit"),
        "quantity": cur.get("quantity"),
        "listings": cur.get("listings"),
        "price": best_price(cur),
        "prev_median_unit": row.get("prev_median_unit"),
        "prev_min_unit": row.get("prev_min_unit"),
        "median_change_pct": row.get("median_change_pct"),
        "min_change_pct": row.get("min_change_pct"),
        "market_value": stats.get("market_value"),
        "historical_value": stats.get("historical_value"),
        "trend_pct": stats.get("trend_pct"),
        "days_seen": stats.get("days_seen"),
        "sold_per_day": stats.get("sold_per_day"),
    }


def fetch_market(id_to_key: dict) -> tuple[list, dict]:
    ids = ",".join(str(i) for i in id_to_key)
    data = safe_get(f"/houses/{HOUSE_KEY}/market", {"ids": ids}, default={}) or {}
    rows = data.get("rows") or []
    items = []
    for row in rows:
        iid = (row.get("item") or {}).get("item_id")
        items.append(market_row_to_item(row, id_to_key.get(iid)))
    return items, data


# --------------------------------------------------------------------------- history


def date_key(ts) -> str | None:
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    if isinstance(ts, str) and len(ts) >= 10:
        return ts[:10]
    return None


def fetch_history(item_id: int, max_days: int = 8) -> list | None:
    data = safe_get(f"/houses/{HOUSE_KEY}/items/{item_id}/history", {"resolution": "day"})
    if not data:
        return None
    by_date: dict[str, dict] = {}
    for p in data.get("points") or []:
        d = date_key(p.get("ts"))
        if d:
            by_date[d] = p  # last point for a date wins
    out = []
    for d in sorted(by_date)[-max_days:]:
        p = by_date[d]
        out.append(
            {
                "date": d,
                "min_unit": p.get("min_unit"),
                "p10_unit": p.get("p10_unit"),
                "median_unit": p.get("median_unit"),
                "mean_unit": p.get("mean_unit"),
                "quantity": p.get("quantity"),
                "listings": p.get("listings"),
                "price": best_price(p),
            }
        )
    return out


def price_by_date(history: dict, key: str) -> dict:
    return {p["date"]: p["price"] for p in history.get(key, {}).get("points", []) if p.get("price")}


# --------------------------------------------------------------------------- crafting


def fetch_crafting(profession_id: int) -> list | None:
    data = safe_get(f"/houses/{HOUSE_KEY}/crafting", {"profession": profession_id, "limit": 100})
    if not data:
        return None
    rows = []
    for r in data.get("rows") or []:
        item = r.get("item") or {}
        if r.get("complete") is not True or not item.get("name"):
            continue
        rows.append(
            {
                "recipe_id": r.get("recipe_id"),
                "recipe_name": r.get("recipe_name"),
                "profession": r.get("profession"),
                "category": r.get("category"),
                "item": {"item_id": item.get("item_id"), "name": item.get("name"), "quality": item.get("quality")},
                "crafted_quantity": r.get("crafted_quantity"),
                "unit_value": r.get("unit_value"),
                "cost": r.get("cost"),
                "profit": r.get("profit"),
                "daily_profit": r.get("daily_profit"),
                "sold_per_day": r.get("sold_per_day"),
                "reagents": [
                    {
                        "item_id": g.get("item_id"),
                        "name": g.get("name"),
                        "quantity": g.get("quantity"),
                        "unit_price": g.get("unit_price"),
                        "source": g.get("source"),
                    }
                    for g in r.get("reagents") or []
                ],
            }
        )
    rows.sort(key=lambda x: num(x.get("profit")) or float("-inf"), reverse=True)
    return rows


# --------------------------------------------------------------------------- cooldowns


def build_cooldown_margins(history: dict, current: dict, alchemy: list) -> dict:
    """Daily net margin (copper, after 5% AH cut) per transmute/cooldown."""

    def series(product_key: str, reagent_specs: list) -> list:
        """reagent_specs: [(qty, date->price map, fallback_price)]"""
        prod = price_by_date(history, product_key)
        out = []
        for d in sorted(prod):
            cost = 0
            ok = True
            for qty, pmap, fallback in reagent_specs:
                p = pmap.get(d) if pmap else None
                if p is None:
                    p = fallback
                if p is None:
                    ok = False
                    break
                cost += qty * p
            if not ok:
                continue
            out.append({"date": d, "product": prod[d], "cost": round(cost), "net": round(prod[d] * AH_CUT) - round(cost)})
        return out

    def cur(key):
        return (current.get(key) or {}).get("price")

    def current_net(product_key, reagent_specs):
        p = cur(product_key)
        cost = 0
        for qty, _pmap, fallback in reagent_specs:
            if fallback is None:
                return None
            cost += qty * fallback
        return None if p is None else round(p * AH_CUT) - round(cost)

    out = {}

    moon_specs = [(2, price_by_date(history, "felcloth"), cur("felcloth"))]
    out["mooncloth"] = {
        "label": "Mooncloth CD",
        "formula": "round(Mooncloth x 0.95) - 2 x Felcloth",
        "product": "Mooncloth",
        "reagents": [{"name": "Felcloth", "quantity": 2}],
        "series": series("mooncloth", moon_specs),
        "current_net": current_net("mooncloth", moon_specs),
    }

    arc_specs = [
        (1, price_by_date(history, "arcane_crystal"), cur("arcane_crystal")),
        (1, price_by_date(history, "thorium_bar"), cur("thorium_bar")),
    ]
    out["arcanite"] = {
        "label": "Arcanite CD",
        "formula": "round(Arcanite Bar x 0.95) - Arcane Crystal - Thorium Bar",
        "product": "Arcanite Bar",
        "reagents": [{"name": "Arcane Crystal", "quantity": 1}, {"name": "Thorium Bar", "quantity": 1}],
        "series": series("arcanite_bar", arc_specs),
        "current_net": current_net("arcanite_bar", arc_specs),
    }

    leg_row = next((r for r in alchemy if (r.get("recipe_name") or "").lower() == "transmute: legionite"), None)
    id_to_key = {iid: k for k, (iid, _n) in TRACKED.items()}
    if leg_row:
        leg_specs, leg_reagents = [], []
        for g in leg_row.get("reagents") or []:
            key = id_to_key.get(g.get("item_id"))
            pmap = price_by_date(history, key) if key else {}
            fallback = cur(key) if key and cur(key) else num(g.get("unit_price"))
            leg_specs.append((g.get("quantity") or 1, pmap, fallback))
            leg_reagents.append({"name": g.get("name"), "quantity": g.get("quantity") or 1, "has_history": bool(pmap)})
        formula = "round(Legionite Bar x 0.95) - " + " - ".join(
            f"{r['quantity']} x {r['name']}" if r["quantity"] != 1 else r["name"] for r in leg_reagents
        )
    else:
        leg_specs = [(1, price_by_date(history, "fel_crystal"), cur("fel_crystal"))]
        leg_reagents = [{"name": "Fel Crystal", "quantity": 1, "has_history": True}]
        formula = "round(Legionite Bar x 0.95) - Fel Crystal (recipe row unavailable)"
    out["legionite"] = {
        "label": "Legionite CD",
        "formula": formula,
        "product": "Legionite Bar",
        "reagents": leg_reagents,
        "series": series("legionite_bar", leg_specs),
        "current_net": current_net("legionite_bar", leg_specs),
        "recipe_profit": leg_row.get("profit") if leg_row else None,
    }
    return out


# --------------------------------------------------------------------------- movers & deals


def mover_row(row: dict) -> dict:
    item = row.get("item") or {}
    cur = row.get("current") or {}
    return {
        "item_id": item.get("item_id"),
        "name": item.get("name"),
        "quality": item.get("quality"),
        "median_unit": cur.get("median_unit"),
        "min_unit": cur.get("min_unit"),
        "quantity": cur.get("quantity"),
        "prev_median_unit": row.get("prev_median_unit"),
        "median_change_pct": row.get("median_change_pct"),
        "sold_per_day": round(sold_per_day(row), 2),
        "market_value": (row.get("stats") or {}).get("market_value"),
    }


def fetch_movers(window: int) -> dict | None:
    data = safe_get(f"/houses/{HOUSE_KEY}/movers", {"window": window, "limit": 30})
    if not data:
        return None

    def keep(rows):
        out = []
        for r in rows or []:
            if not (r.get("item") or {}).get("name"):
                continue
            if sold_per_day(r) < 5 or (num(r.get("prev_median_unit")) or 0) < 500:
                continue
            out.append(mover_row(r))
        return out[:10]

    return {"window_hours": data.get("window_hours", window), "risers": keep(data.get("risers")), "fallers": keep(data.get("fallers"))}


def fetch_deals() -> list | None:
    data = safe_get(f"/houses/{HOUSE_KEY}/deals", {"mode": "market", "limit": 100})
    if not data:
        return None
    rows = []
    for r in data.get("rows") or []:
        item = r.get("item") or {}
        if not item.get("name"):
            continue
        disc = num(r.get("discount_pct")) or 0
        if sold_per_day(r) < 10 or (num(r.get("profit")) or 0) <= 0 or not (10 <= disc <= 80):
            continue
        rows.append(
            {
                "item_id": item.get("item_id"),
                "name": item.get("name"),
                "quality": item.get("quality"),
                "quantity": r.get("quantity"),
                "count": r.get("count"),
                "buyout": r.get("buyout"),
                "unit_buyout": r.get("unit_buyout"),
                "time_left": r.get("time_left"),
                "market_value": r.get("market_value"),
                "sold_per_day": round(sold_per_day(r), 2),
                "discount_pct": round(disc, 1),
                "profit": r.get("profit"),
                "resale_unit": r.get("resale_unit"),
                "sellable_profit": r.get("sellable_profit"),
                "days_to_sell": r.get("days_to_sell"),
            }
        )
    rows.sort(key=lambda x: num(x.get("sellable_profit")) or 0, reverse=True)
    return rows[:25]


# --------------------------------------------------------------------------- main


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    prev = load_json(OUT_PATH, {})
    stale: list[str] = []

    def keep_prev(fresh, section: str, prev_value):
        """Reuse the previous snapshot's section when an endpoint fails this run."""
        if fresh is not None:
            return fresh
        stale.append(section)
        log(f"WARN using previous snapshot for {section}")
        return prev_value

    extras = resolve_extra_items()
    id_to_key = {iid: key for key, (iid, _name) in TRACKED.items()}
    for name, iid in extras.items():
        id_to_key.setdefault(iid, name.lower().replace(" ", "_"))

    tracked_items, market_raw = fetch_market(id_to_key)
    if not tracked_items:
        log("ERROR: market endpoint returned no rows")
        return 1
    current = {it["key"]: it for it in tracked_items if it.get("key")}

    history = {}
    for key in HISTORY_KEYS:
        iid, name = TRACKED[key]
        pts = keep_prev(fetch_history(iid), f"history.{key}", (prev.get("history", {}).get(key) or {}).get("points") or [])
        history[key] = {"item_id": iid, "name": name, "points": pts}
        log(f"history {name}: {len(pts)} days")

    # 7d change from history onto the tracked rows
    for it in tracked_items:
        pts = history.get(it.get("key") or "", {}).get("points") or []
        if len(pts) >= 2:
            it["change_7d_pct"] = pct_change(pts[-1]["price"], pts[0]["price"])

    prev_craft = prev.get("crafting") or {}
    alchemy = keep_prev(fetch_crafting(PROFESSIONS["alchemy"]), "crafting.alchemy", prev_craft.get("alchemy") or [])
    tailoring = keep_prev(fetch_crafting(PROFESSIONS["tailoring"]), "crafting.tailoring", prev_craft.get("tailoring") or [])
    log(f"crafting: alchemy={len(alchemy)} tailoring={len(tailoring)}")

    cooldowns = build_cooldown_margins(history, current, alchemy)
    prev_movers = prev.get("movers") or {}
    empty_movers = {"risers": [], "fallers": []}
    movers = {
        "h24": keep_prev(fetch_movers(24), "movers.h24", prev_movers.get("h24") or {"window_hours": 24, **empty_movers}),
        "d7": keep_prev(fetch_movers(168), "movers.d7", prev_movers.get("d7") or {"window_hours": 168, **empty_movers}),
    }
    deals = keep_prev(fetch_deals(), "deals", prev.get("deals") or [])
    log(f"movers h24={len(movers['h24']['risers'])}/{len(movers['h24']['fallers'])} deals={len(deals)}")

    out = {
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": now.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z"),
        "realm": REALM_LABEL,
        "house": market_raw.get("house") or {"house_key": HOUSE_KEY},
        "as_of": market_raw.get("as_of"),
        "ah_cut": 0.05,
        "extra_item_ids": extras,
        "tracked_items": tracked_items,
        "history": history,
        "cooldown_margins": cooldowns,
        "crafting": {"alchemy": alchemy, "tailoring": tailoring},
        "movers": movers,
        "deals": deals,
        "stale_sections": stale,
    }
    as_of = out["as_of"]
    if as_of:
        try:
            dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            out["as_of_ct"] = dt.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z")
        except ValueError:
            pass

    OUT_PATH.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    log(f"wrote {OUT_PATH.relative_to(ROOT)} ({OUT_PATH.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
