"""Tests for lib/updown_model.py - the friend's "Up or Down" fair odds, the candlestick
filter and the one-minute candle feed.

A forward rule built on this module is judged on what it does after it is named, so a
silent error here would not be found by the record - it would BE the record. The tests
pin the fair-odds arithmetic to numbers worked outside the function, the volatility
recursion to an independent re-statement of the indicator's two lines, every candlestick
pattern to one hand-built example and one near miss, and the property the whole design
leans on: nothing is ever read from a bar that has not closed.
"""
import math
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib import updown_model as um
from lib.updown_model import (PRODUCTS, WARMUP_MIN, CandleCache, closes_of, detect_patterns,
                              fair_up, fetch_candles, is_fresh, pattern_signal, pick_side,
                              sigma_from_closes, too_close)


# ---------------------------------------------------------------------------- constants
def test_constants_are_the_indicators():
    assert (um.A0, um.A1, um.CAP2) == (1.7171, 0.2992, 9.0)
    assert um.AVG_OFF == 2 / 3 and um.ALPHA_FAST == 2 / 16 and um.ALPHA_SLOW == 2 / 241
    assert um.MODEL_VERSION == 1
    assert PRODUCTS == {"KXBTC15M": "BTC-USD", "KXETH15M": "ETH-USD", "KXSOL15M": "SOL-USD",
                        "KXXRP15M": "XRP-USD", "KXDOGE15M": "DOGE-USD", "KXBNB15M": "BNB-USD"}


def test_warmup_docstring_arithmetic():
    """The 13% the WARMUP_MIN note quotes is the seed's real weight after 240 returns."""
    assert WARMUP_MIN == 240
    assert abs((1 - 2 / 241) ** 240 - 0.135) < 0.001
    assert (1 - 2 / 241) ** 1200 < 1e-4


# ---------------------------------------------------------------------------- fair_up
def test_fair_up_hand_vectors():
    """Worked on paper, step by step, with the indicator's literals - not via the module.

    lr = ln(100.5/100) = 0.00498754, sigma 0.001, 12 minutes left, conf 0.9:
      z = 0.00498754 / (0.001 * sqrt(11.33333)) = 1.48152
      slope = 1.7171 + 0.2992 * 2/13 = 1.763131
      s = 0.9 * 1.763131 * 1.48152 = 2.35090 ;  p = 1/(1 + e^-2.35090) = 0.91301
    """
    assert abs(fair_up(math.log(100.5 / 100), 0.001, 12, 0.9) - 0.91301) < 5e-6
    z = 0.004987541511039 / (0.001 * math.sqrt(12 - 0.6666666666666666))
    s = 0.9 * (1.7171 + 0.2992 * 2 / 13) * z
    assert abs(fair_up(math.log(100.5 / 100), 0.001, 12, 0.9) - 1 / (1 + math.exp(-s))) < 1e-12
    # 3 minutes left, below target: slope = 1.7171 + 0.2992*11/13
    s = 0.95 * (1.7171 + 0.2992 * 11 / 13) * (-0.0004 / (0.0008 * math.sqrt(3 - 2 / 3)))
    assert abs(fair_up(-0.0004, 0.0008, 3, 0.95) - 1 / (1 + math.exp(-s))) < 1e-12
    assert abs(fair_up(-0.0004, 0.0008, 3, 0.95) - 0.351449) < 1e-6
    # 1 minute left (the last allowed): slope = A0 + A1 exactly, horizon = 1/3 minute
    s = 0.85 * (1.7171 + 0.2992) * (0.0005 / (0.0012 * math.sqrt(1 / 3)))
    assert abs(fair_up(0.0005, 0.0012, 1, 0.85) - 1 / (1 + math.exp(-s))) < 1e-12
    assert abs(fair_up(0.0005, 0.0012, 1, 0.85) - 0.775018) < 1e-6
    # 14 minutes left: the A1 term vanishes
    s = 1.7171 * (0.001 / (0.002 * math.sqrt(14 - 2 / 3)))
    assert abs(fair_up(0.001, 0.002, 14, 1.0) - 1 / (1 + math.exp(-s))) < 1e-12


def test_fair_up_at_the_money_is_half():
    for tm in (1, 2.5, 7, 12, 14.9):
        assert fair_up(0.0, 0.0011, tm, 0.9) == 0.5


def test_fair_up_symmetry():
    random.seed(3)
    for _ in range(200):
        lr, sg = random.uniform(0, 0.01), random.uniform(1e-4, 5e-3)
        tm, conf = random.uniform(1, 15), random.uniform(0.5, 1.0)
        assert abs(fair_up(lr, sg, tm, conf) + fair_up(-lr, sg, tm, conf) - 1.0) < 1e-12


def test_fair_up_monotone():
    # further above the target -> more likely Up
    ps = [fair_up(lr / 1e4, 0.001, 8, 0.9) for lr in range(-30, 31)]
    assert all(a < b for a, b in zip(ps, ps[1:]))
    # above the target: less time, less volatility, more confidence -> each more sure
    by_time = [fair_up(0.001, 0.001, tm, 0.9) for tm in (14, 12, 9, 6, 3, 1)]
    assert all(a < b for a, b in zip(by_time, by_time[1:]))
    by_vol = [fair_up(0.001, sg, 8, 0.9) for sg in (0.004, 0.002, 0.001, 0.0005)]
    assert all(a < b for a, b in zip(by_vol, by_vol[1:]))
    by_conf = [fair_up(0.001, 0.001, 8, cf) for cf in (0.5, 0.85, 0.9, 0.95, 1.0)]
    assert all(a < b for a, b in zip(by_conf, by_conf[1:]))
    # and conf only ever pulls toward 50%
    assert 0.5 < fair_up(0.001, 0.001, 8, 0.85) < fair_up(0.001, 0.001, 8, 1.0)


