#!/usr/bin/env python3
"""WoW: Forever Blizzard Battle.net Full-AH bulk scanner (pure stdlib).

Implements WoW: Forever's ruleset-based auction house endpoints (NOT
/connected-realm/{id}/auctions) for US PvE Alliance (house_id=111):
  - OAuth2 client_credentials token via POST https://oauth.battle.net/token
  - Ruleset auto-discovery (/data/wow/ruleset/index -> Normal/PvE, default 2)
  - House index discovery (tries trailing slash and /index fallback)
  - Dual bulk downloads: regular auctions + commodities (gzip-enabled)
  - Full-AH quantity-weighted aggregation across every listed item ID
  - Compact gzipped history (data/full_ah_history.json.gz): 30 days of daily
    rollups plus ~14 days of timestamped per-run snapshots (history v4)
  - Incremental item catalog (data/item_catalog.json) with 404 miss caching
  - Full-AH Opportunity Scanner (snipes, thin-supply resets, wall traps, flips)

Zero external dependencies. Never prints, logs, or returns credentials/tokens.
"""

from __future__ import annotations

import base64
import gzip
import json
import math
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trap_filters  # noqa: E402

OAUTH_URL = "https://oauth.battle.net/token"
DEFAULT_REGION = "us"
DEFAULT_HOUSE_ID = 111
DEFAULT_RULESET_ID = 2
USER_AGENT = "wow-forever-ah-dashboard/3.0"
TIMEOUT_S = 60
ITEM_TIMEOUT_S = 15
MAX_RETRIES = 4
RETRY_STATUS = {429, 500, 502, 503, 504}
AH_CUT = 0.95

HISTORY_MAX_DAYS = 30
HISTORY_VERSION = 4
# Per-run snapshots (history v4): every scan run is stored with its UTC timestamp and CT hour/weekday so
# intraday (late night vs prime time) and Tuesday-reset behaviour can be measured from our own scans.
# Only the liquid universe (+ caller-supplied focus ids) is stored per run to keep the file compact;
# the daily rollups (`dates`/`items`, unchanged v3 layout) still cover every listed item for 30 days.
RUN_SNAPSHOT_DAYS = 14
RUN_MAX_SNAPSHOTS = 48  # 3 scheduled runs/day x 14 days + manual runs; bursts drop the oldest runs first
RUN_MIN_AUCTIONS = 10
RUN_MIN_QTY = 30
RUN_MIN_BUYOUT = 100  # copper
# Columnar per-run encoding, all ints: item ids are delta-encoded (sorted ascending), median and auction
# count are stored relative to min buyout / quantity because those deltas compress far better.
RUN_COLUMNS = ["item_id_delta", "min_buyout", "median_minus_min", "total_qty", "qty_minus_auctions"]
MAX_CATALOG_LOOKUPS = 40
MISS_CACHE_DAYS = 14
ITEM_LOOKUP_INTERVAL_S = 0.12

# Overnight Buy-Before-Bed (Central Time) screening thresholds
CT = ZoneInfo("America/Chicago")
OVERNIGHT_BUY_WINDOW_CT = "10:00 PM–2:00 AM CT"
OVERNIGHT_SELL_WINDOW_DEFAULT_CT = "Morning/Prime 10 AM–7 PM CT"
OVERNIGHT_SELL_WINDOW_RESET_CT = "Tue 9:00 AM–12:00 PM CT reset"
OVERNIGHT_SELL_WINDOW_PEAK_CT = "Raid Peak 7 PM–1 AM CT"
OVERNIGHT_LIQUID_CATEGORIES = frozenset({
    "consumables",
    "herbs",
    "elementals",
    "enchanting",
    "metals",
    "cloth_leather",
})
OVERNIGHT_EXCLUDED_CATEGORIES = frozenset({"recipes", "other"})
OVERNIGHT_MIN_AUCTIONS = 5
OVERNIGHT_MIN_TOTAL_QTY = 20
OVERNIGHT_MIN_SOLD_PER_DAY = 50.0
OVERNIGHT_MIN_EVENT_SOLD_PER_DAY = 150.0
OVERNIGHT_MIN_DISCOUNT_PCT = 6.0
OVERNIGHT_MAX_DISCOUNT_PCT = 60.0
OVERNIGHT_MIN_NET_ROI_PCT = 8.0
OVERNIGHT_MIN_UNIT_PROFIT_COPPER = 100  # 1s minimum net profit per unit
OVERNIGHT_FALLING_KNIFE_TREND_7D_PCT = -25.0
OVERNIGHT_MAX_BUDGET_PCT = 0.22  # <= 22% of bankroll (~55g on 250g)
OVERNIGHT_ALLOCATION_PCT = 0.60  # total overnight spend <= 60% of bankroll (~150g on 250g)
OVERNIGHT_MIN_TOTAL_PROFIT_G = 0.50  # drop noise picks netting < 0.50g total
OVERNIGHT_MAX_DAILY_SHARE = 0.25  # <= 25% of daily sell-through
OVERNIGHT_RELIST_UNDERCUT = 0.98  # 2% undercut below conservative target
# Classic-era / Forever listing lengths are 2h / 8h / 24h; the faction-house deposit is 5% / 20% / 60% of the vendor
# sell price (Neutral x5), refunded on a sale and lost on expiry or cancel (minimum 1 copper since Nov 17, 2026).
# There is no 12h listing in Forever: "12h" survives only as a legacy label read from old briefs.
OVERNIGHT_DEPOSIT_RATE_8H = 0.20  # 20% of vendor sell for an 8h listing
OVERNIGHT_DEPOSIT_RATE_12H = 0.30  # legacy (no 12h listing in Forever)
OVERNIGHT_DEPOSIT_RATE_24H = 0.60  # 60% of vendor sell for a 24h listing
OVERNIGHT_MAX_REJECTED = 5
OVERNIGHT_WRIT_PREFIX = "craftsman's writ:"

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
HISTORY_PATH = DATA_DIR / "full_ah_history.json.gz"
CATALOG_PATH = DATA_DIR / "item_catalog.json"
MISSES_KEY = "_misses"


def log(msg: str) -> None:
    print(f"[bnet] {msg}", file=sys.stderr, flush=True)


def sanitize_error(text, secrets: tuple[str, ...] = (), limit: int = 240) -> str:
    """Redact credentials, bearer tokens, and Basic auth headers from messages."""
    s = str(text)
    for sec in secrets:
        if sec and len(sec) >= 4:
            s = s.replace(sec, "[REDACTED]")
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", s)
    s = re.sub(r"(?i)(Basic\s+)[A-Za-z0-9+/=]+", r"\1[REDACTED]", s)
    s = re.sub(r"(?i)(access_token[\"\s:=]+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", s)
    s = re.sub(r"(?i)(client_secret[\"\s:=]+)[^\s&\"']+", r"\1[REDACTED]", s)
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit] + "..."


def _api_base(region: str) -> str:
    r = re.sub(r"[^a-z]", "", (region or DEFAULT_REGION).lower()) or DEFAULT_REGION
    return f"https://{r}.api.blizzard.com"


def _dynamic_ns(region: str) -> str:
    r = re.sub(r"[^a-z]", "", (region or DEFAULT_REGION).lower()) or DEFAULT_REGION
    return f"dynamic-forever-{r}"


def _static_namespaces(region: str) -> tuple[str, str]:
    r = re.sub(r"[^a-z]", "", (region or DEFAULT_REGION).lower()) or DEFAULT_REGION
    return (f"static-forever-{r}", f"static-classic1x-{r}")


def _decompress_body(raw: bytes, content_encoding: str) -> bytes:
    enc = (content_encoding or "").lower()
    if "gzip" in enc or (len(raw) >= 2 and raw[0] == 0x1F and raw[1] == 0x8B):
        return gzip.decompress(raw)
    return raw


def _is_blizzard_api_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "api.blizzard.com" or host.endswith(".api.blizzard.com"))


def _ensure_namespace(url: str, namespace: str) -> str:
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "namespace" not in qs:
        qs["namespace"] = [namespace]
    new_query = urllib.parse.urlencode(qs, doseq=True)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _extract_name(obj) -> str:
    """Handle plain string or localized dict returned by Blizzard endpoints."""
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        if isinstance(obj.get("en_US"), str):
            return obj["en_US"].strip()
        for val in obj.values():
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.strptime(ts[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _classify_item(name: str, item_class: str = "", item_subclass: str = "") -> str:
    """Mirror fetch_ah_data.classify_item without creating circular imports."""
    n = str(name or "").lower()
    cls = str(item_class or "").lower()
    sub = str(item_subclass or "").lower()
    if cls == "recipe" or n.startswith(("recipe:", "pattern:", "plans:", "formula:", "schematic:", "manual:")):
        return "recipes"
    if any(k in n for k in ("darkmoon", "faire", "tarot", "deck", "festival", "lunar", "midsummer", "brewfest", "hallow", "winter veil")):
        return "event_mats"
    if "enchanting" in sub or any(
        k in n for k in (
            "strange dust", "soul dust", "vision dust", "dream dust", "illusion dust", "arcane dust",
            "magic essence", "astral essence", "mystic essence", "nether essence", "eternal essence", "planar essence",
            "glimmering shard", "glowing shard", "radiant shard", "brilliant shard", "prismatic shard",
            "nexus crystal", "void crystal", "large prism", "small prism", "righteous orb",
        )
    ):
        return "enchanting"
    if any(
        k in n for k in (
            "essence of ", "elemental earth", "elemental fire", "elemental water", "elemental air",
            "core of earth", "globe of water", "breath of wind", "heart of fire", "ichor of undeath",
            "living essence", "heart of the wild", "primal ", "mote of ", "volatile ", "fel crystal",
        )
    ):
        return "elementals"
    if "herb" in sub or any(
        k in n for k in (
            "lotus", "dreamfoil", "marefoil", "silversage", "demonsage", "gromsblood", "plaguebloom",
            "icecap", "sungrass", "fadeleaf", "blindweed", "ghost mushroom", "grave moss", "golden sansam",
            "khadgar", "wintersbite", "swiftthistle", "briarthorn", "mageroyal", "stranglekelp",
            "arthas", "firebloom", "purple lotus", "bruiseweed", "peacebloom", "silverleaf",
        )
    ):
        return "herbs"
    if "metal" in sub or "stone" in sub or any(
        k in n for k in (
            " ore", " bar", "arcanite", "arcane crystal", "solid stone", "dense stone", "heavy stone",
            "coarse stone", "rough stone", "dark iron", "mithril", "truesilver", "thorium", "legionite",
            "adamantite", "fel iron", "elementium", "sulfuron ingot", "iron ingot", "aquamarine",
            "azerothian diamond", "blue sapphire", "huge emerald", "large opal", "star ruby",
        )
    ):
        return "metals"
    if sub in ("cloth", "leather") or any(
        k in n for k in (
            "cloth", "linen", "wool", "silk", "mageweave", "runecloth", "felcloth", "mooncloth",
            "leather", " hide", "scale", "carapace", "sinew", "devilsaur", "chitin", "spider silk",
            "shadow silk", "ironweb",
        )
    ):
        return "cloth_leather"
    if cls == "consumable" or any(
        k in n for k in (
            "flask", "elixir", "potion", "wizard oil", "mana oil", "sharpening stone", "weightstone",
            "protection", "juju", "firewater", "rumsey", "grilled", "smoked", "roasted", "soup",
            "steak", "sapper", "dynamite", "frag bomb", "grenade", "bandage", "scroll of ", "tea",
            "mongoose", "giants", "arcane elixir", "free action", "mighty rage",
        )
    ):
        return "consumables"
    return "other"


# --------------------------------------------------------------------------- HTTP & OAuth


def get_oauth_token(client_id: str, client_secret: str, timeout: int = 25) -> str:
    """Request a Blizzard OAuth2 client_credentials token without logging secrets."""
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()
    if not cid or not csec:
        raise ValueError("Missing Battle.net client credentials")
    creds_b64 = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
    body = b"grant_type=client_credentials"
    secrets = (cid, csec, creds_b64)
    last_err = None
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(
            OAUTH_URL,
            data=body,
            headers={
                "Authorization": f"Basic {creds_b64}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        retry_after = 0.0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = _decompress_body(resp.read(), resp.headers.get("Content-Encoding") or "")
            payload = json.loads(raw.decode("utf-8"))
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise RuntimeError("OAuth response missing access_token")
            return token
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            if e.code not in RETRY_STATUS:
                raise RuntimeError(f"Battle.net OAuth failed ({last_err})") from None
            try:
                retry_after = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                retry_after = 0.0
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, json.JSONDecodeError, RuntimeError) as e:
            last_err = sanitize_error(e, secrets)
        if attempt == MAX_RETRIES:
            break
        delay = min(max(2 ** (attempt + 1), retry_after), 30)
        log(f"OAuth retry {attempt + 1}/{MAX_RETRIES} in {delay:.0f}s ({last_err})")
        time.sleep(delay)
    raise RuntimeError(f"Battle.net OAuth failed after retries ({sanitize_error(last_err, secrets)})")


def bnet_get_json(
    url: str,
    token: str,
    timeout: int = TIMEOUT_S,
    max_retries: int = MAX_RETRIES,
    allow_404: bool = False,
) -> tuple[dict | None, dict[str, str]]:
    """GET a Blizzard API JSON URL with Bearer auth, gzip handling, and retries."""
    if not _is_blizzard_api_url(url):
        raise ValueError(f"Refusing to send Battle.net token to non-Blizzard URL: {url[:80]}")
    secrets = (token,)
    last_err = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "User-Agent": USER_AGENT,
            },
            method="GET",
        )
        retry_after = 0.0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = _decompress_body(resp.read(), headers.get("content-encoding", ""))
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise RuntimeError("Unexpected non-object JSON payload")
            return payload, headers
        except urllib.error.HTTPError as e:
            if allow_404 and e.code == 404:
                return None, {}
            last_err = f"HTTP {e.code}"
            if e.code not in RETRY_STATUS:
                raise RuntimeError(f"Battle.net GET failed ({last_err}) for {urllib.parse.urlparse(url).path}") from None
            try:
                retry_after = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                retry_after = 0.0
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError, json.JSONDecodeError, RuntimeError) as e:
            last_err = sanitize_error(e, secrets)
        if attempt == max_retries:
            break
        delay = min(max(2 ** (attempt + 1), retry_after), 45)
        log(f"retry {attempt + 1}/{max_retries} in {delay:.0f}s for {urllib.parse.urlparse(url).path} ({last_err})")
        time.sleep(delay)
    raise RuntimeError(
        f"Battle.net GET gave up on {urllib.parse.urlparse(url).path} ({sanitize_error(last_err, secrets)})"
    )


