"""stage0_collector - one damaged line, one crash or one second copy must not stop or
corrupt collection. What is collected is frozen; these pin only how it survives faults."""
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

import stage0_collector as s0  # noqa: E402
from lib import single_instance as si  # noqa: E402
from lib.jsonl_io import append_lines  # noqa: E402

T0 = datetime(2026, 11, 25, 12, 0, 20, tzinfo=timezone.utc)
CLOSE = datetime(2026, 11, 25, 12, 15, tzinfo=timezone.utc)


def exchange(yes_ask, settled=()):
    """One open market per series; `settled` = [(ticker, result), ...] for the sweep."""
    def get(url, params=None):
        params = params or {}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV-" + params["series_ticker"]}]}
        if url.endswith("/markets") and "event_ticker" in params:
            s = params["event_ticker"][3:]
            return {"markets": [{"ticker": f"{s}-26NOV251215-15", "floor_strike": 101000.0,
                                 "close_time": CLOSE.isoformat(),
                                 "yes_ask_dollars": yes_ask,
                                 "no_ask_dollars": round(1.02 - yes_ask, 2)}]}
        if url.endswith("/markets"):
            return {"markets": [{"ticker": tk, "result": res} for tk, res in settled
                                if tk.startswith(params["series_ticker"])]}
        if "coinbase" in url:
            return {"data": {"amount": "101100.0"}}
        raise AssertionError(url)
    return get


def collect(path, yes_ask, minute=0, settled=()):
    return s0.run_cycle(get=exchange(yes_ask, settled), now=T0 + timedelta(minutes=minute),
                        path=path, fetch_book=lambda t: None)


