"""updown_model - fair odds and candlestick filters for 15-minute crypto "Up or Down".

WHAT THIS IS. A friend of the owner wrote a TradingView indicator that prices Kalshi's
15-minute crypto "Up or Down" markets: from the distance between the live price and the
window's target, the recent per-minute volatility and the minutes left, it states the
probability that the window ends Up, and says a side is worth taking only when the app's
price is better than that probability by a margin. This module is the exact port of that
arithmetic, plus the two pieces the owner asked to test beside it (textbook candlestick
patterns as an entry filter) and the one-minute candle feed both need. It decides nothing
and trades nothing: a paper trader calls it, and a pre-registered forward rule is the only
thing that can say whether any of it has an edge.

THIS IS A TEST, EXPECTED RESULT UNKNOWN. The indicator's own notes say the app's prices
usually already reflect these odds. So the constants below are the author's, copied, and
are never tuned here: a constant changed to make history look better is a new hypothesis
and needs a new rule name. MODEL_VERSION is stamped on entries so a later change to this
file can never be mixed into an earlier rule's record.

THE FAIR-ODDS CORE (ported line for line; the names are the indicator's):
    r2  = ln(close / close[1])^2                      consecutive one-minute bars
    vF  = fast average of r2, alpha 2/16              each new r2 capped at CAP2 * vF
    vS  = slow average of r2, alpha 2/241             each new r2 capped at CAP2 * vS
    sig = sqrt(0.5*vF + 0.5*vS)                       volatility per minute
    z   = lr / (sig * sqrt(tm - AVG_OFF))             lr = ln(price / target)
    s   = clamp(conf * (A0 + A1*(14 - tm)/13) * z, -30, 30)
    p   = 1 / (1 + exp(-s))                           probability the window ends Up
  AVG_OFF is two thirds of a minute because the result is not the last price but the
  AVERAGE price over the window's last 60 seconds, which has less variance than a point
  price; A0/A1 are the author's fitted slope (the model gets steeper as time runs out);
  `conf` shrinks the whole thing toward 50% (the author uses 0.95 on BNB and "around
  0.85-0.9" on BTC and ETH); the cap stops one violent minute from owning the estimate.
  A side is worth taking only when its all-in cost per contract (ask + fee) is at most
  p_side - margin (the author: 2 points on BNB, "at least 3" on BTC and ETH). The
  indicator checks at 12 minutes left, makes no pick in the last minute, and calls the
  market "too close" when under 3 minutes remain and the price is within 0.01% of the
  target. Those numbers are a RULE's parameters and belong in the rule registry, not here.

THE TARGET. Kalshi's rule: target = the average price over the 60 s before the window,
result = the same average over the window's last 60 s, Up (YES) wins when result >=
target. The chart can only approximate that target; Kalshi publishes it as the market's
floor_strike, so callers pass floor_strike and nothing here estimates it.

CANDLESTICK PATTERNS (Nison's textbook set, on one-minute bars). Each pattern below is
written with its exact numeric thresholds, because "a long lower shadow" is not testable
and "at least twice the body" is. Two honest departures from the book:
  * GAPS ARE RELAXED. The book's two- and three-bar patterns were defined on daily bars,
    where a session opens away from the last close. Crypto trades around the clock, so a
    one-minute bar opens where the last one closed and a true gap almost never happens:
    taken literally, piercing lines, dark clouds and stars would simply never fire. Every
    "gaps below/above" condition is therefore read as "opens at or beyond the prior
    close". That makes these a TEST of the book's claims on this market - not an
    assumption that the claims hold - and a pattern that fires here is weaker evidence
    than the daily-chart original.
  * NO CONFIRMATION BAR. The book asks for the next session to confirm some patterns
    (the hanging man above all). A 15-minute market has no time for that; a pattern is
    reported on the bar that completes it and judged, forward, as it stands.
  Reversal patterns need something to reverse. The PRIOR TREND is taken from the 5 bars
  immediately BEFORE the pattern's first bar: change = last of those closes minus the
  first; it is an uptrend when change >= TREND_MIN (0.5) x the average high-low range of
  those 5 bars, a downtrend when change <= minus that, otherwise flat. No bar of the
  pattern itself, and no bar after it, is ever read.

NO LOOKAHEAD, BY CONSTRUCTION. detect_patterns reads only the last few bars it is given
and reports only patterns that COMPLETE ON THE LAST ONE. The caller passes closed bars
(CandleCache never returns the minute still forming), so a pattern cannot be seen before
the bar that makes it has closed.

  A PATTERN IS DRAWN ON CONSECUTIVE MINUTES ONLY. Bars that carry their time (the feed's
  (epoch, o, h, l, c)) are read as neighbours only when they are exactly 60 s apart: five
  falling bars, an hour's hole, then a hammer is not a hammer after a decline, it is two
  unrelated pieces of chart. The bars before a hole are not read at all, so a pattern or
  a prior trend that would have to reach across one is simply not reported.

  THRESHOLDS ARE COMPARED WITH A TOLERANCE, NOT IN RAW FLOATS. Prices sit on a tick grid,
  so bars land EXACTLY on a threshold all the time (a 1-tick body in a 10-tick range is
  the 10% of a doji), and in binary floating point 1.1382 - 1.1381 is not the same number
  as 0.1 x (1.1387 - 1.1377). Compared raw, the same shape was a doji at three price
  levels in four and not at the fourth. Every comparison below therefore treats two
  quantities closer than _TOL (one part in 10^12) of the price as EQUAL: thousands of
  times more than float noise, thousands of times less than a tenth of any real tick.

THE CANDLE FEED. Volatility comes from Coinbase one-minute candles; price is Coinbase
spot. Network code takes an injectable `get(url, params) -> parsed JSON` and is tested
with fakes: the dev sandbox cannot reach Coinbase, the owner runs the real thing on the
host. Coinbase omits a minute in which nothing traded and returns nothing for an outage,
so the bars are not guaranteed consecutive - sigma_from_closes says what it does about
that.

    py lib/updown_model.py selftest
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

MODEL_VERSION = 1

# ---------------------------------------------------------------------------- products
# Kalshi 15-minute series -> the Coinbase product whose spot and candles price it.
# WHICH OF THESE EXIST CAN ONLY BE SEEN ON THE HOST: the sandbox reaches neither venue, so
# this table is a statement of intent, not a verified listing. Kalshi may not list a
# series, and Coinbase may not quote a product (BNB above all), on a given day. A caller
# must treat "no open market" and "no candles" as a skipped series, never as an error to
# work around, and must never substitute another venue's price without a new rule name.
PRODUCTS = {
    "KXBTC15M": "BTC-USD",
    "KXETH15M": "ETH-USD",
    "KXSOL15M": "SOL-USD",
    "KXXRP15M": "XRP-USD",
    "KXDOGE15M": "DOGE-USD",
    "KXBNB15M": "BNB-USD",
}

# ---------------------------------------------------------------------------- fair odds
A0 = 1.7171            # slope at 14 minutes left
A1 = 0.2992            # extra slope gained by 1 minute left
CAP2 = 9.0             # a new squared return counts as at most 9x the running average
AVG_OFF = 2.0 / 3.0    # minutes removed for the 60 s settlement average
ALPHA_FAST = 2.0 / 16.0
ALPHA_SLOW = 2.0 / 241.0
S_CLAMP = 30.0
BAR_SECONDS = 60
TOO_CLOSE_TM = 3.0     # "too close" applies under this many minutes left ...
TOO_CLOSE_LR = 0.0001  # ... when |ln(price/target)| is under this (0.01%)

WARMUP_MIN = 1000
"""Fewest one-minute returns before sigma_from_closes will state a volatility.

