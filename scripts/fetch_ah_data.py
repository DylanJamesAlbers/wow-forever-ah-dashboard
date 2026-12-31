#!/usr/bin/env python3
"""Fetch WoW: Forever auction-house data (v3 hybrid full-AH pipeline) for US PvE Alliance (us-111).

Pure Python 3.12 standard library.
  - When BNET_CLIENT_ID and BNET_CLIENT_SECRET are set: runs Blizzard Battle.net
    ruleset-based 100% full-AH bulk scan (regular + commodities), updates rolling
    30-day gzipped history (data/full_ah_history.json.gz) and incremental item
    catalog (data/item_catalog.json), and combines with Forever AH's fast bulk
    endpoints (7-profession crafting, deals, movers, 14d hourly cycle histories).
  - When credentials are absent or Battle.net fails transiently: falls back cleanly
    to the v2 Forever AH 240-item deep-scan pipeline.

Never prints, logs, or stores BNET_CLIENT_ID, BNET_CLIENT_SECRET, or OAuth tokens.

Outputs:
  - data/latest.json (v1/v2 backward-compatible keys + v3 data_source_mode & full_ah)
  - data/item_ids_cache.json
  - data/full_ah_history.json.gz (when Battle.net full-AH runs)
  - data/item_catalog.json (when Battle.net full-AH runs)
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bnet_ah  # noqa: E402
import quant_engine  # noqa: E402
import trap_filters  # noqa: E402
import pure_flip  # noqa: E402
import fah_history  # noqa: E402
import fah_trends  # noqa: E402
import edge_research  # noqa: E402

BASE_URL = "https://forever-ah.com/v1"
HOUSE_KEY = 3
REALM_LABEL = "US PvE Alliance (us-111)"
USER_AGENT = "wow-forever-ah-dashboard/3.0"
AH_CUT = 0.95
CT = ZoneInfo("America/Chicago")

# Forever AH HTTP etiquette: short timeouts, one fast retry, capped Retry-After, and a
# global (all-threads) stagger between request starts with shared backoff on 429/5xx.
TIMEOUT_S = 15
SLOW_TIMEOUT_S = 25  # heavy listing endpoints (bulk class pages, multi-id market rows)
LOW_PRIORITY_TIMEOUT_S = 10  # movers/deals: known to hang; fail fast, never retry
# /crafting?profession=..&limit=100 computes recipe costs server-side and answers in ~15-19s (measured 2026-12-29),
# so the default 15s read timeout made every profession time out twice and fall back to the previous snapshot.
# Still one retry; worst case per profession 2 x 40s + backoff, and tier-3 crafting must start by its deadline.
CRAFTING_TIMEOUT_S = 40
MAX_RETRIES = 1  # 2 attempts total
CRITICAL_RETRIES = 2  # tracked-items market call (the run aborts without it)
BACKOFF_BASE_S = 1.5
RETRY_AFTER_CAP_S = 10.0
MIN_INTERVAL_S = 0.5  # min gap between request starts across all worker threads
# Wave 5: run 52205538399 did ~58 batch requests in 74s on 3+1 workers (~5.1s each, 0 backoffs), so the batch is
# bound by per-request server latency x request count, not by the 0.5s stagger. One more main worker (5 in flight
# at most, starts still >= 0.5s apart) plus fewer requests (hourly cache) is the polite speedup; after any 429
# the in-flight cap drops to FAH_MAX_IN_FLIGHT_AFTER_429 for the rest of the run.
FAH_WORKERS = 4  # main-lane workers (market, crafting, histories) in priority order
SLOW_LANE_WORKERS = 1  # movers/deals run here only, so they can never block a main worker
FAH_MAX_IN_FLIGHT_AFTER_429 = 3
RETRY_STATUS = {429, 500, 502, 503, 504}
SLOW_REQUEST_LOG_S = 12.0  # log any single Forever AH request slower than this

# Forever AH task tiers (lower runs first). Slow-lane tasks use their own worker; once the
# slow lane is empty that worker helps with main-lane tasks in the same order.
TIER_ESSENTIAL = 0  # tracked market, candidate market lookups, alchemy/tailoring (+ v2 bulk pages)
TIER_HOURLY = 1  # candidate 14d hourly histories (overnight & flip screeners' cycle metrics)
TIER_DAILY = 2  # tracked 30d daily histories (charts, cooldown margins)
TIER_CRAFTING = 3  # the 5 non-core professions
TIER_CORE_HOURLY = 4  # hourly for tracked items (daily-resolution cycle metrics otherwise)
TIER_LOW = 5  # movers & deals (slow lane)
TIER_FAH_HISTORY = 6  # full-history top-ups for data/fah_history.json.gz (main lane, after everything else)

# Start-by deadlines (seconds since the Forever AH phase started). A task not started by its
# tier's deadline is skipped and falls back to the previous snapshot. Higher-priority tiers
# get later deadlines, so low-priority work can never push them out.
FAH_DEADLINES_S = {
    # Core hourly may start as late as crafting: strict tier order means it only ever runs after every
    # tier-3 task started, so the batch's worst-case end (max deadline + one request) is unchanged.
    "bnet": {TIER_HOURLY: 80, TIER_DAILY: 78, TIER_CRAFTING: 78, TIER_CORE_HOURLY: 78, TIER_LOW: 60},
    # Forever AH-only fallback mode needs the slow bulk pages
    "v2": {TIER_HOURLY: 120, TIER_DAILY: 115, TIER_CRAFTING: 115, TIER_CORE_HOURLY: 105, TIER_LOW: 100},
}
FAH_TOTAL_BUDGET_S = 85  # post-batch hourly top-up must start before this
# Wave 4 stale-section fix: ~16 of the ~60 Forever AH requests were 30d *daily* histories that only gain a
# point per UTC day, and 2 were movers that hang. Daily histories are cached (completed days never change)
# and refetched once per UTC day, oldest first, at most DAILY_REFRESH_PER_RUN per run; today's point is the
# live Forever AH market row from this run. Movers come from Battle.net snapshots when a baseline exists.
DAILY_CACHE_NAME = "fah_daily_cache.json"
DAILY_CACHE_MAX_DAYS = 31
DAILY_REFRESH_PER_RUN = 6  # 16 tracked items over the 3 scheduled runs of a UTC day (6 + 6 + 4)
MOVER_H24_RUN_WINDOW_H = (16.0, 32.0)  # per-run snapshot accepted as the "24h ago" baseline
MOVER_D7_TOL_DAYS = 1.5  # daily rollup accepted as the "7d ago" baseline: 7 +/- 1.5 days back
MOVER_MIN_SOLD_PER_DAY = 5.0  # same liquidity bar as the Forever AH movers filter
MOVER_MIN_PREV_MEDIAN = 500  # copper, same as the Forever AH movers filter
MOVER_MIN_AUCTIONS = 3
MOVER_TOP_N = 15
FAH_TOTAL_BUDGET_V2_S = 150
MAX_FAH_ITEM_LOOKUPS = 8  # Forever AH /items/{id} catalog fallbacks per run

MAX_EXPANDED_ITEMS = 240
MARKET_LOOKUP_MAX_IDS = 60  # screener candidates priced via /market?ids= (replaces bulk pages)
MARKET_IDS_CHUNK = 20  # same shape as the proven tracked-items /market?ids= call
BNET_EXPANDED_FILL = 120  # Battle.net-only rows offered to the expanded_market selector

# Candidate-aware 14d hourly histories (feed overnight & flip screeners' cycle metrics)
HOURLY_MAX_ITEMS = 22  # first round: screener candidates + raid consumables first, then core tracked items
HOURLY_SCREEN_SLOTS = 16  # of which reserved for overnight/flip screener candidates + raid consumables
HOURLY_FLIP_SLOTS = 4
HOURLY_RAID_SLOTS = 6  # Shadow Priest raid consumables (observed on the AH) inside the screen slots
HOURLY_MID_TOPUP_MAX = 4  # in-batch: candidates surfaced by fresh Forever AH sold/day
HOURLY_TOPUP_MAX = 4  # post-batch: final candidates that earlier rounds missed (one wave on 4+1 workers)
HOURLY_HARD_CAP = 30
SCREEN_POOL_SIZE = 40  # candidates kept from the preliminary overnight screen
# Wave 5 hourly reuse: 14d hourly cycle metrics barely move between runs ~8h apart, so each one carries its
# fetch time and is reused from the previous latest.json for up to HOURLY_REUSE_MAX_H (marked, never stale).
# Items fetched less than HOURLY_REFRESH_AGE_H ago are not refetched; their slots go to uncovered items.
HOURLY_REUSE_MAX_H = 24.0
HOURLY_REFRESH_AGE_H = 14.0
HOURLY_SOURCE = "forever_ah_hourly"
HOURLY_CACHED_SOURCE = "forever_ah_hourly_cached"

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

# Core tracked items keep 8-day daily points in data/latest.json["history"] for the 7-day charts.
HISTORY_KEYS = list(TRACKED.keys())

# Multi-profession bulk scan (alchemy & tailoring preserved at top level of crafting).
CRAFTING_PROFESSIONS = {
    "alchemy": 171,
    "tailoring": 197,
    "enchanting": 333,
    "blacksmithing": 164,
    "leatherworking": 165,
    "engineering": 202,
    "cooking": 185,
}

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
RAID_PEAK_HOURS_CT = {19, 20, 21, 22, 23, 0}  # 7 PM - 1 AM CT
LATE_NIGHT_HOURS_CT = {22, 23, 0, 1}  # 10 PM - 2 AM CT
DAYTIME_HOURS_CT = set(range(10, 21))  # 10 AM - 9 PM CT
MORNING_HOURS_CT = {8, 9, 10, 11}  # 8 AM - 12 PM CT

_log_lock = threading.Lock()


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def log(msg: str) -> None:
    with _log_lock:
        print(f"[fetch] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- HTTP


class RequestGate:
    """Thread-safe pacer shared by every Forever AH request.

    - Staggers request *starts* by at least `min_interval` seconds across all threads.
    - `backoff(s)` pauses every thread (shared backoff) after a 429/5xx/timeout; a 429 also caps the
      number of requests in flight at `after_429_cap` for the rest of the run (politeness first).
    - `done(seconds)` closes a request started by `wait_turn()` and records its latency.
    """

    def __init__(self, min_interval: float = MIN_INTERVAL_S, clock=time.monotonic, sleep=time.sleep,
                 after_429_cap: int = FAH_MAX_IN_FLIGHT_AFTER_429):
        self.min_interval = min_interval
        self.clock = clock
        self.sleep = sleep
        self.after_429_cap = max(1, int(after_429_cap))
        self._lock = threading.Lock()
        self._next_start = 0.0
        self._paused_until = 0.0
        self.requests = 0
        self.backoffs = 0
        self.max_in_flight: int | None = None  # None = bounded only by the worker count
        self.in_flight = 0
        self.latencies: list[float] = []

    def wait_turn(self) -> float:
        waited = 0.0
        while True:
            with self._lock:
                now = self.clock()
                start = max(now, self._next_start, self._paused_until)
                capped = self.max_in_flight is not None and self.in_flight >= self.max_in_flight
                if start <= now and not capped:
                    self._next_start = now + self.min_interval
                    self.requests += 1
                    self.in_flight += 1
                    return waited
                # Reserve nothing yet: re-check after sleeping (a backoff may have started meanwhile)
                wait = start - now if start > now else min(self.min_interval, 0.25) or 0.05
            self.sleep(wait)
            waited += wait

    def done(self, seconds: float | None = None) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)
            if seconds is not None:
                self.latencies.append(round(float(seconds), 2))

    def backoff(self, seconds: float) -> None:
        with self._lock:
            self.backoffs += 1
            self._paused_until = max(self._paused_until, self.clock() + max(0.0, seconds))

    def note_429(self) -> bool:
        """Cap requests in flight after a 429 (once per run). Returns True when the cap was just applied."""
        with self._lock:
            first = self.max_in_flight is None
            self.max_in_flight = min(self.max_in_flight or self.after_429_cap, self.after_429_cap)
            return first

    def latency_stats(self) -> dict:
        with self._lock:
            vals = sorted(self.latencies)
        if not vals:
            return {"n": 0}
        return {"n": len(vals), "p50_s": round(percentile(vals, 0.5), 2), "p90_s": round(percentile(vals, 0.9), 2),
                "max_s": vals[-1], "sum_s": round(sum(vals), 1)}

    def reset(self) -> None:
        with self._lock:
            self._next_start = 0.0
            self._paused_until = 0.0
            self.requests = 0
            self.backoffs = 0
            self.max_in_flight = None
            self.in_flight = 0
            self.latencies = []


GATE = RequestGate()


def _retry_delay(attempt: int, retry_after: float) -> float:
    """Short exponential backoff that honours Retry-After but never exceeds the cap."""
    return min(max(BACKOFF_BASE_S * (2 ** attempt), retry_after), RETRY_AFTER_CAP_S)


def api_get(path: str, params: dict | None = None, timeout: float | None = None, retries: int | None = None):
    """GET a Forever AH endpoint through the shared gate with one fast retry (by default)."""
    max_retries = MAX_RETRIES if retries is None else max(0, min(int(retries), CRITICAL_RETRIES))
    url = f"{BASE_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, safe=",:-")
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        gate = GATE
        gate.wait_turn()
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        retry_after = 0.0
        status = None
        t_req = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout or TIMEOUT_S) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and set(payload) == {"error"} and "busy" in str(payload["error"]).lower():
                raise RuntimeError(f"server busy: {payload['error']}")
            return payload
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS:
                raise
            last_err = e
            status = e.code
            try:
                retry_after = float((e.headers or {}).get("Retry-After") or 0)
            except (TypeError, ValueError):
                retry_after = 0.0
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, RuntimeError) as e:
            last_err = e
        finally:
            elapsed = time.monotonic() - t_req
            gate.done(elapsed)
            if elapsed >= SLOW_REQUEST_LOG_S:
                log(f"slow request {elapsed:.1f}s: {path}")
        if status == 429 and gate.note_429():
            log(f"429 from Forever AH: capping requests in flight at {gate.after_429_cap} for the rest of the run")
        if attempt == max_retries:
            break
        delay = _retry_delay(attempt, retry_after)
        log(f"retry {attempt + 1}/{max_retries} in {delay:.1f}s for {path} ({last_err})")
        gate.backoff(delay)
    raise RuntimeError(f"giving up on {url}: {last_err}")


def safe_get(path: str, params: dict | None = None, default=None, timeout: float | None = None, retries: int | None = None):
    try:
        return api_get(path, params, timeout=timeout, retries=retries)
    except Exception as e:  # noqa: BLE001
        log(f"WARN {path} failed: {e}")
        return default


class PriorityRunner:
    """Bounded, priority-ordered task runner with an isolated slow lane.

    - Main-lane tasks run on `workers` threads strictly in (tier, submission) order.
    - Slow-lane tasks (hang-prone, low priority) run only on `slow_workers` dedicated
      threads, so they can never occupy a main worker; when the slow lane is empty those
      threads help with main-lane work. With slow_workers=0 slow tasks join the main lane.
    - `deadline` (time.monotonic) is a start-by time: a task not started by then is
      skipped (result None). Exceptions are logged and yield None.
    - `on_done(key, result, runner)` runs after each task and may `add()` more tasks.
    - `hold()` keeps idle workers alive (more tasks are coming) until the matching `release()`, so a batch
      can `start()` early with the tasks already known and receive the rest later; `join()` waits for it.
    """

    def __init__(self, workers: int = FAH_WORKERS, slow_workers: int = 0, on_done=None, clock=time.monotonic):
        self.workers = max(1, int(workers))
        self.slow_workers = max(0, int(slow_workers))
        self.on_done = on_done
        self.clock = clock
        self.results: dict = {}
        self.skipped: list = []
        self.started: list = []  # keys in actual start order
        self._pending: list = []  # (tier, seq, key, fn, lane, deadline)
        self._seq = 0
        self._in_flight = 0
        self._holds = 0
        self._threads: list[threading.Thread] = []
        self._cv = threading.Condition()

    def add(self, key, fn, tier: int = 0, lane: str = "main", deadline: float | None = None) -> None:
        with self._cv:
            if lane == "slow" and self.slow_workers == 0:
                lane = "main"
            self._pending.append((tier, self._seq, key, fn, lane, deadline))
            self._seq += 1
            self._pending.sort(key=lambda t: (t[0], t[1]))
            self._cv.notify_all()

    def pending(self) -> int:
        with self._cv:
            return len(self._pending)

    def hold(self) -> None:
        with self._cv:
            self._holds += 1

    def release(self) -> None:
        with self._cv:
            self._holds = max(0, self._holds - 1)
            self._cv.notify_all()

    def _take(self, home_lane: str):
        """Pop the next runnable task for a worker (caller holds the lock)."""
        lanes = ("slow", "main") if home_lane == "slow" else ("main",)
        for lane in lanes:
            for i, t in enumerate(self._pending):
                if t[4] != lane:
                    continue
                del self._pending[i]
                deadline = t[5]
                if deadline is not None and self.clock() > deadline:
                    self.skipped.append(t[2])
                    self.results[t[2]] = None
                    return "skip"
                return t
        return None

    def _worker(self, home_lane: str) -> None:
        while True:
            with self._cv:
                while True:
                    task = self._take(home_lane)
                    if task == "skip":
                        continue
                    if task is not None:
                        self._in_flight += 1
                        self.started.append(task[2])
                        break
                    if self._in_flight == 0 and self._holds == 0:
                        # Nothing runnable and nothing running (or held) that could add work
                        self._cv.notify_all()
                        return
                    self._cv.wait()
            _tier, _seq, key, fn, _lane, _deadline = task
            try:
                value = fn()
            except Exception as e:  # noqa: BLE001
                log(f"WARN task {key} failed: {e}")
                value = None
            with self._cv:
                self.results[key] = value
            if self.on_done is not None:
                try:
                    self.on_done(key, value, self)
                except Exception as e:  # noqa: BLE001
                    log(f"WARN on_done({key}) failed: {e}")
            with self._cv:
                self._in_flight -= 1
                self._cv.notify_all()

    def start(self) -> None:
        with self._cv:
            has_slow = any(t[4] == "slow" for t in self._pending)
            if not has_slow:
                self.slow_workers = 0  # later slow-lane add()s join the main lane
            # A held runner will receive more tasks: start every main worker now
            n_main = self.workers if self._holds else min(self.workers, max(1, len(self._pending)))
        homes = ["main"] * n_main + ["slow"] * self.slow_workers
        self._threads = [
            threading.Thread(target=self._worker, args=(h,), name=f"fah-{h}{i}", daemon=True)
            for i, h in enumerate(homes)
        ]
        for t in self._threads:
            t.start()

    def join(self) -> tuple[dict, list]:
        for t in self._threads:
            t.join()
        if self.skipped:
            log(f"budget guard: skipped {len(self.skipped)} task(s): {', '.join(map(str, self.skipped[:12]))}")
        return self.results, list(self.skipped)

    def run(self) -> tuple[dict, list]:
        self.start()
        return self.join()


def run_concurrent(
    tasks: dict,
    max_workers: int = FAH_WORKERS,
    deadline: float | None = None,
    no_deadline: set | frozenset = frozenset(),
) -> tuple[dict, list]:
    """Run independent callables on a small thread pool, in submission (priority) order.

    Tasks that have not started by `deadline` (time.monotonic) are skipped (result None)
    unless listed in `no_deadline`. Exceptions are logged and yield None.
    Returns (results_by_key, skipped_keys).
    """
    if not tasks:
        return {}, []
    runner = PriorityRunner(workers=min(int(max_workers), len(tasks)))
    for k, fn in tasks.items():
        runner.add(k, fn, deadline=None if k in no_deadline else deadline)
    return runner.run()


# --------------------------------------------------------------------------- helpers


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def best_price(point: dict | None):
    """p10 first (realistic trade unit price), then min, then median."""
    if not point:
        return None
    for k in ("p10_unit", "min_unit", "median_unit"):
        v = num(point.get(k))
        if v is not None and v > 0:
            return v
    return None


def sold_per_day(row: dict) -> float:
    v = num(row.get("sold_per_day"))
    if v is None:
        v = num((row.get("stats") or {}).get("sold_per_day"))
    return float(v) if v is not None else 0.0


def pct_change(new, old):
    if new is None or not old:
        return None
    return round((new - old) / old * 100, 2)


def percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def parse_ts(ts) -> datetime | None:
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(ts, str) and len(ts) >= 10:
        try:
            s = ts.replace("Z", "+00:00")
            # Python 3.12 handles fractional seconds directly
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            try:
                return datetime.strptime(ts[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
    return None


def date_key(ts) -> str | None:
    dt = parse_ts(ts)
    return dt.strftime("%Y-%m-%d") if dt else None


def classify_item(name: str | None, item_class: str | None = None, item_subclass: str | None = None) -> str:
    n = str(name or "").lower()
    cls = str(item_class or "").lower()
    sub = str(item_subclass or "").lower()

    if cls == "recipe" or n.startswith(("recipe:", "pattern:", "plans:", "formula:", "schematic:", "manual:")):
        return "recipes"

    if any(k in n for k in ("darkmoon", "faire", "tarot", "deck", "festival", "lunar", "midsummer", "brewfest", "hallow", "winter veil")):
        return "event_mats"

    if "enchanting" in sub or any(
        k in n
        for k in (
            "strange dust", "soul dust", "vision dust", "dream dust", "illusion dust", "arcane dust",
            "magic essence", "astral essence", "mystic essence", "nether essence", "eternal essence", "planar essence",
            "glimmering shard", "glowing shard", "radiant shard", "brilliant shard", "prismatic shard",
            "nexus crystal", "void crystal", "large prism", "small prism", "righteous orb",
        )
    ):
        return "enchanting"

    if any(
        k in n
        for k in (
            "essence of ", "elemental earth", "elemental fire", "elemental water", "elemental air",
            "core of earth", "globe of water", "breath of wind", "heart of fire", "ichor of undeath",
            "living essence", "heart of the wild", "primal ", "mote of ", "volatile ", "fel crystal",
        )
    ):
        return "elementals"

    if "herb" in sub or any(
        k in n
        for k in (
            "lotus", "dreamfoil", "marefoil", "silversage", "demonsage", "gromsblood", "plaguebloom",
            "icecap", "sungrass", "fadeleaf", "blindweed", "ghost mushroom", "grave moss", "golden sansam",
            "khadgar", "wintersbite", "swiftthistle", "briarthorn", "mageroyal", "stranglekelp",
            "arthas", "firebloom", "purple lotus", "bruiseweed", "peacebloom", "silverleaf",
        )
    ):
        return "herbs"

    if "metal" in sub or "stone" in sub or any(
        k in n
        for k in (
            " ore", " bar", "arcanite", "arcane crystal", "solid stone", "dense stone", "heavy stone",
            "coarse stone", "rough stone", "dark iron", "mithril", "truesilver", "thorium", "legionite",
            "adamantite", "fel iron", "elementium", "sulfuron ingot", "iron ingot", "aquamarine",
            "azerothian diamond", "blue sapphire", "huge emerald", "large opal", "star ruby",
        )
    ):
        return "metals"

    if sub in ("cloth", "leather") or any(
        k in n
        for k in (
            "cloth", "linen", "wool", "silk", "mageweave", "runecloth", "felcloth", "mooncloth",
            "leather", " hide", "scale", "carapace", "sinew", "devilsaur", "chitin", "spider silk",
            "shadow silk", "ironweb",
        )
    ):
        return "cloth_leather"

    if cls == "consumable" or any(
        k in n
        for k in (
            "flask", "elixir", "potion", "wizard oil", "mana oil", "sharpening stone", "weightstone",
            "protection", "juju", "firewater", "rumsey", "grilled", "smoked", "roasted", "soup",
            "steak", "sapper", "dynamite", "frag bomb", "grenade", "bandage", "scroll of ", "tea",
            "mongoose", "giants", "arcane elixir", "lip", "fap", "free action", "mighty rage",
        )
    ):
        return "consumables"

    return "other"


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


def market_row_to_item(row: dict, key: str | None = None) -> dict:
    item = row.get("item") or {}
    cur = row.get("current") or {}
    stats = row.get("stats") or {}
    price = best_price(cur)
    mv = num(stats.get("market_value"))
    disc = round((1.0 - price / mv) * 100.0, 1) if (price and mv and mv > 0) else None
    return {
        "key": key,
        "item_id": item.get("item_id"),
        "name": item.get("name"),
        "quality": item.get("quality"),
        "item_class": item.get("item_class"),
        "item_subclass": item.get("item_subclass"),
        "category": classify_item(item.get("name"), item.get("item_class"), item.get("item_subclass")),
        "vendor_sell": item.get("sell_price"),
        "ts": cur.get("ts"),
        "min_unit": cur.get("min_unit"),
        "p10_unit": cur.get("p10_unit"),
        "median_unit": cur.get("median_unit"),
        "mean_unit": cur.get("mean_unit"),
        "quantity": cur.get("quantity"),
        "listings": cur.get("listings"),
        "price": price,
        "prev_median_unit": row.get("prev_median_unit"),
        "prev_min_unit": row.get("prev_min_unit"),
        "median_change_pct": row.get("median_change_pct"),
        "min_change_pct": row.get("min_change_pct"),
        "market_value": stats.get("market_value"),
        "historical_value": stats.get("historical_value"),
        "trend_pct": stats.get("trend_pct"),
        "discount_pct": disc,
        "days_seen": stats.get("days_seen"),
        "sold_per_day": stats.get("sold_per_day"),
    }


def fetch_market(id_to_key: dict) -> tuple[list, dict]:
    ids = ",".join(str(i) for i in id_to_key)
    data = safe_get(
        f"/houses/{HOUSE_KEY}/market", {"ids": ids}, default={}, timeout=SLOW_TIMEOUT_S, retries=CRITICAL_RETRIES
    ) or {}
    rows = data.get("rows") or []
    items = []
    for row in rows:
        iid = (row.get("item") or {}).get("item_id")
        items.append(market_row_to_item(row, id_to_key.get(iid)))
    return items, data


def fetch_market_rows(ids: list[int]) -> list[dict] | None:
    """Forever AH market rows (sold/day, market value, trend) for an explicit id list."""
    if not ids:
        return []
    data = safe_get(
        f"/houses/{HOUSE_KEY}/market", {"ids": ",".join(str(i) for i in ids)}, default=None, timeout=SLOW_TIMEOUT_S
    )
    if not data or not isinstance(data.get("rows"), list):
        return None
    return [market_row_to_item(r, None) for r in data["rows"] if (r.get("item") or {}).get("item_id")]


# WoW numeric class IDs: 0=Consumable, 7=Trade Goods, 9=Recipe
BULK_MARKET_QUERIES = [
    ("consumables_listings", {"class": 0, "sort": "listings", "limit": 100}),
    ("trade_goods_listings", {"class": 7, "sort": "listings", "limit": 100}),
    ("trade_goods_quantity", {"class": 7, "sort": "quantity", "limit": 100}),
    ("recipes_listings", {"class": 9, "sort": "listings", "limit": 50}),
]


def fetch_bulk_market_page(label: str, params: dict) -> list[dict] | None:
    """One bulk /market category page (only used when Battle.net full-AH is unavailable)."""
    data = safe_get(f"/houses/{HOUSE_KEY}/market", params, default=None, timeout=SLOW_TIMEOUT_S)
    if not data or not isinstance(data.get("rows"), list):
        log(f"WARN bulk market {label} returned empty")
        return None
    got = [market_row_to_item(r, None) for r in data["rows"] if (r.get("item") or {}).get("item_id")]
    log(f"bulk market {label}: {len(got)} rows (total={data.get('total')})")
    return got


def bnet_market_rows(bnet_agg: dict[int, dict], catalog: dict, exclude: set[int], limit: int = BNET_EXPANDED_FILL) -> list[dict]:
    """Battle.net aggregates + catalog names in market_row_to_item shape (for expanded_market).

    Only real snapshot fields are filled; Forever AH-only stats (sold/day, market value,
    trend) stay None.
    """
    pool = []
    for iid, agg in bnet_agg.items():
        if not isinstance(iid, int) or iid in exclude:
            continue
        entry = catalog.get(str(iid)) if isinstance(catalog.get(str(iid)), dict) else {}
        name = str(entry.get("name") or "").strip()
        category = str(entry.get("category") or "").lower()
        if not name or category not in bnet_ah.OVERNIGHT_LIQUID_CATEGORIES:
            continue
        if (agg.get("min_buyout") or 0) <= 0 or (agg.get("total_qty") or 0) < bnet_ah.OVERNIGHT_MIN_TOTAL_QTY:
            continue
        pool.append((agg.get("total_value_copper") or 0, iid, agg, entry, name, category))
    pool.sort(key=lambda x: (x[0], x[1]), reverse=True)
    rows = []
    for _val, iid, agg, entry, name, category in pool[:limit]:
        rows.append(
            {
                "key": None,
                "item_id": iid,
                "name": name,
                "quality": entry.get("quality"),
                "category": category,
                "vendor_sell": entry.get("vendor_sell"),
                "min_unit": agg.get("min_buyout"),
                "p10_unit": agg.get("p10"),
                "median_unit": agg.get("median"),
                "quantity": agg.get("total_qty"),
                "listings": agg.get("auction_count"),
                "price": agg.get("p10") or agg.get("min_buyout"),
                "market_value": None,
                "sold_per_day": None,
                "source": "bnet",
            }
        )
    return rows


# --------------------------------------------------------------------------- history & cycle metrics


def fetch_history_raw(item_id: int, resolution: str, days: int) -> list[dict] | None:
    now_dt = datetime.now(timezone.utc)
    from_dt = now_dt - timedelta(days=days)
    params = {
        "resolution": resolution,
        "from": from_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "to": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    data = safe_get(f"/houses/{HOUSE_KEY}/items/{item_id}/history", params)
    if not data or not isinstance(data.get("points"), list):
        return None
    return data["points"]


def collapse_daily(raw_points: list[dict], max_days: int = 8) -> list[dict]:
    by_date: dict[str, dict] = {}
    for p in raw_points:
        d = date_key(p.get("ts"))
        if d:
            by_date[d] = p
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


DAILY_POINT_FIELDS = ("ts", "min_unit", "p10_unit", "median_unit", "mean_unit", "quantity", "listings")


def load_daily_cache(path: Path) -> dict:
    """{"version": 1, "items": {"<id>": {"fetched_at": iso, "points": [raw daily points]}}}."""
    data = load_json(path, {})
    items = data.get("items") if isinstance(data, dict) else None
    return {"version": 1, "items": items if isinstance(items, dict) else {}}


def save_daily_cache(path: Path, cache: dict) -> None:
    path.write_text(json.dumps(cache, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")


def daily_refresh_plan(cache: dict, item_ids: list[int], now: datetime, cap: int = DAILY_REFRESH_PER_RUN) -> list[int]:
    """Items whose 30d daily history must be fetched this run, in priority order.

    Uncached items are always due (no cap: there is nothing to fall back to). A cached entry is due once per
    UTC day -- when it was fetched before today's 00:00 UTC, its newest completed day is still partial --
    oldest fetch first, at most `cap` per run, so a new UTC day's refresh spreads over a couple of runs."""
    day_start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    items = cache.get("items") or {}
    missing, stale = [], []
    for iid in item_ids:
        ent = items.get(str(iid))
        fetched = parse_ts(ent.get("fetched_at")) if isinstance(ent, dict) and ent.get("points") else None
        if fetched is None:
            missing.append(iid)
        elif fetched < day_start:
            stale.append((fetched, iid))
    stale.sort()
    return missing + [iid for _dt, iid in stale[: max(0, cap)]]


