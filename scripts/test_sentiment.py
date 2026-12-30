#!/usr/bin/env python3
"""Tests for the Community & what's coming section: scripts/sentiment.py (schema validation, grounding-source filter,
catalyst merge, daily cache, failure fallback, no key leaks), the Community tab shell, sentiment.js rendering and
Ask AI context.

Run: python3 scripts/test_sentiment.py
"""
from __future__ import annotations

import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sentiment as S  # noqa: E402

FIX = ROOT / "scripts" / "fixtures" / "catalysts_placeholder.json"
FAKE_KEY = "AIza" + "Q" * 35
NOW = datetime(2026, 12, 30, 14, 5, tzinfo=timezone.utc)

GROUNDED = [
    {"url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA", "title": "reddit.com"},
    {"url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/BBB", "title": "worldofwarcraft.blizzard.com"},
]


def gem_response(payload, grounded=GROUNDED):
    return {
        "candidates": [{
            "content": {"parts": [{"text": json.dumps(payload)}]},
            "groundingMetadata": {"groundingChunks": [{"web": {"uri": g["url"], "title": g["title"]}} for g in grounded],
                                  "webSearchQueries": ["wow forever phase 2"]},
        }]
    }


PAYLOAD = {
    "summary": "Community expects raid consumables to rise.",
    "claims": [
        {"item": "Flask of Supreme Power", "direction": "up", "strength": "high", "reason": "raid prep",
         "catalyst": "raid release", "catalyst_date": "2027-01-14", "date_confidence": "rumored",
         "source_urls": ["https://www.reddit.com/r/wowforever/comments/x"]},
        {"item": "Black Lotus", "direction": "up", "strength": "medium", "reason": "flask demand", "source_urls": []},
        {"item": "Made Up Item", "direction": "up", "strength": "low", "reason": "x", "source_urls": ["https://not-grounded.example/a"]},
        {"item": "Dreamfoil", "direction": "sideways", "strength": "low", "reason": "bad direction",
         "source_urls": ["https://reddit.com/a"]},
        {"item": "Runecloth", "direction": "down", "strength": "low", "reason": "oversupply", "source_urls": ["https://reddit.com/b"]},
    ],
    "catalysts": [
        {"title": "Placeholder raid release", "date": "2027-01-14", "date_confidence": "rumored", "summary": "dup of curated",
         "source_urls": ["https://reddit.com/c"], "items": [{"name": "Flask of Supreme Power", "expected": "up", "why": "x"}]},
        {"title": "Winter Veil", "date": "2026-12-15", "date_confidence": "confirmed", "summary": "holiday",
         "source_urls": ["https://worldofwarcraft.blizzard.com/news"], "items": []},
        {"title": "Unsourced event", "date": None, "source_urls": ["https://elsewhere.example/"], "items": []},
    ],
}


def no_feeds(url, timeout):
    raise OSError("feed unavailable in tests")


FEED_URLS = {
    "wm": "https://warcraftmaps.com/news/auction-house-30-december-potions-cheaper",
    "blue": "https://warcraftmaps.com/news/blue-darkmoon-decks-turn-in",
    "fdb": "https://foreverdb.net/article/whats-selling-wow-forever-auction-house-2026-12-29",
}


def rss(items):
    body = "".join(
        f"<item><title>{t}</title><link>{u}</link><guid>{u}</guid><pubDate>{d}</pubDate>"
        f"<description>&lt;p&gt;{desc}&lt;/p&gt;</description></item>" for t, u, d, desc in items)
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>' + body + "</channel></rss>").encode()


FEEDS_XML = {
    "https://warcraftmaps.com/news/feed": rss([
        ("Auction house, 30 December: potions cheaper", FEED_URLS["wm"], "Wed, 30 Dec 2026 12:06:00 +0000", "Potions cheaper &amp; Black Lotus falls."),
        ("Old story", "https://warcraftmaps.com/news/old-story", "Mon, 01 Dec 2026 12:00:00 +0000", "Too old."),
    ]),
    "https://warcraftmaps.com/news/blue-posts/feed": rss([
        ("Darkmoon decks can be turned in", FEED_URLS["blue"], "Sat, 26 Dec 2026 19:39:00 +0000", "Blue post."),
    ]),
    "https://foreverdb.net/feed/news.xml": rss([
        ("What's selling on the auction house: December 29", FEED_URLS["fdb"], "Tue, 29 Dec 2026 23:04:23 +0000", "Best sellers."),
    ]),
}