This is the indicator's own warm-up (1000 bars), kept, not shortened. The slow average
(alpha 2/241) is SEEDED with the first squared return, uncapped - there is nothing yet to
cap it against - and forgets that seed only geometrically: after 240 returns it still
carries (1 - 2/241)^240 = 13.5% of the weight, after 1000 it carries 0.02%. A floor of
240 was tried first and measured: on random histories the volatility from the last 241
bars was off by up to +-40% against the full-history one (3x with fat tails), which moves
the stated probability by 2.5 points at the 95th percentile and 4-8 at the worst - the
size of the margin a rule is asking for. At 1000 the largest difference seen was 0.03
points. So below 1000 returns the answer is None: no price, no bet, a counted reason.
CandleCache backfills 1200 minutes (1198 returns when none is missing), so a liquid
product clears the floor on the first cycle. sigma_from_closes also returns the number of
returns it used, and every entry stamps it.
"""


def _num(x) -> float | None:
    """A finite float, or None. bool is refused: True is not a price."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def sigma_from_closes(points) -> tuple[float | None, int]:
    """Per-minute volatility from one-minute closes -> (sigma, n_returns).

    `points` is [(epoch_seconds, close), ...] oldest first. The fast and slow averages of
    the squared log return are run exactly as the indicator runs them: the first return
    seeds both, every later one is capped at CAP2 x the average it is entering (when that
    average is positive) and blended in.

    ONLY CONSECUTIVE MINUTES MAKE A RETURN. Two bars that are not exactly 60 s apart - a
    minute Coinbase omitted, an outage, a duplicate, a bad close - contribute nothing: the
    move across a ten-minute hole is not a one-minute return, and counting it as one would
    inflate the volatility exactly when the data is worst. The averages simply carry on
    with the next valid pair. (The chart the indicator runs on does the opposite - it
    treats neighbouring bars as neighbours whatever the clock says. On a liquid product
    the two agree; where they differ this is the defensible reading.)

    sigma is None with fewer than WARMUP_MIN returns. n_returns is always the true count.
    """
    v_fast = v_slow = None
    n = 0
    prev_t = prev_c = None
    try:
        rows = list(points or [])
    except TypeError:
        return None, 0
    for row in rows:
        try:
            t, c = _num(row[0]), _num(row[1])
        except (TypeError, IndexError, KeyError):
            t = c = None
        if t is None or c is None or c <= 0:
            prev_t = prev_c = None          # a bad bar breaks the chain on both sides
            continue
        if prev_t is not None and t - prev_t == BAR_SECONDS:
            r2 = math.log(c / prev_c) ** 2
            if v_fast is None:
                v_fast = v_slow = r2
            else:
                v_fast += ALPHA_FAST * ((min(r2, CAP2 * v_fast) if v_fast > 0 else r2) - v_fast)
                v_slow += ALPHA_SLOW * ((min(r2, CAP2 * v_slow) if v_slow > 0 else r2) - v_slow)
            n += 1
        prev_t, prev_c = t, c
    if n < WARMUP_MIN or v_fast is None:
        return None, n
    return math.sqrt(0.5 * v_fast + 0.5 * v_slow), n


