#!/usr/bin/env python3
"""stage0_collector — the $0 test that decides the 15-min crypto restart.

Protocol (docs/CRYPTO15_RESTART.md, FROZEN 2026-08-04 — do NOT tune mid-sample; the old
composite died of iterative tuning):
  * Every cycle (60s), log EVERY open 15-min crypto market: both sides' bid/ask, volume,
    OI, spot, minutes-to-close. Every market, not just interesting ones — selection bias
    killed sleeves before.
  * Sweep settlements and log results. The join of first-touch price -> outcome is the
    entire experiment.
  * After n >= 1500 joined observations, `report` answers with a frozen price-bucket
    table: does ANY bucket's tradeable price differ from realized settlement frequency
    by more than friction? And does the final-2-min band lag the forming settlement?
    - If no bucket clears friction: no edge exists here; the restart moves venues.
    - If a bucket clears: THAT bucket, THAT side, maker-first, is the paper phase.

Runs anywhere python runs (Windows included: ASCII-only output, UTF-8 files, requests
only). Network calls are injectable for the selftest.

  py scripts/stage0_collector.py collect          # long-running loop (ctrl-c stops)
  py scripts/stage0_collector.py once             # single cycle (cron/Task Scheduler)
  py scripts/stage0_collector.py report
  py scripts/stage0_collector.py snapshot         # append one trend snapshot (on demand)
  py scripts/stage0_collector.py trend
  py scripts/stage0_collector.py rotate           # move rows > 30 days to data/archive
  py scripts/stage0_collector.py reassemble OUT   # archives + live log -> one file
  py scripts/stage0_collector.py selftest

`collect` and `once` are single-instance: while one is alive a second prints "not
starting" and exits 1, because two collectors on one log write every row twice.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:          # lib/ must resolve however this file was started
    sys.path.insert(0, str(ROOT))

from lib.jsonl_io import Follower, append_lines  # noqa: E402 - needs ROOT on sys.path
from lib.single_instance import AlreadyRunning, hold  # noqa: E402

LOG = Path(os.environ.get("STAGE0_LOG") or (ROOT / "data" / "stage0_crypto.jsonl"))

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = ["KXBTC15M", "KXETH15M"]                    # frozen
SPOT_SYMBOL = {"KXBTC15M": "BTC-USD", "KXETH15M": "ETH-USD"}
CYCLE_S = 60                                          # frozen
HISTORY = Path(os.environ.get("STAGE0_HISTORY")
               or (ROOT / "data" / "stage0_history.jsonl"))
# ── rotation (owner decision E, approved 2026-11-25) ─────────────────────────
# Once a day the collector moves rows older than ROTATE_KEEP_DAYS from the live log to
# <archive>/<log stem>-YYYY-MM.jsonl.gz (one gzip member per rotation, by the month of
# each row's ts), so every reader of the live file - trader, healthcheck, news agent,
# dashboards - stops growing with it. The archive is written and VERIFIED (line count
# and a hash of the moved bytes, read back) before the live file is replaced, and the
# live file is replaced whole (temp file + os.replace) or not at all: on Windows that
# fails while another process has the file open, and the collector then simply tries
# again next cycle with nothing lost. A small pending file records a rotation between
# its archive and live steps, so a crash or a refused replace is finished exactly once.
# Full history = the archives in name order, then the live file (`reassemble OUT`).
ROTATE_KEEP_DAYS = 30


def _archive_dir(log: Path) -> Path:
    """Where `log`'s archives go: $STAGE0_ARCHIVE, else an archive/ folder beside it
    (data/archive/ for the live log - git-ignored)."""
    env = os.environ.get("STAGE0_ARCHIVE")
    return Path(env) if env else Path(log).parent / "archive"

# The collect loop no longer writes an hourly trend snapshot (owner decision E, approved
# 2026-11-25): it read the whole log every hour to serve a verdict closed on 2026-08-27.
# `snapshot` adds one on demand; `trend` and `report` work as before.
# Frozen price buckets (cents, inclusive lower edge) for the report join:
BUCKETS = [(1, 5), (5, 10), (10, 20), (20, 35), (35, 50),
           (50, 65), (65, 80), (80, 90), (90, 95), (95, 99)]
TIME_BANDS = [(10.0, 1e9, ">10min"), (2.0, 10.0, "2-10min"), (0.0, 2.0, "<2min")]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── the PC clock against Kalshi's: MEASURED, never used to correct anything ──
# Every row's minutes-to-close, and so the time band a rule fires in, comes from the PC
# clock. If that clock is off by seconds, entries land a cycle early or late and nothing
# says so. Each Kalshi response carries a Date header; we keep what it implies about the
# PC clock so the paper trader can put it in its heartbeat. Correcting mins_left with it
# would change which band entries land in - that is the owner's decision, not this code's.
CLOCK_SAMPLE_MAX_RTT_S = 4.0     # a slower answer says too little about a 5 s question
_CLOCK_SAMPLES: deque = deque(maxlen=64)    # (monotonic at receipt, skew_s, round_trip_s)


def _note_server_clock(url, response, sent_wall: float, got_wall: float) -> None:
    """Record one clock sample from a Kalshi response. Never raises: a measurement must
    not be able to fail a request (test doubles for requests carry no headers at all).

    skew = server - PC. The Date header is in whole seconds, so the server's reading sits
    on average half a second after it; the PC's matching reading is taken as the middle
    of the request. That is good to about +-(0.5 s + half the round trip). Responses a
    cache held for a while (Age > 0) are skipped: their Date may be the stored one."""
    try:
        if not str(url).startswith(KALSHI):
            return
        rtt = got_wall - sent_wall
        if not (0.0 <= rtt <= CLOCK_SAMPLE_MAX_RTT_S):
            return
        headers = response.headers
        try:
            if float(headers.get("Age") or 0) > 0:
                return
        except (TypeError, ValueError):
            pass
        from email.utils import parsedate_to_datetime
        server = parsedate_to_datetime(headers.get("Date"))
        if server.tzinfo is None:
            server = server.replace(tzinfo=timezone.utc)
        skew = (server.timestamp() + 0.5) - (sent_wall + got_wall) / 2.0
        _CLOCK_SAMPLES.append((time.monotonic(), skew, rtt))
    except Exception:  # noqa: BLE001
        pass


def clock_skew_since(mono: float) -> float | None:
    """Kalshi's clock minus the PC clock, in seconds, from the quickest Kalshi response
    received since `mono` (a time.monotonic() reading); None when there was none.
    Positive = the PC clock is BEHIND Kalshi's. A measurement only."""
    best = None
    for at, skew, rtt in list(_CLOCK_SAMPLES):
        if at >= mono and (best is None or rtt < best[1]):
            best = (skew, rtt)
    return None if best is None else round(best[0], 3)


