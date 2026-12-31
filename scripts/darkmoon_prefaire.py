#!/usr/bin/env python3
"""Darkmoon pre-faire card rule: the one pattern behind the user's real flip profit, tested on market data only.

Where it comes from: the user's own AuctionTrends ledger (read in the browser on the My profits tab; nothing personal is
stored here) showed that almost all realized flip profit came from Darkmoon cards bought cheap during the December faire
before deck turn-ins went live and resold once they did. Everything else he flipped lost money on balance.

RULE (decidable before the buy from the calendar and the market alone):
  buy one of each Darkmoon card at that day's snapshot low (honest_grade.snap_min) BUY_OFFSET days before the faire
  opens; list from the day after turn-ins go live to the faire's end. From the second faire on, only buy a card whose price
  would still clear a profit at the previous faire's median turn-in-day low (after the cut and a deposit).
GRADE (conservative): sold at the WORST turn-in day's snapshot low minus 1c, 5% AH cut, one lost 24h deposit per card
(vendor price when known). A "median day" variant is shown beside it. Fair net per card -> honest_grade.class_stats
and the same proven test as the setup gate (honest_grade.is_proven: n >= 8, mean > 0 also without the best pick,
Bonferroni-corrected Wilson LB above the breakeven win rate).
SPLIT: the December faire is the only one in the data (Forever AH history starts Nov 13, after the November faire), so
it is TRAIN (the buy day was picked on it). The January 4-10 faire is the out-of-sample VALIDATE. The rule counts as
proven only when both pass; until then the page shows it as unproven and nothing reaches Tonight's plan.

Data: data/darkmoon_prefaire_cache.json.gz (Forever AH daily history of the card ids in data/darkmoon_baseline.json,
same format as fah_history). Refresh after a faire: python3 scripts/darkmoon_prefaire.py --fetch
Run: python3 scripts/darkmoon_prefaire.py   -> data/darkmoon_prefaire.json (Stats tab card via render_card)
"""

from __future__ import annotations

import argparse
import html
import json
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fah_history  # noqa: E402
import honest_grade as hg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
BASELINE_PATH = DATA / "darkmoon_baseline.json"
CACHE_PATH = DATA / "darkmoon_prefaire_cache.json.gz"
OUT_PATH = DATA / "darkmoon_prefaire.json"

# turn-ins: the day deck turn-ins went live (Dec: from the baseline); the next faire assumes the same 2 days after opening
FAIRES = [
    {"label": "December faire", "start": "2026-12-07", "end": "2026-12-13", "turnins": "2026-12-09", "role": "train"},
    {"label": "January faire", "start": "2027-01-04", "end": "2027-01-10", "turnins": "2027-01-06", "role": "validate"},
]
BUY_OFFSET = 2  # days before the faire opens (picked on the December faire = TRAIN)
SELL_LAG = 1  # list from the day after turn-ins go live (picked on the December faire)
TIMING_OFFSETS = (7, 4, 2, 0, -2)  # the timing curve shown beside the rule (negative = after opening)


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _shift(s: str, days: int) -> str:
    return (_d(s) + timedelta(days=days)).isoformat()


def cards(baseline: dict) -> list[dict]:
    return [x for x in (baseline.get("items") or []) if x.get("kind") == "card" and isinstance(x.get("item_id"), int)]


def card_series(h: dict, iid: int) -> dict[str, list]:
    return {d: r for d, r in fah_history.series(h, str(iid)) if r and r[0]}


def sell_days(faire: dict) -> list[str]:
    """The listing window: the day AFTER turn-ins went live through the faire's last day (in December card prices only
    jumped the day after turn-ins opened; this window was picked on the December faire = TRAIN)."""
    first = _shift(faire["turnins"], SELL_LAG)
    return [_shift(first, i) for i in range((_d(faire["end"]) - _d(first)).days + 1)]


def turnin_lows(s: dict, faire: dict) -> list[int]:
    days = sell_days(faire)
    return [hg.snap_min(s[d]) for d in days if d in s]


def faire_complete(h_days: set, faire: dict) -> bool:
    return faire["end"] in h_days


