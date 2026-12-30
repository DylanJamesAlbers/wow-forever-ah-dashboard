#!/usr/bin/env python3
"""Community & future sentiment: what the WoW: Forever community expects to rise, and upcoming catalysts.

Runs inside the Gemini step of the scan (scripts/analyze_with_gemini.py calls run_step(); the workflow is not
edited). Main route ("news_feeds"): recent items from Forever news RSS feeds (WarcraftMaps news and blue posts,
ForeverDB news) are sent with the tracked items' prices to a plain Gemini call (no Google Search), and only claims
citing one of those feed items' URLs are kept. If that fails, Gemini with Google Search grounding is tried once
(route "grounded_search"). At most once a day (a good result younger than MIN_AGE_H hours is reused; a failed attempt is retried
after RETRY_H hours), it asks Gemini with Google Search grounding what the community is saying and what is
coming (raids, phase unlocks, patches, holidays), focused on the items the dashboard tracks. Only claims whose
source URLs come from the grounding metadata are kept. Curated catalysts from data/catalysts.json (written by
hand / another worker, optional) are merged in, and every item gets the dashboard's own price context
(current vs typical price, room to rise, sold per day).

Output: data/sentiment.json, read by the lazy "Community" tab (sentiment.js). Display / buying advice only:
this never feeds the proven-setup gate or Tonight's plan. Never breaks the scan: any failure keeps the last
good data and marks it stale. The API key is only sent in the x-goog-api-key header and never written or logged.

Pure Python standard library.
"""
from __future__ import annotations

import gzip
import html
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT_PATH = DATA / "sentiment.json"
CATALYSTS_PATH = DATA / "catalysts.json"
LATEST_PATH = DATA / "latest.json"
TRENDS_PATH = DATA / "fah_trends.json"
FULL_HIST_PATH = DATA / "full_ah_history.json.gz"  # Battle.net full-AH daily rollups, ~all items (last ~9 days)
CATALOG_PATH = DATA / "item_catalog.json"
CT = ZoneInfo("America/Chicago")

SCHEMA = 1
LABEL = "Not backtested: community and news signals"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
# Same models the brief pipeline prefers (scripts/analyze_with_gemini.py MODEL_PRIORITY), strongest first.
MODELS = ("gemini-4-helium", "gemini-helium", "gemini-3.8-flash", "gemini-2.5-flash", "gemini-2.5-pro", "gemini-3.7-flash")  # 2.5 models bill grounding per prompt, not per search query
MIN_AGE_H = 20.0  # a good result younger than this is reused (at most ~1 grounded call a day)
RETRY_H = 6.0  # after a failed attempt, wait this long before trying again
STEP_BUDGET_S = 100.0  # whole step, all models
CALL_TIMEOUT_S = 60.0  # one grounded call
MAX_CLAIMS = 25
MAX_BUY = 15
STALE_AFTER_H = 48.0
# No-grounding route: the key has no Google Search grounding quota (every grounded call returns HTTP 429), so the
# daily community read uses recent items from Forever news RSS feeds and a plain (ungrounded) Gemini call.
FEEDS = (
    ("WarcraftMaps news", "https://warcraftmaps.com/news/feed"),
    ("WarcraftMaps blue posts", "https://warcraftmaps.com/news/blue-posts/feed"),
    ("ForeverDB news", "https://foreverdb.net/feed/news.xml"),
)
FEED_UA = "wow-forever-ah-dashboard/1.0 (+https://github.com/DylanJamesAlbers/wow-forever-ah-dashboard)"
FEED_TIMEOUT_S = 12.0
FEED_MAX_BYTES = 3_000_000
FEED_DAYS = 10  # keep feed items from the last ~10 days
FEED_MAX_ITEMS = 100  # newest items sent to Gemini (all feeds together)
FEED_SUMMARY_CHARS = 320
PLAIN_MODELS = ("gemini-4-helium", "gemini-helium", "gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen",
                "gemini-pro-latest", "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3.7-flash")  # brief's PRIORITY_MODELS order
PLAIN_BUDGET_S = 240.0
PLAIN_CALL_TIMEOUT_S = 90.0
GROUNDING_MODELS = ("gemini-4-helium",)  # grounding is tried at most once per attempt (no multi-model loop of 429s)
GROUNDING_FIRST = False  # feeds first: grounding has no quota on this key
ROUTE_FEEDS = "news_feeds"
ROUTE_GROUNDED = "grounded_search"
FENCE = chr(96) * 3


def log(msg: str) -> None:
    print(f"[sentiment] {sanitize(msg)}", file=sys.stderr, flush=True)


def sanitize(text, limit: int = 300) -> str:
    s = str(text)
    for env_name in ("GEMINI_API_KEY", "BNET_CLIENT_ID", "BNET_CLIENT_SECRET"):
        val = os.environ.get(env_name, "").strip()
        if val and len(val) >= 4:
            s = s.replace(val, "[REDACTED]")
    s = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[REDACTED]", s)
    s = re.sub(r"key=[^&\s\"']+", "key=[REDACTED]", s)
    return s.replace("\n", " ")[:limit]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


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