def readable(path):
    out = []
    for line in path.read_bytes().decode("utf-8", "replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def tear_last_row(path: Path) -> None:
    """A power cut in the middle of an append: half of the last row, no newline."""
    data = path.read_bytes()
    last = data.rstrip(b"\n").rfind(b"\n") + 1
    path.write_bytes(data[: last + (len(data) - last) // 2])


# ── a torn last row costs that row, not the next one as well ─────────────────

def test_a_torn_log_tail_costs_one_row_not_two(tmp_path):
    p = tmp_path / "s0.jsonl"
    assert collect(p, 0.55, 0) == {"obs": 2, "settles": 0}
    tear_last_row(p)                                   # the ETH row is cut mid-write
    assert collect(p, 0.58, 1) == {"obs": 2, "settles": 0}
    assert [(r["series"], r["yes_ask"]) for r in readable(p)] == [
        ("KXBTC15M", 0.55), ("KXBTC15M", 0.58), ("KXETH15M", 0.58)]


def test_a_torn_history_tail_does_not_swallow_the_next_snapshot(tmp_path):
    lp, hp = tmp_path / "log.jsonl", tmp_path / "hist.jsonl"
    lp.write_text(json.dumps({"t": "obs", "ticker": "T9", "mins_left": 1.0,
                              "yes_ask": 0.85, "no_ask": 0.17}) + "\n"
                  + json.dumps({"t": "settle", "ticker": "T9", "result": "yes"}) + "\n",
                  encoding="utf-8")
    hp.write_bytes(b'{"ts":"2026-11-25T11:00:00+00:00","joined":0,"cells":[]}\n'
                   b'{"ts":"2026-11-25T12:00:00+00:00","joi')            # torn
    s0.write_snapshot(path=lp, history=hp)
    snaps = readable(hp)
    assert [s["joined"] for s in snaps] == [0, 1]      # the new snapshot is its own line
    assert hp.read_bytes().endswith(b"\n")


# ── one damaged line must not stop collection, the snapshot or the reports ───

BTC = "KXBTC15M-26NOV251215-15"
# a UTF-16 byte-order mark and a cp1252 e-acute: what another writer leaves behind
STRAY = b"\xff\xfe stray bytes from another writer \xe9\n"


def test_one_undecodable_byte_does_not_stop_collection(tmp_path):
    """_seen_settles is the first thing a cycle does and it decoded strictly: with one
    stray byte anywhere in the log EVERY cycle raised before its first request and
    appended nothing, while the task stayed 'Running' - until a hand repair."""
    p = tmp_path / "s0.jsonl"
    assert collect(p, 0.55, 0) == {"obs": 2, "settles": 0}
    with open(p, "ab") as f:
        f.write(STRAY)
    size = p.stat().st_size
    assert collect(p, 0.58, 1, [(BTC, "yes")]) == {"obs": 2, "settles": 1}
    assert p.stat().st_size > size                     # the cycle wrote its rows
    # ... and the settle logged AFTER the damaged line is still known: no duplicate
    assert collect(p, 0.58, 2, [(BTC, "yes")]) == {"obs": 2, "settles": 0}
    rows = readable(p)
    assert sum(r["t"] == "obs" for r in rows) == 6
    assert [r["ticker"] for r in rows if r["t"] == "settle"] == [BTC]


def test_a_damaged_log_still_snapshots_and_reports(tmp_path, monkeypatch, capsys):
    p, hp = tmp_path / "s0.jsonl", tmp_path / "hist.jsonl"
    collect(p, 0.55, 0)
    with open(p, "ab") as f:
        f.write(STRAY)
    collect(p, 0.58, 1, [(BTC, "yes")])
    s0.write_snapshot(path=p, history=hp)              # the hourly read of the whole log
    assert [s["joined"] for s in readable(hp)] == [1]
    monkeypatch.setattr(s0, "LOG", p)
    monkeypatch.setattr(sys, "argv", ["stage0_collector.py", "report"])
    assert s0.main() == 0
    assert "joined market-band observations: 1" in capsys.readouterr().out
    with open(hp, "ab") as f:                          # the trend history, damaged too
        f.write(STRAY)
    s0.print_trend(history=hp)
    assert "stage0 trend - 1 snapshots" in capsys.readouterr().out


def test_a_line_that_is_json_but_not_a_row_does_not_stop_collection(tmp_path):
    """Same symptom, other trigger: a hand edit or another writer leaves a line that
    parses but is not an object. The per-cycle read must skip it, not raise on it."""
    p = tmp_path / "s0.jsonl"
    collect(p, 0.55, 0, [(BTC, "yes")])
    with open(p, "ab") as f:
        f.write(b'null\n123\n"text"\n[1,2]\n\n')
    assert collect(p, 0.58, 1, [(BTC, "yes")]) == {"obs": 2, "settles": 0}


# ── one collector per log ─────────────────────────────────────────────────────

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
    si.release("stage0_collector")


def live_twin(lock_dir):
    """Another OS process that holds the collector's lock, as the scheduled task does."""
    twin = subprocess.Popen([sys.executable, "-c", HOLDER, str(ROOT), "stage0_collector"],
                            env=dict(os.environ, POLYBOT_LOCK_DIR=str(lock_dir)),
                            stdout=subprocess.PIPE, text=True)
    assert twin.stdout.readline().strip() == "HOLDING"
    return twin


def stop(twin):
    twin.kill()
    twin.wait(timeout=10)
    twin.stdout.close()


@pytest.mark.parametrize("cmd", ["collect", "once"])
def test_a_second_collector_stands_down_before_it_collects(cmd, lock_dir, monkeypatch,
                                                           capsys):
    """Two collectors on one log write every observation and every settlement twice
    (4 settle rows for 2 settlements with two real processes)."""
    def never(*a, **k):
        raise AssertionError("a second copy must not collect")
    monkeypatch.setattr(s0, "run_cycle", never)
    monkeypatch.setattr(s0, "collect_loop", never)
    monkeypatch.setattr(sys, "argv", ["stage0_collector.py", cmd])
    twin = live_twin(lock_dir)
    try:
        assert s0.main() == 1
    finally:
        stop(twin)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("not starting: stage0_collector is already "
                                               f"running (pid {twin.pid})")


def test_the_only_collector_takes_the_lock_and_a_real_second_process_exits_nonzero(
        lock_dir, tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(s0, "run_cycle", lambda **kw: ran.append(kw) or {"obs": 0,
                                                                         "settles": 0})
    monkeypatch.setattr(sys, "argv", ["stage0_collector.py", "once"])
    assert s0.main() == 0 and len(ran) == 1
    assert "stage0_collector" in si._HELD             # held until this process exits
    # the real command line. If it did NOT stand down it would collect: so it gets a
    # scratch log and a dead proxy.
    env = dict(os.environ, POLYBOT_LOCK_DIR=str(lock_dir),
               STAGE0_LOG=str(tmp_path / "twin_stage0.jsonl"),
               STAGE0_HISTORY=str(tmp_path / "twin_hist.jsonl"),
               HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9",
               NO_PROXY="")
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "stage0_collector.py"),
                        "once"], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "already running" in r.stdout, (r.stdout, r.stderr)
    assert not (tmp_path / "twin_stage0.jsonl").exists()


def test_the_lock_never_blocks_a_cycle_function_or_a_read_only_command(
        lock_dir, tmp_path, monkeypatch, capsys):
    """Tests, the selftest the watchdog runs and the report must all work beside the
    live collector: the lock lives in main() for collect/once only."""
    twin = live_twin(lock_dir)
    try:
        p = tmp_path / "s0.jsonl"
        assert collect(p, 0.55) == {"obs": 2, "settles": 0}          # run_cycle itself
        monkeypatch.setattr(s0, "LOG", p)
        monkeypatch.setattr(s0, "HISTORY", tmp_path / "hist.jsonl")
        for cmd, said in (("report", "stage0 report"), ("trend", "no trajectory history"),
                          ("snapshot", "snapshot appended")):
            monkeypatch.setattr(sys, "argv", ["stage0_collector.py", cmd])
            assert s0.main() == 0
            assert said in capsys.readouterr().out
        monkeypatch.setattr(s0, "_selftest", lambda: 0)
        monkeypatch.setattr(sys, "argv", ["stage0_collector.py", "selftest"])
        assert s0.main() == 0
    finally:
        stop(twin)
    assert "stage0_collector" not in si._HELD


# ── the PC clock against Kalshi's: measured, never used ──────────────────────

class Resp:
    """What requests.get returns, as far as _get looks at it."""

    def __init__(self, body=None, headers=None, status=200):
        self._body, self.status = body, status
        if headers is not None:
            self.headers = headers

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"{self.status} Server Error")

    def json(self):
        return self._body


@pytest.fixture
def samples(monkeypatch):
    fresh = deque(maxlen=64)
    monkeypatch.setattr(s0, "_CLOCK_SAMPLES", fresh)
    return fresh


PC = 1_800_000_000.0                                  # a PC clock reading, whole second


def dated(offset_s, **extra):
    return Resp(headers=dict({"Date": formatdate(PC + offset_s, usegmt=True)}, **extra))


def test_clock_skew_is_the_date_header_minus_the_pc_clock(samples):
    """Nothing compared the PC clock with anything: _get threw the Date header away. A
    10 s error can put a third of the entries in the wrong time band, unnoticed."""
    mark = time.monotonic()
    assert s0.clock_skew_since(mark) is None          # no answer yet: unknown, not zero
    # Kalshi stamped :10 while the PC, half-way through a 0.2 s request, read :00.1.
    # The header is in whole seconds, so its centre is :10.5.
    s0._note_server_clock(s0.KALSHI + "/events", dated(10), PC, PC + 0.2)
    assert s0.clock_skew_since(mark) == pytest.approx(10.4)
    assert s0.clock_skew_since(time.monotonic() + 1) is None      # nothing since then
    samples.clear()
    s0._note_server_clock(s0.KALSHI + "/events", dated(-7), PC, PC + 0.2)
    assert s0.clock_skew_since(mark) == pytest.approx(-6.6)       # the PC clock is ahead


def test_the_quickest_answer_of_the_cycle_is_the_one_believed(samples):
    mark = time.monotonic()
    s0._note_server_clock(s0.KALSHI + "/markets", dated(2), PC, PC + 3.0)     # +-2.0 s
    s0._note_server_clock(s0.KALSHI + "/markets", dated(0), PC, PC + 0.1)     # +-0.55 s
    s0._note_server_clock(s0.KALSHI + "/markets", dated(1), PC, PC + 1.0)
    assert s0.clock_skew_since(mark) == pytest.approx(0.45)


def test_what_is_not_a_clean_kalshi_reading_leaves_no_sample_and_never_raises(samples):
    k = s0.KALSHI + "/markets"
    s0._note_server_clock("https://api.coinbase.com/v2/prices/BTC-USD/spot", dated(10),
                          PC, PC + 0.1)               # not Kalshi's clock
    s0._note_server_clock(k, dated(10), PC, PC + 9.0)  # too slow to say anything about 5 s
    s0._note_server_clock(k, dated(10, Age="3"), PC, PC + 0.1)    # held by a cache
    s0._note_server_clock(k, Resp(headers={}), PC, PC + 0.1)      # no Date header
    s0._note_server_clock(k, Resp(headers={"Date": "yesterday-ish"}), PC, PC + 0.1)
    s0._note_server_clock(k, Resp(), PC, PC + 0.1)    # a test double with no headers
    s0._note_server_clock(k, None, PC, PC + 0.1)
    s0._note_server_clock(k, dated(10), PC + 5, PC)   # the clock stepped back mid-request
    assert list(samples) == []
    s0._note_server_clock(k, dated(10, Age="0"), PC, PC + 0.1)    # Age 0 is a fresh answer
    assert len(samples) == 1


def test_get_keeps_the_date_header_and_still_behaves_as_before(samples, monkeypatch):
    import requests
    calls = []

    def fake_requests_get(url, params=None, timeout=None):
        calls.append((url, params, timeout))
        return answers.pop(0)
    monkeypatch.setattr(requests, "get", fake_requests_get)
    mark, url = time.monotonic(), s0.KALSHI + "/markets"
    ahead = {"Date": formatdate(time.time() + 10, usegmt=True)}
    answers = [Resp({"markets": [1]}, ahead), Resp({"markets": [2]}),
               Resp({"markets": []}, ahead, status=503)]
    assert s0._get(url, {"limit": 200}) == {"markets": [1]}
    assert calls == [(url, {"limit": 200}, 15)]       # the same request as ever
    assert abs(s0.clock_skew_since(mark) - 10) < 1.1  # whole-second header: +-0.5 s
    assert s0._get(url) == {"markets": [2]}           # a double without headers: fine
    with pytest.raises(RuntimeError):                 # an error answer still raises...
        s0._get(url)
    assert len(samples) == 2                          # ...and its Date still counted


def test_the_collector_only_measures_the_clock_it_never_corrects_its_rows(samples,
                                                                          tmp_path,
                                                                          monkeypatch):
    """The rows' ts and mins_left come from the PC clock whatever Kalshi's says: using
    the server time would move observations between the frozen time bands."""
    import requests

    def served_with(headers):
        def fake_requests_get(url, params=None, timeout=None):
            return Resp(exchange(0.55)(url, params), headers)
        return fake_requests_get
    logs = []
    for name, headers in (("an_hour_off", {"Date": formatdate(time.time() + 3600,
                                                               usegmt=True)}),
                          ("no_date", {})):
        monkeypatch.setattr(requests, "get", served_with(headers))
        p = tmp_path / f"{name}.jsonl"
        assert s0.run_cycle(now=T0, path=p, fetch_book=lambda t: None) == {
            "obs": 2, "settles": 0}
        logs.append(p.read_bytes())
    assert logs[0] == logs[1]
    assert [r["mins_left"] for r in readable(tmp_path / "an_hour_off.jsonl")] == [
        pytest.approx(14 + 40 / 60)] * 2
    assert abs(s0.clock_skew_since(0.0) - 3600) < 1.1
    assert len(samples) == 6          # 2 series x 3 Kalshi calls; Coinbase's 2 leave none


# ── the log is read once per process, then only what was appended ─────────────

class CountingJson:
    def __init__(self):
        self.loads_calls = 0

    def loads(self, s, *a, **k):
        self.loads_calls += 1
        return json.loads(s, *a, **k)

    def __getattr__(self, name):
        return getattr(json, name)


def old_history(n):
    """n settled markets and their observations, as the collector logs them (book too)."""
    rows = []
    for i in range(n):
        tk = f"KXBTC15M-OLD{i}-15"
        rows.append({"t": "obs", "ts": "2026-10-01T00:00:00+00:00", "series": "KXBTC15M",
                     "ticker": tk, "mins_left": 1.0, "yes_ask": 0.85, "no_ask": 0.17,
                     "spot": 1.0, "book": {"orderbook_fp": {"yes_dollars": [["0.8", "9"]]}}})
        rows.append({"t": "settle", "ts": "2026-10-01T00:16:00+00:00", "series": "KXBTC15M",
                     "ticker": tk, "result": "yes" if i % 3 else "no"})
    return rows


def full_scan(path):
    """What the old per-cycle read computed: every settle ticker in the whole file."""
    seen = set()
    for line in path.read_bytes().decode("utf-8", "replace").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and d.get("t") == "settle":
            seen.add(d.get("ticker"))
    return seen


def test_a_cycle_parses_only_what_was_appended_since_the_last(tmp_path, monkeypatch):
    """Every cycle re-read and re-parsed the whole log to learn which settlements were
    already logged: 1.1 s and 300 MB a minute at 97 MB, before the first request."""
    p = tmp_path / "s0.jsonl"
    append_lines(p, [json.dumps(r) for r in old_history(3000)])
    counting = CountingJson()
    monkeypatch.setattr(s0, "json", counting)
    collect(p, 0.55, 0)
    assert counting.loads_calls <= 3000 + 10         # settle lines only, once
    counting.loads_calls = 0
    assert collect(p, 0.55, 1, [("KXBTC15M-OLD7-15", "yes")]) == {"obs": 2, "settles": 0}
    assert counting.loads_calls < 10                 # this cycle's appended rows only


def test_the_kept_settle_index_always_equals_a_full_scan(tmp_path):
    p = tmp_path / "s0.jsonl"
    append_lines(p, [json.dumps(r) for r in old_history(20)])
    assert s0._seen_settles(p) == full_scan(p)
    # another writer (a `once` run by hand): seen from its appended bytes, spaces and all
    with open(p, "ab") as f:
        f.write(b'{"t": "settle", "ticker": "BY-HAND-1", "result": "no"}\n')
    assert "BY-HAND-1" in s0._seen_settles(p) and s0._seen_settles(p) == full_scan(p)
    # a settle row that lost only its newline is whole: the full read saw it
    with open(p, "ab") as f:
        f.write(b'{"t":"settle","ticker":"KXBTC15M-NO-NEWLINE","result":"yes"}')
    assert s0._seen_settles(p) == full_scan(p)
    assert collect(p, 0.55, 0, [("KXBTC15M-NO-NEWLINE", "yes")])["settles"] == 0
    assert collect(p, 0.55, 1, [("KXBTC15M-NEW-15", "no")])["settles"] == 1
    assert s0._seen_settles(p) == full_scan(p)
    # rewritten in place, longer (a hand repair): the old position means nothing now
    text = p.read_text(encoding="utf-8").replace("OLD3-15", "OLD3-15-REPAIRED")
    with open(p, "r+", encoding="utf-8") as f:
        f.write(text)
    assert s0._seen_settles(p) == full_scan(p)
    # shrunk, then replaced by another file (what the daily rotation does)
    p.write_bytes(b"".join(p.read_bytes().splitlines(keepends=True)[:7]))
    assert s0._seen_settles(p) == full_scan(p)
    other = tmp_path / "other.jsonl"
    append_lines(other, [json.dumps(r) for r in old_history(2)])
    os.replace(other, p)
    assert s0._seen_settles(p) == full_scan(p) == {"KXBTC15M-OLD0-15", "KXBTC15M-OLD1-15"}


def test_the_snapshot_and_report_stream_the_log_with_the_same_answer(tmp_path):
    """The hourly snapshot held every row as a dict (1 GB at 97 MB). The report is now
    built in one pass over streamed rows, and must equal the in-memory answer."""
    p = tmp_path / "s0.jsonl"
    rows = old_history(50)
    rows.insert(3, {"book": {"x": 1}, "t": "obs", "ticker": "KXBTC15M-OLD1-15",
                    "mins_left": 5.0, "yes_ask": 0.33, "no_ask": 0.69})   # book first
    append_lines(p, [json.dumps(r) if i % 2 else json.dumps(r, separators=(",", ":"))
                     for i, r in enumerate(rows)] + ["not json", '{"t":"obs","book":'])
    want = s0.build_report(rows)
    assert s0.build_report(iter(rows)) == want                # any iterable, read once
    assert s0.build_report(s0.iter_rows(p)) == want
    assert want["joined"] == 51


# ── owner decision E (B): no hourly trend snapshot from the collect loop ──────

def test_the_collect_loop_no_longer_snapshots_but_the_commands_still_work(
        tmp_path, monkeypatch, capsys):
    """The hourly snapshot read the whole log every hour (1 GB at 97 MB) to serve a
    verdict closed on 2026-08-27. The loop no longer writes it; `snapshot`, `trend`
    and `report` still work on demand."""
    p, hp = tmp_path / "s0.jsonl", tmp_path / "hist.jsonl"
    monkeypatch.setattr(s0, "LOG", p)
    monkeypatch.setattr(s0, "HISTORY", hp)
    monkeypatch.setattr(s0, "run_cycle", lambda **kw: {"obs": 2, "settles": 0})
    snaps = []
    monkeypatch.setattr(s0, "write_snapshot", lambda *a, **k: snaps.append(1))
    cycles = {"n": 0}

    def sleep(seconds):
        cycles["n"] += 1
        if cycles["n"] >= 130:                       # over two hours of cycles
            raise KeyboardInterrupt
    monkeypatch.setattr(s0.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        s0.collect_loop()
    assert cycles["n"] == 130 and snaps == []
    monkeypatch.undo()
    monkeypatch.setattr(s0, "LOG", p)
    monkeypatch.setattr(s0, "HISTORY", hp)
    collect(p, 0.55, 0, [("KXBTC15M-26NOV251215-15", "yes")])
    for cmd, said in (("snapshot", "snapshot appended"), ("trend", "1 snapshots"),
                      ("report", "stage0 report")):
        monkeypatch.setattr(sys, "argv", ["stage0_collector.py", cmd])
        assert s0.main() == 0
        assert said in capsys.readouterr().out


# ── owner decision E (A): the collector rotates its own log once a day ───────

import gzip  # noqa: E402

NOW = datetime(2026, 11, 25, 0, 30, tzinfo=timezone.utc)


def dated_log(path, days=40, per_day=3):
    """Rows over the last `days` days, oldest first, one torn-proof line each."""
    lines = []
    for d in range(days, 0, -1):
        for k in range(per_day):
            t = NOW - timedelta(days=d, minutes=-7 * k)
            lines.append(json.dumps({"t": "obs", "ts": t.isoformat(), "series": "KXBTC15M",
                                     "ticker": f"T{d}-{k}", "spot": 1.0 + d,
                                     "book": {"x": [1, 2]}}, separators=(",", ":")))
        lines.append(json.dumps({"t": "settle", "ts": (NOW - timedelta(days=d)).isoformat(),
                                 "ticker": f"T{d}-0", "result": "yes"}))
    path.write_bytes(("\n".join(lines) + "\n").encode())
    return path.read_bytes()


def gz_lines(path):
    with gzip.open(path, "rb") as g:
        return g.read().splitlines(keepends=True)


def test_rotation_moves_old_rows_to_verified_monthly_archives(tmp_path):
    p = tmp_path / "stage0_crypto.jsonl"
    before = dated_log(p)
    r = s0.rotate_log(path=p, now=NOW)
    arch = tmp_path / "archive"
    assert r["moved"] == 10 * 4 and r["months"] == ["2026-10"]
    assert sorted(f.name for f in arch.iterdir()) == ["stage0_crypto-2026-10.jsonl.gz"]
    old = gz_lines(arch / "stage0_crypto-2026-10.jsonl.gz")
    assert b"".join(old) + p.read_bytes() == before          # nothing lost or reordered
    cutoff = NOW - timedelta(days=30)
    assert all(s0._row_time(ln) < cutoff for ln in old)
    assert all(s0._row_time(ln) >= cutoff for ln in p.read_bytes().splitlines())
    assert not list(tmp_path.glob("*tmp*")) and not list(arch.glob("*tmp*"))
    assert not list(arch.glob("*pending*"))
    # a day later: one more day moves, as a second gzip member of the same month file
    later = NOW + timedelta(days=1)
    assert s0.rotate_log(path=p, now=later)["moved"] == 4
    assert b"".join(gz_lines(arch / "stage0_crypto-2026-10.jsonl.gz")) + p.read_bytes() \
        == before
    assert s0.rotate_log(path=p, now=later) == {"moved": 0}
    # the full history, reassembled for research tools (STAGE0_LOG=out)
    out = tmp_path / "full.jsonl"
    assert s0.reassemble(out, path=p) == before.count(b"\n")
    assert out.read_bytes() == before


def test_rotation_splits_months_and_never_moves_a_torn_tail_or_strands_undated_lines(
        tmp_path):
    p = tmp_path / "s.jsonl"
    rows = [b'{"t":"obs","ts":"2026-09-30T23:59:00+00:00","x":1}\n',
            b"\xff\xfe junk from another writer\n",            # undated: with the next row
            b'{"t":"obs","ts":"2026-10-01T00:00:30+00:00","x":2}\n',
            b'{"t":"obs","ts":"2026-11-24T00:00:00+00:00","x":3}\n',
            b'{"t":"obs","ts":"2026-08-01T00:00:00+00:00","x":4}\n',  # out of order: stays
            b'{"t":"obs","ts":"2026-11-24T00:01']                    # torn tail
    p.write_bytes(b"".join(rows))
    r = s0.rotate_log(path=p, now=NOW)
    assert r == {"moved": 3, "months": ["2026-09", "2026-10"]}
    arch = tmp_path / "archive"
    assert gz_lines(arch / "s-2026-09.jsonl.gz") == rows[:1]
    assert gz_lines(arch / "s-2026-10.jsonl.gz") == rows[1:3]
    assert p.read_bytes() == b"".join(rows[3:])
    p.write_bytes(b'{"t":"obs","ts":"2026-01-01T00:00:00+00:00"}')    # only a torn line
    assert s0.rotate_log(path=p, now=NOW) == {"moved": 0}


def test_a_refused_replace_leaves_the_log_untouched_and_finishes_exactly_once(
        tmp_path, monkeypatch):
    """Windows cannot replace a file another process has open (the trader, healthcheck,
    news agent and dashboards all read this one). The attempt must leave the original
    as it was, keep what is already archived, and the retry must not archive twice."""
    p = tmp_path / "stage0_crypto.jsonl"
    before = dated_log(p)
    real = os.replace

    def refuse_log(src, dst):
        if Path(dst) == p:
            raise PermissionError(13, "The process cannot access the file")
        return real(src, dst)
    monkeypatch.setattr(s0.os, "replace", refuse_log)
    with pytest.raises(PermissionError):
        s0.rotate_log(path=p, now=NOW)
    assert p.read_bytes() == before                           # untouched
    arch = tmp_path / "archive"
    assert len(gz_lines(arch / "stage0_crypto-2026-10.jsonl.gz")) == 40
    assert (arch / "stage0_crypto.rotation-pending.json").exists()
    assert not list(tmp_path.glob("*tmp*"))
    # the collector keeps appending meanwhile; the retry finishes the same rotation
    with open(p, "ab") as f:
        f.write(b'{"t":"obs","ts":"2026-11-25T00:31:00+00:00"}\n')
    monkeypatch.setattr(s0.os, "replace", real)
    assert s0.rotate_log(path=p, now=NOW + timedelta(minutes=1))["moved"] == 40
    assert len(gz_lines(arch / "stage0_crypto-2026-10.jsonl.gz")) == 40   # not 80
    out = tmp_path / "full.jsonl"
    s0.reassemble(out, path=p)
    assert out.read_bytes() == before + b'{"t":"obs","ts":"2026-11-25T00:31:00+00:00"}\n'
    assert not (arch / "stage0_crypto.rotation-pending.json").exists()


def test_a_refused_archive_replace_changes_nothing(tmp_path, monkeypatch):
    p = tmp_path / "stage0_crypto.jsonl"
    before = dated_log(p)
    real = os.replace

    def refuse_gz(src, dst):
        if str(dst).endswith(".gz"):
            raise PermissionError(13, "in use")
        return real(src, dst)
    monkeypatch.setattr(s0.os, "replace", refuse_gz)
    with pytest.raises(PermissionError):
        s0.rotate_log(path=p, now=NOW)
    assert p.read_bytes() == before
    assert not list((tmp_path / "archive").glob("*.gz*"))
    monkeypatch.setattr(s0.os, "replace", real)
    assert s0.rotate_log(path=p, now=NOW)["moved"] == 40
    assert len(gz_lines(tmp_path / "archive" / "stage0_crypto-2026-10.jsonl.gz")) == 40


def test_an_archive_that_does_not_verify_is_never_installed(tmp_path, monkeypatch):
    p = tmp_path / "stage0_crypto.jsonl"
    before = dated_log(p)
    real = s0._prefix_lines_by_month

    def drops_a_line(log, n):
        lines = list(real(log, n))
        return iter(lines[:-1])
    monkeypatch.setattr(s0, "_prefix_lines_by_month", drops_a_line)
    with pytest.raises(RuntimeError, match="did not verify"):
        s0.rotate_log(path=p, now=NOW)
    assert p.read_bytes() == before
    assert not list((tmp_path / "archive").glob("*.gz*"))


def test_the_loop_rotates_once_a_day_and_retries_a_refusal_every_cycle(tmp_path,
                                                                        monkeypatch,
                                                                        capsys):
    calls = []
    outcome = {"raise": None}

    def fake_rotate(path=None, archive=None, now=None):
        calls.append(now)
        if outcome["raise"]:
            raise outcome["raise"]
        return {"moved": 0}
    monkeypatch.setattr(s0, "rotate_log", fake_rotate)
    monkeypatch.setattr(s0, "LOG", tmp_path / "s.jsonl")
    rot = s0._Rotation()
    for m in range(5):
        rot.maybe(now=NOW + timedelta(minutes=m))
    assert len(calls) == 1                                    # once that day
    rot.maybe(now=NOW + timedelta(days=1))
    assert len(calls) == 2                                    # and again the next
    outcome["raise"] = PermissionError(13, "in use")
    for m in range(3):
        assert rot.maybe(now=NOW + timedelta(days=2, minutes=m)) == {"retry": True}
    assert len(calls) == 5                                    # every cycle until it goes
    outcome["raise"] = RuntimeError("disk full")
    rot.maybe(now=NOW + timedelta(days=2, minutes=4))
    rot.maybe(now=NOW + timedelta(days=2, minutes=5))
    assert len(calls) == 6                                    # anything else: tomorrow
    assert "rotation failed" in capsys.readouterr().out


def test_the_collect_loop_rotates_after_each_cycle(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(s0, "run_cycle", lambda **kw: {"obs": 0, "settles": 0})
    monkeypatch.setattr(s0._Rotation, "maybe", lambda self, **kw: seen.append(1))

    def sleep(seconds):
        if len(seen) >= 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(s0.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        s0.collect_loop()
    assert len(seen) == 3


def test_after_rotation_the_settled_index_still_knows_every_recent_settle(tmp_path):
    """The replaced file restarts the index from the 30 days that are left - all a
    sweep can return (200 markets = 50 hours) - so no settle row is written twice."""
    p = tmp_path / "s0.jsonl"
    dated_log(p)
    known = s0._seen_settles(p)
    assert "T1-0" in known and "T35-0" in known
    s0.rotate_log(path=p, now=NOW)
    after = s0._seen_settles(p)
    assert "T1-0" in after and "T35-0" not in after
    assert after == full_scan(p)


def test_archives_and_rotation_temp_files_are_git_ignored():
    names = ["data/archive/stage0_crypto-2026-10.jsonl.gz",
             "data/archive/stage0_crypto-2026-10.jsonl.gz.tmp",
             "data/archive/stage0_crypto.rotation-pending.json",
             "data/stage0_crypto.rotate-tmp.jsonl"]
    r = subprocess.run(["git", "check-ignore", *names], cwd=ROOT, capture_output=True,
                       text=True)
    if r.returncode == 128:
        pytest.skip("not a git checkout")
    assert sorted(r.stdout.split()) == sorted(names), r.stdout
