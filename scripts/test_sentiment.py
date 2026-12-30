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

    def run_step(self, post, now=NOW, key=FAKE_KEY, force=False):
        return S.run_step(force=force, post=post, now=now, out_path=self.out, catalysts_path=self.cat,
                          latest_path=self.latest, trends_path=self.trends, key=key)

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
        self.assertGreater(len(self.calls), 1)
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
        self.assertIn("Community search updated", o["ok"])
        self.assertIn("Stale", o["stale"])
        self.assertIn("No sourced buy-ahead ideas", o["empty"])
        self.assertNotIn("<img", o["xss"])
        self.assertNotIn("javascript:", o["xss"])
        self.assertIn("https://example.com/a", o["xss"])

    def test_ask_ai_includes_sentiment(self):
        js = (ROOT / "ask_ai.js").read_text(encoding="utf-8")
        self.assertIn("ctx.community_sentiment = cs", js)
        self.assertIn("loadSentiment()", js)


if __name__ == "__main__":
    unittest.main(verbosity=1)