def ct_label(dt: datetime | None) -> str | None:
    return dt.astimezone(CT).strftime("%Y-%m-%d %H:%M %Z") if dt else None


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- market context


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def norm_name(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _median(xs):
    xs = sorted(x for x in xs if _num(x) is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def load_full_history(path: Path = FULL_HIST_PATH) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError, EOFError):
        return {}


def strict_sold_rates(full_hist: dict | None, latest: dict | None = None) -> dict[int, tuple[float, str]]:
    """Sold/day estimate per item (honest_grade.strict_sold_rates): the turnover rate (Forever AH removals minus units
    listed), never below the units-decline floor. Forever AH's own count includes expiries, so the cards show this."""
    try:
        import fah_history  # noqa: PLC0415
        import honest_grade  # noqa: PLC0415
        store = fah_history.load(DATA / fah_history.HISTORY_NAME)
        return honest_grade.strict_sold_rates(store, full_hist, latest)
    except Exception:  # noqa: BLE001
        return {}


def market_index(latest: dict | None, trends: dict | None, full_hist: dict | None = None, catalog: dict | None = None) -> dict:
    """{item_id: {...}} and name lookup from the dashboard's own data. Prices in copper."""
    by_id: dict[int, dict] = {}
    latest = latest if isinstance(latest, dict) else {}
    for row in list(latest.get("expanded_market") or []) + list(latest.get("tracked_items") or []):
        if not isinstance(row, dict) or not isinstance(row.get("item_id"), int):
            continue
        cur = by_id.setdefault(row["item_id"], {"item_id": row["item_id"]})
        for k in ("name", "category"):
            if row.get(k) and not cur.get(k):
                cur[k] = row[k]
        for k in ("min_unit", "median_unit", "market_value", "sold_per_day", "quantity"):
            if _num(row.get(k)) is not None and cur.get(k) is None:
                cur[k] = row[k]
    tr = (trends or {}).get("items") if isinstance(trends, dict) else None
    if isinstance(tr, dict):
        for k, t in tr.items():
            try:
                iid = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(t, dict):
                by_id.setdefault(iid, {"item_id": iid})["trend"] = t
    # Items outside the dashboard's expanded market: Battle.net full-AH daily rollups
    # rows [day_index, min_buyout, median_minus_min, total_qty, qty_minus_auctions]
    items = (full_hist or {}).get("items") if isinstance(full_hist, dict) else None
    if isinstance(items, dict):
        for k, rows in items.items():
            try:
                iid = int(k)
            except (TypeError, ValueError):
                continue
            if not isinstance(rows, list) or not rows:
                continue
            good = [r for r in rows if isinstance(r, list) and len(r) >= 3 and _num(r[1])]
            if not good:
                continue
            cur = by_id.setdefault(iid, {"item_id": iid})
            last = max(good, key=lambda r: r[0])
            cur.setdefault("full", {
                "min": last[1], "med": last[1] + (last[2] or 0),
                "typ": _median([r[1] + (r[2] or 0) for r in good]),
                "days": len(good),
                "listed": last[3] if len(last) > 3 else None,
            })
    if isinstance(catalog, dict):
        for k, v in catalog.items():
            try:
                iid = int(k)
            except (TypeError, ValueError):
                continue
            nm = v.get("name") if isinstance(v, dict) else v if isinstance(v, str) else None
            if nm:
                cur = by_id.setdefault(iid, {"item_id": iid})
                if not cur.get("name"):
                    cur["name"] = nm
            if isinstance(v, dict) and (_num(v.get("vendor_sell")) or 0) > 0:
                by_id.setdefault(iid, {"item_id": iid}).setdefault("vendor_c", v["vendor_sell"])
    names = {norm_name(r["name"]): iid for iid, r in by_id.items() if r.get("name")}
    for iid, (rate, src) in strict_sold_rates(full_hist, latest).items():
        cur = by_id.setdefault(iid, {"item_id": iid})
        cur["sold_strict"], cur["sold_strict_src"] = rate, src
    return {"by_id": by_id, "names": names}


def price_context(iid: int | None, mkt: dict) -> dict:
    """Current price vs typical (long-run median, else scan median), room to rise, sold/day, trend."""
    r = mkt["by_id"].get(iid) if iid else None
    if not r:
        return {}
    t = r.get("trend") or {}
    fh = r.get("full") or {}
    now = _num(r.get("min_unit")) or _num(t.get("now")) or _num(fh.get("min"))
    if _num(t.get("med")):
        typical, tsrc = t["med"], "long-run median"
    elif _num(r.get("median_unit")) or _num(r.get("market_value")):
        typical, tsrc = _num(r.get("median_unit")) or _num(r.get("market_value")), "scan median"
    elif _num(fh.get("typ")):
        typical, tsrc = fh["typ"], f"{fh.get('days')}-day median (full AH)"
    else:
        typical, tsrc = None, None
    out = {
        "now_c": now,
        "typical_c": typical,
        "typical_src": tsrc,
        "sold_per_day": round(r["sold_per_day"], 1) if _num(r.get("sold_per_day")) is not None else None,
        # sold/day estimate (turnover, floored by the units decline, as in the honest backtest); see strict_sold_rates()
        "sold_strict": round(r["sold_strict"], 1) if _num(r.get("sold_strict")) is not None else None,
        "sold_strict_src": r.get("sold_strict_src"),
        "listed_qty": r.get("quantity"),
        "hi_c": _num(t.get("max")),
        "pctl": _num(t.get("pctl")),
        "trend": t.get("trend"),
        "c7_pct": _num(t.get("c7")),
        "c30_pct": _num(t.get("c30")),
        # long-run trap check (scripts/fah_trends.py): "downtrend" = crashed and has not recovered
        "trend_flag": t.get("flag") if isinstance(t.get("flag"), str) else None,
    }
    cr = t.get("crash") if isinstance(t.get("crash"), dict) else None
    if cr and not cr.get("rec") and _num(cr.get("pct")) is not None:
        out["crash_pct"], out["crash_date"] = round(cr["pct"]), cr.get("d")
    if now and typical:
        out["vs_typical_pct"] = round((now / typical - 1) * 100, 1)
        out["room_pct"] = round((typical / now - 1) * 100, 1)  # rise needed to get back to the typical price
        # Net room: sell at the typical price, keep 95% after the 5% AH cut, minus one 24h deposit (60% of the vendor
        # price; refunded on a sale, lost if the listing expires). Without a known vendor price only the cut is taken off.
        vendor = _num(r.get("vendor_c"))
        dep = vendor * 0.60 if vendor else 0
        out["room_net_pct"] = round(((typical * 0.95 - dep) / now - 1) * 100, 1)
        out["room_net_deposit"] = bool(vendor)
    if now and _num(t.get("max")):
        out["room_to_high_pct"] = round((t["max"] / now - 1) * 100, 1)
    return {k: v for k, v in out.items() if v is not None}


def resolve_item(item_id, name, mkt: dict) -> tuple[int | None, str | None]:
    if isinstance(item_id, str) and item_id.isdigit():
        item_id = int(item_id)
    if isinstance(item_id, int) and item_id in mkt["by_id"] and mkt["by_id"][item_id].get("name"):
        return item_id, mkt["by_id"][item_id].get("name")
    n = norm_name(name)
    if n in mkt["names"]:
        iid = mkt["names"][n]
        return iid, mkt["by_id"][iid].get("name") or name
    if len(n) > 5:
        for nm, iid in mkt["names"].items():
            if len(nm) > 5 and (n.startswith(nm + " ") or nm.startswith(n + " ")):
                return iid, mkt["by_id"][iid].get("name") or name
    return (item_id if isinstance(item_id, int) else None), name


# --------------------------------------------------------------------------- Gemini grounded call


def http_post(url: str, body: dict, key: str, timeout: float) -> dict:
    """POST JSON with a hard total wall-clock bound (urlopen's timeout is per socket operation)."""
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    box: dict = {}

    def work():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                box["data"] = resp.read()
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout + 2)
    if th.is_alive():
        raise TimeoutError(f"no complete response within {timeout:.0f}s")
    if "err" in box:
        raise box["err"]
    return json.loads(box["data"].decode("utf-8"))


def build_prompt(latest: dict | None, today: datetime) -> str:
    latest = latest if isinstance(latest, dict) else {}
    names: list[str] = []
    for row in list(latest.get("tracked_items") or []) + list(latest.get("expanded_market") or []):
        n = row.get("name") if isinstance(row, dict) else None
        if n and n not in names:
            names.append(n)
    names = names[:260]
    return (
        "You are researching the auction house economy of World of Warcraft: Forever (Blizzard's WoW Forever servers, "
        "launched early November 2026). Today is " + today.strftime("%Y-%m-%d") + ". Use Google Search to find what the "
        "WoW: Forever COMMUNITY is saying right now (forums, Reddit, news sites, guides, videos, patch notes, official "
        "posts) about item prices, and what is COMING that could change demand: new raid or dungeon releases, phase "
        "unlocks, patches, hotfixes, profession changes, holidays / world events.\n\n"
        "Focus on items the dashboard tracks, plus any item the community is hyping. Tracked items: "
        + "; ".join(names) + ".\n\n"
        "Only report claims you actually found in sources from the last ~3 weeks or official announcements about "
        "future dates. Do not invent dates. If little is found, return fewer claims.\n\n"
        "Answer with ONLY a JSON object (no markdown fence) of this shape:\n"
        '{"summary": "2-3 sentences on overall community mood and what is coming", '
        '"claims": [{"item": "exact item name", "direction": "up" or "down", "strength": "low" or "medium" or "high", '
        '"reason": "why, one sentence", "catalyst": "event or community driver, or null", '
        '"catalyst_date": "YYYY-MM-DD or null", "date_confidence": "confirmed" or "rumored" or "unknown", '
        '"source_urls": ["urls of the pages you used"]}], '
        '"catalysts": [{"title": "...", "date": "YYYY-MM-DD or null", "date_confidence": "confirmed|rumored|unknown", '
        '"summary": "...", "source_urls": ["..."], "items": [{"name": "...", "expected": "up|down", "why": "..."}]}]}'
    )