def closes_of(bars) -> list[tuple[int, float]]:
    """[(epoch, o, h, l, c)] -> [(epoch, close)], the shape sigma_from_closes takes."""
    return [(b[0], b[4]) for b in bars]


def fair_up(lr, sigma, tm, conf) -> float | None:
    """Probability the window ends Up, exactly as the indicator computes it.

    lr = ln(price / target); sigma = volatility per minute; tm = minutes left; conf =
    the rule's shrink toward 50%. Returns None - never a guess - when the inputs cannot
    price the market: tm < 1 (the indicator makes no pick in the last minute, and below
    two thirds of a minute the square root has no real value), sigma not positive (a flat
    or unwarmed history), or anything missing or non-finite. None rather than an exception
    because a trader's cycle meets these cases every window and must count them, not die.
    """
    lr, sigma, tm, conf = _num(lr), _num(sigma), _num(tm), _num(conf)
    if lr is None or sigma is None or tm is None or conf is None:
        return None
    if tm < 1 or sigma <= 0:
        return None
    z = lr / (sigma * math.sqrt(tm - AVG_OFF))
    s = conf * (A0 + A1 * (14 - tm) / 13) * z
    s = max(-S_CLAMP, min(S_CLAMP, s))
    return 1.0 / (1.0 + math.exp(-s))


def too_close(lr, tm) -> bool:
    """The indicator's "too close to call": under 3 minutes left and the price within
    0.01% of the target. A missing input is too close - it cannot be shown otherwise."""
    lr, tm = _num(lr), _num(tm)
    if lr is None or tm is None:
        return True
    return tm < TOO_CLOSE_TM and abs(lr) < TOO_CLOSE_LR


def pick_side(p_up, yes_cost, no_cost, margin):
    """The side worth taking, as ("yes"|"no", edge), or None when neither is.

    cost = ask + fee PER CONTRACT, all-in, in dollars (0..1); edge = p_side - margin -
    cost, where p_yes = p_up and p_no = 1 - p_up. This is the indicator's test (payout >=
    1 / (p_side - margin)) rearranged, with the fee the indicator leaves to the reader put
    inside the cost. The side with the larger edge is returned, and only when that edge is
    strictly positive: an edge of exactly zero is break-even by the model's own numbers,
    and a paper bet that can at best prove nothing is not worth an event. A side with no
    cost (no ask) cannot be taken. Equal positive edges - only possible on a crossed or
    mis-quoted book - go to the side the model favours, then to "yes".

    margin is a PROBABILITY, 0 <= margin < 0.5 (0.03 = 3 points). Anything else - a
    margin typed in points, a negative one that would turn the test into a subsidy - is
    refused with None rather than obeyed: the caller validates the unit too, and this is
    the second lock. (Where p_side - margin - cost is zero on paper, floating point puts
    it a hair either side; which side is not something a rule may depend on.)
    """
    p_up, margin = _num(p_up), _num(margin)
    if p_up is None or margin is None or not 0.0 <= p_up <= 1.0:
        return None
    if not 0.0 <= margin < 0.5:
        return None                 # 3 means 300 points, not 3: refuse, never guess a unit
    best = None
    for side, p_side, cost in (("yes", p_up, _num(yes_cost)), ("no", 1.0 - p_up, _num(no_cost))):
        if cost is None or cost <= 0:
            continue
        edge = p_side - margin - cost
        if edge <= 0:
            continue
        if best is None or (edge, p_side) > (best[1], best[2]):
            best = (side, edge, p_side)
    return (best[0], best[1]) if best else None