def test_fair_up_clamp():
    top = 1 / (1 + math.exp(-30))
    assert fair_up(0.5, 0.0001, 2, 0.95) == top
    assert fair_up(-0.5, 0.0001, 2, 0.95) == 1 / (1 + math.exp(30))
    assert 0.0 < fair_up(-5.0, 1e-9, 1, 1.0) and fair_up(5.0, 1e-9, 1, 1.0) <= 1.0
    # just inside the clamp the answer still moves
    assert fair_up(0.01, 0.001, 8, 0.9) < top


def test_fair_up_refuses_what_it_cannot_price():
    assert fair_up(0.001, 0.001, 0.99, 0.9) is None        # the last minute
    assert fair_up(0.001, 0.001, 0.5, 0.9) is None         # sqrt of a negative, never
    assert fair_up(0.001, 0.001, 0, 0.9) is None
    assert fair_up(0.001, 0.0, 5, 0.9) is None
    assert fair_up(0.001, -0.001, 5, 0.9) is None
    assert fair_up(0.001, None, 5, 0.9) is None
    assert fair_up(None, 0.001, 5, 0.9) is None
    assert fair_up(float("nan"), 0.001, 5, 0.9) is None
    assert fair_up(0.001, float("inf"), 5, 0.9) is None
    assert fair_up(0.001, 0.001, 5, None) is None
    assert fair_up(0.001, 0.001, 1, 0.9) is not None       # exactly 1 minute is allowed


def test_too_close():
    assert too_close(0.00009, 2.9) and too_close(-0.00009, 1)
    assert not too_close(0.0001, 2.9)          # at the threshold: not "under" it
    assert not too_close(0.00009, 3)           # 3 minutes left: not "under" 3
    assert not too_close(0.0, 12)
    assert too_close(None, 2) and too_close(0.001, None)


# ---------------------------------------------------------------------------- pick_side
def test_pick_side_takes_only_a_priced_in_margin():
    side, edge = pick_side(0.70, 0.60, 0.33, 0.03)
    assert side == "yes" and abs(edge - (0.70 - 0.03 - 0.60)) < 1e-12
    side, edge = pick_side(0.30, 0.74, 0.60, 0.03)
    assert side == "no" and abs(edge - (0.70 - 0.03 - 0.60)) < 1e-12
    # cost inside the margin: no bet, on either side
    assert pick_side(0.70, 0.68, 0.33, 0.03) is None
    assert pick_side(0.50, 0.50, 0.50, 0.0) is None        # zero edge is not an edge
    assert pick_side(0.70, 0.71, 0.31, 0.02) is None
    # the margin alone can remove a bet
    assert pick_side(0.70, 0.66, 0.40, 0.03)[0] == "yes"
    assert pick_side(0.70, 0.66, 0.40, 0.05) is None


def test_pick_side_larger_edge_and_missing_quotes():
    # both sides positive (a mis-quoted book): the larger edge wins
    assert pick_side(0.60, 0.50, 0.20, 0.02)[0] == "no"    # .08 vs .18
    assert pick_side(0.60, 0.40, 0.30, 0.02)[0] == "yes"   # .18 vs .08
    # equal edges: the side the model favours
    assert pick_side(0.75, 0.25, 0.25, 0.0) == ("yes", 0.5)
    assert pick_side(0.25, 0.25, 0.25, 0.0) == ("no", 0.5)
    # a side with no ask cannot be picked, however good it looks
    assert pick_side(0.70, None, 0.33, 0.03) is None
    assert pick_side(0.70, 0.60, None, 0.03)[0] == "yes"
    assert pick_side(0.70, 0, 0.33, 0.03) is None
    assert pick_side(None, 0.6, 0.3, 0.03) is None
    assert pick_side(float("nan"), 0.6, 0.3, 0.03) is None
    assert pick_side(1.2, 0.6, 0.3, 0.03) is None


# ---------------------------------------------------------------------------- sigma
def _pine_sigma(closes):
    """The indicator's two lines, re-stated the way Pine runs them: one pass per bar,
    na until the first return. Deliberately not shaped like the module's loop."""
    vf = vs = float("nan")
    for i in range(1, len(closes)):
        r2 = math.log(closes[i] / closes[i - 1]) ** 2
        vf = r2 if math.isnan(vf) else vf + 2 / 16 * ((min(r2, 9.0 * vf) if vf > 0 else r2) - vf)
        vs = r2 if math.isnan(vs) else vs + 2 / 241 * ((min(r2, 9.0 * vs) if vs > 0 else r2) - vs)
    return math.sqrt(0.5 * vf + 0.5 * vs)


def _walk(n, vol=0.0008, seed=11, start=64000.0):
    random.seed(seed)
    out, p = [], start
    for _ in range(n):
        p *= math.exp(random.gauss(0, vol))
        out.append(p)
    return out


def _points(closes, t0=1_700_000_040):
    return [(t0 + 60 * i, c) for i, c in enumerate(closes)]


def _zigzag(n, r=0.001, base=100.0):
    """Closes whose every one-minute log return is +r or -r: r2 is the same each bar."""
    return [base * math.exp(r * (i % 2)) for i in range(n)]


