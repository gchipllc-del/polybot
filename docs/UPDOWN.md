# UPDOWN - the Up/Down fair-odds indicator as a forward paper rule

A friend of the owner wrote a TradingView indicator for Kalshi's 15-minute crypto "Up or
Down" markets. It states the probability that a window ends Up and says a side is worth
taking only when the app's price beats that probability by a margin. This document is
about how that idea is tested here: as a **pre-registered forward paper rule** in
`scripts/sleeve_paper.py`, rule kind `updown`. No real order is placed, ever.

**This is a test with an unknown result.** The indicator's own notes say the app's prices
usually already reflect these odds. Nothing here is tuned to look good; a rule is named
before it trades, never edited afterwards, and judged only on what it does after it was
named. History (`scripts/updown_research.py`) may nominate a variant; only the forward
record can call it proven.

## What an updown rule does

Every 120 seconds, for each open market of its series that has a target (`floor_strike`)
and is inside the rule's entry window:

1. Read the Coinbase spot price and the closed one-minute Coinbase candles.
2. Compute the model's probability that the window ends Up (below).
3. Price both sides at what they would really cost: YES at the YES ask, NO at 1 minus the
   YES bid, each plus this order's Kalshi fee per contract (the fee is rounded up to the
   cent per ORDER, so the per-contract fee depends on the order size).
4. Take the side whose cost is below the model's probability by more than the rule's
   margin; if both are, the one with the larger edge. Otherwise no bet.
5. Apply the rule's optional filters (`min_fav`, the candlestick filter).
6. Hand the pick to the same gate every other rule goes through: one bet per (event,
   rule), only after the rule was named, at most 50 open positions per rule, and the fill
   check - the whole order size must be resting at the ask, or there is no entry. A fill
   check that cannot be made means no entry this cycle (asked again next cycle).

If an event lists several strikes, all are priced and only the one with the largest edge
is offered to the gate in that cycle. If the gate refuses it, the rule does not fall back
to a worse strike in the same cycle.

The position is then held to Kalshi's own settlement like every other rule's - unless the
rule has a take-profit (below).

## Registering a rule

```
py scripts/sleeve_paper.py register-updown --name UD_BTC_12 --series KXBTC15M ^
      --enter-lo 11 --enter-hi 13 --conf 0.875 --margin 3
py scripts/sleeve_paper.py rules
```

| option | stored as | meaning |
|---|---|---|
| `--name` | `name` | The rule's name. Never reused, never redefined. |
| `--series` | `series` | One or more Kalshi 15-minute series the model has a Coinbase product for (`lib/updown_model.PRODUCTS`). |
| `--enter-lo`, `--enter-hi` | `enter_lo`, `enter_hi` | The entry window in minutes left, both ends included. `enter_lo` must be at least 1: the model makes no pick in the last minute. |
| `--conf` | `conf` | The model's shrink toward 50%. The author uses 0.95 on BNB and "around 0.85-0.9" on BTC and ETH. |
| `--margin` | `margin` | Given in POINTS (3 = 3 points), stored as a probability (0.03). The all-in cost must be below the model's probability by more than this. The author: 2 points on BNB, "at least 3" on BTC and ETH. |
| `--min-fav` | `min_fav` | In POINTS (60 = 60%). Only take a side the model gives at least this. 0 = off. |
| `--pattern` | `pattern` | `none`; `agree` = a candlestick signal in the bet's direction is required; `no_conflict` = a signal against the bet forbids it. |
| `--take-profit` | `take_profit` | A PRICE in dollars: sell when the held side's bid reaches it (0.90 = 90c). |
| `--tp-gain` | `tp_gain` | Dollars above the entry price (0.10 = sell at entry + 10c). At most one of the two. |
| `--contracts` | `contracts` | Order size, default 10. |

The command prints back what it stored, in words. It refuses, and writes nothing, when a
value looks like the wrong unit (`--margin 0.03`), an option is given twice, a series is
unknown, or a number is out of range - a registered rule cannot be corrected afterwards,
only retired (`retire NAME`) and registered again under a new name.

The crypto 15-minute series `KXBTC15M` and `KXETH15M` are excluded from the
favorite/longshot probes because `paper_trader.py` already trades them with rules of that
kind. They are **allowed** for updown rules: this is a different hypothesis with its own
name, its own bets and its own record. `paper_trader.py`, its rules and its ledger are not
touched.