def merge_daily_points(cached: list[dict] | None, fresh: list[dict] | None, live_row: dict | None, now: datetime) -> list[dict]:
    """30d daily series = freshly fetched points (else the cached ones) with today's point replaced by the
    live Forever AH market row of this run (same fields: min/p10/median/mean unit, quantity, listings)."""
    base = fresh if fresh else (cached or [])
    by_date: dict[str, dict] = {}
    for p in base:
        d = date_key(p.get("ts")) if isinstance(p, dict) else None
        if d:
            by_date[d] = {k: p.get(k) for k in DAILY_POINT_FIELDS}
    if isinstance(live_row, dict) and best_price(live_row):
        ts = live_row.get("ts") if parse_ts(live_row.get("ts")) else now.strftime("%Y-%m-%dT%H:%M:%SZ")
        d = date_key(ts)
        if d:
            by_date[d] = {k: live_row.get(k) for k in DAILY_POINT_FIELDS}
            by_date[d]["ts"] = ts
    cutoff = (now - timedelta(days=DAILY_CACHE_MAX_DAYS)).strftime("%Y-%m-%d")
    return [by_date[d] for d in sorted(by_date) if d >= cutoff]


def bnet_daily_points(full_hist: dict, item_id: int, max_days: int = 8) -> list[dict]:
    """Daily points (history schema) from Battle.net full-AH daily rollups: min buyout and quantity-weighted
    median of the 100% AH scan. `price` is the median (rollups carry no p10); tagged by the caller."""
    out = []
    for p in bnet_ah.get_item_history(full_hist, item_id)[-max_days:]:
        if p["median"] <= 0:
            continue
        out.append({"date": p["date"], "min_unit": p["min"] or None, "p10_unit": None, "median_unit": p["median"],
                    "mean_unit": None, "quantity": p["qty"], "listings": p["auctions"], "price": p["median"]})
    return out


