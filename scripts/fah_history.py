#!/usr/bin/env python3
"""Forever AH full daily price history store (data/fah_history.json.gz). Pure Python 3.12 stdlib, no network.

The file holds every tracked item's Forever AH daily points since WoW: Forever launched (Forever AH data starts
2026-11-13), columnar and in copper:

    {"v": 1, "start": "2026-11-13", "updated": "<iso>",
     "items": {"<id>": {"d0": <day offset of the first array slot from "start">,
                        "lo": [...], "med": [...], "p10": [...], "q": [...], "n": [...],
                        "at": "<last history fetch, iso>", "full": 1}}}

lo = daily min unit buyout, med = median unit, p10 = 10th percentile unit, q = quantity, n = listings (the
fields of /houses/3/items/{id}/history?resolution=day); one slot per UTC day from d0, null = no point that
day. "full" marks a completed full-range (365-day) fetch; "at" is the last history request (rotation key).

Who writes it:
  * scripts/backfill_fah_history.py -- one-off full fetch of every tracked item (resume: skips "full" items).
  * scripts/fetch_ah_data.py -- each run, once the file exists: a few history requests (plan_topup, oldest
    fetch first, picks/overnight/watchlist/trap audit first, never-backfilled items first) plus free merges of
    this run's Forever AH market rows (today's point) and the completed days in data/fah_daily_cache.json.

Merge rules: a history response replaces the stored points of the dates it covers (it is the freshest view);
a live market row only replaces *today's* (UTC) point; cache points replace stored days only when the cache was
fetched after the item's last history request. Stored days are never dropped; items that leave the tracked
universe keep their history (no more top-ups). Writes are atomic (temp file + os.replace) and deterministic
(gzip mtime 0, sorted keys), so an unchanged history leaves the file byte-identical.
"""

from __future__ import annotations

import gzip
import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

VERSION = 1
HISTORY_NAME = "fah_history.json.gz"
START = "2026-11-13"  # first day of Forever AH data (WoW: Forever launch)
FIELDS = ("lo", "med", "p10", "q", "n")
API_FIELDS = {"lo": "min_unit", "med": "median_unit", "p10": "p10_unit", "q": "quantity", "n": "listings"}

BACKFILL_DAYS = 365  # one request returns the whole range (47 points on 2026-12-29 for Thorium Bar)
TOPUP_MAX_REQUESTS = 4  # per workflow run (was 6): ~8-9 s each, overlapped with the Forever AH batch; the backfill is complete, free merges keep today fresh
TOPUP_HEAD_START_MAX = 1  # of those, started on the idle 4th main worker during the Battle.net scan
TOPUP_DEADLINE_S = 62.0  # start-by deadline after the batch anchor (the batch's tiers end at 78-80 s)
TOPUP_MIN_RANGE_DAYS = 3  # a refresh asks for at least the last 3 days (the newest completed day + today)


# --------------------------------------------------------------------------- dates


def day_num(d: str) -> int:
    return date.fromisoformat(d[:10]).toordinal()


def day_str(n: int) -> str:
    return date.fromordinal(n).isoformat()


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _int(v) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return None
    return int(round(v))


# --------------------------------------------------------------------------- file I/O


def empty() -> dict:
    return {"v": VERSION, "start": START, "items": {}}


def _valid_entry(e) -> bool:
    if not isinstance(e, dict):
        return False
    if e.get("d0") is None:
        return all(not e.get(f) for f in FIELDS)
    if not isinstance(e.get("d0"), int):
        return False
    lens = {len(e.get(f) or []) for f in FIELDS}
    return len(lens) == 1 and all(isinstance(e.get(f, []), list) for f in FIELDS)


def normalize(h) -> dict:
    """A well-formed history dict (bad entries dropped, missing keys filled)."""
    if not isinstance(h, dict) or h.get("v") != VERSION:
        return empty()
    start = h.get("start") if isinstance(h.get("start"), str) else START
    try:
        day_num(start)
    except ValueError:
        return empty()
    items = {str(k): e for k, e in (h.get("items") or {}).items() if str(k).isdigit() and _valid_entry(e)}
    out = {"v": VERSION, "start": start, "items": items}
    if isinstance(h.get("updated"), str):
        out["updated"] = h["updated"]
    return out


def load(path: Path) -> dict | None:
    """The stored history, or None when the file does not exist (a corrupt file loads as an empty history)."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        return normalize(json.loads(gzip.decompress(path.read_bytes()).decode("utf-8")))
    except (OSError, ValueError, EOFError):
        return empty()


def dumps(h: dict) -> bytes:
    body = json.dumps(normalize(h), separators=(",", ":"), sort_keys=True).encode("utf-8")
    return gzip.compress(body, compresslevel=9, mtime=0)


def save(path: Path, h: dict) -> int:
    """Atomic write (temp file in the same directory + os.replace). Returns the compressed size in bytes."""
    path = Path(path)
    data = dumps(h)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".fah_history.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; the file is served by GitHub Pages / local servers
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(data)


# --------------------------------------------------------------------------- per-item points


def entry_points(entry: dict | None, start: str) -> dict[str, list]:
    """{date: [lo, med, p10, q, n]} of one entry (days without a point are left out)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("d0"), int):
        return {}
    base = day_num(start) + entry["d0"]
    cols = [entry.get(f) or [] for f in FIELDS]
    out = {}
    for i in range(len(cols[0])):
        row = [c[i] if i < len(c) else None for c in cols]
        if any(v is not None for v in row):
            out[day_str(base + i)] = row
    return out