def grade_faire(h: dict, cl: list[dict], faire: dict, offset: int, prev: dict | None = None, mode: str = "worst") -> dict:
    """Fair net (copper) per card for one faire and one buy day; skipped = cards the previous-faire price check rejected."""
    buy_day = _shift(faire["start"], -offset)
    nets, skipped, missing = [], 0, 0
    for c in cl:
        s = card_series(h, c["item_id"])
        if buy_day not in s:
            missing += 1
            continue
        buy = hg.snap_min(s[buy_day])
        dep = hg.deposit_24h(buy, c.get("vendor_c"))
        if prev is not None:
            pl = turnin_lows(s, prev)
            if not pl or statistics.median(pl) * hg.AH_KEEP - buy - dep <= 0:
                skipped += 1
                continue
        lows = turnin_lows(s, faire)
        if not lows:
            missing += 1
            continue
        sell = (min(lows) if mode == "worst" else statistics.median(lows)) - 1
        nets.append(int(round(sell * hg.AH_KEEP - buy - dep)))
    st = hg.class_stats(nets)
    return {"buy_day": buy_day, "n": len(nets), "skipped": skipped, "missing": missing, "nets": nets, "stats": st,
            "proven": hg.is_proven(st)}


def analyze(h: dict, baseline: dict, today: str | None = None) -> dict:
    cl = cards(baseline)
    all_days = {d for c in cl for d in card_series(h, c["item_id"])}
    data_through = max(all_days) if all_days else None
    out = {"version": 1, "rule": f"buy one of each Darkmoon card {BUY_OFFSET} days before the faire opens; list from the day after deck turn-ins go live until the faire ends",
           "buy_offset": BUY_OFFSET, "cards": len(cl), "data_through": data_through, "faires": [], "timing": []}
    prev = None
    for f in FAIRES:
        row = {"label": f["label"], "role": f["role"], "start": f["start"], "end": f["end"], "turnins": f["turnins"]}
        if not faire_complete(all_days, f):
            row["status"] = "pending"
        else:
            w = grade_faire(h, cl, f, BUY_OFFSET, prev, "worst")
            m = grade_faire(h, cl, f, BUY_OFFSET, prev, "median")
            row.update(status="graded", buy_day=w["buy_day"], worst={k: w[k] for k in ("n", "skipped", "missing", "stats", "proven")},
                       median={k: m[k] for k in ("n", "stats", "proven")})
        out["faires"].append(row)
        prev = f
    tr = FAIRES[0]
    if faire_complete(all_days, tr):
        for off in TIMING_OFFSETS:
            w = grade_faire(h, cl, tr, off, None, "worst")
            m = grade_faire(h, cl, tr, off, None, "median")
            out["timing"].append({"offset": off, "buy_day": w["buy_day"], "worst": w["stats"], "median": m["stats"]})
    t = next((r for r in out["faires"] if r["role"] == "train"), {})
    v = next((r for r in out["faires"] if r["role"] == "validate"), {})
    train_ok = bool(t.get("status") == "graded" and t["worst"]["proven"])
    val_ok = bool(v.get("status") == "graded" and v["worst"]["proven"])
    out["gate"] = {"train_proven": train_ok, "validate_status": v.get("status"), "validate_proven": val_ok, "proven": train_ok and val_ok}
    if out["gate"]["proven"]:
        verdict = "proven on two faires: worth doing for the next one"
    elif v.get("status") == "pending":
        verdict = ("held in December, not proven yet: one faire only. The January 4-10 faire is the out-of-sample check"
                   if train_ok else "did not hold even in December")
    else:
        verdict = "failed the out-of-sample check on the January faire" if train_ok else "did not hold"
    out["verdict"] = verdict
    return out


def g(c) -> str:
    if c is None:
        return "—"
    v = c / 1e4 if abs(c) >= 100 or c == 0 else c / 1e4
    return f"{v:+.2f}g"


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def _st_text(st: dict | None) -> str:
    if not st or not st.get("n"):
        return "—"
    return f'{st["wins"]}/{st["n"]} won, avg {st["mean_g"]:+.2f}g'