def bnet_daily_raw(full_hist: dict, item_id: int) -> list[dict]:
    """Battle.net daily rollups as raw history points (for cycle metrics when Forever AH has none)."""
    return [{"ts": p["date"] + "T00:00:00Z", "min_unit": p["min_unit"], "median_unit": p["median_unit"],
             "quantity": p["quantity"], "listings": p["listings"]}
            for p in bnet_daily_points(full_hist, item_id, max_days=bnet_ah.HISTORY_MAX_DAYS)]


# --------------------------------------------------------------------------- Battle.net movers


def bnet_mover_baselines(full_hist: dict, now: datetime) -> dict[str, dict | None]:
    """Pick the "before" snapshot for each movers window from history written by earlier runs.

    h24: the per-run snapshot closest to 24h ago within 16-32h; else the previous UTC day's daily rollup
    (the last scan of that day). d7: the daily rollup closest to 7 days ago within +/-1.5 days.
    Returns {"h24": {...} | None, "d7": {...} | None}; each baseline has kind/label/rows."""
    now = now.astimezone(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    out: dict[str, dict | None] = {"h24": None, "d7": None}
    best = None
    lo, hi = MOVER_H24_RUN_WINDOW_H
    last_run_age_by_day: dict[str, float] = {}
    for run in bnet_ah.get_runs(full_hist):
        dt = bnet_ah._parse_iso(run.get("ts"))
        if dt is None:
            continue
        age_h = (now - dt).total_seconds() / 3600.0
        day = dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
        last_run_age_by_day[day] = min(age_h, last_run_age_by_day.get(day, age_h))
        if lo <= age_h <= hi and (best is None or abs(age_h - 24) < abs(best[0] - 24)):
            best = (age_h, run)
    dates = [d for d in (full_hist.get("dates") or []) if isinstance(d, str) and d < today]
    if best is not None:
        out["h24"] = {"kind": "run", "ts": best[1].get("ts"), "age_h": round(best[0], 1),
                      "label": f"per-run scan {best[1].get('ts')} ({best[0]:.0f}h ago)"}
    else:
        prev_day = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        # The rollup holds that day's last scan: reject it when that scan is known to be too recent
        if prev_day in dates and last_run_age_by_day.get(prev_day, hi) >= lo:
            out["h24"] = {"kind": "rollup", "date": prev_day, "label": f"{prev_day} UTC daily close"}
    target = now - timedelta(days=7)
    cands = []
    for d in dates:
        try:
            dd = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=12)
        except ValueError:
            continue
        diff = abs((dd - target).total_seconds()) / 86400.0
        if diff <= MOVER_D7_TOL_DAYS:
            cands.append((diff, d))
    if cands:
        d = min(cands)[1]
        days_back = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(d, "%Y-%m-%d")).days
        out["d7"] = {"kind": "rollup", "date": d, "days_back": days_back, "label": f"{d} UTC daily close ({days_back}d back)"}
    return out


def _baseline_medians(full_hist: dict, baseline: dict) -> dict[int, int]:
    if baseline.get("kind") == "run":
        for run in bnet_ah.get_runs(full_hist):
            if run.get("ts") == baseline.get("ts"):
                return {iid: med for iid, (_mn, med, _q, _a) in bnet_ah.decode_run(run).items() if med > 0}
        return {}
    dates = full_hist.get("dates") or []
    if baseline.get("date") not in dates:
        return {}
    idx = dates.index(baseline["date"])
    out: dict[int, int] = {}
    for key, rows in (full_hist.get("items") or {}).items():
        if not str(key).isdigit() or not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, list) and len(row) >= 5 and row[0] == idx and row[2] > 0:
                out[int(key)] = int(row[2])
                break
    return out


def bnet_movers(
    bnet_agg: dict[int, dict],
    full_hist: dict,
    baseline: dict,
    window_hours: int,
    sold_per_day_by_id: dict[int, float],
    names: dict[int, str],
) -> dict:
    """Movers from the 100% Battle.net scan: current listing median vs the baseline snapshot median, same
    filters as the Forever AH movers endpoint (>= 5 sold/day from Forever AH rows, previous median >= 5s)."""
    prev = _baseline_medians(full_hist, baseline)
    rows = []
    for iid, agg in bnet_agg.items():
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            continue
        med, pm, spd = num(agg.get("median")), prev.get(iid), sold_per_day_by_id.get(iid)
        if not med or not pm or pm < MOVER_MIN_PREV_MEDIAN or spd is None or spd < MOVER_MIN_SOLD_PER_DAY:
            continue
        if (num(agg.get("auction_count")) or 0) < MOVER_MIN_AUCTIONS or not names.get(iid):
            continue
        chg = round((med - pm) / pm * 100.0, 1)
        if chg == 0:
            continue
        rows.append({
            "item_id": iid, "name": names[iid], "quality": None, "item_class": None, "item_subclass": None,
            "median_unit": int(med), "min_unit": agg.get("min_buyout"), "quantity": agg.get("total_qty"),
            "prev_median_unit": pm, "median_change_pct": chg, "sold_per_day": round(spd, 2), "market_value": None,
        })
    risers = sorted((r for r in rows if r["median_change_pct"] > 0), key=lambda r: -r["median_change_pct"])[:MOVER_TOP_N]
    fallers = sorted((r for r in rows if r["median_change_pct"] < 0), key=lambda r: r["median_change_pct"])[:MOVER_TOP_N]
    return {"window_hours": window_hours, "risers": risers, "fallers": fallers, "source": "bnet_full_ah",
            "baseline": baseline.get("label")}


# --------------------------------------------------------------------------- batch plan


def plan_fah_batch(
    *,
    bnet_ok: bool,
    n_market_chunks: int,
    hourly_screen_ids: list[int],
    daily_ids: list[int],
    hourly_core_ids: list[int],
    mover_windows: list[int],
    fah_history_ids: list[int] = (),
) -> list[tuple[str, int, str]]:
    """The Forever AH batch as (key, tier, lane) specs in submission order (pure; main() binds the fetchers).

    Daily histories are only the cache refreshes that are due (see daily_refresh_plan) and movers only the
    windows Battle.net history cannot cover, which keeps the batch inside the ~80s budget at ~7s/request."""
    specs: list[tuple[str, int, str]] = [("market:tracked", TIER_ESSENTIAL, "main")]
    specs += [(f"market:candidates{n}", TIER_ESSENTIAL, "main") for n in range(n_market_chunks)]
    if not bnet_ok:
        specs += [(f"bulk:{label}", TIER_ESSENTIAL, "main") for label, _p in BULK_MARKET_QUERIES]
    specs += [(f"crafting:{p}", TIER_ESSENTIAL, "main") for p in ("alchemy", "tailoring")]
    specs += [(f"hourly:{i}", TIER_HOURLY, "main") for i in hourly_screen_ids]
    specs += [(f"daily:{i}", TIER_DAILY, "main") for i in daily_ids]
    specs += [(f"crafting:{p}", TIER_CRAFTING, "main") for p in CRAFTING_PROFESSIONS if p not in ("alchemy", "tailoring")]
    specs += [(f"hourly:{i}", TIER_CORE_HOURLY, "main") for i in hourly_core_ids]
    specs += [(f"fahhist:{i}", TIER_FAH_HISTORY, "main") for i in fah_history_ids]
    specs += [(f"movers:{'h24' if w == 24 else 'd7'}", TIER_LOW, "slow") for w in mover_windows]
    specs.append(("deals", TIER_LOW, "slow"))
    return specs


def _trend_over_days(dated_prices: list[tuple[datetime, float]], days_back: int, tol_days: float) -> float | None:
    if len(dated_prices) < 2:
        return None
    latest_dt, latest_p = dated_prices[-1]
    target_dt = latest_dt - timedelta(days=days_back)
    best_pt = None
    best_diff = float("inf")
    for dt, p in dated_prices[:-1]:
        diff = abs((dt - target_dt).total_seconds()) / 86400.0
        if diff < best_diff and diff <= tol_days:
            best_diff = diff
            best_pt = p
    if not best_pt:
        # Only fall back to oldest point if total span is close to days_back
        span = (latest_dt - dated_prices[0][0]).total_seconds() / 86400.0
        if span >= max(2.0, days_back - tol_days):
            best_pt = dated_prices[0][1]
    return pct_change(latest_p, best_pt)


def compute_cycle_metrics(
    item_id: int,
    name: str,
    category: str,
    est_daily_vol: float | None,
    hourly_points: list[dict] | None = None,
    daily_points: list[dict] | None = None,
) -> dict | None:
    """Compute structured CT day-of-week, raid-night peak, volatility & trend cycle metrics."""
    use_hourly = bool(hourly_points and len(hourly_points) >= 24)
    primary = hourly_points if use_hourly else (daily_points or [])
    if len(primary) < 4:
        return None

    parsed: list[tuple[datetime, float]] = []
    for p in primary:
        dt = parse_ts(p.get("ts"))
        pr = best_price(p)
        if dt and pr and pr > 0:
            parsed.append((dt, float(pr)))
    parsed.sort(key=lambda x: x[0])
    if len(parsed) < 4:
        return None

    daily_parsed: list[tuple[datetime, float]] = []
    for p in (daily_points or []):
        dt = parse_ts(p.get("ts"))
        pr = best_price(p)
        if dt and pr and pr > 0:
            daily_parsed.append((dt, float(pr)))
    daily_parsed.sort(key=lambda x: x[0])

    trend_src = daily_parsed if len(daily_parsed) >= len(parsed) or (
        daily_parsed and (daily_parsed[-1][0] - daily_parsed[0][0]) > (parsed[-1][0] - parsed[0][0])
    ) else parsed

    prices_sorted = sorted(pr for _, pr in parsed)
    p25 = percentile(prices_sorted, 0.25)
    p50 = percentile(prices_sorted, 0.50)
    p75 = percentile(prices_sorted, 0.75)
    iqr_pct = round((p75 - p25) / p50 * 100.0, 1) if (p25 is not None and p50 and p75 is not None) else None

    # Day-of-week CT averages
    by_dow: dict[int, list[float]] = {i: [] for i in range(7)}
    peak_vals: list[float] = []
    offpeak_vals: list[float] = []
    tue_reset_vals: list[float] = []
    midweek_vals: list[float] = []
    late_night_vals: list[float] = []
    daytime_vals: list[float] = []
    morning_vals: list[float] = []

    for dt, pr in parsed:
        ct_dt = dt.astimezone(CT)
        wd = ct_dt.weekday()
        hr = ct_dt.hour
        by_dow[wd].append(pr)
        if use_hourly:
            if hr in RAID_PEAK_HOURS_CT:
                peak_vals.append(pr)
            else:
                offpeak_vals.append(pr)
            if wd == 1 and 6 <= hr < 12:
                tue_reset_vals.append(pr)
            if wd in (2, 3, 4):
                midweek_vals.append(pr)
            if hr in LATE_NIGHT_HOURS_CT:
                late_night_vals.append(pr)
            if hr in DAYTIME_HOURS_CT:
                daytime_vals.append(pr)
            if hr in MORNING_HOURS_CT:
                morning_vals.append(pr)

    day_of_week_avg = {}
    dow_avgs_for_rank: list[tuple[str, float]] = []
    for i, label in enumerate(WEEKDAYS):
        vals = by_dow[i]
        if vals:
            avg_v = sum(vals) / len(vals)
            rel = round((avg_v - p50) / p50 * 100.0, 1) if p50 else 0.0
            day_of_week_avg[label] = {
                "avg_copper": int(round(avg_v)),
                "rel_pct": rel,
                "samples": len(vals),
            }
            dow_avgs_for_rank.append((label, avg_v))

    peak_vs_offpeak = None
    peak_premium_pct = None
    if use_hourly and peak_vals and offpeak_vals:
        pk_avg = sum(peak_vals) / len(peak_vals)
        op_avg = sum(offpeak_vals) / len(offpeak_vals)
        ratio = round(pk_avg / op_avg, 3) if op_avg else None
        peak_premium_pct = round((pk_avg / op_avg - 1.0) * 100.0, 1) if op_avg else None
        rst_avg = sum(tue_reset_vals) / len(tue_reset_vals) if tue_reset_vals else None
        mw_avg = sum(midweek_vals) / len(midweek_vals) if midweek_vals else None
        rst_ratio = round(rst_avg / mw_avg, 3) if (rst_avg and mw_avg) else None
        rst_pct = round((rst_avg / mw_avg - 1.0) * 100.0, 1) if (rst_avg and mw_avg) else None
        peak_vs_offpeak = {
            "raid_peak_avg_copper": int(round(pk_avg)),
            "offpeak_avg_copper": int(round(op_avg)),
            "peak_to_offpeak_ratio": ratio,
            "peak_premium_pct": peak_premium_pct,
            "tue_reset_avg_copper": int(round(rst_avg)) if rst_avg else None,
            "midweek_avg_copper": int(round(mw_avg)) if mw_avg else None,
            "reset_vs_midweek_ratio": rst_ratio,
            "reset_vs_midweek_pct": rst_pct,
        }

    # Best buy/sell window hints in CT
    best_buy_day = min(dow_avgs_for_rank, key=lambda x: x[1])[0] if dow_avgs_for_rank else "Wed-Fri"
    best_sell_day = max(dow_avgs_for_rank, key=lambda x: x[1])[0] if dow_avgs_for_rank else "Mon"
    if peak_premium_pct is not None and peak_premium_pct >= 1.5:
        buy_hint = f"{best_buy_day} off-peak (2 AM-12 PM CT)"
        sell_hint = f"{best_sell_day} raid peak (7 PM-1 AM CT)"
    elif peak_premium_pct is not None and peak_premium_pct <= -1.5:
        buy_hint = f"{best_buy_day} raid peak (dip listing)"
        sell_hint = f"{best_sell_day} daytime (10 AM-6 PM CT)"
    else:
        buy_hint = f"{best_buy_day} (CT avg low)"
        sell_hint = f"{best_sell_day} (7 PM-1 AM CT)"

    days_covered = round((parsed[-1][0] - parsed[0][0]).total_seconds() / 86400.0, 1)

    overnight_window = None
    if use_hourly and (late_night_vals or daytime_vals or morning_vals):
        ln_avg = sum(late_night_vals) / len(late_night_vals) if late_night_vals else None
        dt_avg = sum(daytime_vals) / len(daytime_vals) if daytime_vals else None
        mn_avg = sum(morning_vals) / len(morning_vals) if morning_vals else None
        ln_vs_dt_pct = round((ln_avg / dt_avg - 1.0) * 100.0, 1) if (ln_avg and dt_avg) else None
        overnight_window = {
            "late_night_avg_copper": int(round(ln_avg)) if ln_avg else None,
            "daytime_avg_copper": int(round(dt_avg)) if dt_avg else None,
            "morning_avg_copper": int(round(mn_avg)) if mn_avg else None,
            "late_night_vs_daytime_pct": ln_vs_dt_pct,
            "samples": {
                "late_night": len(late_night_vals),
                "daytime": len(daytime_vals),
                "morning": len(morning_vals),
            },
        }

    out_cm = {
        "item_id": item_id,
        "name": name,
        "category": category,
        "resolution": "hour" if use_hourly else "day",
        "points_count": len(parsed),
        "days_covered": days_covered,
        "day_of_week_avg": day_of_week_avg,
        "peak_vs_offpeak": peak_vs_offpeak,
        "trend_7d_pct": _trend_over_days(trend_src, 7, 2.0),
        "trend_14d_pct": _trend_over_days(trend_src, 14, 3.0),
        "trend_30d_pct": _trend_over_days(trend_src, 30, 5.0),
        "volatility_iqr_pct": iqr_pct,
        "p25_copper": int(round(p25)) if p25 is not None else None,
        "p50_copper": int(round(p50)) if p50 is not None else None,
        "p75_copper": int(round(p75)) if p75 is not None else None,
        "min_copper": int(round(prices_sorted[0])),
        "max_copper": int(round(prices_sorted[-1])),
        "est_daily_volume": round(float(est_daily_vol), 2) if est_daily_vol is not None else None,
        "best_buy_window": buy_hint,
        "best_sell_window": sell_hint,
    }
    if overnight_window is not None:
        out_cm["overnight_window"] = overnight_window
    if use_hourly:
        # Wave 3 quant evidence: late night 10 PM-2 AM vs prime time 5-10 PM vs morning (CT), and the
        # Tue 9 AM CT reset momentum (24h after vs 24h before), each with its hourly sample counts.
        out_cm["ct_windows"] = quant_engine.ct_window_stats(parsed)
        out_cm["reset_momentum"] = quant_engine.reset_momentum(parsed, quant_engine.RESET_MIN_HOURLY_PER_SIDE)
    return out_cm