def test_sigma_matches_the_indicator_recursion():
    for seed in (1, 2, 3):
        closes = _walk(1300, seed=seed)
        sig, n = sigma_from_closes(_points(closes))
        assert n == 1299
        assert abs(sig - _pine_sigma(closes)) < 1e-15
        assert 0.0006 < sig < 0.0011           # and it is the volatility that was put in


def test_sigma_first_steps_by_hand():
    """Three returns worked by hand. r2 = a, b, c with b under the cap and c far over."""
    a, b = 0.001 ** 2, 0.002 ** 2              # b = 4a < 9a: enters uncapped
    vf1, vs1 = a + 2 / 16 * (b - a), a + 2 / 241 * (b - a)
    vf2 = vf1 + 2 / 16 * (9 * vf1 - vf1)       # c = (0.05)^2 is capped at 9x each average
    vs2 = vs1 + 2 / 241 * (9 * vs1 - vs1)
    closes = [100.0]
    for r in (0.001, -0.002, 0.05):
        closes.append(closes[-1] * math.exp(r))
    old = um.WARMUP_MIN
    um.WARMUP_MIN = 3
    try:
        sig, n = sigma_from_closes(_points(closes))
    finally:
        um.WARMUP_MIN = old
    assert n == 3 and abs(sig - math.sqrt(0.5 * vf2 + 0.5 * vs2)) < 1e-15


def test_sigma_cap_limits_one_huge_return():
    """One violent minute moves the fast average by at most 2/16 * (9 - 1) * vF (it
    doubles) and the slow one by 2/241 * 8 * vS - not by the return's own size."""
    r = 0.001
    closes = _zigzag(400, r)
    base, _ = sigma_from_closes(_points(closes))
    assert abs(base - r) < 1e-12
    shocked, n = sigma_from_closes(_points(closes + [closes[-1] * math.exp(0.20)]))
    v = r * r
    want = math.sqrt(0.5 * (v + 2 / 16 * 8 * v) + 0.5 * (v + 2 / 241 * 8 * v))
    assert n == 400 and abs(shocked - want) < 1e-12
    uncapped = math.sqrt(0.5 * (v + 2 / 16 * (0.04 - v)) + 0.5 * (v + 2 / 241 * (0.04 - v)))
    assert shocked < uncapped / 30


def test_sigma_zero_average_takes_the_return_uncapped():
    """Pine's `vF > 0 ? min(...) : r2`: from a dead-flat history there is nothing to cap
    against, so the first move enters whole."""
    closes = [100.0] * 300 + [100.0 * math.exp(0.01)]
    sig, n = sigma_from_closes(_points(closes))
    r2 = 0.01 ** 2
    assert n == 300 and abs(sig - math.sqrt(0.5 * 2 / 16 * r2 + 0.5 * 2 / 241 * r2)) < 1e-15
    assert sigma_from_closes(_points([100.0] * 300)) == (0.0, 299)
    assert fair_up(0.001, 0.0, 5, 0.9) is None


def test_sigma_gap_is_not_a_return():
    r = 0.001
    closes = _zigzag(300, r)
    pts = _points(closes)
    last_t = pts[-1][0]
    # ten missing minutes, then the price is 30% higher and carries on zig-zagging there
    after = [(last_t + 600 + 60 * i, 130.0 * math.exp(r * (i % 2))) for i in range(50)]
    sig, n = sigma_from_closes(pts + after)
    assert n == 299 + 49                       # the pair across the hole is not counted
    assert abs(sig - r) < 1e-12                # and the 30% jump never touched sigma
    # the same closes on a clock with no hole DO see the jump (capped) - so the test bites
    sig2, n2 = sigma_from_closes(_points(closes + [c for _, c in after]))
    assert n2 == 349 and sig2 > r * 1.0001


def test_sigma_ignores_duplicates_disorder_and_bad_closes():
    r = 0.001
    pts = _points(_zigzag(300, r))
    assert sigma_from_closes(pts + [pts[-1]])[1] == 299              # duplicate minute
    assert sigma_from_closes(pts + [(pts[-1][0] - 120, 55.0)])[1] == 299   # out of order
    assert sigma_from_closes(pts + [(pts[-1][0] + 30, 55.0)])[1] == 299    # half a minute
    # a bad close breaks the chain on both sides: two returns lost, none invented
    for bad in (None, float("nan"), 0.0, -5.0, "x"):
        broken = list(pts)
        broken[150] = (broken[150][0], bad)
        sig, n = sigma_from_closes(broken)
        assert n == 297 and abs(sig - r) < 1e-12
    assert sigma_from_closes(pts + [("junk",), None, 7])[1] == 299


def test_sigma_warmup_floor():
    closes = _zigzag(WARMUP_MIN + 1)
    sig, n = sigma_from_closes(_points(closes))
    assert n == WARMUP_MIN and sig is not None
    sig, n = sigma_from_closes(_points(closes[:-1]))
    assert n == WARMUP_MIN - 1 and sig is None
    assert sigma_from_closes([]) == (None, 0)
    assert sigma_from_closes(None) == (None, 0)
    assert sigma_from_closes([(0, 100.0)]) == (None, 0)


# ---------------------------------------------------------------------------- candlesticks
# Five bars that slide from a close of 100 to 98 (range 0.7 each, change -2), five that
# climb from 100 to 102, and five that go nowhere. Bars are (o, h, l, c).
DOWN = [(100.5 - i * 0.5, 100.6 - i * 0.5, 99.9 - i * 0.5, 100.0 - i * 0.5) for i in range(5)]
UP = [(99.5 + i * 0.5, 100.1 + i * 0.5, 99.4 + i * 0.5, 100.0 + i * 0.5) for i in range(5)]
FLAT = [(100.0, 100.2, 99.8, 100.0)] * 5