def feeds_fetch(fail=()):
    def fetch(url, timeout):
        if url in fail:
            raise TimeoutError("feed timed out")
        return FEEDS_XML[url]
    return fetch


FEED_PAYLOAD = {
    "summary": "News points to cheaper potions and the January Darkmoon Faire.",
    "claims": [
        {"item": "Black Lotus", "direction": "down", "strength": "medium", "reason": "Black Lotus falls",
         "source_urls": [FEED_URLS["wm"]]},
        {"item": "Beasts Deck", "direction": "up", "strength": "medium", "reason": "decks turned in",
         "source_urls": [FEED_URLS["blue"] + "/"]},
        {"item": "Invented Item", "direction": "up", "strength": "high", "reason": "made up",
         "source_urls": ["https://warcraftmaps.com/news/not-in-the-feed"]},
        {"item": "Other Site", "direction": "up", "strength": "low", "reason": "x", "source_urls": ["https://reddit.com/r/x"]},
        {"item": "No Source", "direction": "up", "strength": "low", "reason": "x", "source_urls": []},
    ],
    "catalysts": [
        {"title": "Darkmoon Faire turn-ins", "date": "2027-01-04", "date_confidence": "confirmed", "summary": "s",
         "source_urls": [FEED_URLS["blue"]], "items": [{"name": "Beasts Deck", "expected": "up", "why": "x"}]},
        {"title": "Invented event", "date": None, "source_urls": ["https://foreverdb.net/article/made-up"], "items": []},
    ],
}


def plain_response(payload):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sentiment-test-"))
        self.out = self.tmp / "sentiment.json"
        self.cat = self.tmp / "catalysts.json"
        self.latest = ROOT / "data" / "latest.json"
        self.trends = ROOT / "data" / "fah_trends.json"
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_step(self, post, now=NOW, key=FAKE_KEY, force=False, fetch=None):
        # default: every feed fails, so the grounded fallback path is exercised without network access
        return S.run_step(force=force, post=post, now=now, out_path=self.out, catalysts_path=self.cat,
                          latest_path=self.latest, trends_path=self.trends, key=key, fetch=fetch or no_feeds)

    def ok_post(self, url, body, key, timeout):
        self.calls.append((url, body, key))
        return gem_response(PAYLOAD)

    def fail_post(self, url, body, key, timeout):
        self.calls.append((url, body, key))
        raise TimeoutError("slow")


class TestSources(Base):
    def test_only_grounded_sources_kept(self):
        mkt = S.market_index({}, {})
        claims, dropped = S.clean_claims(PAYLOAD, GROUNDED, mkt)
        self.assertEqual([c["item"] for c in claims], ["Flask of Supreme Power", "Runecloth"])
        self.assertEqual(dropped, 2)  # no sources, and a source that is not in the grounding metadata
        self.assertEqual(claims[0]["sources"][0]["url"], GROUNDED[0]["url"])

    def test_no_grounding_means_no_claims(self):
        claims, dropped = S.clean_claims(PAYLOAD, [], S.market_index({}, {}))
        self.assertEqual(claims, [])

    def test_gemini_catalysts_need_sources(self):
        cats = S.clean_gemini_catalysts(PAYLOAD, GROUNDED, S.market_index({}, {}))
        self.assertEqual([c["title"] for c in cats], ["Placeholder raid release", "Winter Veil"])

    def test_extract_json_with_fence(self):
        f = chr(96) * 3
        self.assertEqual(S.extract_json(f + 'json\n{"a": 1}\n' + f), {"a": 1})
        self.assertEqual(S.extract_json('Here: {"a": 2} thanks'), {"a": 2})
        self.assertIsNone(S.extract_json("no json"))