# ── network (thin, injectable) ───────────────────────────────────────────────

def _get(url: str, params: dict | None = None) -> dict:
    import requests
    sent = time.time()
    r = requests.get(url, params=params or {}, timeout=15)
    _note_server_clock(url, r, sent, time.time())      # reads a header; changes nothing
    r.raise_for_status()
    return r.json()


def fetch_open_markets(series: str, get=_get) -> list[dict]:
    """Events -> open markets for one series (the kalshi_15min_signal pattern)."""
    out = []
    ev = get(f"{KALSHI}/events", {"series_ticker": series, "status": "open",
                                  "limit": 200})
    for e in ev.get("events", []):
        et = e.get("event_ticker", "")
        if not et:
            continue
        ms = get(f"{KALSHI}/markets", {"event_ticker": et, "status": "open",
                                       "limit": 200})
        out.extend(ms.get("markets", []))
    return out


def fetch_settled(series: str, get=_get) -> list[dict]:
    ms = get(f"{KALSHI}/markets", {"series_ticker": series, "status": "settled",
                                   "limit": 200})
    return ms.get("markets", [])


def fetch_spot(symbol: str, get=_get) -> float | None:
    try:
        d = get(f"https://api.coinbase.com/v2/prices/{symbol}/spot")
        return float(d["data"]["amount"])
    except Exception:
        return None


def _default_book_fetcher():
    """Authenticated order-book depth, if Kalshi creds are configured (.env). Returns a
    fetch(ticker)->dict|None, or None when auth is absent — the collector then simply
    logs rows without depth. Depth is the weather fill-realism lesson built in from day
    one: a price without resting size behind it is not a tradeable price.

    BUGFIX 2026-08-07: this used to check can_sign() WITHOUT loading .env first, so the
    scheduled task (which gets no shell environment) always saw no credentials and logged
    zero depth — the shadow book's "fills n/a" column was this bug, not a Kalshi limit."""
    try:
        sys.path.insert(0, str(ROOT))
        from lib.envload import load_env
        load_env()
        from lib.kalshi_auth import can_sign, signed_get
        if not can_sign():
            return None

        def fetch(ticker: str):
            try:
                ob = signed_get(f"/markets/{ticker}/orderbook", params={"depth": 5})
                return ob.get("orderbook") or ob
            except Exception:
                return None
        return fetch
    except Exception:
        return None


# ── collection ───────────────────────────────────────────────────────────────

def _dollars(m: dict, name: str) -> float | None:
    v = m.get(f"{name}_dollars", m.get(name))
    if v is None:
        return None
    v = float(v)
    return v if v <= 1.0 else v / 100.0


def _mins_left(close_iso: str, now: datetime) -> float | None:
    try:
        c = datetime.fromisoformat(close_iso.replace("Z", "+00:00"))
        return (c - now).total_seconds() / 60.0
    except (ValueError, TypeError):
        return None


def _settle_ticker(line: str):
    """(True, ticker) if this line is a settle row, else (False, None). Only lines that
    mention "settle" are parsed - however the row was written (with or without spaces).
    Damage never raises: undecodable bytes were replaced on reading, and a line that
    does not parse, or parses but is not a row, is simply not a settle row."""
    if "settle" not in line:
        return False, None
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return False, None
    if isinstance(d, dict) and d.get("t") == "settle":
        return True, d.get("ticker")
    return False, None


