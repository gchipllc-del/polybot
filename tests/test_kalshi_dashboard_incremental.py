"""The crypto page's file panels read the collector log and the paper ledger
incrementally (only what was appended since the last rebuild, keeping only the rows the
reports can ever use) instead of parsing both whole files twice per rebuild - 11-13 s
of CPU and 0.9-1.1 GB per rebuild at the host's size.

The reports themselves are the repo's own functions (stage0_collector.build_report,
shadow_book.build, paper_trader.build_report). These tests pin that what they get from
the incremental reader gives EXACTLY the whole-file result (==, floats included): on the
first pass, after appends, with a torn last row, after the file shrank, after it was
replaced (the collector's daily rotation) and after an edit in place."""
import json
import os
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import lib.kalshi_dashboard as kd  # noqa: E402
import paper_trader as pt  # noqa: E402
import shadow_book as sb  # noqa: E402
import stage0_collector as s0  # noqa: E402


# ── fixtures: collector log and ledger rows shaped like the bots' own ─────────────────

def _book(rng):
    lv = lambda: [[f"{rng.randint(1, 99) / 100:.4f}", f"{rng.randint(0, 500)}.00"]
                  for _ in range(rng.randint(0, 5))]
    shape = rng.random()
    if shape < 0.1:
        return None
    if shape < 0.15:
        return {"orderbook_fp": {"yes_dollars": lv(), "no_dollars": None}}
    return {"orderbook_fp": {"yes_dollars": lv(), "no_dollars": lv()}}


def _collector_rows(rng, n_markets, start=0):
    """Obs rows across all three bands with asks inside and outside every rule's range,
    settles (some markets settled twice with different results: the last one counts),
    and the odd rows the reports skip."""
    rows = []
    for m in range(start, start + n_markets):
        tk = f"KX{'BTC' if m % 2 else 'ETH'}15M-26NOV25{m:04d}-{m % 7:02d}"
        for mins in sorted((rng.uniform(0, 15) for _ in range(rng.randint(1, 9))), reverse=True):
            ya = rng.choice([rng.randint(1, 99) / 100, 0.85, 0.07, 0.5, 0.95, 0.03])
            na = round(1.02 - ya, 2) if rng.random() < 0.9 else rng.randint(1, 99) / 100
            r = {"t": "obs", "ts": f"2026-11-25T{m % 24:02d}:{int(15 - mins):02d}:00+00:00",
                 "series": tk.split("-")[0], "ticker": tk, "strike": 97000.0 + m,
                 "close_ts": "2026-11-25T00:15:00Z", "mins_left": mins, "yes_bid": ya - 0.02,
                 "yes_ask": ya, "no_bid": na - 0.02, "no_ask": na, "volume": 10, "oi": 5,
                 "spot": 97100.0, "book": _book(rng)}
            if rng.random() < 0.03:
                r["mins_left"] = None
            if rng.random() < 0.03:
                r["yes_ask"] = None
            rows.append(r)
        if rng.random() < 0.8:
            rows.append({"t": "settle", "ts": "2026-11-25T00:16:00+00:00",
                         "series": tk.split("-")[0], "ticker": tk,
                         "result": rng.choice(["yes", "no"])})
            if rng.random() < 0.05:
                rows.append({"t": "settle", "ticker": tk, "result": rng.choice(["yes", "no"])})
        if rng.random() < 0.05:
            rows.append({"t": "spot", "ts": "x", "BTC-USD": 97000.0})
    return rows


def _ledger_rows(rng, n, start=0):
    rows = []
    rules = ["H1_settlement_lag", "H1b_fade_late_longshot", "H3_midband_favorite"]
    for i in range(start, start + n):
        tk = f"KXBTC15M-26NOV25{i // 3:04d}-{i % 5:02d}"
        rule = rng.choice(rules)
        op = {"t": "open", "ts": f"2026-11-25T00:{i % 60:02d}:00+00:00", "ticker": tk,
              "series": "KXBTC15M", "rule": rule, "band": "<2min", "side": "yes",
              "price": 0.9, "contracts": 1, "fee": 0.01, "mins_left": 1.0, "v": 4}
        if i == start and start == 0:
            del op["ts"]                              # 'since' is the first one WITH a ts
        rows.append(op)
        if rng.random() < 0.15:
            rows.append(dict(op, ts=op.get("ts", "z") + "b", price=0.91))   # re-opened key
        if rng.random() < 0.85:
            won = rng.random() < 0.6
            rows.append({"t": "close", "ts": "2026-11-25T01:00:00+00:00", "ticker": tk,
                         "rule": rule, "side": "yes", "price": 0.9,
                         "result": "yes" if won else "no", "won": won,
                         "pnl": round(0.09 if won else -0.91, 2)})
    return rows