def extract_json(text: str):
    text = (text or "").strip()
    if text.startswith(FENCE):
        text = re.sub(r"^" + FENCE + r"(?:json)?\s*|\s*" + FENCE + r"$", "", text, flags=re.S)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    a, b = text.find("{"), text.rfind("}")
    if a >= 0 and b > a:
        try:
            return json.loads(text[a:b + 1])
        except json.JSONDecodeError:
            return None
    return None


def grounding_sources(resp: dict) -> list[dict]:
    """[{url, title}] from candidates[].groundingMetadata.groundingChunks[].web (deduplicated)."""
    out, seen = [], set()
    for cand in resp.get("candidates") or []:
        gm = (cand or {}).get("groundingMetadata") or {}
        for ch in gm.get("groundingChunks") or []:
            web = (ch or {}).get("web") or {}
            url = web.get("uri")
            if isinstance(url, str) and url.startswith("http") and url not in seen:
                seen.add(url)
                out.append({"url": url, "title": str(web.get("title") or "")[:160]})
    return out


def _host(url: str) -> str:
    try:
        h = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def match_sources(cited, grounded: list[dict]) -> list[dict]:
    """Cited URLs that are grounding sources: exact URL, same host, or the site named in a grounding link's title.
    Returns the grounding entries (their URLs are the real sources)."""
    if not isinstance(cited, list) or not grounded:
        return []
    by_url = {g["url"].rstrip("/"): g for g in grounded}
    out, seen = [], set()
    for c in cited:
        if isinstance(c, dict):
            c = c.get("url")
        if not isinstance(c, str) or not c.strip().startswith("http"):
            continue
        c = c.strip()
        g = by_url.get(c.rstrip("/"))
        h = _host(c)
        if g is None and h and h != "vertexaisearch.cloud.google.com":
            same = [x for x in grounded if _host(x["url"]) == h]
            titled = [x for x in grounded if h in (x.get("title") or "").lower()]
            g = (same or titled or [None])[0]
        if g is None and h == "vertexaisearch.cloud.google.com":
            g = None
        if g and g["url"] not in seen:
            seen.add(g["url"])
            out.append(g)
    return out


def norm_url(u) -> str:
    """Comparable form of a URL: lower-case host without www., path without trailing slash, no fragment."""
    if not isinstance(u, str):
        return ""
    u = html.unescape(u.strip())
    try:
        p = urllib.parse.urlparse(u)
    except ValueError:
        return ""
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        return ""
    host = p.hostname.lower()
    host = host[4:] if host.startswith("www.") else host
    path = urllib.parse.unquote(p.path or "").rstrip("/")
    q = ("?" + p.query) if p.query else ""
    return host + path + q


def match_feed_sources(cited, feed_items: list[dict]) -> list[dict]:
    """Cited URLs that are exactly one of the given feed items (after URL normalization). No host-level matching:
    an invented URL on the same site is dropped. Returns [{url, title}] using the feed item's own URL and title."""
    if not isinstance(cited, list) or not feed_items:
        return []
    by_url: dict[str, dict] = {}
    for f in feed_items:
        for k in (f.get("url"), f.get("guid")):
            n = norm_url(k)
            if n:
                by_url.setdefault(n, f)
    out, seen = [], set()
    for c in cited:
        if isinstance(c, dict):
            c = c.get("url")
        f = by_url.get(norm_url(c)) if isinstance(c, str) else None
        if f and f["url"] not in seen:
            seen.add(f["url"])
            out.append({"url": f["url"], "title": f.get("title") or ""})
    return out


# --------------------------------------------------------------------------- news feeds (no-grounding route)


def http_get(url: str, timeout: float = FEED_TIMEOUT_S) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": FEED_UA, "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(FEED_MAX_BYTES)