The registry row also carries `kind: "updown"`, `side: "model"`, `band: "any"`, `lo: 0`,
`hi: 1` (so no price-bucket code path can fire on it) and `model_v`, the version of the
model arithmetic the rule was named under. If `lib/updown_model.MODEL_VERSION` ever
changes, rules named under the old version stop trading and are reported as unusable:
the changed arithmetic is a new hypothesis and needs a new name.

### One hypothesis, one rule - and what that means for variants

Entry timing, a candlestick filter and a take-profit are each a different hypothesis.
Each variant is its own rule with its own name and its own test, and every one of them
is in the false-discovery family the report corrects over. Registering ten variants
raises the bar for all ten. Register the few that history nominates, not a grid.

A rule on several series counts each series' window as its own bet, and the p-value
assumes those bets are independent. **BTC and ETH windows are not independent** - crypto
prices move together - so a rule pooled over them reports a p-value that is too small.
One series per rule is the clean test. Several updown rules on the same series bet on the
same windows and are strongly correlated with each other too; the report cannot know
that, so read a cluster of similar verdicts as one finding, not several.

## The model: Pine to Python

`lib/updown_model.py` is the port. Line for line:

| Pine (the indicator) | Python |
|---|---|
| `A0 = 1.7171`, `A1 = 0.2992`, `CAP2 = 9.0`, `AVG_OFF = 2/3` | `A0`, `A1`, `CAP2`, `AVG_OFF` |
| `r2 = ln(close/close[1])^2` on one-minute bars | `sigma_from_closes`: `math.log(c / prev_c) ** 2`, consecutive minutes only |
| `vF := na(vF) ? r2 : vF + 2/16 * ((vF > 0 ? min(r2, CAP2*vF) : r2) - vF)` | the same update with `ALPHA_FAST = 2/16` |
| `vS := na(vS) ? r2 : vS + 2/241 * ((vS > 0 ? min(r2, CAP2*vS) : r2) - vS)` | the same update with `ALPHA_SLOW = 2/241` |
| `sig = sqrt(0.5*vF + 0.5*vS)` | `math.sqrt(0.5 * v_fast + 0.5 * v_slow)` |
| `z = lr / (sg * sqrt(tm - AVG_OFF))` | `fair_up`: `z = lr / (sigma * math.sqrt(tm - AVG_OFF))` |
| `s = clamp(conf * (A0 + A1*(14 - tm)/13) * z, -30, 30)` | `s = conf * (A0 + A1 * (14 - tm) / 13) * z`, clamped to +-30 |
| `p = 1/(1 + exp(-s))` | `1.0 / (1.0 + math.exp(-s))` |
| payout >= 1/(p_side - margin) | `pick_side`: edge = p_side - margin - (ask + fee per contract) > 0 |
| no pick in the last minute | `fair_up` returns nothing for `tm < 1`; `enter_lo >= 1` is enforced |
| "too close": `tm < 3` and `abs(lr) < 0.0001` | `too_close` |
| `minFav` (60%) gates the displayed sign | the rule's `min_fav` (0 = off) |
| WARMUP = 1000 bars | `WARMUP_MIN = 1000` one-minute returns, the indicator's own number; below it the model states nothing. The trader's first backfill is 1200 minutes (1198 returns) |

`lr = ln(price / target)`, `tm` = minutes left, `p_yes = p`, `p_no = 1 - p`.

Each entry row in `data/paper_sleeves.jsonl` records what the model saw, so any bet can be
re-derived from its own row: `p_up`, `p_side`, `edge`, `sigma`, `n_ret` (how many
one-minute returns the volatility was built from), `spot`, `strike`, `mins_left`,
`pat_dir`, `pat_names`, `conf`, `margin`, `model_v`, `tp` (the bid that will trigger
the take-profit, or null) and `lag_s` (seconds between asking Kalshi for the quotes and
holding the Coinbase price they were judged against).

### Why the warm-up is 1000 and not less

The slow volatility average is seeded with the first squared return on file, uncapped
(there is nothing yet to cap it against - the indicator does the same), and forgets that
seed only geometrically: after 240 returns it still carries 13.5% of the weight, after
1000 returns 0.02%. A floor of 240 was measured before any rule was named: on random
histories the volatility from the last 241 bars differed from the full-history one by
up to 40% (3x with fat-tailed returns), which moved the stated probability by 2.5 points
at the 95th percentile and 4 to 8 at the worst - the size of the margin a rule asks for.
At 1000 the largest difference seen was 0.03 points. So the floor is the indicator's.
A product whose last 20 hours hold fewer than 1000 consecutive-minute returns (more than
about a hundred minutes with no trade) is not priced at all.

