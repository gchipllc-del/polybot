"""
Kalshi 15-min trader dashboard — the crypto-15 restart, at a glance.

Flask app + single-page HTML at localhost:5153 (POLYBOT_CRYPTO_DASH_PORT). Auto-refreshes
every 20s. No external JS deps; one inline template.

Panels:
  * Trading status (live: never; paper: from the forward ledger itself)
  * Paper book     (scripts/paper_trader.py's forward-only ledger, its own report)
  * Shadow book    (scripts/shadow_book.py's replay of the frozen rules)
  * Stage-0        (scripts/stage0_collector.py's mispricing table)
  * Account        (the Kalshi balance, cached and fetched on its own thread)

Seven legacy panels (Cron Health, All-up P&L, Live Markets, Open Paper Trades, Per Asset,
Calibration, Recent Settled) and the routes /api/live, /api/paper, /api/account and
/api/cron were removed on 2026-11-25 (owner decision E): they read files only the macOS
launchd jobs write, so on the Windows PC they said 'No open paper trades' beside the real
Paper book. The page only ever fetched /api/all.

Everything is read from local files except the balance, the only signed call, which
degrades gracefully when ``kalshi_auth`` isn't configured.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent


# ── the Kalshi balance: one cached value per process, fetched in the background ──
#
# The balance used to be fetched inline: on EVERY request of the weather page (which
# polls every 20 s) and inside every crypto snapshot rebuild, between the file panels -
# six private-key loads and one signed call each time, about 5,800 calls a day with both
# tabs open for an account that only paper-trades. A Kalshi that accepted the connection
# and never answered held each request, and each rebuild, for 15 s.
#
# Now a request only READS the cache. When the cached value is older than BALANCE_TTL_S
# it also asks for a refresh - on its own thread, never waited for - so the signed call
# is never inside a page request and never between _build_all's file panels. When a
# fetch fails the last balance that came back is kept, with its age and the reason, and
# the next try comes after BALANCE_RETRY_S.

BALANCE_TTL_S = 300.0        # a paper account's balance does not move by the minute
BALANCE_RETRY_S = 60.0       # after a fetch that failed
BALANCE_TIMEOUT_S = 4.0      # for the signed call (it was 15 s)

_BAL: dict = {"account": None,   # what the latest attempt returned (auth, balance, error)
              "failed": False,   # ... and whether that attempt failed
              "tried": None,     # monotonic time the latest attempt ended
              "good": None,      # the last balance that came back, with when:
              "good_t": None,    #   monotonic time, for its age
              "good_at": None,   #   ISO time, for the page
              "busy": False, "thread": None}
_BAL_LOCK = threading.Lock()


def _fetch_account() -> tuple[dict, bool]:
    """(account, failed). The signed call itself - the only place a dashboard talks to
    Kalshi. Runs on the balance thread only."""
    from lib.kalshi_auth import signed_get, status as auth_status

    base = {"auth": auth_status(), "balance_dollars": None, "error": None}
    if not base["auth"].get("can_sign"):
        base["error"] = "auth not configured (run kalshi-auth-status)"
        return base, False                 # an answer, not a failure: no need to hurry back
    try:
        data = signed_get("/portfolio/balance", timeout=BALANCE_TIMEOUT_S)
        # Kalshi returns cents; convert
        base["balance_dollars"] = round(data.get("balance", 0) / 100.0, 2)
        base["portfolio_value"] = data.get("portfolio_value")
        return base, False
    except Exception as e:  # noqa: BLE001
        base["error"] = str(e)[:200]
        return base, True


def _refresh_balance() -> None:
    account, failed = None, True
    try:
        account, failed = _fetch_account()
    except Exception as e:  # noqa: BLE001 - said in the panel, not lost on a thread
        account = {"auth": None, "balance_dollars": None,
                   "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        now = time.monotonic()
        with _BAL_LOCK:
            _BAL.update(account=account, failed=failed, tried=now, busy=False)
            if account and account.get("balance_dollars") is not None:
                _BAL.update(good={k: account.get(k) for k in ("balance_dollars", "portfolio_value")},
                            good_t=now, good_at=datetime.now(timezone.utc).isoformat())


def _balance_fetching() -> bool:
    """Is a fetch in flight? By its thread, like the snapshot (call with _BAL_LOCK held)."""
    t = _BAL.get("thread")
    return bool(_BAL.get("busy")) and t is not None and t.is_alive()


def account_snapshot() -> dict:
    """The Kalshi balance and auth status, FROM THE CACHE - this never calls Kalshi and
    never waits. A value older than its TTL (or none yet) starts ONE background fetch.

      balance_dollars  the last balance that came back, or None
      fetched_at/age_s when that balance was fetched (ISO) and how old it is
      error            why the latest attempt gave no balance, or None
      pending          True until the first attempt has ended
      auth             kalshi_auth.status() as of the latest attempt"""
    with _BAL_LOCK:
        now = time.monotonic()
        tried = _BAL.get("tried")
        due = tried is None or now - tried >= (BALANCE_RETRY_S if _BAL.get("failed")
                                                else BALANCE_TTL_S)
        if due and not _balance_fetching():
            t = threading.Thread(target=_refresh_balance, name="kalshi-balance", daemon=True)
            _BAL.update(busy=True, thread=t)
            try:
                t.start()
            except Exception as e:  # noqa: BLE001 - "can't start new thread"
                _BAL.update(busy=False, thread=None, failed=True, tried=now,
                            account=dict(_BAL.get("account") or {"auth": None},
                                         balance_dollars=None,
                                         error=f"the balance fetch could not start - "
                                               f"{type(e).__name__}: {str(e)[:200]}"))
        account, good = _BAL.get("account"), _BAL.get("good")
        good_t, good_at = _BAL.get("good_t"), _BAL.get("good_at")
    out = {"auth": None, "balance_dollars": None, "error": None, "fetched_at": None,
           "age_s": None, "pending": account is None}
    if account is not None:
        out.update(auth=account.get("auth"), error=account.get("error"))
    if good is not None:                   # kept across a later failure, with its age
        out.update(good, fetched_at=good_at, age_s=round(now - good_t, 1))
    return out


def _account_payload() -> dict:
    """The Account panel: the cached balance (see account_snapshot)."""
    return account_snapshot()


# ── the two big files, read incrementally ─────────────────────────────────────
#
# Each rebuild used to parse the whole collector log TWICE (Stage-0, then Shadow) and the
# paper ledger twice (Trading status, then Paper book), holding every row in a list:
# 11-13 s of CPU and 0.9-1.1 GB per rebuild at today's size, growing by about 0.25 s and
# 20 MB a day, once a minute while a tab is open and every 15 minutes for the watchdog.
#
# Now one reader per file (lib.jsonl_io.Follower) reads only what was appended since the
# last rebuild and keeps ONLY the rows the reports can ever use; those rows go to the
# repo's own report functions - stage0_collector.build_report, shadow_book.build and
# paper_trader.build_report - so the page and the CLI reports cannot drift apart: nothing
# of the join, the fees or the P&L is written a second time here, only "which rows can
# never matter" (pinned against the whole-file result in tests/test_kalshi_dashboard_
# incremental.py). A row whose classification raises is kept as it is, so the report
# raises on it exactly as it did on the whole file.
#
# The file can be REPLACED under us (the collector's daily rotation moves rows older
# than 30 days into data/archive/) or shrink: the Follower notices and the reader starts
# over from the top. An old row edited in place at the same size is invisible to an
# offset reader, so each reader also starts over every FULL_REREAD_S. A file is open only
# for the length of one read - Windows cannot replace a file someone holds open.

FULL_REREAD_S = 3600.0


def _scripts_module(name: str):
    import importlib
    import sys as _sys
    sdir = str(ROOT / "scripts")
    if sdir not in _sys.path:
        _sys.path.insert(0, sdir)
    return importlib.import_module(name)


def _slim(r: dict, keys) -> dict:
    return {k: r[k] for k in keys if k in r}


class _Incremental:
    """A Follower plus the compact state built from it. Subclasses: _reset() and _feed()."""

    def _begin(self) -> None:
        """Called before each read (look up what _feed needs once, not per row)."""

    def __init__(self, path: Path, clock=time.monotonic):
        from lib.jsonl_io import Follower
        self.path = Path(path)
        self._follower = Follower(self.path)
        self._clock = clock
        self._full_at = None
        self._lock = threading.Lock()
        self.version = 0                 # moves whenever the kept state changed
        self._reset()

    def refresh(self) -> None:
        """Take in what was appended since the last call. A file that exists but cannot
        be opened (locked, a directory) RAISES, as the whole-file read did - unknown must
        not read as empty. A missing file is no rows."""
        try:
            open(self.path, "rb").close()
        except FileNotFoundError:
            pass
        now = self._clock()
        if self._full_at is None or now - self._full_at >= FULL_REREAD_S:
            self._follower.rewind()
        self._begin()
        restarted, lines = self._follower.poll()
        if restarted:
            self._full_at = now
            self._reset()
            self.version += 1
        n = 0
        try:
            for line in lines:           # streamed: the file is held only while this runs
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._feed(row)
                n += 1
        except BaseException:
            self._follower.rewind()      # half-taken state: start over next time
            raise
        finally:
            close = getattr(lines, "close", None)
            if close:
                close()
        if n:
            self.version += 1


class _CollectorRows(_Incremental):
    """The collector log, cut down to what stage0_collector.build_report and
    shadow_book.build can ever select: every settle row, the first obs per (ticker, time
    band), and the first qualifying obs per (ticker, shadow rule) - with its book, which
    shadow_book.build reads to count fills. Kept in file order."""

    _OBS_KEYS = ("t", "ticker", "mins_left", "yes_ask", "no_ask", "ts")

    def _begin(self) -> None:
        self._s0 = _scripts_module("stage0_collector")
        self._sb = _scripts_module("shadow_book")

    def _reset(self) -> None:
        self.kept: list = []
        self._first: set = set()         # (ticker, band) taken  - stage0 join
        self._picked: set = set()        # (ticker, rule) taken  - shadow book

    def _stage0_new(self, r: dict, s0) -> bool:
        # stage0_collector.build_report: the first obs per (ticker, band)
        if r.get("mins_left") is None:
            return False
        band = next((b[2] for b in s0.TIME_BANDS if b[0] <= r["mins_left"] < b[1]), None)
        if band is None:
            return False
        key = (r["ticker"], band)
        if key in self._first:
            return False
        self._first.add(key)
        return True

    def _shadow_new(self, r: dict, sb) -> bool:
        # shadow_book.build: the first qualifying obs per (ticker, rule) - the same tests
        band = sb._band_of(r.get("mins_left"))
        if band is None:
            return False
        ya, na = r.get("yes_ask"), r.get("no_ask")
        if ya is None or na is None:
            return False
        try:
            ya, na = float(ya), float(na)
        except (TypeError, ValueError):
            return False
        fav_ask = ya if ya >= na else na
        lng_ask = na if ya >= na else ya
        new = False
        for rule in sb.RULES:
            if rule["band"] != band:
                continue
            ask = fav_ask if rule["side"] == "favorite" else lng_ask
            if not (rule["lo"] <= ask < rule["hi"]):
                continue
            key = (r.get("ticker"), rule["name"])
            if key not in self._picked:
                self._picked.add(key)
                new = True
        return new

    def _feed(self, r) -> None:
        if not isinstance(r, dict):
            self.kept.append(r)          # the reports raise on it, as on the whole file
            return
        t = r.get("t")
        if t == "settle":
            self.kept.append(_slim(r, ("t", "ticker", "result")))
            return
        if t != "obs":
            return
        s0, sb = self._s0, self._sb
        odd = False
        try:
            for_stage0 = self._stage0_new(r, s0)
        except Exception:  # noqa: BLE001 - build_report raises on this row too
            odd, for_stage0 = True, False
        try:
            for_shadow = self._shadow_new(r, sb)
        except Exception:  # noqa: BLE001 - shadow_book.build raises on this row too
            odd, for_shadow = True, False
        if odd:
            self.kept.append(r)
        elif for_shadow:
            self.kept.append(_slim(r, self._OBS_KEYS + ("book",)))
        elif for_stage0:
            self.kept.append(_slim(r, self._OBS_KEYS))

    def rows(self) -> tuple[list, int]:
        with self._lock:
            self.refresh()
            return list(self.kept), self.version


class _LedgerRows(_Incremental):
    """The crypto paper ledger, cut down to what paper_trader.build_report can ever use:
    every close row (its P&L fields), the open rows of every position not yet closed (a
    close anywhere removes its key, in open_positions), and the first open row with a
    time stamp ('since'). Plus the count of open rows, for Trading status."""

    _CLOSE_KEYS = ("t", "ticker", "rule", "won", "pnl")

    def _reset(self) -> None:
        self.opens: list = []            # open rows that can still matter, file order
        self.closes: list = []           # slim close rows (and rows of an odd shape)
        self.n_open_rows = 0             # every dict row with t == "open"
        self._closed: set = set()
        self._since = None               # the first open row with a time stamp
        self._prune_at = 0

    @staticmethod
    def _key(r: dict):
        try:
            key = (r["ticker"], r["rule"])
            hash(key)
            return key
        except Exception:  # noqa: BLE001 - open_positions raises on it: keep the row
            return None

    def _feed(self, r) -> None:
        if not isinstance(r, dict):
            self.closes.append(r)        # build_report raises on it, as on the whole file
            return
        t = r.get("t")
        if t == "open":
            self.n_open_rows += 1
            if self._since is None and r.get("ts"):
                self._since = r
            self.opens.append(r)
        elif t == "close":
            self.closes.append(_slim(r, self._CLOSE_KEYS))
            key = self._key(r)
            if key is not None:
                self._closed.add(key)

    def _prune(self) -> None:
        if len(self.opens) < 2 * self._prune_at + 64:
            return
        keep = []
        for r in self.opens:
            key = self._key(r)
            if key is None or key not in self._closed or r is self._since:
                keep.append(r)
        self.opens = keep
        self._prune_at = len(keep)

    def rows(self) -> tuple[list, int, int]:
        """(rows for paper_trader.build_report, open-row count, version)."""
        with self._lock:
            self.refresh()
            self._prune()
            return self.opens + self.closes, self.n_open_rows, self.version


_READERS: dict = {}
_READERS_LOCK = threading.Lock()


def _reader(kind, path) -> _Incremental:
    """One reader per (kind, file) for the life of the process."""
    key = (kind.__name__, str(Path(path).resolve()))
    with _READERS_LOCK:
        rd = _READERS.get(key)
        if rd is None:
            rd = _READERS[key] = kind(Path(path))
        return rd


_PANELS: dict = {}           # panel -> (version, payload): no new rows, no new report


def _cached(name: str, version, build):
    hit = _PANELS.get(name)
    if hit is not None and hit[0] == version:
        return hit[1]
    payload = build()
    _PANELS[name] = (version, payload)
    return payload


def _stage0_payload() -> dict:
    """Stage-0 mispricing-experiment summary (the restart's $0 test). Reuses the
    collector's own join logic so dashboard and CLI report always agree. Defensive:
    any error -> {'error': ...} so the page never blanks. Undecodable bytes cost their
    own line only (replaced, then it fails json.loads like a torn line)."""
    try:
        s0 = _scripts_module("stage0_collector")
        rows, version = _reader(_CollectorRows, s0.LOG).rows()

        def build():
            rep = s0.build_report(rows)
            cells = []
            for band in [b[2] for b in s0.TIME_BANDS]:
                for lo, hi in s0.BUCKETS:
                    cell = rep["table"].get((band, f"{lo:02d}-{hi:02d}c"))
                    if not cell or not cell["n"]:
                        continue
                    n = cell["n"]
                    cells.append({"band": band, "bucket": f"{lo}-{hi}c", "n": n,
                                  "avg_cost": cell["cost"] / n,
                                  "realized": cell["wins"] / n,
                                  "gap": cell["wins"] / n - cell["cost"] / n,
                                  "fee": cell["fee"] / n})
            return {"joined": rep["joined"], "n_settles": rep["n_settles"],
                    "verdict_ready": rep["joined"] >= 1500, "cells": cells}
        return _cached("stage0", (str(s0.LOG), version), build)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


def _shadow_payload() -> dict:
    """Shadow-book replay: what the frozen pre-registered rules WOULD have earned on
    already-collected data, after real Kalshi fees. No orders, no paper ledger."""
    try:
        sb = _scripts_module("shadow_book")
        rows, version = _reader(_CollectorRows, sb.LOG).rows()

        def build():
            rep = sb.build(rows)
            rules = []
            for name, r in rep["rules"].items():
                rules.append({"name": name, "thesis": r["thesis"], "band": r["band"],
                              "side": r["side"], "price_range": r["price_range"],
                              "n": r["n"], "win_rate": r["win_rate"], "net": r["net"],
                              "fees": r["fees"], "net_per_trade": r["net_per_trade"],
                              "wr_ci95": r["wr_ci95"], "meaningful": r["meaningful"],
                              "depth_known": r["depth_known"], "fillable": r["fillable"]})
            return {"rules": rules, "n_settled_markets": rep["n_settled_markets"],
                    "min_n": sb.MIN_N_MEANINGFUL}
        return _cached("shadow", (str(sb.LOG), version), build)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


def _paper_crypto_payload() -> dict:
    """Forward-only paper book for the crypto-15 restart (scripts/paper_trader.py)."""
    try:
        pt = _scripts_module("paper_trader")
        rows, _, version = _reader(_LedgerRows, pt.LEDGER).rows()

        def build():
            rep = pt.build_report(rows)
            rep["by_rule"] = [{"rule": k, **v} for k, v in rep.get("by_rule", {}).items()]
            rep["windows"] = rep.get("windows", 0)
            rep["open_positions"] = rep.get("open_positions", [])[:10]
            return rep
        return _cached("paper_crypto", (str(pt.LEDGER), version), build)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


def _trading_status_payload() -> dict:
    """Unambiguous answer to 'are we trading?' — read from the actual ledgers, not from
    intent. live=any real order path active; paper=any paper ledger with rows.

    A ledger that cannot be read RAISES (the panel then shows that error, via the guard in
    _build_all). It used to be swallowed and counted as zero rows, so a locked ledger read
    'PAPER OFF ... PAPER ARMED - waiting for a frozen rule to fire' while the Paper book
    panel beside it showed the read error: unknown reported as zero."""
    pt = _scripts_module("paper_trader")
    _, paper_rows, _ = _reader(_LedgerRows, pt.LEDGER).rows()
    return {
        "live": False,
        "paper": paper_rows > 0,
        "paper_rows": paper_rows,
        "mode": ("PAPER TRADING (forward-only)" if paper_rows
                 else "PAPER ARMED - waiting for a frozen rule to fire"),
        "why": ("No real orders, ever, until an OUT-OF-SAMPLE rule earns it. Paper trades "
                "are stamped when the signal fires on an unsettled market, so this ledger "
                "is the honest test the shadow book's in-sample replay cannot be."),
    }


# ── /api/all snapshot: serve the last one at once, rebuild it in the background ─
#
# Every panel used to be recomputed on every request - including a full read of the
# collector log (190k+ rows) and the paper ledger (70k+) - which grew past the
# healthcheck's 8 s budget and made every page refresh wait as long. Stale-while-
# revalidate: a request gets the last snapshot immediately; one older than ALL_TTL_S
# triggers ONE background rebuild. Only the first request after a start waits.
#
# The body also says how the rebuilding itself is going, so a snapshot that has stopped
# moving cannot hide behind HTTP 200:
#   age_s               how old the served snapshot is
#   rebuild_started     ISO time the rebuild now in flight started, or null (none running)
#   last_rebuild_error  why the latest rebuild could not start or finish, or null
# (age_s alone cannot tell a watchdog much: a lone request after an idle stretch always
# gets an old snapshot - and starts the rebuild that replaces it.)

ALL_TTL_S = 30.0
_ALL: dict = {"payload": None, "t": 0.0, "busy": False, "thread": None, "started": None,
              "error": None}
_ALL_LOCK = threading.Lock()


def _build_all() -> dict:
    # Each section is independently guarded: one broken payload (missing sibling
    # repo, network egress, bad data file) must degrade to an error string in ITS
    # panel, never 500 the whole page (which froze every panel at "loading...").
    def safe(fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)[:200]}
    return {
        "stage0": safe(_stage0_payload),
        "shadow": safe(_shadow_payload),
        "trading": safe(_trading_status_payload),
        "paper_crypto": safe(_paper_crypto_payload),
        # last, after the file panels: a cache read (the balance is fetched on its own
        # thread), so the fetch started at boot is in by the time the first snapshot ends
        "account": safe(_account_payload),
        "ts": datetime.now(timezone.utc).isoformat(),
    }


def _refresh_all() -> None:
    error = None
    try:
        payload = _build_all()
        with _ALL_LOCK:
            _ALL.update(payload=payload, t=time.monotonic())
    except Exception as e:  # noqa: BLE001 - said in the body, not lost on a thread
        error = f"the snapshot rebuild raised {type(e).__name__}: {str(e)[:200]}"
    finally:
        with _ALL_LOCK:
            _ALL.update(busy=False, error=error)


def _rebuilding() -> bool:
    """Is a rebuild in flight? (Call with _ALL_LOCK held.) The busy flag counts only
    while its THREAD is alive. The flag alone once froze the page for good: it was set,
    the thread could not start, and nothing was left to clear it. A timer instead ('a
    flag older than N minutes is dead') would start a second rebuild on top of a slow
    live one and double its memory."""
    t = _ALL.get("thread")
    return bool(_ALL.get("busy")) and t is not None and t.is_alive()


def _start_rebuild() -> None:
    """Start the one background rebuild. Call with _ALL_LOCK held and none in flight."""
    t = threading.Thread(target=_refresh_all, name="api-all-refresh", daemon=True)
    _ALL.update(busy=True, thread=t, started=datetime.now(timezone.utc).isoformat())
    try:
        t.start()
    except Exception as e:  # noqa: BLE001 - "can't start new thread": memory is short
        # Nothing is running, so nothing would ever clear the flag: clear it here, say
        # why in the body, and let the next request try again.
        _ALL.update(busy=False, thread=None, started=None,
                    error=f"the snapshot rebuild could not start - "
                          f"{type(e).__name__}: {str(e)[:200]}")


def _all_payload(wait_s: float = 6.0) -> dict:
    """The /api/all body: the last snapshot, rebuilt in the background once it is older
    than ALL_TTL_S (one rebuild at a time). The very first request waits up to wait_s
    for the first build; if that is still running, it gets a one-panel 'warming' body."""
    with _ALL_LOCK:
        fresh = _ALL["payload"] is not None and time.monotonic() - _ALL["t"] < ALL_TTL_S
        if not fresh and not _rebuilding():
            _start_rebuild()
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:             # only the first build is waited for
        with _ALL_LOCK:
            if _ALL["payload"] is not None or not _rebuilding():
                break
        time.sleep(0.05)
    with _ALL_LOCK:
        payload, t = _ALL["payload"], _ALL["t"]
        state = {"rebuild_started": _ALL.get("started") if _rebuilding() else None,
                 "last_rebuild_error": _ALL.get("error")}
    if payload is None:
        why = (f"no snapshot yet - {state['last_rebuild_error']}" if state["last_rebuild_error"]
               else "first snapshot still building - refresh in a few seconds")
        return {"warming": {"error": why}, "ts": datetime.now(timezone.utc).isoformat(),
                **state}
    return dict(payload, age_s=round(time.monotonic() - t, 1), **state)


def make_app():
    from flask import Flask, jsonify, render_template_string

    app = Flask(__name__)

    @app.route("/")
    def index():
        return render_template_string(_TEMPLATE)

    @app.route("/api/all")
    def api_all():
        """One-shot fetch — used by the page on every refresh. Served from the
        background-rebuilt snapshot (see _all_payload), never computed inline."""
        return jsonify(_all_payload())

    return app


def run_dashboard(port: int = 5153):
    """Boot the Flask app. Port defaults to 5153 — the 51xx block keeps polybot
    clear of the openclaw wheel-trader dashboards (5000/5050/5051/8080).
    Host via POLYBOT_DASH_HOST (default 127.0.0.1)."""
    import socket
    # Pre-flight: confirm the port is free so we fail loudly, not silently.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((os.environ.get("POLYBOT_DASH_HOST", "127.0.0.1"), port))
    except OSError as e:
        s.close()
        raise RuntimeError(
            f"Port {port} is already in use ({e}). "
            f"Try --port=5155 or check what holds it (netstat -ano | findstr :{port})."
        )
    s.close()

    app = make_app()
    account_snapshot()              # start the first balance fetch (never waited for)
    _all_payload(wait_s=0)          # start the first snapshot while the server boots
    print(f"Kalshi dashboard → http://localhost:{port}")
    app.run(host=os.environ.get("POLYBOT_DASH_HOST", "127.0.0.1"), port=port, debug=False, use_reloader=False)


# ── HTML template (inline) ───────────────────────────────────────────

_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Kalshi 15-min Trader Dashboard</title>
<style>
:root {
  --bg: #0e1116;
  --panel: #161b22;
  --border: #30363d;
  --text: #c9d1d9;
  --muted: #8b949e;
  --green: #3fb950;
  --red: #f85149;
  --yellow: #d29922;
  --blue: #58a6ff;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background: var(--bg); color: var(--text); padding: 16px;
}
h1 { margin: 0 0 6px 0; font-size: 20px; }
.sub { color: var(--muted); font-size: 12px; margin-bottom: 16px; }
.grid {
  display: grid; gap: 12px;
  grid-template-columns: repeat(auto-fit, minmax(min(380px, 100%), 1fr));
}
.panel {
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 6px; padding: 12px; overflow-x: auto; min-width: 0;
}
.panel h2 { margin: 0 0 8px 0; font-size: 14px; color: var(--blue); }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td {
  text-align: left; padding: 4px 6px; border-bottom: 1px solid var(--border);
  white-space: nowrap;
}
th { color: var(--muted); font-weight: 500; font-size: 11px; }
tr:last-child td { border-bottom: none; }
.green { color: var(--green); }
.red { color: var(--red); }
.yellow { color: var(--yellow); }
.muted { color: var(--muted); }
.pass { background: rgba(63, 185, 80, 0.15); }
.bigstat {
  display: inline-block; margin-right: 18px;
  font-size: 13px;
}
.bigstat .v { display: block; font-size: 18px; color: var(--text); }
.bigstat .k { color: var(--muted); font-size: 11px; }
.right { text-align: right; }
.tiny { font-size: 10px; color: var(--muted); }
.bar { display: inline-block; height: 6px; background: var(--border); border-radius: 3px; width: 60px; vertical-align: middle; position: relative; }
.bar .fill { position: absolute; top: 0; left: 0; height: 100%; border-radius: 3px; background: var(--blue); }
.nav { display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }
.nav a { font-size: 12px; padding: 4px 10px; border: 1px solid var(--border); border-radius: 6px; color: var(--muted); text-decoration: none; }
.nav a:hover { color: var(--text); border-color: var(--blue); }
.nav a.active { color: var(--blue); border-color: var(--blue); background: rgba(88,166,255,0.12); }
.sub.stale { color: var(--yellow); font-weight: 600; }
.wrap, #ts { overflow-wrap: anywhere; }
.note { font-size: 12px; margin-top: 4px; }
.warming .grid, .warming > .panel { opacity: 0.45; }
</style>
</head>
<body>
  <h1>Kalshi 15-min Trader</h1>
  <div class="nav">
    <a href="http://localhost:5153/" class="active">₿ Crypto 15-min</a>
    <a href="http://localhost:5155/">Command center</a>
  </div>
  <div class="sub" id="ts">loading…</div>

  <div class="grid">
    <div class="panel" id="account-panel">
      <h2>Account</h2>
      <div id="account">…</div>
    </div>
  </div>

  <div class="grid" style="margin-top: 12px;">
    <div class="panel">
      <h2>Trading status</h2>
      <div id="trading">…</div>
    </div>

    <div class="panel">
      <h2>Paper book — forward-only, out-of-sample (no real orders)</h2>
      <div id="paper-crypto-status" class="sub">loading…</div>
      <table><thead><tr>
        <th>rule</th><th class="right">trades</th><th class="right">windows</th>
        <th class="right">WR</th><th class="right">net $</th><th class="right">$/trade</th>
      </tr></thead><tbody id="paper-crypto-tbody"></tbody></table>
      <div id="paper-crypto-open" class="sub"></div>
    </div>

    <div class="panel">
      <h2>Shadow book — what the frozen hypotheses WOULD have earned (no orders placed)</h2>
      <div id="shadow-status" class="sub">loading…</div>
      <table><thead><tr>
        <th>rule</th><th>band</th><th>side / price</th><th class="right">n</th>
        <th class="right">WR</th><th class="right">net $</th><th class="right">$/trade</th>
        <th class="right">fills</th><th>status</th>
      </tr></thead><tbody id="shadow-tbody"></tbody></table>
      <div class="sub">Pre-registered rules replayed on collected data, after real Kalshi
        fees. IN-SAMPLE until n&ge;100 and holding on data collected after naming — a
        hypothesis with a dollar sign, not a track record.</div>
    </div>

    <div class="panel">
      <h2>Stage-0 — mispricing experiment (measure first, bet never until proven)</h2>
      <div id="stage0-status" class="sub">loading…</div>
      <table><thead><tr>
        <th>band</th><th>bucket</th><th class="right">n</th><th class="right">avg cost</th>
        <th class="right">realized</th><th class="right">gap</th><th class="right">fee</th><th>read</th>
      </tr></thead><tbody id="stage0-tbody"></tbody></table>
    </div>

  </div>

<script>
function fmt(v, d=2) {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'number') return v.toFixed(d);
  return String(v);
}
function pnlClass(v) { return v > 0 ? 'green' : v < 0 ? 'red' : 'muted'; }

const STALE_S = 180;   // a snapshot older than this is called STALE, in words
let LOADED = false;    // has this page drawn a snapshot yet?
function fmtAge(s) {
  if (typeof s !== 'number' || isNaN(s)) return 'age unknown';
  return s < 90 ? Math.round(s) + ' s old' : Math.round(s / 60) + ' min old';
}
function clock(iso) {
  const d = new Date(iso);
  return isNaN(d) ? 'an unknown time' : d.toLocaleTimeString();
}
// How current is this page? One line, in words - never by colour alone. The snapshot is
// rebuilt in the background, so its age is printed, and one that has stopped moving says so.
function showFreshness(data) {
  const el = document.getElementById('ts');
  const age = typeof data.age_s === 'number' ? data.age_s : (Date.now() - Date.parse(data.ts)) / 1000;
  const stale = age > STALE_S;
  let text = (stale ? '\u26A0 STALE - ' : '') + 'data as of ' + clock(data.ts) + ' (' + fmtAge(age) + ')';
  if (data.last_rebuild_error) text += ' \u00B7 \u26A0 the last rebuild failed: ' + data.last_rebuild_error;
  else if (data.rebuild_started) text += ' \u00B7 rebuilding since ' + clock(data.rebuild_started);
  el.textContent = text;
  el.classList.toggle('stale', stale || !!data.last_rebuild_error);
}

// The balance is fetched in the background every few minutes, so it is shown with the
// time it was fetched; when a fetch fails the last balance stays, and the reason is said.
function renderAccount(acc) {
  const box = document.getElementById('account');
  const line = (cls, text) => {
    const d = document.createElement('div'); d.className = cls; d.textContent = text; return d;
  };
  box.replaceChildren();
  const bal = acc.balance_dollars;
  if (typeof bal === 'number') {
    const stat = line('bigstat', ''), v = document.createElement('span'), k = document.createElement('span');
    v.className = 'v'; v.textContent = '$' + bal.toFixed(2);
    k.className = 'k';
    k.textContent = 'balance' + (acc.fetched_at
      ? ' \u00B7 as of ' + clock(acc.fetched_at) + ' (' + fmtAge((Date.now() - Date.parse(acc.fetched_at)) / 1000) + ')' : '');
    stat.append(v, k);
    box.appendChild(stat);
    if (acc.error) box.appendChild(line('yellow wrap note',
      '\u26A0 the last fetch failed, so this is the last balance that came back: ' + acc.error));
  } else if (acc.pending) {
    box.appendChild(line('muted', 'fetching the balance\u2026'));
  } else {
    box.appendChild(line('red wrap', acc.error || 'no balance'));
  }
}

async function refresh() {
  try {
    const r = await fetch('/api/all');
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const data = await r.json();
    if (data.warming) {
      // The server has no snapshot yet. Say so and leave every panel alone: drawn from
      // this body they would read "PAPER OFF" and zeros for what is simply not loaded.
      const el = document.getElementById('ts');
      el.textContent = 'WARMING UP - ' + (data.last_rebuild_error
          ? 'no snapshot yet: ' + data.last_rebuild_error
          : 'the first snapshot is still building'
            + (data.rebuild_started ? ' (since ' + clock(data.rebuild_started) + ')' : ''))
        + ' \u00B7 the panels below ' + (LOADED ? 'still show what was loaded before' : 'are not loaded yet')
        + ' \u00B7 asking again every few seconds';
      el.classList.add('stale');
      document.body.classList.add('warming');
      setTimeout(refresh, 1000);      // the request itself waits for the build, up to 6 s
      return;
    }
    document.body.classList.remove('warming');
    LOADED = true;
    showFreshness(data);

    // Account
    renderAccount(data.account || {});

    // Trading status — the unambiguous answer to "are we trading?"
    const tr = data.trading || {};
    const trEl = document.getElementById('trading');
    if (tr.error) {          // the ledger could not be read: unknown, which is not "PAPER OFF"
      const d = document.createElement('div');
      d.className = 'red wrap';
      d.textContent = '\u26A0 UNKNOWN - the paper ledger could not be read: ' + tr.error;
      trEl.replaceChildren(d);
    } else trEl.innerHTML =
        '<div class="bigstat"><span class="v ' + (tr.live ? 'red' : 'muted') + '">' +
          (tr.live ? 'LIVE ON' : 'LIVE OFF') + '</span><span class="k">real money</span></div>' +
        '<div class="bigstat"><span class="v ' + (tr.paper ? 'green' : 'muted') + '">' +
          (tr.paper ? tr.paper_rows + ' rows' : 'PAPER OFF') + '</span><span class="k">paper trades</span></div>' +
        '<div class="bigstat"><span class="v yellow">' + (tr.mode||'') + '</span><span class="k">mode</span></div>' +
        '<div class="sub">' + (tr.why||'') + '</div>';

    // Paper book (forward-only)
    const pc = data.paper_crypto || {};
    const pcs = document.getElementById('paper-crypto-status');
    const pcb = document.getElementById('paper-crypto-tbody');
    if (pc.error) {
      pcs.textContent = 'paper error: ' + pc.error;
      pcb.innerHTML = '';
    } else {
      const wr = pc.win_rate == null ? '—' : (pc.win_rate*100).toFixed(1) + '%';
      pcs.innerHTML = 'closed <b>' + (pc.n_closed||0) + '</b> trades across <b>' +
        (pc.windows||0) + '</b> independent 15-min windows (windows are the real sample ' +
        'size &mdash; many strikes share one window and resolve together)' +
        ' &middot; open <b>' + (pc.n_open||0) + '</b> &middot; WR ' + wr +
        ' &middot; net <span class="' + pnlClass(pc.net) + '">$' + fmt(pc.net) + '</span>' +
        ' &middot; equity $' + fmt(pc.equity) +
        (pc.since ? ' &middot; since ' + String(pc.since).slice(0,16) : '');
      const br = pc.by_rule || [];
      pcb.innerHTML = br.length === 0
        ? '<tr><td colspan="6" class="muted">no closed paper trades yet — a frozen rule must fire on a live market.</td></tr>'
        : br.map(r => '<tr><td>' + r.rule + '</td>' +
            '<td class="right">' + r.n + '</td>' +
            '<td class="right"><b>' + (r.windows||0) + '</b></td>' +
            '<td class="right">' + (r.n ? (r.wins/r.n*100).toFixed(1)+'%' : '—') + '</td>' +
            '<td class="right ' + pnlClass(r.pnl) + '">$' + fmt(r.pnl) + '</td>' +
            '<td class="right">' + (r.n ? (r.pnl/r.n>=0?'+':'') + (r.pnl/r.n).toFixed(3) : '—') + '</td></tr>').join('');
      const op = pc.open_positions || [];
      document.getElementById('paper-crypto-open').innerHTML = op.length
        ? 'open: ' + op.map(o => o.ticker + ' (' + o.side + ' @' + Number(o.price).toFixed(2) + ')').join(', ')
        : '';
    }

    // Shadow book
    const sh = data.shadow || {};
    const shStatus = document.getElementById('shadow-status');
    const shBody = document.getElementById('shadow-tbody');
    if (sh.error) {
      shStatus.textContent = 'shadow error: ' + sh.error;
      shBody.innerHTML = '';
    } else {
      shStatus.innerHTML = 'settled markets in log: <b>' + (sh.n_settled_markets||0) +
        '</b> &middot; a rule needs n&ge;' + (sh.min_n||100) + ' before its P&L means anything';
      const rl = sh.rules || [];
      shBody.innerHTML = rl.length === 0
        ? '<tr><td colspan="9" class="muted">no shadow trades yet.</td></tr>'
        : rl.map(r => {
            const wr = r.win_rate == null ? '—' : (r.win_rate*100).toFixed(1) + '%';
            const ci = r.wr_ci95 == null ? '' : ' <span class="muted tiny">±' + (r.wr_ci95*100).toFixed(1) + '</span>';
            const npt = r.net_per_trade == null ? '—' : (r.net_per_trade>=0?'+':'') + r.net_per_trade.toFixed(3);
            const fills = r.depth_known ? (r.fillable + '/' + r.depth_known) : 'n/a';
            const status = r.n === 0 ? 'no trades yet'
              : !r.meaningful ? 'THIN (need ' + (sh.min_n||100) + ')'
              : r.net > 0 ? 'positive — VERIFY' : 'negative';
            const sc = status.indexOf('positive') === 0 ? 'green' : 'muted';
            return '<tr><td>' + r.name + '</td><td>' + r.band + '</td>' +
              '<td class="muted">' + r.side + ' ' + r.price_range + '</td>' +
              '<td class="right">' + r.n + '</td>' +
              '<td class="right">' + wr + ci + '</td>' +
              '<td class="right ' + pnlClass(r.net) + '">$' + fmt(r.net) + '</td>' +
              '<td class="right">' + npt + '</td>' +
              '<td class="right">' + fills + '</td>' +
              '<td class="' + sc + '">' + status + '</td></tr>';
          }).join('');
    }

    // Stage-0 mispricing experiment
    const s0 = data.stage0 || {};
    const s0status = document.getElementById('stage0-status');
    const s0body = document.getElementById('stage0-tbody');
    if (s0.error) {
      s0status.textContent = 'stage0 error: ' + s0.error;
      s0body.innerHTML = '';
    } else {
      s0status.innerHTML = 'joined observations: <b>' + (s0.joined||0) + '</b>' +
        ' &middot; settled markets seen: ' + (s0.n_settles||0) +
        (s0.verdict_ready
          ? ' &middot; <span class="green">n&ge;1500 — table is verdict-grade</span>'
          : ' &middot; <span class="yellow">n&lt;1500 — directional only, no verdict (frozen protocol)</span>');
      const cells = s0.cells || [];
      s0body.innerHTML = cells.length === 0
        ? '<tr><td colspan="8" class="muted">no joined observations yet — the collector must see a market before it settles.</td></tr>'
        : cells.map(c => {
            const net = c.gap - c.fee;
            const gc = c.gap > 0 ? 'green' : c.gap < 0 ? 'red' : 'muted';
            const read = c.n < 100 ? 'thin-n' : (net > 0.01 ? 'edge?' : 'no');
            const rc = read === 'edge?' ? 'green' : 'muted';
            return '<tr><td>' + c.band + '</td><td>' + c.bucket + '</td>' +
              '<td class="right">' + c.n + '</td>' +
              '<td class="right">' + c.avg_cost.toFixed(3) + '</td>' +
              '<td class="right">' + c.realized.toFixed(3) + '</td>' +
              '<td class="right ' + gc + '">' + (c.gap>=0?'+':'') + c.gap.toFixed(3) + '</td>' +
              '<td class="right">' + c.fee.toFixed(2) + '</td>' +
              '<td class="' + rc + '">' + read + '</td></tr>';
          }).join('');
    }

  } catch (e) {
    const el = document.getElementById('ts');
    el.textContent = '\u26A0 refresh failed (' + e.message + ') - '
      + (LOADED ? 'the panels show the last data loaded' : 'nothing is loaded yet');
    el.classList.add('stale');
  }
}
refresh();
setInterval(refresh, 20000);
</script>
</body>
</html>"""
