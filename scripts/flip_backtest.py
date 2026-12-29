#!/usr/bin/env python3
"""Profitability audit, Phase 1 (measure only): would the dashboard's pure flips have made gold?

Offline, deterministic, stdlib only. Writes data/flip_backtest.json and prints a summary. Not run by the workflow;
build_dashboard.py renders the compact "Honest backtest" panel (Stats tab) from the file when it exists.

    python3 scripts/flip_backtest.py [--quiet]

A. WALK-FORWARD REPLAY of the current deterministic pick logic. For every past UTC day D a snapshot is rebuilt from
   data up to D only (every history truncated to <= D, the scorecard to calls graded by then) and run through the
   live functions in live order: bnet_ah.aggregate_auctions -> scan_full_ah_opportunities -> compute_cycle_metrics
   -> screen_overnight_candidates -> quant_engine.build_quant -> trap_filters.build_trap_shield -> fah_trends.apply
   -> pure_flip.finalize -> analyze_with_gemini.build_fallback (the rule-based brief) -> trap_filters.filter_analysis
   -> pure_flip.apply -> build_dashboard.select_plan (the Tonight's-plan cards and their bankroll sizing).
   Picks: "plan" = the plan cards, "Overnight" = the fitted overnight picks (build_dashboard.pick_sizing),
   "Flips" = pure_flip.flip_actions' buy-now quant flips (no 5-card limit). Deals and Gemini picks cannot be
   replayed (no historical deal feed, no historical model calls): they are graded only as actual picks (C).
   Approximations (the history lacks the live inputs; see APPROX in the output):
     - universe = the ~540 items of data/fah_history.json.gz (the live scan sees ~7,800 Battle.net items);
     - the live Battle.net aggregate row is synthesized from the Forever AH day: snapshot min = midpoint of the
       day's lowest and p10 (calibrated: on the 3,991 overlapping item-days a Battle.net scan's min sits at the
       median 53% of the way from Forever AH lowest to p10), a synthetic order book through min / p10 / median
       (upper half mirrored in log space) aggregated by the real bnet_ah.aggregate_auctions, listings = Forever AH
       listings; the daily history rows the screener / quant read are built the same way;
     - Forever AH market rows: market value = mean of the last 7 daily p10 (median error 3.6% vs the live
       field), sold/day = SPD_PER_LISTED_UNIT x the 14-day median listed quantity (the live Forever AH sold/day
       is 1.76x the listed quantity at the median, log-correlation 0.96 over 142 items), 24h / 7d change from p10;
     - cycle metrics from the Forever AH daily points (no historical hourly data: no night-vs-prime signal);
     - no crafting, deals, movers or tracked-watchlist inputs; is_commodity / vendor price are static item facts
       taken from any recorded snapshot.
B. HONEST GRADING: scripts/honest_grade.py (one shared function). Fill and sell on Battle.net scans where they
   exist (confidence "high"), else on the Forever AH daily lowest (confidence "low").
C. ACTUAL PICKS: every commit of data/latest.json (fitted overnight picks, live deals, buy-now quant flips) and
   data/gemini_analysis.json (top actions = plan cards, flip candidates, overnight picks; Gemini vs rule-based by
   the action's src / the brief status), read with read-only git, entry at the commit time. Cooldown crafts and
   other non-flip plays are excluded and counted. Repeat calls of an item within its window are deduplicated.
D. Metrics per population, breakdowns, 250g bankroll simulation of the plan cards, early / late split.
"""

from __future__ import annotations

import json
import math
import re
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import analyze_with_gemini  # noqa: E402
import bnet_ah  # noqa: E402
import build_dashboard  # noqa: E402
import fah_history  # noqa: E402
import fah_trends  # noqa: E402
import fetch_ah_data  # noqa: E402
import honest_grade as hg  # noqa: E402
import pure_flip  # noqa: E402
import quant_engine  # noqa: E402
import trap_filters  # noqa: E402

DATA_DIR = ROOT / "data"
OUT_PATH = DATA_DIR / "flip_backtest.json"
CT = ZoneInfo("America/Chicago")
VERSION = 1

BANKROLL_G = 250
DEFAULT_HOLD_H = 48
MIN_HOLD_H = 48  # daily data cannot grade a shorter window ("12h" on an overnight pick is its listing duration)
WARMUP_DAYS = 6  # the pure-flip gate needs >= 5 observed days
SPD_PER_LISTED_UNIT = 1.76
HIST_DAYS = 30  # live full_ah_history keeps 30 daily rollups
SYNTH_MAX_LISTINGS = 400
EARLY_SHARE = 0.60
STRATEGIES = ("plan", "Flips", "Overnight", "deals", "Gemini")
STRAT_PRIORITY = {s: i for i, s in enumerate(STRATEGIES)}
PRICE_BANDS = ((0, 10_000, "<1g"), (10_000, 100_000, "1-10g"), (100_000, 500_000, "10-50g"), (500_000, math.inf, "50g+"))
SPD_BANDS = ((0, 5, "<5"), (5, 25, "5-25"), (25, 100, "25-100"), (100, math.inf, "100+"))
_norm = trap_filters._norm


