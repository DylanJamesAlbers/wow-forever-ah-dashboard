#!/usr/bin/env python3
"""Regenerate the FAKE AuctionTrends ledger fixture used by scripts/test_my_profits.py.

Runs scripts/fixtures/gen_ledger_fixture.lua, which records rows and crafts with the addon's own ledger code
(/workspace/wow-auction-trends, tests/load_addon.lua) and writes the file the way WoW writes SavedVariables.
It also writes the addon's own Ledger.Analyze results, which the dashboard's JS must reproduce.
Needs lua5.1. The fixture's times are relative to --now (default: now), so "today" rows stay today.
"""
import argparse
import os
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

ap = argparse.ArgumentParser()
ap.add_argument("--now", type=int, default=int(time.time()))
ap.add_argument("--out", default=str(HERE / "ledger_fixture.txt"))
ap.add_argument("--expected", default=str(HERE / "ledger_fixture_expected.txt"))
a = ap.parse_args()
env = dict(os.environ, FIX_NOW=str(a.now), FIX_OUT=a.out)
res = subprocess.run(["lua5.1", str(HERE / "gen_ledger_fixture.lua")], env=env, capture_output=True, text=True, check=True)
Path(a.expected).write_text(res.stdout, encoding="utf-8")
print(f"wrote {a.out} and {a.expected} (now={a.now})")
