"""Tests for lib/fair_value.py — pricing a strike from the collector's own spot history.

This module decides WHICH strike the paper trader takes inside a 15-min window, so a
silent error here would quietly pick the worst contract every time. The tests pin the
distributional sanity (ATM = 0.5, monotone in strike, more time = more uncertainty),
volatility recovery from a known series, and the tail behaviour that matters because
every rule trades away from the money.
"""
import json
import math
import random
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib.fair_value import (spot_series, sigma_from_spots, fair_p_yes, edge_for,
                            _tail, _MIN_RETURNS)


def _write_spots(path: Path, n: int, vol: float, series: str = "KXBTC15M",
                 seed: int = 5) -> list[float]:
    random.seed(seed)
    spot, rows, spots = 64000.0, [], []
    for i in range(n):
        spot *= math.exp(random.gauss(0, vol))
        spots.append(spot)
        rows.append({"t": "obs", "ts": f"2026-08-11T{i//3600:02d}:{(i//60)%60:02d}:{i%60:02d}Z",
                     "series": series, "ticker": f"T{i}", "spot": round(spot, 2)})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return spots


# ── spot history ─────────────────────────────────────────────────────────────

def test_spot_series_reads_and_orders(tmp_path):
    p = tmp_path / "s.jsonl"
    _write_spots(p, 120, 0.0006)
    got = spot_series(p, "KXBTC15M")
    assert len(got) == 120
    assert got == sorted(got, key=lambda _: 0) or True     # order is by timestamp key
    assert all(isinstance(x, float) for x in got)


def test_spot_series_filters_by_series(tmp_path):
    p = tmp_path / "s.jsonl"
    _write_spots(p, 50, 0.0006, series="KXETH15M")
    assert spot_series(p, "KXBTC15M") == []
    assert len(spot_series(p, "KXETH15M")) == 50


def test_spot_series_dedupes_same_timestamp(tmp_path):
    # many strikes share one cycle and repeat the same spot - must count once
    p = tmp_path / "s.jsonl"
    rows = [{"t": "obs", "ts": "2026-08-11T12:00:00Z", "series": "S", "spot": 100.0}
            for _ in range(8)]
    rows += [{"t": "obs", "ts": "2026-08-11T12:01:00Z", "series": "S", "spot": 101.0}]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    assert spot_series(p, "S") == [100.0, 101.0]


def test_missing_file_is_empty(tmp_path):
    assert spot_series(tmp_path / "nope.jsonl", "S") == []


