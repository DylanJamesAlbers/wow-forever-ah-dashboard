#!/usr/bin/env python3
"""Fetch daily Classic (Era / Hardcore / SoD) and Forever auction-house history from the public wowauctions.net API.

Source: https://api.wowauctions.net/v2/ah/{realm}/{faction}/items/{id}/history?bucket=day&from=..&to=..
(no account or key; history starts 2026-11-10; one or more scans per day; fields avg_price, min_buyout, quantity).
Writes data/classic_cache.json.gz: {"realms": {...}, "items": {...}, "series": {"realm|faction": {"id": [[day, min, avg, qty, scans], ...]}}}
Polite: <= 3 workers, ~0.35 s per request, one retry. Run: python3 scripts/classic_fetch.py [--max-era 30]
"""
from __future__ import annotations
import argparse, gzip, json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "classic_cache.json.gz"
API = "https://api.wowauctions.net"
UA = {"User-Agent": "Mozilla/5.0 (wow-forever-ah-dashboard research; daily aggregates only)"}

CARDS = {19227: "Ace of Beasts", 19228: "Beasts Deck", 19257: "Warlords Deck", 19267: "Elementals Deck", 19277: "Portals Deck"}
TURNIN = {5134: "Small Furry Paw", 11407: "Torn Bear Pelt", 4582: "Soft Bushy Tail", 5117: "Vibrant Plume", 11404: "Evil Bat Eye",
          19933: "Glowing Scorpid Blood", 4363: "Copper Modulator", 4375: "Whirring Bronze Gizmo", 9313: "Green Fireworks",
          11590: "Mechanical Repair Kit", 15994: "Thorium Widget", 2309: "Embossed Leather Boots", 2314: "Toughened Leather Armor",
          5739: "Barbaric Harness", 8185: "Turtle Scale Leggings", 15564: "Rugged Armor Kit"}
CONSUMABLE = {13444: "Major Mana Potion", 13446: "Major Healing Potion", 13512: "Flask of Supreme Power", 13510: "Flask of the Titans",
              13511: "Flask of Distilled Wisdom", 13452: "Elixir of the Mongoose", 13457: "Greater Fire Protection Potion",
              13454: "Greater Arcane Elixir", 9206: "Elixir of Giants", 20007: "Mageblood Potion", 5634: "Free Action Potion",
              3387: "Limited Invulnerability Potion", 13459: "Greater Shadow Protection Potion", 13458: "Greater Nature Protection Potion",
              12820: "Winterfall Firewater", 9264: "Elixir of Shadow Power", 21546: "Elixir of Greater Firepower", 12404: "Dense Sharpening Stone",
              20749: "Brilliant Wizard Oil", 20748: "Brilliant Mana Oil", 13445: "Elixir of Superior Defense", 9187: "Elixir of Greater Agility",
              3825: "Elixir of Fortitude", 13447: "Elixir of the Sages", 20004: "Major Troll's Blood Potion", 13442: "Mighty Rage Potion",
              18253: "Major Rejuvenation Potion", 13456: "Greater Frost Protection Potion"}
MATERIAL = {13468: "Black Lotus", 13463: "Dreamfoil", 13465: "Mountain Silversage", 13466: "Plaguebloom", 13464: "Golden Sansam",
            13467: "Icecap", 8846: "Gromsblood", 8831: "Purple Lotus", 8845: "Ghost Mushroom", 12363: "Arcane Crystal", 12359: "Thorium Bar",
            12360: "Arcanite Bar", 10620: "Thorium Ore", 14047: "Runecloth", 14256: "Felcloth", 14342: "Mooncloth", 4304: "Thick Leather",
            8170: "Rugged Leather", 7078: "Essence of Fire", 7076: "Essence of Earth", 7082: "Essence of Air", 12808: "Essence of Undeath",
            14344: "Large Brilliant Shard", 16204: "Illusion Dust", 12811: "Righteous Orb", 4338: "Mageweave Cloth", 3575: "Iron Bar",
            2589: "Linen Cloth", 2592: "Wool Cloth", 7910: "Star Ruby", 12803: "Living Essence", 7080: "Essence of Water", 3356: "Kingsblood",
            3820: "Stranglekelp", 2453: "Bruiseweed", 3357: "Liferoot", 8838: "Sungrass", 8839: "Blindweed"}