def render_card(res: dict | None) -> str:
    """Stats tab card. '' when missing."""
    if not isinstance(res, dict) or not isinstance(res.get("faires"), list):
        return ""
    rows = ""
    for f in res["faires"]:
        if f.get("status") == "graded":
            w, m = f["worst"], f["median"]
            res_txt = f'{_esc(_st_text(w["stats"]))} <span class="muted">(median day: {_esc(_st_text(m["stats"]))})</span>'
            gate = "passes" if w["proven"] else "fails"
        else:
            res_txt, gate = '<span class="muted">pending: graded after the faire ends</span>', "—"
        role = "picked on" if f["role"] == "train" else "check"
        rows += (f'<tr><td>{_esc(f["label"])} <span class="muted small">({role})</span></td><td>{_esc(f["start"][5:])}→{_esc(f["end"][5:])}</td>'
                 f'<td>{res_txt}</td><td>{gate}</td></tr>')
    tim = " · ".join(f'{"D-" + str(t["offset"]) if t["offset"] > 0 else ("opening day" if t["offset"] == 0 else "D+" + str(-t["offset"]))}: '
                     f'{t["worst"]["mean_g"]:+.2f}g' for t in res.get("timing") or [] if t["worst"].get("n"))
    gate = res.get("gate") or {}
    badge = '<span class="prof-tag">proven</span>' if gate.get("proven") else '<span class="muted">not proven</span>'
    return (f'<div class="card" id="dmf-prefaire"><h3 class="card-h">Darkmoon cards before the faire {badge}</h3>'
            f'<p class="small"><b>Rule:</b> {_esc(res["rule"])}. <b>Verdict:</b> {_esc(res.get("verdict") or "")}.</p>'
            f'<div class="tbl-wrap"><table class="data"><thead><tr><th>Faire</th><th>Dates</th><th>One of each card, worst sell day</th><th>Gate</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            + (f'<p class="small">Buy-day timing, December (avg per card, worst sell day): {_esc(tim)}.</p>' if tim else "")
            + f'<p class="muted small">Why this card exists: in your own ledger almost all flip profit came from Darkmoon cards bought before deck '
            f'turn-ins went live. Graded on market data only: bought at the buy day\'s snapshot low, sold at the worst listing day\'s low minus 1c (listing days: the day after turn-ins open to the faire\'s end), '
            f'5% cut and one lost 24h deposit per card; from the second faire on, only cards still under the previous faire\'s turn-in prices. '
            f'Same proven test as the setup gate. One faire is one event, so it stays off Tonight\'s plan until the January faire confirms it. '
            f'Data through {_esc(res.get("data_through") or "—")}.</p></div>')


def fetch(h: dict, ids: list[int]) -> int:
    import backfill_fah_history as bf  # noqa: PLC0415
    n = 0
    for iid in ids:
        pts = bf.fetch_one(iid, datetime.now(timezone.utc))
        if pts is not None:
            fah_history.merge_fetch(h, iid, pts, datetime.now(timezone.utc), full=True)
            n += 1
    return n


def auto_update(now: datetime | None = None, out_path: Path = OUT_PATH, cache_path: Path = CACHE_PATH) -> str:
    """Workflow hook (scripts/fetch_ah_data.py): once a pending faire has ended, refetch the card histories (~31 requests,
    at most once per UTC day) and re-grade, so the out-of-sample check lands on its own. Returns what it did."""
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()
    try:
        res = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "no result file"
    due = [f for f in res.get("faires") or [] if f.get("status") == "pending" and today > _shift(f["end"], 1)]
    if not due:
        return "nothing due"
    h = fah_history.load(cache_path) or fah_history.empty()
    if str(h.get("updated") or "")[:10] >= today:
        return "already fetched today"
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    got = fetch(h, [c["item_id"] for c in cards(baseline)])
    h["updated"] = fah_history.iso(now)
    fah_history.save(cache_path, h)
    res = analyze(h, baseline)
    out_path.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    return f"fetched {got}, {res['verdict']}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fetch", action="store_true", help="refresh the card history cache from Forever AH first")
    args = ap.parse_args(argv)
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    h = fah_history.load(CACHE_PATH) or fah_history.empty()
    if args.fetch:
        got = fetch(h, [c["item_id"] for c in cards(baseline)])
        h["updated"] = fah_history.iso(datetime.now(timezone.utc))
        fah_history.save(CACHE_PATH, h)
        print(f"fetched {got} card histories")
    res = analyze(h, baseline)
    OUT_PATH.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    t = next(r for r in res["faires"] if r["role"] == "train")
    print(res["verdict"], json.dumps(t.get("worst", {}).get("stats")), json.dumps(res["gate"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