def log(msg: str) -> None:
    print(f"[flip_backtest] {msg}", file=sys.stderr)


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _day(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _dt(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pct(a, b) -> float | None:
    return round((a / b - 1.0) * 100.0, 1) if _num(a) and _num(b) and b > 0 else None


def parse_hold_h(text) -> int:
    """A pick's hold window in hours: the longest '<n>d' / '<n>h' amount in its hold text ("1–3d" -> 72), floored at
    MIN_HOLD_H; DEFAULT_HOLD_H without one."""
    hrs = [float(n) * (24 if u.lower() == "d" else 1) for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*([dh])\b", str(text or ""), re.I)]
    return int(max([MIN_HOLD_H] + [h for h in hrs if h <= 24 * 14])) if hrs else DEFAULT_HOLD_H


# --------------------------------------------------------------------------- read-only data


def git_versions(path: str) -> list[tuple[str, datetime]]:
    """(sha, commit time) of every commit touching path, oldest first (read-only git)."""
    try:
        out = subprocess.run(["git", "log", "--format=%H %cI", "--", path], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    res = []
    for line in out.splitlines():
        sha, _, ts = line.partition(" ")
        try:
            res.append((sha, datetime.fromisoformat(ts.strip()).astimezone(timezone.utc)))
        except ValueError:
            continue
    return sorted(res, key=lambda x: x[1])


def git_json(sha: str, path: str):
    try:
        txt = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        return json.loads(txt)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        return None


class Market:
    """Every observed price per item and UTC day: Forever AH daily rows, Battle.net daily rollups and per-run scans."""

    def __init__(self, fah: dict, bnet: dict):
        self.fah: dict[int, dict[str, list]] = {}
        for k in (fah.get("items") or {}):
            if str(k).isdigit():
                pts = dict(fah_history.series(fah, k))
                if pts:
                    self.fah[int(k)] = pts
        self.fah_days = sorted({d for pts in self.fah.values() for d in pts})
        self.fah_updated = fah_history.parse_iso(fah.get("updated"))
        # Battle.net: {iid: {day: [(ts or None, min, med, qty, auctions), ...]}}; a daily rollup is that day's latest
        # run, so it is only used for days without a per-run scan of the item
        self.bnet: dict[int, dict[str, list]] = {}
        dates = bnet.get("dates") or []
        runs_by: dict[int, dict[str, list]] = {}
        for run in bnet_ah.get_runs(bnet):
            ts = bnet_ah._parse_iso(run.get("ts"))
            if not ts:
                continue
            for iid, (mn, med, qty, auc) in bnet_ah.decode_run(run).items():
                runs_by.setdefault(int(iid), {}).setdefault(_day(ts), []).append((ts, mn, med, qty, auc))
        for k, rows in (bnet.get("items") or {}).items():
            if not str(k).isdigit():
                continue
            iid = int(k)
            per = self.bnet.setdefault(iid, {})
            for r in rows:
                if isinstance(r, list) and len(r) >= 5 and 0 <= r[0] < len(dates) and r[1] > 0:
                    per[dates[r[0]]] = [(None, r[1], r[2], r[3], r[4])]
            for day, scans in (runs_by.get(iid) or {}).items():
                per[day] = sorted(scans, key=lambda s: s[0])
        for iid, per in runs_by.items():
            if iid not in self.bnet:
                self.bnet[iid] = dict(per)
        stamps = [bnet_ah._parse_iso(bnet.get("updated_at_utc")), self.fah_updated]
        newest = max([s for s in stamps if s] or [datetime(2000, 1, 1, tzinfo=timezone.utc)])
        self.last_full_day = _day(newest - timedelta(days=1))  # the newest UTC day is still incomplete

    def obs(self, iid: int, day: str, fah_low: str = "lowest") -> dict | None:
        """The day's observations: Battle.net scans (high) when the item was scanned that day, else Forever AH (low).
        fah_low="snapshot" (sensitivity only): a Forever AH day's lowest is replaced by the scan-equivalent
        (lowest + p10) / 2 -- the all-day minimum sits 34% under the median on the median item-day."""
        scans = (self.bnet.get(iid) or {}).get(day)
        if scans:
            last = scans[-1]
            return hg.day_obs(day, [s[1] for s in scans], med=statistics.median([s[2] for s in scans]),
                              qty=last[3], listings=last[4], src="bnet")
        row = (self.fah.get(iid) or {}).get(day)
        if row and row[0]:
            low = snap_min(row) if fah_low == "snapshot" else row[0]
            return hg.day_obs(day, [low], med=row[1], qty=row[3], listings=row[4], p10=row[2], src="fah")
        return None

    def rate(self, iid: int, day: str) -> float | None:
        """Units-decline sold/day from data up to `day` (Forever AH daily quantity, else Battle.net daily)."""
        pts = self.fah.get(iid) or {}
        days = [d for d in pts if d <= day]
        if len(days) >= 4:
            ordered = [pts[d][3] for d in sorted(days)]
            r = hg.units_decline_rate(ordered)
            if r is not None:
                return r
        b = self.bnet.get(iid) or {}
        qs = [b[d][-1][3] for d in sorted(b) if d <= day]
        return hg.units_decline_rate(qs)

    def known(self, iid: int) -> bool:
        return iid in self.fah or iid in self.bnet


# --------------------------------------------------------------------------- grading one pick


def grade_pick(m: Market, p: dict, vendor: dict, vendor_frac: dict, fah_low: str = "lowest", deposits: bool = True) -> dict:
    """Window = UTC days after the fill day whose start falls before decision time + hold; complete when the last
    of them is a full day of data. vendor_frac: {category: proxy vendor price / buy price} for unknown vendor prices."""
    t = datetime.fromisoformat(p["t"].replace("Z", "+00:00"))
    fill_day = p["day"]
    end = t + timedelta(hours=p["hold_h"])
    days = []
    d = _dt(fill_day) + timedelta(days=1)
    while d < end:
        days.append(_day(d))
        d += timedelta(days=1)
    complete = bool(days) and days[-1] <= m.last_full_day
    if not m.known(p["iid"]):
        return {**p, "status": "unobserved"}
    g = hg.grade(p["buy_c"], p["sell_c"], p["qty"], m.obs(p["iid"], fill_day, fah_low),
                 [m.obs(p["iid"], x, fah_low) for x in days], m.rate(p["iid"], fill_day),
                 vendor.get(p["iid"]) if deposits else None, complete=complete,
                 vendor_frac=vendor_frac.get(p["cat"], vendor_frac[""]) if deposits else 0.0)
    g["conf_grade"] = g.pop("conf")  # the grade's data confidence; "conf" stays the pick's own confidence
    g["rate"] = round(m.rate(p["iid"], fill_day) or 0.0, 1)
    g["t_close"] = _iso(_dt(days[-1]) + timedelta(days=1)) if days else p["t"]
    return {**p, **g}


# --------------------------------------------------------------------------- static item facts


class Facts:
    """Names, categories, quality, vendor price and commodity status: static item facts (catalog + recorded rows)."""

    def __init__(self, catalog: dict, snaps: list[dict]):
        self.catalog = {k: dict(v) for k, v in catalog.items() if isinstance(v, dict) and str(k).isdigit()}
        self.commodity: dict[int, bool] = {}
        self.vendor: dict[int, int] = {}
        self.name_to_id: dict[str, int] = {}
        for k, v in sorted(self.catalog.items(), key=lambda kv: int(kv[0])):
            if _num(v.get("vendor_sell")) and v["vendor_sell"] > 0:
                self.vendor[int(k)] = int(v["vendor_sell"])
            if v.get("name"):
                self.name_to_id.setdefault(_norm(v["name"]), int(k))
        for d in snaps:
            for r in self._rows(d):
                iid = r.get("item_id")
                if not isinstance(iid, int):
                    continue
                if isinstance(r.get("is_commodity"), bool):
                    self.commodity.setdefault(iid, r["is_commodity"])
                if _num(r.get("vendor_sell")) and r["vendor_sell"] > 0:
                    self.vendor.setdefault(iid, int(r["vendor_sell"]))
                nm = r.get("name") or r.get("item_name")
                if nm:
                    self.name_to_id.setdefault(_norm(nm), iid)
                    e = self.catalog.setdefault(str(iid), {"name": nm, "category": r.get("category") or "other"})
                    e.setdefault("name", nm)
        for k, e in self.catalog.items():
            if e.get("vendor_sell") is None and int(k) in self.vendor:
                e["vendor_sell"] = self.vendor[int(k)]

    @staticmethod
    def _rows(d: dict):
        if not isinstance(d, dict):
            return
        for r in (d.get("expanded_market") or []) + (d.get("tracked_items") or []):
            if isinstance(r, dict):
                yield r
        fa = d.get("full_ah") if isinstance(d.get("full_ah"), dict) else {}
        for b in ("underpriced_snipes", "thin_supply_resets", "high_velocity_flips", "buyout_wall_traps"):
            for r in fa.get(b) or []:
                if isinstance(r, dict):
                    yield r
        for c in ((d.get("overnight_candidates") or {}).get("candidates") or []):
            if isinstance(c, dict):
                yield c

    def vendor_fracs(self, m: "Market") -> dict:
        """{category: p75 of vendor price / Forever AH median price} over items with a known vendor price (>= 5 per
        category, else the overall p75 under key ""): the conservative deposit proxy for unknown vendor prices."""
        by: dict[str, list] = {}
        for iid, v in self.vendor.items():
            meds = [r[1] for r in (m.fah.get(iid) or {}).values() if r[1]]
            if meds:
                by.setdefault(self.category(iid), []).append(v / statistics.median(meds))
        allr = [x for xs in by.values() for x in xs]
        p75 = lambda xs: round(statistics.quantiles(xs, n=4)[2], 3)  # noqa: E731
        out = {"": p75(allr) if len(allr) >= 5 else hg.VENDOR_PROXY_FRAC}
        out.update({c: p75(xs) for c, xs in sorted(by.items()) if len(xs) >= 5})
        return out

    def name(self, iid) -> str:
        return str((self.catalog.get(str(iid)) or {}).get("name") or f"Item {iid}")

    def category(self, iid) -> str:
        return str((self.catalog.get(str(iid)) or {}).get("category") or "other")

    def is_commodity(self, iid) -> bool:
        if iid in self.commodity:
            return self.commodity[iid]
        e = self.catalog.get(str(iid)) or {}
        return e.get("category") in bnet_ah.OVERNIGHT_LIQUID_CATEGORIES and e.get("quality") not in trap_filters.GEAR_QUALITIES

    def item_id(self, iid, name) -> int | None:
        if isinstance(iid, int) and not isinstance(iid, bool):
            return iid
        return self.name_to_id.get(_norm(name))


# --------------------------------------------------------------------------- A. walk-forward snapshot


def _interp(pts: list[tuple[float, float]], u: float) -> float:
    for (u0, p0), (u1, p1) in zip(pts, pts[1:]):
        if u <= u1:
            return p0 + (p1 - p0) * ((u - u0) / (u1 - u0) if u1 > u0 else 0.0)
    return pts[-1][1]


def snap_min(row: list) -> int:
    lo, _med, p10 = row[0], row[1], row[2]
    return int(round((lo + p10) / 2)) if p10 and p10 > lo else int(lo)


def synth_listings(iid: int, smin: int, p10, med: int, qty: int, listings: int, commodity: bool) -> list[dict]:
    """A synthetic order book with the day's shape: min -> p10 (10% of units) -> median (50%), upper half mirrored."""
    n = max(1, min(int(listings or 1), int(qty), SYNTH_MAX_LISTINGS))
    p10e = max(int(p10 or smin), smin)
    mede = max(int(med), p10e)
    p90 = max(mede, min(mede * mede / p10e if p10e else mede, 2.0 * mede))
    pts = [(0.0, float(smin)), (0.10, float(p10e)), (0.50, float(mede)), (0.90, p90), (1.0, p90 * 1.1)]
    base, extra = divmod(int(qty), n)
    out, cum = [], 0
    for k in range(n):
        q = base + (1 if k < extra else 0)
        if q <= 0:
            continue
        price = max(1, int(round(_interp(pts, cum / qty))))
        cum += q
        out.append({"item": {"id": iid}, "quantity": q, **({"unit_price": price} if commodity else {"buyout": price * q})})
    return out


def scorecard_at(sc: dict, t: datetime) -> dict:
    """The scorecard as it stood at t: calls created by then, graded only if graded by then."""
    calls = []
    for c in (sc or {}).get("calls") or []:
        if not isinstance(c, dict) or str(c.get("created_at_utc") or "") > _iso(t):
            continue
        if c.get("status") in ("hit", "miss", "expired") and str(c.get("graded_at_utc") or "9") > _iso(t):
            c = {**c, "status": "open"}
        calls.append(c)
    return {"calls": calls}


def build_snapshot(ctx: dict, day: str, now: datetime | None = None, cur: dict | None = None) -> dict:
    """The live `latest.json` the fetch step would have written at `now` (default: the end of UTC day `day`), from data
    <= day. cur = {item id: [min, median, None, qty, auctions]} of a real Battle.net scan taken that day: it replaces
    the Forever AH day as the live row (earlier days stay Forever AH; items the scan lacks are left out)."""
    m: Market = ctx["market"]
    facts: Facts = ctx["facts"]
    now = now or _dt(day) + timedelta(days=1)
    now_ct = now.astimezone(CT)
    hist_days = [d for d in m.fah_days if d <= day][-HIST_DAYS:]
    if day not in hist_days:
        hist_days = (hist_days + [day])[-HIST_DAYS:]
    idx = {d: i for i, d in enumerate(hist_days)}
    regular, commodity, rows, cycles = [], [], [], {}
    hist_items: dict[str, list] = {}
    for iid, src_pts in m.fah.items():
        pts = src_pts if cur is None else {**{d: r for d, r in src_pts.items() if d < day},
                                           **({day: cur[iid]} if iid in cur else {})}
        mine = [(d, pts[d]) for d in hist_days if d in pts and pts[d][0] and pts[d][1] and pts[d][3]]
        if mine:
            hist_items[str(iid)] = [[idx[d], snap_min(r), int(r[1]), int(r[3]), int(r[4] or 1)] for d, r in mine]
        row = pts.get(day)
        if not row or not row[0] or not row[1] or not row[3] or not row[4]:
            continue
        lo, med, p10, qty, n = row
        smin = min(snap_min(row), med)
        is_comm = facts.is_commodity(iid)
        (commodity if is_comm else regular).extend(synth_listings(iid, smin, p10, med, qty, n, is_comm))
        q14 = [r[3] for d, r in mine[-14:] if r[3]]
        p10s = [r[2] or r[0] for _d, r in mine]
        prev = pts.get(_day(_dt(day) - timedelta(days=1)))
        wk = pts.get(_day(_dt(day) - timedelta(days=7)))
        e = facts.catalog.get(str(iid)) or {}
        rows.append({
            "item_id": iid, "name": facts.name(iid), "category": facts.category(iid), "quality": e.get("quality"),
            "vendor_sell": facts.vendor.get(iid), "min_unit": smin, "p10_unit": p10, "median_unit": med,
            "quantity": qty, "listings": n, "price": p10 or smin,
            "market_value": int(round(statistics.mean(p10s[-7:]))) if p10s else None,
            "sold_per_day": round(SPD_PER_LISTED_UNIT * statistics.median(q14), 2) if q14 else None,
            "change_24h_pct": _pct(p10 or lo, (prev[2] or prev[0]) if prev else None),
            "change_7d_pct": _pct(p10 or lo, (wk[2] or wk[0]) if wk else None),
            "days_seen": len(mine),
        })
        daily = [{"ts": f"{d}T00:00:00Z", "min_unit": r[0], "p10_unit": r[2], "median_unit": r[1], "quantity": r[3],
                  "listings": r[4]} for d, r in mine]
        cm = fetch_ah_data.compute_cycle_metrics(iid, facts.name(iid), facts.category(iid), rows[-1]["sold_per_day"],
                                                 hourly_points=None, daily_points=daily)
        if cm:
            cycles[str(iid)] = cm
    agg = bnet_ah.aggregate_auctions(regular, commodity)
    for r in rows:
        a = agg.get(r["item_id"])
        if a:  # the synthetic book is capped at SYNTH_MAX_LISTINGS: the counts are the observed listings
            a["auction_count"] = a["buyout_auction_count"] = int(r["listings"])
    hist = {"version": bnet_ah.HISTORY_VERSION, "dates": hist_days, "items": hist_items, "runs": [],
            "updated_at_utc": _iso(now)}
    fah_by_id = {r["item_id"]: r for r in rows}
    catalog = facts.catalog
    full_ah = bnet_ah.scan_full_ah_opportunities(agg, hist, catalog, forever_ah_by_id=fah_by_id)
    oc = bnet_ah.screen_overnight_candidates(agg, hist, catalog, forever_ah_by_id=fah_by_id, cycle_metrics=cycles,
                                             now_ct=now_ct, bankroll_g=float(BANKROLL_G), max_candidates=15)
    oc.setdefault("stats", {})["source_mode"] = "bnet_full_ah"
    out = {"generated_at_utc": _iso(now), "generated_at_ct": now_ct.strftime("%Y-%m-%d %H:%M %Z"), "ah_cut": 0.05,
           "data_source_mode": "bnet_full_ah_hybrid", "full_ah": full_ah, "tracked_items": [], "expanded_market": rows,
           "history": {}, "cycle_metrics": cycles, "overnight_candidates": oc, "cooldown_margins": ctx["cooldowns"],
           "crafting": {}, "movers": {}, "deals": [], "stale_sections": []}
    out["quant"] = quant_engine.build_quant(out, hist, scorecard_at(ctx["scorecard"], now), agg=agg, now=now)
    trap_filters.build_trap_shield(out, history=hist, agg=agg, catalog=catalog, now=now)
    fah_trends.apply(out, ctx["trends_at"](day))
    pure_flip.finalize(out)
    return out


def _trap(t) -> tuple[str | None, list[str]]:
    if not isinstance(t, dict):
        return None, []
    return t.get("v"), sorted({str(c) for c in (t.get("codes") or t.get("flags") or []) if isinstance(c, str)})


def walk_forward_day(ctx: dict, day: str, now: datetime | None = None, cur: dict | None = None,
                     src: str = "walk_forward") -> list[dict]:
    """Run the live selection on the rebuilt snapshot of `day` (or of a Battle.net scan: now + cur); every pick it
    would have shown."""
    facts: Facts = ctx["facts"]
    out = build_snapshot(ctx, day, now, cur)
    a = analyze_with_gemini.build_fallback(out)
    trap_filters.filter_analysis(a, out)
    pure_flip.apply(a, out)
    t = _iso(now or _dt(day) + timedelta(days=1))
    q = (out.get("quant") or {}).get("items") or {}
    picks = []

    def add(strategy, iid, buy, sell, qty, conf, trap, hold_h, spd):
        if not isinstance(iid, int) or not buy or not sell or not qty or qty < 1:
            return
        v, codes = _trap(trap)
        picks.append({"src": src, "strategy": strategy, "card": strategy == "plan", "t": t, "day": day, "iid": iid, "name": facts.name(iid),
                      "cat": facts.category(iid), "conf": str(conf or "n/a").lower(), "trap": v or "n/a", "codes": codes,
                      "buy_c": int(buy), "sell_c": int(sell), "qty": int(qty), "hold_h": hold_h,
                      "spd": round(spd, 1) if _num(spd) is not None else None})

    plan, _hold = build_dashboard.select_plan(a, out)
    for pd in plan:
        x = pd["x"]
        sz = pd["sizing"] or {}
        add("plan", pd["iid"] if isinstance(pd["iid"], int) else x.get("item_id"), pd["buy_c"], pd["sell_c"], sz.get("qty"),
            pd["conf"], pd["trap"], parse_hold_h(x.get("hold_time")), (x.get("ev") or {}).get("spd"))
    for c in (out.get("overnight_candidates") or {}).get("candidates") or []:
        if c.get("fits_overnight_budget") is False:
            continue
        sz = build_dashboard.pick_sizing(c) or {}
        add("Overnight", c.get("item_id"), c.get("buy_max_copper"), c.get("relist_target_copper"), sz.get("qty"),
            c.get("confidence"), c.get("trap"), DEFAULT_HOLD_H, c.get("sold_per_day"))
    for x in pure_flip.flip_actions(out, limit=10 ** 6):
        if not str(x.get("buy_window") or "").startswith("Now"):
            continue  # the overnight half of flip_actions is graded above
        iid = x.get("item_id")
        add("Flips", iid, pure_flip._g2c(x.get("max_buy")), pure_flip._g2c(x.get("target_sell")),
            (x.get("sizing") or {}).get("qty"), x.get("confidence"), (q.get(str(iid)) or {}).get("trap"),
            parse_hold_h(x.get("hold_time")), (x.get("ev") or {}).get("spd"))
    return picks


# --------------------------------------------------------------------------- C. actual picks recorded in git


def actual_picks(ctx: dict, versions: list[tuple[str, datetime, dict | None, dict | None]]) -> tuple[list[dict], dict]:
    """Picks shown by every recorded snapshot / brief (entry at the commit time) + excluded counts by reason."""
    facts: Facts = ctx["facts"]
    picks: list[dict] = []
    excluded: dict[str, int] = {}

    def skip(why: str) -> None:
        excluded[why] = excluded.get(why, 0) + 1

    def add(t: datetime, strategy, iid, name, buy, sell, qty, conf, trap, hold_h, spd, cooldown_info=None, x=None, card=False):
        if x is not None and pure_flip.is_cooldown_play(x, cooldown_info):
            return skip("cooldown craft")
        iid = facts.item_id(iid, name)
        if iid is None:
            return skip("unknown item")
        if not buy or not sell or buy <= 0 or sell <= 0:
            return skip("no parsable price")
        if not qty or qty < 1:
            return skip("no quantity")
        v, codes = _trap(trap)
        picks.append({"src": "actual", "strategy": strategy, "card": card, "t": _iso(t), "day": _day(t), "iid": iid,
                      "name": facts.name(iid) if str(facts.catalog.get(str(iid), {}).get("name") or "") else str(name),
                      "cat": facts.category(iid), "conf": str(conf or "n/a").lower(), "trap": v or "n/a", "codes": codes,
                      "buy_c": int(round(buy)), "sell_c": int(round(sell)), "qty": int(qty), "hold_h": hold_h,
                      "spd": round(spd, 1) if _num(spd) is not None else None})

    latest: dict = {}
    for _sha, t, d, a in versions:
        if isinstance(d, dict):
            latest = d
            cd = pure_flip.cooldown_info(d)
            for c in (d.get("overnight_candidates") or {}).get("candidates") or []:
                if not isinstance(c, dict) or c.get("fits_overnight_budget") is False:
                    continue
                sz = build_dashboard.pick_sizing(c) or {}
                add(t, "Overnight", c.get("item_id"), c.get("item_name"),
                    c.get("buy_max_copper") or (_num(c.get("buy_max_g")) or 0) * 10000,
                    c.get("relist_target_copper") or (_num(c.get("relist_target_g")) or 0) * 10000,
                    sz.get("qty") or c.get("suggested_qty"), c.get("confidence"), c.get("trap"), DEFAULT_HOLD_H,
                    c.get("sold_per_day"), cd, c)
            for x in d.get("deals") or []:
                if not isinstance(x, dict):
                    continue
                add(t, "deals", x.get("item_id"), x.get("name"), x.get("unit_buyout"),
                    x.get("resale_unit") or x.get("market_value"), x.get("quantity"), None, x.get("trap"),
                    DEFAULT_HOLD_H, x.get("sold_per_day"))
            for k, rec in (((d.get("quant") or {}).get("items")) or {}).items():
                tg = (rec or {}).get("targets") or {}
                tr = (rec or {}).get("trap") if isinstance((rec or {}).get("trap"), dict) else {}
                if not isinstance(rec, dict) or rec.get("strategy") != "Flips" or tg.get("buy_now") is not True \
                        or tr.get("v") == "block" or not str(k).isdigit():
                    continue
                qty = (rec.get("sizing") or {}).get("qty") if isinstance(rec.get("sizing"), dict) else None  # unsized: not a pick
                add(t, "Flips", int(k), rec.get("name"), tg.get("buy"), tg.get("sell"), qty,
                    {"high": "high", "medium": "medium"}.get(rec.get("conf_band"), "low"), tr or None, 72,
                    (rec.get("liq") or {}).get("sold_per_day"))
        if isinstance(a, dict):
            cd = pure_flip.cooldown_info(latest)
            gem = str(a.get("status") or "").lower() in ("live", "cached")
            try:
                vi = trap_filters.verdict_index(latest) if latest else None
            except Exception:  # noqa: BLE001  (an older snapshot layout)
                vi = None
            q = build_dashboard._quant(latest) if latest else {}
            cands = {}
            for c in (latest.get("overnight_candidates") or {}).get("candidates") or []:
                if isinstance(c, dict):
                    for key in (c.get("item_id") if isinstance(c.get("item_id"), int) else None, _norm(c.get("item_name"))):
                        if key:
                            cands.setdefault(key, c)
            for x in a.get("top_actions") or []:
                if not isinstance(x, dict) or not (x.get("item_name") or x.get("item")):
                    continue
                if str(x.get("category") or "").lower() not in pure_flip.FLIP_CATEGORIES:
                    skip("cooldown craft" if pure_flip.is_cooldown_play(x, cd) else "not a flip (craft / farm / shuffle)")
                    continue
                pd = build_dashboard.plan_card_data(x, q, vi, cands)
                sz = pd["sizing"] or {}
                qty = sz.get("qty") or pure_flip._qty_of(x, "batch_size", "expected_profit")
                strat = "Gemini" if gem and x.get("src") != "rule" else "plan"
                add(t, strat, x.get("item_id"), pd["name"], pd["buy_c"], pd["sell_c"], qty, x.get("confidence"), pd["trap"],
                    parse_hold_h(x.get("hold_time")), (x.get("ev") or {}).get("spd"), cd, x, card=True)
            for x in a.get("flip_candidates") or []:
                if not isinstance(x, dict):
                    continue
                buy, sell = pure_flip._g2c(x.get("buy_below")), pure_flip._g2c(x.get("target_sell"))
                tr = trap_filters.lookup(vi, x.get("item_id"), x.get("item")) if vi else None
                add(t, "Gemini" if gem else "Flips", x.get("item_id"), x.get("item"), buy, sell,
                    pure_flip._qty_of(x, "batch_size"), {"low": "high", "medium": "medium", "high": "low"}.get(str(x.get("risk") or "").lower()),
                    tr, parse_hold_h(x.get("hold_time")), None, cd, {"item": x.get("item"), "buy_below": x.get("buy_below")})
            for x in a.get("overnight_buy_before_bed") or []:
                if not isinstance(x, dict):
                    continue
                tr = trap_filters.lookup(vi, x.get("item_id"), x.get("item_name")) if vi else x.get("trap")
                add(t, "Gemini" if gem else "Overnight", x.get("item_id"), x.get("item_name"),
                    (_num(x.get("buy_max_g")) or 0) * 10000, (_num(x.get("relist_target_g")) or 0) * 10000,
                    (x.get("sizing") or {}).get("qty") or x.get("suggested_qty"), x.get("confidence"), tr or x.get("trap"),
                    DEFAULT_HOLD_H, x.get("sold_per_day"), cd, x)
    return picks, dict(sorted(excluded.items()))


# --------------------------------------------------------------------------- D. metrics


def dedupe(picks: list[dict], by_strategy: bool = True) -> list[dict]:
    """First occurrence of an item (per strategy, or across strategies) within its hold window; repeats dropped."""
    out, until = [], {}
    for p in sorted(picks, key=lambda p: (p["t"], STRAT_PRIORITY.get(p["strategy"], 9), p["iid"])):
        key = (p["strategy"], p["iid"]) if by_strategy else p["iid"]
        if key in until and p["t"] < until[key]:
            continue
        until[key] = _iso(datetime.fromisoformat(p["t"].replace("Z", "+00:00")) + timedelta(hours=p["hold_h"]))
        out.append(p)
    return out


def _g(c) -> float:
    return round(c / 10000.0, 2)


def stats(picks: list[dict]) -> dict:
    graded = [p for p in picks if p.get("status") == "graded"]
    resolved = graded + [p for p in picks if p.get("status") == "unfilled"]
    wins = sum(1 for p in graded if p["win"])
    touch = sum(1 for p in graded if p["touch"])
    nets = [p["net_c"] for p in graded]
    return {
        "picks": len(picks), "resolved": len(resolved), "pending": sum(1 for p in picks if p.get("status") == "pending"),
        "unobserved": sum(1 for p in picks if p.get("status") in ("unobserved", "invalid")),
        "filled": len(graded), "fill_rate_pct": round(len(graded) / len(resolved) * 100, 1) if resolved else None,
        "wins": wins, "win_rate_pct": round(wins / len(graded) * 100, 1) if graded else None,
        "win_wilson_lb_pct": round(hg.wilson_lower(wins, len(graded)) * 100, 1) if graded else None,
        "touch_wins": touch, "touch_rate_pct": round(touch / len(graded) * 100, 1) if graded else None,
        "touch_wilson_lb_pct": round(hg.wilson_lower(touch, len(graded)) * 100, 1) if graded else None,
        "median_net_g": _g(statistics.median(nets)) if nets else None, "mean_net_g": _g(statistics.mean(nets)) if nets else None,
        "total_net_g": _g(sum(nets)), "spent_g": _g(sum(p["filled"] * p["buy_c"] for p in graded)),
        "deposits_g": _g(sum(p.get("dep_c") or 0 for p in graded)), "sold_any": sum(1 for p in graded if p["sold"] > 0),
        "high_conf_grades": sum(1 for p in graded if p.get("conf_grade") == "high"),
    }


def band(v, bands) -> str:
    if _num(v) is None:
        return "unknown"
    return next(lbl for lo, hi, lbl in bands if lo <= v < hi)


def breakdown(picks: list[dict], key) -> list[dict]:
    groups: dict[str, list] = {}
    for p in picks:
        for k in (key(p) if isinstance(key(p), list) else [key(p)]):
            groups.setdefault(str(k), []).append(p)
    rows = [{"key": k, **stats(v)} for k, v in groups.items()]
    return sorted(rows, key=lambda r: (-r["filled"], r["key"]))


def pick_row(p: dict) -> dict:
    return {"t": p["t"][:16], "name": p["name"], "iid": p["iid"], "strategy": p["strategy"], "conf": p["conf"],
            "trap": p["trap"], "codes": p["codes"], "buy_g": _g(p["buy_c"]), "sell_g": _g(p["sell_c"]), "qty": p["qty"],
            "filled": p["filled"], "sold": p["sold"], "held_days": p["held_days"], "net_g": _g(p["net_c"]),
            "last_low_g": _g(p["last_low"]) if p.get("last_low") else None, "grade": p.get("conf_grade"), "touch": p["touch"]}


def bankroll(picks: list[dict]) -> dict:
    trades = [{"t_open": p["t"], "t_close": p["t_close"], "key": p["iid"], "cost_c": p["filled"] * p["buy_c"],
               "net_c": p["net_c"]} for p in picks if p.get("status") == "graded"]
    r = hg.simulate_bankroll(trades, BANKROLL_G * 10000)
    return {"bankroll_g": BANKROLL_G, "trades": len(trades), "taken": r["taken"], "skipped": r["skipped"],
            "total_net_g": _g(r["total_net_c"]), "final_g": _g(r["final_c"]), "max_drawdown_g": _g(r["max_drawdown_c"]),
            "max_locked_g": _g(r["max_locked_c"])}


def population(picks: list[dict], excluded: dict | None = None) -> dict:
    """All metrics of one population (raw + deduplicated); the breakdowns use the per-strategy deduplicated picks."""
    dd = dedupe(picks)
    dd_item = dedupe(picks, by_strategy=False)
    days = sorted({p["day"] for p in dd})
    cut = days[min(len(days) - 1, int(math.ceil(len(days) * EARLY_SHARE)) - 1)] if days else ""
    graded = [p for p in dd_item if p.get("status") == "graded"]
    warned = lambda p: "warned" if p["trap"] in ("warn", "block") else ("unwarned" if p["trap"] == "ok" else "no trap record")  # noqa: E731
    return {
        "raw": stats(picks),
        "dedup": stats(dd_item),
        "dedup_per_strategy": stats(dd),
        "by_strategy": breakdown(dd, lambda p: p["strategy"]),
        "by_confidence": breakdown(dd, lambda p: p["conf"]),
        "by_price_band": breakdown(dd, lambda p: band(p["buy_c"], PRICE_BANDS)),
        "by_category": breakdown(dd, lambda p: p["cat"]),
        "by_spd_band": breakdown(dd, lambda p: band(p["spd"], SPD_BANDS)),
        "by_trap_reason": breakdown(dd, lambda p: p["codes"] or ["none"]),
        "warned_vs_unwarned": breakdown(dd, warned),
        "by_grade_confidence": breakdown(dd, lambda p: p.get("conf_grade") or "n/a"),
        "time_split": {"early_last_day": cut, "early": stats([p for p in dd if p["day"] <= cut]),
                       "late": stats([p for p in dd if p["day"] > cut])},
        "bankroll_plan_cards": bankroll([p for p in dd if p.get("card")]),
        "top_winners": [pick_row(p) for p in sorted(graded, key=lambda p: (-p["net_c"], p["t"]))[:10]],
        "top_losers": [pick_row(p) for p in sorted(graded, key=lambda p: (p["net_c"], p["t"]))[:10]],
        "window": {"first": days[0] if days else None, "last": days[-1] if days else None, "days": len(days)},
        **({"excluded": excluded} if excluded is not None else {}),
    }


# --------------------------------------------------------------------------- run


def trends_factory(fah: dict):
    cache: dict[str, dict] = {}

    def at(day: str) -> dict:
        if day not in cache:
            start = fah.get("start") or fah_history.START
            cut = fah_history.day_num(day) - fah_history.day_num(start)
            items = {}
            for k, e in (fah.get("items") or {}).items():
                if not isinstance(e, dict) or not isinstance(e.get("d0"), int):
                    continue
                keep = cut - e["d0"] + 1
                if keep > 0:
                    items[k] = {**e, **{f: (e.get(f) or [])[:keep] for f in fah_history.FIELDS}}
            cache[day] = fah_trends.compute_trends({"start": start, "items": items})
        return cache[day]
    return at


def bnet_scans(bnet: dict, first_day: str) -> list[tuple[str, datetime, dict]]:
    """Every recorded Battle.net scan from first_day on: (UTC day, scan time, {iid: [min, median, None, qty, auctions]}).
    Per-run snapshots carry their time; a daily rollup (the day's latest run, time not stored) is used, as of the end of
    its day, only for days without a per-run snapshot."""
    out, run_days = [], set()
    for run in bnet_ah.get_runs(bnet):
        ts = bnet_ah._parse_iso(run.get("ts"))
        if ts and _day(ts) >= first_day:
            run_days.add(_day(ts))
            out.append((_day(ts), ts, {int(i): [mn, med, None, q, a] for i, (mn, med, q, a) in bnet_ah.decode_run(run).items()}))
    dates = bnet.get("dates") or []
    for di, day in enumerate(dates):
        if day < first_day or day in run_days:
            continue
        cur = {int(k): [r[1], r[2], None, r[3], r[4]] for k, rows in (bnet.get("items") or {}).items() if str(k).isdigit()
               for r in rows if isinstance(r, list) and len(r) >= 5 and r[0] == di and r[1] > 0}
        out.append((day, _dt(day) + timedelta(days=1), cur))
    return sorted(out, key=lambda x: x[1])


def make_ctx(fah: dict, bnet: dict, catalog: dict, sc: dict, latest: dict | None, versions: list = ()) -> dict:
    """Replay context: market observations, static item facts, the scorecard, cooldown recipe names (from the newest
    snapshot: names only) and the long-run trend stats truncated per day."""
    cooldowns = {k: {"product": v.get("product"), "reagents": [{"name": r.get("name")} for r in v.get("reagents") or [] if isinstance(r, dict)]}
                 for k, v in ((latest or {}).get("cooldown_margins") or {}).items() if isinstance(v, dict)}
    return {"market": Market(fah, bnet), "facts": Facts(catalog, [latest or {}] + [d for _s, _t, d, _a in versions if d]),
            "scorecard": sc, "cooldowns": cooldowns, "trends_at": trends_factory(fah)}


def run(fah: dict, bnet: dict, catalog: dict, sc: dict, latest: dict, versions: list, days: list[str] | None = None,
        scans: bool = True) -> dict:
    """Everything, from data passed in (tests pass synthetic inputs). versions = [(sha, t, latest | None, brief | None)]."""
    ctx = make_ctx(fah, bnet, catalog, sc, latest, versions)
    market, facts = ctx["market"], ctx["facts"]
    wf_days = days if days is not None else [d for d in market.fah_days[WARMUP_DAYS:] if d <= market.last_full_day]
    wf: list[dict] = []
    for day in wf_days:
        wf += walk_forward_day(ctx, day)
    wfb: list[dict] = []
    first = market.fah_days[min(WARMUP_DAYS, len(market.fah_days) - 1)] if market.fah_days else ""
    for day, ts, cur in (bnet_scans(bnet, first) if scans else []):
        wfb += walk_forward_day(ctx, day, now=ts, cur=cur, src="walk_forward_bnet")
    act, excluded = actual_picks(ctx, versions)
    vfrac = facts.vendor_fracs(market)
    variants = {}
    for name, kw in (("fah_snapshot_low", {"fah_low": "snapshot"}), ("no_deposits", {"deposits": False}),
                     ("fah_snapshot_low_no_deposits", {"fah_low": "snapshot", "deposits": False})):
        variants[name] = {k: [grade_pick(market, p, facts.vendor, vfrac, **kw) for p in ps]
                          for k, ps in (("walk_forward", wf), ("walk_forward_bnet", wfb), ("actual", act))}
    for p in wf + wfb + act:
        g = grade_pick(market, p, facts.vendor, vfrac)
        p.clear()
        p.update(g)
    return {"walk_forward": wf, "walk_forward_bnet": wfb, "actual": act, "excluded": excluded, "market": market,
            "variants": variants, "vendor_frac": vfrac}


def report(res: dict) -> dict:
    m: Market = res["market"]
    return {
        "version": VERSION,
        "data": {"fah_first_day": m.fah_days[0] if m.fah_days else None, "fah_last_day": m.fah_days[-1] if m.fah_days else None,
                 "last_full_day": m.last_full_day, "fah_items": len(m.fah), "bnet_items": len(m.bnet)},
        "rules": {
            "fill": "a listing at or under the buy price on the decision day (Battle.net scans, else the Forever AH daily lowest); "
                    "quantity = units plausibly listed at or under it (CDF through lowest = one listing, p10 = 10%, median = 50%)",
            "sell": f"window days (after the fill day, within the hold, default {DEFAULT_HOLD_H}h, floor {MIN_HOLD_H}h) whose LOWEST "
                    f"price held at or above the relist on every scan; >= {hg.MIN_HELD_OBS} such scans/days required; "
                    "sold = min(filled, units-decline sold/day x held days)",
            "net": "sold x (relist x 0.95 - buy - deposits) + unsold x (min(end lowest, relist) x 0.95 - buy - deposits)",
            "deposit": f"dep24 = vendor x {hg.DEPOSIT_RATE_PER_HOUR:g}/h x {hg.LISTING_HOURS}h (vendor unknown: the category's p75 "
                       "vendor / median ratio x buy, see vendor_proxy_frac); "
                       "sold units pay one dep24 per window day before the last sale day, unsold units one per window day",
            "win": "net > 0; old grade = any window scan lowest or median touched the relist",
            "grade_confidence": "high = fill day and every window day on Battle.net scans, else low (Forever AH daily)",
        },
        "approx": [
            "walk-forward universe = Forever AH history items (~540), not the full Battle.net AH",
            "live aggregate synthesized from the Forever AH day: min = (lowest + p10) / 2, synthetic book min/p10/median",
            f"sold/day input = {SPD_PER_LISTED_UNIT} x 14d median listed quantity; market value = 7d mean p10",
            "cycle metrics from daily points (no historical hourly data); no deals / crafting / Gemini in the replay",
            "the decision is taken at the end of UTC day D on that day's data; Forever AH lowest is an all-day minimum",
        ],
        "vendor_proxy_frac": res["vendor_frac"],
        "walk_forward": population(res["walk_forward"]),
        "walk_forward_bnet": population(res["walk_forward_bnet"]),
        "actual": population(res["actual"], res["excluded"]),
        "sensitivity": {v: {k: {"dedup": stats(dedupe(ps, by_strategy=False)),
                                "by_strategy": breakdown(dedupe(ps), lambda p: p["strategy"])}
                            for k, ps in pops.items()} for v, pops in res["variants"].items()},
    }


def summary_text(rep: dict) -> str:
    lines = []

    def g(v):
        return "—" if v is None else f"{v:+,.2f}g"

    def head(lbl, s):
        return (f"  {lbl:<26} picks {s['picks']:>4} · resolved {s['resolved']:>4} · fill {s['fill_rate_pct'] or 0:>5.1f}% · "
                f"honest win {s['win_rate_pct'] if s['win_rate_pct'] is not None else '—':>5}% (LB {s['win_wilson_lb_pct'] if s['win_wilson_lb_pct'] is not None else '—'}%) · "
                f"old touch {s['touch_rate_pct'] if s['touch_rate_pct'] is not None else '—'}% · net/pick med {g(s['median_net_g'])} mean {g(s['mean_net_g'])} · "
                f"total {g(s['total_net_g'])} (deposits {s['deposits_g']}g) · any sold {s['sold_any']}")

    for key, title in (("walk_forward", "WALK-FORWARD (current logic replayed on each Forever AH day)"),
                       ("walk_forward_bnet", "WALK-FORWARD ON BATTLE.NET SCANS (real snapshot rows as the live input)"),
                       ("actual", "ACTUAL PICKS (git history)")):
        p = rep[key]
        lines.append(f"{title}  {p['window']['first']} → {p['window']['last']} ({p['window']['days']} days)")
        lines.append(head("raw", p["raw"]))
        lines.append(head("dedup (by item)", p["dedup"]))
        for grp in ("by_strategy", "by_confidence", "by_price_band", "by_spd_band", "warned_vs_unwarned", "by_grade_confidence"):
            for r in p[grp]:
                lines.append(head(f"{grp.removeprefix('by_')}={r['key']}", r))
        for r in p["by_trap_reason"]:
            lines.append(head(f"trap={r['key']}", r))
        for r in p["by_category"]:
            lines.append(head(f"category={r['key']}", r))
        ts = p["time_split"]
        lines.append(head(f"early (<= {ts['early_last_day']})", ts["early"]))
        lines.append(head("late", ts["late"]))
        b = p["bankroll_plan_cards"]
        lines.append(f"  plan cards at {b['bankroll_g']}g: {b['taken']}/{b['trades']} taken · total {g(b['total_net_g'])} · "
                     f"final {b['final_g']}g · max drawdown {b['max_drawdown_g']}g · max locked {b['max_locked_g']}g")
        for k in ("top_winners", "top_losers"):
            lines.append(f"  {k}:")
            for r in p[k]:
                lines.append(f"    {r['t']} {r['strategy']:<9} {r['name'][:34]:<34} buy {r['buy_g']}g → {r['sell_g']}g "
                             f"filled {r['filled']}/{r['qty']} sold {r['sold']} net {g(r['net_g'])} ({r['grade']})")
        if p.get("excluded"):
            lines.append(f"  excluded: {p['excluded']}")
    lines.append(f"VENDOR PROXY (unknown vendor price / buy): {rep['vendor_proxy_frac']}")
    lines.append("SENSITIVITY (dedup by item; the primary grade above follows the spec)")
    for v, pops in rep["sensitivity"].items():
        for k, x in pops.items():
            lines.append(head(f"{v}/{k}", x["dedup"]))
    return "\n".join(lines)


def load_versions() -> list[tuple[str, datetime, dict | None, dict | None]]:
    """Every recorded snapshot / brief, oldest first: (sha, commit time, latest or None, brief or None)."""
    events: dict[str, list] = {}
    for path, slot in (("data/latest.json", 2), ("data/gemini_analysis.json", 3)):
        for sha, t in git_versions(path):
            e = events.setdefault(sha, [sha, t, None, None])
            e[slot] = git_json(sha, path)
    return [tuple(e) for e in sorted(events.values(), key=lambda e: (e[1], e[0]))]


def main(argv: list[str]) -> int:
    fah = fah_history.load(DATA_DIR / fah_history.HISTORY_NAME)
    if not fah:
        log("data/fah_history.json.gz missing: nothing to replay")
        return 1
    bnet = bnet_ah.load_full_ah_history()
    catalog = bnet_ah.load_item_catalog()
    sc = json.loads((DATA_DIR / "scorecard.json").read_text(encoding="utf-8")) if (DATA_DIR / "scorecard.json").exists() else {}
    latest = json.loads((DATA_DIR / "latest.json").read_text(encoding="utf-8"))
    versions = load_versions()
    log(f"{len(versions)} recorded snapshots / briefs")
    res = run(fah, bnet, catalog, sc, latest, versions)
    rep = report(res)
    OUT_PATH.write_text(json.dumps(rep, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    log(f"wrote {OUT_PATH.relative_to(ROOT)} ({OUT_PATH.stat().st_size // 1024} KB)")
    if "--quiet" not in argv:
        print(summary_text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
