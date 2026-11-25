#!/usr/bin/env python3
"""paper_trader — disciplined FORWARD-ONLY paper trading of the frozen hypotheses.

Why this is not the old composite's mistake: the rules are the ones already frozen in
scripts/shadow_book.py (single source of truth, pre-registered in
docs/CRYPTO15_RESTART.md), and nothing here is fitted to observed data. The point is the
one thing a backtest structurally cannot produce: an OUT-OF-SAMPLE record. Every trade is
stamped at the moment its signal fired, on a market that had not settled yet — so the
ledger this builds is the honest test the shadow book's in-sample replay can never be.

Realism, taken from what the weather sleeve cost us:
  * enter at the ASK actually quoted (taker), never mid
  * pay the real ceil-to-cent Kalshi fee on entry
  * REFUSE the trade when captured order-book depth is smaller than our size -
    an unfillable price is not a price (logged as skip reason "no_depth")
  * one position per (market, rule); a hard cap on concurrent positions
  * settle only from Kalshi's own settlement result

NO REAL ORDERS ARE PLACED. This writes a local JSONL ledger and nothing else. The live
order path stays closed until an out-of-sample rule earns it.

  py scripts/paper_trader.py cycle      # one pass (open + settle)
  py scripts/paper_trader.py run        # loop every 60s
  py scripts/paper_trader.py report
  py scripts/paper_trader.py lookup TICKER   # what the stranded-settle lookup sees
  py scripts/paper_trader.py selftest

`run` and `cycle` are single-instance: while one is alive a second prints "not starting"
and exits 1, because two traders on one ledger enter every market twice. Each completed
cycle also replaces data/paper_crypto_heartbeat.json - what the cycle did, how many
requests failed, the PC clock against Kalshi's, and positions stranded past their close -
which is what the watchdog reads; the ledger alone cannot tell a stalled trader from a
quiet market.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from lib.fair_value import FV_VERSION  # noqa: E402 - needs ROOT on sys.path
from lib.jsonl_io import append_lines  # noqa: E402
from lib.single_instance import AlreadyRunning, hold  # noqa: E402

LEDGER = Path(os.environ.get("PAPER_CRYPTO_LEDGER")
              or (ROOT / "data" / "paper_crypto15.jsonl"))
# What the last COMPLETED cycle did, for the watchdog and the dashboards (written by the
# run loop and by `cycle`, never by a bare run_cycle). The ledger alone cannot tell them:
# it changes only when a bet opens or settles, so a trader whose every request fails, or
# whose slots are all stuck, looks exactly like a quiet market. Readers look in data/;
# the env override is for an experiment that must not touch the live file.
HEARTBEAT = Path(os.environ.get("PAPER_CRYPTO_HEARTBEAT")
                 or (ROOT / "data" / "paper_crypto_heartbeat.json"))

CONTRACTS = 1              # sizing is not the question under test
MAX_CONCURRENT = 8
# 2026-08-11 CORRELATION CONTROL (strategy v2). Every strike inside one 15-min window
# resolves on the SAME price move, so taking 8 of them is one bet at 8x size, not eight
# bets - measured at 4-8 correlated bets per window in the live ledger. We now take at
# most MAX_PER_WINDOW per (window, rule), choosing the strike the volatility model says
# is most mispriced. This is a RISK change, not an edge change: nothing is fitted to
# observed outcomes, and the number of independent windows - the actual evidence rate -
# is unaffected. Trades carry v=2 so the pre-change record stays separable.
MAX_PER_WINDOW = 1
# 2026-09-25 DEPTH GATE FIX (strategy v4; v3 is taken by Hermes overlay rules).
# The fill gate had been a silent no-op: shadow_book's depth parser could not read
# the live orderbook_fp payload, returned None, and None means "no gate" here - so
# every entry went through unfiltered and the ledger's depth stamps are empty.
# vol_replay's out-of-sample slice table showed the stakes: the late-longshot paper
# edge sat ENTIRELY in entries with no liftable size behind the quote (+21c/window
# phantom vs -3c/window fillable, corrected CIs clear of zero on both). With the
# parser fixed, unfillable quotes are refused again ("no_depth"), so the v4 record
# answers the fill-realism question the v2 record structurally could not. This is a
# REALISM change, not an edge change: no rule, band, or threshold moved.
# 2026-11-25 STRANDED SETTLEMENT (strategy v5; owner decision B, approved 2026-11-25).
# The settle step only saw the newest 200 settled markets per series (about 50 hours),
# so after a longer outage the positions open at the stop were never offered a result:
# never scored, and holding MAX_CONCURRENT slots for good (at 8, the trader opened
# nothing, indefinitely). Now each open position the sweep did not cover, whose window
# closed more than STRANDED_LOOKUP_AFTER_MIN ago, is settled from a direct lookup of
# its own market. That changes the record: those positions close with their true
# results (the close row carries "via": "market_lookup") and the freed slots change
# which later entries are taken - so entries from this code carry v=5.
STRATEGY_VERSION = 5
CYCLE_S = 60
START_BANKROLL = 500.0     # paper only, for a readable equity number
# A 15-minute market has its result within minutes of its close. A position still open
# an hour past it is not waiting, it is STRANDED: the settle step only sees the newest
# 200 settled markets per series (about 50 hours), so after a longer outage the result
# is never offered again, and the position holds one of the MAX_CONCURRENT slots for
# good. The heartbeat counts them so the watchdog can say so. Since v5 they are settled
# by a direct lookup of their market (STRANDED_LOOKUP_AFTER_MIN below), so a position
# counted here is one Kalshi has not given a yes/no result for even when asked directly.
OVERDUE_AFTER_H = 1.0
# A position the settled sweep did not cover, whose window closed more than this long
# ago, is looked up directly (GET /markets/{ticker}, public - the request the sleeve
# trader already makes on the host). In normal running the sweep has settled it within
# a couple of minutes, so this is for what the sweep can no longer reach.
STRANDED_LOOKUP_AFTER_MIN = 10
# A lookup that settles nothing (failed, not yet settled, or a result that is neither
# yes nor no) is retried after 1, 2, 4 ... minutes, at most once an hour per market -
# never every minute for good, which is what a market past Kalshi's historical cutoff
# would otherwise cost.
STRANDED_RETRY_MAX_MIN = 60
# The settled sweep runs only once some position is within this of its window's close
# (the close worked out from its entry row). Entries are stamped after the cycle's
# clock reading, by up to that cycle's own duration, so the lead keeps the sweep from
# starting later than a result could appear. Saves the requests, changes no row.
SWEEP_LEAD_S = 300


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# The Hermes overlay is RETIRED (owner decision E, approved 2026-11-25): its daily job
# is no longer registered and the trader no longer consults hermes for rules. One case
# is kept exactly as it was, because all rules share MAX_CONCURRENT and dropping an
# active rule would change which frozen-rule entries are taken: if the overlay file
# (the one `hermes.py apply` writes) holds active rules when the trader starts, they
# keep trading - re-read every cycle as before, so `hermes.py retire` still takes them
# out - with one loud warning per start and `overlay_rules` in the heartbeat. With no
# file, or no active rule in it at start, the overlay is never read again.
HERMES_OVERLAY = Path(os.environ.get("HERMES_OVERLAY")
                      or (ROOT / "config" / "hermes_rules.json"))
_OVERLAY_KEYS = ("name", "band", "side", "lo", "hi")
_OVERLAY: dict = {"decided": False, "active": False}


def _overlay_rules(path: Path) -> list[dict]:
    """The overlay file's active rules, read as hermes read it: a JSON list, anything
    unreadable is no rules; each rule needs name/band/side/lo/hi."""
    try:
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict) and all(k in r for k in _OVERLAY_KEYS)]


def _overlay_count(rules) -> int | None:
    """How many of this cycle's rules are not frozen ones (Hermes overlay), for the
    heartbeat; None if it cannot be told."""
    try:
        import shadow_book as sb
        frozen = {r["name"] for r in sb.RULES}
        return sum(1 for r in rules if r.get("name") not in frozen)
    except Exception:  # noqa: BLE001
        return None


def _rules():
    """Frozen pre-registered rules, plus - only if the overlay held active rules when
    this process started - those Hermes overlay rules (see HERMES_OVERLAY above). The
    frozen set is never modified (it is the permanent control group); overlay rules
    trade as v3 under their own names so their record stays separable."""
    import shadow_book as sb
    rules = list(sb.RULES)
    try:
        if not _OVERLAY["decided"]:
            found = _overlay_rules(HERMES_OVERLAY)
            _OVERLAY.update(decided=True, active=bool(found))
            if found:
                print(f"[WARN] {len(found)} Hermes overlay rule(s) active in "
                      f"{HERMES_OVERLAY}: "
                      f"{', '.join(str(r['name']) for r in found)} - still traded, sharing "
                      f"the {MAX_CONCURRENT}-position cap. Hermes is retired; retire them "
                      f"with `py scripts/hermes.py retire <name>` (they stop at once).")
        if _OVERLAY["active"]:
            rules += _overlay_rules(HERMES_OVERLAY)
    except Exception:  # noqa: BLE001
        pass          # a broken overlay must never stop the frozen rules from trading
    return rules, sb.BANDS, sb.kalshi_taker_fee


def _load(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def _append(rows: list[dict], path: Path) -> None:
    """A cycle's rows in ONE write, and never onto a torn line: if a crash or power cut
    left the ledger without its final newline, a newline goes first. Without it the next
    row - the re-entry of the very bet whose row was torn - was glued to the fragment and
    both were unreadable, so that bet was recorded a cycle later still, or never."""
    if not rows:
        return
    append_lines(path, [json.dumps(r, separators=(",", ":")) for r in rows])


def _utc_iso(dt: datetime) -> str:
    return (dt.astimezone(timezone.utc) if dt.tzinfo else dt).isoformat()


def _endpoint(url) -> str:
    """'/events' or '/v2/prices/BTC-USD/spot' - enough to say which call failed."""
    path = str(url).split("://", 1)[-1].split("?", 1)[0]
    path = path[path.find("/"):] if "/" in path else path
    return path.replace("/trade-api/v2", "", 1)[:80]


def _request_error(what: str, e: BaseException) -> str:
    return f"{what}: {type(e).__name__}: {str(e)[:160]}"


def _clock_skew(s0, since_mono: float) -> float | None:
    """Kalshi's clock minus the PC clock (seconds) as this cycle's own Kalshi responses
    showed it, or None when it could not be measured (an injected network, no answer, an
    older collector module). For the heartbeat only - nothing is ever corrected by it."""
    try:
        return s0.clock_skew_since(since_mono)
    except Exception:  # noqa: BLE001
        return None


def _overdue(live: dict, now: datetime) -> dict | None:
    """overdue_positions for the heartbeat; None (unknown) if it cannot be worked out.
    A status figure must never be able to fail a cycle whose rows are already written."""
    try:
        return overdue_positions(live, now)
    except Exception:  # noqa: BLE001
        return None


def _write_heartbeat(path: Path, hb: dict) -> bool:
    """Replace the status file atomically (temp file + os.replace), so a reader never
    sees half of it. A failure is printed and swallowed: the ledger is already written
    and a status file must never cost a cycle."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.stem}.tmp{path.suffix}")    # stays git-ignored
        tmp.write_text(json.dumps(hb), encoding="utf-8")
        for attempt in (1, 2, 3):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:      # Windows: a reader has it open at this instant
                if attempt == 3:
                    raise
                time.sleep(0.05)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] heartbeat not written: {type(e).__name__}: {str(e)[:80]}")
    return False