# ---------------------------------------------------------------------------- candlesticks
DOJI_BODY = 0.10       # body at most 10% of the bar's range = no real body
SHADOW_MULT = 2.0      # the long shadow of a hammer/star: at least 2x the body
SHADOW_SMALL = 0.10    # its other shadow: at most 10% of the range
LONG_BODY = 0.50       # a "long" real body: at least half the bar's range
STAR_BODY = 0.30       # a star's body: at most 30% of the first bar's body
HARAMI_BODY = 0.50     # a harami's inside body: at most half the body that holds it
SOLDIER_WICK = 0.25    # a soldier closes near its high: upper shadow <= 25% of range
TREND_BARS = 5
TREND_MIN = 0.5        # trend = |close change over the 5 prior bars| >= 0.5 x mean range
_NEED = TREND_BARS + 3  # the most bars any pattern reads: 3 of its own + the trend
_TOL = 1e-12           # two quantities closer than this x the price are the same quantity


def _epoch_of(b) -> float | None:
    """The time a bar carries, or None when it carries none: the first field of a
    sequence of 5 or more ((epoch, o, h, l, c, ...)), or a dict's "t" / "time". A bare
    (o, h, l, c) has no time and cannot be checked for a hole."""
    try:
        if isinstance(b, dict):
            return _num(b.get("t") if b.get("t") is not None else b.get("time"))
        if isinstance(b, (str, bytes)):
            return None
        seq = list(b)
        return _num(seq[0]) if len(seq) >= 5 else None
    except (TypeError, ValueError, AttributeError):
        return None


def _adjacent(a, b) -> bool:
    """May bar b be read as the minute after bar a? Yes when they are exactly 60 s apart,
    and yes when either carries no time (nothing can be checked, and the caller vouches
    for the order). No when both carry a time and it says otherwise."""
    ta, tb = _epoch_of(a), _epoch_of(b)
    return ta is None or tb is None or tb - ta == BAR_SECONDS


def _run_tail(tail: list) -> list:
    """The bars at the END of `tail` that are consecutive minutes: everything before the
    last hole is dropped, so no pattern and no prior trend can be drawn across it."""
    for i in range(len(tail) - 1, 0, -1):
        if not _adjacent(tail[i - 1], tail[i]):
            return tail[i:]
    return tail


def _bar(b):
    """One bar as (o, h, l, c), or None when it is not a usable bar.

    Accepted: a dict with o/h/l/c or open/high/low/close; a 4-sequence (o, h, l, c); a
    longer sequence in fetch_candles' shape (epoch, o, h, l, c, ...). Unusable - and so
    unable to be part of any pattern: a missing, non-finite or non-positive price, a high
    below the body or a low above it.
    """
    try:
        if isinstance(b, dict):
            vals = [b.get(s) if b.get(s) is not None else b.get(k)
                    for s, k in (("o", "open"), ("h", "high"), ("l", "low"), ("c", "close"))]
        elif isinstance(b, (str, bytes)):
            return None
        else:
            seq = list(b)
            vals = seq[:4] if len(seq) == 4 else seq[1:5]
        if len(vals) != 4:
            return None
        o, h, l, c = (_num(v) for v in vals)
    except (TypeError, ValueError, AttributeError):
        return None
    if None in (o, h, l, c) or min(o, h, l, c) <= 0:
        return None
    if h < max(o, c) or l > min(o, c):
        return None
    return o, h, l, c


def _trend(norm: list, k: int, tol: float = 0.0):
    """Trend of the 5 bars before the last k: +1 up, -1 down, 0 flat, None unknown.

    change = close of the 5th minus close of the 1st; it is a trend only when it is at
    least TREND_MIN x the mean high-low range of those bars. Unknown (too few bars, or a
    bad one among them) is not "flat": a pattern that needs a trend does not fire on it.
    `tol`: quantities this close are equal (see _TOL).
    """
    prior = norm[-(k + TREND_BARS):-k]
    if len(prior) != TREND_BARS or any(p is None for p in prior):
        return None
    avg = sum(p[1] - p[2] for p in prior) / TREND_BARS
    if avg <= 0:
        return 0
    change = prior[-1][3] - prior[0][3]
    if change >= TREND_MIN * avg - tol:
        return 1
    if change <= -TREND_MIN * avg + tol:
        return -1
    return 0


def _shape(b):
    """(range, body, upper shadow, lower shadow) of a bar."""
    o, h, l, c = b
    return h - l, abs(c - o), h - max(o, c), min(o, c) - l


def _long_body(b, tol: float = 0.0) -> bool:
    rng, body, _, _ = _shape(b)
    return rng > 0 and body >= LONG_BODY * rng - tol