BLACK = (98.0, 98.05, 97.65, 97.7)        # long down bar: body .30 of range .40, mid 97.85
WHITE = (102.0, 102.35, 101.95, 102.3)    # long up bar: body .30 of range .40, mid 102.15
BIG_BLACK = (98.0, 98.05, 97.35, 97.4)    # body .60, mid 97.70
BIG_WHITE = (102.0, 102.65, 101.95, 102.6)   # body .60, mid 102.30

# name -> (direction, bars that make it, the same bars one condition short)
CASES = {
    "hammer": (1, DOWN + [(97.9, 98.0, 97.6, 98.0)],
               DOWN + [(97.9, 98.0, 97.75, 98.0)]),             # lower shadow 1.5x body
    "hanging_man": (-1, UP + [(102.1, 102.2, 101.8, 102.2)],
                    UP + [(102.1, 102.3, 101.8, 102.2)]),       # upper shadow 20% of range
    "inverted_hammer": (1, DOWN + [(97.9, 98.3, 97.9, 98.0)],
                        DOWN + [(97.9, 98.15, 97.9, 98.0)]),    # upper shadow 1.5x body
    "shooting_star": (-1, UP + [(102.1, 102.5, 102.1, 102.2)],
                      UP + [(102.1, 102.5, 102.0, 102.2)]),     # lower shadow 20% of range
    "bullish_engulfing": (1, DOWN + [BLACK, (97.7, 98.2, 97.65, 98.1)],
                          DOWN + [BLACK, (97.7, 98.2, 97.65, 97.95)]),   # closes under open
    "bearish_engulfing": (-1, UP + [WHITE, (102.3, 102.35, 101.8, 101.9)],
                          UP + [WHITE, (102.3, 102.35, 101.8, 102.05)]),
    "piercing_line": (1, DOWN + [BLACK, (97.7, 97.97, 97.68, 97.95)],
                      DOWN + [BLACK, (97.7, 97.97, 97.68, 97.8)]),       # under the midpoint
    "dark_cloud_cover": (-1, UP + [WHITE, (102.3, 102.32, 102.03, 102.05)],
                         UP + [WHITE, (102.3, 102.32, 102.03, 102.2)]),  # over the midpoint
    "bullish_harami": (1, DOWN + [BLACK, (97.8, 97.92, 97.78, 97.9)],
                       DOWN + [BLACK, (97.75, 97.97, 97.73, 97.95)]),    # body 2/3 of first
    "bearish_harami": (-1, UP + [WHITE, (102.2, 102.22, 102.08, 102.1)],
                       UP + [WHITE, (102.25, 102.27, 102.03, 102.05)]),
    "morning_star": (1, DOWN + [BIG_BLACK, (97.4, 97.45, 97.3, 97.35), (97.35, 97.85, 97.33, 97.8)],
                     DOWN + [BIG_BLACK, (97.4, 97.45, 97.3, 97.35), (97.35, 97.65, 97.33, 97.6)]),
    "evening_star": (-1, UP + [BIG_WHITE, (102.6, 102.7, 102.55, 102.65), (102.65, 102.67, 102.15, 102.2)],
                     UP + [BIG_WHITE, (102.6, 102.7, 102.55, 102.65), (102.65, 102.67, 102.35, 102.4)]),
    "three_white_soldiers": (
        1, DOWN + [(98.0, 98.42, 97.98, 98.4), (98.2, 98.72, 98.18, 98.7), (98.5, 99.02, 98.48, 99.0)],
        DOWN + [(98.0, 98.42, 97.98, 98.4), (98.2, 98.72, 98.18, 98.7), (98.75, 99.02, 98.73, 99.0)]),
    "three_black_crows": (
        -1, UP + [(102.0, 102.02, 101.58, 101.6), (101.8, 101.82, 101.28, 101.3), (101.5, 101.52, 100.98, 101.0)],
        UP + [(102.0, 102.02, 101.58, 101.6), (101.8, 101.82, 101.28, 101.3), (101.5, 101.52, 100.7, 101.0)]),    # lower shadow 37% of range
    "doji": (0, [(100.0, 100.2, 99.8, 100.01)],
             [(100.0, 100.2, 99.8, 100.1)]),                    # body 25% of range
}


def test_the_fixture_trends_are_trends():
    assert um._trend([um._bar(b) for b in DOWN] + [None], 1) == -1
    assert um._trend([um._bar(b) for b in UP] + [None], 1) == 1
    assert um._trend([um._bar(b) for b in FLAT] + [None], 1) == 0
    assert um._trend([um._bar(b) for b in DOWN[:4]] + [None], 1) is None


@pytest.mark.parametrize("name", sorted(CASES))
def test_pattern_positive_and_near_miss(name):
    direction, good, miss = CASES[name]
    assert (name, direction) in detect_patterns(good), name
    assert name not in [n for n, _ in detect_patterns(miss)], name


@pytest.mark.parametrize("name", sorted(n for n in CASES if n != "doji"))
def test_pattern_needs_its_prior_trend(name):
    """The same bars with nothing to reverse are not the pattern. Soldiers and crows are
    refused only when the trend already runs their way."""
    direction, good, _ = CASES[name]
    shape = good[5:]
    with_trend = {1: DOWN, -1: UP}[direction]
    against = UP if direction == 1 else DOWN
    def moved(prior):       # put the prior bars where the pattern starts, keep their slope
        d = shape[0][0] - prior[-1][3]
        return [tuple(x + d for x in b) for b in prior]
    names = lambda bars: [n for n, _ in detect_patterns(bars)]
    assert name in names(moved(with_trend) + shape)
    assert name not in names(moved(against) + shape)
    if name in ("three_white_soldiers", "three_black_crows"):
        assert name in names(moved(FLAT) + shape)
    else:
        assert name not in names(moved(FLAT) + shape)
    assert name not in names(shape)                      # no history: trend unknown
    assert name not in names(with_trend[1:] + shape)     # four bars of history: unknown