def open_positions(rows: list[dict]) -> dict:
    """(ticker, rule) -> open entry row, minus anything already closed."""
    opened = {(r["ticker"], r["rule"]): r for r in rows if r.get("t") == "open"}
    for r in rows:
        if r.get("t") == "close":
            opened.pop((r["ticker"], r["rule"]), None)
    return opened


# ── the ledger, read once per process ───────────────────────────────────────

class _LedgerView:
    """What a cycle needs from the ledger: the open positions, the (ticker, rule) keys
    ever closed, and the positions already taken per (window, rule). The same answers
    open_positions() and the old per-cycle scans gave over the whole file."""
    __slots__ = ("live", "closed", "per_window")

    def __init__(self, live: dict, closed: set, per_window: dict):
        self.live, self.closed, self.per_window = live, closed, per_window

    def fold(self, d) -> None:
        """One ledger row, in file order. A key closed at ANY point is never open again
        (open_positions pops every closed key, whatever the order of the rows)."""
        if not isinstance(d, dict) or "ticker" not in d or "rule" not in d:
            return
        t = d.get("t")
        if t not in ("open", "close"):
            return
        key = (d["ticker"], d["rule"])
        if key not in self.live and key not in self.closed:
            w = (_window_of(key[0]), key[1])
            self.per_window[w] = self.per_window.get(w, 0) + 1
        if t == "open":
            if key not in self.closed:
                self.live[key] = d          # a later open of the same key wins, in place
        else:
            self.closed.add(key)
            self.live.pop(key, None)

    def copy(self) -> "_LedgerView":
        return _LedgerView(dict(self.live), set(self.closed), dict(self.per_window))