def _strip_html(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _feed_date(s) -> datetime | None:
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    return parse_iso(s)


def parse_feed(raw, feed_name: str = "") -> list[dict]:
    """Items from an RSS 2.0 or Atom feed: [{feed, title, url, guid, published (datetime|None), summary}].
    Broken XML returns []."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        root = ET.fromstring(raw.strip())
    except ET.ParseError:
        return []
    atom = "{http://www.w3.org/2005/Atom}"

    def text(el, *tags):
        for t in tags:
            c = el.find(t)
            if c is not None:
                if c.text and c.text.strip():
                    return c.text.strip()
                inner = "".join(ET.tostring(x, encoding="unicode") for x in c)
                if inner.strip():
                    return inner.strip()
        return ""

    out = []
    nodes = root.findall(".//item") or root.findall(f".//{atom}entry") or root.findall(".//entry")
    for it in nodes:
        title = _strip_html(text(it, "title", f"{atom}title"))
        link = text(it, "link")
        if not link:
            for ln in list(it.findall(f"{atom}link")) + list(it.findall("link")):
                href = ln.get("href")
                if href and ln.get("rel", "alternate") == "alternate":
                    link = href.strip()
                    break
        guid = text(it, "guid", f"{atom}id")
        if not link and guid.startswith("http"):
            link = guid
        link = html.unescape(link.strip())
        if not title or not link.startswith("http"):
            continue
        pub = _feed_date(text(it, "pubDate", "{http://purl.org/dc/elements/1.1/}date", f"{atom}published", f"{atom}updated",
                              "published", "updated"))
        summary = _strip_html(text(it, "description", f"{atom}summary", f"{atom}content",
                                   "{http://purl.org/rss/1.0/modules/content/}encoded"))
        out.append({"feed": feed_name, "title": title[:200], "url": link, "guid": guid if guid.startswith("http") else "",
                    "published": pub, "summary": summary[:FEED_SUMMARY_CHARS]})
    return out


def collect_feed_items(now: datetime, fetch=http_get, days: float = FEED_DAYS, limit: int = FEED_MAX_ITEMS) -> tuple[list[dict], list[dict]]:
    """(recent items newest first, per-feed status). A feed that fails or does not parse is skipped."""
    items, status, seen = [], [], set()
    cutoff = now - timedelta(days=days)
    for name, url in FEEDS:
        try:
            parsed = parse_feed(fetch(url, FEED_TIMEOUT_S), name)
        except Exception as e:  # noqa: BLE001
            status.append({"feed": name, "url": url, "ok": False, "error": sanitize(f"{type(e).__name__}: {e}", 160), "items": 0})
            continue
        kept = 0
        for it in parsed:
            pub = it["published"]
            if pub is None or pub < cutoff or pub > now + timedelta(days=1):
                continue
            n = norm_url(it["url"])
            if not n or n in seen:
                continue
            seen.add(n)
            items.append(it)
            kept += 1
        status.append({"feed": name, "url": url, "ok": bool(parsed), "items": kept,
                       **({} if parsed else {"error": "no items parsed"})})
    items.sort(key=lambda x: x["published"], reverse=True)
    return items[:limit], status


def price_lines(latest: dict | None, mkt: dict, limit: int = 220) -> list[str]:
    latest = latest if isinstance(latest, dict) else {}
    ids: list[int] = []
    for row in list(latest.get("tracked_items") or []) + list(latest.get("expanded_market") or []):
        if isinstance(row, dict) and isinstance(row.get("item_id"), int) and row["item_id"] not in ids:
            ids.append(row["item_id"])
    lines = []
    for iid in ids[:limit]:
        r = mkt["by_id"].get(iid) or {}
        name = r.get("name")
        if not name:
            continue
        pc = price_context(iid, mkt)
        parts = [name]
        if _num(pc.get("now_c")):
            parts.append(f"now {pc['now_c'] / 10000:.2f}g")
        if _num(pc.get("typical_c")):
            parts.append(f"typical {pc['typical_c'] / 10000:.2f}g")
        if _num(pc.get("vs_typical_pct")) is not None:
            parts.append(f"{pc['vs_typical_pct']:+.0f}% vs typical")
        if _num(pc.get("c7_pct")) is not None:
            parts.append(f"7d {pc['c7_pct']:+.0f}%")
        lines.append(" | ".join(parts))
    return lines


def build_feed_prompt(items: list[dict], latest: dict | None, mkt: dict, today: datetime) -> str:
    feed_lines = []
    for i, it in enumerate(items, 1):
        d = it["published"].astimezone(CT).strftime("%Y-%m-%d") if it.get("published") else "undated"
        feed_lines.append(f"[{i}] {d} | {it['feed']} | {it['title']}\n    URL: {it['url']}\n    {it['summary']}")
    return (
        "You analyze the auction house economy of World of Warcraft: Forever (Blizzard's WoW Forever servers, launched "
        "early November 2026). Today is " + today.strftime("%Y-%m-%d") + ". Below are recent news items from WoW: Forever "
        "news feeds (fan news sites that cover blue posts, hotfixes, datamining, community discussions and daily auction "
        "house reports). Use ONLY these news items as evidence: you have no web search.\n\n"
        "Find (a) what the community is saying or doing that could move item demand or supply, and (b) what is COMING "
        "(raid or dungeon releases, phase unlocks, patches, hotfixes, profession or economy changes, holidays / world "
        "events) and which tracked items that could push up or down. Compare with the price context: an item already "
        "well above its typical price has less room to rise.\n\n"
        "Rules:\n"
        "- Every claim and every catalyst MUST cite in source_urls the exact URL of one or more of the news items below, "
        "copied exactly. Claims citing any other URL are discarded.\n"
        "- Only say what the cited news item supports. Do not invent dates, events or items. If a date is not stated, use null.\n"
        "- Prefer items the dashboard tracks. If the news supports few claims, return fewer claims.\n"
        "- direction/expected is about the likely price from now on, not a past move.\n\n"
        "NEWS ITEMS:\n" + "\n".join(feed_lines) + "\n\n"
        "TRACKED ITEMS (current lowest price vs typical price):\n" + "\n".join(price_lines(latest, mkt)) + "\n\n"
        "Answer with ONLY a JSON object (no markdown fence) of this shape:\n"
        '{"summary": "2-3 sentences on overall community mood and what is coming", '
        '"claims": [{"item": "exact item name", "direction": "up" or "down", "strength": "low" or "medium" or "high", '
        '"reason": "why, one sentence", "catalyst": "event or community driver, or null", '
        '"catalyst_date": "YYYY-MM-DD or null", "date_confidence": "confirmed" or "rumored" or "unknown", '
        '"source_urls": ["URL of a news item above"]}], '
        '"catalysts": [{"title": "...", "date": "YYYY-MM-DD or null", "date_confidence": "confirmed|rumored|unknown", '
        '"summary": "...", "source_urls": ["URL of a news item above"], "items": [{"name": "...", "expected": "up|down", "why": "..."}]}]}'
    )


def call_plain(prompt: str, key: str, budget_s: float = PLAIN_BUDGET_S, models=PLAIN_MODELS, post=http_post):
    """Plain (no tools / no grounding) Gemini call, models in the brief's order. Returns (response, model, errors)."""
    t0 = time.monotonic()
    errs: list[str] = []
    for m in models:
        left = budget_s - (time.monotonic() - t0)
        if left < 20:
            errs.append("budget exhausted")
            break
        url = f"{GEMINI_API_BASE}/models/{urllib.parse.quote(m, safe='.-_')}:generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"}}
        try:
            return post(url, body, key, min(PLAIN_CALL_TIMEOUT_S, left)), m, errs
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                detail = ""
            errs.append(f"{m}: HTTP {e.code} {detail}")
            if e.code in (401, 403):
                break
        except Exception as e:  # noqa: BLE001
            errs.append(f"{m}: {type(e).__name__}: {e}")
    return None, "", errs


def _dir(v):
    s = str(v or "").strip().lower()
    if s in ("up", "rise", "rising", "increase", "bullish", "higher"):
        return "up"
    if s in ("down", "fall", "falling", "decrease", "bearish", "lower", "drop"):
        return "down"
    return None


def _conf(v) -> str:
    s = str(v or "").strip().lower()
    return s if s in ("confirmed", "rumored", "unknown") else "unknown"


def _date(v) -> str | None:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(v or "").strip())
    if m:
        try:
            datetime.strptime(m.group(1), "%Y-%m-%d")
            return m.group(1)
        except ValueError:
            return None
    return None


def _txt(v, n=300) -> str:
    if v is None or isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()[:n]


def _strength(v) -> str:
    s = str(v or "").strip().lower()
    if s in ("low", "medium", "high"):
        return s
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = v / 3 if v > 1 else v
        return "high" if x >= 0.67 else "medium" if x >= 0.34 else "low"
    return "low"


def clean_claims(parsed, grounded: list[dict], mkt: dict, matcher=None, origin: str = "gemini") -> tuple[list[dict], int]:
    """Validated sentiment claims; returns (claims, dropped_without_sources). matcher defaults to the grounding
    matcher; the feeds route passes match_feed_sources (exact feed-item URLs only)."""
    matcher = matcher or match_sources
    claims, dropped = [], 0
    raw = parsed.get("claims") if isinstance(parsed, dict) else None
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        item = _txt(c.get("item"), 80)
        direction = _dir(c.get("direction"))
        if not item or not direction:
            continue
        srcs = matcher(c.get("source_urls") or c.get("sources"), grounded)
        if not srcs:
            dropped += 1
            continue
        iid, nm = resolve_item(c.get("item_id"), item, mkt)
        claims.append({
            "item": nm or item, "item_id": iid, "direction": direction, "strength": _strength(c.get("strength")),
            "reason": _txt(c.get("reason"), 280), "catalyst": _txt(c.get("catalyst"), 120) or None,
            "catalyst_date": _date(c.get("catalyst_date") or c.get("date")),
            "date_confidence": _conf(c.get("date_confidence")), "sources": srcs[:4], "origin": origin,
        })
        if len(claims) >= MAX_CLAIMS:
            break
    return claims, dropped


def clean_gemini_catalysts(parsed, grounded: list[dict], mkt: dict, matcher=None, origin: str = "gemini") -> list[dict]:
    matcher = matcher or match_sources
    out = []
    raw = parsed.get("catalysts") if isinstance(parsed, dict) else None
    for i, c in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(c, dict) or not _txt(c.get("title"), 120):
            continue
        srcs = matcher(c.get("source_urls"), grounded)
        if not srcs:
            continue
        items = []
        for it in c.get("items") if isinstance(c.get("items"), list) else []:
            if not isinstance(it, dict) or not _txt(it.get("name"), 80):
                continue
            exp = _dir(it.get("expected"))
            if not exp:
                continue
            iid, nm = resolve_item(it.get("item_id"), it.get("name"), mkt)
            items.append({"item_id": iid, "name": nm or _txt(it.get("name"), 80), "expected": exp, "why": _txt(it.get("why"), 240)})
        out.append({"id": f"gemini-{i + 1}", "title": _txt(c.get("title"), 120), "date": _date(c.get("date")),
                    "date_confidence": _conf(c.get("date_confidence")), "summary": _txt(c.get("summary"), 400),
                    "sources": srcs[:4], "items": items[:12], "history_check": None, "origin": origin})
    return out[:12]