def detect_patterns(bars) -> list[tuple[str, int]]:
    """Patterns COMPLETING ON THE LAST BAR -> [(name, direction)], +1 bullish, -1 bearish,
    0 neutral. Bars are oldest first and must all be closed. Reads at most the last 8
    bars and nothing after the last one; too few bars, or a bad bar where a pattern needs
    a good one, means that pattern is not reported. Bars that carry a time are read only
    back to the last hole (two neighbours not exactly 60 s apart), so nothing is drawn
    across missing minutes. "At least" and "at most" hold at equality at every price
    level (see _TOL in the module docstring). Never raises.

    One bar (o, h, l, c; body = |c - o|, range = h - l):
      doji              range > 0 and body <= 10% of range. Neutral; no trend needed.
                        (A bar with no range at all is a minute nothing happened in, not
                        a doji.)
      hammer            after a DOWNtrend: body > 10% of range (not a doji), lower shadow
                        >= 2x body, upper shadow <= 10% of range. Colour ignored. Bullish.
      hanging_man       the same bar after an UPtrend. Bearish.
      inverted_hammer   after a DOWNtrend: body > 10% of range, upper shadow >= 2x body,
                        lower shadow <= 10% of range. Bullish.
      shooting_star     the same bar after an UPtrend. Bearish.
    Two bars (trend from the 5 bars before the first):
      bullish_engulfing after a DOWNtrend: a down bar, then an up bar that opens at or
                        below its close, closes at or above its open, with a strictly
                        larger body. bearish_engulfing is the mirror after an UPtrend.
      piercing_line     after a DOWNtrend: a long down bar (body >= 50% of its range),
                        then an up bar opening at or below its close and closing above
                        the midpoint of its body but below its open. Bullish.
      dark_cloud_cover  the mirror after an UPtrend: long up bar, then a down bar opening
                        at or above its close, closing below the body's midpoint but
                        above its open. Bearish.
      bullish_harami    after a DOWNtrend: a long down bar, then a bar of either colour
                        whose body lies inside the first body and is at most half its
                        size - and which HAS a range: a bar with none is a minute nothing
                        traded in, not an inside day (a doji with a range does count: the
                        book's harami cross). bearish_harami is the mirror (long up bar)
                        after an UPtrend.
    Three bars (trend from the 5 bars before the first):
      morning_star      after a DOWNtrend: a long down bar; a star (a bar with a range)
                        whose body is at most 30% of the first body and sits at or below
                        the first close; an up bar closing above the midpoint of the
                        first body. Bullish.
      evening_star      the mirror after an UPtrend. Bearish.
      three_white_soldiers  NOT after an uptrend (down or flat - the book wants them at a
                        low or after a base): three up bars, each with body >= 50% of its
                        range and upper shadow <= 25% of it, each closing higher than the
                        last and opening inside the previous body. Bullish.
      three_black_crows the mirror, NOT after a downtrend: three down bars, lower shadow
                        <= 25% of range, each closing lower, opening inside the previous
                        body. Bearish.
    """
    try:
        tail = list(bars[-_NEED:])
    except (TypeError, KeyError, IndexError):
        try:
            tail = list(bars or [])[-_NEED:]
        except TypeError:
            return []
    tail = _run_tail(tail)
    norm = [_bar(b) for b in tail]
    if not norm or norm[-1] is None:
        return []
    tol = _TOL * max(b[1] for b in norm if b is not None)

    def le(a, b) -> bool:              # a <= b, equal when within tol
        return a <= b + tol

    def lt(a, b) -> bool:              # a < b, and not merely by float noise
        return a < b - tol

    out: list[tuple[str, int]] = []
    b1 = norm[-1]
    o, h, l, c = b1
    rng, body, upper, lower = _shape(b1)
    is_doji = rng > 0 and le(body, DOJI_BODY * rng)

    # ---- one bar
    if is_doji:
        out.append(("doji", 0))
    t1 = _trend(norm, 1, tol)
    if rng > 0 and not is_doji and t1 in (1, -1):
        if le(SHADOW_MULT * body, lower) and le(upper, SHADOW_SMALL * rng):
            out.append(("hammer", 1) if t1 == -1 else ("hanging_man", -1))
        if le(SHADOW_MULT * body, upper) and le(lower, SHADOW_SMALL * rng):
            out.append(("inverted_hammer", 1) if t1 == -1 else ("shooting_star", -1))

    # ---- two bars
    b2 = norm[-2] if len(norm) >= 2 else None
    t2 = _trend(norm, 2, tol)
    if b2 is not None and t2 in (1, -1):
        po, _, _, pc = b2
        pbody = abs(pc - po)
        pmid = (po + pc) / 2.0
        if t2 == -1 and pc < po:                       # prior bar down, in a downtrend
            if c > o and le(o, pc) and le(po, c) and lt(pbody, body):
                out.append(("bullish_engulfing", 1))
            if _long_body(b2, tol):
                if c > o and le(o, pc) and lt(pmid, c) and lt(c, po):
                    out.append(("piercing_line", 1))
                if (rng > 0 and le(max(o, c), po) and le(pc, min(o, c))
                        and le(body, HARAMI_BODY * pbody)):
                    out.append(("bullish_harami", 1))
        if t2 == 1 and pc > po:                        # prior bar up, in an uptrend
            if c < o and le(pc, o) and le(c, po) and lt(pbody, body):
                out.append(("bearish_engulfing", -1))
            if _long_body(b2, tol):
                if c < o and le(pc, o) and lt(po, c) and lt(c, pmid):
                    out.append(("dark_cloud_cover", -1))
                if (rng > 0 and le(max(o, c), pc) and le(po, min(o, c))
                        and le(body, HARAMI_BODY * pbody)):
                    out.append(("bearish_harami", -1))

    # ---- three bars
    b3 = norm[-3] if len(norm) >= 3 else None
    t3 = _trend(norm, 3, tol)
    if b2 is not None and b3 is not None and t3 is not None:
        ao, _, _, ac = b3
        so, sh, sl, sc = b2
        abody, amid = abs(ac - ao), (ao + ac) / 2.0
        star_small = sh > sl and le(abs(sc - so), STAR_BODY * abody)
        if t3 == -1 and ac < ao and _long_body(b3, tol):
            if star_small and le(max(so, sc), ac) and c > o and lt(amid, c):
                out.append(("morning_star", 1))
        if t3 == 1 and ac > ao and _long_body(b3, tol):
            if star_small and le(ac, min(so, sc)) and c < o and lt(c, amid):
                out.append(("evening_star", -1))
        trio = (b3, b2, b1)
        if t3 in (-1, 0) and all(
                x[3] > x[0] and _long_body(x, tol)
                and le(_shape(x)[2], SOLDIER_WICK * _shape(x)[0]) for x in trio):
            if all(q[3] > p[3] and le(p[0], q[0]) and le(q[0], p[3])
                   for p, q in zip(trio, trio[1:])):
                out.append(("three_white_soldiers", 1))
        if t3 in (1, 0) and all(
                x[3] < x[0] and _long_body(x, tol)
                and le(_shape(x)[3], SOLDIER_WICK * _shape(x)[0]) for x in trio):
            if all(q[3] < p[3] and le(p[3], q[0]) and le(q[0], p[0])
                   for p, q in zip(trio, trio[1:])):
                out.append(("three_black_crows", -1))
    return out


