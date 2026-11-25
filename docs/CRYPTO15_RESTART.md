# 15-Minute Crypto Restart — Decision Record (2026-08-04)

The restart's foundation, per the operator's directive: **rebuild from "how we justify a
YES or NO"** — not from a signal. This file records what the math and the adversarial
council decided, so future sessions don't re-litigate it.

## What is settled (do not re-open without new evidence)

1. **15-min direction prediction is dead.** Killed twice: the original 7-vote confluence
   composite (33 settled paper trades, 48.5% WR, −$30.61, composite anti-predictive) and
   a fresh 196-bar tape check on 2026-08-04 (P(up|up)=0.43, P(up|dn)=0.52, AC(1)≤0).
   No indicator composite gates money. Ever.
2. **The justification engine is the foundation** — `lib/binary_justify.py`: a bet exists
   only as a machine-logged gate trace (G1 measurement → G2 net edge → G3 named mechanism
   → G4 calibration-must-beat-price → G5 blind zone → G6 staleness → G7 event blackout).
   24 tests. Every evaluation (traded or not) accrues to the calibration ledger.
3. **Council verdict on the taker longshot-fade: RESHAPE** (scores 3/8/6/6). It does NOT
   transfer from weather as-is: (a) EWMA vol is not a private measurement — the far-strike
   quoter is a professional MM with a better vol model, and our Gaussian/t tails are most
   wrong exactly at tradeable strikes (fresh tape: |move|>50bps = 2.0% vs 0.36%
   Gaussian-predicted); (b) the favorite-longshot premium accrues to the POSTER of the
   overpriced offer, not a taker hitting it.

## The two live hypotheses (in priority order)

### H1 — BRTI settlement tracking (the measurement candidate)
Kalshi BTC markets settle on the CF Benchmarks BRTI **60-second average**. In the final
minutes the settlement value is *partially realized* — tracking the accumulating average
is a MEASUREMENT of the settlement variable itself, the true weather-nowcast analog
(harvested from papabrosio/kalshi-btc-15min-trader's design; that repo's ML/threshold
trading logic is unvalidated and NOT adopted). Honest caveats: the measurement is public,
MMs compute it faster, and near-settlement fills at fair prices may not exist — which is
exactly what Stage 0 must measure before any model or money.

### H2 — Far-strike vol premium (only as MAKER, only after Stage 0)
If Stage 0 shows Kalshi 15-min longshots trade above realized settlement frequency by
more than friction + a fair jump premium, the harvest is posting offers (maker), never
taking. Without that bucket-study gap, G3 fails every trade by construction.

## Stage 0 — the $0 test that decides everything (~2 weeks)
Log every 15-min crypto market every cycle: contract price (tradeable bid AND ask),
book depth, spot, time-to-expiry, plus final-minute BRTI partial-average vs market price;
join to settlements. Deliverables: (a) price-bucket vs realized-frequency table (n≥1500)
— does ANY bucket misprice beyond friction?; (b) final-minute mispricing distribution —
does the market lag the partially-realized BRTI?; (c) fill-realism (book depth at the
prices any edge would need). Parameters frozen before logging starts; calibration
stratified by price bucket; no tuning mid-sample (the composite died of iterative tuning).

## The TradingView Pine Script (`tools/tradingview/kalshi_15m_intel.pine`)
The operator's 7-vote confluence panel, ported to Pine. Role: **monitoring and regime
awareness ONLY** — the chart panel, state classifier (UPTREND/DOWNTREND/RANGING/STABLE),
vol regime, and alerts are eyes on the market and a legitimate G7 input (e.g. treat High
volatility / state flips as blackout context). Its direction votes NEVER gate money —
that composite is the exact architecture the ledger killed. The justification engine is
the only money gate.

## Is there an "ultimate source" of trade-placement logic? (asked 2026-08-12)