class _SettledIndex:
    """Tickers whose settlement is already in the log, kept for the life of the process.

    Every cycle used to re-read and re-parse the whole log to learn this - 1.1 s and a
    300 MB allocation a minute at 97 MB, 99.8% of the cycle, all of it before the first
    request, so every row was stamped that much before its quote. Now the log is read
    once and then only the bytes appended since (by this process or any other writer).

    Rebuilt from the top whenever the file is not simply longer than before: shrunk,
    replaced (the daily rotation does that), or rewritten in place (the bytes just
    before where we stopped are checked each cycle). A last line still without its
    newline is read too, into that cycle's answer only - the old full read saw it."""

    MARK = 256

    def __init__(self, path: Path):
        self.path = Path(path)
        self._f = Follower(self.path)
        self._mark = b""
        self.seen: set = set()

    def _read_at(self, start: int, n: int) -> bytes | None:
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                return f.read(n)
        except OSError:
            return None

    def refresh(self) -> set:
        off = self._f.offset
        if off and self._mark and self._read_at(off - len(self._mark),
                                                len(self._mark)) != self._mark:
            self._f.rewind()
        restarted, lines = self._f.poll()
        if restarted:
            self.seen = set()
        for line in lines:
            is_settle, tk = _settle_ticker(line)
            if is_settle:
                self.seen.add(tk)
        off = self._f.offset
        self._mark = ((self._read_at(max(0, off - self.MARK), min(off, self.MARK)) or b"")
                      if off else b"")
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = off
        if size > off:                                   # a torn (or newline-less) tail
            tail = (self._read_at(off, min(size - off, 1 << 20)) or b"")
            is_settle, tk = _settle_ticker(tail.decode("utf-8", "replace"))
            if is_settle and tk not in self.seen:
                return self.seen | {tk}
        return self.seen


_SETTLED: dict[str, _SettledIndex] = {}


def _seen_settles(path: Path) -> set:
    """Tickers whose settlement is already in the log (this process's index of it,
    brought up to date). Callers must not change the set they are given."""
    key = os.path.abspath(str(path))
    idx = _SETTLED.get(key)
    if idx is None:
        idx = _SETTLED[key] = _SettledIndex(Path(path))
    return idx.refresh()


def run_cycle(get=_get, now: datetime | None = None, path: Path | None = None,
              fetch_book=None) -> dict:
    """One collection pass. Returns counters for the log line. fetch_book: optional
    callable(ticker)->book dict; defaults to authenticated depth when creds exist."""
    p = path or LOG
    p.parent.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    if fetch_book is None:
        fetch_book = _default_book_fetcher()
    rows, n_obs, n_settle = [], 0, 0
    seen = _seen_settles(p)                    # read-only: this cycle's go in `logged`
    logged: set = set()

    for series in SERIES:
        spot = fetch_spot(SPOT_SYMBOL[series], get=get)
        try:
            markets = fetch_open_markets(series, get=get)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] discovery failed for {series}: {e}")
            continue
        for m in markets:
            row = {
                "t": "obs", "ts": now.isoformat(), "series": series,
                "ticker": m.get("ticker"), "strike": m.get("floor_strike"),
                "close_ts": m.get("close_time"),
                "mins_left": _mins_left(m.get("close_time") or "", now),
                "yes_bid": _dollars(m, "yes_bid"), "yes_ask": _dollars(m, "yes_ask"),
                "no_bid": _dollars(m, "no_bid"), "no_ask": _dollars(m, "no_ask"),
                "volume": m.get("volume"), "oi": m.get("open_interest"),
                "spot": spot,
            }
            if fetch_book is not None and row["ticker"]:
                book = fetch_book(row["ticker"])
                if book is not None:
                    row["book"] = book
            rows.append(row)
            n_obs += 1
        try:
            for m in fetch_settled(series, get=get):
                tk = m.get("ticker")
                if (tk and tk not in seen and tk not in logged
                        and m.get("result") in ("yes", "no")):
                    rows.append({"t": "settle", "ts": now.isoformat(), "series": series,
                                 "ticker": tk, "result": m["result"]})
                    logged.add(tk)
                    n_settle += 1
        except Exception as e:  # noqa: BLE001
            print(f"[warn] settle sweep failed for {series}: {e}")

    # One write per cycle, and never onto a torn line: after a crash mid-append the next
    # row used to be glued to the fragment and lost with it (lib/jsonl_io.append_lines).
    append_lines(p, [json.dumps(r, separators=(",", ":")) for r in rows])
    return {"obs": n_obs, "settles": n_settle}


_REPORT_OBS_KEYS = ("t", "ticker", "mins_left", "yes_ask", "no_ask")