# --------------------------------------------------------------------------- curated catalysts


def validate_catalysts(obj) -> list[str]:
    """Schema problems in a data/catalysts.json object ([] when fine)."""
    if not isinstance(obj, dict):
        return ["catalysts file is not an object"]
    if not isinstance(obj.get("catalysts"), list):
        return ["catalysts is not a list"]
    probs = []
    for i, c in enumerate(obj["catalysts"]):
        if not isinstance(c, dict):
            probs.append(f"catalyst {i} is not an object")
            continue
        for k in ("id", "title"):
            if not isinstance(c.get(k), str) or not c.get(k):
                probs.append(f"catalyst {i}: missing {k}")
        if c.get("date") is not None and not _date(c.get("date")):
            probs.append(f"catalyst {i}: bad date")
        if c.get("date_confidence") not in (None, "confirmed", "rumored", "unknown"):
            probs.append(f"catalyst {i}: bad date_confidence")
        if not isinstance(c.get("source_urls", []), list):
            probs.append(f"catalyst {i}: source_urls is not a list")
        for j, it in enumerate(c.get("items") or []):
            if not isinstance(it, dict) or not it.get("name"):
                probs.append(f"catalyst {i} item {j}: missing name")
            elif it.get("expected") not in ("up", "down"):
                probs.append(f"catalyst {i} item {j}: expected must be up|down")
        hc = c.get("history_check")
        if hc is not None and not isinstance(hc, dict):
            probs.append(f"catalyst {i}: history_check must be object or null")
    return probs


def load_curated(path: Path, mkt: dict) -> tuple[list[dict], dict, str]:
    """(catalysts, meta, note). Missing or broken file -> ([], {}, note)."""
    if not path.exists():
        return [], {}, "no curated catalysts file yet"
    obj = load_json(path, None)
    if obj is None:
        return [], {}, "curated catalysts file unreadable"
    probs = validate_catalysts(obj)
    if not (isinstance(obj, dict) and isinstance(obj.get("catalysts"), list)):
        return [], {}, "curated catalysts file invalid: " + probs[0]
    src_names = {}
    for s in obj.get("sources") or []:
        if isinstance(s, dict) and isinstance(s.get("url"), str):
            src_names[s["url"]] = _txt(s.get("name"), 120)
    out = []
    for i, c in enumerate(obj["catalysts"]):
        if not isinstance(c, dict) or not c.get("title"):
            continue
        srcs = [{"url": u, "title": src_names.get(u, "")} for u in (c.get("source_urls") or [])
                if isinstance(u, str) and u.startswith("https://")]
        items = []
        for it in c.get("items") or []:
            if not isinstance(it, dict) or not it.get("name") or it.get("expected") not in ("up", "down"):
                continue
            iid, nm = resolve_item(it.get("item_id"), it.get("name"), mkt)
            row = {"item_id": iid, "name": nm or _txt(it.get("name"), 80), "expected": it["expected"], "why": _txt(it.get("why"), 240)}
            if it.get("confidence") in ("low", "medium", "high"):
                row["confidence"] = it["confidence"]  # curated confidence cap (e.g. undated catalyst)
            if _txt(it.get("note"), 240):
                row["note"] = _txt(it.get("note"), 240)
            items.append(row)
        hc = c.get("history_check") if isinstance(c.get("history_check"), dict) else None
        if hc:
            hc = {"analog": _txt(hc.get("analog"), 200), "result": _txt(hc.get("result"), 300), "moved_pct": _num(hc.get("moved_pct"))}
        row_end = _date(c.get("end_date"))
        out.append({"id": _txt(c.get("id"), 60) or f"curated-{i + 1}", "title": _txt(c.get("title"), 120), "date": _date(c.get("date")),
                    **({"end_date": row_end} if row_end else {}),
                    "date_confidence": _conf(c.get("date_confidence")), "summary": _txt(c.get("summary"), 400),
                    "sources": srcs[:5], "items": items[:16], "history_check": hc, "origin": "curated"})
    meta = {"generated": obj.get("generated"), "history_findings": obj.get("history_findings"), "problems": probs}
    return out, meta, "" if not probs else "curated catalysts file has schema warnings: " + "; ".join(probs[:3])


def merge_catalysts(curated: list[dict], gem: list[dict], today: str | None = None) -> list[dict]:
    """Curated first; a Gemini catalyst with the same title (normalized) or same date + overlapping items is dropped."""
    out = [dict(c) for c in curated]
    keys = {norm_name(c["title"]) for c in curated}
    for g in gem:
        k = norm_name(g["title"])
        dup = k in keys
        if not dup and g.get("date"):
            gi = {norm_name(i["name"]) for i in g["items"]}
            dup = any(c.get("date") == g["date"] and gi & {norm_name(i["name"]) for i in c["items"]} for c in curated)
        if not dup:
            out.append(dict(g))
            keys.add(k)
    today = today or datetime.now(CT).strftime("%Y-%m-%d")
    out.sort(key=lambda c: (c.get("date") is None, c.get("date") or "", c["origin"] != "curated"))
    for c in out:
        last = c.get("end_date") or c.get("date")
        c["past"] = bool(last and last < today)
    return out


# --------------------------------------------------------------------------- buy-ahead list


STRENGTH_W = {"low": 1, "medium": 2, "high": 3}


