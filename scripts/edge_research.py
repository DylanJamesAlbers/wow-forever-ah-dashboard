#!/usr/bin/env python3
"""Edge research (pure Python 3.12 stdlib): six specific ways to make gold on house 111 (US PvE Alliance), each measured
honestly on real data and, where the data allows, out of sample. Advice only -- nothing here buys, posts or bids.

  1 VENDOR ARBITRAGE   listings under the vendor sell price (buy, vendor at once: no cut, no deposit, no sale risk)
  2 INTRADAY CYCLES    per-item hour-of-day low/high patterns on Forever AH HOURLY history (7 days): windows chosen on
                       the first 4 CT days, tested on the later days
  3 THIN-MARKET RESETS buy the cheap layer under the p10 "wall" of a thin market, relist just under the wall
  4 NEUTRAL AH         persistent gaps between house 111 and the Blackwater (neutral) houses of the US Forever region
  5 SNIPING ODDS       listings 20-60% under a robust market value: frequency, CT hour, resellable within 48h
  6 PER-ITEM EDGES     item-level walk-forward backtest (TRAIN Nov 19-Dec 10 decisions, VALIDATE Dec 13-28, fair grade)

Inputs: data/fah_history.json.gz, data/full_ah_history.json.gz, data/item_catalog.json, data/latest.json and the
research cache data/edge_research_cache.json.gz (Forever AH hourly histories, vendor-deal snapshots, neutral-house
market rows). Output: data/edge_research.json.

Usage:
  python3 scripts/edge_research.py                    # analyze from the committed data + cache
  python3 scripts/edge_research.py --fetch-vendor     # add one vendor-deal snapshot (Forever AH, ~10 requests)
  python3 scripts/edge_research.py --fetch-hourly     # refresh 7-day hourly histories of ~100 liquid items (slow)
  python3 scripts/edge_research.py --fetch-neutral    # market rows on 111 + every Blackwater house (+ histories)
Forever AH is polite-limited: one request at a time, >= 1.2 s apart, backoff on 429/503.
"""

from __future__ import annotations

import gzip
import json
import math
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT_PATH = DATA / "edge_research.json"
CACHE_PATH = DATA / "edge_research_cache.json.gz"
VERSION = 1
CT = ZoneInfo("America/Chicago")
BASE_URL = "https://forever-ah.com/v1"
HOUSE_KEY = 3  # us-111 Alliance (PvE)
USER_AGENT = "wow-forever-ah-dashboard/3.0 (edge research)"
MIN_GAP_S = 1.2
AH_KEEP = 0.95
NEUTRAL_KEEP = 0.85  # the Blackwater (neutral) auction house keeps 15%
DEP_RATE_H = 0.025  # deposit per listing hour as a share of the vendor price (honest_grade / trap_filters)
VENDOR_PROXY = 0.25  # unknown vendor price -> 25% of the price (honest_grade.VENDOR_PROXY_FRAC)
BANKROLL_G = 250
POS_CAP_G = 50
HOURLY_ITEMS = 100
SUSPECT_MKT_FRAC = 1.0  # an item whose 14-day market value sits under its vendor price is "vendor price unverified"
VENDOR_MIN_PROFIT_C = 500  # a vendor flip worth a click: >= 5s per listing


def _g(c) -> float:
    return round((c or 0) / 10000.0, 2)


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)


def _q(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def dep(price_c, vendor_c, hours: float) -> float:
    """Deposit of one listing lasting the given hours (lost on expiry, refunded on a sale), copper per unit."""
    v = _num(vendor_c)
    if v is None or v < 0:
        v = (price_c or 0) * VENDOR_PROXY
    return v * DEP_RATE_H * hours


def wilson_lower(hits: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = hits / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - m) / d)


# --------------------------------------------------------------------------- cache + Forever AH fetching


def load_cache(path: Path = CACHE_PATH) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(c: dict, path: Path = CACHE_PATH) -> None:
    raw = json.dumps(c, separators=(",", ":"), sort_keys=True).encode("utf-8")
    path.write_bytes(gzip.compress(raw, 9, mtime=0))


_last = [0.0]


def fah_get(path: str, timeout: int = 90, tries: int = 4):
    """One polite Forever AH GET (>= MIN_GAP_S between request starts, backoff on 429/5xx). None on failure."""
    for a in range(tries):
        wait = _last[0] + MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()
        req = urllib.request.Request(BASE_URL + path, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504):
                return None
            time.sleep(min(30, 4 * (a + 1)))
        except (OSError, ValueError):
            time.sleep(4 * (a + 1))
    return None