class _LedgerState:
    """The ledger read ONCE per process and then only what was appended since.

    Each cycle used to parse the whole file twice and walk it three more times - 1.2 s
    and 0.3 GB a minute at 73,600 rows, growing with every bet, all of it between the
    clock reading and the first quote request. This keeps exactly what those scans
    produced and folds in only the new rows.

    This state is what stops a market being entered twice, so it is rebuilt from the
    top whenever the file is not simply longer than last time: shrunk, replaced, or
    rewritten in place (the bytes just before where we stopped reading are checked
    every cycle - a hand repair moves them). Only complete lines are folded; a last
    line without its newline (a torn write) is still read, as the old full parse read
    it, but only into this cycle's copy, never into the kept state."""

    MARK = 256

    def __init__(self, path: Path):
        from lib.jsonl_io import Follower
        self.path = Path(path)
        self._f = Follower(self.path)
        self._mark = b""
        self.view = _LedgerView({}, set(), {})

    def _read_at(self, start: int, n: int) -> bytes | None:
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                return f.read(n)
        except OSError:
            return None

    def refresh(self) -> _LedgerView:
        off = self._f.offset
        if off and self._mark and self._read_at(off - len(self._mark),
                                                len(self._mark)) != self._mark:
            self._f.rewind()                   # rewritten in place: start again
        restarted, lines = self._f.poll()
        if restarted:
            self.view = _LedgerView({}, set(), {})
        for line in lines:
            try:
                self.view.fold(json.loads(line))
            except json.JSONDecodeError:
                pass
        off = self._f.offset
        self._mark = (self._read_at(max(0, off - self.MARK), min(off, self.MARK)) or b""
                      if off else b"")
        # a torn last line: the old full parse read it if it happened to be whole JSON
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = off
        if size > off:
            tail = self._read_at(off, min(size - off, 1 << 20)) or b""
            try:
                d = json.loads(tail.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                d = None
            if isinstance(d, dict):
                view = self.view.copy()
                view.fold(d)
                return view
        return self.view


_LEDGERS: dict[str, _LedgerState] = {}


def _ledger(path: Path) -> _LedgerView:
    """This process's view of the ledger at `path`, brought up to date."""
    key = os.path.abspath(str(path))
    st = _LEDGERS.get(key)
    if st is None:
        st = _LEDGERS[key] = _LedgerState(Path(path))
    return st.refresh()


def evaluate_market(m: dict, mins_left: float, rules, bands, fee_fn,
                    depth_fn=None, edge_fn=None, held=None) -> list[dict]:
    """Which frozen rules fire on this market right now? Returns candidate entries.
    Pure: caller supplies market dict, remaining minutes, and an optional depth lookup.
    held(ticker, rule_name) -> True leaves that rule out for this market: the caller
    already holds (or has closed) it and would drop the entry unread, so its order-book
    lookup - 60% of them in a simulated day - was a signed request for nothing."""
    band = None
    for name, (lo, hi) in bands.items():
        if lo <= mins_left < hi:
            band = name
            break
    if band is None:
        return []
    ya, na = m.get("yes_ask"), m.get("no_ask")
    if ya is None or na is None:
        return []
    try:
        ya, na = float(ya), float(na)
    except (TypeError, ValueError):
        return []
    if not (0 < ya < 1 and 0 < na < 1):
        return []
    fav = ("yes", ya) if ya >= na else ("no", na)
    lng = ("no", na) if ya >= na else ("yes", ya)

    out = []
    for rule in rules:
        if rule["band"] != band:
            continue
        side, ask = fav if rule["side"] == "favorite" else lng
        if not (rule["lo"] <= ask < rule["hi"]):
            continue
        if held is not None and held(m.get("ticker"), rule["name"]):
            continue
        depth = depth_fn(m.get("ticker"), side, ask) if depth_fn else None
        fv_edge = edge_fn(side, ask, m) if edge_fn else None
        entry = {
            "t": "open", "ts": _now_iso(), "ticker": m.get("ticker"),
            "series": m.get("series"), "rule": rule["name"], "band": band,
            "side": side, "price": round(ask, 4), "contracts": CONTRACTS,
            "fee": fee_fn(ask, CONTRACTS), "mins_left": round(mins_left, 2),
            "strike": m.get("strike"), "spot": m.get("spot"), "depth": depth,
            "fv_edge": (round(fv_edge, 4) if fv_edge is not None else None),
            "fv_v": FV_VERSION,          # v2: returns spaced 30-180 s only (owner D)
            "v": rule.get("v", STRATEGY_VERSION),   # Hermes rules stamp their own v
        }
        if depth is not None and depth < CONTRACTS:
            entry["skipped"] = "no_depth"
        out.append(entry)
    return out


_STRANDED_RETRY: dict[str, tuple] = {}   # ticker -> (not before, failures so far)


def lookup_result(ticker: str, get) -> tuple:
    """(result, where) for one market straight from Kalshi: the public market endpoint
    first; if that request fails (Kalshi serves markets settled before its 'historical
    cutoff' only from /historical/markets), the historical one. result is Kalshi's own
    field as given ('' while unsettled), or None when neither request answered. Every
    request goes through `get`, so a failure is counted with the cycle's others; none
    can raise out of here."""
    import stage0_collector as s0
    for where, url in (("live", f"{s0.KALSHI}/markets/{ticker}"),
                       ("historical", f"{s0.KALSHI}/historical/markets/{ticker}")):
        try:
            d = get(url)
        except Exception:  # noqa: BLE001 - counted by the caller's get; try the next
            continue
        try:
            m = d.get("market", d) or {}
            return m.get("result"), where
        except Exception:  # noqa: BLE001 - an answer of an unexpected shape
            return None, where
    return None, None


def _settle_stranded(holding: dict, covered: dict, at: datetime, get) -> tuple:
    """Direct lookups for the positions the sweep could not settle: open, not in its
    results, window closed more than STRANDED_LOOKUP_AFTER_MIN before `at`. At most one
    lookup per market (rules sharing a market share it), each in its own try, and a
    market that settles nothing waits longer each time (_STRANDED_RETRY).
    Returns ({ticker: 'yes'|'no'}, {ticker: other result}) - the second needs an owner
    rule and stays open."""
    found, odd, tried = {}, {}, set()
    for (ticker, _rule), pos in holding.items():
        if ticker in covered or ticker in tried:
            continue
        close = _window_close(pos)
        if close is None or at < close + timedelta(minutes=STRANDED_LOOKUP_AFTER_MIN):
            continue
        wait = _STRANDED_RETRY.get(ticker)
        if wait is not None and at < wait[0]:
            continue
        tried.add(ticker)
        try:
            res, _where = lookup_result(ticker, get)
        except Exception:  # noqa: BLE001 - one market must never fail the cycle
            res = None
        if res in ("yes", "no"):
            found[ticker] = res
            _STRANDED_RETRY.pop(ticker, None)
            continue
        if res:
            odd[ticker] = str(res)[:40]
        fails = (wait[1] if wait else 0) + 1
        delay = min(2 ** (fails - 1), STRANDED_RETRY_MAX_MIN)
        _STRANDED_RETRY[ticker] = (at + timedelta(minutes=delay), fails)
    return found, odd


def _window_close(pos: dict) -> datetime | None:
    """When this position's market closed, from its own entry row: the entry stamp plus
    the minutes that were left at that moment. None if the row carries neither."""
    try:
        ts = datetime.fromisoformat(str(pos["ts"]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts + timedelta(minutes=float(pos["mins_left"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _sweep_due(pos: dict, at: datetime) -> bool:
    """Could this position's market have a settlement result at `at`? Yes from
    SWEEP_LEAD_S before its window's close on; a row whose close cannot be worked out
    always counts (unknown is swept, as every position was before)."""
    close = _window_close(pos)
    return close is None or at >= close - timedelta(seconds=SWEEP_LEAD_S)


def overdue_positions(live: dict, now: datetime) -> dict:
    """Open positions more than OVERDUE_AFTER_H past their window's close, for the
    heartbeat: how many, and the one waiting longest with its hours past close.
    READ-ONLY: it settles nothing and frees no slot. A row whose close time cannot be
    worked out is left out (unknown is not overdue)."""
    n, oldest, oldest_h = 0, None, None
    for (ticker, _rule), pos in live.items():
        close = _window_close(pos)
        if close is None:
            continue
        hours = (now - close).total_seconds() / 3600.0
        if hours > OVERDUE_AFTER_H:
            n += 1
            if oldest_h is None or hours > oldest_h:
                oldest, oldest_h = ticker, hours
    return {"n": n, "oldest": oldest,
            "oldest_h": None if oldest_h is None else round(oldest_h, 2)}


def settle_positions(rows: list[dict], results: dict) -> list[dict]:
    """Close any open position whose market has a settlement result."""
    return _settle_open(open_positions(rows), results)


def _settle_open(live: dict, results: dict) -> list[dict]:
    """settle_positions over an already-built (ticker, rule) -> open row map."""
    closes = []
    for (ticker, rule), pos in live.items():
        res = results.get(ticker)
        if res is None:
            continue
        won = (res == pos["side"])
        c, price, fee = pos["contracts"], pos["price"], pos.get("fee", 0.0)
        pnl = (c * (1.0 - price) if won else -c * price) - fee
        closes.append({"t": "close", "ts": _now_iso(), "ticker": ticker, "rule": rule,
                       "side": pos["side"], "price": price, "result": res,
                       "won": won, "pnl": round(pnl, 4)})
    return closes


# ── live cycle ───────────────────────────────────────────────────────────────

def _depth_fetcher(on_error=None):
    """Order-book depth lookup, when Kalshi auth is configured. Returns
    fn(ticker, side, price) -> contracts available at <= price, or None.
    on_error(text), if given, is told about every lookup that raised. The lookup still
    answers None ("the gate did not run") exactly as before; the caller can now COUNT
    the failed requests instead of never hearing of them."""
    try:
        from lib.envload import load_env
        load_env()
        from lib.kalshi_auth import can_sign, signed_get
        if not can_sign():
            return None
        import shadow_book as sb

        def fn(ticker, side, price):
            try:
                ob = signed_get(f"/markets/{ticker}/orderbook", params={"depth": 5})
                book = ob.get("orderbook") or ob
                return sb._depth_at(book, side, price)
            except Exception as e:  # noqa: BLE001
                if on_error is not None:
                    try:
                        on_error(_request_error(f"orderbook {ticker}", e))
                    except Exception:  # noqa: BLE001 - counting must never break a lookup
                        pass
                return None
        return fn
    except Exception:
        return None


def _edge_fetcher(series: str, stage0_log: Path):
    """fn(side, ask, market) -> fair-value edge, or None when spot history is too thin.
    Volatility is measured once per series per cycle, not per market, from one-minute
    returns only (fv v2: a jump across a collector gap is not a one-minute return)."""
    try:
        from lib.fair_value import spot_points, sigma_from_points, edge_for
        sigma = sigma_from_points(spot_points(stage0_log, series))
        if sigma is None:
            return None

        def fn(side, ask, m):
            return edge_for(side, ask, m.get("spot"), m.get("strike"), sigma,
                            m.get("mins_left") or 0.0, bar_minutes=1.0)
        return fn
    except Exception:  # noqa: BLE001
        return None


def _regime_now(now=None) -> dict:
    """The news agent's current regime (lib/news_regime.py), or UNKNOWN on any failure.
    A STAMP only: it never changes what this trader does. CONTRACTS is 1, so 'half size'
    cannot be traded on paper; instead every entry records the regime in force when it
    opened, and scripts/news_agent.py report computes regime sizing as a counterfactual
    on the very same trades - which is exactly how the agent has to earn its place."""
    try:
        from lib.news_regime import current_regime
        r = current_regime(now=now)
        return {"regime": r["regime"], "mult": r["mult"]}
    except Exception:  # noqa: BLE001 - a broken news agent must never stop trading
        return {"regime": "unknown", "mult": 0.5}


def run_cycle(get=None, now=None, path: Path | None = None, depth_fn=None,
              regime_fn=None, heartbeat: Path | None = None) -> dict:
    """One pass: open what the rules call for, settle what Kalshi has resolved.
    heartbeat: where to leave the cycle's status file (the run loop and `cycle` pass
    HEARTBEAT). None writes none, so tests and the selftest never touch the live one."""
    import stage0_collector as s0
    t_start = time.monotonic()
    rules, bands, fee_fn = _rules()
    overlay_n = _overlay_count(rules)
    p = path or LEDGER
    raw_get = get or s0._get
    now = now or datetime.now(timezone.utc)
    t_clock = time.monotonic()           # the instant `now` was read; mins_left hangs on it

    # Every failed request of this cycle, newest last. Until now each one was a console
    # line (or swallowed outright) and the cycle looked the same as a healthy quiet one.
    # COUNTING ONLY: every call below is made, and fails, exactly as before.
    errs: list[str] = []

    def get(*a, **k):                    # the caller's get, with its failures counted
        try:
            return raw_get(*a, **k)
        except Exception as e:  # noqa: BLE001 - recorded, then raised unchanged
            try:
                where = _endpoint(a[0] if a else k.get("url"))
                errs.append(_request_error(f"GET {where}", e))
            except Exception:  # noqa: BLE001 - the count must never replace the error
                errs.append("request failed")
            raise

    if depth_fn is None:
        depth_fn = _depth_fetcher(on_error=errs.append)
    regime = (regime_fn or _regime_now)()

    # The ledger as it stands: read once per process, then only what was appended
    # (_LedgerState). Same open positions, closed keys and per-window counts as a full
    # parse; they are only read here, and this cycle's own additions are kept apart.
    book = _ledger(p)
    live, seen_closed = book.live, book.closed
    new_rows, opened, skipped, ungated = [], 0, {}, 0
    added: set = set()
    # Windows already carrying a position for a rule — counted from the ledger so the
    # per-window cap survives restarts and spans cycles, not just this pass.
    per_window: dict[tuple, int] = {}          # this cycle's entries, on top of the book

    def taken(w):
        return book.per_window.get(w, 0) + per_window.get(w, 0)

    def held(ticker, rule_name):          # pass 2 drops these before reading them
        key = (ticker, rule_name)
        return key in live or key in seen_closed

    # PASS 1: gather every candidate. Nothing is committed here, because choosing the
    # best strike in a window requires seeing all of that window's strikes first.
    candidates = []
    quote_lag: dict[str, float] = {}     # series -> seconds from the clock to its quotes
    for series in s0.SERIES:
        try:
            markets = s0.fetch_open_markets(series, get=get)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] discovery failed {series}: {e}")
            continue
        # MEASURED ONLY. `now` was read once, above; these quotes arrived this much
        # later and are still banded by it. Re-reading the clock here would move
        # entries between bands, which is not this code's call to make.
        quote_lag[series] = round(time.monotonic() - t_clock, 3)
        spot = s0.fetch_spot(s0.SPOT_SYMBOL[series], get=get)
        edge_fn = _edge_fetcher(series, s0.LOG)
        for m in markets:
            mins = s0._mins_left(m.get("close_time") or "", now)
            if mins is None or mins <= 0:
                continue
            md = {"ticker": m.get("ticker"), "series": series,
                  "strike": m.get("floor_strike"), "spot": spot, "mins_left": mins,
                  "yes_ask": s0._dollars(m, "yes_ask"), "no_ask": s0._dollars(m, "no_ask")}
            candidates.extend(
                evaluate_market(md, mins, rules, bands, fee_fn, depth_fn, edge_fn,
                                held=held))

    # PASS 2: per (window, rule), keep only the most mispriced strike(s). Ranking is by
    # the volatility model's edge — a measurement, not a fitted preference. Candidates
    # with no fair value (insufficient spot history) sort last but remain eligible, so a
    # cold start still trades rather than silently doing nothing.
    def rank_key(e):
        fv = e.get("fv_edge")
        return (0 if fv is not None else 1, -(fv if fv is not None else 0.0))
    grouped: dict[tuple, list] = {}
    for e in candidates:
        grouped.setdefault((_window_of(e["ticker"]), e["rule"]), []).append(e)

    for (window, rule), group in grouped.items():
        group.sort(key=rank_key)
        room = MAX_PER_WINDOW - taken((window, rule))
        for entry in group:
            key = (entry["ticker"], entry["rule"])
            # `live` is the ledger at cycle start; `added` catches the same
            # (market, rule) surfacing twice WITHIN this cycle (e.g. the same
            # ticker returned under two series) - without it the ledger would
            # carry duplicate positions for one market.
            if key in live or key in seen_closed or key in added:
                continue                      # never re-enter the same market/rule
            if entry.get("skipped"):
                skipped[entry["skipped"]] = skipped.get(entry["skipped"], 0) + 1
                continue
            if room <= 0:
                skipped["window_cap"] = skipped.get("window_cap", 0) + 1
                continue
            if len(live) + opened >= MAX_CONCURRENT:
                skipped["max_concurrent"] = skipped.get("max_concurrent", 0) + 1
                continue
            entry["regime"] = regime["regime"]       # news-agent stamp (see _regime_now)
            entry["regime_mult"] = regime["mult"]
            new_rows.append(entry)
            added.add(key)
            per_window[(window, rule)] = per_window.get((window, rule), 0) + 1
            room -= 1
            opened += 1
            # depth None = the fill gate did not run (auth off, fetch failed, unknown
            # book shape) - the entry is admitted ungated but still stamped v4. Count
            # it so a degraded gate is visible in every cycle line instead of looking
            # identical to a healthy one (the silent-no-op family, adversarial review).
            if entry.get("depth") is None:
                ungated += 1

    # settle
    holding = dict(live)                         # = open_positions(ledger + new rows)
    for e in new_rows:
        holding[(e["ticker"], e["rule"])] = e
    results = {}
    # Sweep only while a position could have a result. No market settles before its
    # window closes, so with nothing at or near its close the sweep can only return
    # results for positions we do not hold (2,880 sweeps a day, 380 needed).
    # `now + elapsed` is this moment on the cycle's clock; the lead covers an entry
    # stamped late in a slow cycle, so the first sweep that can see a result still runs.
    at = now + timedelta(seconds=time.monotonic() - t_clock)
    if any(_sweep_due(pos, at) for pos in holding.values()):
        for series in s0.SERIES:
            try:
                for m in s0.fetch_settled(series, get=get):
                    if m.get("result") in ("yes", "no"):
                        results[m.get("ticker")] = m["result"]
            except Exception as e:  # noqa: BLE001
                print(f"[warn] settle sweep failed {series}: {e}")
    # positions the sweep cannot reach any more (owner decision B, strategy v5)
    try:
        direct, unresolved = _settle_stranded(
            holding, results, now + timedelta(seconds=time.monotonic() - t_clock), get)
    except Exception as e:  # noqa: BLE001 - never worse than not looking
        print(f"[warn] stranded lookup failed: {e}")
        direct, unresolved = {}, {}
    closes = _settle_open(holding, {**results, **direct})
    stranded_settled = 0
    for c in closes:
        if c["ticker"] in direct:
            c["via"] = "market_lookup"          # settled outside the sweep: marked
            c["v"] = STRATEGY_VERSION
            stranded_settled += 1
    new_rows.extend(closes)
    _append(new_rows, p)
    still_open = _ledger(p).live                 # the ledger as it now stands on disk
    summary = {"opened": opened, "closed": len(closes), "skipped": skipped,
               "ungated": ungated, "regime": regime["regime"],
               "open_now": len(still_open),
               "errors": len(errs), "last_error": errs[-1] if errs else None,
               "clock_skew_s": _clock_skew(s0, t_start), "quote_lag_s": quote_lag,
               "overdue": _overdue(still_open, now),
               "stranded_settled": stranded_settled, "unresolved": unresolved,
               "overlay_rules": overlay_n,
               "took_s": round(time.monotonic() - t_start, 3)}
    if heartbeat is not None:           # after the ledger, and never able to fail a cycle
        hb = {"ts": _utc_iso(now), "took_s": summary["took_s"],
              "opened": opened, "closed": len(closes), "open_now": summary["open_now"],
              "skipped": skipped, "ungated": ungated,
              "errors": summary["errors"], "last_error": summary["last_error"],
              "clock_skew_s": summary["clock_skew_s"], "quote_lag_s": quote_lag,
              "stranded_settled": stranded_settled,
              "strategy_version": STRATEGY_VERSION}
        if overlay_n is not None:
            hb["overlay_rules"] = overlay_n
        if unresolved:                      # a result that is neither yes nor no
            hb["unresolved"] = unresolved
        if summary["overdue"] is not None:   # readers take a missing key as "unknown";
            hb["overdue"] = summary["overdue"]   # a null block would only trip them up
        _write_heartbeat(heartbeat, hb)
    return summary


def run_loop() -> int:
    print(f"paper trader - every {CYCLE_S}s -> {LEDGER}")
    print("FORWARD-ONLY, no real orders. ctrl-c to stop.")
    while True:
        t0 = time.time()
        try:
            c = run_cycle(heartbeat=HEARTBEAT)
            sk = " ".join(f"{k}={v}" for k, v in c["skipped"].items())
            ug = f" UNGATED={c['ungated']}" if c.get("ungated") else ""
            er = f" ERRORS={c['errors']}" if c.get("errors") else ""
            n_od = (c.get("overdue") or {}).get("n")
            od = f" OVERDUE={n_od}" if n_od else ""
            ss = (f" STRANDED_SETTLED={c['stranded_settled']}"
                  if c.get("stranded_settled") else "")
            un = f" UNRESOLVED={len(c['unresolved'])}" if c.get("unresolved") else ""
            print(f"[{_now_iso()}] opened={c['opened']} closed={c['closed']} "
                  f"open_now={c['open_now']} regime={c.get('regime')} "
                  f"{sk}{ug}{er}{ss}{un}{od}")
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[warn] cycle failed: {e}")
        time.sleep(max(1.0, CYCLE_S - (time.time() - t0)))


# ── report ───────────────────────────────────────────────────────────────────

def _window_of(ticker: str) -> str:
    """Kalshi 15-min tickers are SERIES-YYMMMDDHHMM-STRIKE, so many strikes share ONE
    15-minute window. Outcomes inside a window are driven by the same price move, i.e.
    they are ONE bet, not many. Counting trades as independent samples is the fastest way
    to fool yourself here."""
    parts = str(ticker or "").rsplit("-", 1)
    return parts[0] if len(parts) == 2 else str(ticker)


def build_report(rows: list[dict]) -> dict:
    closed = [r for r in rows if r.get("t") == "close"]
    live = open_positions(rows)
    by_rule: dict[str, dict] = {}
    for r in closed:
        b = by_rule.setdefault(r["rule"], {"n": 0, "wins": 0, "pnl": 0.0})
        b["n"] += 1
        b["wins"] += 1 if r.get("won") else 0
        b["pnl"] += float(r.get("pnl") or 0)
    total = sum(b["pnl"] for b in by_rule.values())
    n = sum(b["n"] for b in by_rule.values())
    first = next((r.get("ts") for r in rows if r.get("t") == "open" and r.get("ts")), None)
    windows = {_window_of(r.get("ticker")) for r in closed}
    for name, b in by_rule.items():
        b["windows"] = len({_window_of(r.get("ticker")) for r in closed
                            if r.get("rule") == name})
    return {"n_closed": n, "n_open": len(live), "windows": len(windows),
            "net": round(total, 2),
            "equity": round(START_BANKROLL + total, 2),
            "win_rate": (sum(b["wins"] for b in by_rule.values()) / n) if n else None,
            "by_rule": by_rule, "since": first,
            "open_positions": list(live.values())}


def print_report(rep: dict) -> None:
    import math
    print("=" * 72)
    print("PAPER TRADER - forward-only, out-of-sample. NO REAL ORDERS.")
    print("=" * 72)
    if rep["since"]:
        print(f"trading since : {rep['since'][:19]}")
    print(f"closed trades : {rep['n_closed']}     open now: {rep['n_open']}")
    print(f"independent windows: {rep.get('windows', 0)}  <- the REAL sample size")
    wr = "-" if rep["win_rate"] is None else f"{rep['win_rate']*100:.1f}%"
    print(f"win rate      : {wr}")
    print(f"net P&L       : ${rep['net']:+.2f}   (paper equity ${rep['equity']:.2f})")
    print()
    if rep["by_rule"]:
        print("rule                     n  wins  WR     net$    $/trade  windows  95% band*")
        for name, b in sorted(rep["by_rule"].items()):
            w = b["wins"] / b["n"] if b["n"] else 0
            wn = b.get("windows", 0)
            # CI on WINDOWS, not trades - trades inside a window are one correlated bet
            ci = 1.96 * math.sqrt(max(w * (1 - w), 0.01) / wn) if wn else 0
            print(f"{name:<22} {b['n']:>4} {b['wins']:>5} {w*100:5.1f}% {b['pnl']:+7.2f} "
                  f"{b['pnl']/b['n'] if b['n'] else 0:+8.3f} {wn:>8}  +/-{ci*100:5.1f}%")
        print("* CI computed on independent WINDOWS, not trades - many strikes share one")
        print("  15-min window and resolve together, so trade count overstates evidence.")
    else:
        print("no closed trades yet - signals fire only when a frozen rule's price band")
        print("is hit on a live market. Leave the task running.")
    if rep["open_positions"]:
        print()
        print("open positions:")
        for p in rep["open_positions"][:10]:
            print(f"  {p['ticker']:<28} {p['rule']:<22} {p['side']} @ {p['price']:.2f}")
    print()
    print("Out-of-sample: every trade above was stamped BEFORE its market settled.")
    print("This is the record that can earn a live phase; the shadow book's cannot.")
    print("=" * 72)


# ── selftest ─────────────────────────────────────────────────────────────────

def _selftest() -> int:
    import shadow_book as sb
    rules, bands, fee_fn = sb.RULES, sb.BANDS, sb.kalshi_taker_fee

    # H1 fires on a <2min favorite at 0.85
    m = {"ticker": "T1", "yes_ask": 0.85, "no_ask": 0.17}
    fired = evaluate_market(m, 1.0, rules, bands, fee_fn)
    names = {e["rule"] for e in fired}
    assert "H1_settlement_lag" in names, names
    e = next(x for x in fired if x["rule"] == "H1_settlement_lag")
    assert e["side"] == "yes" and e["price"] == 0.85 and e["fee"] == 0.01

    # wrong band -> no H1
    assert not any(x["rule"] == "H1_settlement_lag"
                   for x in evaluate_market(m, 30.0, rules, bands, fee_fn))

    # depth gate: thin book marks the entry skipped
    thin = evaluate_market(m, 1.0, rules, bands, fee_fn,
                           depth_fn=lambda t, s, p: 0)
    assert all(x.get("skipped") == "no_depth" for x in thin), thin
    deep = evaluate_market(m, 1.0, rules, bands, fee_fn,
                           depth_fn=lambda t, s, p: 50)
    assert not any(x.get("skipped") for x in deep)

    # settlement math: win pays (1-price)-fee, loss pays -price-fee
    rows = [{"t": "open", "ticker": "T1", "rule": "H1_settlement_lag", "side": "yes",
             "price": 0.85, "contracts": 1, "fee": 0.01}]
    cl = settle_positions(rows, {"T1": "yes"})
    assert len(cl) == 1 and abs(cl[0]["pnl"] - (0.15 - 0.01)) < 1e-9, cl
    cl2 = settle_positions(rows, {"T1": "no"})
    assert abs(cl2[0]["pnl"] - (-0.85 - 0.01)) < 1e-9, cl2

    # a closed position must not reopen, and open_positions must net out
    rows2 = rows + [{"t": "close", "ticker": "T1", "rule": "H1_settlement_lag",
                     "side": "yes", "price": 0.85, "won": True, "pnl": 0.14}]
    assert open_positions(rows2) == {}

    rep = build_report(rows2)
    assert rep["n_closed"] == 1 and abs(rep["net"] - 0.14) < 1e-9, rep
    assert rep["by_rule"]["H1_settlement_lag"]["wins"] == 1

    # full cycle against fake network, then a second cycle must not duplicate
    import tempfile
    from datetime import timedelta
    import stage0_collector as s0
    now = datetime(2026, 8, 7, 12, 0, tzinfo=timezone.utc)

    def fake_get(url, params=None):
        params = params or {}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV"}]}
        if url.endswith("/markets") and "event_ticker" in params:
            return {"markets": [{"ticker": "KXBTC15M-X", "floor_strike": 64000.0,
                                 "close_time": (now + timedelta(minutes=1)).isoformat(),
                                 "yes_ask_dollars": 0.88, "no_ask_dollars": 0.14}]}
        if url.endswith("/markets"):
            return {"markets": []}
        if "coinbase" in url:
            return {"data": {"amount": "64000"}}
        raise AssertionError(url)

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "paper.jsonl"
        hbp = Path(td) / "heartbeat.json"
        c1 = run_cycle(get=fake_get, now=now, path=p, depth_fn=lambda t, s, pr: 100,
                       regime_fn=lambda: {"regime": "cautious", "mult": 0.5},
                       heartbeat=hbp)
        # both rules in the <2min band fire (favorite 0.88 + longshot 0.14); the
        # fixture serves the SAME ticker under both series, so in-cycle dedup must
        # collapse it to exactly 2 positions, not 4.
        assert c1["opened"] == 2, c1
        assert c1["open_now"] == 2, c1
        assert c1["ungated"] == 0, c1       # depth known -> the gate actually ran
        # the cycle left its status file: what it did, and that no request failed
        hb = json.loads(hbp.read_text(encoding="utf-8"))
        assert hb["ts"] == now.isoformat() and hb["opened"] == 2, hb
        assert hb["open_now"] == 2 and hb["closed"] == 0 and hb["ungated"] == 0, hb
        assert hb["errors"] == 0 and hb["last_error"] is None, hb
        assert [f.name for f in Path(td).iterdir() if "tmp" in f.name] == []
        # measured, never corrected: how long after the clock reading each series'
        # quotes arrived; the clock itself cannot be judged against a fake network
        assert sorted(hb["quote_lag_s"]) == sorted(s0.SERIES), hb
        assert all(v >= 0 for v in hb["quote_lag_s"].values()), hb
        assert hb["clock_skew_s"] is None, hb
        assert sorted(hb["overdue"]) == ["n", "oldest", "oldest_h"], hb
        # every entry carries the news-agent regime in force when it opened - a
        # stamp only: the cautious regime did NOT change the size or the count
        opens = [r for r in _load(p) if r.get("t") == "open"]
        assert all(r["regime"] == "cautious" and r["regime_mult"] == 0.5 for r in opens)
        assert all(r["contracts"] == CONTRACTS for r in opens)
        c2 = run_cycle(get=fake_get, now=now, path=p, depth_fn=lambda t, s, pr: 100)
        assert c2["opened"] == 0, c2        # no duplicate entries

    # a depth lookup that FAILS (returns None) admits the entry ungated - allowed,
    # but it must be COUNTED, never look identical to a gated entry
    with tempfile.TemporaryDirectory() as td:
        pu = Path(td) / "ungated.jsonl"
        cu = run_cycle(get=fake_get, now=now, path=pu, depth_fn=lambda t, s, pr: None)
        assert cu["opened"] == 2 and cu["ungated"] == 2, cu

    # a position still open long after its window closed is STRANDED (its result left
    # the settled sweep): counted for the heartbeat - detection only, it keeps its slot
    stranded = {("KXBTC15M-OLD-1", "H1_settlement_lag"):
                {"t": "open", "ts": (now - timedelta(hours=66)).isoformat(),
                 "ticker": "KXBTC15M-OLD-1", "rule": "H1_settlement_lag", "mins_left": 0.0},
                ("KXBTC15M-NEW-1", "H1_settlement_lag"):
                {"t": "open", "ts": (now - timedelta(minutes=20)).isoformat(),
                 "ticker": "KXBTC15M-NEW-1", "rule": "H1_settlement_lag", "mins_left": 1.0}}
    od = overdue_positions(stranded, now)
    assert od == {"n": 1, "oldest": "KXBTC15M-OLD-1", "oldest_h": 66.0}, od
    # v5: a stranded position is settled from its own market (owner decision B) - only
    # the one past its close, with the close marked as made outside the sweep
    def lookup_get(url, params=None):
        if url.endswith("/markets/KXBTC15M-OLD-1"):
            return {"market": {"ticker": "KXBTC15M-OLD-1", "result": "yes"}}
        return fake_get(url, params)
    with tempfile.TemporaryDirectory() as td:
        ps = Path(td) / "stranded.jsonl"
        _append([dict(v, side="yes", price=0.85, contracts=1, fee=0.01)
                 for v in stranded.values()], ps)
        saved = dict(_STRANDED_RETRY)
        try:
            cs = run_cycle(get=lookup_get, now=now, path=ps,
                           depth_fn=lambda t, s, pr: 100)
        finally:
            _STRANDED_RETRY.clear()
            _STRANDED_RETRY.update(saved)
        assert cs["stranded_settled"] == 1, cs
        cl = [r for r in _load(ps) if r.get("t") == "close"]
        assert [(r["ticker"], r["via"], r["v"]) for r in cl] == [
            ("KXBTC15M-OLD-1", "market_lookup", STRATEGY_VERSION)], cl

    # every request failing must not look like a quiet market: the cycle completes,
    # writes no row, and its status file says how many requests failed and why (2
    # market lists; no settled sweep, since no position is anywhere near its close)
    def dead_get(url, params=None):
        raise ConnectionError("exchange unreachable")

    import contextlib
    import io
    with tempfile.TemporaryDirectory() as td:
        pd_, hbd = Path(td) / "dead.jsonl", Path(td) / "heartbeat.json"
        with contextlib.redirect_stdout(io.StringIO()):     # the [warn] lines it prints
            cd = run_cycle(get=dead_get, now=now, path=pd_,
                           depth_fn=lambda t, s, pr: 100, heartbeat=hbd)
        assert cd["opened"] == 0 and cd["errors"] == 2 and not pd_.exists(), cd
        hb = json.loads(hbd.read_text(encoding="utf-8"))
        assert hb["errors"] == 2 and "exchange unreachable" in hb["last_error"], hb
        assert hb["quote_lag_s"] == {} and hb["clock_skew_s"] is None, hb   # unknown
    # PER-WINDOW CAP: 6 strikes in ONE window must collapse to MAX_PER_WINDOW per rule,
    # and the survivor must be the one the volatility model ranked most mispriced.
    def fake_get_many(url, params=None):
        params = params or {}
        if url.endswith("/events"):
            return {"events": [{"event_ticker": "EV"}]}
        if url.endswith("/markets") and "event_ticker" in params:
            ms = []
            for i, ask in enumerate((0.82, 0.86, 0.90, 0.84, 0.88, 0.92)):
                ms.append({"ticker": f"KXBTC15M-26AUG111200-{40+i}",
                           "floor_strike": 64000.0 + i * 50,
                           "close_time": (now + timedelta(minutes=1)).isoformat(),
                           "yes_ask_dollars": ask,
                           "no_ask_dollars": round(1 - ask + 0.02, 2)})
            return {"markets": ms}
        if url.endswith("/markets"):
            return {"markets": []}
        if "coinbase" in url:
            return {"data": {"amount": "64000"}}
        raise AssertionError(url)

    with tempfile.TemporaryDirectory() as td:
        p2 = Path(td) / "cap.jsonl"
        # rank so the LAST strike looks most mispriced; the cap must pick exactly it
        def edge_by_price(side, ask, m):
            return float(ask) - 0.80          # highest ask == biggest "edge" here
        import shadow_book as _sb
        rules2, bands2, fee2 = _sb.RULES, _sb.BANDS, _sb.kalshi_taker_fee
        cands = []
        for i, ask in enumerate((0.82, 0.86, 0.90, 0.84, 0.88, 0.92)):
            md = {"ticker": f"KXBTC15M-26AUG111200-{40+i}", "series": "KXBTC15M",
                  "strike": 64000.0 + i * 50, "spot": 64000.0, "mins_left": 1.0,
                  "yes_ask": ask, "no_ask": round(1 - ask + 0.02, 2)}
            cands.extend(evaluate_market(md, 1.0, rules2, bands2, fee2,
                                         edge_fn=edge_by_price))
        h1 = [c for c in cands if c["rule"] == "H1_settlement_lag"]
        assert len(h1) == 6, len(h1)                 # all six qualify on price band
        assert all(c["v"] == STRATEGY_VERSION for c in h1)
        c3 = run_cycle(get=fake_get_many, now=now, path=p2,
                       depth_fn=lambda t, s_, pr: 100)
        rows3 = _load(p2)
        opens = [r for r in rows3 if r.get("t") == "open"]
        windows = {(_window_of(r["ticker"]), r["rule"]) for r in opens}
        # one position per (window, rule) - NOT one per strike
        assert len(opens) == len(windows), (len(opens), len(windows))
        for (_w, _r), cnt in {}.items():
            pass
        per_rule = {}
        for r in opens:
            per_rule[r["rule"]] = per_rule.get(r["rule"], 0) + 1
        assert all(v <= MAX_PER_WINDOW for v in per_rule.values()), per_rule
        assert c3["skipped"].get("window_cap", 0) > 0, c3   # the rest were capped

    print("selftest OK")
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "selftest":
        return _selftest()
    if cmd in ("cycle", "run"):
        # ONE trader per ledger. A second copy - a hand-run cycle beside the scheduled
        # task, or a restart that left the old python alive - reads the same ledger,
        # decides the same entries and appends them again, and the ledger is
        # append-only. The lock is taken here and never inside run_cycle: tests and the
        # selftest (which the watchdog runs) call that directly and must not be blocked.
        try:
            hold("paper_trader")
        except AlreadyRunning as e:
            print(f"not starting: {e}; a second copy would enter every market twice")
            return 1
    if cmd == "cycle":
        c = run_cycle(heartbeat=HEARTBEAT)
        print(f"opened={c['opened']} closed={c['closed']} open_now={c['open_now']} "
              f"skipped={c['skipped']} -> {LEDGER}")
        return 0
    if cmd == "run":
        return run_loop()
    if cmd == "report":
        print_report(build_report(_load(LEDGER)))
        return 0
    if cmd == "lookup" and len(sys.argv) > 2:
        # Read-only host check of the v5 stranded-settle path: which endpoint answered
        # for this market and what result it gave ('' = not settled yet).
        import stage0_collector as s0

        def shown(url, params=None):
            try:
                return s0._get(url, params)
            except Exception as e:  # noqa: BLE001
                print(f"  {_endpoint(url)}: {type(e).__name__}: {str(e)[:120]}")
                raise
        res, where = lookup_result(sys.argv[2], shown)
        print(f"{sys.argv[2]}: result={res!r} from={where}")
        return 0 if res in ("yes", "no") else 1
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