class TestCatalysts(Base):
    def test_placeholder_schema_valid(self):
        self.assertEqual(S.validate_catalysts(json.loads(FIX.read_text())), [])

    def test_schema_problems_reported(self):
        bad = json.loads(FIX.read_text())
        bad["catalysts"][0]["date_confidence"] = "maybe"
        bad["catalysts"][0]["items"][0]["expected"] = "sideways"
        bad["catalysts"][1]["date"] = "soon"
        probs = S.validate_catalysts(bad)
        self.assertEqual(len(probs), 3, probs)
        self.assertTrue(S.validate_catalysts([]))
        self.assertTrue(S.validate_catalysts({"catalysts": "x"}))

    def test_missing_and_broken_file(self):
        mkt = S.market_index({}, {})
        self.assertEqual(S.load_curated(self.cat, mkt)[0], [])
        self.cat.write_text("{not json")
        cats, _m, note = S.load_curated(self.cat, mkt)
        self.assertEqual(cats, [])
        self.assertIn("unreadable", note)

    def test_merge_prefers_curated_and_dedups(self):
        shutil.copy(FIX, self.cat)
        mkt = S.market_index(json.loads(self.latest.read_text()), json.loads(self.trends.read_text()))
        curated, meta, _ = S.load_curated(self.cat, mkt)
        self.assertEqual(len(curated), 2)
        self.assertEqual(curated[0]["sources"][0]["title"], "Example official post")
        gem = S.clean_gemini_catalysts(PAYLOAD, GROUNDED, mkt)
        merged = S.merge_catalysts(curated, gem, today="2026-12-30")
        titles = [c["title"] for c in merged]
        self.assertEqual(titles.count("Placeholder raid release"), 1)
        self.assertEqual(next(c for c in merged if c["title"] == "Placeholder raid release")["origin"], "curated")
        self.assertTrue(next(c for c in merged if c["title"] == "Winter Veil")["past"])
        self.assertEqual(titles[-1], "Placeholder undated patch")  # undated last

    def test_buy_ahead_has_price_context_and_history_check(self):
        shutil.copy(FIX, self.cat)
        out = self.run_step(self.ok_post)
        names = [b["name"] for b in out["buy_ahead"]]
        self.assertIn("Flask of Supreme Power", names)
        f = next(b for b in out["buy_ahead"] if b["name"] == "Flask of Supreme Power")
        for k in ("now_c", "typical_c", "sold_per_day"):
            self.assertIsInstance(f.get(k), (int, float), k)
        self.assertEqual(f["history_check"]["moved_pct"], 12.5)
        self.assertIn(f["confidence"], ("low", "medium", "high"))
        self.assertTrue(f["sources"])
        self.assertIn("Runecloth", [a["name"] for a in out["avoid"]])
        self.assertNotIn("Placeholder Falling Item", names)