def _write(path, rows, extra=b""):
    with open(path, "ab") as f:
        f.write(b"".join(json.dumps(r).encode() + b"\n" for r in rows) + extra)


def _whole_file(path):
    """How the panels read the files before: everything, every rebuild."""
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


@pytest.fixture
def files(tmp_path, monkeypatch):
    log, led = tmp_path / "stage0_crypto.jsonl", tmp_path / "paper_crypto15.jsonl"
    monkeypatch.setattr(s0, "LOG", log)
    monkeypatch.setattr(sb, "LOG", log)
    monkeypatch.setattr(pt, "LEDGER", led)
    monkeypatch.setattr(kd, "_READERS", {}, raising=False)   # (raising=False: the parse
    monkeypatch.setattr(kd, "_PANELS", {}, raising=False)    #  pin also runs on old code)
    monkeypatch.setattr(kd, "_account_payload", lambda: {})
    return log, led


def _assert_same_as_whole_file(log, led):
    kept, _ = kd._reader(kd._CollectorRows, log).rows()
    full = _whole_file(log)
    assert s0.build_report(kept) == s0.build_report(full)
    assert sb.build(kept) == sb.build(full)
    lrows, n_open, _ = kd._reader(kd._LedgerRows, led).rows()
    lfull = _whole_file(led)
    assert pt.build_report(lrows) == pt.build_report(lfull)
    assert n_open == len([r for r in lfull if isinstance(r, dict) and r.get("t") == "open"])
    # and the panels say what the whole-file reports say
    body = kd._build_all()
    rep, srep, prep = s0.build_report(full), sb.build(full), pt.build_report(lfull)
    assert (body["stage0"]["joined"], body["stage0"]["n_settles"]) == (rep["joined"],
                                                                        rep["n_settles"])
    assert body["shadow"]["n_settled_markets"] == srep["n_settled_markets"]
    assert [(r["name"], r["n"], r["net"], r["fillable"]) for r in body["shadow"]["rules"]] == \
        [(k, v["n"], v["net"], v["fillable"]) for k, v in srep["rules"].items()]
    assert (body["paper_crypto"]["n_closed"], body["paper_crypto"]["net"],
            body["paper_crypto"]["since"]) == (prep["n_closed"], prep["net"], prep["since"])
    assert body["paper_crypto"]["open_positions"] == prep["open_positions"][:10]
    return kept, full