def test_pattern_second_near_misses():
    """Conditions the first near miss of a pattern does not reach."""
    names = lambda bars: [n for n, _ in detect_patterns(bars)]
    # a bigger body that starts far below and still closes under the first bar's open
    # covers nothing: not an engulfing
    assert "bullish_engulfing" not in names(DOWN + [BLACK, (97.5, 97.97, 97.48, 97.95)])
    assert "bearish_engulfing" not in names(UP + [WHITE, (102.5, 102.52, 102.03, 102.05)])
    # a soldier that gives back a third of its range before the close is not marching
    soldiers = CASES["three_white_soldiers"][1]
    assert "three_white_soldiers" not in names(soldiers[:-1] + [(98.5, 99.3, 98.48, 99.0)])
    # a first bar that is mostly shadow is not the "long" bar a piercing line answers
    assert "piercing_line" not in names(DOWN + [(98.0, 98.3, 97.3, 97.7), (97.7, 97.97, 97.68, 97.95)])
    # a star that is not small, and a star that sits inside the first body
    assert "morning_star" not in names(
        DOWN + [BIG_BLACK, (97.4, 97.45, 97.15, 97.2), (97.2, 97.85, 97.18, 97.8)])
    assert "morning_star" not in names(
        DOWN + [BIG_BLACK, (97.6, 97.65, 97.5, 97.55), (97.55, 97.85, 97.53, 97.8)])


def test_patterns_are_mirror_images():
    """Reflecting every price about a level turns each bullish example into its bearish
    twin - the definitions hold no hidden asymmetry."""
    twins = {"hammer": "shooting_star", "inverted_hammer": "hanging_man",
             "bullish_engulfing": "bearish_engulfing", "piercing_line": "dark_cloud_cover",
             "bullish_harami": "bearish_harami", "morning_star": "evening_star",
             "three_white_soldiers": "three_black_crows"}
    for bull, bear in twins.items():
        flipped = [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in CASES[bull][1]]
        assert (bear, -1) in detect_patterns(flipped), bull
        flipped = [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in CASES[bear][1]]
        assert (bull, 1) in detect_patterns(flipped), bear


def test_doji_details():
    assert detect_patterns([(100.0, 100.0, 100.0, 100.0)]) == []     # no range: not a doji
    assert detect_patterns(DOWN + [(98.0, 98.2, 97.8, 98.0)]) == [("doji", 0)]
    # a doji is never also a hammer, however long its shadow
    assert detect_patterns(DOWN + [(98.0, 98.01, 97.0, 98.01)]) == [("doji", 0)]


def test_bar_shapes_accepted():
    good = CASES["hammer"][1]
    want = [("hammer", 1)]
    assert detect_patterns(good) == want
    assert detect_patterns([list(b) for b in good]) == want
    assert detect_patterns([dict(zip("ohlc", b)) for b in good]) == want
    assert detect_patterns([dict(zip(("open", "high", "low", "close"), b)) for b in good]) == want
    # fetch_candles' own shape: epoch first
    assert detect_patterns([(60 * i,) + b for i, b in enumerate(good)]) == want
    assert detect_patterns(tuple(good)) == want


def test_bad_bars_cost_only_the_patterns_that_need_them():
    good = CASES["hammer"][1]
    for bad in (None, (1, 2, 3), "abcd", (float("nan"), 1, 1, 1), (98, 97, 99, 98),
                (0, 0, 0, 0), {"o": 1}, (98.0, 98.1, None, 98.0), 7):
        assert detect_patterns(good[:-1] + [bad]) == []              # the last bar itself
        broken = list(good)
        broken[2] = bad                                              # one of the trend bars
        assert detect_patterns(broken) == []
        assert detect_patterns([bad] * 3 + good) == [("hammer", 1)]  # older than it reads
    assert detect_patterns([]) == [] and detect_patterns(None) == []
    assert detect_patterns(5) == [] and detect_patterns("nonsense") == []


def test_pattern_signal_direction_and_names():
    assert pattern_signal(CASES["hammer"][1]) == {"dir": 1, "names": ["hammer"]}
    assert pattern_signal(CASES["shooting_star"][1]) == {"dir": -1, "names": ["shooting_star"]}
    assert pattern_signal(DOWN) == {"dir": 0, "names": []}
    assert pattern_signal([]) == {"dir": 0, "names": []}
    assert pattern_signal(None) == {"dir": 0, "names": []}
    # a doji is named but sets no direction, and does not spoil one
    assert pattern_signal([(100.0, 100.2, 99.8, 100.01)]) == {"dir": 0, "names": ["doji"]}
    with_doji = CASES["hammer"][1] + [(98.0, 98.2, 97.8, 98.01)]
    assert pattern_signal(with_doji) == {"dir": 1, "names": ["hammer", "doji"]}