def build_buy_ahead(claims: list[dict], catalysts: list[dict], mkt: dict, today: str | None = None) -> tuple[list[dict], list[dict]]:
    """(buy_ahead, avoid): items the community / catalysts expect to rise (or fall), with price context."""
    agg: dict[str, dict] = {}

    def slot(iid, name):
        key = f"id:{iid}" if iid else "nm:" + norm_name(name)
        return agg.setdefault(key, {"item_id": iid, "name": name, "up": [], "down": [], "sources": [], "catalysts": []})

    def add_src(s, srcs):
        have = {y["url"] for y in s["sources"]}
        for x in srcs:
            if x["url"] not in have:
                s["sources"].append(x)
                have.add(x["url"])

    claimed: dict[str, set] = {}  # slot key -> origins that already made a claim about the item
    for c in claims:
        if today and c.get("catalyst_date") and c["catalyst_date"] < today:
            continue  # the dated reason to buy has already passed
        s = slot(c.get("item_id"), c["item"])
        o = c.get("origin") or "gemini"
        s[c["direction"]].append({"origin": o, "strength": c["strength"], "why": c["reason"],
                                  "catalyst": c.get("catalyst"), "date": c.get("catalyst_date"),
                                  "date_confidence": c.get("date_confidence")})
        claimed.setdefault(f"id:{c.get('item_id')}" if c.get("item_id") else "nm:" + norm_name(c["item"]), set()).add(o)
        add_src(s, c["sources"])
    for cat in catalysts:
        if cat.get("past"):
            continue
        for it in cat["items"]:
            s = slot(it.get("item_id"), it["name"])
            skey = f"id:{it.get('item_id')}" if it.get("item_id") else "nm:" + norm_name(it["name"])
            if cat["origin"] != "curated" and cat["origin"] in claimed.get(skey, set()):
                # the same daily read already made a claim about this item: its catalyst repeats it, so it is not a
                # second, independent signal (it would double the score and fake an agreement between origins)
                add_src(s, cat["sources"])
                continue
            s[it["expected"]].append({"origin": cat["origin"],
                                      "strength": "medium" if cat["date_confidence"] != "unknown" else "low",
                                      "why": it.get("why"), "catalyst": cat["title"], "date": cat.get("date"),
                                      "date_confidence": cat["date_confidence"], "confidence": it.get("confidence"),
                                      "note": it.get("note")})
            s["catalysts"].append(cat)
            s[it["expected"]][-1]["history_check"] = cat.get("history_check")
            add_src(s, cat["sources"])

    buy, avoid = [], []
    for s in agg.values():
        pc = price_context(s["item_id"], mkt)
        base = {"item_id": s["item_id"], "name": s["name"], "sources": s["sources"][:5], **pc}
        if s["up"] and len(s["up"]) >= len(s["down"]):
            ups = s["up"]
            origins = {u["origin"] for u in ups}
            dated = [u for u in ups if u.get("date")]
            def support(u):
                h = u.get("history_check") or {}
                mp = _num(h.get("moved_pct"))
                return 0 if (mp is not None and mp > 5) else 2 if (mp is not None and mp <= 0) else 1
            best = sorted(dated, key=lambda u: (support(u), {"confirmed": 0, "rumored": 1}.get(u.get("date_confidence"), 2), u["date"]))
            pick = best[0] if best else sorted(ups, key=support)[0]
            hc = pick.get("history_check") or next((c["history_check"] for c in s["catalysts"] if c.get("history_check")), None)
            score = sum(STRENGTH_W.get(u["strength"], 1) for u in ups) + (2 if len(origins) > 1 else 0) + min(len(s["sources"]), 3)
            if pick.get("date_confidence") == "confirmed":
                score += 1
            hmp = _num((hc or {}).get("moved_pct"))
            if hmp is not None and hmp > 5:
                score += 1
            elif hmp is not None and hmp <= 0:
                score -= 3  # history check: this kind of event did not lift the price
            room = pc.get("room_pct")
            if room is not None and room < -15:
                score -= 2  # already well above its typical price: less room to rise
            conf = "high" if score >= 8 else "medium" if score >= 4 else "low"
            if not s["sources"]:
                conf = "low"
            if any(u.get("confidence") == "low" for u in ups):
                conf = "low"  # curated cap
            if s["down"]:
                conf = "low"  # sources disagree on the direction
            origins = {u["origin"] for u in ups}
            if "curated" not in origins and conf == "high":
                conf = "medium"  # community/news signals alone are not backtested: never "high"
            notes = list(dict.fromkeys(_txt(u.get("note"), 240) for u in ups + s["down"] if u.get("note")))
            trap = pc.get("trend_flag") == "downtrend"
            if trap:
                # 2026-12-30 audit: the flip pages treat a long-run downtrend (a crash with no recovery, e.g. Black Lotus
                # and the flasks after the Dec 19 herb hotfix) as a trap, and the "typical" price still includes the
                # pre-crash prices, so the room to rise is overstated. A buy-ahead card must not say "buy" at medium/high
                # for an item the Traps tab blocks.
                conf = "low"
                crash = (f" (fell {abs(pc['crash_pct'])}% from {pc['crash_date']} and has not recovered)"
                         if pc.get("crash_pct") is not None and pc.get("crash_date") else "")
                notes.insert(0, "Trap check: long-run downtrend" + crash + "; its typical price still includes pre-crash "
                                "prices, so the room to rise is overstated.")
            if notes:
                base["note"] = " ".join(notes)[:300]
            buy.append({**base, "confidence": conf, "score": score, "trap": trap,
                        "why": "; ".join(dict.fromkeys(_txt(u["why"], 200) for u in ups if u.get("why")))[:360],
                        "catalyst": pick.get("catalyst"), "catalyst_date": pick.get("date"),
                        "date_confidence": pick.get("date_confidence") or "unknown",
                        "signals": len(ups), "origins": sorted(origins), "history_check": hc,
                        "conflict": bool(s["down"])})
        elif s["down"]:
            notes = list(dict.fromkeys(_txt(u.get("note"), 240) for u in s["down"] if u.get("note")))
            if notes:
                base["note"] = " ".join(notes)[:300]
            avoid.append({**base, "why": "; ".join(dict.fromkeys(_txt(u["why"], 200) for u in s["down"] if u.get("why")))[:300],
                          "catalyst": s["down"][0].get("catalyst"), "catalyst_date": s["down"][0].get("date"),
                          "history_check": s["down"][0].get("history_check")})
    rank = {"high": 0, "medium": 1, "low": 2}
    buy.sort(key=lambda b: (rank[b["confidence"]], -b["score"], -(b.get("sold_per_day") or 0)))
    return buy[:MAX_BUY], avoid[:10]


# --------------------------------------------------------------------------- Darkmoon cards

DARKMOON_PATH = DATA / "darkmoon_baseline.json"
AH_KEEP = 0.95  # faction AH keeps 95% of the sale price
DEPOSIT_24H_OF_VENDOR = 0.60  # Forever: a 24h listing deposits 60% of the vendor sell price (refunded if it sells)


def darkmoon_block(mkt: dict, today: str, path: Path = DARKMOON_PATH) -> dict | None:
    """Data-only Darkmoon card table for the next faire: each card's current lowest listing vs its price during the
    last faire week (Dec 7-13, 2026), net of the 5% AH cut and one 24h deposit. History baselines come from
    data/darkmoon_baseline.json (Forever AH daily history, us-111); current prices from the dashboard's own scan.
    Returns None when the baseline is missing or the next faire is over."""
    base = load_json(path, None)
    if not isinstance(base, dict) or not isinstance(base.get("items"), list):
        return None
    nxt = base.get("next_faire") or {}
    if nxt.get("end") and today > nxt["end"]:
        return None
    rows = []
    for it in base["items"]:
        if not isinstance(it, dict) or not isinstance(it.get("item_id"), int):
            continue
        iid = it["item_id"]
        pc = price_context(iid, mkt)
        now = _num(pc.get("now_c"))
        r = mkt["by_id"].get(iid) or {}
        fh = r.get("full") or {}
        listed = r.get("quantity") if _num(r.get("quantity")) is not None else fh.get("listed")
        vendor = _num(it.get("vendor_c")) or 0
        dep = round(vendor * DEPOSIT_24H_OF_VENDOR)
        row = {"item_id": iid, "name": it.get("name"), "kind": it.get("kind"), "suit": it.get("suit"),
               "now_c": now, "faire_low_c": it.get("faire_low_c"), "faire_median_c": it.get("faire_median_c"),
               "faire_units": it.get("faire_units"), "listed_now": listed, "deposit_c": dep,
               "dec28_low_c": it.get("dec28_low_c")}
        if _num(r.get("sold_strict")) is not None:
            row["sold_strict"] = round(r["sold_strict"], 1)
            row["sold_strict_src"] = r.get("sold_strict_src")
        fl, fm = _num(it.get("faire_low_c")), _num(it.get("faire_median_c"))
        if now and fl:
            row["net_low_c"] = round(fl * AH_KEEP - dep - now)
            row["net_low_pct"] = round((fl * AH_KEEP - dep - now) / now * 100, 1)
        if now and fm:
            row["net_median_c"] = round(fm * AH_KEEP - dep - now)
            row["net_median_pct"] = round((fm * AH_KEEP - dep - now) / now * 100, 1)
        rows.append({k: v for k, v in row.items() if v is not None})
    rise_info = base.get("rise_since_dec28") if isinstance(base.get("rise_since_dec28"), dict) else {}
    return {
        "title": f"Darkmoon cards ahead of the {nxt.get('label', 'next Darkmoon Faire')}, {nxt.get('start')} to {nxt.get('end')}",
        "faire": base.get("faire"),
        "next_faire": nxt,
        "source": base.get("source"),
        "rows": rows,
        "rise_since_dec28": rise_info,
        "notes": [
            "Net % = last faire week's price x 0.95 (5% AH cut), minus one 24h deposit (60% of the vendor price: 0.75g per card, 6g per deck), divided by today's lowest listing, minus 1. The deposit comes back if the listing sells; it is lost if the listing expires.",
            "'Last faire low' is the median across Dec 7-13 of each day's lowest listing; 'last faire median' is the same for each day's median listing. A new listing has to beat the cheapest one, so the low column is the realistic sale price and the median column is optimistic.",
            "Sold/day (est.) is the estimate the honest backtest uses: units that left the AH per day (Forever AH's count, "
            "which includes expired listings) minus the units listed (the most that can expire in a day), never below the "
            "average daily drop in listed units. It is rough: cancels push it up, quick resales between scans push it down. "
            "Listed/day is units listed during the faire week, not units sold.",
            "Card prices have already risen since Dec 28 (daily history): the median card's daily lowest listing went "
            + (f"{rise_info['dec28_to_dec30_pct']:+.0f}% from Dec 28 to Dec 30 ({rise_info['dec28_to_dec30_up']} of {rise_info['cards']} cards up)"
               if _num(rise_info.get("dec28_to_dec30_pct")) is not None else "up")
            + (f", and {rise_info['dec21_27_to_dec28_30_pct']:+.0f}% from Dec 21-27 to Dec 28-30"
               if _num(rise_info.get("dec21_27_to_dec28_30_pct")) is not None else "") + ".",
            "Timing mattered last time, but the +76% (early) vs +15% (eve) figures are from raid consumables around the Dec 9 raid opening, not from the cards. On the cards, buying Dec 1-6 and selling at the median listing on Dec 9-12 was about +154% net of the cut, and buying on the eve (Dec 7-8) about +106%. Buying late earned less, but both were positive. One faire is one example.",
            "History only, not a forecast and not backtested. Every purchase is your own click.",
        ],
    }