def test_the_reports_equal_the_whole_file_through_appends_torn_rows_and_shrinking(files):
    log, led = files
    rng = random.Random(7)
    _write(log, _collector_rows(rng, 300), extra=b"\xff\n")     # a bad byte
    _write(led, _ledger_rows(rng, 400))
    kept, full = _assert_same_as_whole_file(log, led)
    assert len(kept) < 0.75 * len(full)              # only the rows that can matter

    _write(log, _collector_rows(rng, 40, start=280))     # a cycle: new and known markets
    _write(led, _ledger_rows(rng, 50, start=390))
    _assert_same_as_whole_file(log, led)

    torn = json.dumps(_collector_rows(rng, 1, start=900)[0]).encode()
    with open(log, "ab") as f:                           # the reader catches a writer
        f.write(torn[:57])                               # mid-row
    with open(led, "ab") as f:
        f.write(b'{"t": "close", "ticker": "KXBTC15M-26NOV250')
    _assert_same_as_whole_file(log, led)
    with open(log, "ab") as f:
        f.write(torn[57:] + b"\n")
    with open(led, "ab") as f:
        f.write(b'001-01", "rule": "H1_settlement_lag", "won": true, "pnl": 0.09}\n')
    _assert_same_as_whole_file(log, led)

    for p in (log, led):                                 # trimmed in place: shorter file
        data = p.read_bytes()
        p.write_bytes(data[data.index(b"\n", len(data) // 3) + 1:])
    _assert_same_as_whole_file(log, led)


def test_a_log_replaced_by_the_daily_rotation_is_followed(files):
    """The collector may REPLACE stage0_crypto.jsonl once a day (rows older than 30 days
    go to data/archive/). The reader must start over on the new file, never keep counting
    the archived rows, and never hold the file open between reads (Windows cannot replace
    a file someone holds open)."""
    log, led = files
    rng = random.Random(11)
    rows = _collector_rows(rng, 200)
    _write(log, rows)
    _write(led, _ledger_rows(rng, 50))
    before = kd._build_all()
    tmp = log.with_suffix(".rotating")
    _write(tmp, rows[len(rows) // 2:] + _collector_rows(rng, 10, start=500))
    os.replace(tmp, log)                                 # what the rotation does
    _, full = _assert_same_as_whole_file(log, led)
    assert kd._build_all()["stage0"]["n_settles"] < before["stage0"]["n_settles"]
    fd_dir = Path("/proc/self/fd")
    if fd_dir.is_dir():
        held = []
        for fd in fd_dir.iterdir():
            try:
                held.append(os.readlink(fd))
            except OSError:
                pass
        assert str(log) not in held and str(led) not in held


def test_an_edit_in_place_is_picked_up_by_the_periodic_full_reread(files, monkeypatch):
    """An offset reader cannot see an old row changed at the same size behind a later
    append. Each reader starts over from the top every FULL_REREAD_S."""
    log, led = files
    rng = random.Random(3)
    _write(log, _collector_rows(rng, 30))
    _write(led, [])
    kd._build_all()
    data = log.read_bytes()
    flip = data.replace(b'"result": "yes"', b'"result": "YES"', 1)   # a hand repair
    assert flip != data and len(flip) == len(data)
    log.write_bytes(flip)
    _write(log, _collector_rows(rng, 2, start=99))       # and a later append hides it
    clock = {"t": 1e9}
    for rd in kd._READERS.values():
        rd._clock = lambda: clock["t"]
        rd._full_at = clock["t"]
    kd._build_all()
    kept, _ = kd._reader(kd._CollectorRows, log).rows()
    assert s0.build_report(kept) != s0.build_report(_whole_file(log))   # the blind spot
    clock["t"] += kd.FULL_REREAD_S
    _assert_same_as_whole_file(log, led)


def test_a_rebuild_parses_only_what_was_appended(files, monkeypatch):
    """The pin: each rebuild used to json-parse the whole collector log twice (Stage-0,
    then Shadow) and the whole ledger twice (Trading status, then Paper book)."""
    log, led = files
    rng = random.Random(5)
    _write(log, _collector_rows(rng, 100))
    _write(led, _ledger_rows(rng, 100))
    n_rows = len(_whole_file(log)) + len(_whole_file(led))
    parsed = []
    real = json.loads

    def counting(s, *a, **k):
        parsed.append(1)
        return real(s, *a, **k)
    monkeypatch.setattr(json, "loads", counting)
    kd._build_all()
    assert len(parsed) <= n_rows + 5                    # the first pass: each row once
    parsed.clear()
    new = _collector_rows(rng, 1, start=700)
    _write(log, new)
    _write(led, _ledger_rows(rng, 1, start=700))
    body = kd._build_all()
    assert len(parsed) <= len(new) + 3, len(parsed)     # was 2 * n_rows every rebuild
    assert "error" not in body["stage0"] and "error" not in body["paper_crypto"]
    parsed.clear()
    again = kd._build_all()                             # nothing new: nothing parsed,
    assert parsed == [] and again["shadow"] is body["shadow"]    # no report rebuilt


def test_rows_of_an_odd_shape_fail_the_panel_as_they_did(files):
    """Equality includes failing the same way: a row the reports cannot read is kept as
    it is, so the panel shows the same error the whole-file read gave."""
    log, led = files
    _write(log, [{"t": "obs", "mins_left": 5.0, "yes_ask": 0.5, "no_ask": 0.5}])  # no ticker
    _write(led, [{"t": "close", "ticker": "T", "rule": "H1", "pnl": "n/a"}])
    body = kd._build_all()
    with pytest.raises(KeyError):
        s0.build_report(_whole_file(log))
    assert body["stage0"]["error"] == "'ticker'"
    with pytest.raises(ValueError) as e:
        pt.build_report(_whole_file(led))
    assert body["paper_crypto"]["error"] == str(e.value)[:200]
    assert body["trading"]["paper_rows"] == 0


def test_a_ledger_that_cannot_be_opened_is_an_error_not_zero(files):
    log, led = files
    _write(led, _ledger_rows(random.Random(1), 5))
    assert kd._build_all()["trading"]["paper"] is True
    led.unlink()
    led.mkdir()                     # cannot be opened, as a file another program holds
    body = kd._build_all()
    assert set(body["trading"]) == {"error"} and "error" in body["paper_crypto"]
