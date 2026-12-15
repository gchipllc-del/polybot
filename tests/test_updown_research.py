"""Tests for scripts/updown_research.py - the history study of the "Up or Down" method.

The study's output is a list of variants the owner may register as forward paper rules,
so the ways it could mislead are the things tested here: finding an edge that is not
there (a fair market must nominate nothing, run after run), missing one that is (a
market that lags the price must be found), reading the future (everything after a moment
is perturbed and no decision up to it may move), and getting the money wrong (the fee of
a real 10-contract order, the two fees and the observed bid of a take-profit exit).
"""
import bisect
import copy
import gzip
import json
import math
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import updown_model as um  # noqa: E402
import updown_research as ur  # noqa: E402
from updown_research import Candles, Obs  # noqa: E402

S = "KXBTC15M"
P = "BTC-USD"


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _study(rows, bars):
    windows, counters = ur.build_windows(rows)
    return ur.Study(windows, {P: Candles(bars)}), counters


@pytest.fixture(scope="module")
def stale_world():
    return ur.make_world(11, n_windows=600, mode="stale")


@pytest.fixture(scope="module")
def stale(stale_world):
    rows, bars = stale_world
    return ur.run_study(rows, {P: Candles(bars)}, n_boot=100)


@pytest.fixture(scope="module")
def small_world():
    return ur.make_world(5, n_windows=60, mode="stale")


# ---------------------------------------------------------------------------- the design
def test_design_is_the_briefs_and_conf_is_never_selectable(stale):
    assert ur.CONF == 0.875 and ur.CONF_SENS == (0.85, 0.90)
    assert ur.BANDS == ((11, 13), (9, 11), (7, 9), (5, 7), (3, 5), (1, 3))
    assert ur.MARGINS == (0, 2, 3, 5) and ur.TP_GAINS == (0.05, 0.10, 0.15, 0.20)
    assert ur.CONTRACTS == 10 and ur.BASE_BAND == (11, 13) and ur.BASE_MARGIN == 3
    # the sensitivity confs are printed, never tested: every cell is at 0.875
    assert {c["conf"] for c in stale["cells"]} == {0.875}
    b = [c for c in stale["cells"] if c["table"] == "B"]
    c = [c for c in stale["cells"] if c["table"] == "C"]
    assert len(b) == 24 and len(c) == 96
    assert [x["pattern"] for x in stale["cells"] if x["table"] == "D"] == [
        "agree", "no_conflict"]
    import sleeve_paper as sp
    if hasattr(sp, "UPDOWN_PATTERNS"):       # the filters the trader can register
        assert set(ur.PATTERN_RULES) <= set(sp.UPDOWN_PATTERNS)
    assert all(x["first"]["n"] >= ur.MIN_CELL for x in stale["cells"] if x["testable"])
    assert stale["cells_defined"] == len(stale["cells"])
    assert stale["cells_tested"] == sum(1 for x in stale["cells"] if x["testable"])


def test_a_cell_is_a_test_only_with_thirty_first_part_windows(small_world):
    rows, bars = small_world                   # 60 windows: 40 on the first part
    out = ur.run_study(rows, {P: Candles(bars)}, n_boot=10)
    hold = [c for c in out["cells"] if c["table"] != "C"]
    few = [c for c in hold if 0 < c["first"]["n"] < ur.MIN_CELL]
    enough = [c for c in hold if c["first"]["n"] >= ur.MIN_CELL]
    assert few and enough
    assert not any(c["testable"] or c["survives"] or c["nominated"] for c in few)
    assert all(c["testable"] for c in enough)
    assert out["cells_tested"] == sum(1 for c in out["cells"] if c["testable"])
    # the warning says what is true: cells ARE tested here, on very little
    warn = next(w for w in out["warnings"] if "only 60 windows" in w)
    assert "40 on the first part, 20 on the last" in warn and "rests on very little" in warn
    assert not any("too few for any cell to be tested" in w for w in out["warnings"])


# ---------------------------------------------------------------------------- money
def test_fee_is_the_real_ten_lot_fee_rounded_up_per_order():
    # 0.07 * 10 * .5 * .5 = 17.5c -> 18c for the order, 1.8c a contract
    assert ur.fee_pc(0.50) == pytest.approx(0.018)
    # 0.07 * 10 * .9 * .1 = 6.3c -> 7c
    assert ur.fee_pc(0.90) == pytest.approx(0.007)
    # 0.07 * 10 * .2 * .8 = 11.2c -> 12c
    assert ur.fee_pc(0.20) == pytest.approx(0.012)


def _entry(side="yes", ask=0.50, i=0):
    return {"event": "E", "close": 100, "side": side, "ask": ask, "p_side": 0.6,
            "gated": True, "i": i}


def test_hold_trade_accounting():
    win, loss = ur.hold_trade(_entry(), "yes"), ur.hold_trade(_entry(), "no")
    assert win["won"] and win["pnl"] == pytest.approx(10 * 0.50 - 0.18)
    assert not loss["won"] and loss["pnl"] == pytest.approx(-10 * 0.50 - 0.18)
    assert win["pnl_pc"] == pytest.approx(0.482) and win["fee_pc"] == pytest.approx(0.018)
    no = ur.hold_trade(_entry("no", 0.30), "no")
    assert no["won"] and no["pnl"] == pytest.approx(10 * 0.70 - 0.15)   # 14.7c -> 15c
    # the shape forward_stats calls house-shaped, so the exact test is the one used
    import sleeve_paper as sp
    assert sp._house_shaped(win) and sp._house_shaped(loss) and sp._house_shaped(no)


def _o(ts, yb, ya, dy=None, dn=None):
    return Obs(ts, 10.0, yb, ya, 1.0, 1.0, dy, dn)


def test_take_profit_sells_at_the_observed_bid_and_pays_both_fees():
    obs = [_o(0, 0.48, 0.50), _o(60, 0.55, 0.57), _o(120, 0.62, 0.64), _o(180, 0.90, 0.92)]
    t = ur.tp_trade(_entry(), "no", obs, 0.10)
    # +12c x 10 - 18c entry fee - ceil(0.07*10*.62*.38*100 = 16.49) = 17c exit fee
    assert t["pnl"] == pytest.approx(1.20 - 0.18 - 0.17)
    assert t["exit"] == {"bid": 0.62, "checked": False} and t["won"]
    # the result no longer matters once it has exited
    assert ur.tp_trade(_entry(), "yes", obs, 0.10)["pnl"] == pytest.approx(t["pnl"])
    # +5c triggers a minute earlier, at 55c: 10 * 5c - 18c - ceil(17.325) 18c
    assert ur.tp_trade(_entry(), "no", obs, 0.05)["pnl"] == pytest.approx(0.50 - 0.18 - 0.18)
    # exactly entry + gain is enough
    assert ur.tp_exit(obs, 0, "yes", 0.50, 0.12)[1] == 0.62
    # never reached: exactly the held trade
    held = ur.tp_trade(_entry(), "no", obs[:3], 0.20)
    assert held["exit"] is None and held["pnl"] == pytest.approx(-5.18)


def test_take_profit_never_reads_the_entry_row_or_earlier():
    obs = [_o(0, 0.95, 0.97), _o(60, 0.48, 0.50), _o(120, 0.52, 0.54)]
    assert ur.tp_exit(obs, 1, "yes", 0.50, 0.10) is None
    assert ur.tp_exit(obs, 2, "yes", 0.50, 0.01) is None


def test_take_profit_on_no_uses_one_minus_yes_ask():
    obs = [_o(0, 0.58, 0.60), _o(60, 0.40, 0.45), _o(120, 0.28, 0.30)]
    # bought NO at 1 - 0.58 = 0.42; NO bid is 0.55 at +60 s, 0.70 at +120 s
    assert ur.tp_exit(obs, 0, "no", 0.42, 0.10)[:2] == (1, 0.55)
    assert ur.tp_exit(obs, 0, "no", 0.42, 0.20)[:2] == (2, 0.70)


def test_take_profit_needs_the_size_when_a_book_was_recorded():
    # selling YES meets the resting YES bids: the depth a NO buyer would lift (depth_no)
    thin = [_o(0, 0.48, 0.50), _o(60, 0.62, 0.64, dy=500, dn=3), _o(120, 0.61, 0.63, 500, 40)]
    j, bid, checked = ur.tp_exit(thin, 0, "yes", 0.50, 0.10)
    assert (j, bid, checked) == (2, 0.61, True)
    # held NO looks at the other side's depth
    thin_no = [_o(0, 0.48, 0.50), _o(60, 0.30, 0.32, dy=3, dn=500), _o(120, 0.30, 0.32, 40, 0)]
    assert ur.tp_exit(thin_no, 0, "no", 0.52, 0.10)[0] == 2
    # a row with no usable quote is passed over, not treated as a bid of zero or one
    bad = [_o(0, 0.48, 0.50), _o(60, None, 0.64), _o(120, 0.64, 0.64), _o(180, 0.66, 0.68)]
    assert ur.tp_exit(bad, 0, "yes", 0.50, 0.10)[0] == 3


def test_depth_from_a_recorded_book_is_size_at_the_price_not_a_tick_through():
    close = 1_780_000_200
    row = {"t": "obs", "ts": _iso(close - 600), "series": S, "ticker": "T",
           "strike": 100.0, "close_ts": _iso(close), "yes_bid": 0.48, "yes_ask": 0.50,
           "spot": 100.0,
           # NO bids: 7 at 50c (= the YES ask), 100 at 49c (a tick through).
           # YES bids: 9 at 48c (= the NO ask of 52c), 100 at 47c.
           "book": {"yes": [[48, 9], [47, 100]], "no": [[50, 7], [49, 100]]}}
    windows, c = ur.build_windows([row])
    o = windows[(S, close)].markets["T"][0]
    assert (o.depth_yes, o.depth_no) == (7.0, 9.0) and c["with_book"] == 1
    # an unrecognisable book is "no book", not an empty one
    windows, c = ur.build_windows([dict(row, book={"weird": 1})])
    o = windows[(S, close)].markets["T"][0]
    assert o.depth_yes is None and o.depth_no is None and c["with_book"] == 0