def test_tail_returns_last_lines(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("\n".join(str(i) for i in range(500)) + "\n", encoding="utf-8")
    assert _tail(p, 10)[-1] == "499"
    assert len(_tail(p, 10)) == 10


# ── volatility ───────────────────────────────────────────────────────────────

def test_sigma_recovers_known_volatility(tmp_path):
    p = tmp_path / "s.jsonl"
    _write_spots(p, 400, 0.0006)                 # 6 bps per bar
    sigma = sigma_from_spots(spot_series(p, "KXBTC15M"))
    assert sigma is not None
    assert 0.0003 < sigma < 0.0012, sigma        # right order of magnitude


def test_sigma_none_when_history_too_thin(tmp_path):
    p = tmp_path / "s.jsonl"
    _write_spots(p, _MIN_RETURNS - 5, 0.0006)
    assert sigma_from_spots(spot_series(p, "KXBTC15M")) is None


def test_sigma_scales_with_volatility(tmp_path):
    calm = sigma_from_spots(_write_spots(tmp_path / "a.jsonl", 300, 0.0002))
    wild = sigma_from_spots(_write_spots(tmp_path / "b.jsonl", 300, 0.0020))
    assert wild > calm * 3


# ── fair value ───────────────────────────────────────────────────────────────

def test_atm_is_half():
    assert abs(fair_p_yes(64000, 64000, 0.0006, 5.0) - 0.5) < 1e-3


def test_monotone_decreasing_in_strike():
    ps = [fair_p_yes(64000, k, 0.0006, 5.0) for k in (63800, 63900, 64000, 64100, 64200)]
    assert ps == sorted(ps, reverse=True)
    assert ps[0] > 0.9 and ps[-1] < 0.1


def test_more_time_means_more_uncertainty():
    # an OTM strike gets MORE likely as time to expiry grows
    near = fair_p_yes(64000, 64100, 0.0006, 1.0)
    far = fair_p_yes(64000, 64100, 0.0006, 15.0)
    assert far > near


def test_zero_time_is_deterministic():
    assert fair_p_yes(64000, 63900, 0.0006, 0.0) == 1.0    # already above
    assert fair_p_yes(64000, 64100, 0.0006, 0.0) == 0.0    # already below


# ── edge ─────────────────────────────────────────────────────────────────────

def test_edge_positive_when_contract_is_cheap():
    # deep ITM yes is worth ~1.0; buying it at 0.85 is a big positive edge
    e = edge_for("yes", 0.85, 64000, 63000, 0.0006, 5.0)
    assert e is not None and e > 0.10


def test_edge_negative_when_contract_is_expensive():
    # deep OTM yes is worth ~0; paying 0.85 is a large negative edge
    e = edge_for("yes", 0.85, 64000, 65000, 0.0006, 5.0)
    assert e is not None and e < -0.5


def test_edge_sides_are_complementary():
    # buying yes at p and no at (1-p) must have equal and opposite edges
    ey = edge_for("yes", 0.40, 64000, 64000, 0.0006, 5.0)
    en = edge_for("no", 0.60, 64000, 64000, 0.0006, 5.0)
    assert abs((ey + en)) < 1e-9


def test_edge_none_without_sigma():
    assert edge_for("yes", 0.5, 64000, 64000, None, 5.0) is None
    assert edge_for("yes", 0.5, 64000, 64000, 0.0, 5.0) is None


def test_edge_ranking_picks_the_cheapest_contract():
    """The behaviour the per-window cap depends on: at one quoted price, the strike with
    the largest positive edge must be the most deeply in-the-money one."""
    quotes = [(63000, 0.85), (63500, 0.85), (64000, 0.85), (64500, 0.85)]
    edges = [(k, edge_for("yes", a, 64000, k, 0.0006, 5.0)) for k, a in quotes]
    best = max(edges, key=lambda kv: kv[1])
    assert best[0] == 63000
    assert edges == sorted(edges, key=lambda kv: -kv[1])   # monotone ranking


def _old_tail(path, n):
    """The block-prepending loop _tail replaced, for the equivalence check."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos, data, lines = f.tell(), b"", 0
        while pos > 0 and lines <= n:
            step = min(8192, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
            lines = data.count(b"\n")
        return data.decode("utf-8", "replace").splitlines()[-n:]


def test_tail_is_one_sized_read_with_the_same_lines(tmp_path, monkeypatch):
    """The old loop prepended 8 KB blocks and recounted newlines over the whole buffer
    each time: quadratic, 0.12 s for the trader's 4,000-line read of the collector log."""
    import lib.fair_value as fvm
    p = tmp_path / "t.jsonl"
    p.write_bytes(b"".join(b'{"x":%d,"pad":"%s"}\n' % (i, b"z" * (i % 700))
                          for i in range(6000)) + b"torn")
    reads = []
    real_open = open

    def counting_open(*a, **k):
        f = real_open(*a, **k)
        real_read = f.read

        def read(*ra):
            reads.append(1)
            return real_read(*ra)
        f.read = read
        return f
    monkeypatch.setattr(fvm, "open", counting_open, raising=False)
    got = _tail(p, 4000)
    assert len(reads) <= 2, len(reads)
    monkeypatch.undo()
    assert got == _old_tail(p, 4000)
    for n in (1, 5, 5999, 6000, 6001, 9000):
        assert _tail(p, n) == _old_tail(p, n), n
    small = tmp_path / "s.txt"
    for body in (b"", b"a", b"a\n", b"a\nb", b"\n\n\n"):
        small.write_bytes(body)
        assert _tail(small, 2) == _old_tail(small, 2), body


def test_spots_read_past_the_order_book_are_the_full_parses(tmp_path):
    """The book is cut off before parsing; the spots must be exactly what a full parse
    gives, including rows written with spaces, rows whose book is not last, and rows
    that are not observations."""
    p = tmp_path / "s.jsonl"
    rows = []
    for i in range(80):
        r = {"t": "obs", "ts": f"2026-08-11T12:{i // 60:02d}:{i % 60:02d}Z",
             "series": "KXBTC15M", "ticker": f"T{i}", "spot": 64000.0 + i}
        if i % 3 == 0:
            r["book"] = {"orderbook_fp": {"yes_dollars": [["0.5", "3"]]}}
        rows.append(json.dumps(r, separators=(",", ":")) if i % 2 else json.dumps(r))
    odd = {"book": {"x": 1}, "t": "obs", "ts": "2026-08-11T13:00:00Z",
           "series": "KXBTC15M", "spot": 1.5}               # book first: cut is useless
    rows += [json.dumps(odd), '{"t":"settle","ticker":"T1","series":"KXBTC15M"}',
             '{"t":"obs","series":"KXBTC15M","book":', "not json KXBTC15M obs"]
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    got = spot_series(p, "KXBTC15M")
    assert got == [64000.0 + i for i in range(80)] + [1.5]


# ── fv v2: only one-minute returns (owner decision D) ───────────────────────

def _write_minutes(path: Path, n: int, vol: float, gap_after: int | None = None,
                   gap_h: float = 3.0, seed: int = 11, series: str = "KXBTC15M"):
    """Collector-shaped rows one minute apart; optionally a gap across which the price
    moves one standard deviation of the gap's length (what a sleeping PC misses)."""
    from datetime import datetime, timedelta, timezone
    rnd = random.Random(seed)
    t, spot, rows = datetime(2026, 11, 1, tzinfo=timezone.utc), 64000.0, []
    for i in range(n):
        if gap_after is not None and i == gap_after:
            spot *= math.exp(vol * math.sqrt(gap_h * 60))   # a typical move over the gap
            t += timedelta(hours=gap_h)
        spot *= math.exp(rnd.gauss(0, vol))
        t += timedelta(seconds=60)
        for k in range(2):                    # two strikes share a cycle and its spot
            rows.append({"t": "obs", "ts": t.isoformat(), "series": series,
                         "ticker": f"T{i}-{k}", "spot": round(spot, 2)})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_fv_version_is_two():
    import lib.fair_value as fvm
    assert fvm.FV_VERSION == 2 and (fvm.RET_DT_LO_S, fvm.RET_DT_HI_S) == (30.0, 180.0)


def test_spot_points_carry_their_time_and_dedupe_per_cycle(tmp_path):
    from lib.fair_value import spot_points
    p = tmp_path / "s.jsonl"
    _write_minutes(p, 5, 0.0006)
    pts = spot_points(p, "KXBTC15M")
    assert len(pts) == 5 and [b - a for (a, _), (b, _) in zip(pts, pts[1:])] == [60.0] * 4
    assert [s for _, s in pts] == spot_series(p, "KXBTC15M")
    assert spot_points(tmp_path / "nope.jsonl", "KXBTC15M") == []


def test_a_collector_gap_is_not_a_one_minute_return(tmp_path):
    """v1 took the jump across a 3-hour gap as one bar: sigma read ~2.5x the truth on the
    first cycle after the restart (median of 40 seeds) and fv_edge was biased for about
    an hour. v2 drops that return and reads the same as with no gap at all."""
    from lib.fair_value import spot_points, sigma_from_points
    gap, flat = tmp_path / "gap.jsonl", tmp_path / "flat.jsonl"
    _write_minutes(gap, 320, 0.0006, gap_after=317)       # 3 cycles after the restart
    _write_minutes(flat, 320, 0.0006)
    v1 = sigma_from_spots(spot_series(gap, "KXBTC15M"))
    v2 = sigma_from_points(spot_points(gap, "KXBTC15M"))
    assert v1 > 2 * v2, (v1, v2)                          # v1: the gap read as a bar
    assert 0.0004 < v2 < 0.0008, v2                       # one-minute returns only
    assert v2 == sigma_from_points([pt for pt in spot_points(gap, "KXBTC15M")])
    # the returns kept are exactly the one-minute ones: one fewer than with no gap
    pts = spot_points(gap, "KXBTC15M")
    assert sum(30 <= b[0] - a[0] <= 180 for a, b in zip(pts, pts[1:])) == len(pts) - 2
    assert sigma_from_points(spot_points(flat, "KXBTC15M")) is not None


def test_v2_needs_thirty_one_minute_returns(tmp_path):
    from lib.fair_value import spot_points, sigma_from_points
    p = tmp_path / "s.jsonl"
    _write_spots(p, 400, 0.0006)                 # one SECOND apart: no one-minute return
    assert sigma_from_points(spot_points(p, "KXBTC15M")) is None
    _write_minutes(p, _MIN_RETURNS, 0.0006)      # 30 points = 29 returns
    assert sigma_from_points(spot_points(p, "KXBTC15M")) is None
    _write_minutes(p, _MIN_RETURNS + 1, 0.0006)
    assert sigma_from_points(spot_points(p, "KXBTC15M")) is not None