def pattern_signal(bars, lookback: int = 3) -> dict:
    """The filter a rule reads: {"dir": +1 | -1 | 0, "names": [...]}.

    Collects the patterns completing on any of the last `lookback` CLOSED bars (a pattern
    one or two minutes old is still the current picture at a 15-minute horizon). dir is +1
    when every directional pattern found is bullish, -1 when every one is bearish, and 0
    when there are none or they disagree - a mixed picture is no signal, and guessing
    which pattern "wins" would be a tunable. Neutral patterns (doji) are named but never
    set a direction. names are oldest bar first, without repeats. Never raises.

    The look back stops at a hole: when bars carry their time, a bar that is not the
    minute before its neighbour is not "one or two minutes old" - it may be an hour old -
    and neither it nor anything before it is read (detect_patterns applies the same rule
    inside each pattern). The history study reads its candles the same way, so the
    forward rule and the history that nominated it use one definition.
    """
    try:
        seq = list(bars or [])
        look = max(1, int(lookback))
    except (TypeError, ValueError):
        return {"dir": 0, "names": []}
    names: list[str] = []
    dirs = set()
    depth = min(1, len(seq))
    while depth < min(look, len(seq)) and _adjacent(seq[-depth - 1], seq[-depth]):
        depth += 1
    for back in range(depth - 1, -1, -1):
        for name, d in detect_patterns(seq[:len(seq) - back]):
            if name not in names:
                names.append(name)
            if d:
                dirs.add(d)
    return {"dir": dirs.pop() if len(dirs) == 1 else 0, "names": names}


# ---------------------------------------------------------------------------- candle feed
COINBASE_CANDLES = "https://api.exchange.coinbase.com/products/{product}/candles"
PAGE_BARS = 300          # Coinbase returns at most 300 candles per call
BACKFILL_PAGES = 4       # 4 x 300 = 1200 minutes: the slow average fully settled


class NotCandles(ValueError):
    """Coinbase answered, but not with candles: an error object ({"message": "Public rate
    limit exceeded"}) delivered with HTTP 200, or a newest page with no usable row in it.
    It is a FAILED request, not "no trades": read as an empty page it left the cache a
    quarter full, marked as backfilled, with no error counted."""