def slim_hourly(d: dict) -> dict | None:
    """Forever AH hourly history -> {"name", "vend", "t": [epoch hours], "min", "p10", "med", "q", "n"}."""
    pts = [p for p in (d or {}).get("points") or [] if p.get("min_unit")]
    if not pts:
        return None
    it = d.get("item") or {}
    return {"name": it.get("name"), "vend": it.get("sell_price"), "cls": it.get("item_class"),
            "t": [int(_parse(p["ts"]).timestamp() // 3600) for p in pts],
            "min": [int(p["min_unit"]) for p in pts], "p10": [int(p.get("p10_unit") or p["min_unit"]) for p in pts],
            "med": [int(p.get("median_unit") or p["min_unit"]) for p in pts],
            "q": [int(p.get("quantity") or 0) for p in pts], "n": [int(p.get("listings") or 0) for p in pts]}


def liquid_ids(latest: dict, k: int = HOURLY_ITEMS) -> list[int]:
    """The k items with the most gold traded per day (sold/day x median) among the scanned rows, >= 20 sold/day."""
    seen: dict[int, float] = {}
    for r in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
        iid, spd = r.get("item_id"), _num(r.get("sold_per_day")) or 0
        med = _num(r.get("median_unit")) or _num(r.get("price")) or 0
        if iid and spd >= 20 and med >= 50:
            seen[int(iid)] = max(seen.get(int(iid), 0), spd * med)
    return [i for i, _ in sorted(seen.items(), key=lambda x: -x[1])][:k]


def fetch_hourly(cache: dict, ids: list[int], refresh: bool = True) -> int:
    h = cache.setdefault("hourly", {})
    got = 0
    for iid in ids:
        if not refresh and str(iid) in h:
            continue
        d = fah_get(f"/houses/{HOUSE_KEY}/items/{iid}/history?days=7")
        s = slim_hourly(d) if d else None
        if s:
            h[str(iid)] = s
            got += 1
    cache["hourly_fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return got


def fetch_classes(cache: dict) -> int:
    """Item class (Armor, Weapon, Consumable, Trade Goods...) of every hourly item lacking one, from /market?ids= (20
    ids per request)."""
    h = cache.get("hourly") or {}
    need = [int(k) for k, v in h.items() if not v.get("cls")]
    n = 0
    for i in range(0, len(need), 20):
        d = fah_get(f"/houses/{HOUSE_KEY}/market?ids={','.join(str(x) for x in need[i:i + 20])}")
        for r in (d or {}).get("rows") or []:
            it = r.get("item") or {}
            if str(it.get("item_id")) in h and it.get("item_class"):
                h[str(it["item_id"])]["cls"] = it["item_class"]
                n += 1
    return n


def slim_vendor_rows(rows: list) -> list:
    out = []
    for r in rows or []:
        it = r.get("item") or {}
        if not it.get("item_id"):
            continue
        out.append([it["item_id"], it.get("name"), int(r.get("quantity") or 0), int(r.get("unit_buyout") or 0),
                    int(r.get("sell_price") or 0), int(r.get("market_value") or 0), round(_num(r.get("sold_per_day")) or 0, 1),
                    r.get("time_left")])
    return out


def fetch_vendor_snapshot(cache: dict, pages: int = 12) -> dict | None:
    rows, as_of, total = [], None, None
    for off in range(0, pages * 100, 100):
        d = fah_get(f"/houses/{HOUSE_KEY}/deals?mode=vendor&limit=100&offset={off}")
        if not d:
            break
        as_of, total = d.get("as_of"), d.get("total")
        part = d.get("rows") or []
        rows += part
        if len(part) < 100:
            break
    if not rows:
        return None
    snap = {"as_of": as_of, "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "total": total,
            "complete": total is not None and len(rows) >= total, "rows": slim_vendor_rows(rows)}
    snaps = [s for s in cache.get("vendor_snaps") or [] if s.get("as_of") != as_of]
    cache["vendor_snaps"] = sorted(snaps + [snap], key=lambda s: s.get("as_of") or "")[-48:]
    return snap


LIKELY_HOME_NEUTRAL = 117  # Blackwater Normal: confirmed by Blizzard staff on the API forum (111 = Alliance Normal, 117 = Blackwater Normal)


def fetch_neutral_hist(cache: dict, house_key: int, n: int = 8) -> int:
    """30-day daily history of the n biggest current gaps on one Blackwater house (both directions) and on 111."""
    gaps = [g for g in neutral_gaps(cache.get("neutral") or {}).get("top_all", [])
            if g["house_key"] == house_key and (g["sell_side_spd"] or 0) >= 5][:n]
    hist = cache.setdefault("neutral_hist", {})
    got = 0
    for g in gaps:
        for k in (str(house_key), str(HOUSE_KEY)):
            key = f"{k}:{g['iid']}"
            if key in hist:
                continue
            d = fah_get(f"/houses/{k}/items/{g['iid']}/history?days=30")
            pts = [[p["ts"][:10], int(p.get("min_unit") or 0), int(p.get("median_unit") or 0), int(p.get("quantity") or 0)]
                   for p in (d or {}).get("points") or [] if p.get("min_unit")]
            if pts:
                hist[key] = pts
                got += 1
    return got


def fetch_neutral(cache: dict, ids: list[int], hist_top: int = 10) -> None:
    houses = fah_get("/houses") or []
    us = [h for h in houses if isinstance(h, dict) and h.get("region") == "us" and h.get("house_type") == "real"]
    keys = [HOUSE_KEY] + [h["house_key"] for h in us if "Blackwater" in (h.get("name") or "")]
    meta = {str(h["house_key"]): {"house_id": h.get("house_id"), "name": h.get("name")} for h in us}
    out = {}
    for k in keys:
        rows = {}
        for i in range(0, len(ids), 20):
            d = fah_get(f"/houses/{k}/market?ids={','.join(str(x) for x in ids[i:i + 20])}")
            for r in (d or {}).get("rows") or []:
                iid = (r.get("item") or {}).get("item_id")
                cur, st = r.get("current") or {}, r.get("stats") or {}
                if iid and cur.get("min_unit"):
                    rows[str(iid)] = [int(cur["min_unit"]), int(cur.get("median_unit") or 0), int(cur.get("quantity") or 0),
                                      int(st.get("market_value") or 0), round(_num(st.get("sold_per_day")) or 0, 1)]
        out[str(k)] = {**meta.get(str(k), {}), "rows": rows}
    cache["neutral"] = {"fetched": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "houses": out}
    gaps = neutral_gaps(cache["neutral"])
    hist = {}
    for g in gaps.get("top", [])[:hist_top]:
        for k in (str(g["house_key"]), str(HOUSE_KEY)):
            key = f"{k}:{g['iid']}"
            if key in hist:
                continue
            d = fah_get(f"/houses/{k}/items/{g['iid']}/history?days=30")
            pts = [[p["ts"][:10], int(p.get("min_unit") or 0), int(p.get("median_unit") or 0), int(p.get("quantity") or 0)]
                   for p in (d or {}).get("points") or [] if p.get("min_unit")]
            if pts:
                hist[key] = pts
    cache["neutral_hist"] = hist


# --------------------------------------------------------------------------- shared helpers


def hourly_points(h: dict) -> list[tuple]:
    """[(utc datetime, ct datetime, min, p10, med, q, n)] in time order."""
    out = []
    for t, mn, p10, med, q, n in zip(h["t"], h["min"], h["p10"], h["med"], h["q"], h["n"]):
        u = datetime.fromtimestamp(t * 3600, tz=timezone.utc)
        out.append((u, u.astimezone(CT), mn, max(p10, mn), max(med, mn), q, n))
    return sorted(out)


def vendor_map(catalog: dict, cache: dict) -> dict[int, int]:
    v: dict[int, int] = {}
    for k, e in (catalog or {}).items():
        if str(k).isdigit() and isinstance(e, dict) and (_num(e.get("vendor_sell")) or 0) > 0:
            v[int(k)] = int(e["vendor_sell"])
    for s in cache.get("vendor_snaps") or []:
        for r in s.get("rows") or []:
            if r[4] > 0:
                v.setdefault(int(r[0]), int(r[4]))
    for k, h in (cache.get("hourly") or {}).items():
        if (_num(h.get("vend")) or 0) > 0:
            v.setdefault(int(k), int(h["vend"]))
    return v


def rates_from(latest: dict) -> dict[int, float]:
    """Forever AH sold/day estimates (generous) from the latest scan rows."""
    r: dict[int, float] = {}
    for row in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
        if row.get("item_id") and _num(row.get("sold_per_day")):
            r[int(row["item_id"])] = float(row["sold_per_day"])
    return r


# --------------------------------------------------------------------------- 1 vendor arbitrage


def suspect_vendor_items(bnet: dict, cache: dict, vend: dict[int, int]) -> set[int]:
    """Items whose own market sits under the vendor price in the data (Battle.net daily median < vendor on >= 75% of
    days, or a Forever AH 14-day market value under it): if a vendor really paid that, the price could not stay there,
    so the vendor price is unverified and these never count as vendor flips."""
    dates = (bnet or {}).get("dates") or []
    sus = set()
    for k, rows in ((bnet or {}).get("items") or {}).items():
        if not (str(k).isdigit() and int(k) in vend):
            continue
        meds = [r[1] + r[2] for r in rows if isinstance(r, list) and len(r) >= 5 and 0 <= r[0] < len(dates) and r[1] > 0]
        if meds and sum(1 for x in meds if x < vend[int(k)] * SUSPECT_MKT_FRAC) >= 0.75 * len(meds):
            sus.add(int(k))
    for s in cache.get("vendor_snaps") or []:
        for r in s.get("rows") or []:
            if r[5] and r[4] and r[5] < r[4] * SUSPECT_MKT_FRAC:
                sus.add(int(r[0]))
    return sus


def vendor_analysis(bnet: dict, cache: dict, vend: dict[int, int], names: dict[int, str]) -> dict:
    import bnet_ah  # noqa: PLC0415
    dates = bnet.get("dates") or []
    daily = defaultdict(list)
    for k, rows in (bnet.get("items") or {}).items():
        if str(k).isdigit() and int(k) in vend:
            for r in rows:
                if isinstance(r, list) and len(r) >= 5 and 0 <= r[0] < len(dates) and r[1] > 0:
                    daily[int(k)].append((dates[r[0]], r[1], r[1] + r[2], r[3], r[4]))
    suspect = suspect_vendor_items(bnet, cache, vend)
    per_run, hours = [], Counter()
    item_runs = defaultdict(int)
    for run in bnet_ah.get_runs(bnet):
        dec = bnet_ah.decode_run(run)
        ev = [(iid, vend[iid] - mn) for iid, (mn, _med, _q, _a) in dec.items() if iid in vend and 0 < mn < vend[iid]]
        real = [(iid, p) for iid, p in ev if iid not in suspect]
        for iid, _p in real:
            item_runs[iid] += 1
        if real:
            hours[run.get("ct_hour")] += 1
        per_run.append({"ts": run.get("ts"), "ct_hour": run.get("ct_hour"), "scanned_items": len(dec),
                        "items_under_vendor": len(real), "suspect_under_vendor": len(ev) - len(real),
                        "first_unit_profit_c": int(sum(p for _i, p in real))})
    daily_rows = []
    for day in dates:
        ev = [(iid, vend[iid] - mn) for iid, rows in daily.items() for dd, mn, _m, _q, _n in rows
              if dd == day and mn < vend[iid] and iid not in suspect]
        daily_rows.append({"day": day, "items_under_vendor": len(ev), "first_unit_profit_c": int(sum(p for _i, p in ev))})
    snaps = []
    seen_listing: dict[tuple, list] = defaultdict(list)
    by_item = defaultdict(lambda: {"profit_c": 0, "listings": 0, "snaps": set()})
    distinct = {}
    for s in [x for x in cache.get("vendor_snaps") or [] if x.get("as_of")]:
        rows = s.get("rows") or []
        real = [r for r in rows if int(r[0]) not in suspect and (r[4] - r[3]) * r[2] >= VENDOR_MIN_PROFIT_C]
        sus = [r for r in rows if int(r[0]) in suspect]
        for r in real:
            seen_listing[(r[0], r[2], r[3])].append(s["as_of"])
            distinct[(r[0], r[2], r[3])] = (r[4] - r[3]) * r[2]
            b = by_item[int(r[0])]
            b["profit_c"] += (r[4] - r[3]) * r[2]
            b["listings"] += 1
            b["snaps"].add(s["as_of"])
        snaps.append({"as_of": s.get("as_of"), "ct": _parse(s["as_of"]).astimezone(CT).strftime("%a %H:%M") if s.get("as_of") else None,
                      "rows": len(rows), "total": s.get("total"), "complete": s.get("complete"),
                      "worth_click_rows": len(real), "worth_click_profit_c": int(sum((r[4] - r[3]) * r[2] for r in real)),
                      "crumb_rows": sum(1 for r in rows if int(r[0]) not in suspect and (r[4] - r[3]) * r[2] < VENDOR_MIN_PROFIT_C),
                      "suspect_rows": len(sus), "suspect_profit_c": int(sum((r[4] - r[3]) * r[2] for r in sus))})
    lasting = Counter(len(v) for v in seen_listing.values())
    span_h = 0.0
    if len(snaps) >= 2:
        span_h = (_parse(snaps[-1]["as_of"]) - _parse(snaps[0]["as_of"])).total_seconds() / 3600 + 1
    top_items = sorted(by_item.items(), key=lambda x: -x[1]["profit_c"])[:10]
    sus_items = []
    for iid in sorted(suspect):
        rows = daily.get(iid) or []
        live = [r for s in cache.get("vendor_snaps") or [] for r in s.get("rows") or [] if int(r[0]) == iid]
        if not rows and not live:
            continue
        meds = [med for _d, _mn, med, _q, _n in rows]
        sus_items.append({"iid": iid, "name": names.get(iid), "vendor_c": vend.get(iid),
                          "median_c": int(statistics.median(meds)) if meds else (live[-1][5] if live else None), "days": len(rows),
                          "avg_listed": int(statistics.mean([r[3] for r in rows])) if rows else None,
                          "sold_per_day": live[-1][6] if live else None,
                          "on_ah_profit_c": int(sum((r[4] - r[3]) * r[2] for r in live if r[3] < r[4]) / max(1, len(cache.get("vendor_snaps") or [])))})
    hourly_check = []
    for k, h in (cache.get("hourly") or {}).items():
        v = vend.get(int(k))
        if not v:
            continue
        pts = hourly_points(h)
        under = [p for p in pts if p[2] < v]
        if under:
            hourly_check.append({"iid": int(k), "name": h.get("name"), "vendor_c": v, "hours": len(pts),
                                 "hours_under_vendor_pct": round(100 * len(under) / len(pts), 1),
                                 "median_min_c": int(statistics.median([p[2] for p in pts])), "suspect": int(k) in suspect})
    hourly_check.sort(key=lambda x: -x["hours_under_vendor_pct"])
    per_snap = [s["worth_click_profit_c"] for s in snaps]
    gold_day = (sum(distinct.values()) / span_h * 24) if span_h >= 3 else None
    return {
        "suspect_items": sus_items,
        "bnet_runs": per_run, "bnet_runs_with_real_events": sum(1 for r in per_run if r["items_under_vendor"]),
        "bnet_run_hours_ct": {str(k): v for k, v in sorted(hours.items())}, "bnet_daily": daily_rows,
        "bnet_items_seen": sorted(([names.get(i) or str(i), n] for i, n in item_runs.items()), key=lambda x: -x[1])[:15],
        "vendor_known_items": len(vend),
        "snapshots": snaps, "snapshot_profit_median_c": int(statistics.median(per_snap)) if per_snap else None,
        "distinct_listings": len(distinct), "distinct_profit_c": int(sum(distinct.values())),
        "listing_seen_in_snaps": {str(k): v for k, v in sorted(lasting.items())}, "span_h": round(span_h, 1),
        "est_gold_per_day": round(gold_day / 10000, 1) if gold_day is not None else None,
        "top_items": [{"iid": i, "name": names.get(i), "profit_g": _g(b["profit_c"]), "listings": b["listings"],
                       "in_snaps": len(b["snaps"])} for i, b in top_items],
        "hourly_under_vendor": hourly_check[:12],
    }


# --------------------------------------------------------------------------- 2 intraday cycles


def _circ_mean(prof: dict, start: int, w: int):
    vals = [prof.get((start + i) % 24) for i in range(w)]
    vals = [v for v in vals if v is not None]
    return statistics.mean(vals) if len(vals) == w else None


def intraday_item(h: dict, vend_c, rate, n_train: int = 4, w: int = 3, min_edge: float = 0.03, fixed: tuple | None = None) -> dict | None:
    """Pick the cheapest w-hour buy window (snapshot price (min + p10) / 2) and the dearest later w-hour sell window
    (the floor = min) on the first n_train CT days, each hour normalised by its CT day's median; test on the later
    days: buy in the window, relist 2% under buy x the train sell/buy ratio, sold only if the floor is at or above the
    relist on >= 2 hourly snapshots of the next sell window, else an 8h deposit lost plus any mark-to-market loss
    (an unsold unit marked above cost is not gold)."""
    pts = hourly_points(h)
    by_day = defaultdict(list)
    for p in pts:
        by_day[p[1].date().isoformat()].append(p)
    days = [d for d in sorted(by_day) if len(by_day[d]) >= 18]
    if len(days) < n_train + 2:
        return None
    ref = {d: statistics.median([p[4] for p in by_day[d]]) for d in days}
    train, test = days[:n_train], days[n_train:]

    def profile(ds, f):
        acc = defaultdict(list)
        for d in ds:
            for p in by_day[d]:
                acc[p[1].hour].append(f(p) / ref[d])
        return {hr: statistics.median(v) for hr, v in acc.items() if v}

    def snap(p):
        return (p[2] + p[3]) / 2

    buy_tr, sell_tr = profile(train, snap), profile(train, lambda p: p[2])
    best = None
    if fixed:
        cb, cs = _circ_mean(buy_tr, fixed[0], w), _circ_mean(sell_tr, fixed[1], w)
        if cb and cs:
            best = (cs * AH_KEEP / cb - 1, fixed[0], fixed[1], cb, cs)
    for b in ([] if fixed else range(24)):
        cb = _circ_mean(buy_tr, b, w)
        if cb is None:
            continue
        for gap in range(w, 22):
            s = (b + gap) % 24
            cs = _circ_mean(sell_tr, s, w)
            if cs is None:
                continue
            edge = cs * AH_KEEP / cb - 1
            if best is None or edge > best[0]:
                best = (edge, b, s, cb, cs)
    if best is None:
        return None
    edge, b, s, cb, cs = best
    med_price = statistics.median([p[4] for p in pts])
    dep_frac = dep(med_price, vend_c, 8) / med_price if med_price else 0
    prof_te = profile(test, snap)
    common = [hr for hr in range(24) if hr in buy_tr and hr in prof_te]
    corr = None
    if len(common) >= 12:
        xs, ys = [buy_tr[hr] for hr in common], [prof_te[hr] for hr in common]
        if statistics.pstdev(xs) > 0 and statistics.pstdev(ys) > 0:
            corr = round(statistics.correlation(xs, ys), 2)
    ratio = cs / cb
    trades = []
    bh = {(b + i) % 24 for i in range(w)}
    sh = {(s + i) % 24 for i in range(w)}
    for d in test:
        bp = [p for p in by_day[d] if p[1].hour in bh]
        if not bp:
            continue
        buy = statistics.mean(snap(p) for p in bp)
        relist = buy * ratio * 0.98  # 2% under the train sell level: we must be the cheapest listing to sell
        t_end = max(p[0] for p in bp)
        sell_pts = [p for p in pts if t_end < p[0] <= t_end + timedelta(hours=24) and p[1].hour in sh]
        if len(sell_pts) < 2:
            continue
        ok = sum(1 for p in sell_pts if p[2] >= relist)
        if ok >= 2:
            net_u = relist * AH_KEEP - buy
        else:
            net_u = min(0.0, min(sell_pts[-1][2], relist) * AH_KEEP - buy) - dep(buy, vend_c, 8)  # unsold: losses only
        trades.append({"day": d, "buy_c": int(buy), "relist_c": int(relist), "sold": ok >= 2, "net_pct": round(100 * net_u / buy, 1)})
    units = max(1, min(int(POS_CAP_G * 10000 // max(1, med_price)), int((rate or 0) * w / 24))) if med_price else 1
    te_net = [t["net_pct"] for t in trades]
    mean_te = statistics.mean(te_net) if te_net else None
    real = (edge - dep_frac * 0.5 >= min_edge and len(trades) >= 3 and mean_te is not None and mean_te > 0
            and sum(1 for t in trades if t["sold"]) >= max(2, len(trades) - 1) and (corr or 0) >= 0.3)

    def hr(x):
        return f"{x % 24:02d}-{(x + w) % 24:02d}"
    return {"name": h.get("name"), "buy_ct": hr(b), "sell_ct": hr(s), "train_edge_pct": round(100 * edge, 1),
            "dep_frac_pct": round(100 * dep_frac, 1), "profile_corr": corr, "test": trades,
            "test_mean_net_pct": round(mean_te, 1) if mean_te is not None else None,
            "test_sold": sum(1 for t in trades if t["sold"]), "median_c": int(med_price), "units": units,
            "exp_net_per_trade_c": int(units * med_price * (mean_te or 0) / 100), "repeatable": bool(real),
            "train_days": train, "test_days": test}


def intraday_analysis(cache: dict, vend: dict, rates: dict) -> dict:
    rows = []
    for k, h in (cache.get("hourly") or {}).items():
        r = intraday_item(h, vend.get(int(k)), rates.get(int(k)))
        if r:
            r["iid"] = int(k)
            rows.append(r)
    cand = [r for r in rows if r["train_edge_pct"] - r["dep_frac_pct"] * 0.5 >= 3]
    te = [r["test_mean_net_pct"] for r in cand if r["test_mean_net_pct"] is not None]
    allte = [t["net_pct"] for r in cand for t in r["test"]]
    rep = sorted([r for r in rows if r["repeatable"]], key=lambda r: -r["exp_net_per_trade_c"])
    acc = defaultdict(list)
    for k, h in (cache.get("hourly") or {}).items():
        by_day = defaultdict(list)
        for p in hourly_points(h):
            by_day[p[1].date()].append(p)
        for d, ps in by_day.items():
            if len(ps) < 18:
                continue
            m = statistics.median([p[4] for p in ps])
            for p in ps:
                acc[p[1].hour].append((p[2] + p[3]) / 2 / m - 1)
    shape = {str(hr): round(100 * statistics.median(v), 2) for hr, v in sorted(acc.items())}
    # the market-wide shape picked on the first 4 days only, then traded on every item on the later days
    acc_tr = defaultdict(list)
    for k, h in (cache.get("hourly") or {}).items():
        by_day = defaultdict(list)
        for p in hourly_points(h):
            by_day[p[1].date()].append(p)
        for d in sorted(d for d, ps in by_day.items() if len(ps) >= 18)[:4]:
            m = statistics.median([p[4] for p in by_day[d]])
            for p in by_day[d]:
                acc_tr[p[1].hour].append(((p[2] + p[3]) / 2 / m, p[2] / m))
    fixed = None
    if len(acc_tr) == 24:
        bprof = {hr: statistics.median(x[0] for x in v) for hr, v in acc_tr.items()}
        sprof = {hr: statistics.median(x[1] for x in v) for hr, v in acc_tr.items()}
        wins_ = [(sprof_mean / bprof_mean, b, (b + g) % 24) for b in range(24) for g in range(3, 22)
                 if (bprof_mean := _circ_mean(bprof, b, 3)) and (sprof_mean := _circ_mean(sprof, (b + g) % 24, 3))]
        if wins_:
            _r, fb_, fs_ = max(wins_)
            fx = [intraday_item(h, vend.get(int(k)), rates.get(int(k)), fixed=(fb_, fs_)) for k, h in (cache.get("hourly") or {}).items()]
            tr = [t["net_pct"] for r in fx if r for t in r["test"]]
            fixed = {"buy_ct": f"{fb_:02d}-{(fb_ + 3) % 24:02d}", "sell_ct": f"{fs_:02d}-{(fs_ + 3) % 24:02d}",
                     "train_swing_pct": round(100 * (_r - 1), 1), "test_trades": len(tr),
                     "test_win_pct": round(100 * sum(1 for x in tr if x > 0) / len(tr), 1) if tr else None,
                     "test_mean_net_pct": round(statistics.mean(tr), 2) if tr else None}
    keys = ("iid", "name", "buy_ct", "sell_ct", "train_edge_pct", "test_mean_net_pct", "test_sold", "profile_corr")
    return {"items_tested": len(rows), "train_candidates": len(cand),
            "candidates_test_positive": sum(1 for v in te if v > 0), "candidates_test_trades": len(allte),
            "candidates_test_mean_net_pct": round(statistics.mean(allte), 2) if allte else None,
            "candidates_test_win_pct": round(100 * sum(1 for v in allte if v > 0) / len(allte), 1) if allte else None,
            "repeatable": [{k2: r[k2] for k2 in keys + ("median_c", "units", "exp_net_per_trade_c")} | {"test_n": len(r["test"])} for r in rep],
            "top_train": [{k2: r[k2] for k2 in keys} | {"test_n": len(r["test"])}
                          for r in sorted(rows, key=lambda r: -r["train_edge_pct"])[:12]],
            "market_shape_ct_pct": shape, "market_window_test": fixed}


# --------------------------------------------------------------------------- 3 thin-market resets


def thin_reset_events(h: dict, vend_c, rate, gap_min: float, max_days_supply: float, hold_h: int = 48, spd=None) -> list[dict]:
    """Hourly: when the cheapest ~10% of a thin book (<= max_days_supply days of sales listed) sits >= gap_min under
    the p10 'wall', buy that layer (avg cost (min + p10)/2) and relist at the wall -1%. Competing floor afterwards =
    the observed min, except an hour whose min equals the bought layer's price (treated as the listing we bought) uses
    p10. Sold = min(units, sold/day x qualifying hours / 24) with >= 2 qualifying hours; unsold units marked at the
    final floor (losses only: unsold stock marked up is not gold) and charged a 24h deposit per day held. One event
    per item per 24h."""
    if not rate or rate <= 0:
        return []
    spd = spd or rate
    pts = hourly_points(h)
    out, next_ok = [], None
    for i, p in enumerate(pts):
        t, ct, mn, p10, _med, q, _n = p
        if next_ok and t < next_ok:
            continue
        if q <= 0 or q > spd * max_days_supply or p10 < mn * (1 + gap_min):
            continue
        fut = [x for x in pts[i + 1:] if x[0] <= t + timedelta(hours=hold_h)]
        if len(fut) < hold_h * 0.6:
            continue
        cost = (mn + p10) / 2
        units = min(max(1, int(math.ceil(0.10 * q))), max(1, int(POS_CAP_G * 10000 // cost)))
        relist = p10 * 0.99
        qual, last_floor = 0, None
        for x in fut:
            floor = x[3] if abs(x[2] - mn) <= 0.005 * mn else x[2]
            last_floor = floor
            if floor >= relist:
                qual += 1
        sold = min(units, int(rate * qual / 24)) if qual >= 2 else 0
        unsold = units - sold
        d24 = dep(cost, vend_c, 24) * (hold_h / 24)
        mark = unsold * (min(last_floor, relist) * AH_KEEP - cost)
        net = sold * (relist * AH_KEEP - cost) + mark - unsold * d24
        real = sold * (relist * AH_KEEP - cost) + min(0.0, mark) - unsold * d24
        out.append({"t": t.strftime("%Y-%m-%dT%H:%MZ"), "ct_hour": ct.hour, "units": units, "cost_c": int(cost), "relist_c": int(relist),
                    "gap_pct": round(100 * (p10 / mn - 1), 1), "qual_h": qual, "sold": sold, "net_c": int(net), "real_c": int(real)})
        next_ok = t + timedelta(hours=24)
    return out


def _ev_stats(ev: list[dict], key: str = "real_c") -> dict:
    if not ev:
        return {"n": 0, "win_pct": None, "mean_real_g": None, "total_real_g": 0, "lb_pct": None, "sell_through_pct": None}
    w = sum(1 for e in ev if e[key] > 0)
    return {"n": len(ev), "win_pct": round(100 * w / len(ev), 1), "lb_pct": round(100 * wilson_lower(w, len(ev)), 1),
            "mean_real_g": _g(statistics.mean(e[key] for e in ev)), "total_real_g": _g(sum(e[key] for e in ev)),
            "sell_through_pct": round(100 * sum(e.get("sold", 0) for e in ev) / max(1, sum(e.get("units", 0) for e in ev)), 1)}


def thin_reset_analysis(cache: dict, vend: dict, rates: dict, m_rates: dict) -> dict:
    hourly = cache.get("hourly") or {}
    allt = [t for h in hourly.values() for t in h["t"]]
    if not allt:
        return {"grid": [], "best_by_train": {}}
    t0, t1 = min(allt), max(allt)
    split = datetime.fromtimestamp((t0 + (t1 - t0) * 4 // 7) * 3600, tz=timezone.utc)
    grid, keep = [], []
    for gap in (0.10, 0.20, 0.35):
        for supply in (0.5, 1.0, 2.0):
            tr, te = [], []
            for k, h in hourly.items():
                spd = rates.get(int(k)) or 0
                rate = max(m_rates.get(int(k)) or 0, 0.25 * spd)  # sales capacity: units decline, floored at 25% of Forever AH's sold/day
                for e in thin_reset_events(h, vend.get(int(k)), rate, gap, supply, spd=spd):
                    e["iid"], e["name"] = int(k), h.get("name")
                    # a 48h window that reaches past the split leaks validate data into train: embargo it
                    (tr if _parse(e["t"]) + timedelta(hours=48) <= split else te if _parse(e["t"]) >= split else []).append(e)
            grid.append({"gap_pct": int(round(gap * 100)), "supply_days": supply, "train": _ev_stats(tr), "validate": _ev_stats(te)})
            keep.append(tr + te)
    i_best = max(range(len(grid)), key=lambda i: (grid[i]["train"]["mean_real_g"] if grid[i]["train"]["n"] >= 8 else -1e9))
    best = grid[i_best]
    ex = sorted(keep[i_best], key=lambda e: -e["real_c"])
    cols = ("name", "t", "units", "cost_c", "relist_c", "gap_pct", "sold", "real_c")
    return {"split_utc": split.strftime("%Y-%m-%dT%H:%MZ"), "grid": grid,
            "best_by_train": {"gap_pct": best["gap_pct"], "supply_days": best["supply_days"], "train": best["train"], "validate": best["validate"]},
            "best_examples": [{k2: e[k2] for k2 in cols} for e in ex[:5]],
            "worst_examples": [{k2: e[k2] for k2 in cols} for e in ex[-5:]]}


# --------------------------------------------------------------------------- 4 neutral AH


def neutral_gaps(neu: dict) -> dict:
    """Current gaps on every item priced on both 111 and a Blackwater house. neutral->111: buy on the neutral house,
    sell on 111 at its floor (5% cut). 111->neutral: buy on 111, sell on the neutral house at its floor (15% cut)."""
    houses = (neu or {}).get("houses") or {}
    home = (houses.get(str(HOUSE_KEY)) or {}).get("rows") or {}
    per_house, top = {}, []
    for k, hv in houses.items():
        if k == str(HOUSE_KEY):
            continue
        rows = hv.get("rows") or {}
        a_list, b_list, ratios = [], [], []
        for iid, r in rows.items():
            hr = home.get(iid)
            if not hr or r[0] <= 0 or hr[0] <= 0:
                continue
            a = hr[0] * AH_KEEP - r[0]
            b = r[0] * NEUTRAL_KEEP - hr[0]
            a_list.append(a / r[0])
            b_list.append(b / hr[0])
            ratios.append(hr[0] / r[0])
            for direction, net, buy, sell, qn, sp in (("neutral->111", a, r[0], hr[0], r[2], hr[4]), ("111->neutral", b, hr[0], r[0], hr[2], r[4])):
                if net > 0 and buy > 0:
                    top.append({"house_key": int(k), "house_id": hv.get("house_id"), "iid": int(iid), "dir": direction,
                                "buy_c": buy, "sell_c": sell, "net_pct": round(100 * net / buy, 1), "net_c": int(net),
                                "buy_qty": qn, "sell_side_spd": sp})
        per_house[k] = {"house_id": hv.get("house_id"), "items": len(a_list),
                        "gap_over_3pct_neutral_to_111": sum(1 for x in a_list if x > 0.03),
                        "gap_over_3pct_111_to_neutral": sum(1 for x in b_list if x > 0.03),
                        "median_price_ratio_111_over_neutral": round(statistics.median(ratios), 3) if ratios else None}
    top.sort(key=lambda g: -g["net_c"] * min(max(1, g["sell_side_spd"] or 1), 20))
    return {"per_house": per_house, "top": top[:25], "top_all": top}


def daily_levels(pts: list) -> dict[str, tuple[float, float]]:
    """History points [day, min_unit, median_unit, qty] (several snapshots a day) -> {day: (typical lowest ask,
    typical median listing)}: the median across that day's snapshots. Taking the day's last snapshot instead made the
    result depend on the hour of the last pull."""
    by: dict[str, list] = defaultdict(list)
    for p in pts or []:
        if isinstance(p, list) and len(p) >= 3 and p[1]:
            by[p[0]].append((p[1], p[2] or p[1]))
    return {d: (statistics.median([x[0] for x in v]), statistics.median([x[1] for x in v])) for d, v in by.items()}


def neutral_gap_days(sell_pts: list, buy_pts: list, keep: float) -> dict | None:
    """One direction of a neutral-AH gap over the days both houses have data.
    buy = the typical median listing on the buy house (at or above its lowest ask, so not below what walking the
    listing ladder costs for more than the cheapest listing); sell = the typical LOWEST ask on the sell house (a
    listing only clears ahead of the cheapest competitor; the median listing sits behind cheaper ones), minus 1c to
    undercut it, times the sell house's keep (0.85 neutral, 0.95 faction)."""
    s, b = daily_levels(sell_pts), daily_levels(buy_pts)
    days = sorted(set(s) & set(b))
    if not days:
        return None
    buys = [b[d][1] for d in days]
    sells = [max(0, s[d][0] - 1) for d in days]
    nets = [x * keep - y for x, y in zip(sells, buys)]
    pos = sum(1 for n in nets if n > 0)
    base = statistics.median(buys)
    return {"days": len(days), "days_positive": pos, "buy_med_c": int(base), "sell_med_c": int(statistics.median(sells)),
            "net_per_unit_c": int(statistics.median(nets)),
            "median_net_pct": round(100 * statistics.median([n / x for n, x in zip(nets, buys) if x]), 1) if base else 0.0}


def daily_qty(pts: list) -> list[float]:
    """History points [day, min, median, qty] (several snapshots a day) -> one listed quantity per day (the day's
    median snapshot), in day order."""
    by: dict[str, list] = defaultdict(list)
    for p in pts or []:
        if isinstance(p, list) and len(p) >= 4 and _num(p[3]) is not None:
            by[p[0]].append(p[3])
    return [statistics.median(by[d]) for d in sorted(by)]


def strict_sell_rate(hist: dict, house_key, iid: int, spd=None) -> float | None:
    """Sold/day estimate on the house where the gap is sold, as the honest backtest computes it: the turnover rate
    (honest_grade.turnover_sold_rate: that house's Forever AH sold/day `spd` minus its units listed now), never below
    the units-decline rate of that house's daily listed quantity. None without enough data."""
    import honest_grade  # noqa: PLC0415
    q = daily_qty(hist.get(f"{house_key}:{iid}") or [])
    fl = honest_grade.units_decline_rate(q)
    return honest_grade.sold_estimate(fl, honest_grade.turnover_sold_rate(spd, q[-1]) if q else None)


def gear_ids(latest: dict, cache: dict) -> set[int]:
    """Armor / weapon ids: random suffixes mean one item id covers listings of different worth, so a cross-house
    price gap on them compares different items."""
    cls = {int(r["item_id"]): r.get("item_class") for r in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or [])
           if r.get("item_id") and r.get("item_class")}
    cls.update({int(k): h["cls"] for k, h in (cache.get("hourly") or {}).items() if h.get("cls")})
    return {i for i, c in cls.items() if c in GEAR_CLASSES}


def neutral_analysis(cache: dict, names: dict, gear: set[int] | None = None) -> dict:
    neu = cache.get("neutral")
    if not neu:
        return {"status": "not fetched"}
    g = neutral_gaps(neu)
    hist = cache.get("neutral_hist") or {}
    gear = gear or set()
    persist = []
    seen = set()
    for t in g["top_all"]:
        if (t["house_key"], t["iid"]) in seen or f"{t['house_key']}:{t['iid']}" not in hist:
            continue
        seen.add((t["house_key"], t["iid"]))
        nk, hk = hist.get(f"{t['house_key']}:{t['iid']}") or [], hist.get(f"{HOUSE_KEY}:{t['iid']}") or []
        if t["dir"] == "neutral->111":  # buy on the neutral house, sell on 111
            res = neutral_gap_days(hk, nk, AH_KEEP)
        else:  # buy on 111, sell on the neutral house
            res = neutral_gap_days(nk, hk, NEUTRAL_KEEP)
        if not res:
            continue
        sell_key = HOUSE_KEY if t["dir"] == "neutral->111" else t["house_key"]
        strict = strict_sell_rate(hist, sell_key, t["iid"], t.get("sell_side_spd"))
        persist.append({"iid": t["iid"], "name": names.get(t["iid"]), "house_key": t["house_key"], "house_id": t["house_id"], "dir": t["dir"],
                        **res, "sell_side_spd": t.get("sell_side_spd"),
                        "sell_side_sold_strict": round(strict, 1) if strict is not None else None, "gear": t["iid"] in gear})
    for t in g["top"]:
        t["name"] = names.get(t["iid"])
    home = [t | {"name": names.get(t["iid"])} for t in g["top_all"] if t["house_id"] == LIKELY_HOME_NEUTRAL][:8]
    return {"fetched": neu.get("fetched"), "per_house": g["per_house"], "top_now": g["top"][:12], "persistence": persist,
            "likely_home_neutral": LIKELY_HOME_NEUTRAL, "home_neutral_confirmed": True, "home_top_now": home,
            "gap_basis": "daily medians of the snapshots: buy at the buy house's median listing, sell at the sell house's lowest ask "
                         "minus 1c, after the sell house's cut (15% neutral, 5% faction); Armor/Weapon excluded (random suffixes)",
            "home_note": "Blackwater house 117 is the neutral house of the Normal (PvE) ruleset, whose Alliance house is 111 "
                         "(Blizzard API forum, Blizzard staff reply, Nov 26 2026: 111 = Alliance Normal, 117 = Blackwater Normal). "
                         "116 = PvP, 118 = Hardcore, 121 = RP and 125 = RP PvP Blackwater houses, which cannot be used from Normal."}


# --------------------------------------------------------------------------- 5 + 6 (daily walk-forward on the fair grade)


def walk_forward_events(ctx: dict, days: list[str], cfg: dict) -> list[dict]:
    """Every candidate the config would take (no portfolio caps: every item-day event), graded with
    strategy_experiments.grade_staged (fair grade, realized net)."""
    import strategy_experiments as se  # noqa: PLC0415
    out = []
    for day in days:
        for c in se.candidates_for_day(ctx, day):
            p = se.select(c, cfg)
            if p is None:
                continue
            p.update(se.grade_staged(ctx, p))
            if (p.get("fair") or {}).get("status") == "graded":
                out.append(p)
    return out


def _pick_stats(ps: list[dict]) -> dict:
    if not ps:
        return {"n": 0}
    nets = [p["fair"]["net_c"] for p in ps]
    real = [p["fair"]["real_c"] for p in ps]
    w = sum(1 for v in real if v > 0)
    return {"n": len(ps), "win_pct": round(100 * w / len(ps), 1), "lb_pct": round(100 * wilson_lower(w, len(ps)), 1),
            "mean_fair_g": _g(statistics.mean(nets)), "mean_real_g": _g(statistics.mean(real)), "total_real_g": _g(sum(real)),
            "sell_through_pct": round(100 * sum(p["fair"]["sold"] for p in ps) / max(1, sum(p["fair"]["filled"] for p in ps)), 1)}


def snipe_analysis(ctx: dict, train: list[str], validate: list[str], cache: dict, classes: dict | None = None) -> dict:
    res = {}
    for relist in ("undercut", "p50_7", "ref_median"):
        cfg = {"min_disc": 0.20, "max_disc": 0.60, "relist": relist, "hold_h": 48}
        ev = walk_forward_events(ctx, train + validate, cfg)
        tr = [p for p in ev if p["day"] in set(train)]
        va = [p for p in ev if p["day"] in set(validate)]
        res[relist] = {"train": _pick_stats(tr), "validate": _pick_stats(va),
                       "per_day_validate": round(len(va) / max(1, len(validate)), 1)}
    res["hourly"] = hourly_snipes(cache, classes=classes)
    return res


GEAR_CLASSES = ("Armor", "Weapon")  # random-suffix gear: one item id covers listings of different worth


def hourly_snipes(cache: dict, lo: float = 0.20, hi: float = 0.60, classes: dict | None = None) -> dict:
    """Hourly: the floor (min) 20-60% under the previous 48h median of the item's p10 (a robust value; one event per
    item per 6h). Catchable = the dip is still listed at the next hourly snapshot (someone checking once an hour could
    have bought it). We buy that one listing; afterwards the competing floor is the observed min, except an hour whose
    min equals the price we bought (that listing is gone) reads p10. Resellable = that floor is at or over the robust
    value x 0.97 on >= 2 of the next 48 hourly snapshots; net = 0.97 x value x 0.95 - buy, else any mark-to-market
    loss at the last floor minus a 48h deposit (proxy; unsold stock marked above cost is not gold). Split by time: first 4/7 of the hours vs the rest.
    Reported for stackable goods (trade goods, consumables, recipes...) and gear (Armor / Weapon: random suffixes make a
    cheap listing often a worse item, so a gear "dip" is not a like-for-like discount) separately."""
    hourly = cache.get("hourly") or {}
    allt = [t for h in hourly.values() for t in h["t"]]
    if not allt:
        return {"events": 0}
    t0, t1 = min(allt), max(allt)
    split = datetime.fromtimestamp((t0 + (t1 - t0) * 4 // 7) * 3600, tz=timezone.utc)
    ev = []
    for _k, h in hourly.items():
        pts = hourly_points(h)
        last = None
        for i, p in enumerate(pts):
            prev = [x[3] for x in pts[max(0, i - 60):i] if p[0] - timedelta(hours=48) <= x[0]]
            if len(prev) < 24:
                continue
            ref = statistics.median(prev)
            if not (lo <= 1 - p[2] / ref <= hi) or (last and p[0] - last < timedelta(hours=6)):
                continue
            fut = [x for x in pts[i + 1:i + 60] if x[0] <= p[0] + timedelta(hours=48)]
            if len(fut) < 24:
                continue
            last = p[0]
            buy = p[2]
            catch = fut[0][0] - p[0] <= timedelta(hours=2) and fut[0][2] <= buy * 1.001
            target = ref * 0.97
            floors = [x[3] if abs(x[2] - buy) <= 0.005 * buy else x[2] for x in fut]
            ok = sum(1 for f in floors if f >= target) >= 2
            net = (target * AH_KEEP - buy) if ok else (min(0.0, min(floors[-1], target) * AH_KEEP - buy) - dep(buy, None, 48))
            ev.append({"t": p[0], "ct_hour": p[1].hour, "catch": catch, "ok": ok, "net_pct": net / buy, "net_c": net,
                       "name": h.get("name"), "buy_c": buy, "target_c": int(target),
                       "gear": (classes or {}).get(int(_k)) in GEAR_CLASSES})

    def st(xs):
        if not xs:
            return {"n": 0}
        w = sum(1 for e in xs if e["net_c"] > 0)
        return {"n": len(xs), "resellable_pct": round(100 * sum(1 for e in xs if e["ok"]) / len(xs), 1),
                "win_pct": round(100 * w / len(xs), 1), "lb_pct": round(100 * wilson_lower(w, len(xs)), 1),
                "mean_net_pct": round(100 * statistics.mean(e["net_pct"] for e in xs), 1),
                "mean_net_g": _g(statistics.mean(e["net_c"] for e in xs)), "median_net_g": _g(statistics.median(e["net_c"] for e in xs))}
    catch_all = [e for e in ev if e["catch"]]
    goods = [e for e in catch_all if not e["gear"]]
    gear = [e for e in catch_all if e["gear"]]
    catch = goods
    hours_tot = sum(len(h["t"]) for h in hourly.values())
    by_hour = Counter(e["ct_hour"] for e in catch)
    win_hour = Counter(e["ct_hour"] for e in catch if e["net_c"] > 0)
    blocks = {}
    for a in range(0, 24, 3):
        xs = [e for e in catch if a <= e["ct_hour"] < a + 3]
        blocks[f"{a:02d}-{a + 3:02d}"] = {"n": len(xs), "wins": sum(1 for e in xs if e["net_c"] > 0),
                                          "net_g": _g(sum(e["net_c"] for e in xs))}
    best = sorted(catch, key=lambda e: -e["net_c"])[:6]
    per_item = defaultdict(lambda: {"n": 0, "wins": 0, "net_c": 0, "tr": 0, "va": 0})
    for e in catch:
        b = per_item[e["name"]]
        b["n"] += 1
        b["wins"] += e["net_c"] > 0
        b["net_c"] += e["net_c"]
        b["tr" if e["t"] + timedelta(hours=48) <= split else "va"] += 1 if e["net_c"] > 0 else 0
    repeat = sorted(([k, b["n"], b["wins"], _g(b["net_c"])] for k, b in per_item.items() if b["tr"] and b["va"]), key=lambda x: -x[3])
    return {"events": len(ev), "catchable": len(catch_all), "vanished_within_hour_pct": round(100 * (1 - len(catch_all) / len(ev)), 1) if ev else None,
            "all": st(ev), "catchable_stats": st(catch), "gear_stats": st(gear), "gear_validate": st([e for e in gear if e["t"] >= split]),
            "goods_events": len(goods), "gear_events": len(gear), "repeat_winners": repeat[:10],
            "train": st([e for e in catch if e["t"] + timedelta(hours=48) <= split]), "validate": st([e for e in catch if e["t"] >= split]),
            "split_utc": split.strftime("%Y-%m-%dT%H:%MZ"),
            "catchable_per_item_day": round(24 * len(catch_all) / max(1, hours_tot), 3), "items": len(hourly),
            "goods_per_day": round(len(goods) / max(1, (t1 - t0) / 24), 1),
            "by_ct_hour": {str(k): v for k, v in sorted(by_hour.items())}, "wins_by_ct_hour": {str(k): v for k, v in sorted(win_hour.items())},
            "by_ct_block": blocks,
            "examples": [{"name": e["name"], "ct": e["t"].astimezone(CT).strftime("%a %H:%M"), "buy_c": e["buy_c"], "target_c": e["target_c"],
                          "net_g": _g(e["net_c"])} for e in best]}


def per_item_analysis(ctx: dict, train: list[str], validate: list[str], names: dict) -> dict:
    cfg = {"min_disc": 0.05, "max_disc": 0.60, "relist": "p50_7", "hold_h": 48}
    ev = walk_forward_events(ctx, train + validate, cfg)
    by = defaultdict(lambda: {"tr": [], "va": []})
    trs = set(train)
    for p in ev:
        by[p["iid"]]["tr" if p["day"] in trs else "va"].append(p["fair"]["real_c"])
    rows = []
    for iid, b in by.items():
        rows.append({"iid": iid, "name": names.get(iid) or ctx["facts"].name(iid), "train_n": len(b["tr"]), "train_net_g": _g(sum(b["tr"])),
                     "train_win_pct": round(100 * sum(1 for v in b["tr"] if v > 0) / len(b["tr"])) if b["tr"] else None,
                     "val_n": len(b["va"]), "val_net_g": _g(sum(b["va"])),
                     "val_win_pct": round(100 * sum(1 for v in b["va"] if v > 0) / len(b["va"])) if b["va"] else None})
    elig = [r for r in rows if r["train_n"] >= 3]
    top = sorted([r for r in elig if r["train_net_g"] > 0], key=lambda r: -r["train_net_g"])[:15]
    top_va = [r for r in top if r["val_n"]]
    both = [r for r in rows if r["train_n"] >= 3 and r["val_n"] >= 2]
    corr = None
    if len(both) >= 10:
        xs = [r["train_net_g"] / r["train_n"] for r in both]
        ys = [r["val_net_g"] / r["val_n"] for r in both]
        if statistics.pstdev(xs) > 0 and statistics.pstdev(ys) > 0:
            corr = round(statistics.correlation(xs, ys), 2)
    persistent = [r for r in rows if r["train_n"] >= 3 and r["train_net_g"] > 0 and r["val_n"] >= 2 and r["val_net_g"] > 0]
    allva = [v for b in by.values() for v in b["va"]]
    return {"rule": "buy at the daily snapshot low when 5-60% under the 14-day median; relist at the median of the last 7 "
                    "daily lows; hold 48h; every item-day event, fair grade, realized net",
            "items": len(rows), "items_train_n3": len(elig), "items_train_positive": sum(1 for r in elig if r["train_net_g"] > 0),
            "top_train": top, "top_train_val_n": sum(r["val_n"] for r in top_va),
            "top_train_val_net_g": round(sum(r["val_net_g"] for r in top_va), 2),
            "top_train_val_positive": sum(1 for r in top_va if r["val_net_g"] > 0), "top_train_with_val": len(top_va),
            "per_pick_corr_train_val": corr, "persistent": sorted(persistent, key=lambda r: -r["val_net_g"])[:10],
            "all_validate": {"n": len(allva), "win_pct": round(100 * sum(1 for v in allva if v > 0) / len(allva), 1) if allva else None,
                             "mean_g": _g(statistics.mean(allva)) if allva else None, "total_g": _g(sum(allva))}}


# --------------------------------------------------------------------------- live vendor flips (page) + verdicts


def bnet_vendor_flips(agg: dict, catalog: dict, history: dict | None = None, limit: int = 8) -> dict:
    """Vendor flips in one Battle.net full-AH scan (fetch_ah_data calls this every run; no network): for items with a
    known vendor sell price (data/item_catalog.json), every listed price level under it in the in-memory order book
    (bnet_ah.aggregate_auctions "book", lowest 40 levels) is a buy-then-vendor flip worth (vendor - price) x qty --
    no AH cut, no deposit, no sale risk. Items whose own market sits under the vendor price (scan median under it, or
    the Battle.net daily median under it on >= 75% of days) go to "unverified": a real vendor floor could not sit above
    the market for days, so the vendor price in the data may be wrong (check the in-game Sell Price first). Items worth
    under VENDOR_MIN_PROFIT_C in total are dropped. {"rows": [...], "unverified": [...]}, biggest profit first."""
    vend = {}
    for k, e in (catalog or {}).items():
        if str(k).isdigit() and isinstance(e, dict) and (_num(e.get("vendor_sell")) or 0) > 0:
            vend[int(k)] = int(e["vendor_sell"])
    bad = unverified_vendor_ids(catalog, history)
    try:
        cache = load_cache()
    except Exception:  # noqa: BLE001
        cache = {}
    vend.update(checked_fah_vendor_prices(catalog, cache, history, bad))
    sus = suspect_vendor_items(history or {}, cache, vend)
    rows, unv = [], []
    for iid, row in (agg or {}).items():
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            continue
        v = vend.get(iid)
        if not v or not isinstance(row, dict) or not row.get("min_buyout") or row["min_buyout"] >= v:
            continue
        qty = prof = top = 0
        for price, q in row.get("book") or [[row["min_buyout"], 1]]:
            if price is None or price >= v:
                break
            qty += int(q)
            prof += (v - price) * int(q)
            top = max(top, int(price))
        if prof < VENDOR_MIN_PROFIT_C:
            continue
        e = catalog.get(str(iid)) or {}
        rec = {"item_id": iid, "name": e.get("name") or str(iid), "max_buy_c": top, "vendor_c": v, "qty": qty,
               "profit_c": int(prof), "median_c": int(row.get("median") or 0)}
        if iid in bad:
            continue  # Forever AH vendor price disagrees with Battle.net / the catalog: never a vendor flip
        (unv if iid in sus or (row.get("median") or 0) < v * SUSPECT_MKT_FRAC else rows).append(rec)
    key = lambda x: (-x["profit_c"], x["item_id"])  # noqa: E731
    return {"rows": sorted(rows, key=key)[:limit], "unverified": sorted(unv, key=key)[:limit]}


def checked_fah_vendor_prices(catalog: dict, cache: dict, history: dict | None, bad: set[int]) -> dict[int, int]:
    """Vendor sell prices from Forever AH's own data (vendor-deal snapshots, hourly item records) for items the
    catalog has no vendor price for -- e.g. Eidolon Talisman and Basilisk Bone, the only real vendor flips found, are
    not in the catalog, so the live hook could never show them. Kept only when checked: not on the unverified list,
    and the item's market value sits at or above the vendor price in the Forever AH data and in the Battle.net daily
    history (a real vendor floor cannot sit above the market for days)."""
    fah: dict[int, int] = {}
    mv_ok: dict[int, bool] = {}
    for sn in (cache or {}).get("vendor_snaps") or []:
        for r in sn.get("rows") or []:
            if r[4] > 0:
                iid = int(r[0])
                fah[iid] = int(r[4])
                mv_ok[iid] = mv_ok.get(iid, True) and bool(r[5]) and r[5] >= r[4]
    for k, h in ((cache or {}).get("hourly") or {}).items():
        if (_num(h.get("vend")) or 0) > 0:
            fah.setdefault(int(k), int(h["vend"]))
    dates = (history or {}).get("dates") or []
    out = {}
    for iid, v in fah.items():
        e = (catalog or {}).get(str(iid))
        if isinstance(e, dict) and (_num(e.get("vendor_sell")) or 0) > 0:
            continue  # the catalog price is used instead
        if iid in bad or iid in KNOWN_BAD_VENDOR_IDS or not mv_ok.get(iid, True):
            continue
        rows = ((history or {}).get("items") or {}).get(str(iid)) or []
        meds = [r[1] + r[2] for r in rows if isinstance(r, list) and len(r) >= 5 and 0 <= r[0] < len(dates) and r[1] > 0]
        if meds and sum(1 for x in meds if x < v * SUSPECT_MKT_FRAC) >= 0.75 * len(meds):
            continue
        out[iid] = v
    return out


KNOWN_BAD_VENDOR_IDS = frozenset({1818, 1828, 273125, 273127, 273129, 273130, 273131})


def unverified_vendor_ids(catalog: dict, history: dict | None = None) -> set[int]:
    """Items whose Forever AH vendor price is not trustworthy, so they never count as live vendor flips: the saved
    research list (data/edge_research.json suspect_vendor_ids), items where the Forever AH vendor price in the research
    cache disagrees with the Battle.net / catalog vendor price, plus the known bad ids as a fallback."""
    bad = set(KNOWN_BAD_VENDOR_IDS)
    try:
        saved = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        bad |= {int(x) for x in saved.get("suspect_vendor_ids") or []}
    except Exception:  # noqa: BLE001
        pass
    try:
        cache = load_cache()
    except Exception:  # noqa: BLE001
        cache = {}
    if cache:
        vend = vendor_map(catalog, cache)
        bad |= suspect_vendor_items(history or {}, cache, vend)
        fah = {}
        for sn in cache.get("vendor_snaps") or []:
            for r in sn.get("rows") or []:
                if r[4] > 0:
                    fah[int(r[0])] = int(r[4])
        for k, h in (cache.get("hourly") or {}).items():
            if (_num(h.get("vend")) or 0) > 0:
                fah.setdefault(int(k), int(h["vend"]))
        for k, e in (catalog or {}).items():
            if str(k).isdigit() and isinstance(e, dict) and (_num(e.get("vendor_sell")) or 0) > 0:
                f = fah.get(int(k))
                if f and f != int(e["vendor_sell"]):
                    bad.add(int(k))
    return bad


def enrich_catalog_vendor(catalog: dict, cache: dict) -> int:
    """Copy vendor sell prices seen in Forever AH data (vendor-deal snapshots, hourly item records) into the item
    catalog where it has none (source kept; new entries marked forever_ah_vendor). Returns entries changed."""
    n = 0
    seen = {}
    for s in cache.get("vendor_snaps") or []:
        for r in s.get("rows") or []:
            if r[4] > 0:
                seen[int(r[0])] = (r[1], int(r[4]))
    for k, h in (cache.get("hourly") or {}).items():
        if (_num(h.get("vend")) or 0) > 0:
            seen.setdefault(int(k), (h.get("name"), int(h["vend"])))
    for iid, (name, v) in sorted(seen.items()):
        e = catalog.get(str(iid))
        if e is None:
            catalog[str(iid)] = {"name": name, "category": "other", "quality": None, "vendor_sell": v, "source": "forever_ah_vendor"}
            n += 1
        elif isinstance(e, dict) and not (_num(e.get("vendor_sell")) or 0) > 0:
            e["vendor_sell"] = v
            n += 1
    return n


def _f(x, nd=1):
    return "—" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


NEUTRAL_DEPOSIT_MULT = 5  # neutral houses charge 5x the faction deposit rate


def deposit_note(items: list[dict]) -> str:
    """24h listing deposit on the selling house for the listed gaps (faction 60% of vendor, neutral 5x = 300%)."""
    if not items:
        return ""
    try:
        cat = json.loads((DATA / "item_catalog.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cat = {}
    try:
        cache = load_cache()
    except Exception:  # noqa: BLE001
        cache = {}
    fah = {}
    for sn in cache.get("vendor_snaps") or []:
        for r in sn.get("rows") or []:
            if r[4] > 0:
                fah[int(r[0])] = int(r[4])
    for k, h in (cache.get("hourly") or {}).items():
        if (_num(h.get("vend")) or 0) > 0:
            fah.setdefault(int(k), int(h["vend"]))
    bits = []
    for p in items:
        iid = int(p["iid"])
        v = _num((cat.get(str(iid)) or {}).get("vendor_sell")) or fah.get(iid)
        if not v:
            continue
        neutral_sale = p.get("dir") == "111->neutral"
        d = v * 0.60 * (NEUTRAL_DEPOSIT_MULT if neutral_sale else 1)
        bits.append(f"{p.get('name')} ~{_g(d)}g")
    if not bits:
        return ""
    return ("; 24h deposit per unit on the selling house (faction 60% of vendor price, neutral 5x that = 300%): "
            + ", ".join(bits))


def add_neutral_net(p: dict, vend: dict) -> None:
    """Deposit and net per unit after the sell house's cut AND one 24h deposit on the selling house.
    Forever lists for 2h / 8h / 24h at 5% / 20% / 60% of the vendor price (no 12h); neutral houses charge 5x, so a
    24h neutral listing deposits 300% of the vendor price (refunded on a sale, lost if it expires)."""
    v = _num(vend.get(int(p["iid"])))
    neutral_sale = p.get("dir") == "111->neutral"
    d = v * 0.60 * (NEUTRAL_DEPOSIT_MULT if neutral_sale else 1) if v else None
    p["deposit_c"] = int(round(d)) if d is not None else None
    p["net_after_deposit_c"] = int(round(p["net_per_unit_c"] - d)) if d is not None else None


def neutral_gap_text(p: dict) -> str:
    strict = p.get("sell_side_sold_strict")
    spd = (f"~{_f(strict)}/day sold (est.)" if strict is not None
           else f"~{_f(p.get('sell_side_spd'))}/day sold (Forever AH count, includes expired listings)")
    net = p.get("net_after_deposit_c")
    dep = p.get("deposit_c")
    tail = (f", net ~{_g(net)}g/unit after the cut and the ~{_g(dep)}g 24h deposit" if net is not None
            else f", ~{_g(p['net_per_unit_c'])}g/unit after the cut (deposit unknown)")
    return (f"{p['name']} (buy ~{_g(p['buy_med_c'])}g here, cheapest listing there ~{_g(p['sell_med_c'])}g{tail}, {spd})")


def verdicts(r: dict) -> list[dict]:
    """One plain verdict per area from the measured numbers (the Stats card reads these)."""
    v = []
    va = r["vendor"]
    sus = va.get("suspect_items") or []
    sus_g = sum((s.get("on_ah_profit_c") or 0) for s in sus)
    reag = [x for x in sus if (x.get("on_ah_profit_c") or 0) >= 10000]
    v.append({"area": "vendor", "title": "Vendor arbitrage",
              "edge": "real, tiny" if (va.get("snapshot_profit_median_c") or 0) > 0 else "none",
              "text": (f"{len(va.get('snapshots') or [])} full live pulls: about {_g(va.get('snapshot_profit_median_c'))}g of worth-a-click vendor profit "
                       f"on the AH at once ({', '.join(t['name'] for t in (va.get('top_items') or [])[:2])}); the other ~640 rows sit 1-4c under vendor. "
                       f"The ~{_g(sus_g)}g on {', '.join(x['name'] for x in reag[:5])} is not real: they sit at ~0.50g every day, which is the "
                       "Battle.net vendor price (0.5g); Forever AH lists 2.5g.")})
    ia = r["intraday"]
    v.append({"area": "intraday", "title": "Hour-of-day cycles",
              "edge": "yes" if ia.get("repeatable") and (ia.get("candidates_test_mean_net_pct") or -1) > 0 else "no",
              "text": (f"{ia.get('train_candidates', 0)} of {ia.get('items_tested', 0)} liquid items showed a ≥3% net hour-of-day swing on the "
                       f"first 4 days; on the later days those trades averaged {_f(ia.get('candidates_test_mean_net_pct'))}% net, "
                       f"{_f(ia.get('candidates_test_win_pct'))}% won (n {ia.get('candidates_test_trades', 0)}). "
                       + (f"{len(ia.get('repeatable') or [])} item(s) passed every check on 3+ later days. " if ia.get("repeatable") else
                           "No item held its swing on 3+ later days. ")
                        + f"Buying the market-wide cheap window ({(ia.get('market_window_test') or {}).get('buy_ct')} CT) and selling at "
                          f"{(ia.get('market_window_test') or {}).get('sell_ct')} CT: {_f((ia.get('market_window_test') or {}).get('test_win_pct'))}% won "
                          f"(n {(ia.get('market_window_test') or {}).get('test_trades')}).")})
    tb = r["thin"].get("best_by_train") or {}
    tv, tt = tb.get("validate") or {}, tb.get("train") or {}
    v.append({"area": "thin", "title": "Thin-market resets",
              "edge": "yes" if (tv.get("mean_real_g") or -1) > 0 and tv.get("n", 0) >= 8 and (tv.get("lb_pct") or 0) >= 50 else "no",
              "text": (f"best rule on train (wall ≥{tb.get('gap_pct')}% over the cheap layer, ≤{tb.get('supply_days')} days of supply): "
                       f"train {_f(tt.get('mean_real_g'), 2)}g/trade (n {tt.get('n')}), validate {_f(tv.get('mean_real_g'), 2)}g/trade, "
                       f"{_f(tv.get('win_pct'))}% won (n {tv.get('n')}).")})
    ne = r["neutral"]
    v.append({"area": "neutral", "title": "Neutral (Blackwater) AH", "edge": ne.get("verdict", "unknown"), "text": ne.get("verdict_text", "")})
    sn = r["snipe"]
    b = sn.get("undercut") or {}
    bv = b.get("validate") or {}
    hh = sn.get("hourly") or {}
    hv = hh.get("validate") or {}
    hg = hh.get("validate") or {}
    real_snipe = (hg.get("n") or 0) >= 20 and (hg.get("lb_pct") or 0) >= 50 and (hg.get("mean_net_pct") or -1) > 0
    v.append({"area": "snipe", "title": "Sniping 20–60% under value",
              "edge": "yes, small" if real_snipe else "no",
              "text": (f"Single cheap listings of stackable goods (hourly data): {_f(hh.get('vanished_within_hour_pct'))}% of dips were gone within "
                       f"the hour; the ones still there won {_f(hg.get('win_pct'))}% on the later days (n {hg.get('n')}, {_f(hg.get('mean_net_pct'))}% "
                       f"net, median {_f(hg.get('median_net_g'), 2)}g per unit), about {hh.get('goods_per_day')} a day across ~{hh.get('items')} watched items. "
                       f"Buying whole dip days instead (daily data) lost: {_f(bv.get('win_pct'))}% won, {_f(bv.get('mean_real_g'), 2)}g each (n {bv.get('n')}). "
                       f"Gear dips are mostly worse random suffixes ({_f((hh.get('gear_validate') or {}).get('win_pct'))}% won).")})
    pi = r["per_item"]
    v.append({"area": "per_item", "title": "Per-item edges",
              "edge": "yes" if pi.get("top_train_val_net_g", 0) > 0 and pi.get("top_train_val_positive", 0) * 2 > pi.get("top_train_with_val", 0) else "no",
              "text": (f"Only {pi.get('items_train_positive')} of {pi.get('items_train_n3')} items with 3+ train picks made money on train; "
                       f"the best ones went {_f(pi.get('top_train_val_net_g'), 2)}g on validate ({pi.get('top_train_val_n')} picks). Losers keep "
                       f"losing (train→validate per-pick correlation {_f(pi.get('per_pick_corr_train_val'), 2)}); every validate pick together: "
                       f"{_f((pi.get('all_validate') or {}).get('win_pct'))}% won, {_f((pi.get('all_validate') or {}).get('mean_g'), 2)}g each.")})
    return v


# --------------------------------------------------------------------------- main


def analyze(cache: dict) -> dict:
    import bnet_ah  # noqa: PLC0415
    import fah_history  # noqa: PLC0415
    import flip_backtest as fb  # noqa: PLC0415
    import strategy_experiments as se  # noqa: PLC0415
    fah = fah_history.load(DATA / fah_history.HISTORY_NAME)
    bnet = bnet_ah.load_full_ah_history()
    catalog = bnet_ah.load_item_catalog()
    latest = json.loads((DATA / "latest.json").read_text(encoding="utf-8"))
    names = {int(k): e.get("name") for k, e in (catalog or {}).items() if str(k).isdigit() and isinstance(e, dict)}
    for k, h in (cache.get("hourly") or {}).items():
        names.setdefault(int(k), h.get("name"))
    for s in cache.get("vendor_snaps") or []:
        for r in s.get("rows") or []:
            names.setdefault(int(r[0]), r[1])
    vend = vendor_map(catalog, cache)
    rates = rates_from(latest)
    ctx = se.make_ctx(fah, bnet, catalog)
    m = ctx["market"]
    m_rates = {}
    for k in (cache.get("hourly") or {}):
        rr = m.rate(int(k), m.last_full_day)
        if rr:
            m_rates[int(k)] = rr
    wf_days = [d for d in m.fah_days[fb.WARMUP_DAYS:] if d <= m.last_full_day]
    train = [d for d in wf_days if "2026-11-19" <= d <= "2026-12-10"]
    validate = [d for d in wf_days if d >= "2026-12-13"]
    out = {"version": VERSION, "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "data_through": m.last_full_day, "house": "us-111 (Alliance, PvE)",
           "split": {"train": [train[0], train[-1]] if train else None, "validate": [validate[0], validate[-1]] if validate else None,
                     "note": "train picks decided Nov 19-Dec 10 so their 48h windows close before validate starts Dec 13"},
           "hourly": {"items": len(cache.get("hourly") or {}), "fetched_at": cache.get("hourly_fetched_at")}}
    out["vendor"] = vendor_analysis(bnet, cache, vend, names)
    out["intraday"] = intraday_analysis(cache, vend, rates)
    out["thin"] = thin_reset_analysis(cache, vend, rates, m_rates)
    neu = neutral_analysis(cache, names, gear_ids(latest, cache))
    pers = neu.get("persistence") or []
    good = [p for p in pers if p["days"] >= 5 and p["days_positive"] >= 0.8 * p["days"] and p["median_net_pct"] >= 5 and not p.get("gear")]
    home = [p for p in good if p.get("house_id") == LIKELY_HOME_NEUTRAL]
    home_pers = [p for p in pers if p.get("house_id") == LIKELY_HOME_NEUTRAL]
    home_rank = sorted(home, key=lambda p: -p["net_per_unit_c"] * min(max(1.0, p["sell_side_sold_strict"]
                                                                          if p.get("sell_side_sold_strict") is not None
                                                                          else (p.get("sell_side_spd") or 1)), 10))
    if neu.get("status") == "not fetched":
        neu["verdict"], neu["verdict_text"] = "unknown", "neutral houses not fetched"
    else:
        neu["verdict"] = "yes, small" if home else "no"
        other = sorted({p["house_id"] for p in good if p.get("house_id") != LIKELY_HOME_NEUTRAL})
        vend_n = vendor_map(catalog, cache)
        for p in home_rank:
            add_neutral_net(p, vend_n)
        neu["verdict_text"] = (f"Blackwater {LIKELY_HOME_NEUTRAL} is the neutral house of the Normal (PvE) ruleset that Alliance house 111 belongs to "
                               f"(confirmed by Blizzard staff on the Blizzard API forum). {len(home)} of its "
                               f"{len(home_pers)} biggest current gaps held on ≥80% of ≥5 days at ≥5% net after cuts"
                               + (": " + ", ".join(neutral_gap_text(p) for p in home_rank[:5]) if home else "")
                               + ". Gaps: buy at the median listing here, sell just under the cheapest listing there (what a new listing "
                                 "has to beat to sell), after the 15% neutral cut; gear with random suffixes is left out"
                               + "; the deposit comes back only if it sells. Sold/day (est.) on the selling house = Forever AH's count of units "
                                 "leaving the AH (it includes expired listings) minus the units listed there, never below the average "
                                 "daily drop in listed units; it is rough on a thin house. "
                                 "The volume is thin, so carry a few at a time"
                               + (f". Persistent gaps on other rulesets' neutral houses ({', '.join(str(x) for x in other)}) can't be used from Normal." if other else "."))
        neu["persistent"] = good
    out["neutral"] = neu
    classes = {int(r["item_id"]): r.get("item_class") for r in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or [])
               if r.get("item_id") and r.get("item_class")}
    classes.update({int(k): h["cls"] for k, h in (cache.get("hourly") or {}).items() if h.get("cls")})
    out["snipe"] = snipe_analysis(ctx, train, validate, cache, classes)
    out["per_item"] = per_item_analysis(ctx, train, validate, names)
    out["verdicts"] = verdicts(out)
    out["suspect_vendor_ids"] = sorted(s["iid"] for s in out["vendor"]["suspect_items"])
    return out


def main(argv: list[str]) -> int:
    cache = load_cache()
    latest = json.loads((DATA / "latest.json").read_text(encoding="utf-8"))
    changed = False
    if "--fetch-vendor" in argv:
        s = fetch_vendor_snapshot(cache)
        print("vendor snapshot:", (s or {}).get("as_of"), len((s or {}).get("rows") or []), "rows")
        changed = bool(s)
    if "--fetch-hourly" in argv:
        print("hourly fetched:", fetch_hourly(cache, liquid_ids(latest), refresh="--missing-only" not in argv))
        changed = True
    if "--fetch-classes" in argv:
        print("classes:", fetch_classes(cache))
        changed = True
    if "--fetch-neutral" in argv:
        fetch_neutral(cache, liquid_ids(latest, 80))
        changed = True
    if "--neutral-hist" in argv:
        print("neutral histories:", fetch_neutral_hist(cache, 9, 20))  # house_key 9 = Blackwater 117
        changed = True
    if changed:
        save_cache(cache)
    if "--enrich-catalog" in argv:
        import bnet_ah  # noqa: PLC0415
        cat = bnet_ah.load_item_catalog()
        print("catalog vendor prices added:", enrich_catalog_vendor(cat, cache))
        bnet_ah.save_item_catalog(cat)
    if "--no-analyze" in argv:
        return 0
    res = analyze(cache)
    if "--dry-run" not in argv:
        OUT_PATH.write_text(json.dumps(res, separators=(",", ":"), sort_keys=True, default=str) + "\n", encoding="utf-8")
    for v in res["verdicts"]:
        print(f"[{v['edge']}] {v['title']}: {v['text']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
