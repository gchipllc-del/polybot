"""paper_trader - the crypto forward trader's safety net: what a crash, a second copy or a
stalled cycle may cost, each pinned. No test here changes what a frozen rule trades."""
import json
import os
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import paper_trader as pt  # noqa: E402
import shadow_book as sb  # noqa: E402
import stage0_collector as s0  # noqa: E402
from lib import single_instance as si  # noqa: E402

T0 = datetime(2026, 11, 25, 12, 0, 20, tzinfo=timezone.utc)
CLOSE = datetime(2026, 11, 25, 12, 15, tzinfo=timezone.utc)
GOOD = {"regime": "good", "mult": 1.0}


CLOCK = {"now": T0}           # what the trader's wall clock reads; cycle() moves it


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    """Only the frozen rules, no fair-value history, and a wall clock that agrees with
    the injected `now`: nothing here may depend on the overlay file, the collector log
    or the date of the machine the suite runs on."""
    monkeypatch.setattr(pt, "_rules",
                        lambda: (list(sb.RULES), sb.BANDS, sb.kalshi_taker_fee))
    monkeypatch.setattr(s0, "LOG", tmp_path / "no_stage0.jsonl")
    monkeypatch.setattr(pt, "_STRANDED_RETRY", {})
    monkeypatch.setitem(CLOCK, "now", T0)
    monkeypatch.setattr(pt, "_now_iso", lambda: CLOCK["now"].isoformat())


def exchange(yes_ask, close=CLOSE, settled=(), lookup=None, historical=None):
    """One market per series per window, the live venue's shape. lookup / historical:
    {ticker: result} served by GET /markets/{ticker} and /historical/markets/{ticker};
    a ticker in neither answers 404, as Kalshi does."""
    def get(url, params=None):
        params = params or {}
        if "/markets/" in url:
            tk = url.rsplit("/", 1)[1]
            table = historical if "/historical/" in url else lookup
            if table is None or tk not in table:
                raise ConnectionError(f"404 Client Error: Not Found for url: {url}")
            return {"market": {"ticker": tk, "result": table[tk]}}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV-" + params["series_ticker"]}]}
        if url.endswith("/markets") and "event_ticker" in params:
            s = params["event_ticker"][3:]
            return {"markets": [{"ticker": f"{s}-26NOV251215-15", "floor_strike": 101000.0,
                                 "close_time": close.isoformat(),
                                 "yes_ask_dollars": yes_ask,
                                 "no_ask_dollars": round(1.02 - yes_ask, 2)}]}
        if url.endswith("/markets"):
            return {"markets": [m for m in settled
                                if m["ticker"].startswith(params["series_ticker"])]}
        if "coinbase" in url:
            return {"data": {"amount": "101100.0"}}
        raise AssertionError(url)
    return get


def cycle(path, yes_ask, minute=0, **kw):
    kw.setdefault("get", exchange(yes_ask))
    kw.setdefault("depth_fn", lambda t, s, p: 100.0)
    kw.setdefault("regime_fn", lambda: GOOD)
    CLOCK["now"] = T0 + timedelta(minutes=minute)
    return pt.run_cycle(now=CLOCK["now"], path=path, **kw)