## What differs from the chart

- **The target is Kalshi's, not an approximation.** Kalshi's rule: target = the average
  price over the 60 seconds before the window; result = the same average over the
  window's last 60 seconds; Up (YES) wins when result >= target. The chart can only
  estimate the target. Kalshi publishes it as the market's `floor_strike`, and that is
  what is used. A market with no `floor_strike`, or one that is not an "above or equal"
  market, is not priced.
- **The price is Coinbase's, the settlement index is not.** Kalshi settles these markets
  on a CF Benchmarks index built from several exchanges. Coinbase spot is one input to
  such an index, not the index. Near the target, a few dollars of difference between the
  two decides the bet. This is a real source of error and it is not corrected for.
- **"12 minutes left" means the first look inside the entry window.** The chart evaluates
  at an exact moment. The trader looks every 120 seconds, so a rule with a window of
  11-13 minutes enters at whichever look first falls inside it - anywhere from 13 to 11
  minutes left - and `mins_left` on the row says exactly when. A window narrower than
  2 minutes is missed in some markets (the command says so).
- **The clock is the cycle's, and the quote is older than the price.** Three things are
  read at three moments: the cycle clock (once, when the cycle starts - minutes left are
  measured from it), a series' Kalshi quotes (when its turn comes), and the Coinbase
  price (last). Two consequences, handled differently:
  - *Quote against price.* A quote that is merely older than the price looks like a
    mispriced quote. The wall clock is read before the series' quotes are requested and
    again when the Coinbase price is in hand; if more than 5 seconds passed
    (`UPDOWN_MAX_LAG_S`) the series enters nothing that cycle (heartbeat `updown` verdict
    `slow`, counted as a model error). Otherwise the lag is stamped on the entry as
    `lag_s`. With the fill gate on, the live order book is checked at the booked price as
    well, so a repriced ask is refused there too.
  - *Clock against quote.* Series are listed one after another, so by a late series'
    turn the cycle clock is behind by however long the earlier ones took. `mins_left` on
    the row is by the cycle clock and is overstated by that much (seconds, normally).
    This is NOT corrected; it moves the model's horizon by well under 1% and matters
    only at the very edge of an entry window.
- **The host clock must be right.** A candle is taken as closed when its minute has
  ended by the PC's clock. A clock running more than a few seconds ahead of Coinbase's
  lets the still-forming bar in for one cycle (it is overwritten on the next fetch).
  Keep Windows time sync on.
- **Gaps in the candles.** Coinbase omits a minute in which nothing traded. A pair of bars
  that are not exactly 60 seconds apart contributes no return here, and no candlestick
  pattern (nor the trend before it, nor the three-bar look back) is read across such a
  hole; the chart treats neighbouring bars as neighbours whatever the clock says. On BTC
  and ETH the two agree. The history study reads its candles the same way.
- **The fee is inside the cost.** The indicator leaves the fee to the reader. Here the
  real fee for the rule's order size is part of the cost the model has to beat.
- **The price must be fillable.** The chart assumes the displayed odds can be had. Here
  the whole order must be resting at the ask in the captured order book.

## The candlestick filter