class TestPipeline(Base):
    def test_success_writes_schema(self):
        out = self.run_step(self.ok_post)
        for k in ("schema", "label", "generated_at_utc", "status", "claims", "catalysts", "buy_ahead", "avoid", "grounded_sources"):
            self.assertIn(k, out)
        self.assertEqual(out["status"], "ok")
        self.assertIn("Not backtested", out["label"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]["tools"], [{"google_search": {}}])
        self.assertEqual(self.calls[0][2], FAKE_KEY)

    def test_once_a_day_cache(self):
        self.run_step(self.ok_post)
        self.run_step(self.ok_post, now=NOW + timedelta(hours=9))
        self.assertEqual(len(self.calls), 1)
        self.run_step(self.ok_post, now=NOW + timedelta(hours=23))
        self.assertEqual(len(self.calls), 2)

    def test_failure_keeps_last_good_and_marks_stale(self):
        good = self.run_step(self.ok_post)
        out = self.run_step(self.fail_post, now=NOW + timedelta(hours=24))
        self.assertEqual(out["status"], "stale")
        self.assertTrue(out["stale"])
        self.assertEqual(out["claims"], good["claims"])
        self.assertEqual(out["gemini_ok_at_utc"], good["gemini_ok_at_utc"])
        self.assertIn("failed", out["last_error"])
        n = len(self.calls)
        self.run_step(self.fail_post, now=NOW + timedelta(hours=27))  # retry wait
        self.assertEqual(len(self.calls), n)
        self.assertEqual(json.loads(self.out.read_text())["status"], "stale")

    def test_failure_without_previous(self):
        out = self.run_step(self.fail_post)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["claims"], [])

    def test_http_error_failover_and_no_key_leak(self):
        def post(url, body, key, timeout):
            self.calls.append(url)
            raise urllib.error.HTTPError(url + "?key=" + key, 400, "bad " + key, {}, io.BytesIO(b"{}"))
        out = self.run_step(post)
        self.assertEqual(len(self.calls), 1)  # grounding is tried at most once per attempt
        text = self.out.read_text()
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn(FAKE_KEY, out.get("last_error") or "")

    def test_no_key_in_output_or_logs(self):
        old = os.environ.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = FAKE_KEY
        try:
            def post(url, body, key, timeout):
                raise RuntimeError("boom with key " + key)
            buf = io.StringIO()
            err, sys.stderr = sys.stderr, buf
            try:
                self.run_step(post)
            finally:
                sys.stderr = err
            self.assertNotIn(FAKE_KEY, self.out.read_text())
            self.assertNotIn(FAKE_KEY, buf.getvalue())
        finally:
            if old is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = old

    def test_ungrounded_response_is_failure(self):
        out = self.run_step(lambda *a: gem_response(PAYLOAD, grounded=[]))
        self.assertEqual(out["status"], "unavailable")
        self.assertIn("grounding", out["last_error"])

    def test_refresh_merge_picks_up_catalysts_without_calling_gemini(self):
        self.run_step(self.ok_post)
        shutil.copy(FIX, self.cat)
        out = S.refresh_merge(out_path=self.out, catalysts_path=self.cat, latest_path=self.latest, trends_path=self.trends,
                              now=NOW + timedelta(hours=1))
        self.assertTrue(out["curated"]["present"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(out["status"], "ok")
        self.cat.unlink()
        out = S.refresh_merge(out_path=self.out, catalysts_path=self.cat, latest_path=self.latest, trends_path=self.trends,
                              now=NOW + timedelta(hours=2))
        self.assertFalse(out["curated"]["present"])

    def test_main_never_raises(self):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "sentiment.py"), "--merge-only"], capture_output=True, text=True,
                           env={**os.environ, "SENTIMENT_DISABLE": "1"}, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0)