**No — structurally.** A downloadable profitable mechanism is a near-contradiction: an
edge is a disagreement with the market price, and once logic is public, the price absorbs
it. We ran this experiment twice: the downloaded-pattern 7-indicator composite (lost,
anti-predictive) and the papabrosio repo (no backtests, unsupported claims; only its BRTI
settlement-tracking *idea* survived review). What IS permanently downloadable is the math
that survives publication BECAUSE it isn't a tradeable secret: option pricing, Kelly,
calibration scoring, the peer-reviewed favorite-longshot bias. All of it is already
implemented here. The closest thing to an ultimate source for THIS venue is the dataset
our own collector builds — minute-by-minute books + settlements that nobody else hands out.

## Does openclaw-wheel-trader code apply here? (same session)

**It already was applied — polybot IS the openclaw clone.** Evidence: openclaw's
PREDICTION_MARKET_RESEARCH.md (2026-04-15) states its purpose as "research to inform
cloning openclaw-wheel-trader for prediction market trading"; 11 lib modules are shared by
name/lineage (audit, calibration, circuit_breaker, backtest, forecaster, market_scanner,
dashboards...); tradingcore is the extracted shared core. The deep structural parallel is
real and already exploited: a Kalshi binary is a digital option, and our favorite-side
rules are short-vol premium harvesting — the same trade as the wheel's cash-secured puts
(frequent small wins, occasional large loss). The wheel's CSP scoring (rank candidates by
premium richness vs risk) is convergently the same design as our fair-value strike
selection. Remaining port candidate: the Hermes optimizer PATTERN (disciplined post-data
parameter updates with bounds + audit trail) — but only AFTER the 600-window gate, and
subordinated to walk-forward validation, because openclaw's own git log shows the failure
mode ("HARD REVERT to winning-era config", threshold churn) that killed our composite.
Volume + OI are already logged in every Stage-0 observation for future pre-registered
hypotheses.

## FINAL VERDICT (2026-08-27, 67-day backfill: 12,821 independent windows)

The deep-history analysis at ~7x the measured discrimination threshold:

  TAKER : 0 HELD. The three "persist-but-thin" residuals are +0.6c to +2.2c per bet -
          inside friction and inside the CI even at n=2,780 per cell. Every cell with a
          large gap earlier flipped or shrank as n grew. No cell was tradeable in June,
          July, or August - the market did not decay from an earlier edge; it was
          efficient for its entire recorded life.
  MAKER : replicated at 72,452 postings - every fillable cell "maker -EV even filled",
          both fill bounds, all bands, all 67 days. The adverse-selection measurement
          (fills happen exactly when the market has learned something bad about your
          side) is structural, not a three-week fluke. (The <2min band shows 0% fills in
          backfill data - a granularity artifact of minute-close candles, not a finding;
          the live-collector replay covered that band and it was negative there too.)

CASE CLOSED for KXBTC15M/KXETH15M at retail latency: no taker edge, no naive-maker edge,
never was one. Total cost of this certainty: $0 risked, ~3 weeks of unattended collection,
one 2.5-hour backfill. The frozen paper rules keep running as a zero-cost control; no
further engineering is justified against this venue short of professional market-making
infrastructure.

THE REFRAME THAT SURVIVES: history_backfill + export + edge_analysis is a SAME-DAY VENUE
SCREENER for any Kalshi series with candle history. The three-week question "does this
venue have an edge?" now takes one afternoon per series. The path to winning is running
that screen across venues until the math finds another weather - the one venue where this
exact methodology DID find a real, disciplined edge.

POSTSCRIPT (2026-09-11): running that screen across the 7-city weather backfill returned
0 HELD — and that turned out to be the screener asking the wrong question, not an answer.
The screen detects UNCONDITIONAL mispricing; weather's edge is conditional on
forecast-vs-price and cancels out when averaged over all days. See
`docs/WEATHER_CONDITIONAL.md` and `scripts/forecast_replay.py` for the test that does ask
the right question. The lesson generalises: before reading a venue's 0 HELD as a verdict,
check that the edge you believe in is one this screen can see.

## Running the control cheaply (2026-11-25 audit fixes, wave 2)