`pattern_signal` in `lib/updown_model.py` looks for fifteen textbook patterns (Nison's)
completing on any of the last three CLOSED one-minute Coinbase bars, and reports +1 when
every directional pattern found is bullish, -1 when every one is bearish, 0 when there
are none or they disagree. A YES bet has direction +1, a NO bet -1.

- `agree`: bet only when the signal equals the bet's direction.
- `no_conflict`: do not bet when the signal is the opposite of the bet's direction.

The patterns were defined on daily charts, where sessions gap. One-minute crypto bars
almost never gap, so every "gaps above/below" condition is read as "opens at or beyond
the prior close", and no confirmation bar is waited for. That makes this a test of the
book's claims on this market, not an assumption that they hold. The definitions and
thresholds are in the module's docstring and are part of `model_v`. "At least" and "at
most" hold at equality at every price level: prices sit on a tick grid, bars land exactly
on a threshold all the time, and the comparisons carry a tolerance far below a tick so
that binary floating point cannot make the same shape a doji at one price and not at the
next.

### How often the filter fires on pure noise

Measured on 120,000 one-minute bars of a driftless random walk (continuous prices and
0.01 / 0.05 tick grids), where no pattern can mean anything:

| | share of bars |
|---|---|
| `pattern_signal` says +1 | 25% |
| `pattern_signal` says -1 | 25% |
| `pattern_signal` says 0 (nothing, or a mixed picture) | 50% |
| doji (neutral, never sets a direction) | 11.2% |
| engulfing, each direction | 3.5% |
| harami, each direction | 3.1% |
| three soldiers / three crows, each | 1.2% |
| hammer, hanging man, inverted hammer, shooting star, each | 1.1% |
| piercing line, dark cloud cover, each | 1.0% |
| morning star, evening star, each | 0.5% |

So read a pattern rule with this in mind:

- **`agree` is a weak gate.** With a three-bar look back a direction is reported half
  the time, and it matches any given bet about a quarter of the time by chance alone. An
  `agree` rule therefore takes roughly a quarter of the plain rule's bets - plan the
  sample size on that, about four times as long to reach 100 events.
- **`no_conflict` is mostly the plain rule**: it removes only the quarter of bets with a
  signal against them.
- **The signal is mostly engulfing and harami.** They fire three times as often as any
  other directional pattern, so a result for "candlesticks" is largely a result for
  those two, on one-minute bars, with the gap conditions relaxed.
- The "prior trend" a reversal pattern needs (a move of at least half the average bar
  range over five bars) is present most of the time on a random walk. It is a low bar.

## Take-profit

A rule with `take_profit` or `tp_gain` fixes each entry's exit price when it enters and
stamps it on the open row as `tp`. It is never recomputed. `tp` is null - the position is
simply held - when the target is not above the entry price (an absolute 90c target on a
93c entry would "take profit" at a loss on the next look) or is above 99c.

Each cycle, for a position with a `tp` whose market is still in the listing and not yet
closed:

- held-side bid = the YES bid for a YES position, 1 minus the YES ask for a NO position;
- if bid >= `tp`, the order book is asked whether the whole position can be sold at that
  bid: our side's resting bids at the bid or better must cover every contract;
- if yes, the position is sold AT THE BID (not at `tp`), and a second real fee is paid:
  `pnl = contracts x (bid - entry price) - entry fee - exit fee`.

The close row has `via: "take_profit"`, `exit_price`, `exit_fee`, `exit_depth`,
`result: null` (the market had not resolved; nothing guesses how it would have) and
`won` = whether money was made. A sold position is closed for good; settlement does not
touch it again.

If the order book cannot be read, there is no exit that cycle; it is counted
(`tp_depth_errors` in the heartbeat) and asked again next cycle. A trader with no
credentials configured at all sells unchecked, and that is counted too (`tp_ungated`).

Honest limits of a paper take-profit:

- The trader sees the market once every 120 seconds. A bid that touched the target
  between two looks and fell back is not seen, and a bid seen well above the target is
  sold at that higher bid. A real resting limit order would behave differently in both
  cases. The record is of the rule as implemented here.
- A position is only looked at while its series is still listed by an active rule. If
  the rule is retired, its open positions exit by take-profit only as long as another
  active rule keeps that series listed; otherwise they are held to settlement.

### How a take-profit rule is judged

A rule held to settlement wins or loses exactly $1 per contract apart from price and
fee, which is what makes the report's p-value exact. A bet sold early is not that shape.
A rule with **any** early exit is therefore judged by the normal test with the no-edge
variance as its floor (`sleeve_scan.p_value`). That test is approximate, its variance
floor comes from hold-to-settlement outcomes (it overstates the spread of a capped
payoff, which makes it conservative), and its p is not comparable digit for digit with
the exact p of other rules. `report` says so whenever an active rule has early exits.
The win rate shown for such a rule is the share of bets that made money.

## When the model cannot price

The model needs the Coinbase candles (fresh, at least 1000 one-minute returns, not
dead-flat) and the Coinbase spot price, and it needs them within 5 seconds of the Kalshi
quotes. If any of that fails for a series, its updown rules enter nothing that cycle. It
is never a silent skip and never a guess:

- the heartbeat counts it: `model_errors` (series that needed the model this cycle and
  could not build it, or got it too late) and `model_error_streak` (cycles in a row, per
  series);
- one warning line per cycle goes to `logs/sleeve_paper.log` with the reason;
- `report` prints "UPDOWN MODEL UNAVAILABLE" while it lasts;
- the watchdog (`scripts/healthcheck.py`, section `[sleeves]`) warns once a series'
  streak reaches 3, naming the series. It also warns when take-profit exits could not be
  fill-checked on two runs in a row (`tp_depth_errors`) - those positions ride to
  settlement instead of being sold.

An answer from Coinbase that is not a list of candles - an error object such as
`{"message": "Public rate limit exceeded"}` delivered with HTTP 200 - is a failed
request, counted like any other. A newest page with no candle in it is one too. And the
first backfill counts as done only when the bars held make at least 1000 returns: until
then the four pages are asked for again every cycle the model is needed.

Coinbase is asked only when a market is inside some rule's entry window and its event is
not taken yet: two requests per series (candles, then spot) once warm, four extra the
first time, and none at all in the other cycles. So the streak counts cycles in which the
model was needed.

The heartbeat's `updown` entry counts what the rules said about the markets in their
window that cycle: `ok`, `entered`, `no_edge`, `pattern`, `min_fav`, `too_close`, `book`,
`strike`, `no_model`, `slow`, `tp_no_depth`.

## Reading a take-profit rule with `sleeve_why`

`py scripts/sleeve_why.py RULE` cuts a rule's closed bets several ways. For a rule held
to settlement it prints the win rate each cut NEEDED (entry price + fee per contract)
beside the one it got. That arithmetic assumes a win pays $1. A take-profit win pays the
exit gain less two fees, so for a rule with any early exit the script instead prints the
win rate needed at the rule's OWN average win and loss, shows `n/a` in a cut's `needed`
column where the cut holds a bet sold early (there `<` marks a cut that lost money), and
adds a cut by how the bet closed.

## What the history study prints, and how many rules to register

`py scripts/updown_research.py study` ends with a VERDICT. Three things about it:

- **Nominated cells are not that many hypotheses.** Margins 0, 2, 3 and 5 on one entry
  band are nested: every window bet at margin 5 was bet at margin 0, and 73-97% were the
  very same bet. Where the method works at all, dozens of cells are nominated. The study
  prints ONE register command per series, entry band and kind of rule (hold /
  take-profit / candlestick filter) - the baseline margin 3 when it is nominated,
  otherwise the nominated cell with the most first-part bets - and lists the rest as the
  same bets. Register at most those, and fewer if you only want the main question
  answered: every registered rule enlarges, for good, the family all forward rules are
  corrected in.
- **A candlestick cell passes a second test, not just the first.** Where the plain rule
  earns, every filtered copy of it survives the correction, so the correction decides
  nothing for these cells. What decides is the lift gate: among the plain rule's own
  bets, the ones the filter passes must beat the model's odds by more than the rest - on
  the first part of the history, with the interval widened for the number of pattern
  cells asked, and with the same sign on the last part. In simulated histories whose
  patterns were noise by construction, the earlier single 95% interval let 2 pattern
  rules through in 60 studies; the corrected gate let 1 through (240 cells asked). It is a filter against
  luck, not a proof - which is why the forward record decides.
- **Table D's group rows and Table D2 are descriptions.** A dozen intervals and z values
  are printed per series; by luck alone one of them looks "significant" every few
  studies. A D2 row is marked `past the level` only at the level for the number of rows
  printed (z of about 2.5 for two series), and only against the market's price - a z
  against the model's own shrunk odds says nothing about the pattern. The level is a
  guide, not a guarantee: in simulated fair markets a row still passed it in 1 study in
  6 to 1 in 20 (the old "any z of +2" reading: 1 in 3), and on real data a biased market
  mid passes it without the pattern knowing anything. A marked row nominates nothing.

Also: the trader looks every 120 seconds and the history every 60, so a registered rule
takes roughly 55-90% of the bets its history cell took. Expect fewer events than the
window counts in the study. `fetch` writes `data/candles/` and `study` writes
`data/updown_study.json`; both are git-ignored.

## Caveats, plainly

- The series-to-product table (`PRODUCTS`) could not be checked from the development
  machine, which reaches neither Kalshi nor Coinbase. Whether Kalshi lists a given
  15-minute series, whether Coinbase quotes a given product (BNB above all), and whether
  the market payload carries `floor_strike` the way the collector has seen it for BTC and
  ETH can only be confirmed on the host. A series with no open market or no candles
  simply produces no bets (and, for candles, a counted model error).
- The constants are the author's, copied. They were fitted by him on his data; nothing
  here re-fits them.
- An edge that exists on the chart can vanish in the fee, the spread, the fill check and
  the difference between Coinbase and the settlement index. That is the point of testing
  it this way.
- Live money stays off until a forward rule earns EDGE: 100 or more events after
  registration and survival of the false-discovery correction across all forward rules.
