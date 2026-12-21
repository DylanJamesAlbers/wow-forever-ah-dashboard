# WoW: Forever Gold Dashboard · US PvE Alliance (us-111)

A self-contained auction-house pipeline and static GitHub Pages dashboard whose only job is to **make gold**:
concrete buy/sell targets, net profit after the 5% AH cut, batch sizes, posting windows and a capital plan
for growing a ~250g bankroll — for an Alchemy 300 / Tailoring 240 player on US PvE Alliance (us-111).

Pure Python 3 standard library. No `pip install`, no build step.

## What's on the page

1. **Hero spotlight** – the single highest-ROI play right now + market verdict and sentiment.
2. **KPI strip** – Mooncloth / Arcanite / Legionite cooldown net profit (with 7-day sparklines) and the top flask.
3. **Highest-ROI gold plays** – 3–5 action cards: buy target, sell target, expected net profit, batch size, posting window.
4. **Capital deployment plan** – how to split ~250g, the reserve to keep, risk per bucket, and the 500g / 1,000g+ scale-up rule, next to the watchouts.
5. **7-day charts** – cooldown net margins vs. item prices; herbs & flasks indexed to day 1 (or raw price).
6. **Craft profits** – every complete Alchemy + Tailoring recipe; filter, search, sort.
7. **Pattern calls & flip radar** – falling knives vs. rebounds, flip candidates, live filtered deals.
8. **Market movers** – 24h / 7d risers and fallers among liquid items.

## Pipeline

| Step | Script | Output |
|---|---|---|
| Fetch | `scripts/fetch_ah_data.py` | `data/latest.json`, `data/item_ids_cache.json` |
| Analyze | `scripts/analyze_with_gemini.py` | `data/gemini_analysis.json` |
| Build | `scripts/build_dashboard.py` | `index.html` |
| Verify | `scripts/verify.py` | exit code 0 / 1 |

```bash
python3 scripts/fetch_ah_data.py        # ~1-7 min depending on API load
python3 scripts/analyze_with_gemini.py
python3 scripts/build_dashboard.py
python3 scripts/verify.py
```

Or all at once, with locking, logging, commit and push: `scripts/run_daily.sh`
(lock `/tmp/wow-forever-ah-dashboard.lock`, log `/tmp/wow-forever-ah-dashboard.log`).

### Data source & API etiquette

All market data comes from the [Forever AH](https://forever-ah.com) REST API (`https://forever-ah.com/v1`, `house_key=3`).
Requests are strictly sequential, ≥1.25s apart, 30s timeout, `User-Agent: wow-forever-ah-dashboard/1.0`, with
exponential backoff (2s, 4s, 8s, 16s, 32s; up to 5 retries) on 429/5xx and network timeouts. If an endpoint still
fails, the previous snapshot's section is reused and flagged on the page.

Cooldown margins use daily p10 prices (falling back to min, then median):

- **Mooncloth:** `round(Mooncloth × 0.95) − 2 × Felcloth`
- **Arcanite:** `round(Arcanite Bar × 0.95) − Arcane Crystal − Thorium Bar`
- **Legionite:** `round(Legionite Bar × 0.95) − reagents` from the live "Transmute: Legionite" recipe

### Gemini brief

Backends are tried in order:

1. `GEMINI_API_KEY` set → Gemini REST API (`gemini-2.5-flash`, JSON mode).
2. `agy` CLI → model "Gemini Helium (Medium)".
3. `gemini` CLI.

CLIs run in a throwaway temp directory so they can't touch the repo. If all fail, a previous live brief is kept
(status **Cached**); with no previous brief, a rule-based brief computed from the data is written (status **Fallback**).

## Automation (GitHub Actions)

`.github/workflows/update-ah.yml` runs at 14:00 and 23:00 UTC (8 AM / 5 PM CT in winter) and on demand, then commits
`data/` and `index.html` if they changed.

Setup once the repo is on GitHub:

1. **Settings → Secrets and variables → Actions** → add `GEMINI_API_KEY` (optional but recommended).
2. **Settings → Pages** → Deploy from branch → `main` / root.
3. **Actions** → "Update AH data" → *Run workflow* to test.

## Privacy

The pipeline reads only public auction-house data. It never reads SavedVariables, account folders or character
names, and `verify.py` fails the build if such strings ever appear in published files.

## Credits

Market data: [Forever AH](https://forever-ah.com), built on Blizzard's Battle.net API. Charts: [Chart.js](https://www.chartjs.org).

World of Warcraft and Blizzard Entertainment are trademarks or registered trademarks of Blizzard Entertainment, Inc.
in the U.S. and/or other countries. This is an unofficial fan project, not affiliated with or endorsed by Blizzard.