# Wave 6 drawer heatmap: compact CT weekday x hour aggregates of the 14d hourly histories this run already
# fetched (no extra requests), lazily loaded by the page from data/hourly_heatmap.json.
HEATMAP_NAME = "hourly_heatmap.json"
HEATMAP_VERSION = 1
HEATMAP_CELLS = 7 * 24  # index = CT weekday (0 = Mon) * 24 + CT hour


def hourly_heatmap(points: list[dict] | None, fetched_at: str) -> dict | None:
    """{"f": fetch time, "t0"/"t1": first/last hourly point (UTC), "pts": points used, "med": median of all
    points, "a": mean price per cell (copper, 0 = no data), "n": samples per cell, "ha"/"hn": the same per CT
    hour over all weekdays}. Same price series as compute_cycle_metrics (best_price: p10, else min, else
    median) and the same >= 24 point minimum."""
    parsed = []
    for p in points or []:
        dt, pr = parse_ts(p.get("ts")), best_price(p)
        if dt and pr and pr > 0:
            parsed.append((dt, float(pr)))
    if len(parsed) < 24:
        return None
    parsed.sort(key=lambda x: x[0])
    sums, counts = [0.0] * HEATMAP_CELLS, [0] * HEATMAP_CELLS
    h_sums, h_counts = [0.0] * 24, [0] * 24
    for dt, pr in parsed:
        ct_dt = dt.astimezone(CT)
        k = ct_dt.weekday() * 24 + ct_dt.hour
        sums[k] += pr
        counts[k] += 1
        h_sums[ct_dt.hour] += pr
        h_counts[ct_dt.hour] += 1
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "f": fetched_at,
        "t0": parsed[0][0].astimezone(timezone.utc).strftime(fmt),
        "t1": parsed[-1][0].astimezone(timezone.utc).strftime(fmt),
        "pts": len(parsed),
        "med": int(round(percentile(sorted(pr for _, pr in parsed), 0.5))),
        "a": [int(round(s / c)) if c else 0 for s, c in zip(sums, counts)],
        "n": counts,
        "ha": [int(round(s / c)) if c else 0 for s, c in zip(h_sums, h_counts)],
        "hn": h_counts,
    }


def update_hourly_heatmaps(prev_file: dict | None, hourly_raw: dict, cycle_metrics: dict) -> dict:
    """Heatmap entries for every item whose hourly cycle metric is on the page: fresh ones from this run's
    hourly histories, and cached ones (Wave 5 reuse) from the previous file only while the entry belongs to
    the same fetch (`f` == the metric's fetched_at). Everything else is dropped, so the heatmap never shows
    data older than the cycle metric it sits next to."""
    prev_items = (prev_file or {}).get("items") if isinstance(prev_file, dict) and prev_file.get("version") == HEATMAP_VERSION else None
    prev_items = prev_items if isinstance(prev_items, dict) else {}
    items: dict[str, dict] = {}
    for iid, pts in hourly_raw.items():
        cm = cycle_metrics.get(str(iid))
        if pts and isinstance(cm, dict) and cm.get("resolution") == "hour" and cm.get("source") == HOURLY_SOURCE:
            hm = hourly_heatmap(pts, cm.get("fetched_at") or "")
            if hm:
                items[str(iid)] = hm
    for key, cm in cycle_metrics.items():
        if key in items or not (isinstance(cm, dict) and cm.get("resolution") == "hour" and cm.get("fetched_at")):
            continue
        old = prev_items.get(key)
        if (isinstance(old, dict) and old.get("f") == cm["fetched_at"] and isinstance(old.get("a"), list)
                and isinstance(old.get("n"), list) and len(old["a"]) == len(old["n"]) == HEATMAP_CELLS
                and isinstance(old.get("ha"), list) and isinstance(old.get("hn"), list) and len(old["ha"]) == len(old["hn"]) == 24):
            items[key] = old
    return {
        "version": HEATMAP_VERSION,
        "tz": "America/Chicago",
        "price": "Forever AH hourly p10 unit price (else min, else median); cell = mean of the hourly points in that CT weekday/hour",
        "items": {k: items[k] for k in sorted(items, key=int)},
    }


def write_hourly_heatmaps(hourly_raw: dict, cycle_metrics: dict) -> int:
    path = DATA_DIR / HEATMAP_NAME
    hm = update_hourly_heatmaps(load_json(path, {}), hourly_raw, cycle_metrics)
    path.write_text(json.dumps(hm, separators=(",", ":")) + "\n", encoding="utf-8")
    return len(hm["items"])


def price_by_date(history: dict, key: str) -> dict:
    return {p["date"]: p["price"] for p in history.get(key, {}).get("points", []) if p.get("price")}


# --------------------------------------------------------------------------- late retry pass

# 2026-12-30 audit: crafting.* kept showing up in stale_sections (10 of the last 40 data commits).
# Run logs show why: Forever AH answers 503 / {"error": "server busy"} in a burst while the batch starts with 5
# requests in flight; a crafting call gets one fast retry (2s later, still inside the burst) and gives up, and the
# section falls back to the previous snapshot. When the batch is done the server is idle again, so each failed
# crafting task is retried once more, one at a time after a pause, within a time budget. Deals and movers are not:
# they are known to hang (fail fast, never retry) and are low priority.
LATE_RETRY_PREFIXES = ("crafting:",)
LATE_RETRY_PAUSE_S = 4.0
LATE_RETRY_BUDGET_S = 75.0


def late_retry_pass(res: dict, task_fns: dict, prefixes: tuple = LATE_RETRY_PREFIXES, pause_s: float = LATE_RETRY_PAUSE_S,
                    budget_s: float = LATE_RETRY_BUDGET_S, clock=time.monotonic, sleep=time.sleep) -> list[str]:
    """Retry (sequentially, after pause_s) every task in task_fns whose key starts with one of prefixes and whose
    result in res is None (failed, or skipped by its deadline). Successful results are written into res. Stops
    starting new retries once budget_s has passed. Returns the keys recovered."""
    keys = sorted(k for k in task_fns if k.startswith(prefixes) and res.get(k) is None)
    recovered: list[str] = []
    t0 = clock()
    for k in keys:
        if clock() - t0 > budget_s:
            log(f"late retry: budget spent, {k} stays on the previous snapshot")
            break
        sleep(pause_s)
        try:
            v = task_fns[k]()
        except Exception as e:  # noqa: BLE001
            log(f"late retry {k} failed ({e})")
            v = None
        if v is not None:
            res[k] = v
            recovered.append(k)
    if keys:
        log(f"late retry pass: {len(recovered)}/{len(keys)} recovered ({', '.join(recovered) or 'none'})")
    return recovered


# --------------------------------------------------------------------------- crafting


def fetch_crafting(profession_id: int) -> list | None:
    data = safe_get(f"/houses/{HOUSE_KEY}/crafting", {"profession": profession_id, "limit": 100}, timeout=CRAFTING_TIMEOUT_S)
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
        "item_class": item.get("item_class"),
        "item_subclass": item.get("item_subclass"),
        "median_unit": cur.get("median_unit"),
        "min_unit": cur.get("min_unit"),
        "quantity": cur.get("quantity"),
        "prev_median_unit": row.get("prev_median_unit"),
        "median_change_pct": row.get("median_change_pct"),
        "sold_per_day": round(sold_per_day(row), 2),
        "market_value": (row.get("stats") or {}).get("market_value"),
    }


def fetch_movers(window: int) -> dict | None:
    data = safe_get(
        f"/houses/{HOUSE_KEY}/movers", {"window": window, "limit": 50}, timeout=LOW_PRIORITY_TIMEOUT_S, retries=0
    )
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
        return out[:15]

    return {
        "window_hours": data.get("window_hours", window),
        "risers": keep(data.get("risers")),
        "fallers": keep(data.get("fallers")),
    }


def fetch_deals() -> list | None:
    data = safe_get(
        f"/houses/{HOUSE_KEY}/deals", {"mode": "market", "limit": 100}, timeout=LOW_PRIORITY_TIMEOUT_S, retries=0
    )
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


# --------------------------------------------------------------------------- expanded market builder


def build_expanded_market(
    tracked_items: list[dict],
    bulk_items: list[dict],
    movers: dict,
    deals: list[dict],
    crafting: dict[str, list],
) -> tuple[list[dict], dict[str, int]]:
    """Combine & deduplicate market scan sources into 150-240 high-value items."""
    by_id: dict[int, dict] = {}
    deal_ids: dict[int, dict] = {}
    mover_24_map: dict[int, float] = {}
    mover_7d_map: dict[int, float] = {}

    for d in deals:
        iid = d.get("item_id")
        if isinstance(iid, int):
            deal_ids[iid] = d

    for m in (movers.get("h24") or {}).get("risers", []) + (movers.get("h24") or {}).get("fallers", []):
        if isinstance(m.get("item_id"), int) and num(m.get("median_change_pct")) is not None:
            mover_24_map[m["item_id"]] = round(float(m["median_change_pct"]), 1)
    for m in (movers.get("d7") or {}).get("risers", []) + (movers.get("d7") or {}).get("fallers", []):
        if isinstance(m.get("item_id"), int) and num(m.get("median_change_pct")) is not None:
            mover_7d_map[m["item_id"]] = round(float(m["median_change_pct"]), 1)

    def slim_row(src: dict, is_tracked: bool = False) -> dict | None:
        iid = src.get("item_id")
        nm = str(src.get("name") or "").strip()
        if not isinstance(iid, int) or not nm:
            return None
        sub = str(src.get("item_subclass") or "").lower()
        if not is_tracked and sub in ("arrow", "bullet", "projectile"):
            return None
        price = num(src.get("price"))
        mv = num(src.get("market_value"))
        if not is_tracked and (price is None or price < 100):  # skip <1s junk
            return None
        spd = num(src.get("sold_per_day"))  # None = unknown (e.g. Battle.net-only rows), never 0
        disc = num(src.get("discount_pct"))
        if disc is None and price and mv and mv > 0:
            disc = round((1.0 - price / mv) * 100.0, 1)
        cat = src.get("category") or classify_item(nm, src.get("item_class"), src.get("item_subclass"))
        return {
            "item_id": iid,
            "name": nm,
            "category": cat,
            "quality": src.get("quality"),
            "item_class": src.get("item_class"),
            "item_subclass": src.get("item_subclass"),
            "price": int(round(price)) if price else None,
            "min_unit": int(round(num(src.get("min_unit")))) if num(src.get("min_unit")) else None,
            "p10_unit": int(round(num(src.get("p10_unit")))) if num(src.get("p10_unit")) else None,
            "median_unit": int(round(num(src.get("median_unit")))) if num(src.get("median_unit")) else None,
            "market_value": int(round(mv)) if mv else None,
            "sold_per_day": round(float(spd), 2) if spd is not None else None,
            "quantity": src.get("quantity"),
            "listings": src.get("listings"),
            "trend_pct": round(float(src["trend_pct"]), 1) if num(src.get("trend_pct")) is not None else None,
            "discount_pct": round(float(disc), 1) if disc is not None else None,
            "change_24h_pct": mover_24_map.get(iid) if iid in mover_24_map else (
                round(float(src["median_change_pct"]), 1) if num(src.get("median_change_pct")) is not None else None
            ),
            "change_7d_pct": mover_7d_map.get(iid) if iid in mover_7d_map else (
                round(float(src["change_7d_pct"]), 1) if num(src.get("change_7d_pct")) is not None else None
            ),
            "in_deals": iid in deal_ids,
            "in_movers": (iid in mover_24_map) or (iid in mover_7d_map),
            "is_tracked": is_tracked,
        }

    # Priority 1: tracked items
    for it in tracked_items:
        r = slim_row(it, is_tracked=True)
        if r:
            by_id[r["item_id"]] = r

    # Priority 2: bulk market scan items
    for it in bulk_items:
        r = slim_row(it, is_tracked=False)
        if r and r["item_id"] not in by_id:
            by_id[r["item_id"]] = r

    # Priority 3: deals & movers (fill gaps)
    for d in deals:
        iid = d.get("item_id")
        if isinstance(iid, int) and iid not in by_id:
            r = slim_row(
                {
                    "item_id": iid,
                    "name": d.get("name"),
                    "quality": d.get("quality"),
                    "price": d.get("unit_buyout"),
                    "min_unit": d.get("unit_buyout"),
                    "market_value": d.get("market_value"),
                    "sold_per_day": d.get("sold_per_day"),
                    "quantity": d.get("quantity"),
                    "discount_pct": d.get("discount_pct"),
                },
                is_tracked=False,
            )
            if r:
                by_id[iid] = r

    for m in (movers.get("d7") or {}).get("risers", []) + (movers.get("d7") or {}).get("fallers", []) + (
        movers.get("h24") or {}
    ).get("risers", []) + (movers.get("h24") or {}).get("fallers", []):
        iid = m.get("item_id")
        if isinstance(iid, int) and iid not in by_id:
            r = slim_row(
                {
                    "item_id": iid,
                    "name": m.get("name"),
                    "quality": m.get("quality"),
                    "item_class": m.get("item_class"),
                    "item_subclass": m.get("item_subclass"),
                    "price": m.get("median_unit") or m.get("min_unit"),
                    "min_unit": m.get("min_unit"),
                    "median_unit": m.get("median_unit"),
                    "market_value": m.get("market_value"),
                    "sold_per_day": m.get("sold_per_day"),
                    "quantity": m.get("quantity"),
                    "median_change_pct": m.get("median_change_pct"),
                },
                is_tracked=False,
            )
            if r:
                by_id[iid] = r

    # Priority 4: top crafting products & reagents across all scanned professions
    for prof_rows in crafting.values():
        if not isinstance(prof_rows, list):
            continue
        for c in prof_rows[:30]:
            item = c.get("item") or {}
            iid = item.get("item_id")
            if isinstance(iid, int) and iid not in by_id and (num(c.get("sold_per_day")) or 0) >= 3:
                r = slim_row(
                    {
                        "item_id": iid,
                        "name": item.get("name"),
                        "quality": item.get("quality"),
                        "price": c.get("unit_value"),
                        "market_value": c.get("unit_value"),
                        "sold_per_day": c.get("sold_per_day"),
                    },
                    is_tracked=False,
                )
                if r:
                    by_id[iid] = r

    def _liquidity_key(r: dict) -> tuple:
        # Known sold/day first (highest first), then Battle.net-only rows by listed quantity
        spd_v = r.get("sold_per_day")
        return (1 if spd_v is not None else 0, spd_v or 0, num(r.get("quantity")) or 0)

    # Balanced selection up to MAX_EXPANDED_ITEMS: keep all tracked, deals, movers first,
    # then top liquid representatives per category, then highest sold_per_day overall.
    selected: dict[int, dict] = {}
    for iid, r in by_id.items():
        if r["is_tracked"] or r["in_deals"] or r["in_movers"]:
            selected[iid] = r

    cats = ("consumables", "enchanting", "elementals", "metals", "cloth_leather", "herbs", "event_mats", "recipes", "other")
    per_cat_quota = 22
    for cat in cats:
        pool = [r for iid, r in by_id.items() if iid not in selected and r["category"] == cat]
        pool.sort(key=_liquidity_key, reverse=True)
        for r in pool[:per_cat_quota]:
            if len(selected) >= MAX_EXPANDED_ITEMS:
                break
            selected[r["item_id"]] = r

    remaining = [r for iid, r in by_id.items() if iid not in selected]
    remaining.sort(key=_liquidity_key, reverse=True)
    for r in remaining:
        if len(selected) >= MAX_EXPANDED_ITEMS:
            break
        selected[r["item_id"]] = r

    items_out = sorted(
        selected.values(),
        key=lambda x: (1 if x["is_tracked"] else 0, 1 if x["in_deals"] else 0, x["sold_per_day"] or 0),
        reverse=True,
    )
    cat_counts: dict[str, int] = {}
    for r in items_out:
        c = r["category"]
        cat_counts[c] = cat_counts.get(c, 0) + 1
    return items_out, dict(sorted(cat_counts.items(), key=lambda x: x[1], reverse=True))