# --------------------------------------------------------------------------- orchestration

GEM_KEYS = ("gemini_ok_at_utc", "gemini_attempt_at_utc", "model", "summary", "claims", "gemini_catalysts",
            "grounded_sources", "dropped_unsourced", "search_queries", "route", "feed_items", "feeds")


def due(prev: dict | None, now: datetime, force: bool = False) -> tuple[bool, str]:
    if force:
        return True, "forced"
    if not isinstance(prev, dict):
        return True, "no previous sentiment"
    ok = parse_iso(prev.get("gemini_ok_at_utc"))
    att = parse_iso(prev.get("gemini_attempt_at_utc"))
    if ok and (now - ok) < timedelta(hours=MIN_AGE_H):
        return False, f"last good result {(now - ok).total_seconds() / 3600:.1f}h old (< {MIN_AGE_H:.0f}h)"
    if att and (not ok or att > ok) and (now - att) < timedelta(hours=RETRY_H):
        return False, f"last attempt {(now - att).total_seconds() / 3600:.1f}h ago failed; retry after {RETRY_H:.0f}h"
    return True, "due"


def call_grounded(prompt: str, key: str, budget_s: float = STEP_BUDGET_S, models=GROUNDING_MODELS, post=http_post):
    """Try models in order inside the budget. Returns (response, model, errors)."""
    t0 = time.monotonic()
    errs: list[str] = []
    for m in models:
        left = budget_s - (time.monotonic() - t0)
        if left < 15:
            errs.append("budget exhausted")
            break
        url = f"{GEMINI_API_BASE}/models/{urllib.parse.quote(m, safe='.-_')}:generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "tools": [{"google_search": {}}]}
        try:
            return post(url, body, key, min(CALL_TIMEOUT_S, left)), m, errs
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                detail = ""
            errs.append(f"{m}: HTTP {e.code} {detail}")
            if e.code in (401, 403):
                break
        except Exception as e:  # noqa: BLE001
            errs.append(f"{m}: {type(e).__name__}: {e}")
    return None, "", errs


def response_text(resp: dict) -> str:
    parts = (((resp.get("candidates") or [{}])[0] or {}).get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))


def assemble(prev: dict | None, gem: dict | None, mkt: dict, catalysts_path: Path, now: datetime) -> dict:
    """Output object: Gemini part (new or kept from prev) + curated catalysts + price context."""
    prev = prev if isinstance(prev, dict) else {}
    g = gem if gem is not None else {k: prev.get(k) for k in GEM_KEYS}
    curated, meta, note = load_curated(catalysts_path, mkt)
    cats = merge_catalysts(curated, g.get("gemini_catalysts") or [], now.astimezone(CT).strftime("%Y-%m-%d"))
    claims = g.get("claims") or []
    buy, avoid = build_buy_ahead(claims, cats, mkt, now.astimezone(CT).strftime("%Y-%m-%d"))
    ok = parse_iso(g.get("gemini_ok_at_utc"))
    return {
        "schema": SCHEMA,
        "label": LABEL,
        "generated_at_utc": iso(now),
        "generated_at_ct": ct_label(now),
        "gemini_ok_at_utc": g.get("gemini_ok_at_utc"),
        "gemini_ok_at_ct": ct_label(ok),
        "gemini_attempt_at_utc": g.get("gemini_attempt_at_utc"),
        "model": g.get("model"),
        "summary": g.get("summary") or "",
        "claims": claims,
        "gemini_catalysts": g.get("gemini_catalysts") or [],
        "grounded_sources": g.get("grounded_sources") or [],
        "search_queries": g.get("search_queries") or [],
        "dropped_unsourced": g.get("dropped_unsourced") or 0,
        "route": g.get("route"),
        "route_label": {ROUTE_FEEDS: "Forever news feeds (WarcraftMaps, ForeverDB) read by Gemini without Google Search",
                        ROUTE_GROUNDED: "Gemini with Google Search"}.get(g.get("route")),
        "feed_items": g.get("feed_items") or [],
        "feeds": g.get("feeds") or [],
        "catalysts": cats,
        "curated": {"present": catalysts_path.exists(), "generated": meta.get("generated"),
                    "history_findings": meta.get("history_findings"), "note": note or None},
        "buy_ahead": buy,
        "avoid": avoid,
        "darkmoon": darkmoon_block(mkt, now.astimezone(CT).strftime("%Y-%m-%d")),
        "note": "Community and news signals only. Not backtested and not part of Tonight's plan or the proven-setup gate. "
                "Buying advice only; every purchase is your own click.",
    }


def set_freshness(out: dict, now: datetime, error: str | None) -> None:
    ok = parse_iso(out.get("gemini_ok_at_utc"))
    age_h = (now - ok).total_seconds() / 3600 if ok else None
    if not ok:
        status = "unavailable"
    elif error or (age_h is not None and age_h > STALE_AFTER_H):
        status = "stale"
    else:
        status = "ok"
    out["status"] = status
    out["stale"] = status != "ok"
    out["age_h"] = round(age_h, 1) if age_h is not None else None
    out["last_error"] = sanitize(error, 900) if error else None