What changed in how the paper trader and the collector run, newest last. Unless a line
says "changes what is recorded", the ledger and the collector log are byte-for-byte what
the old code would have written.

- **Trader reads its ledger once per process** (crypto-trader#4). The open positions,
  closed keys and per-window counts are kept in memory and only appended rows are read
  each cycle; the state is rebuilt from the top if the file shrinks, is replaced or is
  edited in place. The collector-log tail for fair value is one sized read with the
  order book cut off before parsing. Measured on a 73,600-row ledger and a 97 MB log:
  1.21 s and 342 MB per cycle before, 0.03 s and 45 MB after (first cycle 0.38 s); at
  368,000 rows 5.0 s and 1.5 GB before, 0.03 s and 123 MB after.
- **Fewer wasted Kalshi requests** (crypto-trader#5, items 2 and 3). No order-book
  lookup for a (market, rule) the ledger already holds or has closed (its entry was
  always dropped unread), and the settled sweep runs only while some position is within
  5 minutes of its window's close or past it (no market settles before its close). A
  simulated day: 2,168 order-book lookups and 2,880 sweeps before, 954 and 1,340 after,
  ledger byte-identical. The collector still sweeps every cycle (its settle rows feed the
  dashboard and diagnostics). On the host the heartbeat's `errors` may now read lower
  when nothing is open: those were sweeps that no longer happen.
- **Collector reads its log once per process** (crypto-trader#2). The set of settled
  tickers already logged is built once at start and then fed only appended bytes
  (rebuilt if the file shrinks, is replaced or is edited in place); `snapshot` and
  `report` stream the log instead of holding it as objects. On a 97 MB log: 1.0-1.2 s and
  210 MB per cycle before, 0.2 ms after (0.17 s at start); snapshot 5.7 s and 980 MB
  before, 1.3 s and 29 MB after, with an identical report. Rows are now stamped about a
  second closer to the quotes they hold.
- **Stranded positions are settled from their own market — STRATEGY_VERSION 5**
  (crypto-trader#1, owner decision B, approved 2026-11-25; **changes what is
  recorded**). The settled sweep only sees the newest 200 markets per series (about 50
  hours), so after a longer outage the positions open at the stop were never scored and
  held their slots for good (at 8, nothing was traded again). Now each open position
  the sweep did not cover, whose window closed more than 10 minutes ago, is looked up
  with `GET /markets/{ticker}` (public), falling back to `/historical/markets/{ticker}`
  when that request fails (Kalshi serves markets older than its historical cutoff only
  there). One lookup per market per cycle at most, each in its own try; a market that
  settles nothing is retried after 1, 2, 4 ... minutes, then hourly. A result that is
  neither yes nor no stays open and shows as `unresolved` in the heartbeat (an owner rule
  is needed for it). What the record gains: those positions close with their true
  results (close rows carry `"via": "market_lookup"` and `"v": 5`), the slots come back,
  and the entries that follow differ from what a stuck trader would have taken; every
  new entry is stamped `v: 5` (vol_replay and the command center count v5 with the v4
  fill-gated era - the gate is unchanged). In a simulated day without an outage the
  ledger is identical to v4 apart from the stamp and no lookup is made; across a
  66-hour outage v4 stranded all 8 slots (346 bets in two days) while v5 made 2 lookups
  and kept trading (1,357). The heartbeat gains `stranded_settled` and
  `strategy_version`. **Host check:** after the restart, `py scripts\paper_trader.py
  report` should list no open position more than an hour past its window; to see what
  the lookup returns for one market, `py scripts\paper_trader.py lookup <TICKER>`
  (confirms the historical endpoint's answer for an old ticker too).
- **Fair value uses one-minute returns only — fv v2** (crypto-trader#7, owner decision
  D, approved 2026-11-25; **changes what is recorded**). v1 took the return between
  consecutive collector spots whatever their spacing, so the jump across a collector gap
  counted as one bar: sigma read 2.5x the truth on the first cycle after a 3-hour gap
  (3.8x after 12 hours; median of 40 seeds) and decayed over an hour, biasing every
  `fv_edge` stamped meanwhile. v2 (`lib/fair_value.spot_points` +
  `sigma_from_points`) keeps only returns spaced 30-180 s, the bounds the news agent
  uses; it reads 0.95-1.03x the truth in the same runs. Entries now carry `"fv_v": 2`
  next to `fv_edge`; older entries have no `fv_v` (= v1). With today's one market per
  window this changes the stamp, not which bet is taken; if a window ever lists several
  strikes, `fv_edge` picks the one taken. vol_replay's forward fv table mixes both until
  it splits on `fv_v`.
- **No hourly trend snapshot** (crypto-trader#3 option B, owner decision E, approved
  2026-11-25). The collect loop no longer appends to `data/stage0_history.jsonl` every
  60 cycles; it re-read the whole log each hour to serve the verdict closed above.
  `py scripts\stage0_collector.py snapshot` adds one on demand; `trend` and `report` work
  as before. Collection itself is unchanged. On the host the history file simply stops
  growing (healthcheck only counts its rows).
- **Hermes overlay hook retired** (crypto-trader#3 option C, owner decision E, approved
  2026-11-25). The trader no longer asks `hermes` for rules each cycle. Because every rule
  shares the 8-position cap, removing an *active* overlay rule would change which
  frozen-rule entries are taken, so one case is kept exactly as it was: if
  `config\hermes_rules.json` (or `HERMES_OVERLAY`) holds active rules when the trader
  starts, they keep trading (re-read every cycle, so `py scripts\hermes.py retire <name>`
  still stops them at once), with one `[WARN] ... Hermes overlay rule(s) active` line per
  start and `overlay_rules` = their count in the heartbeat. With no file, or none active,
  at start the overlay is never read again (`overlay_rules: 0`). **Host check:** look at
  the heartbeat's `overlay_rules` after the restart; if it is not 0, decide whether to
  retire those rules (retiring changes the shared cap, so it is the owner's call).
  PolybotHermes itself is unregistered by the watchdog change, not here.
- **The collector rotates its own log** (crypto-trader#3 option A, owner decision E,
  approved 2026-11-25). Once a day (the first cycle of each UTC day) rows older than 30
  days move from `data\stage0_crypto.jsonl` to `data\archive\stage0_crypto-YYYY-MM.jsonl.gz`
  (by the month of each row's `ts`; one gzip member per rotation). The archive is written
  to a temp file, read back and checked (line count and a hash of the moved rows) before
  it is installed; only then is the live file replaced, whole, by a temp copy of the
  remaining rows (`os.replace`). If Windows refuses a replace because another process has
  the file open, nothing is lost: the original stays as it was and the collector retries
  every cycle until it goes; `data\archive\stage0_crypto.rotation-pending.json` marks a
  rotation between its two steps, so it is finished exactly once (never archived twice).
  A torn last line is never moved. `data/archive/` is git-ignored. Rows collected are
  unchanged; readers now see 30 days (the trend table, the crypto dashboard's stage0
  panel and the shadow book drop to 30 days on the first rotation day). Measured on the
  97 MB synthetic log: first rotation 4.8 s (50 MB moved, 18 MB peak memory), a daily
  one 0.2 s; the reassembled history was byte-identical to the original.
  **Full history:** `py scripts\stage0_collector.py reassemble data\stage0_full.jsonl`
  (archives in month order, then the live log), then
  `$env:STAGE0_LOG="data\stage0_full.jsonl"` for vol_replay, shadow_book, maker_replay,
  diagnostics or edge_analysis. `py scripts\stage0_collector.py rotate` rotates by hand
  (it refuses while the collector runs - only the collector may rotate its log).
  **Host check:** after the first day, `dir data\archive` shows the monthly files and
  the collector console printed `rotated N rows`; a console line `rotation waits for a
  reader to let go` that repeats for hours means a process keeps the log open.