def _fallback_agg_from_forever_ah(expanded_market: list[dict], tracked_items: list[dict]) -> dict[int, dict]:
    """Map Forever AH expanded_market/tracked_items rows into aggregated shape for overnight fallback."""
    agg: dict[int, dict] = {}
    for row in list(expanded_market or []) + list(tracked_items or []):
        if not isinstance(row, dict):
            continue
        iid = row.get("item_id")
        if not isinstance(iid, int) or iid <= 0 or iid in agg:
            continue
        min_b = num(row.get("bnet_min_buyout")) or num(row.get("min_unit")) or num(row.get("price"))
        med = num(row.get("bnet_median")) or num(row.get("median_unit")) or num(row.get("market_value"))
        if not min_b or min_b <= 0 or not med or med <= 0:
            continue
        p10 = num(row.get("p10_unit")) or num(row.get("price")) or min_b
        p25_est = max(p10, (p10 + med) / 2.0) if med >= p10 else med
        qty = int(row.get("bnet_qty") or row.get("quantity") or 0)
        aucs = int(row.get("bnet_auctions") or row.get("listings") or 0)
        q5_raw = row.get("bnet_qty_within_5pct")
        qty_5 = int(q5_raw) if isinstance(q5_raw, (int, float)) else min(qty, max(1, int(qty * 0.10))) if qty > 0 else 0
        cat = str(row.get("category") or "other").lower()
        cls = str(row.get("item_class") or "").lower()
        is_comm = cat in bnet_ah.OVERNIGHT_LIQUID_CATEGORIES and cls not in (
            "weapon", "armor", "recipe", "quiver", "container", "miscellaneous"
        )
        agg[iid] = {
            "item_id": iid,
            "name": row.get("name"),
            "category": cat,
            "vendor_sell": row.get("vendor_sell"),
            "sold_per_day": row.get("sold_per_day"),
            "is_commodity": is_comm,
            "min_buyout": int(round(min_b)),
            "p10": int(round(p10)),
            "p25": int(round(p25_est)),
            "median": int(round(med)),
            "total_qty": qty,
            "auction_count": aucs,
            "buyout_auction_count": aucs,
            "qty_within_5pct": qty_5,
            "total_value_copper": int(round(med * max(1, qty))),
        }
    return agg


# --------------------------------------------------------------------------- candidate-aware hourly selection


def _row_id(row) -> int | None:
    iid = row.get("item_id") if isinstance(row, dict) else None
    return iid if isinstance(iid, int) and not isinstance(iid, bool) and iid > 0 else None


def screen_candidate_ids(overnight: dict | None, full_ah: dict | None, limit: int = MARKET_LOOKUP_MAX_IDS, exclude=()) -> list[int]:
    """Item ids that feed the overnight & full-AH screeners (to price via /market?ids=)."""
    out: list[int] = []
    seen = set(exclude)
    oc = (overnight or {}).get("candidates") or []
    fa = full_ah or {}
    sources = [
        oc,
        fa.get("high_velocity_flips") or [],
        fa.get("underpriced_snipes") or [],
        fa.get("thin_supply_resets") or [],
    ]
    # Round-robin so every screener gets coverage before any one of them fills the cap
    max_len = max((len(x) for x in sources), default=0)
    for i in range(max_len):
        for src in sources:
            if i < len(src):
                iid = _row_id(src[i])
                if iid is not None and iid not in seen:
                    seen.add(iid)
                    out.append(iid)
                    if len(out) >= limit:
                        return out
    return out


def select_hourly_candidates(
    overnight: dict | None,
    full_ah: dict | None,
    tracked_priority: list[int],
    cap: int = HOURLY_MAX_ITEMS,
    screen_slots: int = HOURLY_SCREEN_SLOTS,
    flip_slots: int = HOURLY_FLIP_SLOTS,
    exclude=(),
    priority_ids=(),
    priority_slots: int = 0,
) -> list[int]:
    """Choose items for 14d hourly histories: overnight candidates (by score), top high-velocity flips and
    up to `priority_slots` priority items (Shadow Priest raid consumables) inside the screen slots, then
    core tracked items, then the remaining priority items to fill the cap. `exclude` (already fetched or
    covered by a fresh cached metric) is applied before the quotas, so no slot is wasted on it."""
    picked: list[int] = []
    seen = set(exclude)

    def ok(iid) -> bool:
        return isinstance(iid, int) and not isinstance(iid, bool) and iid > 0 and iid not in seen

    def add(iid) -> bool:
        if ok(iid) and len(picked) < cap:
            seen.add(iid)
            picked.append(iid)
            return True
        return False

    cands = [c for c in ((overnight or {}).get("candidates") or []) if _row_id(c) is not None]
    cands.sort(key=lambda c: (c.get("score") or 0, c.get("est_net_profit_g") or 0), reverse=True)
    flips = [f["item_id"] for f in ((full_ah or {}).get("high_velocity_flips") or []) if _row_id(f) is not None]
    prio = list(dict.fromkeys(i for i in priority_ids if ok(i)))
    screen_slots = min(screen_slots, cap)
    prio_quota = min(max(0, int(priority_slots)), len(prio), screen_slots)
    flip_quota = min(flip_slots, len({i for i in flips if ok(i)}), screen_slots - prio_quota)
    overnight_quota = screen_slots - flip_quota - prio_quota

    n = 0
    for c in cands:
        if n >= overnight_quota:
            break
        n += add(c["item_id"])
    for iid in flips:
        if len(picked) >= screen_slots - prio_quota:
            break
        add(iid)
    for iid in prio[:prio_quota]:
        add(iid)
    for c in cands:  # unused flip/priority slots go back to overnight candidates
        if len(picked) >= screen_slots:
            break
        add(c["item_id"])
    for iid in tracked_priority:
        add(iid)
    for iid in prio:
        add(iid)
    return picked


def _age_hours(ts, now: datetime) -> float | None:
    dt = parse_ts(ts)
    return (now - dt).total_seconds() / 3600.0 if dt else None