def _set_points(h: dict, iid: str, pts: dict[str, list]) -> None:
    entry = h["items"].setdefault(iid, {})
    if not pts:
        entry["d0"] = None
        for f in FIELDS:
            entry[f] = []
        return
    nums = sorted(day_num(d) for d in pts)
    s0 = day_num(h["start"])
    if nums[0] < s0:  # a point before "start": rebase every entry on the earlier day
        shift = s0 - nums[0]
        h["start"] = day_str(nums[0])
        for k, e in h["items"].items():
            if k != iid and isinstance(e.get("d0"), int):
                e["d0"] += shift
        s0 = nums[0]
    first, last = nums[0], nums[-1]
    cols = {f: [None] * (last - first + 1) for f in FIELDS}
    for d, row in pts.items():
        i = day_num(d) - first
        for j, f in enumerate(FIELDS):
            cols[f][i] = row[j]
    entry["d0"] = first - s0
    entry.update(cols)


def point_from_api(p: dict) -> list | None:
    """[lo, med, p10, q, n] from a Forever AH daily point / market row (copper ints), None without a price."""
    if not isinstance(p, dict):
        return None
    row = [_int(p.get(API_FIELDS[f])) for f in FIELDS]
    row = [v if v is None or v >= 0 else None for v in row]
    if not any(v for v in row[:3]):
        return None
    return row


def merge_fetch(h: dict, iid, raw_points, fetched_at: datetime, full: bool = False) -> int:
    """A successful history response: its points replace the stored ones for the same dates (older stored days
    stay); "at" = fetch time; "full" once a full-range fetch succeeded (an empty response is a valid answer:
    the item has no Forever AH data, so it is not re-queued for backfill). Returns the number of points merged."""
    iid = str(iid)
    pts = entry_points(h["items"].get(iid), h["start"])
    n = 0
    for p in raw_points or []:
        d = p.get("ts") if isinstance(p, dict) else None
        row = point_from_api(p)
        if not isinstance(d, str) or row is None:
            continue
        try:
            day_num(d)
        except ValueError:
            continue
        pts[d[:10]] = row
        n += 1
    _set_points(h, iid, pts)
    entry = h["items"][iid]
    entry["at"] = iso(fetched_at)
    if full:
        entry["full"] = 1
    return n


def merge_live_rows(h: dict, rows, now: datetime, ids=None) -> int:
    """This run's Forever AH market rows (same fields as daily points) become today's (UTC) point -- only for
    today: a row never overwrites a completed day. `ids` restricts the merge to the tracked universe."""
    today = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    want = {str(i) for i in ids} if ids is not None else None
    n = 0
    for r in rows or []:
        if not isinstance(r, dict) or not isinstance(r.get("item_id"), int):
            continue
        iid = str(r["item_id"])
        ts = parse_iso(r.get("ts"))
        row = point_from_api(r)
        if row is None or ts is None or ts.strftime("%Y-%m-%d") != today or (want is not None and iid not in want):
            continue
        pts = entry_points(h["items"].get(iid), h["start"])
        if pts.get(today) == row:
            continue
        pts[today] = row
        _set_points(h, iid, pts)
        n += 1
    return n


def merge_daily_cache(h: dict, cache: dict | None, ids=None) -> int:
    """Completed days from data/fah_daily_cache.json ({"items": {id: {"fetched_at", "points"}}}): days before the
    cache's fetch day replace stored ones when the cache is newer than the item's last history request."""
    items = (cache or {}).get("items") if isinstance(cache, dict) else None
    want = {str(i) for i in ids} if ids is not None else None
    n = 0
    for iid, ent in (items or {}).items():
        iid = str(iid)
        if not iid.isdigit() or not isinstance(ent, dict) or (want is not None and iid not in want):
            continue
        fetched = parse_iso(ent.get("fetched_at"))
        if fetched is None:
            continue
        cur = h["items"].get(iid) or {}
        at = parse_iso(cur.get("at"))
        if at is not None and at >= fetched:
            continue
        fday = fetched.strftime("%Y-%m-%d")
        pts = entry_points(cur, h["start"])
        changed = 0
        for p in ent.get("points") or []:
            d = p.get("ts") if isinstance(p, dict) else None
            row = point_from_api(p)
            if not isinstance(d, str) or row is None or d[:10] >= fday:
                continue
            if pts.get(d[:10]) != row:
                pts[d[:10]] = row
                changed += 1
        if changed:
            _set_points(h, iid, pts)
            n += changed
    return n


# --------------------------------------------------------------------------- universe & top-up plan