class TestPage(unittest.TestCase):
    def test_tab_shell_and_lazy_script(self):
        idx = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="t-community"', idx)
        self.assertIn('id="sentiment-root"', idx)
        self.assertRegex(idx, r'sentiment\.js\?v=[0-9a-f]{10}')
        self.assertIn("sentiment-root'),p=document.getElementById('community')", idx)

    def test_separate_from_plan(self):
        src = (ROOT / "scripts" / "sentiment.py").read_text(encoding="utf-8")
        self.assertNotIn("setup_gate", src)
        build = (ROOT / "scripts" / "build_dashboard.py").read_text(encoding="utf-8")
        self.assertNotIn("sentiment", build.split("def setup_gate", 1)[1].split("\ndef ", 1)[0] if "def setup_gate" in build else "")

    def test_sentiment_js_renders_states(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node missing")
        script = r'''
const S = require(process.argv[1]);
const d = JSON.parse(process.argv[2]);
const out = {};
out.ok = S.render(d);
out.stale = S.render(Object.assign({}, d, {status: "stale", age_h: 50}));
out.empty = S.render({status: "unavailable", catalysts: [], buy_ahead: []});
out.xss = S.render(Object.assign({}, d, {summary: "<img src=x onerror=alert(1)>", buy_ahead: [{name: "<b>x</b>", confidence: "low",
  sources: [{url: "javascript:alert(1)"}, {url: "https://example.com/a", title: "ok"}]}]}));
console.log(JSON.stringify(out));
'''
        d = {"status": "ok", "label": "Not backtested: community and news signals", "gemini_ok_at_ct": "2026-12-30 08:05 CST",
             "summary": "Mood", "catalysts": [{"title": "Raid", "date": "2027-01-14", "date_confidence": "rumored", "items": [], "sources": []}],
             "buy_ahead": [{"name": "Flask of Supreme Power", "confidence": "medium", "now_c": 170000, "typical_c": 200000,
                            "vs_typical_pct": -15, "room_pct": 17.6, "sold_per_day": 44, "sources": [{"url": GROUNDED[0]["url"], "title": "reddit.com"}]}],
             "avoid": []}
        r = subprocess.run([node, "-e", script, str(ROOT / "sentiment.js"), json.dumps(d)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout)
        self.assertIn("Not backtested", o["ok"])
        self.assertIn("Flask of Supreme Power", o["ok"])
        self.assertIn("Jan 14, 2027", o["ok"])
        self.assertIn("Community read updated", o["ok"])
        self.assertIn("Stale", o["stale"])
        self.assertIn("No sourced buy-ahead ideas", o["empty"])
        self.assertNotIn("<img", o["xss"])
        self.assertNotIn("javascript:", o["xss"])
        self.assertIn("https://example.com/a", o["xss"])

    def test_route_label_and_cited_feed_items_render(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node missing")
        script = r'''
const S = require(process.argv[1]);
const d = JSON.parse(process.argv[2]);
console.log(JSON.stringify({ok: S.render(d)}));
'''
        d = {"status": "ok", "gemini_ok_at_ct": "2026-12-30 13:00 CST", "route": "news_feeds",
             "route_label": "Forever news feeds (WarcraftMaps, ForeverDB) read by Gemini without Google Search",
             "feed_items": [{"feed": "WarcraftMaps news", "title": "Cited story", "url": FEED_URLS["wm"], "date": "2026-12-30", "cited": True},
                            {"feed": "ForeverDB news", "title": "Uncited story", "url": FEED_URLS["fdb"], "date": "2026-12-29", "cited": False},
                            {"feed": "x", "title": "<i>bad</i>", "url": "javascript:alert(1)", "cited": True}],
             "buy_ahead": [{"name": "Beasts Deck", "confidence": "medium", "note": "Bankroll: most of ~250g", "sources": []}],
             "avoid": [{"name": "Vibrant Plume", "why": "fell"}], "catalysts": []}
        r = subprocess.run([node, "-e", script, str(ROOT / "sentiment.js"), json.dumps(d)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        h = json.loads(r.stdout)["ok"]
        self.assertIn("source: Forever news feeds", h)
        self.assertIn("Cited story", h)
        self.assertNotIn("Uncited story", h)
        self.assertNotIn("javascript:", h)
        self.assertIn("Bankroll: most of ~250g", h)


class TestFeedsRoute(Base):
    def plain_post(self, url, body, key, timeout):
        self.calls.append((url, body, key))
        return plain_response(FEED_PAYLOAD)

    def test_rss_parsing_rss_and_atom(self):
        items = S.parse_feed(FEEDS_XML["https://warcraftmaps.com/news/feed"], "WM")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], FEED_URLS["wm"])
        self.assertEqual(items[0]["summary"], "Potions cheaper & Black Lotus falls.")
        self.assertEqual(items[0]["published"].year, 2026)
        atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom story</title>'
                '<link rel="alternate" href="https://example.com/atom-1"/><updated>2026-12-29T10:00:00Z</updated>'
                '<summary>Hello</summary></entry></feed>')
        a = S.parse_feed(atom, "Atom")
        self.assertEqual([(x["title"], x["url"]) for x in a], [("Atom story", "https://example.com/atom-1")])
        self.assertEqual(S.parse_feed(b"<rss><broken", "x"), [])
        self.assertEqual(S.parse_feed(b"", "x"), [])

    def test_collect_recent_skips_old_and_failed_feeds(self):
        items, status = S.collect_feed_items(NOW, fetch=feeds_fetch(fail={"https://foreverdb.net/feed/news.xml"}))
        urls = [i["url"] for i in items]
        self.assertIn(FEED_URLS["wm"], urls)
        self.assertIn(FEED_URLS["blue"], urls)
        self.assertNotIn("https://warcraftmaps.com/news/old-story", urls)  # older than ~10 days
        self.assertNotIn(FEED_URLS["fdb"], urls)
        bad = next(s for s in status if s["feed"] == "ForeverDB news")
        self.assertFalse(bad["ok"])
        self.assertIn("TimeoutError", bad["error"])

    def test_citation_filter_exact_feed_urls_only(self):
        items, _ = S.collect_feed_items(NOW, fetch=feeds_fetch())
        mkt = S.market_index({}, {})
        claims, dropped = S.clean_claims(FEED_PAYLOAD, items, mkt, matcher=S.match_feed_sources, origin="feeds")
        self.assertEqual([c["item"] for c in claims], ["Black Lotus", "Beasts Deck"])
        self.assertEqual(dropped, 3)  # invented URL on the same site, other site, no source
        self.assertEqual(claims[1]["sources"][0]["url"], FEED_URLS["blue"])  # trailing slash normalized
        cats = S.clean_gemini_catalysts(FEED_PAYLOAD, items, mkt, matcher=S.match_feed_sources, origin="feeds")
        self.assertEqual([c["title"] for c in cats], ["Darkmoon Faire turn-ins"])

    def test_feeds_route_first_without_grounding(self):
        out = self.run_step(self.plain_post, fetch=feeds_fetch())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["route"], "news_feeds")
        self.assertEqual(len(self.calls), 1)
        url, body, key = self.calls[0]
        self.assertIn("gemini-4-helium", url)
        self.assertNotIn("tools", body)  # plain call, no Google Search
        self.assertIn(FEED_URLS["wm"], body["contents"][0]["parts"][0]["text"])
        self.assertEqual([c["item"] for c in out["claims"]], ["Black Lotus", "Beasts Deck"])
        allowed = {i["url"] for i in out["feed_items"]}
        for c in out["claims"]:
            self.assertTrue(all(x["url"] in allowed for x in c["sources"]))
        self.assertTrue(any(i["cited"] for i in out["feed_items"]))
        self.assertEqual(out["dropped_unsourced"], 3)

    def test_feeds_failure_falls_back_to_one_grounded_call(self):
        def post(url, body, key, timeout):
            self.calls.append((url, body, key))
            if "tools" in body:
                return gem_response(PAYLOAD)
            raise urllib.error.HTTPError(url, 429, "quota", {}, io.BytesIO(b"{}"))
        out = self.run_step(post, fetch=feeds_fetch())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["route"], "grounded_search")
        grounded = [c for c in self.calls if "tools" in c[1]]
        self.assertEqual(len(grounded), 1)

    def test_no_feeds_and_grounding_429_once(self):
        def post(url, body, key, timeout):
            self.calls.append((url, body, key))
            raise urllib.error.HTTPError(url, 429, "quota", {}, io.BytesIO(b"{}"))
        out = self.run_step(post)  # feeds fail
        self.assertEqual(out["status"], "unavailable")
        grounded = [c for c in self.calls if "tools" in c[1]]
        plain = [c for c in self.calls if "tools" not in c[1]]
        self.assertEqual(len(grounded), 1)
        self.assertEqual(plain, [])
        self.assertIn("no recent news feed items", out["last_error"])

    def test_plain_models_fail_over_in_brief_order(self):
        def post(url, body, key, timeout):
            self.calls.append(url)
            if "gemini-4-helium:" in url:
                raise urllib.error.HTTPError(url, 503, "busy", {}, io.BytesIO(b"{}"))
            return plain_response(FEED_PAYLOAD)
        out = self.run_step(post, fetch=feeds_fetch())
        self.assertEqual(out["model"], "gemini-helium")
        self.assertEqual(S.PLAIN_MODELS[:2], ("gemini-4-helium", "gemini-helium"))

    def test_feeds_result_cached_for_a_day_and_route_kept_on_merge(self):
        self.run_step(self.plain_post, fetch=feeds_fetch())
        self.run_step(self.plain_post, now=NOW + timedelta(hours=9), fetch=feeds_fetch())
        self.assertEqual(len(self.calls), 1)
        out = S.refresh_merge(out_path=self.out, catalysts_path=self.cat, latest_path=self.latest, trends_path=self.trends,
                              now=NOW + timedelta(hours=1))
        self.assertEqual(out["route"], "news_feeds")
        self.assertTrue(out["feed_items"])

    def test_feeds_failure_keeps_last_good(self):
        good = self.run_step(self.plain_post, fetch=feeds_fetch())
        out = self.run_step(self.fail_post, now=NOW + timedelta(hours=24), fetch=feeds_fetch())
        self.assertEqual(out["status"], "stale")
        self.assertEqual(out["claims"], good["claims"])
        self.assertEqual(out["route"], "news_feeds")