def _iso(ts) -> str:
    """Epoch seconds -> the ISO-8601 UTC stamp Coinbase takes; a string passes through."""
    if isinstance(ts, str):
        return ts
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_candles(product: str, get, start=None, end=None) -> list[tuple]:
    """One page of Coinbase one-minute candles -> [(epoch, o, h, l, c)], oldest first.

    `get(url, params)` returns parsed JSON (the house fetcher; a fake in tests). Coinbase
    answers newest first with rows [time, low, high, open, close, volume] - note the
    order, which is not OHLC - and at most 300 of them; with no start/end it returns the
    newest 300. start/end are epoch seconds or ISO strings.

    The result is sorted, one bar per minute (the first row seen for a minute wins), and a
    malformed row costs only itself: wrong shape, a non-number, a non-positive price, a
    high below the low or outside the body, a time not on a minute boundary. An answer
    that is not a list at all (an error object) raises NotCandles: it is a request that
    failed, however politely. A failed request raises - whether to carry on is the
    caller's decision (CandleCache counts it and keeps what it has).
    """
    params = {"granularity": BAR_SECONDS}
    if start is not None:
        params["start"] = _iso(start)
    if end is not None:
        params["end"] = _iso(end)
    rows = get(COINBASE_CANDLES.format(product=product), params)
    if not isinstance(rows, (list, tuple)):
        raise NotCandles(f"not a list of candles: {str(rows)[:120]}")
    seen: dict[int, tuple] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        t = _num(row[0])
        if t is None or t <= 0 or t != int(t) or int(t) % BAR_SECONDS:
            continue
        bar = _bar((row[3], row[2], row[1], row[4]))       # -> o, h, l, c
        if bar is None:
            continue
        seen.setdefault(int(t), (int(t),) + bar)
    return [seen[t] for t in sorted(seen)]


def is_fresh(bars, now_ts, max_lag_s: int = 180) -> bool:
    """True when the newest closed bar ended within max_lag_s of now. A cache that could
    not be refreshed still returns what it holds; this is how a caller refuses to price a
    market off a volatility that stopped updating."""
    if not bars:
        return False
    return now_ts - (bars[-1][0] + BAR_SECONDS) <= max_lag_s


class CandleCache:
    """Closed one-minute bars per product, kept current with one small request a cycle.

    update(product, get, now_ts) returns the closed bars, oldest first:
      * the FIRST call for a product pages back BACKFILL_PAGES x 300 minutes (4 requests),
        so the slow volatility average is settled from the first cycle;
      * LATER calls fetch only the newest page and merge it in (a re-fetched minute
        replaces the stored one). If the cache has fallen more than a page behind - the
        machine slept - or an earlier backfill failed part-way, it pages back again
        rather than leave a hole it could have filled;
      * a backfill counts as DONE only when the bars now held make at least WARMUP_MIN
        one-minute returns. Pages that came back empty leave the cache too short to
        price anything; calling that "backfilled" meant it was never asked for again.
        Until it is long enough the 4 pages are re-asked every call (a product so thinly
        traded that 20 hours hold under 1000 consecutive-minute returns is re-asked for
        good and never priced - which is the right answer for it);
      * the NEWEST page must hold at least one candle. A live product always has one, so
        an empty or all-malformed newest page is counted as a failed request;
      * the minute still forming is NEVER returned or stored: a bar is closed only when
        its epoch + 60 <= now_ts. A forming bar's close is not a close, and a pattern
        read off it would be a pattern that may not exist a few seconds later;
      * at most `keep` bars are held per product, oldest dropped.
    A failed request never raises out of update: it is counted (errors, error_streak,
    last_error per product) and the bars already held are returned - alive must never read
    as current, so callers check is_fresh() before pricing anything.
    """

    def __init__(self, keep: int = 1500):
        self.keep = int(keep)
        self._bars: dict[str, dict[int, tuple]] = {}
        self._backfilled: set[str] = set()
        self.requests = 0
        self.errors: dict[str, int] = {}
        self.error_streak: dict[str, int] = {}
        self.last_error: dict[str, str] = {}

    def bars(self, product: str) -> list[tuple]:
        store = self._bars.get(product, {})
        return [store[t] for t in sorted(store)]

    def _merge(self, product: str, rows, now_ts) -> None:
        store = self._bars.setdefault(product, {})
        for row in rows:
            if row[0] + BAR_SECONDS <= now_ts:
                store[row[0]] = row
        for t in sorted(store)[:-self.keep] if len(store) > self.keep else ():
            del store[t]

    def update(self, product: str, get, now_ts) -> list[tuple]:
        store = self._bars.setdefault(product, {})
        span = (PAGE_BARS - 1) * BAR_SECONDS     # 299 intervals = 300 candles, inclusive
        behind = bool(store) and max(store) < now_ts - span
        try:
            if product in self._backfilled and not behind:
                self.requests += 1
                rows = fetch_candles(product, get)
                if not rows:
                    raise NotCandles("the newest page held no usable candle")
                self._merge(product, rows, now_ts)
            else:
                end = int(now_ts) // BAR_SECONDS * BAR_SECONDS
                for page in range(BACKFILL_PAGES):
                    self.requests += 1
                    rows = fetch_candles(product, get, end - span, end)
                    if page == 0 and not rows:
                        raise NotCandles("the newest page held no usable candle")
                    self._merge(product, rows, now_ts)
                    end -= span + BAR_SECONDS
                if sigma_from_closes(closes_of(self.bars(product)))[1] >= WARMUP_MIN:
                    self._backfilled.add(product)
            self.error_streak[product] = 0
        except Exception as e:                   # counted, never hidden; bars held are kept
            self.errors[product] = self.errors.get(product, 0) + 1
            self.error_streak[product] = self.error_streak.get(product, 0) + 1
            self.last_error[product] = f"{type(e).__name__}: {e}"[:200]
        return self.bars(product)