def test_pattern_signal_lookback_window():
    hammer = CASES["hammer"][1]
    quiet = (98.0, 98.3, 97.9, 98.2)                     # an ordinary up bar, no pattern
    assert detect_patterns(hammer + [quiet]) == []
    assert pattern_signal(hammer + [quiet], lookback=1)["dir"] == 0
    assert pattern_signal(hammer + [quiet], lookback=2) == {"dir": 1, "names": ["hammer"]}
    assert pattern_signal(hammer + [quiet, quiet], lookback=3)["dir"] == 1
    assert pattern_signal(hammer + [quiet, quiet, quiet], lookback=3)["dir"] == 0
    assert pattern_signal(hammer, lookback=0)["dir"] == 1            # at least the last bar
    assert pattern_signal(hammer, lookback="x") == {"dir": 0, "names": []}


def test_pattern_signal_mixed_is_no_signal():
    """A bullish pattern on one bar and a bearish one on the next: the filter says
    nothing rather than choose. The case is searched for in random walks, not built."""
    random.seed(5)
    found = False
    for _ in range(4000):
        bars = _random_bars(12)
        a = {d for _, d in detect_patterns(bars[:-1]) if d}
        b = {d for _, d in detect_patterns(bars) if d}
        if a and b and a != b and len(a | b) == 2:
            assert pattern_signal(bars, lookback=2)["dir"] == 0
            assert pattern_signal(bars, lookback=1)["dir"] == b.pop()
            found = True
            break
    assert found, "no mixed case generated - widen the search"


def _random_bars(n, seed=None, start=100.0):
    """A chained random walk of 1-minute bars: each opens at the prior close (as crypto
    does), with shadows and the occasional dead-flat minute."""
    rnd = random.Random(seed) if seed is not None else random
    out, c = [], start
    for _ in range(n):
        o = c
        c = o if rnd.random() < 0.05 else o * math.exp(rnd.gauss(0, 0.002))
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.001)) * (rnd.random() < 0.7))
        l = min(o, c) * (1 - abs(rnd.gauss(0, 0.001)) * (rnd.random() < 0.7))
        out.append((o, h, l, c))
    return out


def test_no_lookahead():
    """What was reported at a bar never changes when later bars arrive, whatever they
    hold; and nothing older than the 8 bars a pattern can read matters either."""
    bars = _random_bars(400, seed=21)
    at = {k: detect_patterns(bars[:k]) for k in range(1, len(bars) + 1)}
    assert sum(1 for v in at.values() if v) > 30           # the walk does produce patterns
    assert len({n for v in at.values() for n, _ in v}) >= 8
    rnd = random.Random(8)
    for k in range(1, len(bars) + 1, 7):
        future = [_random_bars(5, seed=k), [None] * 5, [(1e9, 2e9, 1.0, 1e9)] * 5][k % 3]
        longer = bars[:k] + future
        assert detect_patterns(longer[:k]) == at[k]
        # pattern_signal over the longer list still sees exactly what each cut reported
        sig = pattern_signal(longer, lookback=len(future) + 1)
        for name, _ in at[k]:
            assert name in sig["names"]
        # only the last 8 bars are read: garbage before them changes nothing
        junk = [(rnd.uniform(1, 500),) * 4 for _ in range(k)]
        assert detect_patterns(junk[:max(0, k - 8)] + bars[max(0, k - 8):k]) == at[k]
    # the reported set at the final bar is the union of the per-cut reports, in order
    n = len(bars)
    names = []
    for k in (n - 2, n - 1, n):
        names += [x for x, _ in at[k] if x not in names]
    assert pattern_signal(bars, lookback=3)["names"] == names


def test_last_bar_change_never_alters_an_earlier_report():
    """The still-moving last bar can only change its own report."""
    bars = _random_bars(120, seed=4)
    before = [detect_patterns(bars[:k]) for k in range(1, len(bars))]
    for last in ((1.0, 1e6, 0.5, 2.0), None, bars[-1]):
        mutated = bars[:-1] + [last]
        assert [detect_patterns(mutated[:k]) for k in range(1, len(mutated))] == before


def test_fuzz_never_raises():
    rnd = random.Random(99)
    junk = [None, float("nan"), float("inf"), -1.0, 0.0, "x", "", [], {}, (), True,
            {"o": 1, "h": None}, (1, 2), (1, 2, 3, 4, 5, 6, 7), b"bytes", object()]

    def bar():
        roll = rnd.random()
        if roll < 0.15:
            return rnd.choice(junk)
        if roll < 0.25:
            v = rnd.uniform(0.0001, 1e6)
            return (v, v, v, v)                           # zero range
        if roll < 0.35:
            return tuple(rnd.choice([rnd.uniform(-5, 200), None, float("nan")])
                         for _ in range(rnd.choice([4, 5])))
        o = rnd.uniform(1, 200)
        c = o * math.exp(rnd.gauss(0, 0.01))
        row = (o, max(o, c) + abs(rnd.gauss(0, 0.5)), max(1e-9, min(o, c) - abs(rnd.gauss(0, 0.5))), c)
        return dict(zip("ohlc", row)) if roll < 0.5 else row

    directions = set()
    for _ in range(3000):
        bars = [bar() for _ in range(rnd.randint(0, 14))]
        got = detect_patterns(bars)
        assert isinstance(got, list)
        for name, d in got:
            assert isinstance(name, str) and d in (1, -1, 0)
            directions.add(d)
        sig = pattern_signal(bars, lookback=rnd.randint(-1, 6))
        assert sig["dir"] in (1, -1, 0) and isinstance(sig["names"], list)
    assert directions == {1, -1, 0}                       # the fuzz does reach every branch
    for whole in junk + [5, 2.5, "bars", {"a": 1}]:
        assert detect_patterns(whole) == [] or isinstance(detect_patterns(whole), list)
        assert pattern_signal(whole)["dir"] in (1, -1, 0)