def _id(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def universe(latest: dict | None, analysis: dict | None = None, drawer: dict | None = None) -> tuple[list[int], list[int]]:
    """(priority ids, other ids) the dashboard tracks. Priority = headline picks (Gemini top actions, flip
    candidates, overnight picks), the deterministic overnight candidates, the tracked watchlist and the Trap
    Shield audit; others = every item the drawer charts (data/drawer_history.json) and the quant records."""
    latest = latest if isinstance(latest, dict) else {}
    pri: dict[int, None] = {}
    oth: dict[int, None] = {}
    names: dict[str, int] = {}
    for rec_id, rec in ((latest.get("quant") or {}).get("items") or {}).items():
        if isinstance(rec, dict) and _id(rec_id) and rec.get("name"):
            names.setdefault(str(rec["name"]).strip().lower(), int(rec_id))
    for t in (latest.get("tracked_items") or []) + (latest.get("expanded_market") or []):
        if isinstance(t, dict) and _id(t.get("item_id")) and t.get("name"):
            names.setdefault(str(t["name"]).strip().lower(), t["item_id"])

    def add(store, v, name=None) -> None:
        i = _id(v)
        if i is None and isinstance(name, str):
            i = names.get(name.strip().lower())
        if i is not None:
            store[i] = None

    for t in latest.get("tracked_items") or []:
        add(pri, (t or {}).get("item_id"))
    oc = latest.get("overnight_candidates") or {}
    for c in oc.get("candidates") or []:
        add(pri, (c or {}).get("item_id"), (c or {}).get("item_name"))
    for b in (latest.get("trap_shield") or {}).get("blocked") or []:
        add(pri, (b or {}).get("item_id"), (b or {}).get("name"))
    a = analysis if isinstance(analysis, dict) else {}
    for sec, nk in (("top_actions", "item_name"), ("flip_candidates", "item"), ("overnight_buy_before_bed", "item_name")):
        for x in a.get(sec) or []:
            if isinstance(x, dict):
                add(pri, x.get("item_id"), x.get(nk))
    d = drawer if isinstance(drawer, dict) else {}
    for k in list((d.get("items") or {})) + list((d.get("fd") or {})):
        add(oth, k)
    for k in (latest.get("quant") or {}).get("items") or {}:
        add(oth, k)
    return list(pri), [i for i in oth if i not in pri]


def topup_from(entry: dict | None, now: datetime) -> datetime:
    """Start of the request range: the full BACKFILL_DAYS for a never-backfilled item, else the day before the
    last history request (its newest day was still partial), at least TOPUP_MIN_RANGE_DAYS back."""
    now = now.astimezone(timezone.utc)
    if not isinstance(entry, dict) or not entry.get("full"):
        return now - timedelta(days=BACKFILL_DAYS)
    at = parse_iso(entry.get("at")) or (now - timedelta(days=BACKFILL_DAYS))
    start = datetime(at.year, at.month, at.day, tzinfo=timezone.utc) - timedelta(days=1)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return max(min(start, day0 - timedelta(days=TOPUP_MIN_RANGE_DAYS)), now - timedelta(days=BACKFILL_DAYS))


def plan_topup(h: dict, priority, others, now: datetime, cap: int = TOPUP_MAX_REQUESTS) -> list[tuple[int, datetime, bool]]:
    """At most `cap` history requests for this run as (item id, from datetime, full range?), in order:
    never-backfilled priority items, priority items not fetched since today's 00:00 UTC (oldest fetch first),
    then the same two groups for the other tracked items. Items fetched today are not due."""
    now = now.astimezone(timezone.utc)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    items = h.get("items") or {}
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    out: list[tuple[int, datetime, bool]] = []
    seen: set[int] = set()
    for group in (list(priority or []), list(others or [])):
        missing, stale = [], []
        for iid in group:
            if iid in seen:
                continue
            seen.add(iid)
            e = items.get(str(iid))
            at = parse_iso((e or {}).get("at"))
            if not e or not e.get("full"):
                missing.append((at or epoch, iid))
            elif at is None or at < day0:
                stale.append((at or epoch, iid))
        for _at, iid in sorted(missing) + sorted(stale):
            if len(out) >= max(0, cap):
                return out
            e = items.get(str(iid))
            out.append((iid, topup_from(e, now), not (e or {}).get("full")))
    return out


def fetch_params(from_dt: datetime, now: datetime) -> dict:
    return {"resolution": "day", "from": iso(from_dt), "to": iso(now)}


# --------------------------------------------------------------------------- readers


def series(h: dict | None, iid) -> list[tuple[str, list]]:
    """[(date, [lo, med, p10, q, n]), ...] oldest first."""
    if not isinstance(h, dict):
        return []
    pts = entry_points((h.get("items") or {}).get(str(iid)), h.get("start") or START)
    return sorted(pts.items())


def summary(h: dict | None) -> dict:
    if not isinstance(h, dict):
        return {"items": 0}
    items = h.get("items") or {}
    days = [len(entry_points(e, h["start"])) for e in items.values()]
    return {"items": len(items), "full": sum(1 for e in items.values() if e.get("full")),
            "points": sum(days), "max_days": max(days) if days else 0}