# ---------------------------------------------------------------------------- selftest
def selftest() -> int:
    """Offline checks of the arithmetic a silent error would hurt most."""
    # at the money the model has no opinion, whatever the clock and the shrink say
    assert fair_up(0.0, 0.001, 12, 0.9) == 0.5
    # hand: lr .001, sigma .001, tm 14 -> z = 1/sqrt(13.3333) ; s = A0 * z ; conf 1
    s = 1.7171 * (0.001 / (0.001 * math.sqrt(14 - 2 / 3)))
    assert abs(fair_up(0.001, 0.001, 14, 1.0) - 1 / (1 + math.exp(-s))) < 1e-12
    assert fair_up(0.001, 0.001, 0.5, 0.9) is None and fair_up(0.001, 0.0, 5, 0.9) is None
    assert abs(fair_up(0.002, 0.001, 5, 0.9) + fair_up(-0.002, 0.001, 5, 0.9) - 1) < 1e-12
    assert too_close(0.00005, 2) and not too_close(0.00005, 3) and not too_close(0.001, 2)
    side, edge = pick_side(0.70, 0.60, 0.33, 0.03)
    assert side == "yes" and abs(edge - 0.07) < 1e-12
    assert pick_side(0.70, 0.68, 0.33, 0.03) is None
    # a ten-minute hole is not a one-minute return
    pts = [(60 * i, 100.0) for i in range(300)] + [(60 * 310, 150.0)]
    assert sigma_from_closes(pts) == (None, 299)          # under the 1000-return warm-up
    pts = [(60 * i, 100.0) for i in range(1001)] + [(60 * 1011, 150.0)]
    sig, n = sigma_from_closes(pts)
    assert n == 1000 and sig == 0.0 and WARMUP_MIN == 1000
    # a hammer after a slide; the same bar with no slide before it is nothing
    down = [(100 - i * 0.5 + 0.5, 100 - i * 0.5 + 0.6, 100 - i * 0.5 - 0.1, 100 - i * 0.5)
            for i in range(5)]
    hammer = (97.9, 98.0, 97.6, 98.0)
    assert ("hammer", 1) in detect_patterns(down + [hammer])
    assert detect_patterns([hammer]) == [] and detect_patterns([]) == []
    assert pattern_signal(down + [hammer])["dir"] == 1
    # ... and the same bars with an hour missing before the hammer are not a hammer
    timed = [(60 * i,) + b for i, b in enumerate(down)]
    assert ("hammer", 1) in detect_patterns(timed + [(300,) + hammer])
    assert detect_patterns(timed + [(3900,) + hammer]) == []
    # a bar exactly ON a threshold reads the same at every price level (1-tick body in a
    # 10-tick range is a doji; raw floats said so at only some levels)
    assert all(("doji", 0) in detect_patterns([(k / 1e4, (k + 6) / 1e4, (k - 4) / 1e4,
                                                (k + 1) / 1e4)]) for k in range(5000, 30000, 7))
    assert pick_side(0.9, 0.5, 0.5, 3) is None and pick_side(0.9, 0.5, 0.5, -0.5) is None
    # the feed: Coinbase's column order, newest first, forming minute withheld
    def fake_get(url, params):
        assert "BTC-USD" in url and params["granularity"] == 60
        return [[120, 9, 12, 10, 11, 1], [60, 8, 11, 9, 10, 1], ["bad"], [60, 1, 1, 1, 1, 1]]
    assert fetch_candles("BTC-USD", fake_get) == [(60, 9.0, 11.0, 8.0, 10.0),
                                                  (120, 10.0, 12.0, 9.0, 11.0)]
    cache = CandleCache()
    assert cache.update("BTC-USD", fake_get, 170) == [(60, 9.0, 11.0, 8.0, 10.0)]
    assert "BTC-USD" not in cache._backfilled             # one bar is not a backfill
    cache.update("BTC-USD", lambda url, params: {"message": "rate limit"}, 170)
    assert cache.error_streak["BTC-USD"] == 1             # an error object is an error
    assert set(PRODUCTS) >= {"KXBTC15M", "KXETH15M"} and MODEL_VERSION == 1
    print("updown_model selftest: OK")
    return 0


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["selftest"]:
        raise SystemExit(selftest())
    print(__doc__)