# --------------------------------------------------------------------------- discovery & bulk fetch


def _pick_pve_ruleset(payload: dict | None) -> tuple[int, str, str]:
    """Select the Normal (PvE) ruleset ID from /data/wow/ruleset/index, default 2."""
    if not isinstance(payload, dict):
        return DEFAULT_RULESET_ID, "Normal (default)", "default_fallback"
    candidates = payload.get("rulesets") or payload.get("results") or []
    matches: list[tuple[int, str]] = []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        rid = entry.get("id")
        if not isinstance(rid, int):
            continue
        name = _extract_name(entry.get("name")) or _extract_name(entry.get("type"))
        low = name.lower()
        if "normal" in low or low == "pve" or "player vs environment" in low:
            # Exclude RP / hardcore / pvp hybrids if exact Normal exists
            if "pvp" not in low:
                matches.append((rid, name))
    if len(matches) == 1:
        return matches[0][0], matches[0][1], "discovered"
    for rid, name in matches:
        if name.lower() == "normal":
            return rid, name, "discovered"
    return DEFAULT_RULESET_ID, "Normal (default)", "default_fallback"


def _find_house_in_index(payload: dict | None, house_id: int) -> tuple[str | None, str | None]:
    """Return (house_name, house_href) for house_id from ruleset auctions index."""
    if not isinstance(payload, dict):
        return None, None
    for key in ("auctions", "houses", "auction_houses", "results"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            eid = entry.get("id")
            if eid == house_id:
                name = _extract_name(entry.get("name")) or None
                href = None
                if isinstance(entry.get("key"), dict):
                    href = entry["key"].get("href")
                elif isinstance(entry.get("href"), str):
                    href = entry.get("href")
                return name, href if isinstance(href, str) else None
    return None, None


def discover_ruleset_and_house(
    token: str,
    region: str = DEFAULT_REGION,
    house_id: int = DEFAULT_HOUSE_ID,
    getter: Callable = bnet_get_json,
) -> dict:
    """Auto-discover WoW: Forever PvE ruleset ID and auction house URL."""
    base = _api_base(region)
    ns = _dynamic_ns(region)

    ruleset_id = DEFAULT_RULESET_ID
    ruleset_name = "Normal (default)"
    ruleset_mode = "default_fallback"
    try:
        rs_url = f"{base}/data/wow/ruleset/index?namespace={urllib.parse.quote(ns)}"
        rs_payload, _ = getter(rs_url, token, timeout=25, max_retries=2, allow_404=True)
        ruleset_id, ruleset_name, ruleset_mode = _pick_pve_ruleset(rs_payload)
    except Exception as e:  # noqa: BLE001
        log(f"ruleset index lookup failed ({sanitize_error(e, (token,))}); defaulting to ruleset_id={DEFAULT_RULESET_ID}")

    house_name: str | None = None
    house_href: str | None = None
    house_index_mode = "direct_fallback"
    # Try both trailing-slash and /index (Blizzard flipped these shortly after launch)
    for label, path in (
        ("trailing_slash", f"/data/wow/ruleset/{ruleset_id}/auctions/"),
        ("index_path", f"/data/wow/ruleset/{ruleset_id}/auctions/index"),
    ):
        idx_url = f"{base}{path}?namespace={urllib.parse.quote(ns)}"
        try:
            idx_payload, _ = getter(idx_url, token, timeout=25, max_retries=2, allow_404=True)
        except Exception as e:  # noqa: BLE001
            log(f"house index ({label}) failed ({sanitize_error(e, (token,))})")
            continue
        if idx_payload:
            found_name, found_href = _find_house_in_index(idx_payload, house_id)
            if found_href or found_name is not None:
                house_name = found_name
                if found_href and _is_blizzard_api_url(found_href):
                    house_href = _ensure_namespace(found_href, ns)
                house_index_mode = label
                break

    if not house_href:
        house_href = f"{base}/data/wow/ruleset/{ruleset_id}/auctions/{house_id}?namespace={urllib.parse.quote(ns)}"

    return {
        "region": region,
        "namespace": ns,
        "ruleset_id": ruleset_id,
        "ruleset_name": ruleset_name,
        "ruleset_mode": ruleset_mode,
        "house_id": house_id,
        "house_name": house_name or f"US House {house_id}",
        "house_href": house_href,
        "house_index_mode": house_index_mode,
    }


def fetch_full_ah(
    client_id: str,
    client_secret: str,
    house_id: int = DEFAULT_HOUSE_ID,
    region: str = DEFAULT_REGION,
    getter: Callable = bnet_get_json,
    token_fn: Callable = get_oauth_token,
) -> dict:
    """Fetch 100% full-AH snapshot (regular auctions + commodities).

    Returned dict intentionally contains NO tokens or credentials.
    """
    t0 = time.monotonic()
    token = token_fn(client_id, client_secret)
    ns = _dynamic_ns(region)
    base = _api_base(region)

    disc = discover_ruleset_and_house(token, region=region, house_id=house_id, getter=getter)
    ruleset_id = disc["ruleset_id"]
    house_url = disc["house_href"]
    log(
        f"discovered ruleset={ruleset_id} ({disc['ruleset_name']}, {disc['ruleset_mode']}) "
        f"house={house_id} ({disc['house_name']}, {disc['house_index_mode']})"
    )

    regular_payload, reg_headers = getter(house_url, token, timeout=TIMEOUT_S, max_retries=MAX_RETRIES)
    if not isinstance(regular_payload, dict):
        raise RuntimeError("Regular auctions response was empty or invalid")
    reg_last_mod = reg_headers.get("last-modified")
    regular_auctions = regular_payload.get("auctions") if isinstance(regular_payload.get("auctions"), list) else []
    if regular_payload.get("name"):
        disc["house_name"] = _extract_name(regular_payload.get("name")) or disc["house_name"]

    # Commodities URL: follow commodities.href first, fallback to explicit route
    comm_candidates: list[str] = []
    comm_obj = regular_payload.get("commodities")
    if isinstance(comm_obj, dict) and isinstance(comm_obj.get("href"), str):
        href = comm_obj["href"].strip()
        if _is_blizzard_api_url(href):
            comm_candidates.append(_ensure_namespace(href, ns))
    fallback_comm = f"{base}/data/wow/ruleset/{ruleset_id}/auctions/{house_id}/commodities?namespace={urllib.parse.quote(ns)}"
    if fallback_comm not in comm_candidates:
        comm_candidates.append(fallback_comm)

    comm_payload = None
    comm_headers: dict[str, str] = {}
    last_comm_err = None
    for idx, comm_url in enumerate(comm_candidates):
        try:
            comm_payload, comm_headers = getter(comm_url, token, timeout=TIMEOUT_S, max_retries=MAX_RETRIES)
            if isinstance(comm_payload, dict):
                break
        except Exception as e:  # noqa: BLE001
            last_comm_err = sanitize_error(e, (token, client_id, client_secret))
            log(f"commodities attempt {idx + 1}/{len(comm_candidates)} failed: {last_comm_err}")
    if not isinstance(comm_payload, dict):
        raise RuntimeError(f"Commodities fetch failed: {last_comm_err or 'empty response'}")

    comm_last_mod = comm_headers.get("last-modified")
    commodity_auctions = comm_payload.get("auctions") if isinstance(comm_payload.get("auctions"), list) else []
    last_modified = comm_last_mod or reg_last_mod

    elapsed = round(time.monotonic() - t0, 1)
    log(
        f"fetched full AH in {elapsed:.1f}s: regular={len(regular_auctions):,} "
        f"commodities={len(commodity_auctions):,} last_modified={last_modified or 'n/a'}"
    )
    return {
        "region": region,
        "namespace": ns,
        "ruleset_id": ruleset_id,
        "ruleset_name": disc["ruleset_name"],
        "ruleset_mode": disc["ruleset_mode"],
        "house_id": house_id,
        "house_name": disc["house_name"],
        "house_index_mode": disc["house_index_mode"],
        "last_modified": last_modified,
        "regular_last_modified": reg_last_mod,
        "commodities_last_modified": comm_last_mod,
        "regular_auctions": regular_auctions,
        "commodity_auctions": commodity_auctions,
        "regular_count": len(regular_auctions),
        "commodity_count": len(commodity_auctions),
        "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetch_duration_s": elapsed,
    }


# --------------------------------------------------------------------------- aggregation


def _weighted_quantile(sorted_lots: list[tuple[float, int]], total_qty: int, q: float) -> float:
    """Quantity-weighted quantile over ascending (unit_price, quantity) lots."""
    if not sorted_lots:
        return 0.0
    if len(sorted_lots) == 1 or total_qty <= 1:
        return sorted_lots[0][0]
    threshold = total_qty * q
    cum = 0
    for price, qty in sorted_lots:
        cum += qty
        if cum >= threshold:
            return price
    return sorted_lots[-1][0]


def _compute_anomaly_score(
    min_buyout: float,
    median: float,
    qty_within_5pct: int,
    total_qty: int,
    buyout_auctions: int,
    is_commodity: bool,
) -> float:
    """0-100 score combining net discount vs median, wall thinness, and supply."""
    if min_buyout <= 0 or median <= 0:
        return 0.0
    net_spread_pct = ((median * AH_CUT) - min_buyout) / min_buyout * 100.0
    if net_spread_pct <= 0:
        return 0.0
    spread_pts = min(45.0, net_spread_pct * 0.70)
    wall_ratio = qty_within_5pct / max(1, total_qty)
    wall_pts = max(0.0, 30.0 * (1.0 - min(1.0, wall_ratio / 0.60)))
    supply_pts = min(25.0, math.log10(max(1, total_qty) + 1.0) * 8.5 + (3.0 if is_commodity else 0.0))
    raw = spread_pts + wall_pts + supply_pts
    # Damp low-copper junk or ultra-thin outlier pairings
    if min_buyout < 100 or (median - min_buyout) < 500:
        raw *= 0.25
    if buyout_auctions < 3 and total_qty < 5:
        raw *= 0.55
    return round(max(0.0, min(100.0, raw)), 1)


def aggregate_auctions(regular_auctions: list[dict], commodity_auctions: list[dict]) -> dict[int, dict]:
    """Aggregate every listed item ID across regular and commodity auctions.

    Bid-only regular auctions (missing/zero buyout) are excluded from buyout
    price statistics while still counted in `auction_count` (and `bid_only_count`).
    """
    buckets: dict[int, dict] = {}

    def _ensure(iid: int, is_comm: bool) -> dict:
        b = buckets.get(iid)
        if b is None:
            b = {
                "is_commodity": is_comm,
                "lots": [],
                "auction_count": 0,
                "buyout_auction_count": 0,
                "bid_only_count": 0,
                "total_value_copper": 0.0,
            }
            buckets[iid] = b
        elif is_comm:
            b["is_commodity"] = True
        return b

    # Regular auctions (buyout is TOTAL stack buyout, NOT per-unit)
    for a in regular_auctions or []:
        if not isinstance(a, dict):
            continue
        item = a.get("item")
        iid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0:
            continue
        raw_qty = a.get("quantity")
        qty = max(1, int(raw_qty)) if isinstance(raw_qty, (int, float)) and not isinstance(raw_qty, bool) and raw_qty > 0 else 1
        b = _ensure(iid, False)
        b["auction_count"] += 1
        buyout = _num(a.get("buyout"))
        if buyout is None or buyout <= 0:
            b["bid_only_count"] += 1
            continue
        unit_price = buyout / qty
        b["buyout_auction_count"] += 1
        b["lots"].append((unit_price, qty))
        b["total_value_copper"] += buyout

    # Commodity auctions (unit_price is ALREADY per-unit in copper)
    for a in commodity_auctions or []:
        if not isinstance(a, dict):
            continue
        item = a.get("item")
        iid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0:
            continue
        raw_qty = a.get("quantity")
        qty = max(1, int(raw_qty)) if isinstance(raw_qty, (int, float)) and not isinstance(raw_qty, bool) and raw_qty > 0 else 1
        unit_price = _num(a.get("unit_price"))
        b = _ensure(iid, True)
        b["auction_count"] += 1
        if unit_price is None or unit_price <= 0:
            b["bid_only_count"] += 1
            continue
        b["buyout_auction_count"] += 1
        b["lots"].append((unit_price, qty))
        b["total_value_copper"] += unit_price * qty

    result: dict[int, dict] = {}
    for iid, b in buckets.items():
        lots = b["lots"]
        if not lots:
            # Pure bid-only item: skip buyout price statistics
            continue
        lots.sort(key=lambda x: x[0])
        total_qty = sum(q for _p, q in lots)
        min_f = lots[0][0]
        max_f = lots[-1][0]
        p10_f = _weighted_quantile(lots, total_qty, 0.10)
        p25_f = _weighted_quantile(lots, total_qty, 0.25)
        med_f = _weighted_quantile(lots, total_qty, 0.50)

        w5_limit = min_f * 1.05
        w15_limit = min_f * 1.15
        qty_5 = 0
        qty_15 = 0
        for price, qty in lots:
            if price <= w5_limit:
                qty_5 += qty
                qty_15 += qty
            elif price <= w15_limit:
                qty_15 += qty
            else:
                break

        spread_ratio = round(med_f / min_f, 3) if min_f > 0 else 1.0
        score = _compute_anomaly_score(
            min_f, med_f, qty_5, total_qty, b["buyout_auction_count"], b["is_commodity"]
        )
        # Compact order book (lowest price levels, equal prices merged) + single-listing metrics for Trap Shield.
        # In memory only: build_run_snapshot / history / scanners copy named fields, never "book".
        bm = trap_filters.book_metrics(lots, total_qty)
        result[iid] = {
            "item_id": iid,
            "is_commodity": b["is_commodity"],
            "min_buyout": int(round(min_f)),
            "p10": int(round(p10_f)),
            "p25": int(round(p25_f)),
            "median": int(round(med_f)),
            "max_buyout": int(round(max_f)),
            "total_qty": int(total_qty),
            "auction_count": int(b["auction_count"]),
            "buyout_auction_count": int(b["buyout_auction_count"]),
            "bid_only_count": int(b["bid_only_count"]),
            "qty_within_5pct": int(qty_5),
            "qty_within_15pct": int(qty_15),
            "spread_ratio": spread_ratio,
            "total_value_copper": int(round(b["total_value_copper"])),
            "anomaly_score": score,
            **bm,
        }
    return result


def summarize_auction_counts(
    regular_auctions: list[dict],
    commodity_auctions: list[dict],
    aggregated: dict[int, dict],
) -> dict:
    """Compute top-level live AH counts including bid-only regular listings."""
    reg_items: set[int] = set()
    comm_items: set[int] = set()
    bid_only = 0
    total_units = 0

    for a in regular_auctions or []:
        if not isinstance(a, dict):
            continue
        item = a.get("item")
        iid = item.get("id") if isinstance(item, dict) else None
        if isinstance(iid, int) and iid > 0:
            reg_items.add(iid)
        raw_qty = a.get("quantity")
        qty = max(1, int(raw_qty)) if isinstance(raw_qty, (int, float)) and not isinstance(raw_qty, bool) and raw_qty > 0 else 1
        total_units += qty
        buyout = _num(a.get("buyout"))
        if buyout is None or buyout <= 0:
            bid_only += 1

    for a in commodity_auctions or []:
        if not isinstance(a, dict):
            continue
        item = a.get("item")
        iid = item.get("id") if isinstance(item, dict) else None
        if isinstance(iid, int) and iid > 0:
            comm_items.add(iid)
        raw_qty = a.get("quantity")
        qty = max(1, int(raw_qty)) if isinstance(raw_qty, (int, float)) and not isinstance(raw_qty, bool) and raw_qty > 0 else 1
        total_units += qty

    all_ids = reg_items | comm_items
    total_value = sum(int(v.get("total_value_copper") or 0) for v in aggregated.values())
    return {
        "total_unique_items": len(all_ids),
        "priced_unique_items": len(aggregated),
        "regular_unique_items": len(reg_items),
        "commodity_unique_items": len(comm_items),
        "total_live_auctions": len(regular_auctions or []) + len(commodity_auctions or []),
        "regular_auctions": len(regular_auctions or []),
        "commodity_auctions": len(commodity_auctions or []),
        "bid_only_auctions": bid_only,
        "total_units_listed": int(total_units),
        "total_market_value_copper": int(total_value),
    }


# --------------------------------------------------------------------------- rolling 30-day history (.json.gz)


def load_full_ah_history(path: Path = HISTORY_PATH) -> dict:
    """Load compact gzipped full-AH history, returning an empty structure if missing.

    Reads v3 (daily snapshots only) and v4 (daily rollups + per-run snapshots) files unchanged; v3 files
    are upgraded on the next `update_full_ah_history` call. Use `get_runs` to read per-run snapshots
    from either version."""
    empty = {"version": HISTORY_VERSION, "house_id": DEFAULT_HOUSE_ID, "region": DEFAULT_REGION, "dates": [], "items": {}, "runs": []}
    if not path.exists():
        return empty
    try:
        raw = gzip.decompress(path.read_bytes())
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
            return empty
        data.setdefault("version", 3)
        data.setdefault("dates", [])
        if not isinstance(data.get("runs"), list):
            data.pop("runs", None)
        return data
    except (OSError, gzip.BadGzipFile, json.JSONDecodeError, UnicodeDecodeError) as e:
        log(f"WARN could not read {path.name} ({sanitize_error(e)}); starting fresh history")
        return empty


def save_full_ah_history(history: dict, path: Path = HISTORY_PATH) -> int:
    """Write compact gzipped full-AH history. Returns compressed byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(history, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    path.write_bytes(compressed)
    return len(compressed)


def update_full_ah_history(
    history: dict,
    aggregated: dict[int, dict],
    snapshot_date: str | None = None,
    max_days: int = HISTORY_MAX_DAYS,
    house_id: int = DEFAULT_HOUSE_ID,
    region: str = DEFAULT_REGION,
    run_ts: datetime | None = None,
    run_focus_ids: Iterable[int] | None = None,
    run_max_days: int = RUN_SNAPSHOT_DAYS,
    run_max_count: int = RUN_MAX_SNAPSHOTS,
) -> dict:
    """Upsert a daily rollup for all aggregated items (pruned to `max_days`) and, when `run_ts` is given,
    append a timestamped per-run snapshot (pruned to `run_max_days` / `run_max_count`).

    Daily rollups keep the v3 semantics exactly: one row per item per UTC day, holding the latest run of
    that day, so every existing reader (baselines, screeners) sees the same data as before. Older v3
    files are migrated in place: their daily rows become the rollups and the last day's rows, which were
    written at `updated_at_utc`, seed the first per-run snapshot (see `get_runs`)."""
    now = datetime.now(timezone.utc)
    day = snapshot_date or now.strftime("%Y-%m-%d")
    ref_dt = _parse_iso(day) or now
    cutoff_day = (ref_dt - timedelta(days=max_days - 1)).strftime("%Y-%m-%d")

    dates: list[str] = list(history.get("dates") or [])
    old_items: dict = history.get("items") or {}

    # Expand any legacy dict-form rows or indexed rows into date -> [min, med, qty, auctions]
    all_dates = set(d for d in dates if isinstance(d, str) and d >= cutoff_day)
    all_dates.add(day)
    kept_dates = sorted(all_dates)[-max_days:]
    kept_set = set(kept_dates)
    old_idx_to_date = {i: d for i, d in enumerate(dates)}
    new_date_to_idx = {d: i for i, d in enumerate(kept_dates)}

    new_items: dict[str, list[list[int]]] = {}
    for key, rows in old_items.items():
        if not isinstance(rows, list):
            continue
        by_date: dict[str, list[int]] = {}
        for row in rows:
            if isinstance(row, list) and len(row) >= 5:
                d_str = old_idx_to_date.get(row[0])
                if d_str and d_str in kept_set:
                    by_date[d_str] = [int(row[1]), int(row[2]), int(row[3]), int(row[4])]
            elif isinstance(row, dict) and isinstance(row.get("date"), str):
                d_str = row["date"][:10]
                if d_str in kept_set:
                    by_date[d_str] = [
                        int(row.get("min") or 0),
                        int(row.get("median") or 0),
                        int(row.get("qty") or 0),
                        int(row.get("auctions") or 0),
                    ]
        if by_date:
            new_items[str(key)] = [
                [new_date_to_idx[d], *vals] for d, vals in sorted(by_date.items())
            ]

    day_idx = new_date_to_idx[day]
    for iid, row in aggregated.items():
        s_id = str(iid)
        snap = [
            day_idx,
            int(row.get("min_buyout") or 0),
            int(row.get("median") or 0),
            int(row.get("total_qty") or 0),
            int(row.get("auction_count") or 0),
        ]
        existing = new_items.get(s_id)
        if existing is None:
            new_items[s_id] = [snap]
        elif existing and existing[-1][0] == day_idx:
            existing[-1] = snap
        else:
            # Replace if day_idx appears earlier (out-of-order backfill)
            replaced = False
            for i, ex in enumerate(existing):
                if ex[0] == day_idx:
                    existing[i] = snap
                    replaced = True
                    break
            if not replaced:
                existing.append(snap)
                existing.sort(key=lambda r: r[0])

    runs = list(get_runs(history))
    if run_ts is not None:
        new_run = build_run_snapshot(aggregated, run_ts, focus_ids=run_focus_ids)
        runs = [r for r in runs if r.get("ts") != new_run["ts"]] + [new_run]
    runs = prune_runs(runs, max_days=run_max_days, max_count=run_max_count)

    return {
        "version": HISTORY_VERSION,
        "house_id": house_id,
        "region": region,
        "dates": kept_dates,
        "updated_at_utc": (run_ts.astimezone(timezone.utc) if run_ts else now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": new_items,
        "run_columns": list(RUN_COLUMNS),
        "run_policy": {
            "max_days": run_max_days,
            "max_runs": run_max_count,
            "min_auctions": RUN_MIN_AUCTIONS,
            "min_qty": RUN_MIN_QTY,
            "min_buyout": RUN_MIN_BUYOUT,
        },
        "runs": runs,
    }


# --------------------------------------------------------------------------- per-run snapshots (history v4)


def _run_meta(ts: datetime) -> dict:
    """UTC timestamp plus America/Chicago date, hour and weekday (0=Mon .. 6=Sun) for a run."""
    utc = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    ct = utc.astimezone(CT)
    return {
        "ts": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ct_date": ct.strftime("%Y-%m-%d"),
        "ct_hour": ct.hour,
        "ct_wd": ct.weekday(),
    }


def run_universe_ok(min_buyout: int, total_qty: int, auctions: int) -> bool:
    """Liquid-universe filter for per-run snapshots (focus ids bypass it)."""
    return auctions >= RUN_MIN_AUCTIONS and total_qty >= RUN_MIN_QTY and min_buyout >= RUN_MIN_BUYOUT


def _encode_run_rows(rows: dict[int, tuple[int, int, int, int]]) -> list[list[int]]:
    ids = sorted(rows)
    cols: list[list[int]] = [[], [], [], [], []]
    prev = 0
    for iid in ids:
        mn, med, qty, auc = rows[iid]
        cols[0].append(iid - prev)
        cols[1].append(mn)
        cols[2].append(med - mn)
        cols[3].append(qty)
        cols[4].append(qty - auc)
        prev = iid
    return cols


def build_run_snapshot(aggregated: dict[int, dict], ts: datetime, focus_ids: Iterable[int] | None = None) -> dict:
    """Encode one scan run: liquid items plus any `focus_ids` that are listed right now."""
    focus = {int(i) for i in (focus_ids or []) if isinstance(i, int) or (isinstance(i, str) and i.isdigit())}
    rows: dict[int, tuple[int, int, int, int]] = {}
    for iid, row in aggregated.items():
        try:
            iid_i = int(iid)
        except (TypeError, ValueError):
            continue
        mn = int(row.get("min_buyout") or 0)
        if mn <= 0:
            continue
        med = int(row.get("median") or mn)
        qty = int(row.get("total_qty") or 0)
        auc = int(row.get("auction_count") or 0)
        if iid_i in focus or run_universe_ok(mn, qty, auc):
            rows[iid_i] = (mn, max(med, mn), qty, auc)
    return {**_run_meta(ts), "n": len(rows), "cols": _encode_run_rows(rows)}


def decode_run(run: dict) -> dict[int, tuple[int, int, int, int]]:
    """Decode a per-run snapshot into {item_id: (min_buyout, median, total_qty, auction_count)}."""
    cols = run.get("cols") if isinstance(run, dict) else None
    if not isinstance(cols, list) or len(cols) < 5:
        return {}
    out: dict[int, tuple[int, int, int, int]] = {}
    iid = 0
    for d_id, mn, d_med, qty, d_auc in zip(*cols[:5]):
        iid += int(d_id)
        out[iid] = (int(mn), int(mn) + int(d_med), int(qty), int(qty) - int(d_auc))
    return out


def _seed_runs_from_v3(history: dict) -> list[dict]:
    """A v3 file's newest daily rows were all written by the run at `updated_at_utc`, so they are a genuine
    timestamped snapshot. Older v3 rows have no known run time and stay daily rollups only."""
    dates = history.get("dates") or []
    ts = _parse_iso(history.get("updated_at_utc"))
    if not dates or ts is None or ts.astimezone(timezone.utc).strftime("%Y-%m-%d") != dates[-1]:
        return []
    last_idx = len(dates) - 1
    rows: dict[int, tuple[int, int, int, int]] = {}
    for key, item_rows in (history.get("items") or {}).items():
        if not (isinstance(item_rows, list) and item_rows and str(key).isdigit()):
            continue
        r = item_rows[-1]
        if isinstance(r, list) and len(r) >= 5 and r[0] == last_idx:
            mn, med, qty, auc = int(r[1]), int(r[2]), int(r[3]), int(r[4])
            if mn > 0 and run_universe_ok(mn, qty, auc):
                rows[int(key)] = (mn, max(med, mn), qty, auc)
    if not rows:
        return []
    return [{**_run_meta(ts), "n": len(rows), "cols": _encode_run_rows(rows), "seeded_from": "v3_daily"}]


def get_runs(history: dict | None) -> list[dict]:
    """Per-run snapshots, oldest first. v4: the stored `runs`; v3: one run seeded from the newest daily rows."""
    if not isinstance(history, dict):
        return []
    runs = history.get("runs")
    if isinstance(runs, list):
        return sorted((r for r in runs if isinstance(r, dict) and isinstance(r.get("ts"), str)), key=lambda r: r["ts"])
    if int(history.get("version") or 3) < 4:
        return _seed_runs_from_v3(history)
    return []


def prune_runs(runs: list[dict], max_days: int = RUN_SNAPSHOT_DAYS, max_count: int = RUN_MAX_SNAPSHOTS) -> list[dict]:
    """Keep runs within `max_days` of the newest run, then at most `max_count` newest runs."""
    runs = sorted((r for r in runs if isinstance(r, dict) and _parse_iso(r.get("ts"))), key=lambda r: r["ts"])
    if not runs:
        return []
    newest = _parse_iso(runs[-1]["ts"])
    cutoff = newest - timedelta(days=max_days)
    kept = [r for r in runs if _parse_iso(r["ts"]) >= cutoff]
    return kept[-max_count:] if max_count > 0 else []


def build_run_index(history: dict | None, item_ids: Iterable[int] | None = None) -> tuple[list[dict], dict[int, list[tuple]]]:
    """Decode all runs once. Returns (run_meta_list, {item_id: [(run_idx, min, median, qty, auctions), ...]}).

    `item_ids` restricts the index to the items of interest (much smaller memory footprint)."""
    wanted = {int(i) for i in item_ids} if item_ids is not None else None
    metas: list[dict] = []
    index: dict[int, list[tuple]] = {}
    for idx, run in enumerate(get_runs(history)):
        metas.append({k: run.get(k) for k in ("ts", "ct_date", "ct_hour", "ct_wd")})
        for iid, (mn, med, qty, auc) in decode_run(run).items():
            if wanted is None or iid in wanted:
                index.setdefault(iid, []).append((idx, mn, med, qty, auc))
    return metas, index


def get_item_history(history: dict, item_id: int | str) -> list[dict]:
    """Return expanded list of {date, min, median, qty, auctions} dicts for item_id."""
    dates = history.get("dates") or []
    rows = (history.get("items") or {}).get(str(item_id)) or []
    out: list[dict] = []
    for row in rows:
        if isinstance(row, list) and len(row) >= 5:
            idx = row[0]
            if isinstance(idx, int) and 0 <= idx < len(dates):
                out.append(
                    {
                        "date": dates[idx],
                        "min": int(row[1]),
                        "median": int(row[2]),
                        "qty": int(row[3]),
                        "auctions": int(row[4]),
                    }
                )
        elif isinstance(row, dict) and isinstance(row.get("date"), str):
            out.append(
                {
                    "date": row["date"][:10],
                    "min": int(row.get("min") or 0),
                    "median": int(row.get("median") or 0),
                    "qty": int(row.get("qty") or 0),
                    "auctions": int(row.get("auctions") or 0),
                }
            )
    out.sort(key=lambda r: r["date"])
    return out


def _simple_median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def compute_history_baselines(history: dict, item_id: int | str, current_min: float | None = None) -> dict:
    """Compute 14d/30d rolling baselines for an item from full_ah_history."""
    pts = get_item_history(history, item_id)
    if not pts:
        return {
            "median_14d": None,
            "median_30d": None,
            "avg_qty_14d": None,
            "days_observed": 0,
            "pct_vs_14d_median": None,
            "pct_vs_30d_median": None,
        }
    ref_dt = _parse_iso(pts[-1]["date"])
    # If history tracks multiple items, anchor relative to latest global date when available
    dates = history.get("dates") or []
    if dates:
        g_dt = _parse_iso(dates[-1])
        if g_dt and (ref_dt is None or g_dt > ref_dt):
            ref_dt = g_dt

    cutoff_14 = (ref_dt - timedelta(days=13)).strftime("%Y-%m-%d") if ref_dt else ""
    cutoff_30 = (ref_dt - timedelta(days=29)).strftime("%Y-%m-%d") if ref_dt else ""

    pts_14 = [p for p in pts if (not cutoff_14 or p["date"] >= cutoff_14)]
    pts_30 = [p for p in pts if (not cutoff_30 or p["date"] >= cutoff_30)]

    med_14_vals = [float(p["median"]) for p in pts_14 if p["median"] > 0]
    med_30_vals = [float(p["median"]) for p in pts_30 if p["median"] > 0]
    qty_14_vals = [float(p["qty"]) for p in pts_14 if p["qty"] >= 0]

    med_14 = _simple_median(med_14_vals)
    med_30 = _simple_median(med_30_vals)
    avg_qty_14 = (sum(qty_14_vals) / len(qty_14_vals)) if qty_14_vals else None

    obs_min = current_min if (isinstance(current_min, (int, float)) and current_min > 0) else (pts[-1]["min"] or None)
    pct_14 = round((obs_min - med_14) / med_14 * 100.0, 1) if (obs_min and med_14 and med_14 > 0) else None
    pct_30 = round((obs_min - med_30) / med_30 * 100.0, 1) if (obs_min and med_30 and med_30 > 0) else None

    return {
        "median_14d": int(round(med_14)) if med_14 is not None else None,
        "median_30d": int(round(med_30)) if med_30 is not None else None,
        "avg_qty_14d": round(avg_qty_14, 1) if avg_qty_14 is not None else None,
        "days_observed": len({p["date"] for p in pts}),
        "pct_vs_14d_median": pct_14,
        "pct_vs_30d_median": pct_30,
    }


# --------------------------------------------------------------------------- incremental item catalog


def load_item_catalog(path: Path = CATALOG_PATH) -> dict:
    if not path.exists():
        return {MISSES_KEY: {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {MISSES_KEY: {}}
        if not isinstance(data.get(MISSES_KEY), dict):
            data[MISSES_KEY] = {}
        return data
    except (OSError, json.JSONDecodeError):
        return {MISSES_KEY: {}}


def save_item_catalog(catalog: dict, path: Path = CATALOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Sort numeric keys cleanly while keeping _misses last
    misses = catalog.get(MISSES_KEY) if isinstance(catalog.get(MISSES_KEY), dict) else {}
    ordered: dict = {}
    for k in sorted((k for k in catalog if k != MISSES_KEY), key=lambda x: int(x) if x.isdigit() else 999999999):
        ordered[k] = catalog[k]
    ordered[MISSES_KEY] = dict(sorted(misses.items()))
    path.write_text(json.dumps(ordered, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def _upsert_catalog_entry(
    catalog: dict,
    item_id: int | str,
    name: str,
    category: str | None = None,
    quality: str | None = None,
    vendor_sell: int | None = None,
    source: str = "seed",
) -> bool:
    nm = str(name or "").strip()
    if not nm:
        return False
    key = str(int(item_id)) if isinstance(item_id, int) or (isinstance(item_id, str) and item_id.isdigit()) else None
    if not key or int(key) <= 0:
        return False
    existing = catalog.get(key) if isinstance(catalog.get(key), dict) else {}
    cat = category or existing.get("category") or _classify_item(nm)
    qual = quality if quality is not None else existing.get("quality")
    vsell = int(vendor_sell) if isinstance(vendor_sell, (int, float)) and not isinstance(vendor_sell, bool) else existing.get("vendor_sell")
    # Preserve richer metadata when already present
    entry = {
        "name": nm,
        "category": cat,
        "quality": qual,
        "vendor_sell": vsell,
        "source": existing.get("source") if (existing.get("name") and source == "id_cache") else source,
    }
    if existing == entry:
        return False
    catalog[key] = entry
    # Remove from misses cache if newly resolved
    misses = catalog.get(MISSES_KEY)
    if isinstance(misses, dict):
        misses.pop(key, None)
    return True


def seed_item_catalog(
    catalog: dict,
    tracked: dict[str, tuple[int, str]] | None = None,
    item_ids_cache: dict[str, int] | None = None,
    forever_ah_items: list[dict] | None = None,
    crafting: dict[str, list] | None = None,
    deals: list[dict] | None = None,
    movers: dict | None = None,
) -> int:
    """Seed catalog from TRACKED, item_ids_cache.json, and Forever AH run data."""
    updated = 0
    for _key, pair in (tracked or {}).items():
        if isinstance(pair, (tuple, list)) and len(pair) == 2:
            iid, nm = pair
            if isinstance(iid, int) and nm:
                if _upsert_catalog_entry(catalog, iid, nm, category=_classify_item(nm), source="tracked"):
                    updated += 1

    for nm, iid in (item_ids_cache or {}).items():
        if isinstance(iid, int) and nm:
            if str(iid) not in catalog:
                if _upsert_catalog_entry(catalog, iid, nm, category=_classify_item(nm), source="id_cache"):
                    updated += 1

    for it in forever_ah_items or []:
        if not isinstance(it, dict):
            continue
        iid = it.get("item_id")
        nm = it.get("name")
        if isinstance(iid, int) and nm:
            cat = it.get("category") or _classify_item(nm, it.get("item_class") or "", it.get("item_subclass") or "")
            if _upsert_catalog_entry(
                catalog, iid, nm, category=cat, quality=it.get("quality"),
                vendor_sell=it.get("vendor_sell"), source="forever_ah",
            ):
                updated += 1

    for prof_rows in (crafting or {}).values():
        if not isinstance(prof_rows, list):
            continue
        for r in prof_rows:
            if not isinstance(r, dict):
                continue
            item = r.get("item") or {}
            if isinstance(item.get("item_id"), int) and item.get("name"):
                if _upsert_catalog_entry(
                    catalog, item["item_id"], item["name"],
                    category=_classify_item(item["name"]), quality=item.get("quality"), source="forever_ah_craft",
                ):
                    updated += 1
            for g in r.get("reagents") or []:
                if isinstance(g, dict) and isinstance(g.get("item_id"), int) and g.get("name"):
                    if str(g["item_id"]) not in catalog:
                        if _upsert_catalog_entry(
                            catalog, g["item_id"], g["name"],
                            category=_classify_item(g["name"]), source="forever_ah_reagent",
                        ):
                            updated += 1

    for d in deals or []:
        if isinstance(d, dict) and isinstance(d.get("item_id"), int) and d.get("name"):
            if str(d["item_id"]) not in catalog:
                if _upsert_catalog_entry(
                    catalog, d["item_id"], d["name"],
                    category=_classify_item(d["name"]), quality=d.get("quality"), source="forever_ah_deal",
                ):
                    updated += 1

    for win in ("h24", "d7"):
        block = (movers or {}).get(win) or {}
        for side in ("risers", "fallers"):
            for m in block.get(side) or []:
                if isinstance(m, dict) and isinstance(m.get("item_id"), int) and m.get("name"):
                    if str(m["item_id"]) not in catalog:
                        cat = _classify_item(m["name"], m.get("item_class") or "", m.get("item_subclass") or "")
                        if _upsert_catalog_entry(
                            catalog, m["item_id"], m["name"],
                            category=cat, quality=m.get("quality"), source="forever_ah_mover",
                        ):
                            updated += 1
    return updated


def _is_recent_miss(catalog: dict, item_id: int, now: datetime) -> bool:
    misses = catalog.get(MISSES_KEY)
    if not isinstance(misses, dict):
        return False
    ts = misses.get(str(item_id))
    dt = _parse_iso(ts) if isinstance(ts, str) else None
    if dt is None:
        return False
    return (now - dt) < timedelta(days=MISS_CACHE_DAYS)


def _parse_bnet_item_payload(payload: dict, source: str) -> dict | None:
    name = _extract_name(payload.get("name"))
    if not name:
        return None
    item_class = _extract_name((payload.get("item_class") or {}).get("name"))
    item_subclass = _extract_name((payload.get("item_subclass") or {}).get("name"))
    qual_obj = payload.get("quality") or {}
    quality = _extract_name(qual_obj.get("name")) or _extract_name(qual_obj.get("type")) or None
    vsell = payload.get("sell_price")
    if not isinstance(vsell, (int, float)) or isinstance(vsell, bool):
        vsell = None
    return {
        "name": name,
        "category": _classify_item(name, item_class, item_subclass),
        "quality": quality,
        "vendor_sell": int(vsell) if vsell is not None else None,
        "source": source,
    }


def enrich_item_catalog(
    catalog: dict,
    candidate_ids: list[int],
    client_id: str | None = None,
    client_secret: str | None = None,
    region: str = DEFAULT_REGION,
    max_lookups: int = MAX_CATALOG_LOOKUPS,
    forever_ah_lookup: Callable[[int], dict | None] | None = None,
    getter: Callable = bnet_get_json,
    token_fn: Callable = get_oauth_token,
    now: datetime | None = None,
    sleep_s: float = ITEM_LOOKUP_INTERVAL_S,
) -> int:
    """Resolve up to `max_lookups` unknown item IDs via Blizzard static APIs + Forever AH.

    Lookup chain:
      1. static-forever-{region}
      2. static-classic1x-{region}  (covers ~43% of Classic greens/blues that 404 on forever)
      3. Forever AH /v1/items/{id} callback (optional)
    Caches 404 misses with timestamp under `_misses` so runs don't hammer 404s.
    """
    now = now or datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    misses = catalog.setdefault(MISSES_KEY, {})

    missing: list[int] = []
    seen: set[int] = set()
    for iid in candidate_ids:
        if not isinstance(iid, int) or iid <= 0 or iid in seen:
            continue
        seen.add(iid)
        if isinstance(catalog.get(str(iid)), dict) and catalog[str(iid)].get("name"):
            continue
        if _is_recent_miss(catalog, iid, now):
            continue
        missing.append(iid)
        if len(missing) >= max_lookups:
            break

    if not missing:
        return 0

    token: str | None = None
    if client_id and client_secret:
        try:
            token = token_fn(client_id, client_secret)
        except Exception as e:  # noqa: BLE001
            log(f"WARN catalog OAuth failed ({sanitize_error(e, (client_id, client_secret))}); skipping Blizzard item lookups")

    base = _api_base(region)
    ns_forever, ns_classic = _static_namespaces(region)
    resolved = 0

    for iid in missing:
        entry = None
        if token:
            for src_name, ns in (("bnet_forever", ns_forever), ("bnet_classic1x", ns_classic)):
                url = f"{base}/data/wow/item/{iid}?namespace={urllib.parse.quote(ns)}&locale=en_US"
                try:
                    if sleep_s > 0:
                        time.sleep(sleep_s)
                    payload, _ = getter(url, token, timeout=ITEM_TIMEOUT_S, max_retries=1, allow_404=True)
                    if payload:
                        entry = _parse_bnet_item_payload(payload, src_name)
                        if entry:
                            break
                except Exception as e:  # noqa: BLE001
                    log(f"WARN item {iid} lookup ({ns}) failed: {sanitize_error(e, (token,))}")

        if not entry and forever_ah_lookup:
            try:
                fah = forever_ah_lookup(iid)
                if isinstance(fah, dict):
                    item_obj = fah.get("item") if isinstance(fah.get("item"), dict) else fah
                    nm = str(item_obj.get("name") or "").strip()
                    if nm:
                        entry = {
                            "name": nm,
                            "category": _classify_item(
                                nm, str(item_obj.get("item_class") or ""), str(item_obj.get("item_subclass") or "")
                            ),
                            "quality": item_obj.get("quality"),
                            "vendor_sell": (
                                int(item_obj["sell_price"])
                                if isinstance(item_obj.get("sell_price"), (int, float))
                                and not isinstance(item_obj.get("sell_price"), bool)
                                else None
                            ),
                            "source": "forever_ah_item",
                        }
            except Exception as e:  # noqa: BLE001
                log(f"WARN Forever AH item {iid} fallback failed: {sanitize_error(e)}")

        if entry:
            _upsert_catalog_entry(
                catalog, iid, entry["name"], entry["category"],
                entry["quality"], entry["vendor_sell"], entry["source"],
            )
            resolved += 1
        else:
            misses[str(iid)] = now_iso

    log(f"catalog lookups: attempted={len(missing)} resolved={resolved} misses_cached={len(missing) - resolved}")
    return len(missing)


def attach_catalog_metadata(summary: dict, catalog: dict) -> dict:
    """Attach resolved item names/categories/quality/vendor_sell onto scanner lists."""
    for bucket in ("underpriced_snipes", "thin_supply_resets", "buyout_wall_traps", "high_velocity_flips"):
        for row in summary.get(bucket) or []:
            iid = row.get("item_id")
            meta = catalog.get(str(iid)) if isinstance(catalog.get(str(iid)), dict) else None
            if meta and meta.get("name"):
                row["name"] = meta["name"]
                row["category"] = meta.get("category") or row.get("category") or "other"
                row["quality"] = meta.get("quality")
                row["vendor_sell"] = meta.get("vendor_sell")
            elif not row.get("name"):
                row["name"] = f"Item #{iid}"
                row.setdefault("category", "other")
    summary["catalog_items_count"] = sum(1 for k in catalog if k != MISSES_KEY)
    return summary


# --------------------------------------------------------------------------- opportunity scanner


def scan_full_ah_opportunities(
    aggregated: dict[int, dict],
    history: dict,
    catalog: dict,
    meta: dict | None = None,
    ah_stats: dict | None = None,
    forever_ah_by_id: dict[int, dict] | None = None,
    max_per_bucket: int = 25,
) -> dict:
    """Scan all aggregated items across the full AH and classify opportunities/traps."""
    meta = meta or {}
    ah_stats = ah_stats or {}
    fah_map = forever_ah_by_id or {}

    snipes: list[dict] = []
    resets: list[dict] = []
    traps: list[dict] = []
    flips: list[dict] = []

    for iid, row in aggregated.items():
        min_b = row["min_buyout"]
        p25 = row["p25"]
        med = row["median"]
        qty = row["total_qty"]
        aucs = row["auction_count"]
        b_aucs = row.get("buyout_auction_count", aucs)
        qty_5 = row["qty_within_5pct"]
        qty_15 = row["qty_within_15pct"]
        spread_ratio = row["spread_ratio"]
        total_val = row["total_value_copper"]
        is_comm = bool(row["is_commodity"])
        score = row["anomaly_score"]

        if min_b <= 0 or (min_b < 100 and med < 5000):
            continue

        cat_entry = catalog.get(str(iid)) if isinstance(catalog.get(str(iid)), dict) else {}
        fah = fah_map.get(iid) or {}
        name = cat_entry.get("name") or fah.get("name") or f"Item #{iid}"
        category = cat_entry.get("category") or fah.get("category") or "other"

        base = compute_history_baselines(history, iid, current_min=min_b)
        days_obs = base["days_observed"]
        med_14 = base["median_14d"]
        med_30 = base["median_30d"]
        avg_qty_14 = base["avg_qty_14d"]

        has_history = days_obs >= 3 and bool(med_14 and med_14 > 0)
        ref_price = med_14 if has_history else med
        ref_source = "14d_median" if has_history else "snapshot_median"
        if not ref_price or ref_price <= 0:
            continue

        disc_pct = round((1.0 - min_b / ref_price) * 100.0, 1)
        net_profit = int(round(ref_price * AH_CUT)) - min_b
        net_roi_pct = round(net_profit / min_b * 100.0, 1)
        wall_5 = qty_5 / max(1, qty)
        wall_15 = qty_15 / max(1, qty)

        rec_base = {
            "item_id": iid,
            "name": name,
            "category": category,
            "quality": cat_entry.get("quality"),
            "vendor_sell": cat_entry.get("vendor_sell"),
            "is_commodity": is_comm,
            "min_buyout": min_b,
            "p10": row["p10"],
            "p25": p25,
            "median": med,
            "median_14d": med_14,
            "median_30d": med_30,
            "ref_price": int(round(ref_price)),
            "ref_source": ref_source,
            "discount_pct": disc_pct,
            "net_unit_profit": net_profit,
            "net_roi_pct": net_roi_pct,
            "spread_ratio": spread_ratio,
            "total_qty": qty,
            "auction_count": aucs,
            "qty_within_5pct": qty_5,
            "qty_within_15pct": qty_15,
            "wall_ratio_5pct": round(wall_5, 3),
            "wall_ratio_15pct": round(wall_15, 3),
            "total_value_copper": total_val,
            "days_observed": days_obs,
            "avg_qty_14d": avg_qty_14,
            "sold_per_day": fah.get("sold_per_day"),
            "anomaly_score": score,
        }

        # 1. Buyout-wall traps (flag huge walls near min buyout to warn Gemini/user)
        is_wall_trap = (
            (qty_5 >= 100 and wall_5 >= 0.55)
            or (qty_5 >= 500 and wall_5 >= 0.35)
            or (not is_comm and b_aucs >= 25 and wall_5 >= 0.65)
        )
        if is_wall_trap and (total_val >= 500_000 or disc_pct >= 10.0):
            trap_row = {
                **rec_base,
                "signal": "buyout_wall_trap",
                "reason": f"{qty_5:,} units ({wall_5 * 100:.0f}% of supply) stacked within 5% of min",
            }
            traps.append(trap_row)

        # 2. Underpriced snipes
        if has_history:
            snipe_ok = (
                disc_pct >= 15.0
                and net_profit >= 2_500
                and net_roi_pct >= 12.0
                and wall_5 <= 0.45
                and not is_wall_trap
            )
            snipe_reason = f"{disc_pct:.0f}% below 14d median ({net_roi_pct:+.0f}% net ROI after 5% cut)"
        else:
            # Warmup guard: require multiple listings and p25 confirmation to reject 1-item outliers
            snipe_ok = (
                disc_pct >= 18.0
                and p25 >= min_b * 1.10
                and b_aucs >= 4
                and net_profit >= 2_500
                and net_roi_pct >= 12.0
                and wall_5 <= 0.45
                and not is_wall_trap
            )
            snipe_reason = f"{disc_pct:.0f}% below AH median, p25 confirms ({b_aucs} listings)"
        if snipe_ok:
            snipes.append({**rec_base, "signal": "underpriced_snipe", "reason": snipe_reason})

        # 3. Thin-supply resets
        has_real_value = ref_price >= 10_000 or med >= 10_000
        if has_history and avg_qty_14:
            thin_ok = qty_15 <= max(3, avg_qty_14 * 0.20) and qty_15 <= 15
            thin_reason = f"Only {qty_15} units within 15% of min vs {avg_qty_14:.0f} avg 14d supply"
        else:
            thin_ok = qty_15 <= 5 and qty >= 8 and wall_15 <= 0.25 and b_aucs >= 3
            thin_reason = f"Only {qty_15}/{qty} units within 15% of min ({spread_ratio:.2f}x spread)"
        if has_real_value and thin_ok and (ref_price * AH_CUT >= min_b * 1.20) and not is_wall_trap:
            resets.append({**rec_base, "signal": "thin_supply_reset", "reason": thin_reason})

        # 4. High-velocity flips (liquid commodity or deep regular markets with clean spread)
        if (
            (is_comm or b_aucs >= 20)
            and qty >= 100
            and total_val >= 1_000_000
            and min_b >= 200
            and 1.12 <= spread_ratio <= 4.0
            and wall_5 <= 0.35
            and net_roi_pct >= 6.0
            and not is_wall_trap
        ):
            flips.append(
                {
                    **rec_base,
                    "signal": "high_velocity_flip",
                    "reason": f"{qty:,} listed ({spread_ratio:.2f}x med/min, {wall_5 * 100:.0f}% wall depth)",
                }
            )

    snipes.sort(
        key=lambda r: (r["anomaly_score"], min(r["net_unit_profit"], 500_000), r["net_roi_pct"]),
        reverse=True,
    )
    resets.sort(
        key=lambda r: (r["anomaly_score"], r["net_unit_profit"]),
        reverse=True,
    )
    traps.sort(
        key=lambda r: (r["wall_ratio_5pct"] * max(r["total_value_copper"], 1), r["qty_within_5pct"]),
        reverse=True,
    )
    flips.sort(
        key=lambda r: (r["net_roi_pct"] * math.log10(max(r["total_value_copper"], 10)), r["anomaly_score"]),
        reverse=True,
    )

    snipes_top = snipes[:max_per_bucket]
    resets_top = resets[: min(20, max_per_bucket)]
    traps_top = traps[: min(20, max_per_bucket)]
    flips_top = flips[: min(20, max_per_bucket)]

    return {
        "enabled": True,
        "mode": "bnet_full_ah_hybrid",
        "region": meta.get("region", DEFAULT_REGION),
        "namespace": meta.get("namespace", _dynamic_ns(meta.get("region", DEFAULT_REGION))),
        "ruleset_id": meta.get("ruleset_id", DEFAULT_RULESET_ID),
        "ruleset_name": meta.get("ruleset_name", "Normal"),
        "ruleset_mode": meta.get("ruleset_mode", "discovered"),
        "house_id": meta.get("house_id", DEFAULT_HOUSE_ID),
        "house_name": meta.get("house_name", f"US House {DEFAULT_HOUSE_ID}"),
        "house_index_mode": meta.get("house_index_mode", "discovered"),
        "last_modified": meta.get("last_modified"),
        "regular_last_modified": meta.get("regular_last_modified"),
        "commodities_last_modified": meta.get("commodities_last_modified"),
        "fetched_at_utc": meta.get("fetched_at_utc"),
        "fetch_duration_s": meta.get("fetch_duration_s"),
        "total_unique_items": ah_stats.get("total_unique_items", len(aggregated)),
        "priced_unique_items": ah_stats.get("priced_unique_items", len(aggregated)),
        "regular_unique_items": ah_stats.get("regular_unique_items", 0),
        "commodity_unique_items": ah_stats.get("commodity_unique_items", 0),
        "total_live_auctions": ah_stats.get("total_live_auctions", 0),
        "regular_auctions": ah_stats.get("regular_auctions", 0),
        "commodity_auctions": ah_stats.get("commodity_auctions", 0),
        "bid_only_auctions": ah_stats.get("bid_only_auctions", 0),
        "total_units_listed": ah_stats.get("total_units_listed", 0),
        "total_market_value_copper": ah_stats.get("total_market_value_copper", 0),
        "history_days_count": len(history.get("dates") or []),
        "history_items_count": len(history.get("items") or {}),
        "catalog_items_count": sum(1 for k in catalog if k != MISSES_KEY),
        "catalog_lookups_performed": 0,
        "opportunity_counts": {
            "underpriced_snipes": len(snipes),
            "thin_supply_resets": len(resets),
            "buyout_wall_traps": len(traps),
            "high_velocity_flips": len(flips),
        },
        "underpriced_snipes": snipes_top,
        "thin_supply_resets": resets_top,
        "buyout_wall_traps": traps_top,
        "high_velocity_flips": flips_top,
    }


def collect_priority_unknown_ids(summary: dict, catalog: dict, limit: int = MAX_CATALOG_LOOKUPS) -> list[int]:
    """Pick top flagged item IDs missing from catalog (round-robin across buckets)."""
    buckets = [
        summary.get("underpriced_snipes") or [],
        summary.get("high_velocity_flips") or [],
        summary.get("thin_supply_resets") or [],
        summary.get("buyout_wall_traps") or [],
    ]
    out: list[int] = []
    seen: set[int] = set()
    max_len = max((len(b) for b in buckets), default=0)
    for i in range(max_len):
        for b in buckets:
            if i >= len(b):
                continue
            iid = b[i].get("item_id")
            if not isinstance(iid, int) or iid in seen:
                continue
            entry = catalog.get(str(iid))
            if isinstance(entry, dict) and entry.get("name"):
                continue
            seen.add(iid)
            out.append(iid)
            if len(out) >= limit:
                return out
    return out


# --------------------------------------------------------------------------- overnight buy-before-bed screener


def _resolve_ct(now_ct: datetime | None) -> datetime:
    if isinstance(now_ct, datetime):
        return now_ct.astimezone(CT) if now_ct.tzinfo else now_ct.replace(tzinfo=CT)
    return datetime.now(CT)


def _is_reset_eve_ct(now_ct: datetime) -> bool:
    wd = now_ct.weekday()
    hr = now_ct.hour
    return (wd == 0 and hr >= 17) or (wd == 1 and hr < 9)


def _pick_overnight_sell_window(
    now_ct: datetime,
    cm: dict | None,
    spd: float | None,
) -> tuple[str, str, float | None, float | None]:
    """Return (best_sell_window_ct, relist_duration, overnight_dip_pct, reset_boost_pct)."""
    overnight_dip_pct: float | None = None
    reset_boost_pct: float | None = None
    peak_prem_pct: float | None = None
    dow_note = ""

    if isinstance(cm, dict):
        ow = cm.get("overnight_window") or {}
        if isinstance(ow.get("late_night_vs_daytime_pct"), (int, float)):
            overnight_dip_pct = round(float(ow["late_night_vs_daytime_pct"]), 1)
        pvo = cm.get("peak_vs_offpeak") or {}
        if isinstance(pvo.get("reset_vs_midweek_pct"), (int, float)):
            reset_boost_pct = round(float(pvo["reset_vs_midweek_pct"]), 1)
        if isinstance(pvo.get("peak_premium_pct"), (int, float)):
            peak_prem_pct = round(float(pvo["peak_premium_pct"]), 1)
        dow = cm.get("day_of_week_avg") or {}
        if isinstance(dow, dict) and dow:
            ranked_days = [
                (day, info.get("rel_pct"))
                for day, info in dow.items()
                if isinstance(info, dict) and isinstance(info.get("rel_pct"), (int, float))
            ]
            if ranked_days:
                best_day, best_rel = max(ranked_days, key=lambda x: x[1])
                if best_rel >= 3.0:
                    dow_note = best_day

    is_reset_eve = _is_reset_eve_ct(now_ct)
    if is_reset_eve and (reset_boost_pct is None or reset_boost_pct >= 0.0):
        return OVERNIGHT_SELL_WINDOW_RESET_CT, "8h", overnight_dip_pct, reset_boost_pct
    if now_ct.weekday() == 6 and reset_boost_pct is not None and reset_boost_pct >= 4.0:
        return OVERNIGHT_SELL_WINDOW_RESET_CT, "24h", overnight_dip_pct, reset_boost_pct
    if peak_prem_pct is not None and peak_prem_pct >= 4.0 and (overnight_dip_pct is None or peak_prem_pct >= abs(overnight_dip_pct)):
        return OVERNIGHT_SELL_WINDOW_PEAK_CT, "24h", overnight_dip_pct, reset_boost_pct
    if overnight_dip_pct is not None and overnight_dip_pct <= -2.0:
        return OVERNIGHT_SELL_WINDOW_DEFAULT_CT, "8h", overnight_dip_pct, reset_boost_pct
    if dow_note == "Tue" and now_ct.weekday() in (0, 1):
        return OVERNIGHT_SELL_WINDOW_RESET_CT, "8h", overnight_dip_pct, reset_boost_pct
    dur = "24h" if (spd is not None and spd < 120.0) else "8h"
    return OVERNIGHT_SELL_WINDOW_DEFAULT_CT, dur, overnight_dip_pct, reset_boost_pct


def screen_overnight_candidates(
    aggregated: dict[int, dict],
    history: dict | None = None,
    catalog: dict | None = None,
    forever_ah_by_id: dict[int, dict] | None = None,
    cycle_metrics: dict[str, dict] | None = None,
    now_ct: datetime | None = None,
    bankroll_g: float = 250.0,
    max_candidates: int = 15,
) -> dict:
    """Screen full-AH (or fallback) snapshot for liquid overnight buy-before-bed flips.

    Targets dips during the 10:00 PM-2:00 AM CT window intended to relist into
    next morning/prime (10 AM-7 PM CT) or Tuesday 9:00 AM CT weekly reset demand.
    Works during history warmup (falls back to snapshot median with p25 confirmation).
    """
    ct_now = _resolve_ct(now_ct)
    hist = history if isinstance(history, dict) else {"dates": [], "items": {}}
    cat = catalog if isinstance(catalog, dict) else {}
    fah_map = forever_ah_by_id if isinstance(forever_ah_by_id, dict) else {}
    cycles = cycle_metrics if isinstance(cycle_metrics, dict) else {}

    bankroll_val = float(bankroll_g) if isinstance(bankroll_g, (int, float)) and bankroll_g > 0 else 250.0
    max_budget_copper = int(round(bankroll_val * OVERNIGHT_MAX_BUDGET_PCT * 10000.0))
    overnight_allocation_g = round(bankroll_val * OVERNIGHT_ALLOCATION_PCT, 2)

    if _is_reset_eve_ct(ct_now):
        default_sell_window = OVERNIGHT_SELL_WINDOW_RESET_CT
    else:
        default_sell_window = f"{OVERNIGHT_SELL_WINDOW_DEFAULT_CT} (Tue 9:00 AM CT reset)"

    candidates: list[dict] = []
    rejected_pool: list[tuple[float, dict]] = []
    rejection_reasons: dict[str, int] = {}
    has_history_count = 0
    with_cycle_count = 0
    trap_blocked: list[dict] = []

    def _reject(name: str, iid: int, category: str, flag: str, reason: str, priority: float) -> None:
        rejection_reasons[flag] = rejection_reasons.get(flag, 0) + 1
        rejected_pool.append(
            (
                priority,
                {
                    "item_id": iid,
                    "item_name": name,
                    "category": category,
                    "flag": flag,
                    "reason": reason,
                },
            )
        )

    for iid, row in (aggregated or {}).items():
        if not isinstance(row, dict):
            continue
        min_b = _num(row.get("min_buyout"))
        if not min_b or min_b <= 0:
            continue
        p25 = _num(row.get("p25")) or 0.0
        med = _num(row.get("median")) or 0.0
        total_qty = int(row.get("total_qty") or 0)
        aucs = int(row.get("auction_count") or 0)
        b_aucs = int(row.get("buyout_auction_count") or aucs)
        qty_5 = int(row.get("qty_within_5pct") or 0)
        total_val = _num(row.get("total_value_copper")) or (min_b * max(1, total_qty))
        is_comm = bool(row.get("is_commodity"))

        cat_entry = cat.get(str(iid)) if isinstance(cat.get(str(iid)), dict) else {}
        fah = fah_map.get(iid) or {}
        cm = cycles.get(str(iid)) if isinstance(cycles.get(str(iid)), dict) else None

        def _clean_name(val) -> str:
            s = str(val or "").strip()
            return "" if (not s or re.fullmatch(r"Item\s*#\d+", s, flags=re.IGNORECASE)) else s

        cat_name = _clean_name(cat_entry.get("name"))
        has_catalog_entry = bool(cat_name)
        name = cat_name or _clean_name(fah.get("name")) or _clean_name(row.get("name"))
        if not name:
            # Never emit unnamed items or "Item #123" placeholders (even in rejected traps)
            continue

        raw_category = (cat_entry.get("category") if has_catalog_entry else "") or fah.get("category") or row.get("category") or ""
        category = str(raw_category).strip().lower() if str(raw_category).strip() else _classify_item(name).lower()
        vendor_sell = _num(cat_entry.get("vendor_sell"))
        if vendor_sell is None:
            vendor_sell = _num(fah.get("vendor_sell"))
        if vendor_sell is None:
            vendor_sell = _num(row.get("vendor_sell"))

        spd_raw = _num(fah.get("sold_per_day"))
        if spd_raw is None:
            spd_raw = _num(row.get("sold_per_day"))
        if spd_raw is None and cm is not None:
            spd_raw = _num(cm.get("est_daily_volume"))
        spd = float(spd_raw) if (spd_raw is not None and spd_raw >= 0) else None

        # History baseline (falls back to snapshot median during warmup)
        base = compute_history_baselines(hist, iid, current_min=min_b)
        days_obs = int(base.get("days_observed") or 0)
        med_14 = _num(base.get("median_14d"))
        has_history = days_obs >= 3 and bool(med_14 and med_14 > 0)
        baseline = med_14 if has_history else med
        baseline_source = "14d_median" if has_history else "snapshot_median"
        if not baseline or baseline <= 0:
            continue

        disc_pct = round((1.0 - min_b / baseline) * 100.0, 1)
        wall_5 = qty_5 / max(1, total_qty)
        is_wall_trap = (
            (qty_5 >= 100 and wall_5 >= 0.55)
            or (qty_5 >= 500 and wall_5 >= 0.35)
            or (not is_comm and b_aucs >= 25 and wall_5 >= 0.65)
        )
        notable = disc_pct >= OVERNIGHT_MIN_DISCOUNT_PCT or total_val >= 500_000
        trap_priority = (min(disc_pct, 80.0) if disc_pct > 0 else 0.0) + math.log10(max(total_val, 10)) * 8.0

        # 1. Buyout-wall trap check (reject early so walls never sneak in)
        if is_wall_trap:
            if notable and (category in OVERNIGHT_LIQUID_CATEGORIES or is_comm):
                _reject(
                    name, iid, category, "wall",
                    f"buyout wall: {qty_5:,} units ({wall_5 * 100:.0f}% of supply) within 5% of min",
                    trap_priority + (35.0 if disc_pct >= OVERNIGHT_MIN_DISCOUNT_PCT else 15.0),
                )
            continue

        # 2. Category / item-type eligibility (exclude recipes, BoE gear / illiquid other, writs)
        if category == "recipes":
            if disc_pct >= 15.0 and total_qty >= 3:
                _reject(name, iid, category, "illiquid", "recipe category excluded from overnight flips", trap_priority * 0.5)
            continue
        if name.lower().startswith(OVERNIGHT_WRIT_PREFIX):
            continue
        if category == "event_mats":
            if not (is_comm and spd is not None and spd >= OVERNIGHT_MIN_EVENT_SOLD_PER_DAY):
                if notable:
                    _reject(
                        name, iid, category, "illiquid",
                        "event mat lacks very high commodity turnover (>=150/d)",
                        trap_priority * 0.6,
                    )
                continue
        elif category == "other":
            # Allow uncatalogued stackable commodities ONLY when they have a resolved name (checked above).
            # Catalogued "other" items still require commodity status plus >=50/d turnover.
            if not is_comm or (has_catalog_entry and (spd is None or spd < OVERNIGHT_MIN_SOLD_PER_DAY)):
                if disc_pct >= 15.0 and (total_qty >= 5 or b_aucs >= 3):
                    _reject(
                        name, iid, category, "illiquid",
                        "non-commodity / other item excluded from overnight pool",
                        trap_priority * 0.6,
                    )
                continue
        elif category not in OVERNIGHT_LIQUID_CATEGORIES and not is_comm:
            continue

        # 3. Liquidity filter
        if aucs < OVERNIGHT_MIN_AUCTIONS and total_qty < OVERNIGHT_MIN_TOTAL_QTY:
            if disc_pct >= 12.0 and total_val >= 50_000:
                _reject(
                    name, iid, category, "illiquid",
                    f"too thin ({aucs} listings, {total_qty} qty)",
                    trap_priority * 0.7,
                )
            continue
        if spd is not None and spd < OVERNIGHT_MIN_SOLD_PER_DAY:
            if disc_pct >= OVERNIGHT_MIN_DISCOUNT_PCT:
                _reject(
                    name, iid, category, "illiquid",
                    f"slow turnover ({spd:.0f}/d < {OVERNIGHT_MIN_SOLD_PER_DAY:.0f}/d min)",
                    trap_priority * 0.85,
                )
            continue

        # 4. Dip signal (6%-60% below baseline; bigger discounts require strong p25 confirmation)
        if disc_pct < OVERNIGHT_MIN_DISCOUNT_PCT:
            continue
        if not has_history and (p25 <= 0 or p25 < min_b * 1.05):
            if disc_pct >= 12.0:
                _reject(
                    name, iid, category, "wall",
                    f"{disc_pct:.0f}% dip lacks p25 confirmation during warmup",
                    trap_priority * 0.8,
                )
            continue
        if disc_pct > OVERNIGHT_MAX_DISCOUNT_PCT:
            p25_confirmed = has_history and p25 >= min_b * 1.25 and b_aucs >= 5 and total_qty >= 20
            if not p25_confirmed:
                _reject(
                    name, iid, category, "wall",
                    f"outlier {disc_pct:.0f}% discount (>60%) without p25/14d confirmation",
                    trap_priority + 10.0,
                )
                continue

        # 5. Falling-knife filter (cycle_metrics or Forever AH 7d trend)
        trend_7d = _num(cm.get("trend_7d_pct")) if cm else None
        if trend_7d is None:
            trend_7d = _num(fah.get("change_7d_pct"))
        if trend_7d is None:
            trend_7d = _num(fah.get("trend_pct"))
        chg_24h = _num(fah.get("change_24h_pct"))
        if trend_7d is not None and trend_7d < OVERNIGHT_FALLING_KNIFE_TREND_7D_PCT:
            stabilized = (
                chg_24h is not None
                and chg_24h >= 2.0
                and has_history
                and med_14 is not None
                and min_b >= med_14 * 0.90
            )
            if not stabilized:
                _reject(
                    name, iid, category, "falling knife",
                    f"falling knife: 7d trend {trend_7d:+.1f}% without rebound confirmation",
                    trap_priority + 30.0,
                )
                continue

        # 6. Bankroll fit (per-item cap <= 22% of bankroll)
        buy_max_copper = int(round(min_b))
        if buy_max_copper > max_budget_copper:
            _reject(
                name, iid, category, "over bankroll",
                f"unit {buy_max_copper / 10000:.2f}g exceeds {max_budget_copper / 10000:.0f}g per-item cap",
                trap_priority + 20.0,
            )
            continue

        # 7. Conservative relist target & net ROI after 5% AH cut
        if p25 > 0:
            p25_adj = max(p25 * 1.08, med * 0.98) if has_history else (p25 * 1.08)
            raw_target = min(baseline, p25_adj)
        else:
            raw_target = baseline
        relist_target_copper = int(round(raw_target * OVERNIGHT_RELIST_UNDERCUT))
        buy_max_g = round(buy_max_copper / 10000.0, 2)
        relist_target_g = round(relist_target_copper / 10000.0, 2)
        if relist_target_copper <= buy_max_copper or relist_target_g <= buy_max_g:
            continue
        net_unit_profit = (relist_target_copper * AH_CUT) - buy_max_copper
        if net_unit_profit <= 0 or net_unit_profit < OVERNIGHT_MIN_UNIT_PROFIT_COPPER:
            continue
        if (relist_target_g * AH_CUT - buy_max_g) <= 0:
            continue
        net_roi_pct = round(net_unit_profit / buy_max_copper * 100.0, 1)
        if net_roi_pct < OVERNIGHT_MIN_NET_ROI_PCT:
            continue

        # 8. Rebound window & deposit risk
        best_sell_win, relist_duration, overnight_dip_pct, reset_boost_pct = _pick_overnight_sell_window(
            ct_now, cm, spd
        )
        dep_rate = {"24h": OVERNIGHT_DEPOSIT_RATE_24H, "8h": OVERNIGHT_DEPOSIT_RATE_8H}.get(relist_duration, OVERNIGHT_DEPOSIT_RATE_12H)
        est_deposit_unit = (vendor_sell * dep_rate) if (vendor_sell and vendor_sell > 0) else 0.0
        if est_deposit_unit > 0 and est_deposit_unit > net_unit_profit * 0.50:
            _reject(
                name, iid, category, "deposit risk",
                f"est. {relist_duration} deposit eats >50% of unit net profit",
                trap_priority * 0.8,
            )
            continue
        if not is_comm and spd is not None and spd < 100.0 and buy_max_copper >= 250_000:
            _reject(
                name, iid, category, "deposit risk",
                f"high unit price ({buy_max_copper / 10000:.0f}g) vs turnover ({spd:.0f}/d)",
                trap_priority * 0.8,
            )
            continue

        # 9. Position sizing: bankroll cap, depth near min (qty_within_5pct), <= 25% of sold_per_day
        qty_budget = max_budget_copper // buy_max_copper
        qty_depth = qty_5 if qty_5 > 0 else min(1, total_qty)
        qty_cap = min(qty_budget, qty_depth)
        if spd is not None and spd > 0:
            qty_velocity = int(math.floor(spd * OVERNIGHT_MAX_DAILY_SHARE))
            qty_cap = min(qty_cap, qty_velocity)
        if qty_cap < 1:
            continue

        suggested_qty = int(qty_cap)
        if suggested_qty < 1:
            continue
        max_budget_g = round((suggested_qty * buy_max_copper) / 10000.0, 2)
        est_net_profit_g = round((net_unit_profit * suggested_qty) / 10000.0, 2)
        if est_net_profit_g < OVERNIGHT_MIN_TOTAL_PROFIT_G:
            continue

        # 9b. Trap Shield (scripts/trap_filters.py): supply wall between buy and target from the order book,
        # inflated listing-median anchor vs the realistic clearing price, bait/thin books, liquidity, falling
        # knife (worst of cycle + Forever AH 7d), cycle noise, volatility, expected deposit loss on relists.
        facts = trap_filters.facts_from_agg(
            row, fah, cat_entry, cm, name=name, category=category, vendor_sell=vendor_sell, item_id=int(iid)
        )
        facts["spd"] = spd
        trap = trap_filters.evaluate_flip(
            facts, buy_max_copper, relist_target_copper, suggested_qty, section="overnight",
            duration=relist_duration, bankroll_g=bankroll_val, budget_copper=max_budget_copper,
        )
        paper_target_copper = relist_target_copper
        paper_profit_g = est_net_profit_g

        def _trap_block(code: str, reason: str) -> None:
            _reject(name, iid, category, trap_filters.TRAP_LABEL.get(code, code), reason, trap_priority + 40.0)
            trap_blocked.append({
                "item_id": int(iid),
                "name": name,
                "verdict": "block",
                "flags": [x["code"] for x in trap["flags"] if x["severity"] == "block"][:4] or [code],
                "reason": reason[:200],
                "paper_profit_g": paper_profit_g,
                "net_profit_g": trap["net_total_g"],
                "buy_g": buy_max_g,
                "paper_target_g": round(paper_target_copper / 10000.0, 2),
                "realistic_target_g": round(trap["realistic_target"] / 10000.0, 2),
                "wall_units": trap["wall"]["units"],
                "wall_gold_g": trap["wall"]["gold_g"],
            })

        # Screener minimums on the REALISTIC numbers (Trap Shield v2): a miss is a thin_margin block, or a soft
        # thin_margin warning for a deep liquid commodity still netting >= 4% ROI / 0.50g (never inflated_anchor)
        trap = trap_filters.apply_screen_minimums(facts, trap, paper_target_copper)
        if trap["verdict"] == "block":
            _trap_block(next(x["code"] for x in trap["flags"] if x["severity"] == "block"), trap["reason"])
            continue
        if trap["realistic_target"] < relist_target_copper:
            relist_target_copper = trap["realistic_target"]
            relist_target_g = round(relist_target_copper / 10000.0, 2)
        net_unit_profit = trap["net_unit"]  # realistic target x 0.95 - effective buy - expected deposit loss
        net_roi_pct = round(net_unit_profit / buy_max_copper * 100.0, 1)
        est_net_profit_g = round((net_unit_profit * suggested_qty) / 10000.0, 2)
        sizing = trap_filters.position_size(buy_max_copper, qty_depth, spd, "overnight", bankroll_val)  # == suggested_qty here

        # 10. Confidence & composite score
        if has_history:
            has_history_count += 1
        if cm is not None:
            with_cycle_count += 1

        high_conf = (
            is_comm
            and (spd is not None and spd >= 100.0)
            and wall_5 <= 0.25
            and net_roi_pct >= 12.0
            and (has_history or (p25 >= buy_max_copper * 1.12 and aucs >= 10))
        )
        confidence = "high" if high_conf and trap["verdict"] == "ok" else "medium"

        roi_pts = min(35.0, net_roi_pct * 0.9)
        profit_pts = min(25.0, math.log10(max(est_net_profit_g * 10.0, 1.0)) * 12.0)
        liq_pts = min(20.0, (math.log10(spd + 1.0) * 6.5 if spd is not None else math.log10(total_qty + 1.0) * 4.0))
        depth_pts = max(0.0, 10.0 * (1.0 - min(1.0, wall_5 / 0.50)))
        bonus = 0.0
        if has_history:
            bonus += 5.0
        if overnight_dip_pct is not None and overnight_dip_pct <= -2.0:
            bonus += min(8.0, abs(overnight_dip_pct) * 0.8)
        if reset_boost_pct is not None and reset_boost_pct >= 2.0 and _is_reset_eve_ct(ct_now):
            bonus += min(6.0, reset_boost_pct * 0.6)
        if is_comm:
            bonus += 4.0
        score = round(roi_pts + profit_pts + liq_pts + depth_pts + bonus - trap["conf_penalty"], 1)

        parts = [f"{disc_pct:.0f}% below {'14d med' if has_history else 'AH med'}"]
        if spd is not None:
            parts.append(f"{spd:.0f}/d")
        if overnight_dip_pct is not None and overnight_dip_pct <= -1.0:
            parts.append(f"night {overnight_dip_pct:+.1f}% vs day")
        if reset_boost_pct is not None and reset_boost_pct >= 2.0 and _is_reset_eve_ct(ct_now):
            parts.append(f"Tue +{reset_boost_pct:.1f}%")
        if wall_5 <= 0.15:
            parts.append(f"thin {qty_5}u dip")
        if trend_7d is not None and trend_7d < -10.0:
            parts.append(f"7d {trend_7d:+.0f}% caution")
        if relist_target_copper < paper_target_copper:
            parts.append(f"target capped to realistic {relist_target_g:.2f}g")
        reason = " · ".join(parts)

        candidates.append(
            {
                "item_id": int(iid),
                "item_name": name,
                "category": category,
                "is_commodity": is_comm,
                "buy_max_copper": buy_max_copper,
                "relist_target_copper": relist_target_copper,
                "buy_max_g": buy_max_g,
                "relist_target_g": relist_target_g,
                "suggested_qty": suggested_qty,
                "max_budget_g": max_budget_g,
                "est_net_profit_g": est_net_profit_g,
                "est_net_roi_pct": net_roi_pct,
                "relist_duration": relist_duration,
                "best_sell_window_ct": best_sell_win,
                "discount_vs_baseline_pct": disc_pct,
                "baseline_source": baseline_source,
                "sold_per_day": round(spd, 1) if spd is not None else None,
                "total_qty": total_qty,
                "auction_count": aucs,
                "overnight_dip_pct": overnight_dip_pct,
                "confidence": confidence,
                "score": score,
                "reason": reason,
                "paper_target_copper": paper_target_copper,
                "paper_net_profit_g": paper_profit_g,
                "trap": trap_filters.compact(trap),
                "sizing": sizing,
                **({"thin_margin": True} if trap.get("thin_margin") else {}),
            }
        )

    candidates.sort(key=lambda r: (r["score"], r["est_net_profit_g"], r["est_net_roi_pct"]), reverse=True)
    allocated_g = 0.0
    for c in candidates:
        bud_g = float(c.get("max_budget_g") or 0.0)
        if allocated_g + bud_g <= overnight_allocation_g + 1e-9:
            c["fits_overnight_budget"] = True
            allocated_g = round(allocated_g + bud_g, 2)
        else:
            c["fits_overnight_budget"] = False
    top_candidates = candidates[: max(0, int(max_candidates))]

    # Deduplicate and select top rejected traps
    rejected_pool.sort(key=lambda x: x[0], reverse=True)
    top_rejected: list[dict] = []
    seen_rej: set[str] = set()
    for _prio, r in rejected_pool:
        key = r["item_name"].lower()
        if key in seen_rej:
            continue
        seen_rej.add(key)
        top_rejected.append(
            {
                "item_name": r["item_name"],
                "item_id": r["item_id"],
                "category": r["category"],
                "flag": r["flag"],
                "reason": r["reason"],
            }
        )
        if len(top_rejected) >= OVERNIGHT_MAX_REJECTED:
            break

    return {
        "generated_at_ct": ct_now.strftime("%Y-%m-%d %H:%M %Z"),
        "buy_window_ct": OVERNIGHT_BUY_WINDOW_CT,
        "sell_window_ct": default_sell_window,
        "bankroll_g": round(bankroll_val, 2) if bankroll_val % 1 else int(bankroll_val),
        "candidates": top_candidates,
        "rejected": top_rejected,
        "trap_checked": True,
        "trap_blocked": sorted(trap_blocked, key=lambda b: -(b.get("paper_profit_g") or 0))[:40],
        "stats": {
            "items_screened": len(aggregated or {}),
            "candidates_found": len(candidates),
            "candidates_returned": len(top_candidates),
            "rejected_count": sum(rejection_reasons.values()),
            "rejection_reasons": dict(sorted(rejection_reasons.items(), key=lambda x: x[1], reverse=True)),
            "has_history_baselines_count": has_history_count,
            "with_cycle_metrics_count": with_cycle_count,
            "history_days_count": len(hist.get("dates") or []),
            "per_item_cap_g": round(max_budget_copper / 10000.0, 2),
            "overnight_allocation_g": overnight_allocation_g,
            "trap_blocked_count": len(trap_blocked),
        },
    }
