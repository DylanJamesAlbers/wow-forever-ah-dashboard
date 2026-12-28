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
python3 scripts/fetch_ah_data.py        # ~1-2 min (time-budgeted)
python3 scripts/analyze_with_gemini.py
python3 scripts/build_dashboard.py
python3 scripts/verify.py
```

Or all at once, with locking, logging, commit and push: `scripts/run_daily.sh`
(lock `/tmp/wow-forever-ah-dashboard.lock`, log `/tmp/wow-forever-ah-dashboard.log`).

### Data source & API etiquette

Market data comes from the Blizzard Battle.net API (100% full-AH snapshot, when `BNET_CLIENT_ID` /
`BNET_CLIENT_SECRET` are set) and the [Forever AH](https://forever-ah.com) REST API (`https://forever-ah.com/v1`, `house_key=3`).

Fetch order (each phase's duration is logged as `[phase] ...` and stored in `market_scan_stats.phase_durations_s`):

1. **Battle.net full-AH scan first** (~2s) — the data backbone. When it succeeds, the Forever AH bulk category pages
   are skipped; `expanded_market` is built from Battle.net aggregates + catalog names + Forever AH rows for the
   screener candidates (`/market?ids=`, which supplies real sold/day).
2. **Preliminary screen** (in-process) — overnight + full-AH screeners pick the items that need 14-day hourly histories.
3. **One Forever AH batch** — strict priority tiers on 3 main workers: (0) tracked items, candidate market rows,
   alchemy/tailoring → (1) the candidates' 14-day hourly histories → (2) 30-day daily history for the core tracked
   items (8 days kept for charts) → (3) the other 5 crafting professions → (4) hourly histories for tracked items.
   As soon as the candidate market rows land, the screen is re-run with fresh sold/day and any new candidates' hourly
   histories are queued at tier 1 inside the same batch. Movers and deals run on a separate slow-lane worker (10s
   timeout, no retry), so a hanging movers call can never hold a main worker; once that lane is done, its worker helps
   with main-lane tasks.
4. **Top-up + rescreen** — hourly histories for final overnight candidates the earlier rounds missed, then the overnight
   screen is re-run with cycle metrics (`overnight_candidates.stats.with_cycle_metrics_count`).

Forever AH etiquette: ≥0.5s between request starts across all threads, 15s timeout (25s for heavy listing calls,
10s for movers/deals), one fast retry (none for movers/deals, two for the run-critical tracked-items call) with
1.5s/3s backoff, `Retry-After` honoured but capped at 10s, and a shared backoff that pauses every worker on
429/5xx/timeouts before a retry. Each tier has a start-by deadline (candidate hourlies 80s, daily/crafting 78s,
tracked hourlies 68s, movers/deals 60s; the post-batch top-up must start by 85s), so lower-priority work can never
push out higher-priority work. Skipped or failed sections reuse the previous snapshot and are flagged on the page. Without Battle.net
credentials (or if Battle.net fails) the Forever AH-only path, including the bulk category pages, is used.

Cooldown margins use daily p10 prices (falling back to min, then median):

- **Mooncloth:** `round(Mooncloth × 0.95) − 2 × Felcloth`
- **Arcanite:** `round(Arcanite Bar × 0.95) − Arcane Crystal − Thorium Bar`
- **Legionite:** `round(Legionite Bar × 0.95) − reagents` from the live "Transmute: Legionite" recipe

### Gemini brief

By default a single merged **screen + adversarial audit** call: the model screens 10-15 candidate plays from a compact
pipe-table digest of the data and audits them in the same response (output schema unchanged). It must only cite numbers
present in the supplied data. Set `GEMINI_TWO_PASS=1` for the legacy Pass 1 → Pass 2 flow.

Backends are tried in order:

1. `GEMINI_API_KEY` set → Gemini REST API (discovered models, `gemini-4-helium` first; known-dead models such as
   `gemini-4-argon` are never attempted), JSON mode.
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

### Run Scan Now (dashboard button)

The header has a **▶ Run Scan Now** button that triggers `update-ah.yml` through the GitHub REST API
(`POST /actions/workflows/update-ah.yml/dispatches`, `ref: main`). It then polls the run (queued → running with the
current step → success/failure), waits for GitHub Pages to publish the new build (it compares `data/build.json` with the
page's `<meta name="fahd-generated-at">`) and offers a reload. If you reload mid-run, tracking resumes.

It needs a fine-grained personal access token, set via the ⚙ **Scan settings** dialog:
[create one](https://github.com/settings/personal-access-tokens/new) → Repository access: only
`DylanJamesAlbers/wow-forever-ah-dashboard` → Permissions: **Actions: Read and write**. The token is stored only in that
browser's `localStorage` (`fahd_gh_pat`) and is only sent to `api.github.com`. Without a token, use the
dialog's *Open GitHub Actions* link and click *Run workflow*.

The header also shows the last scan time (CT), fetch duration, the last Actions run duration, and a freshness pill
(Fresh < 8h, Aging < 16h, Stale after that).

## Privacy

The pipeline reads only public auction-house data. It never reads SavedVariables, account folders or character
names, and `verify.py` fails the build if such strings ever appear in published files.

## Credits

Market data: [Forever AH](https://forever-ah.com), built on Blizzard's Battle.net API. Charts: [Chart.js](https://www.chartjs.org).

World of Warcraft and Blizzard Entertainment are trademarks or registered trademarks of Blizzard Entertainment, Inc.
in the U.S. and/or other countries. This is an unofficial fan project, not affiliated with or endorsed by Blizzard.
