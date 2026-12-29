# WoW: Forever Gold Dashboard · US PvE Alliance (us-111)

A self-contained auction-house pipeline and static GitHub Pages dashboard whose only job is to **make gold**:
concrete buy/sell targets, net profit after the 5% AH cut, batch sizes, posting windows and a capital plan
for growing a ~250g bankroll — for an Alchemy 300 / Tailoring 240 player on US PvE Alliance (us-111).

Pure Python 3 standard library. No `pip install`, no build step.

## What's on the page

1. **Hero spotlight** – the single highest-conviction **pure flip** right now (with its data evidence) + market
   verdict and sentiment. Never a cooldown craft (see [Pure flips only](#pure-flips-only-scriptspure_flippy)).
2. **KPI strip** – pure-flip picks that passed the data gate (plays / flips / overnight, and how many were held back),
   the top flask and scan & scorecard. Cooldown margins are not headline numbers (side note + charts only).
3. **Tonight's plan (proven setups only)** – a pick becomes a card only when its setup class is PROVEN in the honest
   backtest (see [Proven-setup gate](#proven-setup-gate-scriptsflip_setupspy)); otherwise the plan says **"No confident
   flips tonight — here's why"** with the reasons and the best near misses as a watchlist (not buy advice). Each card: buy target, sell target, expected net profit, batch
   size, posting window and a **Data** line (observations · days · sold/day · the median the target is backed by).
4. **Capital deployment plan** – how to split ~250g, the reserve to keep, risk per bucket, and the 500g / 1,000g+ scale-up rule, next to the watchouts.
5. **7-day charts** – cooldown net margins vs. item prices; herbs & flasks indexed to day 1 (or raw price).
6. **Craft profits** – every complete Alchemy + Tailoring recipe; filter, search, sort.
7. **Pattern calls & flip radar** – falling knives vs. rebounds, flip candidates, live filtered deals.
8. **Market movers** – 24h / 7d risers and fallers among liquid items.
9. **Factual Evidence** – every Overnight pick, Full-AH opportunity row, Crafting row (all Alchemy/Tailoring rows +
   top cross-market recipes) and the new **Tracked Watchlist** carries a compact, tappable evidence line: now vs median,
   trend slope, intraday CT spread (with n), liquidity, buy target → sell target → net profit after the 5% cut,
   confidence badge and the strategy's scorecard win rate (see [Quant engine](#quant-engine--factual-evidence)).
10. **Scorecard by strategy** – hit rate and realized ROI for Flips / Overnight / Cooldowns / Crafting / Other.
11. **Highlights** (top of the page) – best profitable **Alchemy 300 / Tailoring 240** crafts (Forever AH net profit
    after the 5% cut, outputs selling ≥1/day, with quant evidence) and a **Shadow Priest raid-night consumable cycle**
    table (caster flasks/elixirs/potions/runes/oils/food that exist in the data: late night 10 PM–2 AM vs prime
    5–10 PM CT minimum buyouts with n; a buy/sell window only when both windows meet the quant engine's sample
    minimums, and a night→prime flip only when the spread beats the 5.26% cut breakeven).
12. **Budget pills** – ≤50g / ≤100g / ≤250g (default, the current bankroll) / ≤500g / All, remembered in
    localStorage (`fahd_budget_g`). A row is hidden when its required buy cost is over budget: **per unit** for the
    Opportunity Radar (price), Full-AH Scanner (min buyout), Flip Candidates (buy-below) and raid consumables (now);
    **per suggested quantity / lot** for Overnight picks (qty × buy max = max spend), crafts (mat cost of one craft)
    and Live Deals (whole-lot buyout). Rows without a known cost are never hidden; each table says how many were hidden.
13. **Item drawer** – click/tap a row or card (or its ⤢ button; Esc/✕ closes) for an inline-SVG chart of the observed
    history (Battle.net daily median + min, per-run scan mins, Forever AH daily p10 for tracked items, Bollinger
    band and buy/sell target lines, hover crosshair, data table) and the full math from `latest.json["quant"]`.
    Once `data/fah_history.json.gz` exists, the chart shows the **full Forever AH history since launch** (daily lowest
    and median, Battle.net daily and per-scan points overlaid, 7d / 14d / 30d / All toggle) and the long-run trend
    stats (see [Full Forever AH history](#full-forever-ah-history-datafah_historyjsongz)).
    Every column header is sortable (click / Enter / Space toggles ▼/▲, numeric-aware, missing values last, `aria-sort`).
14. **Backtest / signal reliability** – hit rates and median net ROI (after the 5% cut) with sample counts, from
    `data/backtest.json` (see [Backtest](#backtest-scriptsbacktestpy)).
15. **Trap Shield** – "✓ Trap-checked" / ⚠ warning badges on overnight picks, live deals, crafts, plays, flip
    candidates and in the item drawer (wall depth, sold/day, net after the 5% cut and expected deposit loss), plus a
    collapsible **Traps Filtered Out (N)** audit list: every hard-blocked item, its section, paper profit and why
    (see [Trap Shield](#trap-shield-scriptstrap_filterspy)).

**Frontend speed (Wave 4).** Search/filter inputs are debounced (150 ms); JS tables, movers and the Chart.js charts
render only when their section comes within 600px of the viewport (IntersectionObserver; the rest render one per idle
slot shortly after load, or immediately without IntersectionObserver); Chart.js is loaded on demand instead of
blocking first paint; offscreen server-rendered sections use `content-visibility:auto`; watchlist/overnight evidence
grids are filled from the quant payload on first expand. The inline JSON payload is packed losslessly (column tables,
column maps, dictionary-encoded repeated strings, see `build_dashboard.pack`/`unpack`) and unused fields are dropped;
drawer price series live in `data/drawer_history.json`, fetched on the first drawer open.

### Personal tools (Wave 6) — browser-only

Everything here lives in this browser's `localStorage` under versioned keys (`fahd_my_watchlist_v1`, `fahd_flips_v1`);
nothing is sent anywhere. If storage is blocked the tools work for the session and say so; if storage is full the
saved data still loads and failed saves are reported; unreadable or other-version data is copied to
`<key>_unreadable_backup` and the tool starts empty. All stored text is HTML-escaped. Analysis only: nothing buys,
posts or bids — you do that by hand in game.

- **My Watchlist** (not the server-side *Tracked Watchlist*): ☆ on any item row/card or in the drawer. Shows now
  (min buyout, else p10), the 14d/7d median with n, buy → sell targets and net/unit after the 5% cut from the quant
  payload, plus an optional max buy per item (net at your max = sell × 0.95 − max). Items missing from this snapshot
  stay listed as *Not in this scan*.
- **Auctionator export** copies a shopping-list import string (clipboard API, else a selected textarea). Format checked
  against Auctionator's `Source/Shopping/ImportExport.lua` (`List name^search^search`, one list per line) and
  `Source/Search/Advanced.lua` (search fields split on `;`, max price = 10th field, in gold, `"Name"` = exact match).
  Names containing `^`, `;` or `"` are exported as a non-exact search for their longest safe part, and listed.
  Importing replaces the items of an Auctionator list with the same name ("Forever AH Dashboard").
- **Flip P&L tracker (250g → 900g)**: your own manual records (item, qty, buy each, optional sell each, date,
  open/sold); edit, two-step delete, editable start/goal. Whole-copper math: net = qty × sell − round-half-up(5%),
  realized profit, ROI on sold cost, bankroll = start + realized, cash = bankroll − open cost, progress
  (bankroll − start) / (goal − start), win rate with n. JSON backup export/import (every entry validated; a bad file
  changes nothing; one-step undo). "✎ Log this flip" in the drawer prefills the item and its buy target.
- **Drawer**: the Wave 4 SVG price chart now steps with ←/→/Home/End (announced to screen readers), draws your
  max buy, and redraws on resize (phone rotation, foldable open/close). Below it, an **intraday CT heatmap**: rows =
  CT hour, columns = weekday + all days, cell = % vs the 14-day median (blue cheaper, red pricier, hatched = no data),
  exact average and n per cell on hover/focus, arrow-key grid navigation, window/points/fetch time labelled.

**Heatmap data (`data/hourly_heatmap.json`).** Raw hourly points were not persisted, so the fetch step now aggregates
the 14-day hourly histories it already fetches (no extra requests) into 7 × 24 CT cells + 24 hour totals: mean of the
same price series as the cycle metrics (p10, else min, else median) and the sample count. An entry is rewritten when
its item's hourly history is refetched and otherwise kept only while it belongs to the same fetch as the (Wave 5
cached) hourly cycle metric, so it never outlives that metric. The page loads the file on the first drawer open.
Items without one fall back to our own per-run scans bucketed the same way (labelled, mostly empty: we scan a few
times a day), else an honest "no data" message. `verify.py` checks cell/hour counts against the points used,
prices only where samples exist, and that every entry matches its cycle metric's fetch time.

## Pipeline

| Step | Script | Output |
|---|---|---|
| Fetch | `scripts/fetch_ah_data.py` | `data/latest.json`, `data/item_ids_cache.json`, `data/hourly_heatmap.json` |
| Quant | `scripts/quant_engine.py` (called by fetch; `--write` recomputes offline) | `latest.json["quant"]` |
| Analyze | `scripts/analyze_with_gemini.py` | `data/gemini_analysis.json` |
| Trap Shield | `scripts/trap_filters.py` (called by fetch; standalone = offline report) | `latest.json["trap_shield"]` |
| History | `scripts/fah_history.py` (top-ups called by fetch; `scripts/backfill_fah_history.py` = one-off backfill) | `data/fah_history.json.gz` |
| Trends | `scripts/fah_trends.py` (called by fetch, analyze and build) | `data/fah_trends.json` (build) |
| Honest backtest | `scripts/flip_backtest.py` (`--daily`, started in the background by the analyze step) | `data/flip_backtest.json`, `data/setup_track_record.json` |
| Build | `scripts/build_dashboard.py` | `index.html`, `data/build.json`, `data/drawer_history.json`, `data/fah_trends.json` |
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
3. **One Forever AH batch** — strict priority tiers on 4 main workers (Wave 5; at most 5 requests in flight, capped at 3
   for the rest of the run after any 429). Requests that need nothing from Battle.net (tracked market, alchemy/tailoring,
   deals) start during the Battle.net scan; tier deadlines still count from the end of the scan. Tiers: (0) tracked items, candidate market rows,
   alchemy/tailoring → (1) the candidates' 14-day hourly histories → (2) 30-day daily history for the core tracked
   items **that are due** (see below; 8 days kept for charts) → (3) the other 5 crafting professions → (4) hourly
   histories for tracked items.
   As soon as the candidate market rows land, the screen is re-run with fresh sold/day and any new candidates' hourly
   histories are queued at tier 1 inside the same batch. Movers and deals run on a separate slow-lane worker (10s
   timeout, no retry), so a hanging movers call can never hold a main worker; once that lane is done, its worker helps
   with main-lane tasks.

   **Stale-section fix (Wave 4).** At the measured ~7s/request only ~45 of the old ~60 requests fit the ~80s batch, so the
   budget guard skipped the lowest tiers (other crafting professions, flask daily histories, tracked hourlies, movers).
   Two request sinks are now reused instead of refetched, which frees ~18 requests without changing workers or limits:
   - *Daily histories* are cached in `data/fah_daily_cache.json`. Completed UTC days never change, so an item is
     refetched only once per UTC day (oldest first, at most 6 per run; uncached items always), and **today's point is
     this run's live Forever AH market row** (same min/p10/median/quantity/listings fields). If neither exists, the
     Battle.net daily rollups are used (`history.<key>.source = "bnet_daily_rollup"`); only then is a section stale.
   - *Movers* are derived from the same run's 100% Battle.net scan: current listing median vs the per-run snapshot
     ~24h ago (16–32h) or the previous UTC day's close, and vs the daily close 7 ± 1.5 days back, with the Forever AH
     endpoint's filters (≥5 sold/day from Forever AH rows, previous median ≥5s). The Forever AH movers endpoint is only
     called for a window without a Battle.net baseline (first days of history / no Battle.net).
   Section provenance is in `market_scan_stats.section_sources`; anything that still falls back is listed in
   `stale_sections` and on the page. `scripts/test_stale_sections.py` simulates the batch at 5/6/7s per request.
4. **Top-up + rescreen** — hourly histories for final overnight candidates the earlier rounds missed, then the overnight
   screen is re-run with cycle metrics (`overnight_candidates.stats.with_cycle_metrics_count` counts the whole pool;
   `with_cycle_metrics_returned` / `with_hourly_cycle_returned` / `with_cached_hourly_returned` count the returned list).

   **Hourly coverage (Wave 5).** Up to 6 of the 16 screen slots go to the Shadow Priest raid consumables observed on the
   AH, so their cards get Forever AH 14-day hourly CT windows. Each hourly cycle metric carries `fetched_at`; the next
   runs reuse it from the previous `latest.json` for up to 24h (`source = "forever_ah_hourly_cached"`, `cache_age_h`,
   shown on the page) and only refetch it after 14h, giving the slots to uncovered items. A failed refetch falls back
   to the marked cached metric. Per-request Forever AH latency (p50/p90/max) is logged and stored in
   `market_scan_stats.forever_ah_latency_s`.

Forever AH etiquette: ≥0.5s between request starts across all threads, 15s timeout (25s for heavy listing calls,
10s for movers/deals), one fast retry (none for movers/deals, two for the run-critical tracked-items call) with
1.5s/3s backoff, `Retry-After` honoured but capped at 10s, and a shared backoff that pauses every worker on
429/5xx/timeouts before a retry. Each tier has a start-by deadline (candidate hourlies 80s, daily/crafting/tracked
hourlies 78s, movers/deals 60s; the post-batch top-up must start by 85s; strict tier order means the worst-case batch
end is unchanged), so lower-priority work can never
push out higher-priority work. Skipped or failed sections reuse the previous snapshot and are flagged on the page. Without Battle.net
credentials (or if Battle.net fails) the Forever AH-only path, including the bulk category pages, is used.

Cooldown margins use daily p10 prices (falling back to min, then median):

- **Mooncloth:** `round(Mooncloth × 0.95) − 2 × Felcloth`
- **Arcanite:** `round(Arcanite Bar × 0.95) − Arcane Crystal − Thorium Bar`
- **Legionite:** `round(Legionite Bar × 0.95) − reagents` from the live "Transmute: Legionite" recipe

### History store (`data/full_ah_history.json.gz`, version 4)

One gzipped JSON file with two layers:

| Key | Content |
|---|---|
| `dates`, `items` | **Daily rollups**, unchanged v3 layout: `items[id] = [[date_idx, min, median, qty, auctions], ...]`, one row per item per UTC day (the day's latest run), 30 days, every listed item. All existing readers (14d/30d baselines, screeners) read only this layer, so their results are identical. |
| `runs` | **Per-run snapshots**, 14 days / max 48 runs: `{"ts": UTC ISO, "ct_date", "ct_hour", "ct_wd" (0=Mon), "n", "cols"}`. `cols` is columnar (`run_columns`): delta-encoded item ids, min buyout, median−min, qty, qty−auctions. |
| `run_policy`, `run_columns`, `version`, `updated_at_utc` | Retention / universe settings and encoding. |

Per-run snapshots store the liquid universe (≥10 auctions, ≥30 units, min buyout ≥1s, ~2,600 items) plus focus ids
(tracked items and everything the previous run surfaced: quant items, overnight candidates, full-AH signals).
v3 files are read as-is and upgraded on the next fetch; the newest v3 daily rows were written by the run at
`updated_at_utc`, so they seed the first per-run snapshot (older v3 rows have no known run time and stay daily only).
Size on current data: 360 KB (v3, 7 days) → 377 KB right after migration; steady state ≈ 1.5 MB daily (30 d) +
≈ 0.7 MB runs (48 × ~14 KB) ≈ 2.2 MB, under `verify.py`'s 3 MB cap.

### Quant engine & Factual Evidence

`scripts/quant_engine.py` is deterministic and uses observed data only (history above, the live Battle.net aggregate,
Forever AH 14-day hourly cycle metrics and sold/day, `data/scorecard.json`). If a metric lacks its minimum sample
count it is `null` and the dashboard shows **"insufficient data (n=…)"** — nothing is estimated or filled in.
Results are stored compactly in `latest.json["quant"]["items"][id]` for overnight candidates, full-AH
snipes/resets/flips, crafting outputs, tracked items, cooldown items and the observed Shadow Priest raid consumables
(`RAID_CONSUMABLES`, strategy "Other") — ~300 items, not the whole AH.

| Metric | Definition (minimum samples) |
|---|---|
| price series | one value per UTC day: median of that day's per-run listing medians, else the daily rollup median |
| `med7` / `med14`, `sma7` / `sma14` | median / mean of the daily values in 7 / 14 days (≥4 / ≥7 days) |
| `ema7` / `ema14` | EMA, α = 2/(span+1), over the last 30 days (≥4 / ≥7 values) |
| `trend` | OLS of ln(price) on day: slope % per day = (e^b − 1)·100, R² fit quality (≥5 days spanning ≥4) |
| `vol` | sample stdev of daily log returns, % (≥5 values) |
| `bb`, `z` | SMA ± 2σ (population σ) over 14 d (else 7 d, ≥5 values); z = (now min buyout − median) / σ |
| `liq` | 35·min(1, log10(1+auctions)/2) + 25·min(1, log10(1+qty)/3) + 40·min(1, log10(1+sold/day)/log10(501)), × wall factor (share of supply within 5% of min above 50% scales down to ×0.5 at 100%) |
| `intraday` | mean price late night 10 PM–2 AM vs prime time 5–10 PM vs morning 8 AM–12 PM CT, with n per window, from our per-run snapshots (≥3 runs/window) and/or Forever AH hourly (≥6 samples/window). When both qualify they are blended (`src = "fah_hourly+runs"`), each source weighted by its smaller window count in both windows, per-source numbers kept in `blend` (pre-Wave-3 cycle data only has "day 10 AM–9 PM", labelled as such) |
| `reset` | Tue 9:00 AM CT: mean price 24 h after vs 24 h before each reset, median across resets, with resets and n pre/post (runs ≥2 per side, hourly ≥6) |
| `targets` | sell = min(med7, med14, current listing median); buy cap = ⌊sell × 0.95 / 1.10⌋ (≥10% net ROI after the 5% cut); buy = min(now, cap); buy and sell are stored as integers and net/unit = round(sell × 0.95) − buy, ROI = net / buy, computed from those displayed integers |

**Confidence (0–100)** = Σ weight × sub-score, each sub-score clamped to [0, 1]:

| Component | Weight | Sub-score |
|---|---|---|
| sample size | 15 | observations in 14 d (run snapshots + daily-only days) / 28 |
| history depth | 10 | history span in days / 14 |
| liquidity | 20 | liquidity score / 100 |
| volatility | 15 | 1 − daily return vol % / 30 (unknown = 0) |
| signal agreement | 25 | agreeing / available signals (buy side: below median ≥5%, slope ≥ −1%/d, now ≤ buy cap, late night ≤ prime, reset ≥ 0; sell side: now ≥ 97% of median, slope ≥ 0, z ≥ −1, reset ≥ 0) |
| strategy track record | 15 | Wilson 95% lower bound of the strategy's scorecard hit rate (no graded calls = 0) |

Bands: ≥70 high, ≥45 medium, else low. The weights are fixed heuristics; the track-record term is the empirical
anchor that moves with realized scorecard outcomes. Each item's primary strategy (for the track-record term) is
Overnight > Flips > Cooldowns > Crafting by context.

`python3 scripts/quant_engine.py [--write]` recomputes the block offline from the data files; the dashboard build and
the Gemini step compute it in memory when a snapshot predates Wave 3.

### Trap Shield (`scripts/trap_filters.py`)

A deterministic anti-trap engine (stdlib only, no network, ~100 ms over a full snapshot). `bnet_ah.aggregate_auctions`
keeps a compact order book per item (the 40 lowest price levels, equal prices merged, plus distinct-level count and
the cheapest level's quantity/listings) from the Battle.net full-AH scan; helpers answer `units_below(price)`,
`gold_to_clear_below(price)`, `effective_buy_cost(qty)` (walk the book cheapest-first) and a depth-weighted lower-book
price. When no ladder is available (offline/older snapshots) a ladder is estimated from the observed quantiles and the
result says so. Every check returns `block` (hard: removed) / `warn` (soft: −8 confidence each, max −24) / `ok`, flags
`{code, severity, detail}`, the realistic sell target and the deposit-adjusted net profit:

| Code | Hard block | Soft warn |
|---|---|---|
| `supply_wall` | units below the realistic target > 3 days of sales, or > 1 day while clearing them costs > 40% of the bankroll | > 1 day of sales |
| `inflated_anchor` | target ≥ 2× the realistic clearing price (Forever AH market value; else book p25 × 1.08; never above the live median), median ≥ 2.5× it while the target leaned on it, or realistic ≤ buy | otherwise the target is **capped** at the realistic price and profit recomputed |
| `single_listing_bait` / `thin_market` | penny listings (≤ 50c, ≥ 300% paper ROI), ≥ 80% discount from < 3 units near min, ≤ 2 live auctions | one tiny listing at the min, ≤ 4 auctions |
| `illiquid` | < 5 sold/day; BoE gear/recipes < 30/day (crafted gear < 10/day) | < 20/day, BoE gear < 100/day, batch > 50% of a day |
| `deposit_bleed` / `no_margin` | net after the 5% cut and expected deposit loss ≤ 0 (deposit = vendor sell × 2.5%/listing hour, lost on each expiry of a queue model: (wall + qty) / sold-per-day vs duration) | deposits > 25% of the net |
| `falling_knife` | worst 7d change (cycle metric or Forever AH) ≤ −40% without a +10% 24h rebound; 24h ≤ −40% on a 7d ≤ −25% slide | 7d ≤ −20%, 24h ≤ −30% |
| `structural_downtrend` | full Forever AH history: ≥ 21 days, 30d ≤ −25%, since launch ≤ −35% and a negative 30-day slope (not a dip) | ≥ 14 days and 30d ≤ −15% with all-time ≤ −20%, or a 30-day slope ≤ −1%/day (R² ≥ 0.5) |
| `stale_deal` | deal unit buyout > 3% under the live Battle.net min, or no live listing | |
| `crafting_mirage` | order-book cost of the needed reagent quantities vs the realistic output price (undercut the live min) ≤ 0 profit, mats > 40% of the bankroll, reagent supply short, skill above yours (when exposed), output unlisted and < 10/day | thin reagent books (> 15% over listed), unverified output price |
| `cycle_noise` / `volatility` | | 24h ≥ +100% / 7d ≥ +150% spikes, overnight windows with < 6 samples, cycle data > 24h old; volatility ≥ 60% |

Integrations: the overnight screener trap-checks each candidate (blocked → `rejected` + `trap_blocked`, kept ones use
the realistic target and deposit-adjusted net); the fetch step removes stale/phantom/thin/illiquid deals
(`deals_removed`), checks the top 40 Alchemy/Tailoring recipes (crafting highlights rank by effective net and show
fewer than 3 rather than a mirage), attaches verdicts and the confidence penalty to `quant` records, persists compact
books for re-checks and writes the audit block `latest.json["trap_shield"]` (`version`, `generated_at_ct`,
`counts_by_flag`, `blocked[]` with section / flags / reason / paper profit, `warned[]`, `checked_count`,
`blocked_count`). Gemini gets a TRAP SHIELD block (hard-blocked items + warnings) and a trap column in the overnight
digest; its output is post-filtered so a blocked item can never stay in `top_actions`, `flip_candidates` or
`overnight_buy_before_bed` (moved to the rejected traps, listed in `trap_filtered`), and the build applies the same
filter to the stored brief. `verify.py` fails if a hard-blocked item leaks into candidates, deals or the brief.
Snapshots without the block get it computed in memory by the analyze/build steps (never written back). Offline report:
`python3 scripts/trap_filters.py`.

**v2 (`TRAP_VERSION = 2`).**
- **Realistic anchors.** BoE gear without a market value is anchored to the cheap cluster of a random-suffix book
  (the top price below the largest ≥ 30% gap of the ladder), not to a p25 / median sitting among the better
  suffixes. After a ≤ −30% 24h crash, the market value is capped at the cheapest-25% book VWAP × 1.08. BoE gear
  with an unknown sell rate is not an overnight pick.
- **`thin_margin`.** A pick whose realistic net misses the screener floor (1s/u, 8% ROI, 0.50g total) is a
  `thin_margin` block, no longer mislabeled `inflated_anchor`. A deep, liquid commodity (≥ 20 auctions, ≥ 200 units,
  ≥ 100 sold/day, or unknown with ≥ 50 auctions / 500 units; no wall, knife, bait or bleed) still netting ≥ 4% ROI and
  0.50g stays as a soft-warned pick at the capped target.
- **Upgrading v1 snapshots.** v1 snapshots are upgraded in memory: stored picks are re-run from their paper targets,
  with the fetch-time realistic target kept as an upper bound. v1 thin-margin blocks are relabeled (the funnel counts
  move with them) and deep commodities are re-admitted.
- **Capped flip targets.** Quant flip targets are capped at the realistic price (`paper_sell` / `paper_buy` kept).
  Gemini flip and overnight targets are capped the same way, with margins recomputed; picks under 4% ROI after the
  cap are dropped as `thin_margin`.
- **Position sizing (`position_size`).** qty = min(book depth at the buy price, 22% of the bankroll, 25% of a day's
  sales for overnight picks or one day's sales for deals/flips, the screener's quantity). Live deals are whole lots
  or nothing. The page re-sizes these for the active budget pill; `sizeFor` mirrors the Python with the same
  whole-copper arithmetic.
- **Concentration.** A soft warning appears when 3+ funded overnight or Gemini picks, or 2+ holding over 40% of the
  spend, share one category (or BoE gear), or when the suggested crafts depend on one reagent.
- **Traps Filtered Out.** The list holds every stored block. Reason chips (`data-tf`) filter the rows by their
  `data-flags`; **All** shows the top 25 by paper profit. Clicking a row with an item id opens its drawer like any
  other table row (chips only filter, the summary only toggles, selecting text never opens it).
- **Allocation after sizing.** Sizing can shrink a pick's quantity and max spend, so the overnight allocation
  (`stats.overnight_allocation_g`, 60% of the bankroll, never above it) is re-fitted in list order afterwards
  (`allocate_overnight`, also for the Gemini overnight picks): gold freed by a shrunk pick lets the next qualifying
  picks in, and the funded total never exceeds the allocation.

**Honest grading (phase 2, `grading: "honest_v1"`).** The scorecard grades every call with the flip backtest's FAIR
grade (`honest_grade.grade_both`, 1 unit per call) once its hold window is covered by complete data days in
`data/fah_history.json.gz` + the Battle.net history: **hit** = buyable at the max buy on the creation day (snapshot low)
and net > 0 after the 5% cut and deposits, selling only while the relist was the cheapest listing on 2+ scans/days;
**miss** = filled, net ≤ 0; **expired** = never fillable at the buy (no trade) or no market data; **open** = window not
complete. A call with entry ≥ target can never be a hit (cooldown crafts included). The STRICT grade and the legacy touch
flag are stored alongside (`call.honest`). The old touch-based results are kept, labelled, under `call.legacy_touch`
(`summary.legacy_touch`, the backtest's `scorecard_replay.legacy_touch`); nothing reads them for win rates. The
observed-price fields (`max_observed_copper`, `max_realistic_after_buy_copper`, …) are still tracked for transparency
only. On 2026-12-29: 2 hits / 20 misses (9%) vs the legacy touch grade's 71 / 23 (76%).

### Pure flips only (`scripts/pure_flip.py`)

Owner rule: the headline picks are pure buy-low / sell-high flips with good profit backed by observed data. Two
deterministic layers run in the fetch, analyze and build steps (idempotent; Gemini output is untrusted, so they
apply to live, cached and rule-based briefs alike):

- **Cooldown crafts are not flips.** Mooncloth (95h), every Transmute (Arcanite / Legionite share 47h, element and
  metal transmutes) and other periodic cooldown crafts never appear as the hero, the Highlights craft picks, Gemini
  top actions / flip candidates / overnight picks, the deterministic overnight picks or a capital-plan priority.
  Top actions must be flips (category flip / timing); craft, shuffle and farm plays are removed as "not a flip".
  Buying a cooldown *output* (e.g. Arcanite Bar) cheap and relisting it higher is a normal flip and stays. The
  cooldown margins and the scorecard history are untouched; they show up once, in a compact **⏱ Cooldown crafts**
  side note under the Highlights craft card (plus the charts, the Craft profits table and the scorecard). Verdict,
  capital-plan tiers, pattern-call actions and watchouts lose the clauses that push cooldowns (the observed signal
  stays; a call left with nothing else is dropped); playbook targets lose cooldown pieces ("Mooncloth reagents")
  and, in buy phases, cooldown reagents that are not a surviving pick (Felcloth, Arcane Crystal, Thorium Bar);
  capital-plan buckets only name picks that survived the gate (removed names are dropped, an emptied bucket names
  the surviving picks of its kind or holds the gold in reserve). The hero is rewritten to the #1 surviving pick
  when it names a cooldown or a removed play; craft concentration warnings skip cooldown crafts.
- **Data gate.** Thresholds fit the history actually stored (~7 daily rollups, ~14 per-run scans per item):
  ≥ 5 observed days **and** ≥ 8 observations in 14 days; a known sold/day ≥ 20; a verifiable buy and sell price;
  a sell target ≤ the observed 7-day median (else 14-day; ≥ 4 / 7 daily values) + 0.5% display rounding; net after
  the 5% cut (minus the expected deposit loss when Trap Shield knows it) ≥ 10% of the buy and ≥ 1.00g for the
  bankroll-safe quantity. A pick that misses is dropped (fewer picks rather than weak ones) and counted by reason:
  `overnight_candidates.data_gated` / `stats.data_gate` for the screener, `pure_flip.removed` in the brief; the
  page says how many were held back and why. Survivors carry `ev` (n, days, sold/day, median, window), rendered as
  `✓ n20 · 7d · 3,052 sold/d · ≤ 7d med 0.54g (n7)`.
- If no Gemini top action survives, deterministic data-gated flips fill in (fitted overnight picks, then
  trap-checked quant flips you can buy now); with none, one "hold gold" action (not scored) remains.
- The Gemini prompt carries the same rules (PURE FLIPS ONLY block, top-action category flip/timing, cooldown
  margins only as a side note, no cooldown rows in the quant digest), and `verify.py` fails a built page whose hero,
  plays, KPI strip, pattern actions, playbook targets, capital plan or watchouts name or push a cooldown craft.

### Full Forever AH history (`data/fah_history.json.gz`)

Forever AH keeps a daily history per item back to WoW: Forever's launch (data starts 2026-11-13). One request
(`/houses/3/items/{id}/history?resolution=day&from=<365 days ago>&to=<now>`) returns all of it, but takes ~8-9 s.

**Format** (gzip JSON, columnar, copper ints, `null` = no point that day; written atomically and deterministically:
gzip mtime 0 + sorted keys, so an unchanged history is byte-identical):

```json
{"v": 1, "start": "2026-11-13", "updated": "<iso>",
 "items": {"12359": {"d0": 0, "lo": [2200, ...], "med": [2361, ...], "p10": [2326, ...], "q": [6811, ...], "n": [138, ...],
                     "at": "2026-12-29T00:15:52Z", "full": 1}}}
```

`d0` = day offset of the first slot from `start`; `lo` / `med` / `p10` = daily min / median / p10 unit price, `q` =
quantity, `n` = listings; `at` = last history request (rotation key); `full` = a 365-day fetch completed. ~280 KB for
500 items × 47 days; it grows ~6 KB per day.

**Backfill (run once by hand, then commit the file):**

```bash
python3 scripts/backfill_fah_history.py               # sequential: ~500 items × ~9 s ≈ 75 min
python3 scripts/backfill_fah_history.py --workers 2   # modestly parallel (max 3)
python3 scripts/backfill_fah_history.py --limit 50    # in chunks; re-running resumes (backfilled items are skipped)
python3 scripts/backfill_fah_history.py --dry-run     # list the items, no requests
python3 scripts/backfill_fah_history.py --limit 0     # only create an empty file: the workflow backfills ~6 items/run
git add data/fah_history.json.gz
```

The universe is every item the dashboard tracks: the drawer's items (`data/drawer_history.json`), the quant records,
and, first, the priority items (tracked watchlist, overnight candidates, Gemini picks, Trap Shield audit). The script
uses the fetch step's request gate (≥ 0.5 s between request starts, one retry with backoff, `Retry-After`, shared
pause on 429/5xx) and checkpoints the file every 10 items (Ctrl-C keeps what was fetched).

**Incremental top-up (every workflow run, only once the file exists).** `fetch_ah_data.py` plans at most
`TOPUP_MAX_REQUESTS = 4` history requests (6 before phase 2; the backfill is complete): never-backfilled priority items (full range), priority items not fetched
since 00:00 UTC (oldest `at` first, from the day before the last fetch, ≥ 3 days), then the same for the other items;
an item fetched today is not due, so ~4 × 3 runs/day rotate through the universe. The first request runs on the idle
4th main worker during the Battle.net scan (like the early Forever AH batch tasks); the rest join the batch as the
lowest main-lane tier with a 62 s start-by deadline and no retry, so they never delay higher tiers and the batch's
worst-case end (80 s deadline + one request) is unchanged: ≤ 4 × ~9 s of worker time spread over 4 workers, typically
≤ 15 s of extra wall time. Free merges every run: today's point from this run's Forever AH market rows (tracked items
and screener candidates: same min/p10/median/quantity/listings fields) and the completed days in
`data/fah_daily_cache.json`. Merge rules: a history response replaces the stored points of the dates it covers; a
market row only replaces today's (UTC) point; cache points replace stored days only when the cache was fetched after
the item's last history request; stored days are never dropped. New items (e.g. a new drawer item that only has a
live point) are queued for backfill first; items that leave the universe keep their history but are no longer topped
up. Any Forever AH failure leaves the file as it was; the run continues. Stats: `market_scan_stats.fah_history`.

Without the file nothing changes: no top-ups, the drawer keeps its 8-day chart, Ask AI says the long history is
pending, and the analyze/build steps skip the long-run pass.

**Trend stats (`scripts/fah_trends.py`, pure Python, medians / robust spreads, zero/None guarded).** Daily price =
p10, else min, else median. Written by the build to `data/fah_trends.json` (lazy, never inline):

| Stat | Definition |
|---|---|
| `days`, `span`, `thin` | days with a price, calendar span; **thin = fewer than 14 days** (labelled everywhere) |
| `c7` / `c14` / `c30` / `call` | % change: median of the last 3 daily prices vs the median within ±1 day of k days back (span ≥ k); `call` vs the first 3 days |
| `s30`, `r2` | log-linear OLS slope of the last 30 days (% per day, ≥ 7 points) and its R² |
| `min` / `med` / `max`, `pctl`, `pos`, `vs_*` | since-launch range of daily prices; percentile of now (share of days ≤ now, mid-rank); position in the range; now vs min/median/max % |
| `vol`, `band` | robust volatility 1.4826 × MAD of daily log returns (%); 30-day median ± 1.4826 × MAD band |
| `wd` | weekday (UTC) pattern only when supported: ≥ 21 days, ≥ 3 prices per weekday, price vs its centred 7-day median, cheapest–dearest spread ≥ 4% and the cheapest day below its local median in ≥ 60% of its weeks (else `wd_note`) |
| `q7` / `n7` | supply trend: median quantity / listings of the last 7 days vs the 21 days before |
| `crash` | worst episode ≤ −35% below the max of the 7 days before it: first day, worst %, recovered (≥ 90% of that peak) |
| `shift` | regime shift: the split (≥ 7 days per side) with the largest gap in mean log price, when the medians differ ≥ 25% and the sides' IQRs do not overlap: date, %, medians (`pctl_regime` = percentile within the new regime) |
| `flag` | `structural_downtrend`: ≥ 21 days, 30d ≤ −25%, all-time ≤ −35%, 30-day slope < 0 · `downtrend`: ≥ 14 days and (30d ≤ −15% and all-time ≤ −20%, or slope ≤ −1%/day with R² ≥ 0.5) |
| `cheap` | not thin, no flag and percentile ≤ 35 (post-shift percentile when a regime shift happened) |

**Where the stats act** (`fah_trends.apply`, idempotent, in the fetch, analyze and build steps):
- **Trap Shield** (`trap_filters.apply_long_trends`): `structural_downtrend` hard-blocks overnight candidates (moved to the
  rejected traps), live deals and Flips/Overnight quant records; every block lands in `trap_shield.blocked` (reason chip
  "structural downtrend", Gemini blocklist, brief post-filter, drawer). A `downtrend` adds a soft warning (−8 confidence).
  Every existing Trap Shield and pure-flip rule is unchanged.
- **Quant ranking**: buy-side records get two more agreement signals, `range` (cheap vs its range) and `longrun` (no
  downtrend flag), so confidence rises for items cheap against their since-launch range and falls for falling ones;
  overnight candidates are re-sorted by screener score × 1.15 (cheap) / × 0.85 (downtrend warning), then the
  allocation is re-fitted.
- **Gemini prompt**: a `LONG-RUN FOREVER AH HISTORY` pipe table (16 rows: overnight candidates, quant flips, tracked items)
  replaces the 7-day p10 series inside the existing 21 KB summary cap; its header and audit-checklist item 3 tell the
  model to judge "cheap" against the since-launch range and never promote a structural downtrend as a dip.
- **Ask AI** (`ask_ai.js`): opening the panel lazy-loads the history; each named item carries its trend stats and a
  downsampled history (daily for the last 14 days, 3-day medians before), the base snapshot carries compact stats of the
  headline and overnight picks, and the system prompt asks for since-launch judgement, no dip-buying of downtrends,
  weekday timing only when listed, and an explicit note when the history is short. Over the 60K cap the daily history
  is thinned to weekly medians, then dropped; trend stats stay.

**Drawer chart (`hist_chart.js`, lazy).** Loaded with the history and trend files on the first drawer or Ask AI open
(content-hashed URLs in the payload's `lt`). GitHub Pages serves the `.gz` as-is, so the browser inflates it with
`DecompressionStream` (plain JSON is accepted too); without it the 8-day chart stays. Forever AH daily median (solid)
and lowest (dashed) share the Forever AH hue; Battle.net daily median / min and per-scan mins are dots in their usual
hues; buy/sell targets and your max buy as reference lines; crosshair tooltip with qty/listings; keyboard stepping;
range radiogroup (←/→); trend-stat panel; data table. `verify.py` checks the file structure, the hashed references,
that `data/fah_trends.json` matches the history, and that the page references none of it while the file is absent.

**Page budget.** The new inline code is ~200 B gzip. To keep headroom after the backfill, `build_payload` no longer
ships the six confidence terms (`conf_parts`) for rows the page re-derives exactly (same formula, JS rounding mirrored;
the per-strategy track-record term ships once as `trp`; all-or-nothing like the other derived fields): −1.2 KB gzip.
index.html is ~118.7 KB gzip today and ~118.9 KB with a simulated 500-item backfill (budget < 120 KB).

### Scorecard strategy breakdown

`scorecard.compute_strategy_breakdown` groups existing records without re-grading them: flip → **Flips**,
timing (dip/reset swings) → **Overnight**, cooldown → **Cooldowns**, craft & shuffle → **Crafting**, anything else →
**Other**. Win rate = hits / (hits + misses) (expired calls never reached the max buy and are excluded, like the
summary). Realized ROI = mean graded net ROI after the 5% cut over values in −100…+500% (reagent-vs-product
ratios are excluded and counted). Stored as `summary.by_strategy`, shown in the scorecard section and in the prompt.

### Gemini brief

By default a single merged **screen + adversarial audit** call: the model screens 10-15 candidate plays from a compact
pipe-table digest of the data and audits them in the same response (output schema unchanged). It must only cite numbers
present in the supplied data. The digest includes a **VERIFIED QUANT SIGNALS** table (medians with n, z, slope/R²,
volatility, night-vs-prime with n, reset momentum, liquidity, buy/sell/net targets, agreement, confidence) and the
per-strategy win rates; the prompt instructs the model to explain only these verified numbers, say
"insufficient data" for '-' cells, and never invent figures. Set `GEMINI_TWO_PASS=1` for the legacy Pass 1 → Pass 2 flow.

Backends are tried in order:

1. `GEMINI_API_KEY` set → Gemini REST API (discovered models, `gemini-4-helium` first; known-dead models such as
   `gemini-4-argon` are never attempted), JSON mode.
2. `agy` CLI → model "Gemini Helium (Medium)".
3. `gemini` CLI.

CLIs run in a throwaway temp directory so they can't touch the repo. If all fail, a previous live brief is kept
(status **Cached**, with its original timestamp); with no previous brief, a rule-based brief computed from the data is
written (status **Fallback**). Scorecard calls are recorded only for a live brief.

**Thinking config (Wave 5).** API calls send `thinkingConfig.thinkingLevel` (`GEMINI_THINKING_LEVEL`, default `low`;
`off` disables it) and `maxOutputTokens` 12288 (16384 before phase 2; live answers use ~5–6K output + ~2.5K thought tokens). A 400, a `MAX_TOKENS` finish or output that fails validation retries
the same model once without those fields. Each call's duration and token usage (prompt/output/thoughts) is logged and
stored in `gemini_analysis.json["gemini_calls"]`.

**Step budget (Wave 5).** Live run 52228668333 spent 17m47s here (503s, 150s timeouts and 429s across 9 models). The
whole step now runs inside one wall-clock budget, `GEMINI_STEP_BUDGET_S` (default 150s since phase 2, was 230s: recorded
successes took 17–60s, and the ~200s+ steps were runs where every model failed and the step burned its whole budget
before keeping the cached brief; with 150s such a run still tries one strong model and two flash models):
- A low-thinking call gets a 60s slice, a default-thinking (legacy body) call up to 150s. This rests on only two live
  low-thinking samples: run 52232653801 succeeded in 20.2s, run 52236561559 hung on `gemini-4-helium` for the old 150s
  slice, which left only one flash try and a cached brief. With 60s slices a run where every model hangs still tries
  two strong models and two flash models within 230s. Default-thinking successes took ~110s, so a legacy-body
  fallback still gets its long slice whenever the budget above the flash reserve allows.
- Every request's timeout is clamped to what is left of the budget. It is a real total bound: the request runs in a
  daemon thread and is abandoned at the deadline, because urllib's timeout applies to each read, not the whole request.
- A 5xx gets one 5s retry; a timeout, 429/403/404 or legacy 400 fails over at once. Models that hit quota or timed
  out are not tried again by a later stage.
- Non-flash models keep 85s in reserve for the flash fallbacks (one 60s flash slice plus a second flash try) and are
  skipped when less than 60s would be left to them.
- Model discovery is capped at 15s, and the CLI fallbacks' timeouts are clamped to the budget.
- **Phase 2 trims.** Prompt 28.0 KB → 26.8 KB (summary cap 21 → 18 KB, 3 instead of 5 recent hits / misses) despite the new
  HONEST BACKTEST block (fair-grade headline, proven setup classes, live rules; ≤ 1.2 KB); the honest backtest's daily
  refresh runs concurrently with the Gemini call (see below), so it adds no wall time. Estimated step time: typical
  success ~25–70 s (unchanged: model latency), worst case ~230 s → ~150 s; the whole run's worst case ~5 min → ~3.5 min.

### Backtest (`scripts/backtest.py`)

A deterministic replay of recorded data only, run by the build step (<1s) and written to `data/backtest.json` (stable
ordering; the file changes only when its inputs do).

- **Scorecard replay** groups the recorded calls by strategy and confidence. Hit rate = hits / (hits + misses);
  expired calls (max buy never reached) and open calls are excluded and counted. Median, p25 and p75 net ROI come from
  the graded ROI after the 5% cut, and every hit rate also shows its Wilson 95% lower bound.
- **Snapshot replay** applies two simple rules to every historical snapshot, using only data up to that snapshot:
  - `value_dip_daily`: a daily-close floor ≥10% under the median of the prior 3–7 daily medians, held for 2 calendar
    days, with confidence tiers and 10–20 / 20–35 / 35%+ discount bands.
  - `overnight_late_night_runs`: a 10 PM–2 AM CT run floor ≥5% under the earlier prime-time median, held for 24h.
  Each signal is graded only against later recorded snapshots inside its hold window. A hit means the floor reached
  the target; a floor below 75% of entry is a stop-loss miss; otherwise it is marked to the last observed floor. The
  result is **pending** while the window is open and **unobserved** if the item never reappeared. One position per
  item at a time.

Thresholds are compared on discounts rounded to 6 decimals, so float noise cannot move a boundary. Groups with fewer
than 10 resolved outcomes are flagged low sample. `verify.py` checks counts (hits + misses = resolved;
resolved + pending/expired/open = total; groups sum to the total; scorecard call count matches), rates in 0–100,
ROI ≥ −100%, ordered quartiles and no NaN.

### Honest flip backtest (`scripts/flip_backtest.py`, `scripts/honest_grade.py`, `scripts/flip_setups.py`)

Profitability audit. `python3 scripts/flip_backtest.py` (offline, deterministic, ~25 s) writes `data/flip_backtest.json`
and `data/setup_track_record.json` and prints a summary; the build renders the **Honest backtest** panel on the Stats
tab (skipped while the file is missing) and gates the plan with the track record.

**Workflow integration.** The workflow file is unchanged: `analyze_with_gemini.py` starts `flip_backtest.py --daily`
in the background right after grading the scorecard (only when `GITHUB_ACTIONS=true` or `FAHD_BACKTEST_REFRESH=1`, as
`scripts/run_daily.sh` sets it) and waits for it, at most 60 s from its start, before it rewrites the scorecard. `--daily`
exits at once unless its inputs changed (a new complete data day, new live rules or code version: `inputs` in the
track record), so the ~25 s replay runs about once per day, overlapped with the ~20–60 s Gemini call. Both files are
written atomically: a stopped or failed refresh leaves the committed ones, which the build reads. The checkout is
shallow, so the git-based "actual picks" section is carried over from the previous file in the workflow; run the
script by hand (full clone) to refresh it.

- **Walk-forward replay** of the current deterministic logic: every past UTC day (and every Battle.net scan) is
  rebuilt from data up to that point only and run through the live functions (screener → quant → Trap Shield →
  long-run trends → pure-flip gate → rule-based brief → `build_dashboard.select_plan`, the same plan-card selection
  and sizing the page renders). The Forever AH history lacks some live inputs, so they are synthesized and listed
  under `approx` in the output (snapshot min = (lowest + p10) / 2, synthetic order book, sold/day = 1.76 × listed
  quantity, market value = 7-day mean p10, daily instead of hourly cycle data). Gemini picks and live deals cannot be
  replayed; they are graded only as **actual picks** (every recorded `latest.json` / `gemini_analysis.json` in git,
  entry at the commit time, repeats within the hold window deduplicated; cooldown crafts excluded and counted).
- **Honest grade** (`honest_grade.grade`, shared with the scorecard in phase 2): filled only from listings at or
  under the buy price that day (partial fills); sold only on window days whose *lowest* price held at or above the
  relist on ≥ 2 scans/days, up to the units-decline sold/day × held days (a touch never counts); net after the 5%
  cut and deposits (60% of the vendor price per expired 24h listing; unknown vendor price → the category's p75
  vendor/price ratio × buy); unsold units marked to the end-of-window lowest. Battle.net scans grade with
  confidence *high*, the Forever AH daily lowest (an all-day minimum) *low*; a sensitivity block re-grades with a
  scan-equivalent Forever AH low and without deposits. This is the **STRICT** grade, reported alongside. Its known
  asymmetry: on Forever AH days the "lowest" is an all-day minimum (~34% under the median), generous to fills and
  harsh to sells.
- **FAIR grade** (`honest_grade.grade_fair`, primary for tuning, classes, gating and the scorecard): fills **and**
  sells read the same calibrated snapshot low (a Battle.net scan's min buyout, or a Forever AH day's (lowest + p10) / 2);
  a unit can only sell in a scan / day whose snapshot low (the competing floor) is ≥ the relist, i.e. while we would be
  the cheapest listing; qualifying periods convert to days (a Forever AH day = 1, a scan = 1 / scans that day), sold =
  min(filled, ⌊units-decline sold/day × qualifying days⌋), ≥ 2 qualifying scans/days (a single touch never sells); same
  net, deposit and mark-to-market rules (unsold at the end-of-window snapshot low, capped at the relist). Not optimistic
  by design: sales only at the relist, never above it; no credit for undercutting; sold/day is a floor; all
  assumptions are listed in the output (`fair_rules`).
- **Recalibration (out of sample).** Replay days split chronologically: TRAIN = first 60%, VALIDATE = the rest; TRAIN
  picks whose window closes after the first VALIDATE day are embargoed. Coarse lever grids (`flip_setups.LEVERS`: relist at
  a 14-day snapshot-low quantile, discount vs the 14-day snapshot-low median, min sold/day, buy-price ceiling, category,
  long-run trend / range position, deposit-to-margin ratio, hold window, dropping trap-warned picks; 46 configs) are
  searched greedily on TRAIN only (fair mean net per filled pick, ≥ 20 picks, +0.05g per step); VALIDATE can only veto a
  selected rule (kept only if removing it lowers VALIDATE gold/pick and does not raise TRAIN's). The live rules are
  `flip_setups.FINAL_RULES` (copied from the search; the report flags a disagreement). 2026-12-29 result: only
  `max_buy_g = 1.0` survives (TRAIN −0.66 → −0.34 g/pick, VALIDATE −1.46 → −1.18 g/pick); still negative.
- **Setup classes** = category group × dip depth vs the 14-day snapshot-low median (deep ≥ 10% / shallow); per class n,
  wins, Wilson 95% lower bound, mean fair net, average win / loss and the breakeven win rate they imply.
  **PROVEN** = n ≥ 8, mean > 0 and Wilson LB > that breakeven (50% when the class has no losses). The before / after
  comparison replays the gate walk-forward (a pick is judged on the classes as they stood at its decision).

### Proven-setup gate (`scripts/flip_setups.py`)

The build evaluates every Tonight's-plan candidate and Buy-before-bed row (Gemini, rule-based or screener alike) with
the track record's rules and its setup class (decision-time features from the Forever AH history, the live Battle.net
min and the long-run trend stats). Only PROVEN picks render as plan cards / overnight rows; the rest become a
watch-only list with the reason in plain words. Every card and row carries **"similar setups: won 7/9, avg +3.10g"**
("no track record yet" under 3 resolved picks), and the confidence badge comes from the class (proven with Wilson LB
≥ 65% = high, proven = medium, otherwise no badge; the old heuristic badge ranked backwards in the backtest). Gemini's
prompt carries the same headline and proven classes, Ask AI's system prompt and context carry the gate state, and
`verify.py` fails a page that shows a plan card or overnight row while no class is proven. One relist per item:
`build_dashboard.pick_targets` feeds the card, the overnight row and (via the item's quant targets) the drawer chart,
its net row and Ask AI's item stats.
### Strategy experiments (`scripts/strategy_experiments.py`)

Offline, deterministic (~5 s): `python3 scripts/strategy_experiments.py` writes `data/strategy_experiments.json`; the build
renders it as the **Strategy experiments** card inside the Stats tab's Honest backtest panel (skipped without the file;
`verify.py` checks the file's consistency and the card). It tests three ideas on the same walk-forward days and the same
grades as the flip backtest (`honest_grade.grade_fair` primary, `grade` = harsh), TRAIN Nov 19 → Dec 12, VALIDATE Dec 13 → 28:

1. **Relist at prices that sell**: fixed (14-day snapshot-low median) vs the 14-day p25, the 7-day median, the median low on
   days the listed quantity fell (sell-through), the lowest of the last 3 days undercut 1%, and a 3-step ladder.
2. **Hold consumables longer**: 2 / 4 / 7-day windows, with or without one 7% step-down after 2 days unsold.
3. **Buy before raid nights**: the weekday effect on raid consumables (flasks, elixirs, potions, oils, scrolls) as the mean
   deviation of each item's daily low from its own centred 7-day geometric mean, averaged per date, 95% bootstrap over
   dates; UTC Wed / Thu / Fri hold the Tue–Thu 6–11 PM CT raid evenings. The two cheapest non-raid UTC weekdays on TRAIN
   are the buy days; the hold runs to the end of Friday UTC; relist at the 21-day raid-day median.
   + combinations, then filters (≥ 10 sold/day, under the 7-day p10, deposit ≤ 25% of the margin, price bands) by greedy
   forward selection on TRAIN.

Entry = the decision snapshot low when it is 10–60% under the item's 14-day median (deeper "dips" are lone mispriced
listings); ≤ 50g a position, ≤ 3 new a day (largest expected net first), one position per item, the existing 1g / 10% net
gate; the 250g path is `honest_grade.simulate_bankroll`. A repricing ladder is graded stage by stage with the same
functions (one stage = exactly `flip_backtest.grade_pick`, tested). Besides fair and strict net it reports a **realized**
net that never credits unsold stock marked above its buy price. A variant would go live only if `honest_grade.is_proven`
passes on its VALIDATE picks (strategy-wide or a setup class) on fair **and** realized net with a positive TRAIN mean.
`test_strategy_experiments.py` proves no look-ahead: rewriting every day after D leaves the candidates and picks of every
day up to D unchanged.

**Result (data through 2026-12-28, 25 variants): nothing passed**, so the live pick logic is unchanged and Tonight's plan
keeps "No confident flips tonight". Raid consumables are ~6% pricier on raid days than on other days (95% CI +1.6% to
+10.9%) and ~6% cheaper on Sat / Sun UTC, but the swing does not survive the 5% cut, deposits and the spread out of sample.
Long holds and filters that looked good on TRAIN (up to 88% wins) won 27–37% on VALIDATE. An early pass that ranked by
deepest discount looked "proven" only because it bought glitch dips and counted marked-up unsold stock; hence the 60% cap
and the realized-net requirement.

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

### Ask AI (chat about the dashboard data)

The **✦ Ask AI** button (bottom right) opens a chat panel for questions like "What are the 3 safest flips for 250g
tonight?" or "Is Snickerfang Jowl a trap?"; the item drawer has **✦ Ask about this item**. To use it, create a free
Gemini API key at [aistudio.google.com](https://aistudio.google.com/apikey) and paste it into the panel's ⚙ settings.
The key is stored only in this browser (`localStorage`, `fahd_gemini_key`) and is sent only to Google's Gemini API, in
the `x-goog-api-key` header. Clear removes it.

Each question goes straight from the browser to
`generativelanguage.googleapis.com/v1beta/models/<model>:streamGenerateContent?alt=sse`, and the answer is rendered
as it streams in. The context is a compact JSON snapshot of the page (short keys explained once in its `keys` field):
snapshot time and bankroll, the headline flips with their data-gate evidence, overnight picks and allocation, the Trap
Shield summary with the top 10 blocks and flags, the Gemini audit's rejected traps, the cooldown side note, both
watchlists, the top 5 market movers and the picks' long-run trend stats (about 19K characters for a question that names
no item, down from about 57K). Only for up to 5 items the question names (partial names work), or the "Ask about this
item" one, does it add their full quant stats, trap checks and observed + since-launch price history (hard cap 60,000
characters; the trap lists are trimmed first, then movers, then item histories).

The model defaults to `gemini-4-helium` (the workflow's first choice), asked for a low thinking level (a model that
rejects `thinkingConfig` is retried once without it and remembered for the tab session). While it thinks, the panel
shows the model and the seconds elapsed, with a **Cancel** button (Cancel keeps any text that already arrived and
never switches model). If no words arrive within 45 s, or the model answers 429 (quota), 5xx (busy) or 404
(unavailable), the next faster flash model is tried. The flash models come from `GET /v1beta/models` (asked once per tab
session), or a built-in list if that fails. At most 4 models and 3 minutes are used per question. Every answer names
the model that replied and, after a fallback, which model failed and why. If a stream breaks after text has started,
the partial answer is kept with a note and no other model is tried. A 429 shows Google's retry delay and whether it is
the per-minute or per-day quota; when every model is over quota the panel says the quota is used up. **Test key** in ⚙
settings sends a one-word request and reports the model, latency and quota status (OK, quota reached with retry delay,
or key rejected). Answers are rendered as escaped, minimal markdown; the chat lives in this tab's `sessionStorage`. The code is the plain, unminified `ask_ai.js` at the repo root, loaded only on first
use (the build references it with a content-hash `?v=` and never writes it). Advice only: you make every buy, bid
and post yourself.

## Privacy

The pipeline reads only public auction-house data. It never reads SavedVariables, account folders or character
names, and `verify.py` fails the build if such strings ever appear in published files.

## Credits

Market data: [Forever AH](https://forever-ah.com), built on Blizzard's Battle.net API. Charts: [Chart.js](https://www.chartjs.org).

World of Warcraft and Blizzard Entertainment are trademarks or registered trademarks of Blizzard Entertainment, Inc.
in the U.S. and/or other countries. This is an unofficial fan project, not affiliated with or endorsed by Blizzard.