# ---------------------------------------------------------------------------- candle feed
class FakeCoinbase:
    """One candle a minute up to and including the minute that holds `now` (the forming
    one), served the way Coinbase serves them: [time, low, high, open, close, volume],
    newest first, at most 300, start/end inclusive."""

    def __init__(self, now, missing=()):
        self.now = now
        self.missing = set(missing)
        self.calls = []
        self.fail = 0
        self.tweak = {}

    def _row(self, t):
        if t in self.tweak:
            return self.tweak[t]
        c = 100.0 + (t // 60) % 7
        o = 100.0 + (t // 60 - 1) % 7
        return [t, min(o, c) - 0.5, max(o, c) + 0.5, o, c, 12.5]

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if self.fail:
            self.fail -= 1
            raise RuntimeError("503 from the fake")
        p = params or {}
        newest = int(self.now) // 60 * 60
        if "start" in p or "end" in p:
            parse = lambda s: int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
                                  .replace(tzinfo=timezone.utc).timestamp())
            lo, hi = parse(p["start"]), min(parse(p["end"]), newest)
            assert (parse(p["end"]) - lo) // 60 + 1 <= 300, "Coinbase rejects a wider span"
        else:
            lo, hi = newest - 299 * 60, newest
        return [self._row(t) for t in range(hi, lo - 1, -60) if t not in self.missing]


NOW = 1_700_000_000 // 60 * 60 + 37            # 37 s into a minute


def test_fetch_candles_shape_and_order():
    cb = FakeCoinbase(NOW)
    bars = fetch_candles("BTC-USD", cb.get)
    url, params = cb.calls[0]
    assert url == "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    assert params == {"granularity": 60}
    assert len(bars) == 300
    assert [b[0] for b in bars] == sorted(b[0] for b in bars)
    assert bars[-1][0] == NOW // 60 * 60
    t, o, h, l, c = bars[-1]
    row = cb._row(t)                             # [time, low, high, open, close, volume]
    assert (o, h, l, c) == (row[3], row[2], row[1], row[4])
    assert h >= max(o, c) and l <= min(o, c)


def test_fetch_candles_start_end():
    cb = FakeCoinbase(NOW)
    end = NOW // 60 * 60 - 600
    bars = fetch_candles("ETH-USD", cb.get, start=end - 540, end=end)
    assert cb.calls[0][1] == {"granularity": 60, "start": um._iso(end - 540), "end": um._iso(end)}
    assert um._iso(0) == "1970-01-01T00:00:00Z" and um._iso("2026-01-01T00:00:00Z") == "2026-01-01T00:00:00Z"
    assert [b[0] for b in bars] == list(range(end - 540, end + 1, 60))


def test_fetch_candles_drops_malformed_and_dedups():
    rows = [
        [180, 9, 12, 10, 11, 1],
        [120, 8, 11, 9, 10, 1],
        [120, 1, 2, 1, 2, 1],                # a second row for the same minute: first wins
        [60, 8, 11, 9, None, 1],             # no close
        [240, 8, 11, 9],                     # too short
        "nonsense", None, 7, {"time": 300},
        [300, 12, 8, 9, 10, 1],              # low above high
        [360, 9, 10, 9.5, 11, 1],            # close above the high
        [420, 0, 10, 5, 6, 1],               # a zero price
        [450, 8, 11, 9, 10, 1],              # not on a minute boundary
        ["x", 8, 11, 9, 10, 1],
        [float("nan"), 8, 11, 9, 10, 1],
        [480, "8", "11", "9", "10", "1"],    # numeric strings are numbers
        [540, 8, 11, 9, float("inf"), 1],
    ]
    bars = fetch_candles("BTC-USD", lambda url, params: rows)
    assert bars == [(120, 9.0, 11.0, 8.0, 10.0), (180, 10.0, 12.0, 9.0, 11.0),
                    (480, 9.0, 11.0, 8.0, 10.0)]
    assert fetch_candles("BTC-USD", lambda url, params: {"message": "NotFound"}) == []
    assert fetch_candles("BTC-USD", lambda url, params: None) == []
    assert fetch_candles("BTC-USD", lambda url, params: []) == []
    with pytest.raises(RuntimeError):
        fetch_candles("BTC-USD", _boom)


def _boom(url, params=None):
    raise RuntimeError("no network")


def test_cache_first_call_pages_back_then_one_request_a_cycle():
    cb = FakeCoinbase(NOW)
    cache = CandleCache()
    bars = cache.update("BTC-USD", cb.get, NOW)
    assert len(cb.calls) == 4 and cache.requests == 4
    assert all("start" in p and "end" in p for _, p in cb.calls)
    # 4 x 300 minutes, less the one still forming
    assert len(bars) == 1199
    epochs = [b[0] for b in bars]
    assert epochs == list(range(epochs[0], epochs[0] + 60 * 1199, 60))   # no hole, no overlap
    assert epochs[-1] == NOW // 60 * 60 - 60
    # enough for a settled volatility, straight away
    sig, n = sigma_from_closes(closes_of(bars))
    assert n == 1198 and sig is not None and sig > 0

    cb.now = NOW + 120
    bars2 = cache.update("BTC-USD", cb.get, cb.now)
    assert len(cb.calls) == 5 and cb.calls[-1][1] == {"granularity": 60}
    assert [b[0] for b in bars2] == epochs + [epochs[-1] + 60, epochs[-1] + 120]
    assert cache.bars("BTC-USD") == bars2
    assert cache.bars("ETH-USD") == []


def test_cache_never_returns_the_forming_minute():
    minute = NOW // 60 * 60
    for now in (minute, minute + 1, minute + 37, minute + 59, minute + 59.9):
        cb = FakeCoinbase(now)
        bars = CandleCache().update("BTC-USD", cb.get, now)
        assert bars[-1][0] == minute - 60
        assert all(b[0] + 60 <= now for b in bars)
    # the instant it closes, it is a closed bar
    cb = FakeCoinbase(minute + 60)
    cache = CandleCache()
    assert cache.update("BTC-USD", cb.get, minute + 60)[-1][0] == minute
    # a later cycle never lets it in either, and a feed that runs ahead of our clock
    # cannot push a future bar through
    cb.now = minute + 60 + 200
    bars = cache.update("BTC-USD", cb.get, minute + 60 + 45)
    assert bars[-1][0] == minute
    assert is_fresh(bars, minute + 60 + 45) and not is_fresh(bars, minute + 60 + 181)
    assert not is_fresh([], minute)


def test_cache_merge_replaces_and_trims():
    cb = FakeCoinbase(NOW)
    cache = CandleCache(keep=500)
    bars = cache.update("BTC-USD", cb.get, NOW)
    assert len(bars) == 500 and bars[-1][0] == NOW // 60 * 60 - 60
    # Coinbase restates a closed minute: the newer answer replaces the stored one
    t = bars[-1][0]
    cb.tweak[t] = [t, 50.0, 60.0, 55.0, 58.0, 1.0]
    cb.now = NOW + 60
    bars = cache.update("BTC-USD", cb.get, cb.now)
    assert len(bars) == 500
    assert bars[-2] == (t, 55.0, 60.0, 50.0, 58.0) and bars[-1][0] == t + 60
    assert [b[0] for b in bars] == sorted({b[0] for b in bars})


def test_cache_keeps_products_apart():
    cb = FakeCoinbase(NOW)
    cache = CandleCache()
    cache.update("BTC-USD", cb.get, NOW)
    cache.update("ETH-USD", cb.get, NOW)
    assert len(cb.calls) == 8
    assert "ETH-USD" in cb.calls[-1][0] and "BTC-USD" in cb.calls[0][0]
    cache.update("BTC-USD", cb.get, NOW + 60)
    assert len(cb.calls) == 9


def test_cache_failure_is_counted_and_bars_are_kept():
    cb = FakeCoinbase(NOW)
    cache = CandleCache()
    held = cache.update("BTC-USD", cb.get, NOW)
    cb.now, cb.fail = NOW + 600, 2
    assert cache.update("BTC-USD", cb.get, cb.now) == held          # no raise, nothing lost
    assert cache.update("BTC-USD", cb.get, cb.now) == held
    assert cache.errors["BTC-USD"] == 2 and cache.error_streak["BTC-USD"] == 2
    assert "503" in cache.last_error["BTC-USD"]
    assert not is_fresh(held, cb.now)                               # and it reads as stale
    bars = cache.update("BTC-USD", cb.get, cb.now)
    assert cache.error_streak["BTC-USD"] == 0 and cache.errors["BTC-USD"] == 2
    assert bars[-1][0] == cb.now // 60 * 60 - 60 and is_fresh(bars, cb.now)


def test_cache_retries_a_backfill_that_failed_part_way():
    cb = FakeCoinbase(NOW)
    cache = CandleCache()
    real_get, state = cb.get, {"n": 0}

    def flaky(url, params=None):
        state["n"] += 1
        if state["n"] == 3:
            raise RuntimeError("timeout")
        return real_get(url, params)

    part = cache.update("BTC-USD", flaky, NOW)
    assert len(part) == 599 and cache.errors["BTC-USD"] == 1
    assert sigma_from_closes(closes_of(part))[1] == 598
    cb.now = NOW + 60
    full = cache.update("BTC-USD", flaky, cb.now)                 # pages back again
    assert len(full) == 1199 and all("start" in p for _, p in cb.calls)
    cb.now = NOW + 120
    cache.update("BTC-USD", flaky, cb.now)
    assert cb.calls[-1][1] == {"granularity": 60}                   # then back to one page


def test_cache_pages_back_again_after_a_long_sleep():
    cb = FakeCoinbase(NOW)
    cache = CandleCache()
    cache.update("BTC-USD", cb.get, NOW)
    cb.now = NOW + 400 * 60                     # asleep for longer than one page covers
    before = len(cb.calls)
    bars = cache.update("BTC-USD", cb.get, cb.now)
    assert len(cb.calls) - before == 4
    epochs = [b[0] for b in bars]
    assert len(bars) == 1500 and epochs == list(range(epochs[0], epochs[0] + 60 * 1500, 60))


def test_cache_missing_minutes_stay_missing():
    """Coinbase omits a minute nothing traded in. The cache does not invent it, and the
    volatility does not count the pair across it."""
    minute = NOW // 60 * 60
    gone = {minute - 60 * k for k in (10, 11, 12, 500)}
    cb = FakeCoinbase(NOW, missing=gone)
    bars = CandleCache().update("BTC-USD", cb.get, NOW)
    assert len(bars) == 1199 - 4 and not gone & {b[0] for b in bars}
    assert sigma_from_closes(closes_of(bars))[1] == 1198 - 4 - 2


def test_cache_empty_product_is_just_empty():
    cache = CandleCache()
    assert cache.update("BNB-USD", lambda url, params: {"message": "NotFound"}, NOW) == []
    assert cache.update("BNB-USD", _boom, NOW) == []
    assert cache.errors["BNB-USD"] == 1


def test_selftest_passes(capsys):
    assert um.selftest() == 0
    assert "OK" in capsys.readouterr().out