def load_hourly_cache(prev: dict, now: datetime, max_age_h: float = HOURLY_REUSE_MAX_H) -> dict[int, dict]:
    """Hourly cycle metrics from the previous latest.json that may be reused this run: {item_id: metric}.

    A metric's age is its own `fetched_at` (Wave 5+) or the previous run's generated_at_utc (older snapshots:
    those metrics were fetched during that run). Metrics the previous run itself only carried over as a stale
    fallback, daily-resolution metrics, and anything older than `max_age_h` are never reused."""
    prev_cycles = prev.get("cycle_metrics") if isinstance(prev.get("cycle_metrics"), dict) else {}
    prev_gen = prev.get("generated_at_utc")
    stale_keys = {s.split(".", 1)[1] for s in (prev.get("stale_sections") or []) if str(s).startswith("cycle_metrics.")}
    stale_ids = {TRACKED[k][0] for k in stale_keys if k in TRACKED}
    out: dict[int, dict] = {}
    for key, cm in prev_cycles.items():
        if not (str(key).isdigit() and isinstance(cm, dict) and cm.get("resolution") == "hour" and cm.get("ct_windows")):
            continue
        iid = int(key)
        if iid in stale_ids and not cm.get("fetched_at"):
            continue
        fetched = cm.get("fetched_at") or prev_gen
        age = _age_hours(fetched, now)
        if age is None or age < -0.1 or age >= max_age_h:
            continue
        out[iid] = dict(cm, fetched_at=parse_ts(fetched).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return out


def staleness_order(ids, cache: dict[int, dict], now: datetime) -> list[int]:
    """Uncached items first (in the given order), then cached ones oldest fetch first."""
    ids = list(dict.fromkeys(ids))
    uncached = [i for i in ids if i not in cache]
    cached = sorted((i for i in ids if i in cache), key=lambda i: -(_age_hours(cache[i].get("fetched_at"), now) or 0.0))
    return uncached + cached


def fresh_cached_ids(cache: dict[int, dict], now: datetime, refresh_age_h: float = HOURLY_REFRESH_AGE_H) -> set[int]:
    """Cached hourly metrics young enough that this run does not refetch them."""
    ages = {i: _age_hours(cm.get("fetched_at"), now) for i, cm in cache.items()}
    return {i for i, age in ages.items() if age is not None and age < refresh_age_h}


def merge_cached_hourly(cycle_metrics: dict, cache: dict[int, dict], item_meta, now: datetime, replace_ids=()) -> list[int]:
    """Add cached hourly metrics for items without a fresh hourly metric this run (a fresh daily-resolution
    metric is replaced: only hourly data carries the CT intraday windows). `replace_ids` are items whose current
    entry is only the previous snapshot's copy after a failed refetch (compute_all_cycle_metrics' reused ids):
    that copy may still say source=forever_ah_hourly, so it is always replaced by the marked cached metric. Each reused metric keeps its
    `fetched_at`, gets `source` = cached and its `cache_age_h`; name/category/sold-per-day follow this run's
    rows when known. Returns the item ids reused."""
    used: list[int] = []
    replace_set = set(replace_ids)
    for iid in sorted(cache):
        cur = cycle_metrics.get(str(iid))
        fresh_hourly = isinstance(cur, dict) and cur.get("resolution") == "hour" and cur.get("source") != HOURLY_CACHED_SOURCE
        if fresh_hourly and iid not in replace_set:
            continue
        cm = dict(cache[iid])
        name, cat, spd_v = item_meta(iid)
        if name and not str(name).startswith("Item "):
            cm["name"] = name
        if cat:
            cm["category"] = cat
        if spd_v is not None:
            cm["est_daily_volume"] = round(float(spd_v), 2)
        cm["source"] = HOURLY_CACHED_SOURCE
        cm["cache_age_h"] = round(_age_hours(cm.get("fetched_at"), now) or 0.0, 1)
        cycle_metrics[str(iid)] = cm
        used.append(iid)
    return used


def observed_raid_ids(bnet_agg: dict, prev: dict) -> list[int]:
    """Shadow Priest raid consumables seen on this AH: in this run's Battle.net scan, else (Forever AH-only
    mode) with a quant record in the previous snapshot. In quant_engine.RAID_CONSUMABLES order."""
    prev_items = ((prev.get("quant") or {}).get("items") or {}) if isinstance(prev.get("quant"), dict) else {}
    out = []
    for iid, _name, _role in quant_engine.RAID_CONSUMABLES:
        if (bnet_agg and (iid in bnet_agg or str(iid) in bnet_agg)) or (not bnet_agg and str(iid) in prev_items):
            out.append(iid)
    return out


def run_snapshot_focus_ids(prev: dict, tracked_ids: list[int]) -> set[int]:
    """Items always kept in per-run history snapshots even when below the liquid-universe filter:
    tracked items plus everything the previous run surfaced (quant items, overnight, full-AH signals)."""
    ids = {int(i) for i in tracked_ids}
    ids.update(int(k) for k in ((prev.get("quant") or {}).get("items") or {}) if str(k).isdigit())
    for c in (prev.get("overnight_candidates") or {}).get("candidates") or []:
        if isinstance(c, dict) and isinstance(c.get("item_id"), int):
            ids.add(c["item_id"])
    fah = prev.get("full_ah") or {}
    for bucket in quant_engine.FLIP_BUCKETS:
        for r in (fah.get(bucket) or []) if isinstance(fah, dict) else []:
            if isinstance(r, dict) and isinstance(r.get("item_id"), int):
                ids.add(r["item_id"])
    return ids


def build_fah_lookup(*groups: list[dict]) -> dict[int, dict]:
    """Merge Forever AH row groups by item_id; later groups override non-null fields."""
    out: dict[int, dict] = {}
    for grp in groups:
        for it in grp or []:
            iid = _row_id(it)
            if iid is None:
                continue
            if iid in out:
                merged = dict(out[iid])
                for k, v in it.items():
                    if v is not None or k not in merged:
                        merged[k] = v
                out[iid] = merged
            else:
                out[iid] = dict(it)
    return out


def run_overnight_screen(
    bnet_agg: dict[int, dict],
    full_hist: dict,
    catalog: dict,
    fah_lookup: dict[int, dict],
    cycle_metrics: dict,
    now_ct: datetime,
    expanded_market: list[dict],
    tracked_items: list[dict],
    max_candidates: int = 15,
) -> dict:
    if bnet_agg:
        res = bnet_ah.screen_overnight_candidates(
            bnet_agg, full_hist, catalog,
            forever_ah_by_id=fah_lookup, cycle_metrics=cycle_metrics,
            now_ct=now_ct, bankroll_g=250.0, max_candidates=max_candidates,
        )
        res.setdefault("stats", {})["source_mode"] = "bnet_full_ah"
    else:
        fb_agg = _fallback_agg_from_forever_ah(expanded_market, tracked_items)
        res = bnet_ah.screen_overnight_candidates(
            fb_agg, {}, {},
            forever_ah_by_id=fah_lookup, cycle_metrics=cycle_metrics,
            now_ct=now_ct, bankroll_g=250.0, max_candidates=max_candidates,
        )
        res.setdefault("stats", {})["source_mode"] = "forever_ah_fallback"
    return res


def compute_all_cycle_metrics(
    item_meta: dict[int, tuple[str, str, float | None]],
    daily_raw: dict[int, list | None],
    hourly_raw: dict[int, list | None],
    prev_cycles: dict,
) -> tuple[dict[str, dict], list[int]]:
    """Cycle metrics for every item with a daily and/or hourly history attempt.

    Returns (cycle_metrics, ids_reused_from_previous_snapshot)."""
    out: dict[str, dict] = {}
    reused: list[int] = []
    for iid in list(dict.fromkeys(list(daily_raw) + list(hourly_raw))):
        name, cat, spd_v = item_meta.get(iid) or (f"Item {iid}", "other", None)
        cm = compute_cycle_metrics(
            iid, name, cat, spd_v, hourly_points=hourly_raw.get(iid), daily_points=daily_raw.get(iid)
        )
        if cm:
            out[str(iid)] = cm
        elif isinstance(prev_cycles.get(str(iid)), dict):
            out[str(iid)] = prev_cycles[str(iid)]
            reused.append(iid)
    return out, reused


def cycle_coverage_stats(overnight: dict, cycle_metrics: dict) -> dict:
    """Cycle coverage of the *returned* overnight candidates (with_cycle_metrics_count counts the whole pool
    of candidates found, which is larger than the returned list)."""
    rows = [c for c in (overnight.get("candidates") or []) if isinstance(c, dict)]
    cms = [cycle_metrics.get(str(c.get("item_id"))) for c in rows]
    return {
        "with_cycle_metrics_returned": sum(1 for cm in cms if isinstance(cm, dict)),
        "with_hourly_cycle_returned": sum(1 for cm in cms if isinstance(cm, dict) and cm.get("resolution") == "hour"),
        "with_cached_hourly_returned": sum(1 for cm in cms if isinstance(cm, dict) and cm.get("source") == HOURLY_CACHED_SOURCE),
    }


def _empty_overnight(now_ct_dt: datetime, reason: str) -> dict:
    return {
        "generated_at_ct": now_ct_dt.strftime("%Y-%m-%d %H:%M %Z"),
        "buy_window_ct": bnet_ah.OVERNIGHT_BUY_WINDOW_CT,
        "sell_window_ct": bnet_ah.OVERNIGHT_SELL_WINDOW_DEFAULT_CT,
        "bankroll_g": 250,
        "candidates": [],
        "rejected": [],
        "stats": {
            "items_screened": 0,
            "candidates_found": 0,
            "candidates_returned": 0,
            "history_days_count": 0,
            "overnight_allocation_g": round(250.0 * bnet_ah.OVERNIGHT_ALLOCATION_PCT, 2),
            "error": reason,
        },
    }


# --------------------------------------------------------------------------- main


class PhaseTimer:
    def __init__(self) -> None:
        self.durations: dict[str, float] = {}
        self._lock = threading.Lock()

    def run(self, name: str, fn, *args, **kwargs):
        t0 = time.monotonic()
        try:
            return fn(*args, **kwargs)
        finally:
            self.record(name, time.monotonic() - t0)

    def record(self, name: str, seconds: float) -> None:
        with self._lock:
            self.durations[name] = round(self.durations.get(name, 0.0) + seconds, 1)
        log(f"[phase] {name}: {seconds:.1f}s")


def main() -> int:
    run_start = time.monotonic()
    timer = PhaseTimer()
    GATE.reset()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    now_ct_dt = now.astimezone(CT)
    prev = load_json(OUT_PATH, {})
    stale: list[str] = []
    scan_sources: list[str] = []

    def keep_prev(fresh, section: str, prev_value):
        if fresh is not None:
            return fresh
        stale.append(section)
        log(f"WARN using previous snapshot for {section}")
        return prev_value

    extras = resolve_extra_items()
    id_to_key = {iid: key for key, (iid, _name) in TRACKED.items()}
    for name, iid in extras.items():
        id_to_key.setdefault(iid, name.lower().replace(" ", "_"))
    tracked_ids = list(id_to_key)
    core_ids = [TRACKED[k][0] for k in HISTORY_KEYS]
    prev_cycles = prev.get("cycle_metrics") or {}
    hourly_cache = load_hourly_cache(prev, now)
    hourly_fresh = fresh_cached_ids(hourly_cache, now)
    cached_cycles = {str(i): cm for i, cm in hourly_cache.items()}
    prev_history = prev.get("history") or {}
    prev_fah = build_fah_lookup(prev.get("tracked_items") or [], prev.get("expanded_market") or [])
    run_focus_ids = run_snapshot_focus_ids(prev, tracked_ids)

    # Full Forever AH daily history (data/fah_history.json.gz, created by scripts/backfill_fah_history.py): a few
    # history requests per run (oldest fetch first, picks/overnight/watchlist/trap audit first, never-backfilled
    # items first) overlap the batch; nothing happens until the file exists. Failures never break the run.
    fah_hist_path = DATA_DIR / fah_history.HISTORY_NAME
    fah_hist = None
    fah_hist_plan: list[tuple[int, datetime, bool]] = []
    try:
        fah_hist = fah_history.load(fah_hist_path)
        if fah_hist is not None:
            pri_ids, other_ids = fah_history.universe(
                prev, load_json(DATA_DIR / "gemini_analysis.json", {}), load_json(DATA_DIR / "drawer_history.json", {}))
            fah_hist_plan = fah_history.plan_topup(fah_hist, pri_ids, other_ids, now)
            log(f"fah history: {fah_history.summary(fah_hist)}; top-up plan {len(fah_hist_plan)} request(s) "
                f"({sum(1 for p in fah_hist_plan if p[2])} full backfills) for {len(pri_ids)} priority + {len(other_ids)} other items")
        else:
            log(f"fah history: data/{fah_history.HISTORY_NAME} not found (run scripts/backfill_fah_history.py); no top-ups")
    except Exception as e:  # noqa: BLE001
        log(f"WARN fah history unavailable ({e}); no top-ups this run")
        fah_hist, fah_hist_plan = None, []

    def _fah_hist_task(iid: int, from_dt: datetime):
        # no retry: the next run rotates back to this item; the gate keeps the shared pacing
        return lambda: safe_get(f"/houses/{HOUSE_KEY}/items/{iid}/history", fah_history.fetch_params(from_dt, now),
                                default=None, retries=0)

    # ---- Phase 1: Battle.net 100% full-AH scan FIRST (seconds) as the data backbone
    bnet_client_id = os.environ.get("BNET_CLIENT_ID", "").strip()
    bnet_client_secret = os.environ.get("BNET_CLIENT_SECRET", "").strip()
    bnet_secrets = (bnet_client_id, bnet_client_secret)
    data_source_mode = "forever_ah_v2"
    full_ah_summary: dict = {
        "enabled": False,
        "mode": "forever_ah_v2",
        "note": "Set BNET_CLIENT_ID and BNET_CLIENT_SECRET to enable 100% full-AH Blizzard Battle.net bulk scanning.",
    }
    bnet_agg: dict[int, dict] = {}
    bnet_res: dict = {}
    bnet_stats: dict = {}
    full_hist: dict = {}
    catalog: dict = {}

    def _bnet_scan() -> None:
        nonlocal bnet_agg, bnet_res, bnet_stats, full_hist, catalog
        log("starting Blizzard Battle.net 100% full-AH bulk scan (us-111)...")
        res = bnet_ah.fetch_full_ah(bnet_client_id, bnet_client_secret, house_id=111, region="us")
        reg_aucs = res.pop("regular_auctions", [])
        comm_aucs = res.pop("commodity_auctions", [])
        agg = bnet_ah.aggregate_auctions(reg_aucs, comm_aucs)
        stats = bnet_ah.summarize_auction_counts(reg_aucs, comm_aucs, agg)
        del reg_aucs, comm_aucs
        hist = bnet_ah.update_full_ah_history(
            bnet_ah.load_full_ah_history(),
            agg,
            snapshot_date=now.strftime("%Y-%m-%d"),
            house_id=res.get("house_id", 111),
            region=res.get("region", "us"),
            run_ts=now,
            run_focus_ids=run_focus_ids,
        )
        gz_bytes = bnet_ah.save_full_ah_history(hist)
        log(
            f"full_ah_history.json.gz saved: {gz_bytes // 1024} KB "
            f"({len(hist.get('dates') or [])}d, {len(hist.get('items') or {}):,} items, "
            f"{len(hist.get('runs') or [])} run snapshots)"
        )
        bnet_agg, bnet_res, bnet_stats, full_hist = agg, res, stats, hist
        catalog = bnet_ah.load_item_catalog()

    # Forever AH requests that need nothing from Battle.net start now and overlap the ~4.5s scan; the held
    # runner keeps its workers alive until the screen-dependent tasks are added below (same politeness gate)
    early_ctx: dict = {"on_done": None}

    def _dispatch_done(key, value, r) -> None:
        if early_ctx["on_done"] is not None:
            early_ctx["on_done"](key, value, r)

    runner = PriorityRunner(workers=FAH_WORKERS, slow_workers=SLOW_LANE_WORKERS, on_done=_dispatch_done)
    early_specs = [
        ("market:tracked", lambda: fetch_market(id_to_key), TIER_ESSENTIAL, "main"),
        ("crafting:alchemy", lambda: fetch_crafting(CRAFTING_PROFESSIONS["alchemy"]), TIER_ESSENTIAL, "main"),
        ("crafting:tailoring", lambda: fetch_crafting(CRAFTING_PROFESSIONS["tailoring"]), TIER_ESSENTIAL, "main"),
        ("deals", fetch_deals, TIER_LOW, "slow"),
    ]
    # The 4th main worker is idle during the Battle.net scan: the first full-history top-up(s) use it
    fah_hist_early = fah_hist_plan[: fah_history.TOPUP_HEAD_START_MAX]
    early_specs += [(f"fahhist:{iid}", _fah_hist_task(iid, f), TIER_FAH_HISTORY, "main") for iid, f, _full in fah_hist_early]
    early_keys = {k for k, *_r in early_specs}
    hist_early_deadline = time.monotonic() + fah_history.TOPUP_DEADLINE_S
    for key, fn, tier, lane in early_specs:
        runner.add(key, fn, tier, lane=lane, deadline=hist_early_deadline if tier == TIER_FAH_HISTORY else None)
    fah_start = time.monotonic()
    runner.hold()
    runner.start()

    if bnet_client_id and bnet_client_secret:
        try:
            timer.run("bnet_full_ah_scan", _bnet_scan)
            data_source_mode = "bnet_full_ah_hybrid"
        except Exception as e:  # noqa: BLE001
            reason = bnet_ah.sanitize_error(e, bnet_secrets)
            log(f"WARN Battle.net full-AH failed ({reason}); falling back to Forever AH v2 scan")
            bnet_agg, full_hist, catalog = {}, {}, {}
            full_ah_summary = {"enabled": False, "mode": "forever_ah_v2", "fallback_reason": reason}
            stale.append("bnet_full_ah")
    else:
        log("BNET_CLIENT_ID/BNET_CLIENT_SECRET not set; running Forever AH v2 240-item scan")
    bnet_ok = bool(bnet_agg)
    raid_ids = observed_raid_ids(bnet_agg, prev)
    raid_set = set(raid_ids)
    tracked_order = staleness_order(core_ids, hourly_cache, now)
    raid_order = staleness_order(raid_ids, hourly_cache, now)
    log(
        f"hourly cache: {len(hourly_cache)} metric(s) reusable (<{HOURLY_REUSE_MAX_H:.0f}h), {len(hourly_fresh)} fresh "
        f"(<{HOURLY_REFRESH_AGE_H:.0f}h, not refetched); raid consumables observed: {len(raid_ids)}/{len(quant_engine.RAID_CONSUMABLES)}"
    )

    # ---- Phase 2: preliminary in-process screen (Battle.net + previous-snapshot sold/day + cached hourly cycles)
    prelim_overnight: dict = {}
    prelim_full_ah: dict = {}
    market_lookup_ids: list[int] = []
    prelim_hourly_ids: list[int] = []
    if bnet_ok:
        t0 = time.monotonic()
        try:
            prelim_full_ah = bnet_ah.scan_full_ah_opportunities(
                bnet_agg, full_hist, catalog, meta=bnet_res, ah_stats=bnet_stats, forever_ah_by_id=prev_fah
            )
            prelim_overnight = bnet_ah.screen_overnight_candidates(
                bnet_agg, full_hist, catalog, forever_ah_by_id=prev_fah, cycle_metrics=cached_cycles,
                now_ct=now_ct_dt, bankroll_g=250.0, max_candidates=SCREEN_POOL_SIZE,
            )
            market_lookup_ids = screen_candidate_ids(prelim_overnight, prelim_full_ah, exclude=set(tracked_ids))
            prelim_hourly_ids = select_hourly_candidates(
                prelim_overnight, prelim_full_ah, tracked_order, exclude=hourly_fresh,
                priority_ids=raid_order, priority_slots=HOURLY_RAID_SLOTS,
            )
            log(
                f"preliminary screen: {len(prelim_overnight.get('candidates') or [])} overnight, "
                f"{len(prelim_full_ah.get('high_velocity_flips') or [])} flips -> "
                f"{len(market_lookup_ids)} market lookups, {len(prelim_hourly_ids)} hourly histories"
            )
        except Exception as e:  # noqa: BLE001
            log(f"WARN preliminary screen failed ({bnet_ah.sanitize_error(e, bnet_secrets)}); hourly = raid + core tracked only")
            prelim_hourly_ids = [i for i in dict.fromkeys(raid_order + tracked_order) if i not in hourly_fresh][:HOURLY_MAX_ITEMS]
        timer.record("preliminary_screen", time.monotonic() - t0)

    # ---- Phase 3: one polite concurrent Forever AH batch (strict tiers, isolated slow lane)
    early_started = len(runner.started)
    # Deadlines and budgets count from here (after the Battle.net scan, as in Wave 4): a slow Blizzard scan must
    # not eat the batch window and make it skip hourly/daily tasks; the early head start is pure gain.
    batch_anchor = time.monotonic()
    total_budget = FAH_TOTAL_BUDGET_S if bnet_ok else FAH_TOTAL_BUDGET_V2_S
    tier_deadline = {t: batch_anchor + d for t, d in FAH_DEADLINES_S["bnet" if bnet_ok else "v2"].items()}
    tier_deadline[TIER_FAH_HISTORY] = batch_anchor + fah_history.TOPUP_DEADLINE_S
    market_chunks = [
        market_lookup_ids[i : i + MARKET_IDS_CHUNK] for i in range(0, len(market_lookup_ids), MARKET_IDS_CHUNK)
    ]
    market_keys = {"market:tracked"} | {f"market:candidates{n}" for n in range(len(market_chunks))}
    # Raid consumables (incl. the two tracked caster flasks) run at candidate priority; other tracked items last
    hourly_screen_ids = [i for i in prelim_hourly_ids if i not in core_ids or i in raid_set]
    hourly_core_ids = [i for i in prelim_hourly_ids if i in core_ids and i not in raid_set]
    mid_topup_ids: list[int] = []
    mid_state: dict = {"waiting": None, "rows": {}, "fired": False}
    mid_lock = threading.Lock()

    def _hourly_task(iid: int):
        return lambda: fetch_history_raw(iid, "hour", 14)

    def _mid_topup(runner: PriorityRunner) -> None:
        """Re-screen with fresh Forever AH sold/day as soon as the market lookups land and queue
        hourly histories for new candidates inside this batch (no extra sequential round)."""
        t_mid = time.monotonic()
        rows = mid_state["rows"]
        fresh = list((rows.get("market:tracked") or ([], {}))[0])
        for n in range(len(market_chunks)):
            fresh.extend(rows.get(f"market:candidates{n}") or [])
        lookup = build_fah_lookup(list(prev_fah.values()), fresh)
        mid_full = bnet_ah.scan_full_ah_opportunities(
            bnet_agg, full_hist, catalog, meta=bnet_res, ah_stats=bnet_stats, forever_ah_by_id=lookup
        )
        mid_overnight = bnet_ah.screen_overnight_candidates(
            bnet_agg, full_hist, catalog, forever_ah_by_id=lookup, cycle_metrics=cached_cycles,
            now_ct=now_ct_dt, bankroll_g=250.0, max_candidates=SCREEN_POOL_SIZE,
        )
        ids = select_hourly_candidates(
            mid_overnight, mid_full, [], cap=HOURLY_MID_TOPUP_MAX, screen_slots=HOURLY_MID_TOPUP_MAX,
            exclude=set(prelim_hourly_ids) | set(hourly_cache),
        )
        for iid in ids:
            mid_topup_ids.append(iid)
            runner.add(f"hourly:{iid}", _hourly_task(iid), TIER_HOURLY, deadline=tier_deadline[TIER_HOURLY])
        timer.record("mid_batch_rescreen", time.monotonic() - t_mid)
        log(f"mid-batch re-screen: +{len(ids)} hourly histories queued for fresh candidates")

    def _on_done(key, value, runner: PriorityRunner) -> None:
        if not bnet_ok or key not in market_keys:
            return
        with mid_lock:
            mid_state["rows"][key] = value
            if mid_state["waiting"] is None:
                return  # landed before the plan below was known; picked up there
            mid_state["waiting"].discard(key)
            ready = not mid_state["waiting"] and not mid_state["fired"]
            mid_state["fired"] = mid_state["fired"] or ready
        if ready:
            _mid_topup(runner)

    # Daily histories: cached per item, refreshed once per UTC day (see daily_refresh_plan)
    daily_cache_path = DATA_DIR / DAILY_CACHE_NAME
    daily_cache = load_daily_cache(daily_cache_path)
    daily_due = daily_refresh_plan(daily_cache, core_ids, now)
    # Movers: Battle.net snapshots when earlier runs left a baseline; Forever AH only for uncovered windows
    mover_base = bnet_mover_baselines(full_hist, now) if bnet_ok else {"h24": None, "d7": None}
    fah_mover_windows = [w for w, k in ((24, "h24"), (168, "d7")) if mover_base.get(k) is None]
    log(
        f"daily histories: {len(daily_due)}/{len(core_ids)} due (cache {len(daily_cache['items'])} items); "
        f"movers: " + ", ".join(f"{k}={'bnet ' + b['label'] if b else 'forever_ah'}" for k, b in mover_base.items())
    )

    task_fns = {
        "market:tracked": lambda: fetch_market(id_to_key),
        "deals": fetch_deals,
        "movers:h24": lambda: fetch_movers(24),
        "movers:d7": lambda: fetch_movers(168),
    }
    for n, chunk in enumerate(market_chunks):
        task_fns[f"market:candidates{n}"] = lambda c=chunk: fetch_market_rows(c)
    for label, params in BULK_MARKET_QUERIES:
        task_fns[f"bulk:{label}"] = lambda lb=label, pr=params: fetch_bulk_market_page(lb, pr)
    for prof_name, prof_id in CRAFTING_PROFESSIONS.items():
        task_fns[f"crafting:{prof_name}"] = lambda pid=prof_id: fetch_crafting(pid)
    for iid in set(hourly_screen_ids) | set(hourly_core_ids):
        task_fns[f"hourly:{iid}"] = _hourly_task(iid)
    for iid in daily_due:
        task_fns[f"daily:{iid}"] = lambda i=iid: fetch_history_raw(i, "day", 30)
    for iid, f, _full in fah_hist_plan:
        task_fns[f"fahhist:{iid}"] = _fah_hist_task(iid, f)

    # Market rows that landed during the Battle.net scan count towards the mid-batch re-screen trigger
    early_ctx["on_done"] = _on_done
    with runner._cv:
        done_early = {k: runner.results[k] for k in market_keys if k in runner.results}
    fire_now = False
    with mid_lock:
        for k, v in done_early.items():
            mid_state["rows"].setdefault(k, v)
        mid_state["waiting"] = set(market_keys) - set(mid_state["rows"])
        if bnet_ok and not mid_state["waiting"] and not mid_state["fired"]:
            mid_state["fired"] = fire_now = True
    n_tasks = len(early_keys)
    for key, tier, lane in plan_fah_batch(
        bnet_ok=bnet_ok, n_market_chunks=len(market_chunks), hourly_screen_ids=hourly_screen_ids,
        daily_ids=daily_due, hourly_core_ids=hourly_core_ids, mover_windows=fah_mover_windows,
        fah_history_ids=[iid for iid, _f, _full in fah_hist_plan],
    ):
        if key in early_keys:
            continue
        # essential tier has no deadline (the run aborts without the tracked market call)
        runner.add(key, task_fns[key], tier, lane=lane, deadline=tier_deadline.get(tier))
        n_tasks += 1
    if fire_now:
        _mid_topup(runner)

    # Catalog enrichment (Blizzard item API, rarely Forever AH) overlaps the Forever AH batch
    fah_lookups_left = [MAX_FAH_ITEM_LOOKUPS]
    lookup_lock = threading.Lock()

    def _fah_item_lookup(item_id: int) -> dict | None:
        with lookup_lock:
            if fah_lookups_left[0] <= 0 or time.monotonic() - batch_anchor > total_budget:
                return None
            fah_lookups_left[0] -= 1
        res = safe_get(f"/items/{item_id}", default=None)
        return res if isinstance(res, dict) else None

    enrich_result = {"lookups": 0}
    enrich_thread: threading.Thread | None = None
    if bnet_ok and prelim_full_ah:
        unknown_ids = bnet_ah.collect_priority_unknown_ids(prelim_full_ah, catalog, limit=bnet_ah.MAX_CATALOG_LOOKUPS)

        def _enrich() -> None:
            t0 = time.monotonic()
            try:
                enrich_result["lookups"] = bnet_ah.enrich_item_catalog(
                    enrich_catalog, unknown_ids,
                    client_id=bnet_client_id, client_secret=bnet_client_secret, region="us",
                    max_lookups=bnet_ah.MAX_CATALOG_LOOKUPS, forever_ah_lookup=_fah_item_lookup,
                )
            except Exception as e:  # noqa: BLE001
                log(f"WARN catalog enrichment failed ({bnet_ah.sanitize_error(e, bnet_secrets)})")
            timer.record("catalog_enrich(overlapped)", time.monotonic() - t0)

        # Private working copy so the main thread never sees a half-mutated catalog
        enrich_catalog = {k: (dict(v) if isinstance(v, dict) else v) for k, v in catalog.items()}
        if unknown_ids:
            enrich_thread = threading.Thread(target=_enrich, name="catalog-enrich", daemon=True)
            enrich_thread.start()

    log(
        f"Forever AH batch: {n_tasks} requests on {FAH_WORKERS}+{SLOW_LANE_WORKERS} workers "
        f"(slow lane: movers/deals; >= {MIN_INTERVAL_S}s stagger); {early_started} started during the "
        f"Battle.net scan ({time.monotonic() - fah_start:.1f}s head start)"
    )
    t0 = time.monotonic()
    runner.release()
    res, skipped = runner.join()
    timer.record("forever_ah_batch", time.monotonic() - t0)
    lat = GATE.latency_stats()
    if lat.get("n"):
        log(
            f"Forever AH latency: {lat['n']} requests p50={lat['p50_s']:.1f}s p90={lat['p90_s']:.1f}s max={lat['max_s']:.1f}s "
            f"| batch wall {time.monotonic() - fah_start:.1f}s incl. overlap, {GATE.backoffs} backoffs"
            + (f", in-flight capped at {GATE.max_in_flight} after 429" if GATE.max_in_flight else "")
        )

    try:
        res = dict(res)
        late_retry_pass(res, task_fns)
    except Exception as e:  # noqa: BLE001  (never breaks the run; the previous snapshots stay)
        log(f"WARN late retry pass failed ({e})")

    tracked_items, market_raw = res.get("market:tracked") or ([], {})
    if not tracked_items:
        log("ERROR: market endpoint returned no rows")
        return 1
    current = {it["key"]: it for it in tracked_items if it.get("key")}

    candidate_rows: list[dict] = []
    for n in range(len(market_chunks)):
        candidate_rows.extend(res.get(f"market:candidates{n}") or [])
    if market_chunks:
        scan_sources.append(f"market:screen_candidates({len(candidate_rows)}/{len(market_lookup_ids)})")

    bulk_items: list[dict] = []
    if not bnet_ok:
        for label, _params in BULK_MARKET_QUERIES:
            rows = res.get(f"bulk:{label}")
            if rows:
                bulk_items.extend(rows)
                scan_sources.append(f"market:{label}({len(rows)})")

    prev_craft = prev.get("crafting") or {}
    crafting: dict[str, list] = {}
    professions_scanned: list[str] = []
    for prof_name in CRAFTING_PROFESSIONS:
        rows = keep_prev(res.get(f"crafting:{prof_name}"), f"crafting.{prof_name}", prev_craft.get(prof_name) or [])
        crafting[prof_name] = rows
        if rows:
            professions_scanned.append(prof_name)
    log("crafting: " + ", ".join(f"{k}={len(v)}" for k, v in crafting.items()))

    prev_movers = prev.get("movers") or {}
    empty_movers = {"risers": [], "fallers": []}
    movers = {}
    if any(mover_base.values()):
        # Same-run reuse: Battle.net agg vs the baseline snapshot; sold/day + names from Forever AH rows
        mover_lookup = build_fah_lookup(list(prev_fah.values()), tracked_items, candidate_rows)
        spd_by_id = {i: float(r["sold_per_day"]) for i, r in mover_lookup.items() if num(r.get("sold_per_day")) is not None}
        names = {int(k): v["name"] for k, v in catalog.items() if str(k).isdigit() and isinstance(v, dict) and v.get("name")}
        names.update({i: r["name"] for i, r in mover_lookup.items() if r.get("name")})
        for key, hours in (("h24", 24), ("d7", 168)):
            if mover_base.get(key):
                try:
                    movers[key] = bnet_movers(bnet_agg, full_hist, mover_base[key], hours, spd_by_id, names)
                except Exception as e:  # noqa: BLE001
                    log(f"WARN Battle.net movers {key} failed ({e})")
    for key, hours in (("h24", 24), ("d7", 168)):
        if key not in movers:
            movers[key] = keep_prev(res.get(f"movers:{key}"), f"movers.{key}",
                                    prev_movers.get(key) or {"window_hours": hours, **empty_movers})
    deals = keep_prev(res.get("deals"), "deals", prev.get("deals") or [])
    log(f"movers h24={len(movers['h24']['risers'])}/{len(movers['h24']['fallers'])} d7={len(movers['d7']['risers'])}/{len(movers['d7']['fallers'])} deals={len(deals)}")

    # Daily history for the core tracked items (8-day compact series for charts & cooldowns)
    # Cached completed days + fresh refreshes + today's live market row; Battle.net rollups as a fallback
    history: dict[str, dict] = {}
    daily_raw: dict[int, list | None] = {}
    live_by_id = {it.get("item_id"): it for it in tracked_items if isinstance(it.get("item_id"), int)}
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for key in HISTORY_KEYS:
        iid, name = TRACKED[key]
        fresh = res.get(f"daily:{iid}")
        ent = daily_cache["items"].get(str(iid)) or {}
        raw = merge_daily_points(ent.get("points"), fresh, live_by_id.get(iid), now) if (fresh or ent.get("points")) else None
        meta: dict = {}
        if fresh:
            daily_cache["items"][str(iid)] = {"fetched_at": now_iso, "points": [p for p in raw if date_key(p.get("ts")) != now.strftime("%Y-%m-%d")] or raw}
            meta = {"source": "forever_ah_daily", "fetched_at": now_iso}
        elif raw:
            meta = {"source": "forever_ah_daily_cached+live_today", "fetched_at": ent.get("fetched_at")}
        if raw and len(raw) >= 2:
            daily_raw[iid] = raw
            pts = collapse_daily(raw, max_days=8)
        elif bnet_ok and bnet_daily_points(full_hist, iid):
            daily_raw[iid] = bnet_daily_raw(full_hist, iid)
            pts = bnet_daily_points(full_hist, iid)
            meta = {"source": "bnet_daily_rollup"}
        else:
            daily_raw[iid] = None
            stale.append(f"history.{key}")
            pts = (prev_history.get(key) or {}).get("points") or []
            meta = {"source": "previous_snapshot"}
        history[key] = {"item_id": iid, "name": name, "points": pts, **meta}
    try:
        save_daily_cache(daily_cache_path, daily_cache)
    except OSError as e:
        log(f"WARN cannot write {DAILY_CACHE_NAME} ({e})")
    fah_hist_stats: dict = {}
    fah_hist_trends: dict = {}
    if fah_hist is not None:
        try:
            fetched = 0
            for iid, _f, full in fah_hist_plan:
                payload = res.get(f"fahhist:{iid}")
                if isinstance(payload, dict) and isinstance(payload.get("points"), list):
                    fah_history.merge_fetch(fah_hist, iid, payload["points"], now, full=full)
                    fetched += 1
            # free: completed days from the daily cache, today's point from this run's Forever AH market rows
            cached = fah_history.merge_daily_cache(fah_hist, daily_cache)
            live = fah_history.merge_live_rows(fah_hist, list(tracked_items) + list(candidate_rows) + (bulk_items if not bnet_ok else []), now)
            fah_hist["updated"] = now_iso
            size = fah_history.save(fah_hist_path, fah_hist)
            fah_hist_trends = fah_trends.compute_trends(fah_hist)
            fah_hist_stats = {"requests_planned": len(fah_hist_plan), "fetched": fetched,
                              "skipped": sum(1 for iid, _f, _x in fah_hist_plan if f"fahhist:{iid}" in skipped),
                              "cache_points_merged": cached, "live_points_merged": live, "gz_bytes": size,
                              **fah_history.summary(fah_hist)}
            log(f"fah history: {fetched}/{len(fah_hist_plan)} top-ups, {cached} cache + {live} live points merged, "
                f"{size // 1024} KB ({fah_hist_stats['items']} items, {fah_hist_stats['full']} backfilled)")
        except Exception as e:  # noqa: BLE001
            log(f"WARN fah history merge failed ({e}); the file is left as it was")
    hourly_raw: dict[int, list | None] = {
        iid: res.get(f"hourly:{iid}") for iid in hourly_screen_ids + mid_topup_ids + hourly_core_ids
        if f"hourly:{iid}" not in skipped
    }
    log(
        f"hourly histories: {sum(1 for v in hourly_raw.values() if v)} fetched "
        f"({len(hourly_screen_ids)} screen + {len(mid_topup_ids)} mid-batch + {len(hourly_core_ids)} tracked queued)"
    )

    if enrich_thread is not None:
        enrich_thread.join(timeout=max(5.0, total_budget - (time.monotonic() - batch_anchor)))
        if enrich_thread.is_alive():
            log("WARN catalog enrichment still running at budget; keeping catalog without new lookups")
        else:
            catalog = enrich_catalog

    # ---- Phase 4: expanded market (Battle.net aggregates + catalog names + Forever AH rows)
    t0 = time.monotonic()
    if bnet_ok:
        exclude = set(tracked_ids) | {r["item_id"] for r in candidate_rows if isinstance(r.get("item_id"), int)}
        bnet_rows = bnet_market_rows(bnet_agg, catalog, exclude)
        bulk_items = candidate_rows + bnet_rows
        scan_sources.insert(
            0, f"bnet_full_ah:{bnet_stats.get('total_unique_items', 0)}items/{bnet_stats.get('total_live_auctions', 0)}aucs"
        )
    expanded_market, category_counts = build_expanded_market(tracked_items, bulk_items, movers, deals, crafting)
    log(f"expanded_market: {len(expanded_market)} unique items {category_counts}")

    if bnet_ok:
        try:
            for grp in (tracked_items, expanded_market):
                for it in grp:
                    iid = it.get("item_id")
                    agg = bnet_agg.get(iid) if isinstance(iid, int) else None
                    if not agg:
                        continue
                    it["bnet_min_buyout"] = agg["min_buyout"]
                    it["bnet_median"] = agg["median"]
                    it["bnet_qty"] = agg["total_qty"]
                    it["bnet_auctions"] = agg["auction_count"]
                    it["bnet_qty_within_5pct"] = agg["qty_within_5pct"]
                    it["bnet_spread_ratio"] = agg["spread_ratio"]
                    it["bnet_anomaly_score"] = agg["anomaly_score"]

            id_cache = load_json(CACHE_PATH, {})
            seeded = bnet_ah.seed_item_catalog(
                catalog,
                tracked=TRACKED,
                item_ids_cache=id_cache if isinstance(id_cache, dict) else {},
                forever_ah_items=tracked_items + expanded_market + candidate_rows,
                crafting=crafting,
                deals=deals,
                movers=movers,
            )
            forever_ah_by_id = build_fah_lookup(candidate_rows, expanded_market)
            full_ah_summary = bnet_ah.scan_full_ah_opportunities(
                bnet_agg, full_hist, catalog, meta=bnet_res, ah_stats=bnet_stats, forever_ah_by_id=forever_ah_by_id
            )
            full_ah_summary["catalog_lookups_performed"] = enrich_result["lookups"]
            try:  # risk-free buy-then-vendor listings in this scan (scripts/edge_research.py; never marks a section stale)
                full_ah_summary["vendor_flips"] = edge_research.bnet_vendor_flips(bnet_agg, catalog, full_hist)
            except Exception as e:  # noqa: BLE001
                log(f"WARN vendor flips skipped ({e})")
            bnet_ah.attach_catalog_metadata(full_ah_summary, catalog)
            bnet_ah.save_item_catalog(catalog)
            log(
                f"full-AH hybrid OK: {bnet_stats['total_unique_items']:,} unique items, "
                f"{bnet_stats['total_live_auctions']:,} live auctions, "
                f"catalog seeded={seeded} lookups={enrich_result['lookups']}, "
                f"opps={full_ah_summary['opportunity_counts']}"
            )
        except Exception as e:  # noqa: BLE001
            reason = bnet_ah.sanitize_error(e, bnet_secrets)
            log(f"WARN Battle.net post-processing failed ({reason}); disabling full-AH section")
            data_source_mode = "forever_ah_v2"
            full_ah_summary = {"enabled": False, "mode": "forever_ah_v2", "fallback_reason": reason}
            stale.append("bnet_full_ah")
            bnet_agg = {}
    timer.record("expanded_market_and_full_ah_scan", time.monotonic() - t0)

    # 7d change from compact daily history onto tracked items
    chg7_by_id: dict[int, float] = {}
    for it in tracked_items:
        pts = history.get(it.get("key") or "", {}).get("points") or []
        if len(pts) >= 2:
            c7 = pct_change(pts[-1]["price"], pts[0]["price"])
            it["change_7d_pct"] = c7
            if isinstance(it.get("item_id"), int) and c7 is not None:
                chg7_by_id[it["item_id"]] = c7

    fah_lookup = build_fah_lookup(tracked_items, candidate_rows, expanded_market)

    def _item_meta(iid: int) -> tuple[str, str, float | None]:
        row = fah_lookup.get(iid) or {}
        cat_entry = catalog.get(str(iid)) if isinstance(catalog.get(str(iid)), dict) else {}
        name = row.get("name") or cat_entry.get("name") or f"Item {iid}"
        category = row.get("category") or cat_entry.get("category") or classify_item(name)
        spd_v = num(row.get("sold_per_day"))
        return str(name), str(category), (float(spd_v) if spd_v is not None else None)

    def _sync_changes(cycles: dict) -> None:
        for iid_s, cm in cycles.items():
            if cm.get("trend_7d_pct") is not None and iid_s.isdigit() and int(iid_s) not in chg7_by_id:
                chg7_by_id[int(iid_s)] = cm["trend_7d_pct"]
        for it in expanded_market:
            iid = it["item_id"]
            if it.get("change_7d_pct") is None and iid in chg7_by_id:
                it["change_7d_pct"] = chg7_by_id[iid]
        for iid, row in fah_lookup.items():
            if row.get("change_7d_pct") is None and iid in chg7_by_id:
                row["change_7d_pct"] = chg7_by_id[iid]

    # ---- Phase 5: candidate-aware hourly histories (screen -> top-up fetch -> rescreen)
    t0 = time.monotonic()
    cached_used: list[int] = []

    def _all_cycles() -> tuple[dict, list[int]]:
        """This run's metrics (fresh hourly ones stamped with fetch time) + reusable cached hourly metrics."""
        nonlocal cached_used
        cms, reused = compute_all_cycle_metrics(
            {iid: _item_meta(iid) for iid in set(daily_raw) | set(hourly_raw)}, daily_raw, hourly_raw, prev_cycles
        )
        for iid in hourly_raw:
            cm = cms.get(str(iid))
            if cm is not None and cm.get("resolution") == "hour" and iid not in reused:
                cm["source"], cm["fetched_at"] = HOURLY_SOURCE, now_iso
        # A failed refetch of a cached item falls back to its cached metric (marked), not to a stale copy
        cached_used = merge_cached_hourly(cms, hourly_cache, _item_meta, now, replace_ids=reused)
        reused = [i for i in reused if i not in hourly_cache]
        return cms, reused

    cycle_metrics, reused_ids = _all_cycles()
    _sync_changes(cycle_metrics)
    overnight_candidates: dict
    try:
        screen1 = run_overnight_screen(
            bnet_agg, full_hist, catalog, fah_lookup, cycle_metrics, now_ct_dt,
            expanded_market, tracked_items, max_candidates=SCREEN_POOL_SIZE,
        )
        # bnet mode: top up final candidates the speculative first round missed.
        # v2 mode: this is the only hourly round (candidates first, then core tracked).
        topup_cap = max(0, min(HOURLY_HARD_CAP - len(hourly_raw), HOURLY_TOPUP_MAX if bnet_ok else HOURLY_MAX_ITEMS))
        covered = {int(k) for k, cm in cycle_metrics.items() if str(k).isdigit() and cm.get("resolution") == "hour"}
        topup_ids = select_hourly_candidates(
            screen1, full_ah_summary if bnet_ok else {},
            [] if bnet_ok else tracked_order,
            cap=topup_cap,
            screen_slots=topup_cap if bnet_ok else min(topup_cap, HOURLY_SCREEN_SLOTS),
            exclude=set(prelim_hourly_ids) | set(mid_topup_ids) | set(hourly_raw) | covered | hourly_fresh,
            priority_ids=[] if bnet_ok else raid_order,
            priority_slots=0 if bnet_ok else HOURLY_RAID_SLOTS,
        )
        if topup_ids:
            log(f"hourly top-up for {len(topup_ids)} screener candidate(s) missed by the first round")
            top_res, top_skipped = run_concurrent(
                {iid: (lambda i=iid: fetch_history_raw(i, "hour", 14)) for iid in topup_ids},
                max_workers=FAH_WORKERS + SLOW_LANE_WORKERS,
                deadline=batch_anchor + total_budget,
            )
            for iid in topup_ids:
                if iid not in top_skipped:
                    hourly_raw[iid] = top_res.get(iid)
            cycle_metrics, reused_ids = _all_cycles()
            _sync_changes(cycle_metrics)
        else:
            log("hourly top-up: nothing to fetch (final candidates already covered by fresh or cached hourly metrics)")
        for key in HISTORY_KEYS:
            iid = TRACKED[key][0]
            cm_t = cycle_metrics.get(str(iid))
            if cm_t is not None and cm_t.get("resolution") == "day" and iid not in reused_ids and history[key].get("source"):
                cm_t["daily_source"] = history[key]["source"]
            reused = iid in reused_ids
            if str(iid) not in cycle_metrics and isinstance(prev_cycles.get(str(iid)), dict):
                cycle_metrics[str(iid)] = prev_cycles[str(iid)]
                reused = True
            if reused:
                stale.append(f"cycle_metrics.{key}")
        overnight_candidates = run_overnight_screen(
            bnet_agg, full_hist, catalog, fah_lookup, cycle_metrics, now_ct_dt,
            expanded_market, tracked_items, max_candidates=15,
        )
        oc_stats = overnight_candidates.setdefault("stats", {})
        oc_stats["hourly_histories_fetched"] = sum(1 for v in hourly_raw.values() if v)
        oc_stats["hourly_cycle_metrics_cached"] = len(cached_used)
        oc_stats.update(cycle_coverage_stats(overnight_candidates, cycle_metrics))
        log(
            f"overnight candidates: {len(overnight_candidates.get('candidates') or [])} selected, "
            f"{len(overnight_candidates.get('rejected') or [])} top traps, "
            f"with_cycle_metrics pool={oc_stats.get('with_cycle_metrics_count')}/{oc_stats.get('candidates_found')} "
            f"returned={oc_stats['with_cycle_metrics_returned']}/{oc_stats.get('candidates_returned')} "
            f"(hourly {oc_stats['with_hourly_cycle_returned']}, cached {oc_stats['with_cached_hourly_returned']}) "
            f"(source={oc_stats.get('source_mode')})"
        )
    except Exception as e:  # noqa: BLE001
        reason = bnet_ah.sanitize_error(e, bnet_secrets)
        log(f"WARN overnight candidate screening failed ({reason}); storing empty structure")
        overnight_candidates = _empty_overnight(now_ct_dt, reason)
    timer.record("hourly_topup_and_screens", time.monotonic() - t0)
    for iid in hourly_raw:
        cm = cycle_metrics.get(str(iid))
        if cm:
            log(f"cycle {cm.get('name')}: {cm['resolution']} ({cm['points_count']} pts, {cm['days_covered']}d)")
    raid_hourly = [i for i in raid_ids if (cycle_metrics.get(str(i)) or {}).get("resolution") == "hour"]
    log(
        f"hourly coverage: {sum(1 for v in hourly_raw.values() if v)} fetched + {len(cached_used)} cached reused; "
        f"raid consumables with hourly CT windows {len(raid_hourly)}/{len(raid_ids)} observed"
    )

    cooldowns = build_cooldown_margins(history, current, crafting.get("alchemy") or [])
    fah_elapsed = round(time.monotonic() - fah_start, 1)
    fetch_duration_s = round(time.monotonic() - run_start, 1)
    hourly_count = sum(1 for c in cycle_metrics.values() if c.get("resolution") == "hour")

    bnet_enabled = bool(full_ah_summary.get("enabled"))
    total_scanned_display = (
        int(full_ah_summary.get("total_unique_items") or len(expanded_market))
        if bnet_enabled
        else len(expanded_market)
    )
    market_scan_stats = {
        "data_source_mode": data_source_mode,
        "bnet_full_ah_enabled": bnet_enabled,
        "total_unique_items_scanned": total_scanned_display,
        "expanded_market_count": len(expanded_market),
        "bnet_unique_items": full_ah_summary.get("total_unique_items") if bnet_enabled else 0,
        "bnet_live_auctions": full_ah_summary.get("total_live_auctions") if bnet_enabled else 0,
        "category_counts": category_counts,
        "history_items_count": len(cycle_metrics),
        "hourly_history_items_count": hourly_count,
        "hourly_fetched_count": sum(1 for v in hourly_raw.values() if v),
        "hourly_cached_count": len(cached_used),
        "raid_consumables_hourly": f"{len(raid_hourly)}/{len(raid_ids)}",
        "forever_ah_latency_s": GATE.latency_stats(),
        "professions_scanned": professions_scanned,
        "scan_sources": scan_sources,
        "fetch_duration_s": fetch_duration_s,
        "forever_ah_duration_s": fah_elapsed,
        "forever_ah_requests": GATE.requests,
        "forever_ah_backoffs": GATE.backoffs,
        "phase_durations_s": dict(timer.durations),
        "daily_history_refreshes": len(daily_due),
        "fah_history": fah_hist_stats,
        "section_sources": {
            **{f"movers.{k}": (v.get("source") or "forever_ah") for k, v in movers.items() if isinstance(v, dict)},
            **{f"history.{k}": v.get("source") for k, v in history.items() if v.get("source")},
        },
    }

    out = {
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": now_ct_dt.strftime("%Y-%m-%d %H:%M %Z"),
        "realm": REALM_LABEL,
        "house": market_raw.get("house") or {"house_key": HOUSE_KEY},
        "as_of": market_raw.get("as_of"),
        "ah_cut": 0.05,
        "data_source_mode": data_source_mode,
        "full_ah": full_ah_summary,
        "extra_item_ids": extras,
        "market_scan_stats": market_scan_stats,
        "tracked_items": tracked_items,
        "expanded_market": expanded_market,
        "history": history,
        "cycle_metrics": cycle_metrics,
        "overnight_candidates": overnight_candidates,
        "cooldown_margins": cooldowns,
        "crafting": crafting,
        "movers": movers,
        "deals": deals,
        "stale_sections": stale,
    }
    t0 = time.monotonic()
    try:
        quant_hist = full_hist if full_hist else bnet_ah.load_full_ah_history()
        out["quant"] = quant_engine.build_quant(
            out, quant_hist, load_json(DATA_DIR / "scorecard.json", {}), agg=bnet_agg if bnet_ok else None, now=now
        )
        log(f"quant: {len(out['quant']['items'])} items, {out['quant']['runs_available']} run snapshots")
    except Exception as e:  # noqa: BLE001
        log(f"WARN quant engine failed ({bnet_ah.sanitize_error(e, bnet_secrets)}); dashboard computes it offline")
    timer.record("quant_engine", time.monotonic() - t0)
    t0 = time.monotonic()
    try:
        # Trap Shield: deals (stale/phantom/thin/illiquid BoE removed), crafting mirages, quant verdicts + the
        # audit block; overnight candidates were already trap-checked inside the screener. In-memory only.
        ts = trap_filters.build_trap_shield(
            out, history=full_hist or None, agg=bnet_agg if bnet_ok else None, catalog=catalog, now=now
        )
        log(
            f"trap shield: checked={ts['checked_count']} blocked={ts['blocked_count']} warned={ts['warned_count']} "
            f"by_section={ts['counts_by_section']} books={len(ts.get('books') or {})}"
        )
    except Exception as e:  # noqa: BLE001
        log(f"WARN trap shield failed ({bnet_ah.sanitize_error(e, bnet_secrets)}); dashboard recomputes it offline")
    try:
        # Long Forever AH history: structural-downtrend blocks / warnings, long-run quant signals, overnight order
        if fah_hist_trends:
            log(f"long-run trends ({len(fah_hist_trends)} items): {fah_trends.apply(out, fah_hist_trends)}")
    except Exception as e:  # noqa: BLE001
        log(f"WARN long-run trend pass failed ({bnet_ah.sanitize_error(e, bnet_secrets)}); the build re-applies it")
    try:
        # Pure flips only: cooldown crafts and overnight picks without enough data (history, sold/day, a
        # median-backed target, >= 10% ROI / 1g net) leave the overnight list; the allocation is re-fitted
        log(f"pure-flip data gate (overnight): {pure_flip.finalize(out)}")
        if isinstance(out.get("trap_shield"), dict):
            out["trap_shield"]["concentration"] = trap_filters.concentration(out)  # post-gate exposure only
    except Exception as e:  # noqa: BLE001
        log(f"WARN pure-flip data gate failed ({bnet_ah.sanitize_error(e, bnet_secrets)}); the build re-applies it")
    timer.record("trap_shield", time.monotonic() - t0)
    market_scan_stats["phase_durations_s"] = dict(timer.durations)
    as_of = out["as_of"]
    if as_of:
        try:
            dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            out["as_of_ct"] = dt.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z")
        except ValueError:
            pass

    OUT_PATH.write_text(quant_engine.dump_latest_json(out), encoding="utf-8")
    try:
        log(f"hourly heatmap: {write_hourly_heatmaps(hourly_raw, cycle_metrics)} item(s) in data/{HEATMAP_NAME}")
    except Exception as e:  # noqa: BLE001
        log(f"WARN hourly heatmap not written ({bnet_ah.sanitize_error(e, bnet_secrets)}); removing the old file")
        try:  # an old file would no longer match this run's cycle metrics: show no heatmap rather than stale cells
            (DATA_DIR / HEATMAP_NAME).unlink(missing_ok=True)
        except OSError:
            pass
    log(
        "[phase] summary: " + ", ".join(f"{k}={v:.1f}s" for k, v in timer.durations.items())
        + f" | forever_ah total={fah_elapsed:.1f}s ({GATE.requests} requests, {GATE.backoffs} backoffs)"
    )
    log(
        f"wrote {_display_path(OUT_PATH)} ({OUT_PATH.stat().st_size // 1024} KB) "
        f"items={len(expanded_market)} cycles={len(cycle_metrics)} ({hourly_count} hourly) "
        f"duration={fetch_duration_s:.1f}s"
    )
    try:  # Darkmoon pre-faire rule: grade the out-of-sample faire once it has ended (scripts/darkmoon_prefaire.py)
        import darkmoon_prefaire  # noqa: PLC0415
        log(f"darkmoon pre-faire: {darkmoon_prefaire.auto_update()}")
    except Exception as e:  # noqa: BLE001 -- optional research never breaks the run
        log(f"WARN darkmoon pre-faire skipped ({e})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