def card_ids() -> dict:
    """The 32 single cards + 4 decks (ids from data/darkmoon_baseline.json when present)."""
    out = dict(CARDS)
    try:
        b = json.loads((ROOT / "data" / "darkmoon_baseline.json").read_text())
        for it in b.get("items", []):
            out[int(it["item_id"])] = it.get("name") or str(it["item_id"])
    except Exception:
        pass
    return out


def get(path: str, tries: int = 3):
    for a in range(tries):
        try:
            req = urllib.request.Request(API + path, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            if code in (400, 404):
                return None
            time.sleep(2 * (a + 1))
    return None


def pick_realms(max_era: int) -> list[tuple[str, str, str]]:
    ov = get("/v2/realms/overview?regions=eu,us") or {"realms": []}
    sv = get("/v2/servers") or {"servers": []}
    facs = {}
    for s in sv["servers"]:
        for r in s.get("realms", []):
            facs[r["route_name"]] = (s["route_name"], sorted({a["faction"] for a in r.get("auction_houses", [])}))
    classic = []
    forever = []
    for r in ov["realms"]:
        name = r["realm"]
        srv, fl = facs.get(name, ("", []))
        if srv.startswith("forever"):
            for f in ("alliance", "horde"):
                forever.append((name, f, "forever", r.get("auctions", 0)))
        elif srv.startswith("classic-era"):
            kind = "sod" if "-sod-" in name else ("hardcore" if "-hc-" in name else ("era" if "-era-" in name else "anniversary"))
            for f in fl:
                if f in ("alliance", "horde"):
                    classic.append((name, f, kind, r.get("auctions", 0)))
    classic.sort(key=lambda x: -x[3])
    return [(a, b, c) for a, b, c, _ in classic[: 2 * max_era]] + [(a, b, c) for a, b, c, _ in forever]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-era", type=int, default=30, help="busiest Classic realms to pull (both factions each)")
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args(argv)
    items = {}
    for grp, d in (("card", card_ids()), ("turnin", TURNIN), ("consumable", CONSUMABLE), ("material", MATERIAL)):
        for k, v in d.items():
            items.setdefault(str(k), {"name": v, "group": grp})
    realms = pick_realms(a.max_era)
    print(f"{len(realms)} auction houses x {len(items)} items", flush=True)
    jobs = [(r, f, k, iid) for r, f, k in realms for iid in items]
    series: dict = {}
    t0 = time.time()

    def work(j):
        r, f, k, iid = j
        d = get(f"/v2/ah/{r}/{f}/items/{iid}/history?bucket=day&from=2026-01-01&to=2026-12-31")
        pts = (d or {}).get("points") or []
        rows = [[p["time"][:10], p.get("min_buyout") or 0, p.get("avg_price") or 0, p.get("quantity"), p.get("scans", 1)] for p in pts]
        time.sleep(0.15)
        return j, rows

    done = 0
    with ThreadPoolExecutor(max_workers=min(3, a.workers)) as ex:
        for (r, f, k, iid), rows in ex.map(work, jobs):
            done += 1
            if rows:
                series.setdefault(f"{r}|{f}", {})[iid] = rows
            if done % 500 == 0:
                print(f"{done}/{len(jobs)} {time.time()-t0:.0f}s", flush=True)
    out = {"source": API + "/v2/ah/{realm}/{faction}/items/{id}/history?bucket=day", "fetched": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "realms": {f"{r}|{f}": k for r, f, k in realms}, "items": items, "series": series}
    OUT.write_bytes(gzip.compress(json.dumps(out, separators=(",", ":")).encode(), 9))
    print("wrote", OUT, OUT.stat().st_size, "bytes", len(series), "AHs with data", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
