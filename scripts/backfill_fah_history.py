#!/usr/bin/env python3
"""One-off backfill of the full Forever AH daily price history into data/fah_history.json.gz.

Fetches GET /houses/3/items/{id}/history?resolution=day&from=<365 days ago>&to=<now> once for every item the
dashboard tracks (the drawer's items in data/drawer_history.json, the quant records, the overnight candidates,
the Gemini picks, the tracked watchlist and the Trap Shield audit; priority items first) and merges the points
into the history file (scripts/fah_history.py). Safe to stop and re-run at any time:

  * resume: items that already have a completed full-range fetch ("full") are skipped (use --force to refetch);
  * the file is saved atomically every --save-every items and at the end (Ctrl-C keeps what was fetched);
  * polite: the same shared request gate as scripts/fetch_ah_data.py (>= 0.5 s between request starts, one
    retry with backoff, Retry-After honoured, a shared pause on 429/5xx), sequential by default, at most 3
    workers; a request takes ~8-9 s, so ~500 items take ~70 min sequentially or ~25-35 min with 2-3 workers.

Usage:
  python3 scripts/backfill_fah_history.py                 # everything not yet backfilled (sequential)
  python3 scripts/backfill_fah_history.py --workers 2     # modestly parallel
  python3 scripts/backfill_fah_history.py --limit 50      # at most 50 items this time (resume later)
  python3 scripts/backfill_fah_history.py --ids 12359,13468 --force
  python3 scripts/backfill_fah_history.py --dry-run       # print the plan, no requests
  python3 scripts/backfill_fah_history.py --limit 0       # only create an empty history file: the workflow then
                                                          # backfills ~6 items per run on its own

Then commit data/fah_history.json.gz. Each workflow run tops it up afterwards (fetch_ah_data.py).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fah_history  # noqa: E402
import fetch_ah_data as fad  # noqa: E402

MAX_WORKERS = 3


def log(msg: str) -> None:
    print(f"[backfill] {msg}", file=sys.stderr, flush=True)


def plan(h: dict, data_dir: Path, ids: list[int] | None, force: bool, limit: int | None) -> list[int]:
    """Item ids to fetch, priority items first (resume: already backfilled items are skipped unless forced)."""
    if ids:
        todo = list(dict.fromkeys(ids))
    else:
        latest = fad.load_json(data_dir / "latest.json", {})
        analysis = fad.load_json(data_dir / "gemini_analysis.json", {})
        drawer = fad.load_json(data_dir / "drawer_history.json", {})
        pri, oth = fah_history.universe(latest, analysis, drawer)
        todo = pri + oth
    if not force:
        todo = [i for i in todo if not (h["items"].get(str(i)) or {}).get("full")]
    return todo if limit is None else todo[: max(0, limit)]


def fetch_one(iid: int, now: datetime) -> list | None:
    """The item's daily points over BACKFILL_DAYS, or None when the request failed."""
    params = fah_history.fetch_params(now - timedelta(days=fah_history.BACKFILL_DAYS), now)
    data = fad.safe_get(f"/houses/{fad.HOUSE_KEY}/items/{iid}/history", params, default=None, timeout=30)
    if not isinstance(data, dict) or not isinstance(data.get("points"), list):
        return None
    return data["points"]


def run(args, data_dir: Path) -> int:
    path = data_dir / fah_history.HISTORY_NAME
    h = fah_history.load(path) or fah_history.empty()
    ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()] if args.ids else None
    todo = plan(h, data_dir, ids, args.force, args.limit)
    log(f"{path.name}: {fah_history.summary(h)}; {len(todo)} item(s) to fetch")
    if args.dry_run:
        print(json.dumps(todo))
        return 0
    if not todo:
        if not path.exists():
            fah_history.save(path, h)
            log(f"created an empty {path.name}: the workflow now backfills a few items per run")
        return 0
    workers = max(1, min(MAX_WORKERS, int(args.workers)))
    lock = threading.Lock()
    done = failed = 0
    t0 = time.monotonic()

    def work(iid: int):
        return iid, fetch_one(iid, datetime.now(timezone.utc))

    def checkpoint() -> None:
        h["updated"] = fah_history.iso(datetime.now(timezone.utc))
        fah_history.save(path, h)

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(work, iid) for iid in todo]
            for fut in as_completed(futures):
                iid, pts = fut.result()
                with lock:
                    if pts is None:
                        failed += 1
                        log(f"  {iid}: failed (kept for the next run)")
                    else:
                        n = fah_history.merge_fetch(h, iid, pts, datetime.now(timezone.utc), full=True)
                        done += 1
                        log(f"  {iid}: {n} daily points ({done + failed}/{len(todo)}, {time.monotonic() - t0:.0f}s)")
                    if (done + failed) % max(1, args.save_every) == 0:
                        checkpoint()
    except KeyboardInterrupt:
        log("interrupted: saving what was fetched")
        checkpoint()
        return 130
    checkpoint()
    log(f"done: {done} fetched, {failed} failed in {time.monotonic() - t0:.0f}s; {fah_history.summary(h)}; "
        f"{path.stat().st_size // 1024} KB. Commit data/{path.name}.")
    return 0 if not failed else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workers", type=int, default=1, help=f"concurrent requests (1-{MAX_WORKERS}, default 1)")
    ap.add_argument("--limit", type=int, default=None, help="fetch at most N items this run")
    ap.add_argument("--ids", default="", help="comma-separated item ids instead of the tracked universe")
    ap.add_argument("--force", action="store_true", help="refetch items that are already backfilled")
    ap.add_argument("--save-every", type=int, default=10, help="checkpoint the file every N items (default 10)")
    ap.add_argument("--dry-run", action="store_true", help="print the item ids that would be fetched")
    ap.add_argument("--data-dir", default=str(fad.DATA_DIR), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    return run(args, Path(args.data_dir))


if __name__ == "__main__":
    sys.exit(main())