def tear_last_row(path: Path, tail: bytes = b"") -> None:
    """What a power cut in the middle of an append leaves: half of the last row and no
    newline (on Windows often followed by a run of NUL bytes)."""
    data = path.read_bytes()
    last = data.rstrip(b"\n").rfind(b"\n") + 1
    path.write_bytes(data[: last + (len(data) - last) // 2] + tail)


def opens(path):
    return [(r["series"], r["price"]) for r in pt._load(path) if r.get("t") == "open"]


# ── a torn last row costs that row, not the next one as well ─────────────────

@pytest.mark.parametrize("tail", [b"", b"\x00" * 300], ids=["cut", "cut+NULs"])
def test_a_torn_last_row_does_not_swallow_the_next_cycles_row(tmp_path, tail):
    """The first row written after a torn one is the re-entry of the very bet whose row
    was torn. Glued onto the fragment it was unreadable too, so the bet was taken a THIRD
    time a cycle later at yet another price - or never, once its market had closed."""
    p = tmp_path / "paper.jsonl"
    assert cycle(p, 0.55, 0)["opened"] == 2          # CONTROL on both series at 0.55
    tear_last_row(p, tail)                           # the ETH row is cut mid-write
    assert cycle(p, 0.58, 1)["opened"] == 1          # restart: the torn bet, re-taken
    assert opens(p) == [("KXBTC15M", 0.55), ("KXETH15M", 0.58)]
    assert cycle(p, 0.61, 2)["opened"] == 0          # the ledger holds it: taken once
    assert opens(p) == [("KXBTC15M", 0.55), ("KXETH15M", 0.58)]


def test_append_writes_whole_lf_rows_and_nothing_for_no_rows(tmp_path):
    p = tmp_path / "sub" / "paper.jsonl"
    pt._append([], p)
    assert not p.exists()                            # an idle cycle creates nothing
    pt._append([{"t": "open", "ticker": "T", "rule": "R"}, {"t": "close"}], p)
    assert p.read_bytes() == b'{"t":"open","ticker":"T","rule":"R"}\n{"t":"close"}\n'


# ── one trader per ledger ─────────────────────────────────────────────────────

HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from lib import single_instance as si
si.hold(sys.argv[2])
print("HOLDING", flush=True)
time.sleep(60)
"""


@pytest.fixture
def lock_dir(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    monkeypatch.setenv("POLYBOT_LOCK_DIR", str(d))
    yield d
    si.release("paper_trader")


def live_twin(lock_dir):
    """Another OS process that holds the trader's lock, as the scheduled task does."""
    twin = subprocess.Popen([sys.executable, "-c", HOLDER, str(ROOT), "paper_trader"],
                            env=dict(os.environ, POLYBOT_LOCK_DIR=str(lock_dir)),
                            stdout=subprocess.PIPE, text=True)
    assert twin.stdout.readline().strip() == "HOLDING"
    return twin


def stop(twin):
    twin.kill()
    twin.wait(timeout=10)
    twin.stdout.close()


@pytest.mark.parametrize("cmd", ["cycle", "run"])
def test_a_second_trader_stands_down_before_it_trades(cmd, lock_dir, monkeypatch, capsys):
    """Two overlapping cycles both read the ledger before either appends, so both book
    the same entries: 4 open rows for 2 positions with two real processes."""
    def never(*a, **k):
        raise AssertionError("a second copy must not trade")
    monkeypatch.setattr(pt, "run_cycle", never)
    monkeypatch.setattr(pt, "run_loop", never)
    monkeypatch.setattr(sys, "argv", ["paper_trader.py", cmd])
    twin = live_twin(lock_dir)
    try:
        assert pt.main() == 1
    finally:
        stop(twin)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("not starting: paper_trader is already "
                                               f"running (pid {twin.pid})")


def test_the_only_trader_takes_the_lock_and_a_real_second_process_exits_nonzero(
        lock_dir, tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(pt, "run_cycle", lambda **kw: ran.append(kw) or {
        "opened": 0, "closed": 0, "open_now": 0, "skipped": {}})
    monkeypatch.setattr(sys, "argv", ["paper_trader.py", "cycle"])
    assert pt.main() == 0 and len(ran) == 1
    assert "paper_trader" in si._HELD                 # held until this process exits
    # the real command line, as Task Scheduler or a second console would start it. If it
    # did NOT stand down it would trade: so it gets a scratch ledger and a dead proxy.
    env = dict(os.environ, POLYBOT_LOCK_DIR=str(lock_dir),
               PAPER_CRYPTO_LEDGER=str(tmp_path / "twin_ledger.jsonl"),
               PAPER_CRYPTO_HEARTBEAT=str(tmp_path / "twin_heartbeat.json"),
               STAGE0_LOG=str(tmp_path / "twin_stage0.jsonl"),
               HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9",
               NO_PROXY="")
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "paper_trader.py"), "cycle"],
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "already running" in r.stdout, (r.stdout, r.stderr)
    assert not (tmp_path / "twin_ledger.jsonl").exists()


def test_the_lock_never_blocks_a_cycle_function_a_report_or_the_selftest(
        lock_dir, tmp_path, monkeypatch, capsys):
    """Tests, the selftest (which a full healthcheck runs) and the read-only report must
    all work beside the live trader: the lock lives in main() for run/cycle only."""
    twin = live_twin(lock_dir)
    try:
        assert cycle(tmp_path / "p.jsonl", 0.55)["opened"] == 2      # run_cycle itself
        monkeypatch.setattr(pt, "LEDGER", tmp_path / "p.jsonl")
        monkeypatch.setattr(sys, "argv", ["paper_trader.py", "report"])
        assert pt.main() == 0
        assert "PAPER TRADER" in capsys.readouterr().out
        monkeypatch.setattr(pt, "_selftest", lambda: 0)
        monkeypatch.setattr(sys, "argv", ["paper_trader.py", "selftest"])
        assert pt.main() == 0
    finally:
        stop(twin)
    assert "paper_trader" not in si._HELD


# ── the heartbeat: what the last completed cycle did ─────────────────────────

def dead(url, params=None):
    raise ConnectionError("Max retries exceeded with url: " + url)


def heartbeat_of(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_completed_cycle_leaves_a_heartbeat_with_its_counters(tmp_path):
    p, hb = tmp_path / "paper.jsonl", tmp_path / "status" / "paper_crypto_heartbeat.json"
    c = cycle(p, 0.55, heartbeat=hb)
    got = heartbeat_of(hb)
    lag = got.pop("quote_lag_s")
    assert got == {"ts": T0.isoformat(), "took_s": c["took_s"], "opened": 2, "closed": 0,
                   "open_now": 2, "skipped": {}, "ungated": 0, "errors": 0,
                   "last_error": None, "clock_skew_s": None,
                   "overdue": {"n": 0, "oldest": None, "oldest_h": None},
                   "stranded_settled": 0, "strategy_version": 5, "overlay_rules": 0}
    assert sorted(lag) == ["KXBTC15M", "KXETH15M"]
    assert isinstance(got["took_s"], float) and 0 <= got["took_s"] < 5
    assert [f.name for f in hb.parent.iterdir()] == [hb.name]      # no temp file left
    # the next cycle replaces it with its own numbers: one position settles
    # (after the window closes: no market settles before that, and the trader no longer
    # sweeps for results while none of its positions is near its close)
    settled = [{"ticker": "KXBTC15M-26NOV251215-15", "result": "yes"}]
    cycle(p, 0.55, 15, get=exchange(0.55, settled=settled), heartbeat=hb)
    got = heartbeat_of(hb)
    assert (got["ts"], got["opened"], got["closed"], got["open_now"]) == (
        (T0 + timedelta(minutes=15)).isoformat(), 0, 1, 1)


def test_a_trader_whose_every_request_fails_no_longer_looks_like_a_quiet_market(
        tmp_path, capsys):
    """The cycle completes, raises nothing and writes no ledger row - on disk it was
    indistinguishable from a healthy trader with nothing to do, for as long as it lasted."""
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    pt._append([stranded(0, 0.1)], p)                # closed 6 min ago: the sweep runs
    before = p.read_bytes()
    c = cycle(p, 0.55, get=dead, heartbeat=hb)
    assert (c["opened"], c["closed"], c["open_now"]) == (0, 0, 1)
    assert p.read_bytes() == before
    got = heartbeat_of(hb)
    assert got["errors"] == 4                        # 2 market lists + 2 settlement sweeps
    assert got["last_error"].startswith("GET /markets: ConnectionError: Max retries")
    assert c["errors"] == 4 and c["last_error"] == got["last_error"]
    assert capsys.readouterr().out.count("[warn]") == 4       # the console lines stay


def test_failed_spot_requests_are_counted_and_change_nothing_else(tmp_path):
    def no_spot(url, params=None):
        if "coinbase" in url:
            raise TimeoutError("read timed out")
        return exchange(0.55)(url, params)
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    assert cycle(p, 0.55, get=no_spot, heartbeat=hb)["opened"] == 2
    got = heartbeat_of(hb)
    assert got["errors"] == 2 and got["opened"] == 2
    assert got["last_error"] == "GET /v2/prices/ETH-USD/spot: TimeoutError: read timed out"
    assert [r["spot"] for r in pt._load(p)] == [None, None]     # as before the counting


@pytest.fixture
def signed_lookups_fail(monkeypatch):
    """Kalshi auth 'configured', every signed order-book request rejected."""
    import lib.envload
    import lib.kalshi_auth as ka

    def rejected(path, **kw):
        raise PermissionError("401 Client Error: Unauthorized for url: " + path)
    monkeypatch.setattr(lib.envload, "load_env", lambda *a, **k: False)
    monkeypatch.setattr(ka, "can_sign", lambda: True)
    monkeypatch.setattr(ka, "signed_get", rejected)


def test_rejected_order_book_requests_are_counted(tmp_path, signed_lookups_fail):
    """Each failed lookup returned None and the entry went in ungated; the failure
    itself was swallowed. It is still admitted ungated - and now it is counted."""
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    c = pt.run_cycle(get=exchange(0.55), now=T0, path=p, regime_fn=lambda: GOOD,
                     heartbeat=hb)                   # depth_fn=None: the real fetcher
    assert (c["opened"], c["ungated"]) == (2, 2)
    got = heartbeat_of(hb)
    assert got["errors"] == 2 and got["ungated"] == 2
    assert got["last_error"].startswith(
        "orderbook KXETH15M-26NOV251215-15: PermissionError: 401 Client Error")


def test_the_depth_lookup_other_traders_share_is_unchanged(signed_lookups_fail):
    """sleeve_paper calls _depth_fetcher() with no arguments: a failed lookup must still
    answer None, and a callback that itself breaks must not break the lookup."""
    assert pt._depth_fetcher()("T", "yes", 0.5) is None

    def broken(text):
        raise RuntimeError("counter broke")
    assert pt._depth_fetcher(on_error=broken)("T", "yes", 0.5) is None


def test_a_heartbeat_that_cannot_be_written_never_costs_the_cycle(tmp_path, monkeypatch,
                                                                  capsys):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    p = tmp_path / "paper.jsonl"
    assert cycle(p, 0.55, heartbeat=blocker / "hb.json")["opened"] == 2
    assert len(opens(p)) == 2                        # the ledger was written first
    assert "[warn] heartbeat not written" in capsys.readouterr().out

    # Windows: os.replace is refused while a reader holds the file open. Retried...
    hb, real, calls = tmp_path / "hb.json", os.replace, []

    def busy_once(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return real(src, dst)
    monkeypatch.setattr(pt.time, "sleep", lambda s: None)
    monkeypatch.setattr(pt.os, "replace", busy_once)
    assert pt._write_heartbeat(hb, {"ts": "x"}) is True and heartbeat_of(hb) == {"ts": "x"}

    # ... and given up on quietly if it stays refused: the old heartbeat stays whole
    def busy(src, dst):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(pt.os, "replace", busy)
    assert pt._write_heartbeat(hb, {"ts": "y"}) is False and heartbeat_of(hb) == {"ts": "x"}
    assert "[warn] heartbeat not written: PermissionError" in capsys.readouterr().out


def test_the_heartbeat_is_swapped_in_whole_never_written_in_place(tmp_path, monkeypatch):
    hb, seen, real = tmp_path / "paper_crypto_heartbeat.json", [], os.replace
    hb.write_text('{"ts":"old"}', encoding="utf-8")

    def spy(src, dst):
        seen.append((Path(src).name, json.loads(Path(src).read_text(encoding="utf-8")),
                     heartbeat_of(hb)))
        return real(src, dst)
    monkeypatch.setattr(pt.os, "replace", spy)
    cycle(tmp_path / "paper.jsonl", 0.55, heartbeat=hb)
    (tmp_name, new, old), = seen
    assert old == {"ts": "old"} and new["opened"] == 2      # complete before the swap
    assert tmp_name == "paper_crypto_heartbeat.tmp.json"    # matches data/*heartbeat*.json


def test_only_the_real_trader_writes_the_live_heartbeat(tmp_path, monkeypatch, lock_dir,
                                                        capsys):
    """A bare run_cycle (tests, the selftest a full healthcheck runs, a research script)
    must never overwrite the live status file; `cycle` and the run loop must always
    write it."""
    hb = tmp_path / "live_heartbeat.json"
    monkeypatch.setattr(pt, "HEARTBEAT", hb)
    monkeypatch.setattr(pt, "LEDGER", tmp_path / "live.jsonl")
    monkeypatch.setattr(pt, "_depth_fetcher", lambda on_error=None: (lambda t, s, p: 100.0))
    monkeypatch.setattr(pt, "_regime_now", lambda: GOOD)
    cycle(tmp_path / "other.jsonl", 0.55)
    assert not hb.exists()

    # `cycle` and `run` read the REAL clock: give them a market that closes 13 minutes
    # from now, whenever this test runs, and row stamps from the same clock
    real_now = pt.datetime.now(timezone.utc)
    monkeypatch.setattr(pt, "_now_iso", lambda: pt.datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(s0, "_get", exchange(0.55, close=real_now + timedelta(minutes=13)))
    monkeypatch.setattr(sys, "argv", ["paper_trader.py", "cycle"])
    assert pt.main() == 0 and heartbeat_of(hb)["opened"] == 2
    hb.unlink()

    def one_cycle_then_stop(seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(pt.time, "sleep", one_cycle_then_stop)
    monkeypatch.setattr(s0, "_get", dead)
    with pytest.raises(KeyboardInterrupt):
        pt.run_loop()
    got = heartbeat_of(hb)
    # 2 market lists; no settled sweep, because neither open position is near its close
    assert got["errors"] == 2 and got["open_now"] == 2
    line = [ln for ln in capsys.readouterr().out.splitlines() if "opened=" in ln][-1]
    assert line.endswith("ERRORS=2")                 # the loop's own line says so too


# ── the clock and the quote lag: measured, never corrected ───────────────────

class Resp:
    def __init__(self, body, headers):
        self._body, self.headers = body, headers

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def test_the_heartbeat_measures_the_pc_clock_against_kalshi_and_corrects_nothing(
        tmp_path, monkeypatch):
    """Every entry's time band comes from the PC clock, read once per cycle, and nothing
    compared it with anything. Now the heartbeat carries Kalshi's Date header minus the
    PC clock - and the ledger is byte-identical whatever that header says."""
    import requests
    monkeypatch.setattr(s0, "_CLOCK_SAMPLES", deque(maxlen=64))
    monkeypatch.setattr(pt, "_now_iso", lambda: "2026-11-25T12:00:21+00:00")

    def served_with(headers):
        def fake_requests_get(url, params=None, timeout=None):
            return Resp(exchange(0.55)(url, params), headers)
        return fake_requests_get
    ledgers, beats = [], []
    for name, headers in (("an_hour_off", {"Date": formatdate(time.time() + 3600,
                                                               usegmt=True)}),
                          ("no_date", {})):
        monkeypatch.setattr(requests, "get", served_with(headers))
        p, hb = tmp_path / f"{name}.jsonl", tmp_path / f"{name}_hb.json"
        c = pt.run_cycle(now=T0, path=p, depth_fn=lambda t, s, pr: 100.0,
                         regime_fn=lambda: GOOD, heartbeat=hb)      # get: the real _get
        assert c["opened"] == 2
        ledgers.append(p.read_bytes())
        beats.append(heartbeat_of(hb))
    assert abs(beats[0]["clock_skew_s"] - 3600) < 1.1 # Kalshi an hour ahead of the PC
    assert beats[1]["clock_skew_s"] is None           # not measurable: unknown, not 0
    assert ledgers[0] == ledgers[1]                   # same bets, mins_left and bands
    assert [r["mins_left"] for r in pt._load(tmp_path / "an_hour_off.jsonl")] == [14.67] * 2


def test_quote_lag_is_the_time_from_the_clock_reading_to_each_series_quote(tmp_path):
    """The clock is read once, before the ledger is loaded and before any request; a
    quote that arrives seconds later is still banded by it. Measured per series."""
    def slow(url, params=None):
        time.sleep(0.04)
        return exchange(0.55)(url, params)
    hb = tmp_path / "hb.json"
    c = cycle(tmp_path / "paper.jsonl", 0.55, get=slow, heartbeat=hb)
    lag = heartbeat_of(hb)["quote_lag_s"]
    assert lag == c["quote_lag_s"] and sorted(lag) == ["KXBTC15M", "KXETH15M"]
    # lower bounds only, each with 20 ms of slack: the Windows monotonic clock ticks
    # every 15.6 ms
    assert lag["KXBTC15M"] >= 0.06                    # the event list, then its markets
    assert lag["KXETH15M"] >= lag["KXBTC15M"] + 0.10  # + BTC's spot and ETH's two calls
    # + ETH spot; no settled sweep: no position is near its close
    assert heartbeat_of(hb)["took_s"] >= lag["KXETH15M"] + 0.03


def test_a_series_whose_quotes_never_arrived_has_no_lag_rather_than_a_zero(tmp_path):
    def eth_down(url, params=None):
        if (params or {}).get("series_ticker") == "KXETH15M" and url.endswith("/events"):
            raise ConnectionError("reset by peer")
        return exchange(0.55)(url, params)
    hb = tmp_path / "hb.json"
    cycle(tmp_path / "paper.jsonl", 0.55, get=eth_down, heartbeat=hb)
    got = heartbeat_of(hb)
    assert list(got["quote_lag_s"]) == ["KXBTC15M"] and got["errors"] == 1


# ── stranded positions: counted in the heartbeat, nothing else changes ───────

def stranded(i, hours_past_close, rule="CONTROL_midprice"):
    """An entry row as the trader writes it, whose window closed that long before T0."""
    close = T0 - timedelta(hours=hours_past_close)
    return {"t": "open", "ts": (close - timedelta(minutes=12)).isoformat(),
            "ticker": f"KXBTC15M-OLD{i}-15", "series": "KXBTC15M", "rule": rule,
            "band": ">10min", "side": "yes", "price": 0.55, "contracts": 1, "fee": 0.02,
            "mins_left": 12.0, "v": 4}


def test_overdue_counts_open_positions_more_than_an_hour_past_their_close():
    live = {(r["ticker"], r["rule"]): r for r in (
        stranded(0, 0.5), stranded(1, 1.0), stranded(2, 1.02), stranded(3, 66.0))}
    assert pt.overdue_positions(live, T0) == {
        "n": 2, "oldest": "KXBTC15M-OLD3-15", "oldest_h": 66.0}
    assert pt.overdue_positions({}, T0) == {"n": 0, "oldest": None, "oldest_h": None}
    # a row whose close time cannot be worked out is unknown, not overdue - and no crash
    odd = {("A", "R"): {"t": "open", "ticker": "A", "rule": "R"},
           ("B", "R"): {"t": "open", "ts": "not a time", "mins_left": 3.0},
           ("C", "R"): {"t": "open", "ts": T0.isoformat(), "mins_left": None},
           ("D", "R"): dict(stranded(4, 5.0), ts=stranded(4, 5.0)["ts"].replace(
               "+00:00", "Z"))}                      # a Z stamp is read like +00:00
    assert pt.overdue_positions(odd, T0) == {"n": 1, "oldest": "D", "oldest_h": 5.0}


def test_stranded_positions_kalshi_will_not_answer_for_still_show_in_the_heartbeat(
        tmp_path):
    """After an outage longer than the settled sweep reaches back (200 markets = 50 h)
    the open positions are never offered a result again. Since v5 each is looked up
    directly; one Kalshi answers nothing for stays open, holds its slot, and is counted
    as overdue - nothing is ever voided or guessed."""
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    rows = [stranded(i, 66.0 + i) for i in range(8)]
    pt._append(rows, p)
    before = p.read_bytes()
    c = cycle(p, 0.55, heartbeat=hb)                 # every lookup: 404, live and historical
    assert (c["opened"], c["closed"], c["open_now"]) == (0, 0, 8)
    assert c["skipped"] == {"max_concurrent": 2}     # the cap still counts them
    assert p.read_bytes() == before                  # not settled, not voided, not touched
    assert c["errors"] == 16 and c["stranded_settled"] == 0
    assert heartbeat_of(hb)["overdue"] == {
        "n": 8, "oldest": "KXBTC15M-OLD7-15", "oldest_h": 73.0}
    assert c["overdue"] == heartbeat_of(hb)["overdue"]


def test_stranded_positions_are_settled_from_their_own_market(tmp_path):
    """Owner decision B (strategy v5): the 8 positions open when the PC went off for 66+
    hours are scored with their true results and give their slots back, so the trader
    trades again from the next cycle on (a cycle opens before it settles, as always).
    Before, they held all 8 slots indefinitely."""
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    pt._append([stranded(i, 66.0 + i) for i in range(8)], p)
    results = {f"KXBTC15M-OLD{i}-15": ("yes" if i % 2 else "no") for i in range(8)}
    c = cycle(p, 0.55, heartbeat=hb, get=exchange(0.55, lookup=results))
    assert (c["opened"], c["closed"], c["open_now"]) == (0, 8, 0)
    assert c["skipped"] == {"max_concurrent": 2}     # still full when this cycle opened
    assert c["stranded_settled"] == 8 and c["errors"] == 0
    rows = pt._load(p)
    closes = [r for r in rows if r.get("t") == "close"]
    assert [(r["ticker"], r["result"]) for r in closes] == sorted(
        results.items(), key=lambda kv: int(kv[0].split("OLD")[1].split("-")[0]))
    assert all(r["via"] == "market_lookup" and r["v"] == 5 for r in closes)
    assert closes[1]["won"] and closes[1]["pnl"] == round(0.45 - 0.02, 4)
    assert closes[0]["pnl"] == round(-0.55 - 0.02, 4)
    got = heartbeat_of(hb)
    assert got["stranded_settled"] == 8 and got["strategy_version"] == 5
    assert got["overdue"]["n"] == 0
    # the next cycle trades again, and asks for no market: nothing is overdue any more
    asked = []

    def spy(url, params=None):
        asked.append(url)
        return exchange(0.55)(url, params)
    assert cycle(p, 0.55, 1, get=spy)["opened"] == 2
    assert not [u for u in asked if "/markets/" in u]
    assert [r["v"] for r in pt._load(p)[-2:]] == [5, 5]   # entries of this code: v5


def test_a_market_past_the_historical_cutoff_is_read_from_the_historical_endpoint(
        tmp_path):
    p = tmp_path / "paper.jsonl"
    pt._append([stranded(0, 24 * 120.0)], p)         # four months old: gone from /markets
    c = cycle(p, 0.55, get=exchange(0.55, historical={"KXBTC15M-OLD0-15": "yes"}))
    assert c["stranded_settled"] == 1 and c["errors"] == 1     # the live 404, counted
    close = [r for r in pt._load(p) if r.get("t") == "close"][0]
    assert close["result"] == "yes" and close["via"] == "market_lookup"


def test_an_unanswered_market_is_asked_less_and_less_often_not_every_minute(tmp_path):
    """Up to 8 failing lookups every minute forever was the fix risk. Retries back off
    1, 2, 4 ... minutes, then at most once an hour per market."""
    p, asked = tmp_path / "paper.jsonl", []
    pt._append([stranded(0, 70.0)], p)

    def spy(url, params=None):
        if url.endswith("/markets/KXBTC15M-OLD0-15") and "/historical/" not in url:
            asked.append(url)
        return exchange(0.55)(url, params)
    for minute in range(180):
        cycle(p, 0.55, minute, get=spy, depth_fn=lambda t, s, pr: 0.0)   # opens nothing
    assert 6 <= len(asked) <= 10, len(asked)          # 0,1,3,7,15,31,63,123 (+-1 each)
    assert len(pt._load(p)) == 1                      # still open: nothing guessed


def test_a_result_that_is_neither_yes_nor_no_stays_open_and_is_reported(tmp_path):
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    pt._append([stranded(0, 70.0)], p)
    c = cycle(p, 0.55, heartbeat=hb,
              get=exchange(0.55, lookup={"KXBTC15M-OLD0-15": "void"}))
    assert c["stranded_settled"] == 0 and c["open_now"] == 3
    assert heartbeat_of(hb)["unresolved"] == {"KXBTC15M-OLD0-15": "void"}


def test_a_lookup_answer_of_any_shape_never_fails_the_cycle(tmp_path):
    p = tmp_path / "paper.jsonl"
    pt._append([stranded(0, 70.0), stranded(1, 70.0)], p)

    def odd(url, params=None):
        if url.endswith("/markets/KXBTC15M-OLD0-15"):
            return ["not", "a", "market"]
        if url.endswith("/markets/KXBTC15M-OLD1-15"):
            return {"market": None}
        return exchange(0.55)(url, params)
    c = cycle(p, 0.55, get=odd)
    assert c["opened"] == 2 and c["stranded_settled"] == 0 and c["open_now"] == 4


def test_a_late_position_that_settles_this_cycle_is_not_overdue(tmp_path):
    """The PC wakes after 30 hours: everything that closed meanwhile is settled by the
    first cycle, so the first heartbeat must not raise a false alarm."""
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    pt._append([stranded(0, 30.0), stranded(1, 30.0)], p)
    settled = [{"ticker": "KXBTC15M-OLD0-15", "result": "yes"},
               {"ticker": "KXBTC15M-OLD1-15", "result": "no"}]
    c = cycle(p, 0.55, get=exchange(0.55, settled=settled), heartbeat=hb)
    assert c["closed"] == 2 and heartbeat_of(hb)["overdue"]["n"] == 0


def test_the_loop_line_names_overdue_positions(tmp_path, monkeypatch, lock_dir, capsys):
    monkeypatch.setattr(pt, "HEARTBEAT", tmp_path / "hb.json")
    monkeypatch.setattr(pt, "LEDGER", tmp_path / "live.jsonl")
    monkeypatch.setattr(pt, "_depth_fetcher", lambda on_error=None: (lambda t, s, p: 100.0))
    monkeypatch.setattr(pt, "_regime_now", lambda: GOOD)
    monkeypatch.setattr(pt, "run_cycle", lambda **kw: _real_cycle(now=T0, **kw))
    monkeypatch.setattr(s0, "_get", exchange(0.55))
    pt._append([stranded(i, 66.0) for i in range(3)], pt.LEDGER)

    def one_cycle_then_stop(seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(pt.time, "sleep", one_cycle_then_stop)
    with pytest.raises(KeyboardInterrupt):
        pt.run_loop()
    line = [ln for ln in capsys.readouterr().out.splitlines() if "opened=" in ln][-1]
    assert "opened=2" in line and line.endswith("OVERDUE=3")


_real_cycle = pt.run_cycle


def test_an_overdue_count_that_cannot_be_worked_out_is_a_missing_key_not_a_null(
        tmp_path, monkeypatch):
    """Readers treat a missing key as unknown. A null block would only trip them up, and
    a status figure must never be able to fail a cycle whose rows are already written."""
    def broken(live, now):
        raise RuntimeError("cannot tell")
    monkeypatch.setattr(pt, "overdue_positions", broken)
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    c = cycle(p, 0.55, heartbeat=hb)
    assert c["opened"] == 2 and len(opens(p)) == 2 and c["overdue"] is None
    got = heartbeat_of(hb)
    assert "overdue" not in got and got["opened"] == 2


def test_counting_a_failed_request_never_replaces_its_error(tmp_path, monkeypatch):
    """The settle sweep's own handler must still see the request's exception even if the
    bookkeeping around it breaks."""
    def broken(what, e):
        raise RuntimeError("bookkeeping broke")
    monkeypatch.setattr(pt, "_request_error", broken)
    seen = []

    def failing_sweep(series, get):
        try:
            get("https://x.invalid/trade-api/v2/markets", {"series_ticker": series})
        except Exception as e:  # noqa: BLE001
            seen.append(type(e).__name__)
            raise
    monkeypatch.setattr(s0, "fetch_settled", failing_sweep)

    def sweep_down(url, params=None):
        if "x.invalid" in url:
            raise ConnectionError("down")
        return exchange(0.55)(url, params)
    p = tmp_path / "paper.jsonl"
    pt._append([stranded(0, 0.1)], p)                # near its close: the sweep runs
    c = cycle(p, 0.55, get=sweep_down)
    assert seen == ["ConnectionError", "ConnectionError"]
    assert c["opened"] == 2 and c["errors"] == 2 and c["last_error"] == "request failed"


# ── the ledger is read once per process, then only what was appended ─────────

class CountingJson:
    """Stands in for the json module inside paper_trader: counts rows decoded."""
    def __init__(self):
        self.loads_calls = 0

    def loads(self, s, *a, **k):
        self.loads_calls += 1
        return json.loads(s, *a, **k)

    def __getattr__(self, name):
        return getattr(json, name)


def history(n_windows):
    """n_windows settled CONTROL bets on BTC, as the trader writes them."""
    rows = []
    for i in range(n_windows):
        o = {"t": "open", "ts": (T0 - timedelta(days=30, minutes=-15 * i)).isoformat(),
             "ticker": f"KXBTC15M-OLD{i}-15", "series": "KXBTC15M",
             "rule": "CONTROL_midprice", "band": ">10min", "side": "yes", "price": 0.55,
             "contracts": 1, "fee": 0.02, "mins_left": 12.0, "v": 4}
        rows += [o, {"t": "close", "ts": o["ts"], "ticker": o["ticker"], "rule": o["rule"],
                     "side": "yes", "price": 0.55, "result": "no", "won": False,
                     "pnl": -0.57}]
    return rows


def test_a_cycle_decodes_only_the_rows_appended_since_the_last_one(tmp_path, monkeypatch):
    """Each cycle used to parse the whole ledger twice (1.2 s and 0.3 GB a minute at
    73,600 rows, all of it between the clock reading and the first quote). Now the first
    cycle of a process reads it once and later cycles only the new rows."""
    p = tmp_path / "paper.jsonl"
    pt._append(history(2000), p)                     # 4,000 rows
    counting = CountingJson()
    monkeypatch.setattr(pt, "json", counting)
    assert cycle(p, 0.55, 0)["opened"] == 2
    first = counting.loads_calls
    assert 4000 <= first < 4100                      # once, not twice
    counting.loads_calls = 0
    c = cycle(p, 0.55, 1)
    assert (c["opened"], c["open_now"]) == (0, 2)
    assert counting.loads_calls < 20                 # the 2 new rows, not 8,000


def same_as_full_parse(p):
    """The process's view of the ledger against a full parse of it, as the old code did."""
    rows = pt._load(p)
    view = pt._ledger(p)
    live = pt.open_positions(rows)
    closed = {(r["ticker"], r["rule"]) for r in rows if r.get("t") == "close"}
    per_window: dict = {}
    for (tk, rule) in list(live) + list(closed):
        per_window[(pt._window_of(tk), rule)] = per_window.get(
            (pt._window_of(tk), rule), 0) + 1
    assert list(view.live.items()) == list(live.items())     # same rows, same order
    assert view.closed == closed and view.per_window == per_window
    return view


def test_the_kept_ledger_view_always_equals_a_full_parse(tmp_path):
    """What stops a market being entered twice must never drift from the file: other
    writers' appends, a hand repair in place, a shrink, a replaced file, closes before
    opens, a re-open of a closed key, and a whole last row that lost only its newline."""
    p = tmp_path / "paper.jsonl"
    rows = history(30)
    pt._append(rows, p)
    same_as_full_parse(p)
    o = dict(rows[0], ticker="KXETH15M-NEW-15", series="KXETH15M")
    pt._append([o, dict(o, price=0.6)], p)           # a second open of one key: last wins
    pt._append([{"t": "close", "ticker": "X-1", "rule": "R"},
                {"t": "open", "ticker": "X-1", "rule": "R", "ts": "t"},   # after its close
                {"t": "open", "ticker": rows[0]["ticker"], "rule": rows[0]["rule"]}], p)
    v = same_as_full_parse(p)
    assert ("KXETH15M-NEW-15", "CONTROL_midprice") in v.live
    assert ("X-1", "R") not in v.live
    # a hand repair in place that makes the file LONGER: the old offset is meaningless
    text = p.read_text(encoding="utf-8").replace('"price":0.6', '"price":0.6000001', 1)
    with open(p, "r+", encoding="utf-8") as f:
        f.write(text)
    assert same_as_full_parse(p).live[("KXETH15M-NEW-15", "CONTROL_midprice")][
        "price"] == 0.6000001
    # shrink: the last close is cut off, so that position is open again
    lines = p.read_bytes().splitlines(keepends=True)
    p.write_bytes(b"".join(lines[:-6]))
    same_as_full_parse(p)
    # replaced by another file
    tmp = tmp_path / "other.jsonl"
    pt._append(history(3), tmp)
    os.replace(tmp, p)
    assert len(same_as_full_parse(p).closed) == 3
    # a last row whose newline was lost is whole JSON: the full parse read it
    with open(p, "ab") as f:
        f.write(json.dumps(dict(o, ticker="KXBTC15M-LAST-15")).encode())
    assert ("KXBTC15M-LAST-15", "CONTROL_midprice") in same_as_full_parse(p).live
    pt._append([{"t": "close", "ticker": "KXBTC15M-LAST-15", "rule": "CONTROL_midprice"}], p)
    assert ("KXBTC15M-LAST-15", "CONTROL_midprice") not in same_as_full_parse(p).live


def test_a_market_whose_row_lost_only_its_newline_is_not_entered_again(tmp_path):
    p = tmp_path / "paper.jsonl"
    assert cycle(p, 0.55, 0)["opened"] == 2
    p.write_bytes(p.read_bytes().rstrip(b"\n"))      # the cut fell exactly on the newline
    assert cycle(p, 0.55, 1)["opened"] == 0
    assert len(opens(p)) == 2 and cycle(p, 0.55, 2)["opened"] == 0


# ── requests the trader no longer makes, and the record they never changed ───

class World:
    """Seeded one-market-per-window world: quotes and results drawn per (series, moment)
    and per market - never from the order of the requests, which is what differs - and
    results visible in the settled sweep 75 s after each close. Counts every request."""
    def __init__(self, seed=7):
        import random
        self.rng = lambda key: random.Random(f"{seed}|{key}")
        self.t = T0
        self.calls = {"orderbook": 0, "settled": 0}
        self.res: dict = {}

    def close_of(self, t):
        base = t.replace(second=0, microsecond=0)
        return base + timedelta(minutes=15 - base.minute % 15)

    def ticker(self, s, close):
        return f"{s}-{close.strftime('%y%b%d%H%M').upper()}-{close.minute:02d}"

    def result(self, tk):
        return self.res.setdefault(tk, self.rng(tk).choice(("yes", "no")))

    def get(self, url, params=None):
        params = params or {}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV-" + params["series_ticker"]}]}
        if url.endswith("/markets") and "event_ticker" in params:
            s, close = params["event_ticker"][3:], self.close_of(self.t)
            ya = round(self.rng(f"{s}{self.t}").uniform(0.03, 0.97), 2)
            return {"markets": [{"ticker": self.ticker(s, close), "floor_strike": 1.0,
                                 "close_time": close.isoformat(), "yes_ask_dollars": ya,
                                 "no_ask_dollars": round(1.02 - ya, 2)}]}
        if "/markets/" in url:
            self.calls["lookup"] = self.calls.get("lookup", 0) + 1
            raise AssertionError(url)
        if url.endswith("/markets"):
            self.calls["settled"] += 1
            out, close = [], self.close_of(self.t) - timedelta(minutes=15)
            while len(out) < 200 and close > T0 - timedelta(hours=3):
                if self.t >= close + timedelta(seconds=75):
                    tk = self.ticker(params["series_ticker"], close)
                    out.append({"ticker": tk, "result": self.result(tk)})
                close -= timedelta(minutes=15)
            return {"markets": out}
        if "coinbase" in url:
            return {"data": {"amount": "1.0"}}
        raise AssertionError(url)

    def depth(self, ticker, side, price):
        self.calls["orderbook"] += 1
        return 100.0


def run_world(path, minutes, seed=7):
    w = World(seed)
    for k in range(minutes):
        w.t = T0 + timedelta(minutes=k)
        cycle(path, None, k, get=w.get, depth_fn=w.depth)
    return w.calls


def test_the_skipped_lookups_and_sweeps_leave_the_ledger_byte_identical(tmp_path,
                                                                         monkeypatch):
    """Order-book lookups for a (market, rule) already held or closed, and settled
    sweeps while no position is near its close, were requests whose answers were thrown
    away. Without them the ledger must be the same to the byte."""
    new = run_world(tmp_path / "new.jsonl", 240)
    # the old behaviour: every in-band rule looked up, the sweep run every cycle
    real_eval = pt.evaluate_market

    def eval_everything(*a, held=None, **k):
        return real_eval(*a, **k)
    monkeypatch.setattr(pt, "evaluate_market", eval_everything)
    monkeypatch.setattr(pt, "SWEEP_LEAD_S", 10 ** 9)
    old = run_world(tmp_path / "old.jsonl", 240)
    a, b = (tmp_path / "new.jsonl").read_bytes(), (tmp_path / "old.jsonl").read_bytes()
    assert a == b and a.count(b'"t":"open"') > 20 and a.count(b'"t":"close"') > 20
    # (the emulated old run still skips cycles holding nothing at all: those sweeps could
    # settle nothing either way)
    assert new["settled"] < old["settled"] * 0.6, (old, new)
    assert new["orderbook"] < old["orderbook"] * 0.7, (old, new)
    assert "lookup" not in new                       # in normal running: no lookups


def test_a_held_market_is_not_looked_up_again(tmp_path):
    p, looked = tmp_path / "paper.jsonl", []

    def depth(t, s, pr):
        looked.append(t)
        return 100.0
    assert cycle(p, 0.55, 0, depth_fn=depth)["opened"] == 2 and len(looked) == 2
    assert cycle(p, 0.56, 1, depth_fn=depth)["opened"] == 0
    assert len(looked) == 2                          # both already held: no request


def test_no_settled_sweep_until_a_position_nears_its_close(tmp_path):
    p, sweeps = tmp_path / "paper.jsonl", []

    def counting(url, params=None):
        if url.endswith("/markets") and (params or {}).get("status") == "settled":
            sweeps.append(1)
        return exchange(0.55)(url, params)
    cycle(p, 0.55, 0, get=counting)                  # opens 2, closing at 12:15
    cycle(p, 0.55, 5, get=counting)                  # 12:05: nothing can have settled
    assert sweeps == []
    cycle(p, 0.55, 10, get=counting)                 # 12:10: within SWEEP_LEAD_S
    assert len(sweeps) == 2


# ── fv v2: the fair-value stamp ignores collector gaps (owner decision D) ──────

def test_entries_after_a_collector_gap_carry_the_one_minute_fair_value(tmp_path,
                                                                       monkeypatch):
    """After a 3-hour collector gap v1 read the jump as one bar and stamped fv_edge from
    a sigma ~2.5x too high. v2 entries carry fv_v=2 and the edge from one-minute
    returns only - the same edge as if the gap had never happened."""
    import math
    import random
    from lib.fair_value import edge_for, sigma_from_points, spot_points
    log = tmp_path / "stage0.jsonl"
    rnd, t, x, rows = random.Random(3), T0 - timedelta(hours=9), 101000.0, []
    for i in range(320):
        if i == 300:
            x *= math.exp(rnd.gauss(0, 0.0006 * math.sqrt(180)))
            t += timedelta(hours=3)
        x *= math.exp(rnd.gauss(0, 0.0006))
        t += timedelta(seconds=60)
        for s in ("KXBTC15M", "KXETH15M"):
            rows.append(json.dumps({"t": "obs", "ts": t.isoformat(), "series": s,
                                    "ticker": f"{s}-X", "spot": round(x, 2)}))
    log.write_text("\n".join(rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(s0, "LOG", log)
    p = tmp_path / "paper.jsonl"
    assert cycle(p, 0.55, 0)["opened"] == 2
    entry = pt._load(p)[0]
    sigma = sigma_from_points(spot_points(log, "KXBTC15M"))
    want = edge_for(entry["side"], 0.55, 101100.0, 101000.0, sigma, entry["mins_left"])
    assert entry["fv_v"] == 2 and entry["fv_edge"] == round(want, 4)
    assert 0.0004 < sigma < 0.0008


# ── the Hermes overlay is retired (owner decision E) ─────────────────────────

_real_rules = pt._rules


@pytest.fixture
def overlay(tmp_path, monkeypatch, capsys):
    """The trader's real _rules, a fresh start, and an overlay file of our choosing."""
    path = tmp_path / "config" / "hermes_rules.json"
    monkeypatch.setattr(pt, "_rules", _real_rules)
    monkeypatch.setattr(pt, "HERMES_OVERLAY", path)
    monkeypatch.setattr(pt, "_OVERLAY", {"decided": False, "active": False})
    asked = []

    class Hermes:                                    # stands in for scripts/hermes.py
        @staticmethod
        def active_rules():
            asked.append(1)
            return [HX]
    monkeypatch.setitem(sys.modules, "hermes", Hermes)
    return path, asked


HX = {"name": "HX_test", "band": ">10min", "side": "favorite", "lo": 0.50, "hi": 0.60,
      "v": 3}
FROZEN = {r["name"] for r in sb.RULES}


def test_with_no_active_overlay_the_hermes_hook_is_gone(overlay, tmp_path, capsys):
    """Before, every cycle imported hermes and merged whatever it returned. Now, with
    no overlay file (or none active in it) at start, hermes is never asked and the
    rules are exactly the frozen set."""
    path, asked = overlay
    for _ in range(3):
        assert {r["name"] for r in pt._rules()[0]} == FROZEN
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([HX]), encoding="utf-8")   # written after the start
    assert {r["name"] for r in pt._rules()[0]} == FROZEN
    assert asked == [] and "Hermes" not in capsys.readouterr().out
    hb = tmp_path / "hb.json"
    cycle(tmp_path / "paper.jsonl", 0.55, heartbeat=hb)
    assert heartbeat_of(hb)["overlay_rules"] == 0


def test_an_overlay_active_at_start_keeps_trading_exactly_as_before(overlay, tmp_path,
                                                                    capsys):
    """Removing an active rule would change the frozen rules' entries too (they share
    the 8-position cap), so one active at start keeps trading - loudly, once."""
    path, asked = overlay
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([HX, {"name": "half"}, "junk"]), encoding="utf-8")
    p, hb = tmp_path / "paper.jsonl", tmp_path / "hb.json"
    cycle(p, 0.55, 0, heartbeat=hb)
    out = capsys.readouterr().out
    assert out.count("Hermes overlay rule(s) active") == 1 and "HX_test" in out
    assert heartbeat_of(hb)["overlay_rules"] == 1
    hx = [r for r in pt._load(p) if r.get("rule") == "HX_test"]
    assert len(hx) == 2 and all(r["v"] == 3 for r in hx)       # its own stamp, as before
    cycle(p, 0.55, 1, heartbeat=hb)
    assert "overlay rule(s) active" not in capsys.readouterr().out     # once per start
    path.write_text("[]", encoding="utf-8")                    # `hermes.py retire`
    assert {r["name"] for r in pt._rules()[0]} == FROZEN
    assert asked == []                                         # read from the file itself