def iter_rows(path: Path):
    """Every parseable row of a log, streamed: one line in memory at a time, never the
    whole file as objects (that was 1 GB for the hourly snapshot at 97 MB, 5 GB at
    five times). The order book, stored last on each observation and about half its
    bytes, is cut off before parsing whenever what the report reads survives the cut;
    otherwise the whole line is parsed. Undecodable bytes are replaced; unparseable
    lines are skipped. A missing file yields nothing."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        for raw in f:
            line = raw.decode("utf-8", "replace")
            cut = line.find('"book"')
            if cut > 0:
                try:
                    d = json.loads(line[:cut].rstrip().rstrip(",") + "}")
                    if isinstance(d, dict) and all(k in d for k in _REPORT_OBS_KEYS):
                        yield d
                        continue
                except json.JSONDecodeError:
                    pass
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def write_snapshot(path: Path | None = None, history: Path | None = None) -> None:
    """Append a compact snapshot of the current report to the trajectory history.
    Read-aid only — collection and the frozen verdict rule are untouched."""
    hp = history or HISTORY
    lp = path or LOG
    rep = build_report(iter_rows(lp))
    cells = []
    for (band, bucket), c in rep["table"].items():
        if c["n"]:
            cells.append({"band": band, "bucket": bucket, "n": c["n"],
                          "gap": round(c["wins"] / c["n"] - c["cost"] / c["n"], 4),
                          "fee": round(c["fee"] / c["n"], 3)})
    append_lines(hp, [json.dumps({"ts": _now_iso(), "joined": rep["joined"],
                                  "cells": cells}, separators=(",", ":"))])


# ── rotation ─────────────────────────────────────────────────────────────────

_TS_RE = re.compile(rb'"ts"\s*:\s*"([^"]+)"')


def _row_time(line: bytes) -> datetime | None:
    m = _TS_RE.search(line)
    if not m:
        return None
    try:
        t = datetime.fromisoformat(m.group(1).decode("ascii").replace("Z", "+00:00"))
    except (UnicodeDecodeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _archive_path(log: Path, archive: Path, month: str) -> Path:
    return archive / f"{log.stem}-{month}.jsonl.gz"


def _pending_path(log: Path, archive: Path) -> Path:
    return archive / f"{log.stem}.rotation-pending.json"


def _plan(log: Path, cutoff: datetime) -> dict | None:
    """The rows to move: the longest run of COMPLETE lines from the top of the file that
    come before the first row dated at or after `cutoff`. Lines with no readable ts
    travel with their neighbours (month of the next dated row, else the previous).
    Returns {"prefix_bytes", "prefix_sha256", "months": {YYYY-MM: [n, sha256]}} or None
    when there is nothing to move. Streams; holds no row."""
    import hashlib
    months: dict[str, list] = {}
    hashes: dict[str, "hashlib._Hash"] = {}
    whole = hashlib.sha256()
    offset, undated, last_month = 0, [], None
    try:
        f = open(log, "rb")
    except OSError:
        return None
    with f:
        for line in f:
            if not line.endswith(b"\n"):
                break                                    # a torn tail is never moved
            t = _row_time(line)
            if t is not None and t >= cutoff:
                break
            if t is None:
                undated.append(line)
            else:
                last_month = t.strftime("%Y-%m")
                for ln in undated + [line]:
                    m = months.setdefault(last_month, [0, None])
                    m[0] += 1
                    hashes.setdefault(last_month, hashlib.sha256()).update(ln)
                undated = []
            whole.update(line)
            offset += len(line)
    if undated:                                          # trailing undated lines
        if last_month is None:
            return None                                  # nothing datable: leave it
        for ln in undated:
            months[last_month][0] += 1
            hashes[last_month].update(ln)
    if not months:
        return None
    for k in months:
        months[k][1] = hashes[k].hexdigest()
    return {"prefix_bytes": offset, "prefix_sha256": whole.hexdigest(), "months": months}


def _prefix_lines_by_month(log: Path, prefix_bytes: int):
    """Yield (month, line) for the planned prefix, assigning undated lines as _plan."""
    undated, last = [], None
    with open(log, "rb") as f:
        left = prefix_bytes
        for line in f:
            if left <= 0:
                break
            left -= len(line)
            t = _row_time(line)
            if t is None:
                undated.append(line)
                continue
            last = t.strftime("%Y-%m")
            for ln in undated:
                yield last, ln
            undated = []
            yield last, line
    for ln in undated:
        yield last, ln


def _count_lines_gz(path: Path) -> int:
    import gzip
    if not path.exists():
        return 0
    n = 0
    with gzip.open(path, "rb") as g:
        while True:
            chunk = g.read(1 << 20)
            if not chunk:
                return n
            n += chunk.count(b"\n")


def _append_month(log: Path, archive: Path, month: str, prefix_bytes: int,
                  old_count: int, n_new: int, sha: str) -> None:
    """Archive `month`'s share of the prefix: existing archive + one new gzip member, in
    a temp file, read back and checked (line count, hash of the new lines) before it
    replaces the archive. Raises on any mismatch; the archive is then untouched."""
    import gzip
    import hashlib
    import shutil
    final = _archive_path(log, archive, month)
    tmp = final.with_name(final.name + ".tmp")
    try:
        with open(tmp, "wb") as out:
            if final.exists():
                with open(final, "rb") as src:
                    shutil.copyfileobj(src, out, 1 << 20)
            with gzip.GzipFile(fileobj=out, mode="ab", mtime=0) as g:
                for m, line in _prefix_lines_by_month(log, prefix_bytes):
                    if m == month:
                        g.write(line)
            out.flush()
            os.fsync(out.fileno())
        h, n = hashlib.sha256(), 0
        with gzip.open(tmp, "rb") as g:
            for line in g:
                if n >= old_count:
                    h.update(line)
                n += 1
        if n != old_count + n_new or h.hexdigest() != sha:
            raise RuntimeError(f"archive {final.name} did not verify "
                               f"({n} lines, expected {old_count + n_new})")
        os.replace(tmp, final)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_json_atomic(path: Path, obj: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


def rotate_log(path: Path | None = None, archive: Path | None = None,
               now: datetime | None = None, keep_days: int = ROTATE_KEEP_DAYS) -> dict:
    """Move rows older than `keep_days` from the live log to monthly gzip archives.

    Returns what happened: {"moved": rows, "months": [...]} or {"moved": 0} when there
    was nothing to do. Raises PermissionError when a file could not be replaced because
    someone has it open (Windows) - nothing is lost and the caller simply retries later;
    a pending rotation is then finished first. Must run in the collector's own process
    (or under its lock): rows appended between the copy and the replace would be lost."""
    import hashlib
    import shutil
    log = Path(path or LOG)
    arch = Path(archive) if archive else _archive_dir(log)
    now = now or datetime.now(timezone.utc)
    pend = _pending_path(log, arch)
    if pend.exists():
        plan = json.loads(pend.read_text(encoding="utf-8"))
    else:
        from datetime import timedelta
        plan = _plan(log, now - timedelta(days=keep_days))
        if plan is None:
            return {"moved": 0}
        arch.mkdir(parents=True, exist_ok=True)
        for month in plan["months"]:
            plan["months"][month] = [*plan["months"][month],
                                     _count_lines_gz(_archive_path(log, arch, month))]
        _write_json_atomic(pend, plan)
    def archived(month):
        return _count_lines_gz(_archive_path(log, arch, month))

    # 1. the archives (each month once: a month already holding its rows is skipped)
    h = hashlib.sha256()
    with open(log, "rb") as f:
        left = plan["prefix_bytes"]
        while left > 0:
            chunk = f.read(min(1 << 20, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
    if h.hexdigest() != plan["prefix_sha256"]:
        pend.unlink()
        if all(archived(m) == old + n for m, (n, _sha, old) in plan["months"].items()):
            # archived, and the live file already replaced: only the pending note was
            # left behind (a crash between the replace and its removal)
            return {"moved": sum(v[0] for v in plan["months"].values()),
                    "months": sorted(plan["months"])}
        raise RuntimeError("live log changed since the rotation was planned; "
                           "nothing removed from it, planning again next time")
    for month, (n_new, sha, old_count) in sorted(plan["months"].items()):
        have = archived(month)
        if have == old_count + n_new:
            continue                                     # done before a crash/refusal
        if have != old_count:
            raise RuntimeError(f"{_archive_path(log, arch, month).name} holds {have} "
                               f"lines, expected {old_count}: left for a human")
        _append_month(log, arch, month, plan["prefix_bytes"], old_count, n_new, sha)
    # 2. the live file, whole: everything after the moved rows, then one replace
    tmp = log.with_name(f"{log.stem}.rotate-tmp{log.suffix}")
    try:
        with open(log, "rb") as src, open(tmp, "wb") as out:
            size = os.fstat(src.fileno()).st_size
            src.seek(plan["prefix_bytes"])
            shutil.copyfileobj(src, out, 1 << 20)
            out.flush()
            os.fsync(out.fileno())
        if tmp.stat().st_size != size - plan["prefix_bytes"]:
            raise RuntimeError("live copy is short; not replaced")
        os.replace(tmp, log)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    pend.unlink()
    moved = sum(v[0] for v in plan["months"].values())
    return {"moved": moved, "months": sorted(plan["months"])}


def reassemble(out: Path, path: Path | None = None, archive: Path | None = None) -> int:
    """Write the full history - every archive in month order, then the live log - to
    `out`, for research tools (STAGE0_LOG=out). Returns the number of lines written."""
    import gzip
    import shutil
    log = Path(path or LOG)
    arch = Path(archive) if archive else _archive_dir(log)
    parts = sorted(arch.glob(f"{log.stem}-????-??.jsonl.gz")) if arch.exists() else []
    with open(out, "wb") as dst:
        for part in parts:
            with gzip.open(part, "rb") as g:
                shutil.copyfileobj(g, dst, 1 << 20)
        if log.exists():
            with open(log, "rb") as src:
                shutil.copyfileobj(src, dst, 1 << 20)
    with open(out, "rb") as f:
        return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))


class _Rotation:
    """When the loop rotates: once per UTC day (at the first cycle of the day), and on
    every cycle while a rotation is pending or was refused (a reader had the file open).
    Any other failure waits for the next day, so a stuck rotation never costs a cycle
    more than once a day. Never raises."""

    def __init__(self):
        self.done_day = None

    def maybe(self, now: datetime | None = None, path: Path | None = None,
              archive: Path | None = None) -> dict | None:
        now = now or datetime.now(timezone.utc)
        log = Path(path or LOG)
        arch = Path(archive) if archive else _archive_dir(log)
        pending = _pending_path(log, arch).exists()
        if self.done_day == now.date() and not pending:
            return None
        try:
            r = rotate_log(path=path, archive=archive, now=now)
        except PermissionError as e:
            print(f"[{_now_iso()}] rotation waits for a reader to let go "
                  f"({type(e).__name__}); retrying next cycle")
            return {"retry": True}
        except Exception as e:  # noqa: BLE001
            print(f"[warn] rotation failed: {type(e).__name__}: {str(e)[:160]}")
            self.done_day = now.date()
            return {"error": str(e)[:160]}
        self.done_day = now.date()
        if r.get("moved"):
            print(f"[{_now_iso()}] rotated {r['moved']} rows older than "
                  f"{ROTATE_KEEP_DAYS} days -> {arch} ({', '.join(r['months'])})")
        return r


def collect_loop() -> int:
    print(f"stage0 collector - every {CYCLE_S}s, series {SERIES} -> {LOG}")
    print("ctrl-c to stop. Frozen protocol: no parameter changes mid-sample.")
    rotation = _Rotation()
    while True:
        t0 = time.time()
        try:
            c = run_cycle()
            print(f"[{_now_iso()}] obs={c['obs']} new_settles={c['settles']}")
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[warn] cycle failed: {e}")
        rotation.maybe()                     # after the cycle's rows; never raises
        time.sleep(max(1.0, CYCLE_S - (time.time() - t0)))


# ── report: the join that answers everything ─────────────────────────────────

def kalshi_taker_fee(price: float) -> float:
    import math
    if not (0 < price < 1):
        return 0.0
    return math.ceil(0.07 * price * (1.0 - price) * 100) / 100.0


def build_report(rows) -> dict:
    """First-obs-per-(ticker,band) price vs settlement outcome, frozen buckets.
    `rows`: any iterable of rows, read once (a list, or iter_rows() streaming a log)."""
    settles: dict = {}
    # first observation per ticker per time band (entry realism: the price you SAW first);
    # only the two prices the join reads are kept, not the row with its order book
    first: dict[tuple, dict] = {}
    for r in rows:
        t = r.get("t")
        if t == "settle":
            settles[r["ticker"]] = r["result"]
            continue
        if t != "obs" or r.get("mins_left") is None:
            continue
        band = next((b[2] for b in TIME_BANDS if b[0] <= r["mins_left"] < b[1]), None)
        if band is None:
            continue
        key = (r["ticker"], band)
        if key not in first:
            first[key] = {"yes_ask": r.get("yes_ask"), "no_ask": r.get("no_ask")}

    def bucket_of(price_c: float):
        return next((f"{lo:02d}-{hi:02d}c" for lo, hi in BUCKETS
                     if lo <= price_c < hi), None)

    # each joined obs contributes BOTH sides: buying YES at yes_ask, buying NO at no_ask
    table: dict[tuple, dict] = {}
    joined = 0
    for (ticker, band), r in first.items():
        result = settles.get(ticker)
        if result is None:
            continue
        joined += 1
        for side, ask, won in (("yes", r.get("yes_ask"), result == "yes"),
                               ("no", r.get("no_ask"), result == "no")):
            if ask is None or not (0 < ask < 1):
                continue
            b = bucket_of(ask * 100)
            if b is None:
                continue
            cell = table.setdefault((band, b), {"n": 0, "cost": 0.0, "wins": 0,
                                                "fee": 0.0})
            cell["n"] += 1
            cell["cost"] += ask
            cell["wins"] += 1 if won else 0
            cell["fee"] += kalshi_taker_fee(ask)
    return {"joined": joined, "n_settles": len(settles),
            "n_first_obs": len(first), "table": table}


def print_report(rep: dict) -> None:
    print(f"stage0 report - joined market-band observations: {rep['joined']} "
          f"(settled markets: {rep['n_settles']}, first-obs rows: {rep['n_first_obs']})")
    if rep["joined"] == 0:
        print("nothing joined yet - the collector needs to observe markets BEFORE they")
        print("settle. Leave `collect` running; check back after a few hours.")
        return
    if rep["joined"] < 1500:
        print(f"NOTE: n < 1500 - directional reads only, NO verdict yet (frozen protocol).")
    print()
    print("band     bucket   n     avg_cost  realized  gap      fee   verdict")
    for band in [b[2] for b in TIME_BANDS]:
        for lo, hi in BUCKETS:
            b = f"{lo:02d}-{hi:02d}c"
            cell = rep["table"].get((band, b))
            if not cell or cell["n"] == 0:
                continue
            n = cell["n"]
            cost = cell["cost"] / n
            real = cell["wins"] / n
            fee = cell["fee"] / n
            gap = real - cost           # >0: buying this side at this price was +EV gross
            verdict = "edge?" if gap - fee > 0.01 and n >= 100 else \
                      ("thin-n" if n < 100 else "no")
            print(f"{band:8} {b:8} {n:5} {cost:8.3f} {real:9.3f} {gap:+8.3f} "
                  f"{fee:5.2f}  {verdict}")
    print()
    print("gap = realized win freq - avg cost (per $1 contract), BEFORE fees.")
    print("A bucket only matters if gap - fee stays positive at n >= 100+ AND survives")
    print("the maker/adverse-selection questions in docs/CRYPTO15_RESTART.md.")


# ── trend: is a cell's gap HOLDING as n grows, or regressing to the fee line? ─

def classify_trajectory(points: list[tuple[int, float]]) -> str:
    """points = [(n, gap), ...] in snapshot order. A real edge's gap holds as n grows;
    noise shrinks toward zero. Compares the latest gap to the gap around half the
    current sample. Pure read-aid — never a verdict."""
    pts = [(n, g) for n, g in points if n > 0]
    if len(pts) < 3:
        return "insufficient"
    n_last, g_last = pts[-1]
    half = next((g for n, g in pts if n >= n_last / 2), pts[0][1])
    if half == 0:
        return "stable" if abs(g_last) < 0.01 else "strengthening"
    if g_last * half < 0:
        return "flipped"
    ratio = abs(g_last) / abs(half)
    if ratio < 0.5:
        return "fading"
    if ratio > 1.5:
        return "strengthening"
    return "stable"


def print_trend(history: Path | None = None, min_n: int = 20) -> None:
    hp = history or HISTORY
    if not hp.exists():
        print(f"no trajectory history yet at {hp} - add a snapshot with")
        print("`py scripts/stage0_collector.py snapshot` (the collect loop no longer does).")
        return
    snaps = []
    for line in hp.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            snaps.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    if not snaps:
        print("history file empty.")
        return
    series: dict[tuple, list] = {}
    for s in snaps:
        for c in s.get("cells", []):
            series.setdefault((c["band"], c["bucket"]), []).append((c["n"], c["gap"]))
    latest = snaps[-1]
    print(f"stage0 trend - {len(snaps)} snapshots, latest joined={latest.get('joined')} "
          f"({latest.get('ts', '')[:16]})")
    print()
    print("band     bucket   n_now  gap_now  ci95    traj           read")
    import math
    flagged = []
    for (band, bucket), pts in sorted(series.items()):
        n_now, gap_now = pts[-1]
        if n_now < min_n:
            continue
        cell_fee = 0.02
        for s in reversed(snaps):
            for c in s.get("cells", []):
                if c["band"] == band and c["bucket"] == bucket:
                    cell_fee = c.get("fee", 0.02)
                    break
            break
        # binomial 95% CI on the realized frequency, as a gap uncertainty band
        r = None
        ci = 1.96 * math.sqrt(0.25 / n_now)      # worst-case p=0.5 (conservative)
        traj = classify_trajectory(pts)
        sig = abs(gap_now) > ci + cell_fee
        read = ("CANDIDATE" if sig and traj in ("stable", "strengthening") and n_now >= 100
                else "watch" if sig and traj != "fading"
                else "noise-like")
        if read == "CANDIDATE":
            flagged.append((band, bucket, n_now, gap_now))
        print(f"{band:8} {bucket:8} {n_now:5}  {gap_now:+7.3f}  {ci:5.3f}  {traj:13}  {read}")
    print()
    if flagged:
        print("CANDIDATES (gap beyond CI+fee, trajectory holding, n>=100):")
        for band, bucket, n, g in flagged:
            print(f"  {band} {bucket}: gap {g:+.3f} at n={n} - pre-registered next step is")
            print("  the maker/adverse-selection checks in docs/CRYPTO15_RESTART.md, NOT sizing.")
    else:
        print("no candidates yet - gaps are inside CI+fee or trajectories fading/thin.")
    print("Discipline: a pattern found here is a HYPOTHESIS; it must hold on data")
    print("collected AFTER you name it, before it earns a paper phase.")


# ── selftest (no network) ────────────────────────────────────────────────────

def _selftest() -> int:
    from datetime import timedelta
    now = datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc)

    def fake_get(url, params=None):
        params = params or {}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV1"}]}
        if url.endswith("/markets") and "event_ticker" in params:
            return {"markets": [{
                "ticker": "KXBTC15M-TEST-1", "floor_strike": 64000.0,
                "close_time": (now + timedelta(minutes=5)).isoformat(),
                "yes_ask_dollars": 0.07, "yes_bid_dollars": 0.03,
                "no_ask_dollars": 0.95, "no_bid_dollars": 0.91,
                "volume": 10, "open_interest": 5}]}
        if url.endswith("/markets"):    # settled sweep
            return {"markets": [{"ticker": "KXBTC15M-TEST-0", "result": "no"}]}
        if "coinbase" in url:
            return {"data": {"amount": "64000.00"}}
        raise AssertionError(f"unexpected url {url}")

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "s0.jsonl"
        c = run_cycle(get=fake_get, now=now, path=p)
        # 2 series x 1 market; the fixture serves the SAME settled ticker to both
        # series, and the in-cycle seen-set correctly dedupes it to one settle row.
        assert c == {"obs": 2, "settles": 1}, c
        rows = [json.loads(l) for l in p.read_text().splitlines()]
        obs = [r for r in rows if r["t"] == "obs"]
        assert obs[0]["yes_ask"] == 0.07 and obs[0]["mins_left"] == 5.0
        # second cycle must not duplicate the settle (seen-set)
        c2 = run_cycle(get=fake_get, now=now, path=p)
        assert c2["settles"] == 0, c2

        # report join: make the observed market settle 'no' -> buying NO at 0.95 won,
        # buying YES at 0.07 lost.
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": "settle", "ticker": "KXBTC15M-TEST-1",
                                "result": "no"}) + "\n")
        rep = build_report([json.loads(l) for l in p.read_text().splitlines()])
        assert rep["joined"] >= 1
        yes_cell = rep["table"].get(("2-10min", "05-10c"))
        no_cell = rep["table"].get(("2-10min", "95-99c"))
        assert yes_cell and yes_cell["wins"] == 0        # YES @7c lost
        assert no_cell and no_cell["wins"] == no_cell["n"]  # NO @95c won
    assert kalshi_taker_fee(0.07) == 0.01

    # the clock measurement: Kalshi's Date header (whole seconds, so centred half a
    # second on) minus the PC clock at the middle of the request. Never raises.
    class _Answer:
        headers = {"Date": "Thu, 01 Jan 2026 00:00:10 GMT"}
    pc = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    mark = time.monotonic()
    _note_server_clock(KALSHI + "/events", _Answer(), pc, pc + 0.2)
    assert abs(clock_skew_since(mark) - 10.4) < 1e-6, clock_skew_since(mark)
    _note_server_clock(KALSHI + "/events", object(), pc, pc)      # no headers: ignored
    assert clock_skew_since(time.monotonic() + 1) is None

    # trajectory classifier: holds -> stable; shrinks toward 0 as n grows -> fading
    assert classify_trajectory([(20, 0.15), (60, 0.14), (120, 0.15)]) == "stable"
    assert classify_trajectory([(20, 0.15), (60, 0.06), (120, 0.02)]) == "fading"
    assert classify_trajectory([(20, 0.03), (60, 0.04), (120, 0.12)]) == "strengthening"
    assert classify_trajectory([(20, 0.10), (120, -0.05)]) == "insufficient"
    assert classify_trajectory([(20, 0.10), (60, 0.08), (120, -0.05)]) == "flipped"

    # snapshot -> history -> trend round-trip
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        lp, hp = Path(td) / "log.jsonl", Path(td) / "hist.jsonl"
        with open(lp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"t": "obs", "ticker": "T9", "mins_left": 1.0,
                                "yes_ask": 0.85, "no_ask": 0.17}) + "\n")
            f.write(json.dumps({"t": "settle", "ticker": "T9", "result": "yes"}) + "\n")
        write_snapshot(path=lp, history=hp)
        snap = json.loads(hp.read_text().splitlines()[0])
        assert snap["joined"] == 1 and any(c["bucket"] == "80-90c" for c in snap["cells"])

    # rotation: rows older than ROTATE_KEEP_DAYS go to a verified monthly archive, the
    # live file keeps the rest, and the two reassemble to the original byte for byte
    # - for LF rows and for the CRLF rows older Windows runs wrote in text mode. (Bytes,
    # not write_text: text mode on Windows would turn the fixture's \n into \r\n.)
    for eol in (b"\n", b"\r\n"):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "s0.jsonl"
            rows = [json.dumps({"t": "obs", "ts": (now - timedelta(days=d)).isoformat()})
                    .encode() for d in (45, 40, 31, 29, 1)]
            original = eol.join(rows) + eol
            lp.write_bytes(original)
            r = rotate_log(path=lp, now=now)
            assert r == {"moved": 3, "months": ["2026-06", "2026-07"]}, r
            assert lp.read_bytes() == eol.join(rows[3:]) + eol
            assert reassemble(Path(td) / "full.jsonl", path=lp) == 5
            assert (Path(td) / "full.jsonl").read_bytes() == original
    print("selftest OK")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd in ("collect", "once", "rotate"):
        # ONE collector per log: a second copy logs every observation and every
        # settlement twice. Taken here, never inside run_cycle - tests, the selftest
        # and the paper trader call the cycle functions directly.
        try:
            hold("stage0_collector")
        except AlreadyRunning as e:
            print(f"not starting: {e}; a second copy would log every row twice")
            return 1
    if cmd == "collect":
        return collect_loop()
    if cmd == "once":
        c = run_cycle()
        print(f"obs={c['obs']} new_settles={c['settles']} -> {LOG}")
        return 0
    if cmd == "rotate":                  # by hand, under the collector's lock
        r = rotate_log()
        print(f"moved {r.get('moved', 0)} rows -> {_archive_dir(LOG)}")
        return 0
    if cmd == "reassemble" and len(sys.argv) > 2:
        n = reassemble(Path(sys.argv[2]))
        print(f"{n} lines -> {sys.argv[2]}  (then: $env:STAGE0_LOG=\"{sys.argv[2]}\")")
        return 0
    if cmd == "report":
        print_report(build_report(iter_rows(LOG)))
        return 0
    if cmd == "trend":
        print_trend()
        return 0
    if cmd == "snapshot":
        write_snapshot()
        print(f"snapshot appended -> {HISTORY}")
        return 0
    if cmd == "selftest":
        return _selftest()
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