def _grounded_result(resp: dict, model: str, mkt: dict, now: datetime, attempt: str):
    """(gem, error) from a grounded response."""
    grounded = grounding_sources(resp)
    parsed = extract_json(response_text(resp))
    if not isinstance(parsed, dict):
        return None, f"{model}: response was not JSON"
    if not grounded:
        return None, f"{model}: no grounding sources returned"
    claims, dropped = clean_claims(parsed, grounded, mkt)
    gcats = clean_gemini_catalysts(parsed, grounded, mkt)
    queries: list[str] = []
    for cand in resp.get("candidates") or []:
        queries += [q for q in ((cand or {}).get("groundingMetadata") or {}).get("webSearchQueries") or [] if isinstance(q, str)]
    gem = {"gemini_ok_at_utc": iso(now), "gemini_attempt_at_utc": attempt, "model": model,
           "summary": _txt(parsed.get("summary"), 600), "claims": claims, "gemini_catalysts": gcats,
           "grounded_sources": grounded[:30], "dropped_unsourced": dropped, "search_queries": queries[:12],
           "route": ROUTE_GROUNDED, "feed_items": [], "feeds": []}
    log(f"{model} (grounded): {len(claims)} sourced claims ({dropped} dropped without sources), {len(gcats)} catalysts, "
        f"{len(grounded)} grounding sources")
    return gem, None


def _feeds_result(items: list[dict], feeds: list[dict], latest: dict, mkt: dict, key: str, post, now: datetime, attempt: str):
    """(gem, error) from the news-feeds route: plain Gemini over the feed items, exact feed-URL citations only."""
    resp, model, errs = call_plain(build_feed_prompt(items, latest, mkt, now.astimezone(CT)), key, post=post)
    if resp is None:
        return None, "plain Gemini call failed: " + " | ".join(errs)
    parsed = extract_json(response_text(resp))
    if not isinstance(parsed, dict):
        return None, f"{model}: response was not JSON"
    claims, dropped = clean_claims(parsed, items, mkt, matcher=match_feed_sources, origin="feeds")
    gcats = clean_gemini_catalysts(parsed, items, mkt, matcher=match_feed_sources, origin="feeds")
    cited = {x["url"] for c in claims for x in c["sources"]} | {x["url"] for c in gcats for x in c["sources"]}
    gem = {"gemini_ok_at_utc": iso(now), "gemini_attempt_at_utc": attempt, "model": model,
           "summary": _txt(parsed.get("summary"), 600), "claims": claims, "gemini_catalysts": gcats,
           # every feed item given to Gemini counts as an allowed source (claims cite a subset)
           "grounded_sources": [{"url": it["url"], "title": it["title"]} for it in items],
           "dropped_unsourced": dropped, "search_queries": [], "route": ROUTE_FEEDS,
           "feed_items": [{"feed": it["feed"], "title": it["title"], "url": it["url"],
                           "date": it["published"].astimezone(CT).strftime("%Y-%m-%d") if it.get("published") else None,
                           "cited": it["url"] in cited} for it in items],
           "feeds": feeds}
    log(f"{model} (news feeds, {len(items)} items): {len(claims)} cited claims ({dropped} dropped without a feed URL), "
        f"{len(gcats)} catalysts")
    return gem, None


def run_step(force: bool = False, post=http_post, now: datetime | None = None, out_path: Path = OUT_PATH,
             catalysts_path: Path = CATALYSTS_PATH, latest_path: Path = LATEST_PATH, trends_path: Path = TRENDS_PATH,
             key: str | None = None, fetch=None) -> dict:
    now = now or now_utc()
    fetch = fetch or http_get
    prev = load_json(out_path, None)
    latest = load_json(latest_path, {})
    mkt = market_index(latest, load_json(trends_path, {}), load_full_history(), load_json(CATALOG_PATH, {}))
    key = os.environ.get("GEMINI_API_KEY", "").strip() if key is None else key
    gem, error = None, None
    is_due, why = due(prev, now, force or os.environ.get("SENTIMENT_FORCE") == "1")
    if os.environ.get("SENTIMENT_DISABLE") == "1":
        is_due, why = False, "disabled by SENTIMENT_DISABLE"
    if is_due and not key:
        is_due, error = False, "GEMINI_API_KEY not set"
    if is_due:
        attempt = iso(now)
        errors: list[str] = []

        def feeds_route():
            items, feeds = collect_feed_items(now, fetch=fetch)
            ok_feeds = [f["feed"] for f in feeds if f.get("ok")]
            log(f"news feeds ({why}): {len(items)} recent items from {', '.join(ok_feeds) or 'no feed'}")
            if not items:
                return None, "no recent news feed items (" + "; ".join(
                    f"{f['feed']}: {f.get('error') or 'none recent'}" for f in feeds) + ")"
            return _feeds_result(items, feeds, latest, mkt, key, post, now, attempt)

        def grounded_route():
            log(f"grounded Gemini call, one model ({why})")
            resp, model, errs = call_grounded(build_prompt(latest, now.astimezone(CT)), key, post=post)
            if resp is None:
                return None, "grounded Gemini call failed: " + " | ".join(errs)
            return _grounded_result(resp, model, mkt, now, attempt)

        routes = [grounded_route, feeds_route] if GROUNDING_FIRST else [feeds_route, grounded_route]
        for route in routes:
            gem, err = route()
            if gem is not None:
                break
            errors.append(err)
            gem = None
        if gem is None:
            error = "Gemini call failed: " + " | ".join(errors)
            gem = {k: (prev or {}).get(k) for k in GEM_KEYS}
            gem["gemini_attempt_at_utc"] = attempt
    else:
        log(f"skip Gemini call: {why}")
        if isinstance(prev, dict) and prev.get("last_error"):
            error = prev.get("last_error")  # still inside the retry wait after a failure
    out = assemble(prev, gem, mkt, catalysts_path, now)
    set_freshness(out, now, error)
    if key and key in json.dumps(out, ensure_ascii=False):
        raise RuntimeError("refusing to write output containing the API key")
    write_json(out_path, out)
    log(f"wrote {out_path.name}: status={out['status']} route={out.get('route')} claims={len(out['claims'])} "
        f"buy_ahead={len(out['buy_ahead'])} catalysts={len(out['catalysts'])}")
    return out


def refresh_merge(out_path: Path = OUT_PATH, catalysts_path: Path = CATALYSTS_PATH, latest_path: Path = LATEST_PATH,
                  trends_path: Path = TRENDS_PATH, now: datetime | None = None) -> dict | None:
    """Build-time refresh (no Gemini call): re-merge data/catalysts.json and re-price the lists from the latest scan,
    so curated catalysts and current prices show without waiting for the next daily Gemini call. Keeps the Gemini
    part and its freshness. Does nothing when there is no sentiment.json yet."""
    prev = load_json(out_path, None)
    if not isinstance(prev, dict):
        prev = {}  # no Gemini result yet: still show curated catalysts, marked unavailable
    now = now or now_utc()
    mkt = market_index(load_json(latest_path, {}), load_json(trends_path, {}), load_full_history(), load_json(CATALOG_PATH, {}))
    out = assemble(prev, None, mkt, catalysts_path, now)
    ok = parse_iso(out.get("gemini_ok_at_utc"))
    err = prev.get("last_error") if prev.get("status") in ("stale", "unavailable") else None
    set_freshness(out, now, err)
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key and key in json.dumps(out, ensure_ascii=False):
        raise RuntimeError("refusing to write output containing the API key")
    cmp_keys = [k for k in out if k not in ("generated_at_utc", "generated_at_ct", "age_h")]
    if all(prev.get(k) == out.get(k) for k in cmp_keys) and set(prev) >= set(out):
        return prev  # unchanged: keep the file (and its generated time) as is
    write_json(out_path, out)
    return out


def main() -> int:
    try:
        if "--merge-only" in sys.argv:
            refresh_merge()
        else:
            run_step(force="--force" in sys.argv)
    except Exception as e:  # noqa: BLE001
        log(f"WARN sentiment step failed ({type(e).__name__}: {e}); scan continues")
    return 0


if __name__ == "__main__":
    sys.exit(main())