# ---------------------------------------------------------------------------- candles
def _walk(n, seed=1, t0=1_700_000_040, sigma=0.0007):
    rng = random.Random(seed)
    px, bars = 100.0, []
    for i in range(n):
        o = px
        px = o * math.exp(sigma * rng.gauss(0, 1))
        bars.append((t0 + 60 * i, o, max(o, px) * 1.0001, min(o, px) * 0.9999, px))
    return bars


def test_sigma_lookup_is_updown_models_own_number():
    bars = _walk(2000, seed=3)
    del bars[700:705]                      # a hole: those returns must not be counted
    cs = Candles(bars)
    rng = random.Random(0)
    for _ in range(40):
        i = rng.randrange(1300, len(bars))     # past the 1000-return warm-up, hole in view
        ts = bars[i][0] + 60 + rng.random() * 59
        got, n = cs.sigma_at(ts)
        whole, _ = um.sigma_from_closes(um.closes_of(bars[:i + 1]))
        assert got == pytest.approx(whole, rel=1e-12)
        last, n_last = um.sigma_from_closes(um.closes_of(bars[max(0, i + 1 - 1200):i + 1]))
        assert got == pytest.approx(last, rel=2e-3)     # the live cache's 1200-bar view
        assert n <= ur.SIGMA_BARS - 1 and abs(n - n_last) <= 5


def test_sigma_reads_only_closed_candles():
    bars = _walk(600)
    cs = Candles(bars)
    last = bars[-1][0]
    assert cs.index_at(last + 59.9) == len(bars) - 2      # the last bar is still forming
    assert cs.index_at(last + 60) == len(bars) - 1
    assert cs.index_at(bars[0][0] + 30) == -1
    # sigma just before the last bar closes equals sigma without that bar at all
    assert cs.sigma_at(last + 59)[0] == Candles(bars[:-1]).sigma_at(last + 59)[0]


def test_sigma_refuses_a_stale_or_unwarmed_history():
    bars = _walk(1300)
    cs = Candles(bars)
    end = bars[-1][0] + 60
    assert cs.sigma_at(end + 180)[0] is not None
    assert cs.sigma_at(end + 181) == (None, 0)             # the feed stopped: no price
    assert Candles(bars[:200]).sigma_at(bars[199][0] + 60)[0] is None    # 199 returns
    # the indicator's own 1000-bar warm-up, the same floor the trader prices under
    assert um.WARMUP_MIN == 1000
    assert Candles(bars[:1000]).sigma_at(bars[999][0] + 60) == (None, 999)
    sig, n = Candles(bars[:1001]).sigma_at(bars[1000][0] + 60)
    assert n == 1000 and sig == um.sigma_from_closes(um.closes_of(bars[:1001]))[0]
    assert Candles([]).sigma_at(1e9) == (None, 0)
    # after a long hole the count restarts: 100 fresh bars are not a warm-up
    late = [(t + 5000 * 60, o, h, l, c) for t, o, h, l, c in _walk(100, seed=9)]
    late = [(t - t % 60 + 0, o, h, l, c) for t, o, h, l, c in late]
    late = [(bars[-1][0] + 2000 * 60 + 60 * k, o, h, l, c)
            for k, (_, o, h, l, c) in enumerate(late)]
    sig, n = Candles(bars + late).sigma_at(late[-1][0] + 60)
    assert sig is None and n == 99


def test_candles_drop_bad_rows_and_keep_one_bar_a_minute():
    good = _walk(5)
    junk = [("x", 1, 1, 1, 1), (good[0][0] + 7, 1, 1, 1, 1), (good[1][0], 5, 4, 6, 5),
            (good[1][0], -1, 1, 1, 1), None, (good[2][0],)]
    cs = Candles(junk + good + [good[3]])
    assert cs.bars == good


def test_pattern_signal_matches_updown_model_and_never_crosses_a_hole():
    bars = _walk(400, seed=4, sigma=0.002)
    cs = Candles(bars)
    seen = 0
    for i in range(20, len(bars)):
        ts = bars[i][0] + 65
        want = um.pattern_signal(bars[:i + 1], 3)
        got = cs.signal_at(ts)
        assert (got["dir"], got["names"]) == (want["dir"], want["names"])
        seen += bool(want["names"])
    assert seen > 20                                       # the comparison saw patterns
    # a hammer after a slide - then the same bars with a minute missing before the hammer
    t0 = 1_700_000_040
    down = [(t0 + 60 * i, 100 - i * 0.5 + 0.5, 100 - i * 0.5 + 0.6, 100 - i * 0.5 - 0.1,
             100 - i * 0.5) for i in range(5)]
    hammer = (97.9, 98.0, 97.6, 98.0)
    whole = Candles(down + [(t0 + 300,) + hammer])
    assert "hammer" in whole.signal_at(t0 + 365)["names"]
    holed = Candles(down + [(t0 + 360,) + hammer])
    assert holed.signal_at(t0 + 425)["names"] == []
    assert whole.signal_at(t0 + 359)["names"] == []        # the hammer bar has not closed
    assert whole.signal_at(t0 + 360 + 181) == {"dir": 0, "names": [], "pairs": []}


def test_history_and_trader_read_candles_with_holes_the_same_way():
    """The study refused a pattern across a missing minute; updown_model.pattern_signal -
    what the forward rule reads - did not. One definition now: on a history full of
    holes, every moment's signal is the same from both."""
    bars = _walk(900, seed=6, sigma=0.002)
    rng = random.Random(2)
    holed = [b for b in bars if rng.random() > 0.08]       # about one minute in 12 missing
    assert len(holed) < len(bars) - 40
    cs = Candles(holed)
    seen = across = 0
    for i in range(10, len(holed)):
        want = um.pattern_signal(holed[:i + 1], 3)
        got = cs.signal_at(holed[i][0] + 65)
        assert (got["dir"], got["names"]) == (want["dir"], want["names"]), i
        seen += bool(want["names"])
        across += holed[i][0] - holed[i - 1][0] != 60
    assert seen > 30 and across > 40


def test_pattern_ok():
    bull = {"dir": 1, "names": ["hammer"], "pairs": [("hammer", 1)]}
    mixed = {"dir": 0, "names": ["hammer", "doji", "shooting_star"],
             "pairs": [("hammer", 1), ("doji", 0), ("shooting_star", -1)]}
    none = {"dir": 0, "names": [], "pairs": []}
    assert ur.pattern_ok(None, none, "yes")
    assert ur.pattern_ok("agree", bull, "yes") and not ur.pattern_ok("agree", bull, "no")
    assert ur.pattern_ok("conflict", bull, "no") and not ur.pattern_ok("conflict", bull, "yes")
    assert ur.pattern_ok("no_signal", none, "yes") and ur.pattern_ok("no_signal", mixed, "no")
    assert not ur.pattern_ok("no_signal", bull, "yes")
    assert not ur.pattern_ok("agree", mixed, "yes") and not ur.pattern_ok("agree", none, "no")
    # no_conflict: agreeing or silent passes, only a signal against the bet refuses
    assert ur.pattern_ok("no_conflict", bull, "yes") and ur.pattern_ok("no_conflict", none, "no")
    assert ur.pattern_ok("no_conflict", mixed, "yes") and not ur.pattern_ok("no_conflict", bull, "no")
    assert ur.pattern_ok("hammer", mixed, "yes") and not ur.pattern_ok("hammer", mixed, "no")
    assert ur.pattern_ok("doji", mixed, "yes") and ur.pattern_ok("doji", mixed, "no")
    assert not ur.pattern_ok("morning_star", mixed, "yes")


# ---------------------------------------------------------------------------- stage0 rows
def test_build_windows_survives_bad_rows(small_world):
    rows, bars = small_world
    good = [r for r in rows if r["ticker"].endswith("W00010-00")]
    close = ur._epoch(good[0]["close_ts"])
    extra = [None, 17, "text", [], {}, {"t": "obs"}, {"t": "obs", "ticker": 5},
             {"t": "settle", "ticker": "X", "result": "maybe"},
             {"t": "weird", "ticker": "X"},
             dict(good[0], ts="not a time"),
             dict(good[0], ts=None),
             dict(good[0], series="KXNOPE15M"),
             dict(good[0], ts=_iso(close - 3600)),           # an hour before its window
             dict(good[0], ts=_iso(close + 5)),              # after the close
             dict(good[1]),                                   # the same row twice
             dict(good[2], ts=_iso(close + 60), close_ts=_iso(close + 900)),  # 2nd close
             {"t": "settle", "ticker": good[0]["ticker"], "result": "yes"},
             {"t": "settle", "ticker": good[0]["ticker"], "result": "no"}]
    windows, c = ur.build_windows(good + extra)
    assert list(windows) == [(S, int(close))]
    w = windows[(S, int(close))]
    assert len(w.markets[good[0]["ticker"]]) == 15 and c["obs"] == 15
    assert c["dup_obs"] == 1 and c["other_series"] == 1 and c["outside_window"] == 2
    assert c["settle_conflicts"] == 1 and w.results == {good[0]["ticker"]: "yes"}
    assert c["bad_rows"] == 12        # incl. the row that gives the ticker a second close
    assert c["rows"] == len(good) + len(extra)


def test_rows_missing_spot_strike_or_quote_are_kept_but_never_priced(small_world):
    rows, bars = small_world
    mine = [copy.deepcopy(r) for r in rows if r["ticker"].endswith("W00020-00")]
    mine[2]["spot"] = None
    mine[3]["strike"] = None
    mine[4]["yes_ask"] = "n/a"
    mine[5]["spot"] = float("nan")
    mine[6]["yes_bid"], mine[6]["yes_ask"] = 0.60, 0.40       # crossed
    mine[7]["yes_bid"], mine[7]["yes_ask"] = 0.20, 0.80       # a placeholder shell
    mine[8]["spot"] = 0
    study, c = _study(mine, bars)
    (key,) = study.windows
    px = study.px[key][mine[0]["ticker"]]
    assert [p is None for p in px[2:9]] == [True] * 7
    assert px[1] is not None and px[9] is not None
    assert c["no_spot"] == 3 and c["no_strike"] == 1 and c["no_quote"] == 3
    assert len(study.windows[key].markets[mine[0]["ticker"]]) == 15