class TestBuyAheadHonesty(unittest.TestCase):
    def test_same_read_claim_and_catalyst_count_once(self):
        mkt = S.market_index({}, {})
        claim = {"item": "Black Lotus", "item_id": None, "direction": "up", "strength": "medium", "reason": "dip",
                 "catalyst": "weekly cycle", "catalyst_date": None, "date_confidence": "unknown",
                 "sources": [{"url": FEED_URLS["wm"], "title": "a"}], "origin": "feeds"}
        cat = {"id": "feeds-1", "title": "Mid-week dip", "date": None, "date_confidence": "unknown", "summary": "",
               "sources": [{"url": FEED_URLS["fdb"], "title": "b"}], "origin": "feeds", "history_check": None, "past": False,
               "items": [{"item_id": None, "name": "Black Lotus", "expected": "up", "why": "dip"}]}
        buy, _ = S.build_buy_ahead([claim], [cat], mkt)
        b = next(x for x in buy if x["name"] == "Black Lotus")
        self.assertEqual(b["signals"], 1)
        self.assertEqual(b["origins"], ["feeds"])
        self.assertEqual(len(b["sources"]), 2)  # sources from both are still listed

    def test_community_only_never_high_and_conflict_is_low(self):
        mkt = S.market_index({}, {})
        def claim(item, direction, origin="feeds"):
            return {"item": item, "item_id": None, "direction": direction, "strength": "high", "reason": "r",
                    "catalyst": "c", "catalyst_date": "2027-01-04", "date_confidence": "confirmed",
                    "sources": [{"url": FEED_URLS["wm"], "title": "a"}, {"url": FEED_URLS["fdb"], "title": "b"},
                                {"url": FEED_URLS["blue"], "title": "c"}], "origin": origin}
        buy, _ = S.build_buy_ahead([claim("Three of Warlords", "up"), claim("Three of Warlords", "up", "gemini")], [], mkt)
        self.assertNotEqual(buy[0]["confidence"], "high")
        buy, _ = S.build_buy_ahead([claim("Green Winter Clothes", "up"), claim("Green Winter Clothes", "up", "gemini"),
                                    claim("Green Winter Clothes", "down", "curated")], [], mkt)
        g = next(x for x in buy if x["name"] == "Green Winter Clothes")
        self.assertTrue(g["conflict"])
        self.assertEqual(g["confidence"], "low")


class TestCuratedCleanup(unittest.TestCase):
    def test_curated_buy_ahead_is_honest(self):
        cat = json.loads((ROOT / "data" / "catalysts.json").read_text(encoding="utf-8"))
        items = {it["name"]: it for c in cat["catalysts"] for it in c.get("items", []) if not str(c["id"]).startswith("past-")}
        self.assertNotIn("Major Mana Potion", items)
        self.assertEqual(items["Vibrant Plume"]["expected"], "down")
        self.assertEqual(items["Flask of Supreme Power"].get("confidence"), "low")
        self.assertIn("bankroll", items["Beasts Deck"].get("note", "").lower())
        self.assertIn("few are listed", items["Beasts Deck"].get("note", ""))


class TestPageMore(unittest.TestCase):
    def test_ask_ai_includes_sentiment(self):
        js = (ROOT / "ask_ai.js").read_text(encoding="utf-8")
        self.assertIn("ctx.community_sentiment = cs", js)
        self.assertIn("loadSentiment()", js)


if __name__ == "__main__":
    unittest.main(verbosity=1)