def test_close_falls_back_to_mins_left(small_world):
    rows, _ = small_world
    r = dict(next(x for x in rows if x["t"] == "obs"))
    close = ur._epoch(r["close_ts"])
    r["close_ts"] = None
    windows, _ = ur.build_windows([r])
    assert list(windows) == [(S, int(close))]


def test_archive_then_live_log_are_both_read_and_overlap_counts_once(tmp_path, small_world):
    rows, _ = small_world
    lines = [json.dumps(r) for r in rows]
    log = tmp_path / "stage0_crypto.jsonl"
    arch = tmp_path / "archive"
    arch.mkdir()
    a, b, c = lines[:300], lines[300:600], lines[590:]         # 10 rows in both
    with gzip.open(arch / "stage0_crypto-2026-05.jsonl.gz", "wb") as g:
        g.write(("\n".join(a) + "\n").encode())
    with open(arch / "stage0_crypto-2026-06.jsonl.gz", "wb") as f:   # two gzip members
        f.write(gzip.compress(("\n".join(b[:100]) + "\n").encode()))
        f.write(gzip.compress(("\n".join(b[100:]) + "\n").encode()))
    (arch / "stage0_crypto.rotation-pending.json").write_text("{}")
    (arch / "other-2026-05.jsonl.gz").write_bytes(gzip.compress(b'{"t":"obs"}\n'))
    log.write_bytes(("\n".join(c) + "\n{torn").encode() + b"\n\xff\xfe\n")
    parts = ur.stage0_parts(log)
    assert [p.name for p in parts] == ["stage0_crypto-2026-05.jsonl.gz",
                                       "stage0_crypto-2026-06.jsonl.gz",
                                       "stage0_crypto.jsonl"]
    got, cnt = ur.build_windows(ur.iter_stage0(parts))
    want, wcnt = ur.build_windows(rows)
    assert cnt["obs"] == wcnt["obs"] and len(got) == len(want)
    assert cnt["dup_obs"] == sum(1 for ln in lines[590:600] if '"obs"' in ln)
    assert cnt["bad_rows"] == 2                                 # the torn line, the bytes
    for k in want:
        assert got[k].markets == want[k].markets and got[k].results == want[k].results
    # an explicit archive directory, a missing one, and a truncated member
    assert ur.stage0_parts(log, tmp_path / "nowhere") == [log]
    whole = (arch / "stage0_crypto-2026-05.jsonl.gz").read_bytes()
    (arch / "stage0_crypto-2026-05.jsonl.gz").write_bytes(whole[:len(whole) // 2])
    cut, ccnt = ur.build_windows(ur.iter_stage0(ur.stage0_parts(log, arch)))
    assert 0 < ccnt["obs"] < wcnt["obs"]                        # no exception, fewer rows


def test_an_archive_that_cannot_be_read_to_its_end_is_named(tmp_path, small_world):
    """One archive cut short, one empty, one not gzip at all: the study ran on what was
    left with rc 0 and not one warning - 'unreadable 2' in the coverage line was the
    only trace, and the sources list named all three as read."""
    rows, bars = small_world
    lines = [json.dumps(r) for r in rows]
    log = tmp_path / "stage0_crypto.jsonl"
    arch = tmp_path / "archive"
    arch.mkdir()
    whole = gzip.compress(("\n".join(lines[:400]) + "\n").encode())
    (arch / "stage0_crypto-2026-04.jsonl.gz").write_bytes(whole[:len(whole) * 2 // 3])
    (arch / "stage0_crypto-2026-05.jsonl.gz").write_bytes(b"")
    (arch / "stage0_crypto-2026-06.jsonl.gz").write_bytes(b"this is not gzip\n")
    log.write_text("\n".join(lines[400:]) + "\n", encoding="utf-8")
    problems = []
    got = list(ur.iter_stage0(ur.stage0_parts(log), problems))
    assert [Path(p["file"]).name for p in problems] == [
        "stage0_crypto-2026-04.jsonl.gz", "stage0_crypto-2026-05.jsonl.gz",
        "stage0_crypto-2026-06.jsonl.gz"]
    assert 0 < problems[0]["lines"] < 400 and "EOFError" in problems[0]["why"]
    assert problems[1] == {"file": str(arch / "stage0_crypto-2026-05.jsonl.gz"),
                           "lines": 0, "why": "holds no lines"}
    assert problems[2]["lines"] == 0 and "BadGzipFile" in problems[2]["why"]
    assert sum(r is not None for r in got) >= len(lines) - 400
    # a clean read reports nothing, and the list is optional
    clean = []
    list(ur.iter_stage0([log], clean))
    assert clean == [] and len(list(ur.iter_stage0([log]))) == len(lines) - 400
    cdir = tmp_path / "candles"
    cdir.mkdir()
    (cdir / "BTC-USD_1m.jsonl").write_text(
        "\n".join(json.dumps(list(b)) for b in bars) + "\n", encoding="utf-8")
    said = []
    out = tmp_path / "study.json"
    assert ur.cmd_study(log, None, cdir, out, say=said.append) == 0
    warns = [ln for ln in said if "[warn]" in ln]
    assert any("stage0_crypto-2026-04.jsonl.gz could not be read past line" in w
               and "MISSING from this study" in w for w in warns)
    assert any("stage0_crypto-2026-05.jsonl.gz gave no rows at all" in w for w in warns)
    assert any("stage0_crypto-2026-06.jsonl.gz gave no rows at all" in w for w in warns)
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert len(saved["read_problems"]) == 3


def test_a_row_whose_series_is_not_a_string_is_a_bad_row_not_a_crash(small_world):
    rows, _ = small_world
    good = [r for r in rows if r["ticker"].endswith("W00010-00")]
    for odd in (["KXBTC15M"], {"s": 1}, 7, None):
        windows, c = ur.build_windows(good + [dict(good[0], series=odd)])
        assert len(windows) == 1 and c["bad_rows"] == 1 and c["obs"] == 15


def test_the_study_outputs_are_git_ignored():
    """`fetch` writes data/candles/ (175,500 lines for 60 days) and `study` writes
    data/updown_study.json. Neither was ignored (data/*.jsonl does not reach a
    subfolder or a .json), and the repo rule is to commit and push each finished change."""
    import subprocess
    paths = ["data/candles/BTC-USD_1m.jsonl", "data/candles/ETH-USD_1m.jsonl",
             "data/updown_study.json", "data/updown_study.json.tmp"]
    assert ur.CANDLE_DIR == _ROOT / "data" / "candles"
    assert ur.STUDY_OUT == _ROOT / "data" / "updown_study.json"
    try:
        r = subprocess.run(["git", "check-ignore"] + paths, cwd=_ROOT, capture_output=True,
                           text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        pytest.skip(f"git is not available: {e}")
    if r.returncode not in (0, 1):
        pytest.skip(f"not a git checkout: {r.stderr.strip()[:80]}")
    assert r.stdout.split() == paths


# ---------------------------------------------------------------------------- entries
def test_entry_respects_the_band_and_takes_the_first_qualifying_minute(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    seen = 0
    for lo, hi in ur.BANDS:
        for e in study.entries(S, lo, hi, 0, 0):
            w = study.windows[(S, e["close"])]
            obs, px = w.markets[e["ticker"]], study.px[(S, e["close"])][e["ticker"]]
            assert lo <= e["tm"] < hi and obs[e["i"]].ts == e["ts"]
            # no earlier minute of the band qualified
            for o, p in zip(obs[:e["i"]], px[:e["i"]]):
                if p is not None and lo <= o.tm < hi and not um.too_close(p.lr, o.tm):
                    assert um.pick_side(p.p[0], p.yes_cost, p.no_cost, 0.0) is None
            # and the bet is what updown_model says about that row
            o, p = obs[e["i"]], px[e["i"]]
            side, edge = um.pick_side(p.p[0], p.yes_cost, p.no_cost, 0.0)
            assert (side, edge) == (e["side"], e["edge"])
            ask = o.ya if side == "yes" else round(1 - o.yb, 4)
            assert e["ask"] == ask
            cost = ask + ur.sp.kalshi_fee(ask, 10) / 10
            p_up = um.fair_up(math.log(o.spot / o.strike), p.sigma, o.tm, 0.875)
            assert edge == pytest.approx((p_up if side == "yes" else 1 - p_up) - cost)
            seen += 1
    assert seen > 100


def test_sensitivity_confs_price_with_their_own_conf(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    for ci, conf in enumerate(ur.CONFS):
        ents = study.entries(S, 9, 11, ci, 2)
        assert len(ents) > 20
        for e in ents:
            o = study.windows[(S, e["close"])].markets[e["ticker"]][e["i"]]
            p = study.px[(S, e["close"])][e["ticker"]][e["i"]]
            p_up = um.fair_up(math.log(o.spot / o.strike), p.sigma, o.tm, conf)
            assert e["p_side"] == pytest.approx(p_up if e["side"] == "yes" else 1 - p_up)
            # the margin is in POINTS, and the edge is what is left after it and the cost
            cost = e["ask"] + ur.sp.kalshi_fee(e["ask"], 10) / 10
            assert e["edge"] == pytest.approx(e["p_side"] - 0.02 - cost) and e["edge"] > 0
    out = ur.run_study(rows, {P: Candles(bars)}, n_boot=10)
    sens = out["series"][S]["sensitivity"]["9-11-2"]
    assert set(sens) == {"0.85", "0.9"}
    for ci, conf in ((1, "0.85"), (2, "0.9")):
        assert sens[conf]["n"] == len(study.entries(S, 9, 11, ci, 2))


def test_a_wider_margin_never_adds_a_bet_at_the_same_minute(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    for lo, hi in ur.BANDS:
        n = [len(study.entries(S, lo, hi, 0, m)) for m in ur.MARGINS]
        assert n == sorted(n, reverse=True) and n[0] > 0
        for e in study.entries(S, lo, hi, 0, 5):
            assert e["edge"] > 0


def test_one_bet_per_window_largest_edge_when_a_window_lists_several_strikes(small_world):
    rows, bars = small_world
    twin = []
    for r in rows:
        if r["t"] == "obs":
            twin.append(dict(r, ticker=r["ticker"][:-2] + "01", strike=r["strike"] * 0.9995))
        else:
            twin.append(dict(r, ticker=r["ticker"][:-2] + "01", result="yes"))
    study, _ = _study(rows + twin, bars)
    ents = study.entries(S, 11, 13, 0, 0)
    assert len(ents) == len({e["event"] for e in ents}) <= 60
    both = 0
    for e in ents:
        key = (S, e["close"])
        w = study.windows[key]
        assert len(w.markets) == 2
        edges = {}
        for tk, obs in w.markets.items():
            p = study.px[key][tk][e["i"]]
            pick = p and um.pick_side(p.p[0], p.yes_cost, p.no_cost, 0.0)
            if pick:
                edges[tk] = pick[1]
        assert e["edge"] == max(edges.values()) and edges[e["ticker"]] == e["edge"]
        both += len(edges) == 2
    assert both > 5
    tickers = {e["ticker"][-2:] for e in ents}
    assert tickers == {"00", "01"}                 # neither market always wins the pick


def test_too_close_and_the_last_minute_place_no_bet(small_world):
    rows, bars = small_world
    mine = [copy.deepcopy(r) for r in rows if r["ticker"].endswith("W00030-00")]
    for r in mine:
        if r["t"] == "obs":
            r["spot"] = r["strike"] * math.exp(0.00005)       # within 0.01% of the target
            r["yes_bid"], r["yes_ask"] = 0.10, 0.12           # absurdly cheap YES
            del r["book"]
    study, _ = _study(mine, bars)
    (key,) = study.windows
    assert study.entry(key, 3, 5, 0, 0) is not None           # 3+ minutes left: a bet
    assert study.entry(key, 1, 3, 0, 0) is None               # under 3: too close to call
    assert study.entry(key, 0, 1, 0, 0) is None               # the last minute: no price
    far = [dict(r, spot=r["strike"] * math.exp(0.002)) if r["t"] == "obs" else r
           for r in mine]
    study, _ = _study(far, bars)
    assert study.entry(key, 1, 3, 0, 0) is not None


def test_fill_gate_a_thin_book_at_the_ask_is_no_entry(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    e = study.entries(S, 11, 13, 0, 0)[0]
    assert e["gated"]
    thin = copy.deepcopy(rows)
    for r in thin:
        if r.get("ticker") == e["ticker"] and r["t"] == "obs" and ur._epoch(r["ts"]) == e["ts"]:
            r["book"] = {"yes": [[r["yes_bid"], 9]], "no": [[round(1 - r["yes_ask"], 2), 9]]}
    study2, _ = _study(thin, bars)
    e2 = study2.entry((S, e["close"]), 11, 13, 0, 0)
    assert e2 is None or e2["ts"] > e["ts"]
    # the size must be on the side the order lifts: a deep book on the OTHER side is no help
    for deep_side, expect_same in (("mine", True), ("other", False)):
        lop = copy.deepcopy(rows)
        for r in lop:
            if (r.get("ticker") == e["ticker"] and r["t"] == "obs"
                    and ur._epoch(r["ts"]) == e["ts"]):
                # buying YES lifts resting NO bids; buying NO lifts resting YES bids
                lifts = "no" if e["side"] == "yes" else "yes"
                rest = "yes" if lifts == "no" else "no"
                px = {"yes": r["yes_bid"], "no": round(1 - r["yes_ask"], 2)}
                big, small = (lifts, rest) if deep_side == "mine" else (rest, lifts)
                r["book"] = {big: [[px[big], 500]], small: [[px[small], 2]]}
        e4 = _study(lop, bars)[0].entry((S, e["close"]), 11, 13, 0, 0)
        assert (e4 is not None and e4["ts"] == e["ts"]) is expect_same
    # no book recorded: admitted, and counted as unchecked
    bare = [{k: v for k, v in r.items() if k != "book"} for r in rows]
    study3, _ = _study(bare, bars)
    e3 = study3.entry((S, e["close"]), 11, 13, 0, 0)
    assert e3["ts"] == e["ts"] and e3["gated"] is False
    out = ur.run_study(bare, {P: Candles(bars)}, n_boot=10)
    base = next(c for c in out["cells"] if c["table"] == "B" and c["margin"] == 0
                and (c["lo"], c["hi"]) == (11, 13))
    assert base["ungated"] == base["all"]["n"] > 0
    tp = out["series"][S]["take_profit"][0]
    assert tp["exits"] > 0 and tp["exits_no_book"] == tp["exits"]


# ---------------------------------------------------------------------------- no lookahead
def _decisions(study):
    out = {}
    for lo, hi in ur.BANDS:
        for margin in ur.MARGINS:
            for ci in range(len(ur.CONFS)):
                for e in study.entries(S, lo, hi, ci, margin):
                    out[(lo, hi, margin, ci, None, e["event"])] = (
                        e["ts"], e["ticker"], e["side"], e["ask"], e["edge"], e["p_side"],
                        e["pattern_dir"], tuple(e["patterns"]))
    for filt in ("agree", "no_conflict", "conflict", "no_signal", "doji", "hammer",
                 "bullish_engulfing"):
        for e in study.entries(S, 11, 13, 0, 3, filt):
            out[(11, 13, 3, 0, filt, e["event"])] = (e["ts"], e["ticker"], e["side"],
                                                     e["ask"], e["edge"])
    return out


def _perturb_future(rows, bars, t_cut, seed=1):
    """Everything that could not be known at t_cut, changed: later observations, candles
    that had not closed, and every settle result."""
    rng = random.Random(seed)
    new_rows = []
    for r in rows:
        r = dict(r)
        if r["t"] == "settle":
            r["result"] = "no" if r["result"] == "yes" else "yes"
        elif ur._epoch(r["ts"]) > t_cut:
            yb = round(rng.uniform(0.05, 0.90), 2)
            r.update(yes_bid=yb, yes_ask=round(yb + 0.02, 2),
                     spot=r["spot"] * math.exp(rng.gauss(0, 0.01)),
                     strike=r["strike"] * 1.001, book={"yes": [[yb, 5]], "no": [[0.01, 5]]})
        new_rows.append(r)
    new_bars = []
    for t, o, h, l, c in bars:
        if t + 60 > t_cut:
            k = math.exp(rng.gauss(0, 0.02))
            o, h, l, c = o * k, h * k * 1.01, l * k * 0.99, c * k * 1.003
        new_bars.append((t, o, h, l, c))
    return new_rows, new_bars


def test_no_lookahead_future_data_cannot_move_a_past_decision(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    before = _decisions(study)
    assert len(before) > 500
    times = sorted(ur._epoch(r["ts"]) for r in rows if r["t"] == "obs")
    for frac in (0.25, 0.5, 0.8):
        # inside a window, between two observations, a few seconds before a candle closes
        t_cut = times[int(len(times) * frac)] + 50
        rows2, bars2 = _perturb_future(rows, bars, t_cut, seed=int(frac * 100))
        study2, _ = _study(rows2, bars2)
        after = _decisions(study2)
        past = {k: v for k, v in before.items() if v[0] <= t_cut}
        assert len(past) > 50 and len(past) < len(before)
        for k, v in past.items():
            assert after.get(k) == v, k
        # and nothing new appears in the past either
        assert {k for k, v in after.items() if v[0] <= t_cut} == set(past)
        # the future really was different, or this test proves nothing
        assert any(after.get(k) != v for k, v in before.items() if v[0] > t_cut)
        # pricing of every past observation is bit-for-bit the same
        for key, per in study.px.items():
            for tk, pl in per.items():
                for o, p in zip(study.windows[key].markets[tk], pl):
                    if o.ts <= t_cut:
                        j = [x.ts for x in study2.windows[key].markets[tk]].index(o.ts)
                        assert study2.px[key][tk][j] == p


def test_the_lookahead_test_has_teeth(small_world, monkeypatch):
    """Let the candle lookup read the bar that is still forming, and the same check
    fails - so a pass above is not an accident of the fixture."""
    rows, bars = small_world
    honest, _ = _study(rows, bars)
    ents = honest.entries(S, 11, 13, 0, 0)
    target = ents[len(ents) // 2]["ts"]
    t_cut = target - 3            # after the last closed candle, before the observation
    _, bars2 = _perturb_future(rows, bars, t_cut)

    def at_target(b):             # the observations are untouched; only candles differ
        study, _ = _study(rows, b)
        return {k: v for k, v in _decisions(study).items() if v[0] == target}
    assert at_target(bars) and at_target(bars) == at_target(bars2)
    monkeypatch.setattr(Candles, "index_at",
                        lambda self, ts: bisect.bisect_right(self.t, ts) - 1)
    assert at_target(bars) != at_target(bars2)


def test_settlement_results_never_change_which_bets_are_placed(small_world):
    rows, bars = small_world
    flipped = [dict(r, result="no" if r["result"] == "yes" else "yes")
               if r["t"] == "settle" else r for r in rows]
    a, _ = _study(rows, bars)
    b, _ = _study(flipped, bars)
    assert _decisions(a) == _decisions(b)
    ra = ur.run_study(rows, {P: Candles(bars)}, n_boot=10)
    rb = ur.run_study(flipped, {P: Candles(bars)}, n_boot=10)
    for ca, cb in zip(ra["cells"], rb["cells"]):
        assert ca["all"]["n"] == cb["all"]["n"]
        if ca["table"] == "B" and ca["all"]["n"]:
            assert ca["all"]["wr"] == pytest.approx(1 - cb["all"]["wr"])


# ---------------------------------------------------------------------------- nomination
def _cell(p, first_mean, last_mean, n_first=100, n_last=50):
    return {"testable": n_first >= ur.MIN_CELL, "survives": False, "nominated": False,
            "first": {"n": n_first, "mean": first_mean, "p": p},
            "last": {"n": n_last, "mean": last_mean}}


def test_a_thin_last_part_confirms_nothing():
    """nominate() took any last part with n > 0 and a positive mean - 21 windows or
    fewer in the review's case. A floor of MIN_CELL // 2 bets now."""
    assert ur.MIN_LAST == 15
    thin, enough = _cell(0.0001, 0.05, 0.03, n_last=14), _cell(0.0001, 0.05, 0.03, n_last=15)
    ur.nominate([thin, enough])
    assert thin["survives"] and not thin["nominated"] and enough["nominated"]
    assert ur._mark(thin) == "last part too thin" and ur._mark(enough) == "NOMINATED"
    assert ur._mark(dict(_cell(0.0001, 0.05, -0.01), survives=True)) == "failed last part"


def _nom(table, lo, hi, margin, n_first, series=S, **kw):
    return dict({"table": table, "series": series, "lo": lo, "hi": hi, "margin": margin,
                 "conf": 0.875, "pattern": None, "tp_gain": None, "nominated": True,
                 "first": {"n": n_first, "mean": 0.05, "p": 0.001},
                 "last": {"n": 50, "mean": 0.04}}, **kw)


def test_advise_keeps_one_cell_per_series_band_and_kind():
    cells = [
        _nom("B", 11, 13, 0, 400), _nom("B", 11, 13, 2, 380), _nom("B", 11, 13, 3, 360),
        _nom("B", 11, 13, 5, 300),
        _nom("B", 3, 5, 0, 500), _nom("B", 3, 5, 5, 420),          # baseline not nominated
        _nom("B", 5, 7, 2, 300), _nom("B", 5, 7, 5, 300),          # a tie: smaller margin
        _nom("C", 11, 13, 3, 360, tp_gain=0.05, exits_first=200),
        _nom("C", 11, 13, 3, 360, tp_gain=0.10, exits_first=250),
        _nom("C", 11, 13, 0, 400, tp_gain=0.10, exits_first=300),
        _nom("D", 11, 13, 3, 200, pattern="no_conflict"),
        _nom("D", 11, 13, 3, 90, pattern="agree"),
        _nom("B", 11, 13, 0, 400, series="KXETH15M"),
        dict(_nom("B", 9, 11, 3, 400), nominated=False),
    ]
    adv = ur.advise(cells)
    assert [ur.rule_name(c) for c in adv] == [
        "UD_BTC_E13_11_M3", "UD_BTC_E5_3_M0", "UD_BTC_E7_5_M2", "UD_BTC_E13_11_M3_TP10",
        "UD_BTC_E13_11_M3_PAGREE", "UD_ETH_E13_11_M0"]
    assert sum(c["advised"] for c in cells) == 6
    assert [c["same_bets_as"] for c in cells[:4]] == ["UD_BTC_E13_11_M3"] * 2 + [None] + [
        "UD_BTC_E13_11_M3"]
    assert cells[5]["same_bets_as"] == "UD_BTC_E5_3_M0"
    assert cells[8]["same_bets_as"] == cells[10]["same_bets_as"] == "UD_BTC_E13_11_M3_TP10"
    assert cells[11]["same_bets_as"] == "UD_BTC_E13_11_M3_PAGREE"
    assert not cells[-1]["advised"] and cells[-1]["same_bets_as"] is None
    assert ur.advise([]) == []


def test_one_command_per_hypothesis_not_one_per_cell(stale):
    """A market the method beats nominated every band x margin (up to 48 cells), each
    with its own register command - nested margins that are 73-97% the very same bets."""
    noms, adv = stale["nominated"], stale["advised"]
    assert len(noms) >= 20 and 0 < len(adv) <= 2 * len(ur.BANDS) + 1 < len(noms)
    keys = [(c["series"], c["lo"], c["hi"], c["table"]) for c in adv]
    assert len(set(keys)) == len(keys)
    assert {k for k in keys} == {(c["series"], c["lo"], c["hi"], c["table"]) for c in noms}
    for c in stale["cells"]:
        assert ("command" in c) == bool(c["advised"])
        if c["nominated"] and not c["advised"]:
            assert c["same_bets_as"] in {ur.rule_name(a) for a in adv}
    # where the pre-declared baseline margin is nominated, it is the one advised
    for a in adv:
        if a["table"] == "B" and any(c["nominated"] and c["table"] == "B"
                                     and c["margin"] == ur.BASE_MARGIN
                                     and (c["lo"], c["hi"]) == (a["lo"], a["hi"])
                                     for c in stale["cells"]):
            assert a["margin"] == ur.BASE_MARGIN
    text = ur.render(stale)
    assert sum("register-updown" in ln for ln in text) == len(adv)
    joined = "\n".join(text)
    assert f"ADVISED TO REGISTER (one per series, entry band and kind of rule - the rest " \
           f"are the same bets): {len(adv)}" in joined
    assert "NOT separately registrable" in joined and "55-90%" in joined
    # the unchecked-fill count is printed beside every command (it was computed, stored
    # and never shown)
    fills = [ln for ln in text if ln.strip().startswith("fills:")]
    assert len(fills) == len(adv) and all("admitted unchecked" in ln for ln in fills)
    assert fills[0].strip().startswith(
        f"fills: {adv[0]['all']['n'] - adv[0]['ungated']} of {adv[0]['all']['n']} bets")


def test_fills_without_a_recorded_book_are_said_out_loud():
    rows, bars = ur.make_world(11, n_windows=300, mode="stale", book=False)
    out = ur.run_study(rows, {P: Candles(bars)}, n_boot=10)
    assert any("order book was recorded in only 0/300 windows" in w and "UNCHECKED" in w
               for w in out["warnings"])
    a = out["advised"][0]
    assert a["ungated"] == a["all"]["n"] > 0
    assert f"fills: 0 of {a['all']['n']} bets were checked" in "\n".join(ur.render(out))


def test_z_for_pays_for_the_number_of_looks():
    assert ur.z_for(1) == pytest.approx(1.95996, abs=1e-4)
    assert ur.z_for(2) == pytest.approx(2.2414, abs=1e-3)
    assert ur.z_for(4) == pytest.approx(2.4977, abs=1e-3)
    assert ur.z_for(8) == pytest.approx(2.7344, abs=1e-3)
    assert ur.z_for(0) == ur.z_for(1)
    assert ur.claim_reads(None, 4) == "n/a"
    assert ur.claim_reads(2.2, 4) == "within luck"      # "about +2" used to be a signal
    assert ur.claim_reads(2.2, 1) == "past the level"
    assert ur.claim_reads(2.6, 4) == "past the level" and ur.claim_reads(2.6, 8) == "within luck"
    assert ur.claim_reads(-3.0, 4) == "within luck"


def test_the_bare_claim_is_read_against_the_market_at_a_corrected_level(stale_world, stale):
    """Table D2 said 'about +2 or more would mean the pattern knows something' of 8
    uncorrected z values, half of them against the model's own shrunk odds: in fair
    worlds with meaningless patterns some z reached +2 in 9 studies of 30."""
    assert stale["design"]["claim_gate"] == {"looks": 2, "z": ur.z_for(2)}
    claim = stale["series"][S]["pattern_claim"]
    for r in claim:
        assert r["reads"] == ur.claim_reads(r["z_market"], 2)
    text = "\n".join(ur.render(stale))
    assert "+2 or more" not in text and "knows something" not in text
    assert "model said (z)" not in text and "z vs market" in text
    assert "DESCRIPTION" in text and f"z >= {ur.z_for(2):.2f}" in text
    # a world where every window goes the way of its first pattern IS past the level
    rows, bars = stale_world
    study, _ = _study(rows, bars)
    want = {}
    for key in study.order:
        w = study.windows[key]
        cs = study.candles_of(w)
        (ticker,) = w.markets
        i0 = bisect.bisect_right(cs.t, w.close - 900 - 60)
        for i in range(i0, len(cs.t)):
            if cs.t[i] + 60 > w.close - 60:
                break
            d = cs.patterns_on(i)["dir"]
            if d:
                want[ticker] = "yes" if d > 0 else "no"
                break
    rigged = [dict(r, result=want[r["ticker"]]) if r["t"] == "settle" and r["ticker"] in want
              else r for r in rows]
    study2, _ = _study(rigged, bars)
    got = ur.pattern_claim(study2, S)
    assert all(r["freq"] == 1.0 and ur.claim_reads(r["z_market"], 2) == "past the level"
               for r in got)


def _gate_base(first_in, first_out, last_in, last_out, cut=1000):
    """Baseline bets as (entry, won) at model odds 0.5: the given win/loss lists for bets
    the 'agree' filter passes / refuses, on the first and the last part."""
    def make(wins, passes, close):
        return [(dict(_lift_entry(0.5, passes), close=close), w) for w in wins]
    return (make(first_in, True, cut - 1) + make(first_out, False, cut - 1)
            + make(last_in, True, cut) + make(last_out, False, cut))


def test_lift_gate_is_a_second_test_and_is_run_as_one():
    """One uncorrected 95% interval on all the data, asked of every pattern cell, stood
    alone between a noise filter and a register command (every such cell survives the
    correction where the plain rule earns). It let through 2 in 60 simulated studies."""
    T, F = True, False
    # (a) a lift that a plain 95% interval on all data calls real ...
    base = _gate_base([T] * 37 + [F] * 13, [T] * 26 + [F] * 24, [T] * 18 + [F] * 7,
                      [T] * 13 + [F] * 12)
    assert ur.pattern_lift(base, "agree")["lo"] > 0          # the old gate: passes
    g = ur.lift_gate(base, "agree", 1000, looks=4)
    # ... is not, once it is measured on the first part and pays for four looks
    assert g["z"] == ur.z_for(4) and g["looks"] == 4
    assert g["first"]["lo"] < 0 < g["first"]["lift"] and not g["passes"]
    assert g["first"]["n_in"] == 50 and g["last"]["n_in"] == 25
    # (b) strong on the first part, gone on the last: no
    base = _gate_base([T] * 45 + [F] * 5, [T] * 25 + [F] * 25, [T] * 12 + [F] * 13,
                      [T] * 13 + [F] * 12)
    g = ur.lift_gate(base, "agree", 1000, looks=4)
    assert g["first"]["lo"] > 0 and g["last"]["lift"] < 0 and not g["passes"]
    assert ur.pattern_lift(base, "agree")["lo"] > 0          # the old gate: passes
    # (c) strong on the first part and still there on the last: yes
    base = _gate_base([T] * 45 + [F] * 5, [T] * 25 + [F] * 25, [T] * 20 + [F] * 5,
                      [T] * 13 + [F] * 12)
    g = ur.lift_gate(base, "agree", 1000, looks=4)
    assert g["passes"] and g["first"]["lo"] > 0 and g["last"]["lift"] > 0
    # (d) nothing to compare on one part: no
    assert not ur.lift_gate(base[:100], "agree", 1000, looks=4)["passes"]
    assert not ur.lift_gate([], "agree", 1000, looks=4)["passes"]
    # more looks, a wider interval
    assert ur.lift_gate(base, "agree", 1000, 8)["first"]["lo"] < g["first"]["lo"]


def test_pattern_cells_carry_the_gate_and_the_tables_say_it_is_a_second_test(stale):
    d = [c for c in stale["cells"] if c["table"] == "D"]
    assert stale["design"]["lift_gate"] == {"looks": 2, "z": ur.z_for(2)}
    for c in d:
        g = c["lift_gate"]
        assert c["no_better_than_baseline"] == (not g["passes"])
        assert g["looks"] == 2 and g["z"] == ur.z_for(2)
        assert g["first"]["n_in"] + g["last"]["n_in"] == c["lift"]["n_in"]
        assert g["first"]["n_out"] + g["last"]["n_out"] == c["lift"]["n_out"]
    text = "\n".join(ur.render(stale))
    assert "A SECOND TEST" in text and "gate: first lift" in text
    assert "Only a lift whose interval is above zero says" not in text
    assert "A DESCRIPTION, NOT A TEST" in text


def test_nominate_needs_the_correction_and_the_last_part():
    cells = [_cell(0.0001, 0.05, 0.03),            # survives, last part positive
             _cell(0.0002, 0.05, -0.01),           # survives, last part negative
             _cell(0.0003, 0.05, 0.02, n_last=0),  # survives, nothing in the last part
             _cell(0.04, 0.02, 0.05),              # p < 0.05 but not after the correction
             _cell(0.00001, 0.09, 0.09, n_first=29),   # too few: not a test at all
             ] + [_cell(0.5 + i / 100, -0.01, 0.01) for i in range(30)]
    assert ur.nominate(cells) == 34
    assert [c["nominated"] for c in cells[:5]] == [True, False, False, False, False]
    assert [c["survives"] for c in cells[:5]] == [True, True, True, False, False]
    assert not any(c["nominated"] for c in cells[5:])
    # alone, p = 0.04 would pass a 10% level: the family is what stops it
    lone = [_cell(0.04, 0.02, 0.05)]
    assert ur.nominate(lone) == 1 and lone[0]["nominated"]
    assert ur.nominate([]) == 0
    # a take-profit that reliably earns less than holding is never nominated
    worse = [dict(_cell(0.0001, 0.05, 0.03), worse_than_hold=True)]
    assert ur.nominate(worse) == 1 and worse[0]["survives"] and not worse[0]["nominated"]


def test_a_lagging_market_is_found_and_the_commands_are_exact(stale):
    noms = stale["nominated"]
    assert noms and stale["cells_tested"] > 40
    b = {(c["lo"], c["hi"], c["margin"]) for c in noms if c["table"] == "B"}
    assert len(b) >= 20                                   # nearly every hold cell
    for c in noms:
        assert c["survives"] and c["first"]["mean"] > 0 and c["last"]["mean"] > 0
        assert c["first"]["n"] >= ur.MIN_CELL
    base = next(c for c in noms if c["table"] == "B" and c["margin"] == 3
                and (c["lo"], c["hi"]) == (11, 13))
    assert base["command"].startswith(
        "py scripts\\sleeve_paper.py register-updown --name UD_BTC_E13_11_M3 "
        "--series KXBTC15M --enter-lo 11 --enter-hi 13 --conf 0.875 --margin 3 --thesis \"")
    assert base["command"].endswith('this forward record decides."')
    assert base["command"].count('"') == 2
    assert base["first"]["test"] == "exact"
    # windows split two thirds / one third by time, nothing lost
    zero = next(c for c in stale["cells"] if c["table"] == "B" and c["margin"] == 0
                and (c["lo"], c["hi"]) == (11, 13))
    assert zero["first"]["n"] + zero["last"]["n"] == zero["all"]["n"]
    assert 1.6 < zero["first"]["n"] / zero["last"]["n"] < 2.4
    # the model is the better forecaster here, and the table says so
    cal = stale["series"][S]["calibration"]["bands"][0]
    assert cal["n"] == 600 and cal["brier_hi"] < 0 and cal["logloss_hi"] < 0
    text = "\n".join(ur.render(stale))
    assert "NOMINATED" in text and "register-updown" in text
    assert "It can never PROVE one" in text and "cells tested" in text
    assert all(ord(ch) < 128 for ch in text)
    json.dumps(stale)                                     # the whole study is JSON-safe


def test_register_command_carries_the_pattern_and_the_take_profit():
    cell = {"series": "KXETH15M", "lo": 5, "hi": 7, "conf": 0.875, "margin": 2,
            "pattern": "bullish_engulfing", "tp_gain": 0.10,
            "first": {"n": 40, "mean": 0.031, "p": 0.0004}, "last": {"n": 20, "mean": 0.02}}
    cmd = ur.register_command(cell, "2026-09-01 to 2026-12-01 UTC")
    assert cmd.startswith(
        "py scripts\\sleeve_paper.py register-updown --name UD_ETH_E7_5_M2_PBULLISHENGULFING"
        "_TP10 --series KXETH15M --enter-lo 5 --enter-hi 7 --conf 0.875 --margin 2 "
        "--pattern bullish_engulfing --tp-gain 0.10 --thesis \"")
    assert "first part 40 windows +3.1c/contract p=0.0004" in cmd
    plain = ur.register_command(dict(cell, pattern=None, tp_gain=None), "x")
    assert "--pattern" not in plain and "--tp-gain" not in plain


@pytest.mark.parametrize("mode,n_runs,n_windows", [("fair", 20, 300), ("noisy", 8, 300)])
def test_a_fair_market_nominates_nothing_almost_always(mode, n_runs, n_windows):
    """Seeded simulations of a market that quotes the true odds. Every bet is a fair coin
    less the spread and the fee, so any nomination is a false one. "noisy" feeds the model
    a wrong spot so it bets in nearly every window - a null with hundreds of bets a cell."""
    false_runs = tested = bets = 0
    for seed in range(n_runs):
        rows, bars = ur.make_world(1000 + seed, n_windows=n_windows, mode=mode)
        out = ur.run_study(rows, {P: Candles(bars)}, n_boot=10)
        false_runs += bool(out["nominated"])
        tested += out["cells_tested"]
        bets += sum(c["all"]["n"] for c in out["cells"] if c["table"] == "B")
        if not out["nominated"]:
            assert any("NOTHING IS NOMINATED" in ln for ln in ur.render(out))
    assert tested > 20 * n_runs and bets > 100 * n_runs     # the cells really were tested
    assert false_runs <= 1


def test_take_profit_table_reads_variance_and_mean(stale):
    tp = stale["series"][S]["take_profit"]
    assert len(tp) == 96
    for r in tp:
        assert r["exits"] <= r["n"] and r["exits_no_book"] == 0
        assert r["reads"] in ("helps the mean", "hurts the mean", "variance only",
                              "never triggered", "too few exits")
        if r["exits"] >= ur.MIN_CELL:
            assert r["reads"] not in ("never triggered", "too few exits")
            assert r["diff_lo"] <= r["diff"] <= r["diff_hi"]
    # a wider gain can only trigger later or never
    for lo, hi in ur.BANDS:
        ex = [r["exits"] for r in tp if (r["lo"], r["hi"], r["margin"]) == (lo, hi, 0)]
        assert ex == sorted(ex, reverse=True)
    # in a market that lags all the way to settlement, selling early gives the edge away
    r5 = next(r for r in tp if (r["lo"], r["hi"], r["margin"], r["gain"]) == (11, 13, 0, 0.05))
    assert r5["exits"] > 100 and r5["reads"] == "hurts the mean" and r5["diff_hi"] < 0
    assert r5["sd_tp"] < r5["sd_hold"]
    cells = {(c["lo"], c["hi"], c["margin"], c["tp_gain"]): c for c in stale["cells"]
             if c["table"] == "C"}
    hold = {(c["lo"], c["hi"], c["margin"]): c for c in stale["cells"] if c["table"] == "B"}
    for r in tp:
        c = cells[(r["lo"], r["hi"], r["margin"], r["gain"])]
        h = hold[(r["lo"], r["hi"], r["margin"])]
        assert c["all"]["n"] == h["all"]["n"] == r["n"]
        assert c["all"]["mean"] == pytest.approx(h["all"]["mean"] + r["diff"])
        if r["exits"] == 0:
            # a take-profit that never triggers is the hold rule again: not a second test
            assert r["reads"] == "never triggered" and r["diff"] == 0
            assert not c["testable"] and not c["nominated"]
            assert c["all"] == h["all"]
        if r["reads"] == "hurts the mean":
            assert not c["nominated"]
        if c["testable"]:
            assert c["exits_first"] >= ur.MIN_CELL
    assert any(r["exits"] == 0 for r in tp) and any(c["testable"] for c in cells.values())


def test_pattern_cells_and_the_bare_claim(stale):
    d = [c for c in stale["cells"] if c["table"] == "D"]
    base = next(c for c in stale["cells"] if c["table"] == "B" and c["margin"] == 3
                and (c["lo"], c["hi"]) == (11, 13))
    agree, noc = d
    assert all((c["lo"], c["hi"], c["margin"]) == (11, 13, 3) for c in d)
    # a filter can only remove bets or move them later in the band
    assert 30 < agree["all"]["n"] < noc["all"]["n"] <= base["all"]["n"]
    split = {r["group"]: r for r in stale["series"][S]["pattern_split"]}
    assert list(split)[:3] == ["agree", "conflict", "no_signal"]
    # the three groups are the plain rule's bets, each counted once
    assert sum(split[g]["n"] for g in ("agree", "conflict", "no_signal")) == base["all"]["n"]
    net = sum(split[g]["n"] * split[g]["mean"] for g in ("agree", "conflict", "no_signal"))
    assert net / base["all"]["n"] == pytest.approx(base["all"]["mean"])
    for g, r in split.items():
        assert r["n"] >= (ur.MIN_CELL if g not in ("agree", "conflict", "no_signal") else 0)
        assert 0 < r["model_wr"] < 1 and r["lift"]["n_in"] == r["n"]
    assert len(split) > 3                              # some single pattern is common enough
    claim = stale["series"][S]["pattern_claim"]
    assert [r["claim"] for r in claim] == ["bullish -> Up", "bearish -> Down"]
    assert all(r["n"] > 50 and 0 <= r["freq"] <= 1 for r in claim)


def _lift_entry(p_side, passes):
    sig = ({"dir": 1, "names": ["hammer"], "pairs": [("hammer", 1)]} if passes
           else {"dir": 0, "names": [], "pairs": []})
    return {"p_side": p_side, "side": "yes", "sig": sig}


def test_pattern_lift_by_hand():
    # passing bets: 3 of 4 won at model odds 0.5 -> surprise +0.25
    # the rest:     2 of 4 won at model odds 0.5 -> surprise 0
    base = ([(_lift_entry(0.5, True), w) for w in (True, True, True, False)]
            + [(_lift_entry(0.5, False), w) for w in (True, True, False, False)])
    got = ur.pattern_lift(base, "agree")
    assert (got["n_in"], got["n_out"]) == (4, 4) and got["lift"] == pytest.approx(0.25)
    se = math.sqrt(0.25 / 4 + (1 / 3) / 4)        # sample variances 0.25 and 1/3
    assert got["lo"] == pytest.approx(0.25 - 1.96 * se)
    assert got["hi"] == pytest.approx(0.25 + 1.96 * se)
    # the model's own odds are taken out: winners it already expected are no surprise
    sure = ([(_lift_entry(0.9, True), True)] * 5 + [(_lift_entry(0.5, False), True),
                                                     (_lift_entry(0.5, False), False)] * 3)
    assert ur.pattern_lift(sure, "hammer")["lift"] == pytest.approx(0.1 - 0.0)
    assert ur.pattern_lift(base[:5], "agree")["lift"] is None      # one bet outside
    assert ur.pattern_lift([], "agree") == {"n_in": 0, "n_out": 0, "lift": None,
                                            "lo": None, "hi": None}


def test_a_pattern_cell_is_nominated_only_when_the_pattern_itself_adds(stale_world, stale):
    # in the lagging market the plain rule earns, so its filtered copies earn too -
    # and none is nominated, because the pattern picks out nothing
    d = [c for c in stale["cells"] if c["table"] == "D"]
    assert any(c["survives"] for c in d)
    assert all(c["no_better_than_baseline"] and not c["nominated"] for c in d)
    assert "no better than plain" in "\n".join(ur.render(stale))
    # now a world where the baseline's bets that a pattern agrees with always win
    rows, bars = stale_world
    study, _ = _study(rows, bars)
    lucky = {e["ticker"]: e["side"] for e in study.entries(S, 11, 13, 0, 3)
             if ur.pattern_ok("agree", e["sig"], e["side"])}
    assert len(lucky) > 60
    rigged = [dict(r, result=lucky[r["ticker"]])
              if r["t"] == "settle" and r["ticker"] in lucky else r for r in rows]
    out = ur.run_study(rigged, {P: Candles(bars)}, n_boot=10)
    agree = next(c for c in out["cells"] if c["table"] == "D" and c["pattern"] == "agree")
    assert agree["lift"]["lo"] > 0.15 and not agree["no_better_than_baseline"]
    assert agree["nominated"] and "--pattern agree" in agree["command"]
    assert "UD_BTC_E13_11_M3_PAGREE" in agree["command"]
    split = {r["group"]: r for r in out["series"][S]["pattern_split"]}
    assert split["agree"]["wr"] == 1.0 and split["agree"]["lift"]["lo"] > 0.15
    assert split["no_signal"]["lift"]["hi"] < 0


def test_pattern_claim_is_one_row_per_window_at_the_first_pattern(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    claim = ur.pattern_claim(study, S)
    assert sum(r["n"] for r in claim) <= 60
    # flipping every result turns "went that way" into its complement
    flipped = [dict(r, result="no" if r["result"] == "yes" else "yes")
               if r["t"] == "settle" else r for r in rows]
    study2, _ = _study(flipped, bars)
    for a, b in zip(claim, ur.pattern_claim(study2, S)):
        assert a["n"] == b["n"]
        if a["n"]:
            assert a["freq"] == pytest.approx(1 - b["freq"])
            assert a["model"] == pytest.approx(b["model"])


def _claim_by_hand(rows, bars):
    """pattern_claim's rule, restated with updown_model alone."""
    study, _ = _study(rows, bars)
    counts = {1: 0, -1: 0}
    for (series, close), w in study.windows.items():
        (tk, obs), = w.markets.items()
        px = study.px[(series, close)][tk]
        for i, b in enumerate(bars):
            done = b[0] + 60
            if not close - 900 < done <= close - 60:
                continue
            d = um.pattern_signal(bars[:i + 1], 1)["dir"]
            if not d:
                continue
            nxt = next((j for j, o in enumerate(obs) if o.ts >= done), None)
            if nxt is not None and px[nxt] is not None and obs[nxt].ts - done <= 120:
                counts[d] += 1
            break
    return study, counts


def test_pattern_claim_reads_only_candles_inside_the_window_and_the_next_minute(small_world):
    rows, bars = small_world
    study, want = _claim_by_hand(rows, bars)
    got = {r["claim"]: r["n"] for r in ur.pattern_claim(study, S)}
    assert got == {"bullish -> Up": want[1], "bearish -> Down": want[-1]}
    assert want[1] > 5 and want[-1] > 5
    # with minutes 1-4 of every window never logged, a pattern completing then has no
    # observation within two minutes of it - and is not paired with a later, staler one
    def minute(r):
        return int((ur._epoch(r["ts"]) % 900) // 60)
    holed = [r for r in rows if r["t"] == "settle" or not 1 <= minute(r) <= 4]
    study2, want2 = _claim_by_hand(holed, bars)
    got2 = {r["claim"]: r["n"] for r in ur.pattern_claim(study2, S)}
    assert got2 == {"bullish -> Up": want2[1], "bearish -> Down": want2[-1]}
    assert sum(want2.values()) < sum(want.values())


def test_bootstrap_interval_is_seeded_and_brackets_the_mean():
    rng = random.Random(2)
    diffs = [rng.gauss(-0.01, 0.05) for _ in range(400)]
    a = ur._boot_ci(diffs, random.Random(7), 300)
    assert a == ur._boot_ci(diffs, random.Random(7), 300)
    assert a[0] < sum(diffs) / len(diffs) < a[1] < 0
    assert ur._boot_ci([0.1], random.Random(1)) == (None, None)


def test_calibration_scores_are_the_textbook_ones(small_world):
    rows, bars = small_world
    study, _ = _study(rows, bars)
    cal = ur.calibration(study, S, random.Random(1), 20)
    band = cal["bands"][0]
    pairs = []
    for key in study.order:
        w = study.windows[key]
        (tk, obs), = w.markets.items()
        for o, p in zip(obs, study.px[key][tk]):
            if p is not None and 11 <= o.tm < 13:
                pairs.append((p.p[0], (o.yb + o.ya) / 2, w.results[tk] == "yes"))
                break
    assert band["n"] == len(pairs) == 60
    assert band["brier_model"] == pytest.approx(sum((m - y) ** 2 for m, _, y in pairs) / 60)
    assert band["brier_market"] == pytest.approx(sum((k - y) ** 2 for _, k, y in pairs) / 60)
    assert band["logloss_market"] == pytest.approx(
        -sum(math.log(k if y else 1 - k) for _, k, y in pairs) / 60)
    assert band["brier_diff"] == pytest.approx(band["brier_model"] - band["brier_market"])
    assert sum(r["n"] for r in cal["deciles"] if r["by"] == "model") == 60


# ---------------------------------------------------------------------------- fetch
class FakeCoinbase:
    """Coinbase's candles endpoint: newest first, [time, low, high, open, close, volume],
    at most 300 rows, start and end inclusive."""

    def __init__(self, fail_at=(), error_at=(), missing=()):
        self.calls, self.fail_at, self.error_at = [], set(fail_at), set(error_at)
        self.missing = set(missing)

    def __call__(self, url, params):
        assert url.endswith("/products/BTC-USD/candles") and params["granularity"] == 60
        lo, hi = int(ur._epoch(params["start"])), int(ur._epoch(params["end"]))
        assert (hi - lo) // 60 + 1 <= 300 and lo % 60 == 0
        self.calls.append(lo)
        if lo in self.fail_at:
            raise ConnectionError("boom")
        if lo in self.error_at:
            return {"message": "rate limit exceeded"}
        return [[t, 99.0, 101.0, 100.0, 100.5, 3.0] for t in range(hi, lo - 1, -60)
                if t not in self.missing]


def _no_sleep(_):
    pass


def test_fetch_pages_300_a_request_and_resumes_without_asking_again(tmp_path):
    path = tmp_path / "c" / "BTC-USD_1m.jsonl"
    page = ur.PAGE_S
    start, end = 10 * page + 600, 14 * page + 120          # touches pages 10..14
    fake = FakeCoinbase()
    said = []
    c = ur.fetch_range(P, start, end, fake, path, now_ts=100 * page, sleep=_no_sleep,
                       say=said.append)
    assert fake.calls == [k * page for k in range(10, 15)]
    assert c["pages"] == 5 and c["bars"] == 1500 and c["complete"] and c["errors"] == 0
    bars, pages, bad = ur.read_candle_file(path)
    assert len(bars) == 1500 and pages == {k * page for k in range(10, 15)} and bad == 0
    assert Candles(bars).t == list(range(10 * page, 15 * page, 60))
    assert Candles(bars).bars[0][1:] == (100.0, 101.0, 99.0, 100.5)    # o, h, l, c
    # again: nothing is requested, nothing is written
    size = path.stat().st_size
    again = FakeCoinbase()
    c = ur.fetch_range(P, start, end, again, path, now_ts=100 * page, sleep=_no_sleep)
    assert again.calls == [] and c["skipped"] == 5 and c["requests"] == 0
    assert path.stat().st_size == size
    # a longer span later: only the new pages are requested
    more = FakeCoinbase()
    ur.fetch_range(P, start - page, end + 2 * page, more, path, now_ts=100 * page,
                   sleep=_no_sleep)
    assert more.calls == [9 * page, 15 * page, 16 * page]


def test_fetch_stops_at_a_failing_page_keeps_what_it_has_and_resumes_there(tmp_path):
    path = tmp_path / "BTC-USD_1m.jsonl"
    page = ur.PAGE_S
    slept = []
    fake = FakeCoinbase(fail_at={12 * page})
    c = ur.fetch_range(P, 10 * page, 14 * page, fake, path, now_ts=100 * page,
                       sleep=slept.append, say=lambda m: None)
    assert not c["complete"] and c["stopped_at"] == 12 * page
    assert c["errors"] == ur.FETCH_TRIES and c["pages"] == 2
    assert fake.calls == [10 * page, 11 * page] + [12 * page] * ur.FETCH_TRIES
    assert len(slept) == 2 + ur.FETCH_TRIES and all(s > 0 for s in slept)
    assert ur.read_candle_file(path)[1] == {10 * page, 11 * page}
    ok = FakeCoinbase()
    c = ur.fetch_range(P, 10 * page, 14 * page, ok, path, now_ts=100 * page,
                       sleep=_no_sleep)
    assert ok.calls == [12 * page, 13 * page, 14 * page] and c["complete"]
    assert len(Candles(ur.read_candle_file(path)[0])) == 5 * 300


def test_fetch_an_error_object_is_a_failure_not_an_empty_page(tmp_path):
    path = tmp_path / "BTC-USD_1m.jsonl"
    page = ur.PAGE_S
    fake = FakeCoinbase(error_at={10 * page})
    c = ur.fetch_range(P, 10 * page, 11 * page, fake, path, now_ts=100 * page,
                       sleep=_no_sleep, say=lambda m: None)
    assert not c["complete"] and c["stopped_at"] == 10 * page and c["pages"] == 0
    assert ur.read_candle_file(path) == ([], set(), 0)
    # a page that truly comes back empty is not marked done either: it is asked again
    empty = FakeCoinbase(missing=set(range(10 * page, 11 * page, 60)))
    c = ur.fetch_range(P, 10 * page, 11 * page - 60, empty, path, now_ts=100 * page,
                       sleep=_no_sleep)
    assert c["empty"] == 1 and c["complete"] and ur.read_candle_file(path)[1] == set()


def test_fetch_never_stores_the_forming_minute_and_refetches_the_open_page(tmp_path):
    path = tmp_path / "BTC-USD_1m.jsonl"
    page = ur.PAGE_S
    now = 10 * page + 30 * 60 + 20                         # 30 minutes into page 10
    fake = FakeCoinbase(missing={9 * page + 600})          # Coinbase omits a quiet minute
    c = ur.fetch_range(P, 9 * page, now + 5000, fake, path, now_ts=now, sleep=_no_sleep)
    assert fake.calls == [9 * page, 10 * page]             # nothing past the present
    bars, pages, _ = ur.read_candle_file(path)
    assert pages == {9 * page}                             # 299 bars, still a whole page
    assert max(b[0] for b in bars) == 10 * page + 29 * 60  # the 30th minute is forming
    assert c["bars"] == 299 + 30
    later = FakeCoinbase()
    ur.fetch_range(P, 9 * page, now + 5000, later, path, now_ts=now + 3600,
                   sleep=_no_sleep)
    assert later.calls == [10 * page]
    cs = Candles(ur.read_candle_file(path)[0])
    assert len(cs) == 299 + 90 and len(set(cs.t)) == len(cs.t)


def test_read_candle_file_skips_torn_and_foreign_lines(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_bytes(b'[60,1,2,0.5,1.5]\n{"page":0,"n":1}\n[120,1,2\n"text"\n\n{"x":1}\n'
                     b'[180,1.5,2,1,1.2,99]\n')
    bars, pages, bad = ur.read_candle_file(path)
    assert bars == [(60, 1, 2, 0.5, 1.5), (180, 1.5, 2, 1, 1.2)] and pages == {0}
    assert bad == 3
    assert ur.read_candle_file(tmp_path / "missing.jsonl") == ([], set(), 0)


# ---------------------------------------------------------------------------- commands
def _write_log(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_cmd_fetch_then_cmd_study_end_to_end(tmp_path, small_world):
    rows, bars = small_world
    log, cdir, out = tmp_path / "stage0_crypto.jsonl", tmp_path / "candles", tmp_path / "s.json"
    _write_log(log, rows)
    by_t = {b[0]: b for b in bars}
    asked = []

    def get(url, params):
        assert "BTC-USD" in url
        lo, hi = int(ur._epoch(params["start"])), int(ur._epoch(params["end"]))
        asked.append(lo)
        return [[t, by_t[t][3], by_t[t][2], by_t[t][1], by_t[t][4], 1.0]
                for t in range(hi, lo - 1, -60) if t in by_t]
    first_obs = min(ur._epoch(r["ts"]) for r in rows if r["t"] == "obs")
    last_close = max(ur._epoch(r["close_ts"]) for r in rows if r["t"] == "obs")
    said = []
    rc = ur.cmd_fetch(log, None, cdir, get=get, now_ts=last_close + 3600, sleep=_no_sleep,
                      say=said.append)
    assert rc == 0 and said[-1] == "fetch: done"
    # the span starts early enough for a settled volatility at the first observation
    assert min(asked) <= first_obs - ur.SIGMA_BARS * 60
    assert max(asked) <= last_close
    held = Candles(ur.read_candle_file(cdir / "BTC-USD_1m.jsonl")[0])
    assert held.sigma_at(first_obs)[0] == pytest.approx(Candles(bars).sigma_at(first_obs)[0])
    lines = []
    assert ur.cmd_study(log, None, cdir, out, say=lines.append) == 0
    text = "\n".join(lines)
    assert all(ord(ch) < 128 for ch in text)
    assert text.index("DATA COVERAGE") < text.index("TABLE A") < text.index("TABLE B") \
        < text.index("TABLE C") < text.index("TABLE D") < text.index("VERDICT")
    assert "no rotation archive found" in text and "windows: 60" in text
    saved = json.loads(out.read_text(encoding="utf-8"))
    direct = ur.run_study(rows, {P: Candles(bars)})
    assert saved["coverage"]["windows"] == 60
    assert saved["coverage"]["series"][S]["with_candles"] == 60
    assert [c["all"] for c in saved["cells"]] == [c["all"] for c in direct["cells"]]
    assert saved["sources"] == [str(log)]
    assert not list(tmp_path.glob("*.tmp"))


def test_study_without_candles_says_run_fetch_and_bets_nothing(tmp_path, small_world):
    rows, _ = small_world
    log = tmp_path / "stage0_crypto.jsonl"
    _write_log(log, rows)
    lines = []
    assert ur.cmd_study(log, None, tmp_path / "none", None, say=lines.append) == 0
    text = "\n".join(lines)
    assert "no candles for BTC-USD" in text and "updown_research.py fetch" in text
    assert "NOTHING IS NOMINATED" in text and "cells tested (>= 30 windows on the first " \
        "part): 0" in text


def test_study_of_nothing_says_so(tmp_path):
    lines = []
    assert ur.cmd_study(tmp_path / "absent.jsonl", None, tmp_path, None,
                        say=lines.append) == 0
    text = "\n".join(lines)
    assert "is missing" in text and "no 15-minute windows found" in text
    assert "NOTHING IS NOMINATED" in text
    assert ur.cmd_fetch(tmp_path / "absent.jsonl", None, tmp_path, get=None,
                        say=lines.append) == 1


def test_coverage_counts_windows_without_results_or_candles(small_world):
    rows, bars = small_world
    part = [r for r in rows if not (r["t"] == "settle" and int(r["ticker"][-8:-3]) % 2)]
    half = [b for b in bars if b[0] < bars[-1][0] - 450 * 60]      # candles stop early
    out = ur.run_study(part, {P: Candles(half)}, n_boot=10)
    cov = out["coverage"]["series"][S]
    assert cov["windows"] == 60 and cov["with_result"] == 30
    assert 20 <= cov["with_candles"] <= 31
    assert any("could be priced" in w for w in out["warnings"])
    assert any("settle result" in w for w in out["warnings"])
    base = next(c for c in out["cells"] if c["table"] == "B" and c["margin"] == 0)
    assert base["unsettled"] > 0 and base["all"]["n"] + base["unsettled"] <= cov["with_candles"]


def test_selftest_passes(capsys):
    assert ur._selftest() == 0
    assert "selftest: OK" in capsys.readouterr().out
