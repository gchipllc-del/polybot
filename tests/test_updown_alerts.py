"""updown_alerts - the Up/Down signal command and the alert watcher.

Nothing here touches the network, PowerShell or a phone: Kalshi and Coinbase are the
fakes from the script's own selftest, the order book is a function, and the two channels
are injected. What is pinned:

  * the alert definition, term by term - each condition failing ALONE blocks the alert;
  * one alert per window ever (never both sides), across a restart; six an hour at most;
  * a row the log could not take is owed, counted and written later - never dropped;
  * the scoring arithmetic, the retry and the polite give-up;
  * no credentials = never an alert, and the heartbeat / status / log say why;
  * a channel that fails or raises never stops the cycle;
  * the phone topic never reaches a log, the heartbeat, a report or an error;
  * setup-phone leaves every other .env line alone and swaps the file atomically;
  * the PowerShell command cannot be broken out of by any message text.
"""
import base64
import contextlib
import io
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import shadow_book as sb  # noqa: E402
import sleeve_paper as sp  # noqa: E402
import updown_alerts as ua  # noqa: E402

NOW = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc)
TOPIC = "polybot-Zq7SECRETtopicValue99"


# ── helpers ───────────────────────────────────────────────────────────────────

def full_book(*a):
    return 10.0


class Rig:
    """One watcher in a scratch folder: its log, its heartbeat, what it said, and the
    two channels as recorders."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.log = tmp_path / "updown_alerts.jsonl"
        self.hb = tmp_path / "updown_alerts_heartbeat.json"
        self.said, self.sent = [], []
        self.channels = {
            "toast": lambda t, b, g: self.sent.append(("toast", t, b, g)) or (True, None),
            "phone": lambda t, b, g: self.sent.append(("phone", t, b, g)) or (True, None)}
        self.state = {"clock": lambda: 0.0}

    def cycle(self, get, now=NOW, depth_fn=full_book, **kw):
        kw.setdefault("channels", self.channels)
        kw.setdefault("state", self.state)
        kw.setdefault("channels_on_fn", lambda: {"toast": "on", "phone": "on"})
        return ua.run_cycle(get, now, log_path=self.log, heartbeat=self.hb,
                            depth_fn=depth_fn, say=self.said.append, **kw)

    def restart(self):
        self.state = {"clock": lambda: 0.0}

    def rows(self, kind=None):
        rows = sp._load_jsonl(self.log)
        return rows if kind is None else [r for r in rows if r.get("t") == kind]

    def heartbeat(self):
        return json.loads(self.hb.read_text(encoding="utf-8"))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(ua, "ENV_PATH", tmp_path / ".env")      # never the repo's own
    return Rig(tmp_path)


def market(mins=9.0, ask=0.42, strike=100.0, event="KXBTC15M-E1", now=NOW, bid=None):
    close = now + timedelta(minutes=mins)
    return {"ticker": f"{event}-00", "event_ticker": event, "floor_strike": strike,
            "strike_type": "greater_or_equal",
            "yes_bid_dollars": f"{(ask - 0.02) if bid is None else bid:.2f}",
            "yes_ask_dollars": f"{ask:.2f}",
            "open_time": sp._iso(close - timedelta(minutes=15)),
            "close_time": sp._iso(close)}


def context(p_up=0.55, mins=9.0, strike=100.0, pat_dir=1, conf=0.875, sigma=0.0006):
    """A model context whose fair chance of Up is exactly p_up at `mins` left: the spot
    is solved from the model's own formula, so the test states the chance, not a price."""
    um = sp._um()
    s = math.log(p_up / (1 - p_up))
    lr = s * sigma * math.sqrt(mins - um.AVG_OFF) / (conf * (um.A0 + um.A1 * (14 - mins) / 13))
    return {"spot": strike * math.exp(lr), "sigma": sigma, "n_ret": 1198, "pat_dir": pat_dir,
            "pat_names": ["hammer"] if pat_dir == 1 else
            ["hanging_man"] if pat_dir == -1 else []}


# ── the definition, term by term (pure) ───────────────────────────────────────

def test_the_definition_is_fixed_and_versioned():
    assert ua.ALERT_VERSION == 1 and ua.ALERT_SPEC["v"] == 1
    assert ua.ALERT_SPEC == {
        "v": 1, "series": ["KXBTC15M", "KXETH15M"], "mins_lo": 3.0, "mins_hi": 13.0,
        "conf": 0.875, "margin": 0.0, "min_edge": 0.08, "pattern": "agree",
        "contracts": 10, "max_lag_s": sp.UPDOWN_MAX_LAG_S, "max_per_hour": 6}


def test_a_setup_meets_every_term_and_its_numbers_are_the_stated_arithmetic():
    verdict, s = ua.judge(market(ask=0.42), NOW.timestamp(), context(p_up=0.55))
    assert verdict == "ok" and s["side"] == "yes" and s["call"] == "UP"
    fee = sb.kalshi_taker_fee(0.42, 10)                       # 18c for the whole order
    assert fee == 0.18 and abs(s["cost"] - (0.42 + fee / 10)) < 1e-9
    assert abs(s["p_side"] - 0.55) < 1e-6
    assert abs(s["edge"] - (s["p_side"] - s["cost"])) < 2e-6   # NO margin taken off
    assert abs(s["payout"] - 1 / s["cost"]) < 1e-4
    assert abs(s["mins_left"] - 9.0) < 1e-6 and s["pat_names"] == ["hammer"]


def test_the_down_side_is_called_when_it_is_the_cheap_one():
    # Up 40% likely: NO is worth 60c and costs 1 - 0.50 = 0.50 (+ fee)
    verdict, s = ua.judge(market(ask=0.52, bid=0.50), NOW.timestamp(),
                          context(p_up=0.40, pat_dir=-1))
    assert verdict == "ok" and s["side"] == "no" and s["call"] == "DOWN"
    assert s["ask"] == 0.50 and abs(s["p_side"] - 0.60) < 1e-6


@pytest.mark.parametrize("mins,expected", [(2.99, "window"), (3.0, "ok"), (13.0, "ok"),
                                           (13.01, "window")])
def test_minutes_left_must_be_3_to_13_inclusive(mins, expected):
    verdict, _ = ua.judge(market(mins=mins), NOW.timestamp(), context(p_up=0.56, mins=mins))
    assert verdict == expected


def test_an_edge_under_eight_points_is_not_a_setup_and_eight_is():
    # cost at a 42c ask is 0.438: 8 points of edge needs a chance of 0.518
    now = NOW.timestamp()
    assert ua.judge(market(), now, context(p_up=0.5179))[0] == "edge"
    assert ua.judge(market(), now, context(p_up=0.5181))[0] == "ok"
    assert ua.judge(market(), now, context(p_up=0.43))[0] == "no_edge"   # below its cost


@pytest.mark.parametrize("pat_dir", [0, -1])
def test_the_candlestick_signal_must_agree_with_the_side(pat_dir):
    assert ua.judge(market(), NOW.timestamp(), context(p_up=0.6, pat_dir=pat_dir))[0] == "pattern"


def test_too_close_to_the_target_is_never_a_setup():
    """Inside 3..13 minutes the indicator's rule cannot fire; with the window opened
    below 3 it does, before any price is looked at."""
    spec = dict(ua.ALERT_SPEC, mins_lo=2.0)
    ctx = dict(context(p_up=0.6, mins=2.5), spot=100.0 * math.exp(0.00005))
    assert ua.judge(market(mins=2.5), NOW.timestamp(), ctx, spec)[0] == "too_close"


def test_a_market_without_a_target_or_a_quote_is_not_a_setup():
    now = NOW.timestamp()
    assert ua.judge(dict(market(), floor_strike=None), now, context())[0] == "strike"
    assert ua.judge(dict(market(), yes_ask_dollars=None), now, context())[0] == "book"


def test_the_alert_asks_the_traders_own_pricing_function(monkeypatch):
    """Not a copy of the arithmetic: the very function the paper rules are priced by."""
    seen = []
    real = sp.updown_candidate

    def spy(m, now_ts, rule, ctx):
        seen.append(rule)
        return real(m, now_ts, rule, ctx)
    monkeypatch.setattr(sp, "updown_candidate", spy)
    ua.judge(market(), NOW.timestamp(), context())
    (rule,) = seen
    assert (rule["conf"], rule["margin"], rule["enter_lo"], rule["enter_hi"],
            rule["contracts"]) == (0.875, 0.0, 3.0, 13.0, 10)


def test_the_fill_probe_is_the_traders_one_tick_inside_the_ask():
    """10 resting AT the ask pass; the same 10 one cent worse do not count (the depth
    function's own tick of tolerance would otherwise let them)."""
    assert ua.fill_probe(0.42, 10) == 0.41 and ua.fill_probe(0.42, 1) == 0.42
    at_ask = {"no": [[0.58, 10]]}            # NO bids at 58c = YES offered at 42c
    worse = {"no": [[0.57, 10]]}             # ... = YES offered at 43c
    assert sb._depth_at(at_ask, "yes", ua.fill_probe(0.42, 10)) == 10
    assert sb._depth_at(worse, "yes", ua.fill_probe(0.42, 10)) == 0
    assert sb._depth_at(worse, "yes", 0.42) == 10            # why the probe is inside


# ── the cycle: the terms that need the network ────────────────────────────────

def test_everything_aligned_sends_one_alert_and_writes_one_row(rig):
    get, m = ua._fake_world(NOW)
    asked = []

    def depth(ticker, side, price):
        asked.append((ticker, side, price))
        return 10.0
    s = rig.cycle(get, depth_fn=depth)
    assert s["alerts"] == 1 and s["setups"] == 1 and s["cannot_alert"] is None
    assert asked == [("KXBTC15M-T1-00", "yes", 0.41)]        # one tick inside the 42c ask
    (row,) = rig.rows()
    assert set(row) == {"t", "ts", "v", "series", "ticker", "event", "side", "call", "ask",
                        "cost", "payout", "p_side", "edge", "mins_left", "spot", "strike",
                        "sigma", "pat_names", "depth", "close_time", "sent"}
    assert (row["t"], row["v"], row["series"], row["event"], row["side"], row["call"]) == (
        "alert", 1, "KXBTC15M", "KXBTC15M-T1", "yes", "UP")
    assert row["sent"] == {"toast": True, "phone": True} and row["depth"] == 10.0
    assert row["edge"] >= 0.08 and row["close_time"] == m["close_time"]
    assert [c[0] for c in rig.sent] == ["toast", "phone"]
    title, body = rig.sent[0][1], rig.sent[0][2]
    assert title == "Polybot: BTC UP"
    first, second = body.split("\n")
    assert first == (f"BTC UP - pay 0.42 (2.3x) - fair {100 * row['p_side']:.0f}% - edge "
                     f"{100 * row['edge']:.0f} pts - 9 min left")
    assert second == "paper signal, not a sure win"
    assert rig.sent[1][3] == "chart_with_upwards_trend"


def test_the_watcher_writes_only_its_own_two_files(rig):
    get, _ = ua._fake_world(NOW)
    rig.cycle(get)
    assert sorted(p.name for p in rig.dir.iterdir()) == [
        "updown_alerts.jsonl", "updown_alerts_heartbeat.json"]
    assert ua.ALERT_LOG.name == "updown_alerts.jsonl"
    assert ua.ALERT_LOG not in (sp.LEDGER, sp.RULES) and ua.HEARTBEAT != sp.HEARTBEAT


@pytest.mark.parametrize("depth,counter", [(9.0, "no_depth"), (0.0, "no_depth"),
                                           (None, "depth_errors")])
def test_a_book_that_does_not_hold_ten_at_the_ask_blocks_the_alert(rig, depth, counter):
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, depth_fn=lambda *a: depth)
    assert s["alerts"] == 0 and s["setups"] == 1 and s[counter] == 1
    assert rig.rows() == [] and rig.sent == []


def test_a_depth_lookup_that_raises_is_a_counted_error_and_is_asked_again(rig):
    get, _ = ua._fake_world(NOW)

    def boom(*a):
        raise TimeoutError("orderbook timed out")
    s = rig.cycle(get, depth_fn=boom)
    assert s["alerts"] == 0 and s["depth_errors"] == 1 and s["cycle_error"] is None
    assert any("order book could not be checked" in line for line in rig.said)
    assert rig.cycle(get)["alerts"] == 1                     # the next look, book readable


def test_no_credentials_never_alerts_and_says_why_everywhere(rig, monkeypatch, capsys):
    """An unfillable price is not a setup - and a watcher that can never alert must not
    look like one that simply has had nothing to say."""
    monkeypatch.setattr(ua, "_depth_lookup", lambda: None)
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, depth_fn=None, creds_fn=lambda: False)
    assert s["alerts"] == 0 and s["setups"] == 1 and s["no_credentials"] == 1
    assert s["fill_gate"] == "off" and rig.rows() == [] and rig.sent == []
    assert s["cannot_alert"].startswith("no Kalshi credentials")
    assert rig.heartbeat()["cannot_alert"] == s["cannot_alert"]
    assert any("no Kalshi credentials configured" in line for line in rig.said)
    words = "\n".join(ua.status_lines(rig.heartbeat(), 0.5, {"toast": "on", "phone": "on"}))
    assert "CANNOT ALERT: no Kalshi credentials" in words
    # ... also on a minute with no setup at all: the gate is stated every cycle
    quiet, _ = ua._fake_world(NOW, btc_ask=0.60)
    assert rig.cycle(quiet, depth_fn=None, creds_fn=lambda: False)["cannot_alert"]


def test_credentials_configured_but_unusable_is_a_depth_error_not_an_alert(rig, monkeypatch):
    monkeypatch.setattr(ua, "_depth_lookup", lambda: None)
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, depth_fn=None, creds_fn=lambda: True)
    assert s["fill_gate"] == "down" and s["depth_errors"] == 1 and s["alerts"] == 0
    assert "configured but cannot be used" in s["cannot_alert"]


def test_a_model_that_is_not_fresh_blocks_the_alert(rig):
    """Candles that stopped four minutes ago: the trader's own freshness test refuses."""
    get, _ = ua._fake_world(NOW)
    later = NOW + timedelta(minutes=4)
    _, m2 = ua._fake_world(later)

    def stale(url, params=None):
        if url.endswith("/markets"):
            return {"markets": [m2] if (params or {}).get("series_ticker") == "KXBTC15M"
                    else []}
        return get(url, params)                               # Coinbase as it was at NOW
    s = rig.cycle(stale, now=later)
    assert s["alerts"] == 0 and s["model_errors"] == 1 and s["in_window"] == 1
    assert s["series"]["KXBTC15M"].startswith("model unavailable: candles stale")


def test_a_price_that_arrives_too_long_after_the_quotes_blocks_the_alert(rig):
    get, _ = ua._fake_world(NOW)
    rig.cycle(ua._fake_world(NOW, btc_ask=0.6)[0])            # candles warm, nothing to alert
    ticks = iter([0.0, 5.1, 10.0])        # BTC: quotes asked, price in hand; ETH: asked
    rig.state["clock"] = lambda: next(ticks)
    s = rig.cycle(get)
    assert s["alerts"] == 0 and s["model_errors"] == 1
    assert "5.1 s old" in s["series"]["KXBTC15M"] and "limit 5 s" in s["series"]["KXBTC15M"]
    rig.state["clock"] = lambda: 0.0
    assert rig.cycle(get)["alerts"] == 1                      # in time: the same market alerts


def test_coinbase_is_not_asked_when_no_window_is_in_range(rig):
    get, _ = ua._fake_world(NOW, mins=14.0)
    calls = []

    def counting(url, params=None):
        calls.append(url)
        return get(url, params)
    s = rig.cycle(counting)
    assert s["in_window"] == 0 and s["alerts"] == 0
    assert not [u for u in calls if "coinbase" in u] and len(calls) == 2


def test_a_cold_start_fills_the_candles_and_then_reads_the_quotes_again(rig):
    """Four candle requests between the quotes and the price would break the lag limit
    by themselves: the quotes judged are the ones read AFTER the fill."""
    get, _ = ua._fake_world(NOW)
    order = []

    def spy(url, params=None):
        if "KXETH" not in str(params):
            order.append("kalshi" if "kalshi" in url else
                         "spot" if "/prices/" in url else "candles")
        return get(url, params)
    assert rig.cycle(spy)["alerts"] == 1
    assert order[:8] == ["kalshi"] + ["candles"] * 4 + ["kalshi", "candles", "spot"]
    del order[:]
    quiet, _ = ua._fake_world(NOW + timedelta(minutes=1), btc_ask=0.6)
    rig.cycle(lambda u, p=None: order.append(u) or quiet(u, p), now=NOW + timedelta(minutes=1))
    assert len([u for u in order if "coinbase" in u]) == 2    # warm: candles + spot only


def test_kalshi_down_is_counted_per_series_and_the_heartbeat_is_still_written(rig):
    def down(url, params=None):
        if "coinbase" in url:
            return ua._fake_world(NOW)[0](url, params)
        raise ConnectionError("kalshi unreachable")
    s = rig.cycle(down)
    assert s["list_errors"] == 2 and s["alerts"] == 0 and s["cycle_error"] is None
    assert "Kalshi list failed" in rig.heartbeat()["series"]["KXBTC15M"]


# ── once per window, and not too often ────────────────────────────────────────

def test_one_alert_per_window_ever_also_after_a_restart(rig):
    get, _ = ua._fake_world(NOW)
    assert rig.cycle(get)["alerts"] == 1
    s = rig.cycle(get, now=NOW + timedelta(minutes=1))
    assert s["alerts"] == 0 and s["already"] == 1
    rig.restart()                                             # a new process: only the log
    s = rig.cycle(get, now=NOW + timedelta(minutes=2))
    assert s["alerts"] == 0 and s["already"] == 1
    assert len(rig.rows("alert")) == 1 and len(rig.sent) == 2


def _opposite(first_market, now):
    """The same window three minutes on, turned round: the target is now above the
    price, the candles read bearish and Down is the cheap side - a DOWN setup."""
    get, m = ua._fake_world(now, btc_ask=0.60, mins=6.0, last="bearish")
    m["floor_strike"] *= 1.0012
    m["close_time"] = first_market["close_time"]
    return get, m


def test_a_window_that_alerted_up_never_alerts_down_later(rig):
    """The paper trader takes one bet per (window, rule). An alert on each side of one
    window is a bet against itself, and it took the whole record out of the exact test."""
    get, m = ua._fake_world(NOW)
    assert rig.cycle(get)["alerts"] == 1
    later = NOW + timedelta(minutes=3)
    turned, m2 = _opposite(m, later)
    ctx, _ = sp.model_context("KXBTC15M", turned, later.timestamp(), sp._um().CandleCache())
    verdict, setup = ua.judge(m2, later.timestamp(), ctx)
    assert verdict == "ok" and setup["side"] == "no"          # it IS a setup, on its own
    s = rig.cycle(turned, now=later)
    assert s["alerts"] == 0 and s["already"] == 1 and s["setups"] == 0
    rig.restart()
    assert rig.cycle(turned, now=later)["already"] == 1
    assert [(r["event"], r["side"]) for r in rig.rows("alert")] == [("KXBTC15M-T1", "yes")]
    assert len(rig.sent) == 2


# ── a log that cannot be written ──────────────────────────────────────────────

def _disk_full(*a):
    raise OSError("disk full")


def test_an_alert_that_could_not_be_logged_is_owed_not_lost_and_not_sent_twice(
        rig, monkeypatch):
    """The alert has reached the phone before its row is written. A row dropped because
    the file was busy would be an alert never scored: the record would be of 'the
    definition, when the disk was writable'."""
    get, _ = ua._fake_world(NOW)
    real = sp._append
    monkeypatch.setattr(sp, "_append", _disk_full)
    s = rig.cycle(get)                                        # does NOT raise
    assert s["alerts"] == 1 and len(rig.sent) == 2 and s["cycle_error"] is None
    assert s["unlogged"] == 1 and s["log_errors"] == 1 and "disk full" in s["log_error"]
    assert s["alerts_today"] == 1 and rig.rows() == []
    assert any("could not be written" in w and "1 row(s)" in w for w in rig.said)
    assert "unlogged=1" in ua.cycle_line(s)
    s = rig.cycle(get, now=NOW + timedelta(minutes=1))        # still down: owed, not re-sent
    assert s["alerts"] == 0 and s["already"] == 1 and s["unlogged"] == 1 and len(rig.sent) == 2
    assert sum("could not be written" in w for w in rig.said) == 1   # said once, not a minute
    assert any("could not be written to the alert log" in w
               for w in ua.status_lines(rig.heartbeat(), 0.2, {"toast": "on"}))
    monkeypatch.setattr(sp, "_append", real)
    s = rig.cycle(get, now=NOW + timedelta(minutes=2))
    assert s["alerts"] == 0 and s["unlogged"] == 0 and len(rig.sent) == 2
    (row,) = rig.rows("alert")                                # written, once, as it was
    assert row["ts"] == sp._iso(NOW) and row["sent"] == {"toast": True, "phone": True}
    assert any("writable again" in w for w in rig.said)
    rig.restart()                                             # and it is scored like any other
    done, _ = ua._fake_world(NOW + timedelta(minutes=20), result={"result": "yes"})
    assert rig.cycle(done, now=NOW + timedelta(minutes=20))["scored"] == 1
    assert len(rig.rows("alert")) == 1 and len(rig.rows("outcome")) == 1


def test_the_hourly_limit_holds_while_the_log_cannot_be_written(rig, monkeypatch):
    """The limit is counted from the log's rows. Rows that never got there must count
    too, or a busy file means no limit at all."""
    monkeypatch.setattr(sp, "_append", _disk_full)
    for n in range(9):
        t = NOW + timedelta(minutes=4 * n)
        rig.cycle(_window(n, t), now=t)
    hb = rig.heartbeat()
    assert len(rig.sent) == 2 * 6 and hb["suppressed"] == 1
    assert hb["alerts_today"] == 6 and hb["unlogged"] == 6 + 3    # 6 alerts, 3 held back
    monkeypatch.undo()
    monkeypatch.setattr(ua, "ENV_PATH", rig.dir / ".env")
    t = NOW + timedelta(minutes=36)
    assert rig.cycle(_window(8, t), now=t)["unlogged"] == 0
    assert len(rig.rows("alert")) == 6 and len(rig.rows("suppressed")) == 3


def test_a_result_that_could_not_be_logged_is_owed_and_not_asked_for_again(rig, monkeypatch):
    get, _ = ua._fake_world(NOW)
    rig.cycle(get)
    later = NOW + timedelta(minutes=20)
    done, _ = ua._fake_world(later, result={"result": "no"})
    asked = []

    def spy(url, params=None):
        if "/markets/" in url:
            asked.append(url)
        return done(url, params)
    monkeypatch.setattr(sp, "_append", _disk_full)
    s = rig.cycle(spy, now=later)
    assert s["scored"] == 1 and s["unlogged"] == 1 and rig.rows("outcome") == []
    assert rig.cycle(spy, now=later + timedelta(minutes=1))["scored"] == 0
    assert len(asked) == 1
    monkeypatch.undo()
    monkeypatch.setattr(ua, "ENV_PATH", rig.dir / ".env")
    rig.cycle(spy, now=later + timedelta(minutes=2))
    (out,) = rig.rows("outcome")
    assert out["won"] is False and len(asked) == 1


def test_a_row_that_reached_the_log_although_the_append_failed_is_not_written_twice(
        rig, monkeypatch):
    real = sp._append

    def writes_then_fails(path, rows):
        real(path, rows)
        raise OSError("flush failed")
    monkeypatch.setattr(sp, "_append", writes_then_fails)
    get, _ = ua._fake_world(NOW)
    assert rig.cycle(get)["unlogged"] == 1
    monkeypatch.setattr(sp, "_append", real)
    assert rig.cycle(get, now=NOW + timedelta(minutes=1))["unlogged"] == 0
    assert len(rig.rows("alert")) == 1


def _window(n, now):
    get, m = ua._fake_world(now)
    m["event_ticker"], m["ticker"] = f"KXBTC15M-W{n}", f"KXBTC15M-W{n}-00"
    return get


def test_at_most_six_alerts_an_hour_and_the_rest_are_logged_not_sent(rig):
    for n in range(6):
        assert rig.cycle(_window(n, NOW + timedelta(minutes=n)),
                         now=NOW + timedelta(minutes=n))["alerts"] == 1
    t7 = NOW + timedelta(minutes=10)
    s = rig.cycle(_window(7, t7), now=t7)
    assert s["alerts"] == 0 and s["suppressed"] == 1 and len(rig.sent) == 12
    rig.cycle(_window(7, t7), now=t7)                         # the same setup, a minute on
    (quiet,) = rig.rows("suppressed")                         # logged ONCE
    assert quiet["event"] == "KXBTC15M-W7" and quiet["why"] == "rate limit"
    assert quiet["v"] == 1
    rig.restart()                                             # the limit is read from the log
    assert rig.cycle(_window(8, t7), now=t7)["suppressed"] == 1
    t9 = NOW + timedelta(minutes=61)                          # the first alert is an hour old
    assert rig.cycle(_window(9, t9), now=t9)["alerts"] == 1
    assert len(rig.rows("alert")) == 7


# ── scoring ───────────────────────────────────────────────────────────────────

def _after(rig, result, minutes=20):
    later = NOW + timedelta(minutes=minutes)
    get, _ = ua._fake_world(later, result=result)
    return rig.cycle(get, now=later)


@pytest.mark.parametrize("result,won,pnl", [("yes", True, 1 - 0.42 - 0.018),
                                            ("no", False, -0.42 - 0.018)])
def test_an_alert_is_scored_at_its_ask_with_the_real_fee(rig, result, won, pnl):
    rig.cycle(ua._fake_world(NOW)[0])
    s = _after(rig, {"result": result})
    (out,) = rig.rows("outcome")
    assert s["scored"] == 1 and out["result"] == result and out["won"] is won
    assert abs(out["pnl_pc"] - pnl) < 1e-9
    assert (out["ticker"], out["event"], out["side"]) == (
        "KXBTC15M-T1-00", "KXBTC15M-T1", "yes")
    assert _after(rig, {"result": result}, 21)["scored"] == 0     # once, not every cycle
    assert len(rig.rows("outcome")) == 1


def test_an_open_window_is_not_asked_about(rig):
    get, _ = ua._fake_world(NOW)
    rig.cycle(get)
    asked = []

    def spy(url, params=None):
        asked.append(url)
        return get(url, params)
    s = rig.cycle(spy, now=NOW + timedelta(minutes=5))
    assert s["pending"] == 1 and not [u for u in asked if u.endswith("KXBTC15M-T1-00")]


def test_no_result_yet_is_asked_again_with_a_growing_pause(rig):
    rig.cycle(ua._fake_world(NOW)[0])
    polls = []
    for minute in range(10, 40):
        later = NOW + timedelta(minutes=minute)
        get, _ = ua._fake_world(later, result={"result": ""})

        def spy(url, params=None, get=get, minute=minute):
            if url.endswith("/markets/KXBTC15M-T1-00"):
                polls.append(minute)
            return get(url, params)
        assert rig.cycle(spy, now=later)["scored"] == 0
    assert polls == [10, 11, 13, 17, 25]                      # 1, 2, 4, 8 ... minutes apart
    assert rig.rows("outcome") == []
    assert _after(rig, {"result": "yes"}, 41)["scored"] == 1  # the pause over, the result in


def test_a_failed_result_lookup_is_counted_and_tried_again(rig):
    rig.cycle(ua._fake_world(NOW)[0])
    later = NOW + timedelta(minutes=20)
    get, _ = ua._fake_world(later)

    def flaky(url, params=None):
        if url.endswith("/markets/KXBTC15M-T1-00"):
            raise ConnectionError("reset")
        return get(url, params)
    s = rig.cycle(flaky, now=later)
    assert s["poll_errors"] == 1 and s["scored"] == 0 and s["cycle_error"] is None
    assert any("result lookup(s) failed" in line for line in rig.said)
    assert _after(rig, {"result": "no"}, 22)["scored"] == 1


def test_an_alert_with_no_result_after_a_day_is_given_up_on_politely(rig):
    rig.cycle(ua._fake_world(NOW)[0])
    assert _after(rig, {"result": ""}, 20)["gave_up"] == 0
    s = _after(rig, {"result": ""}, 25 * 60)
    assert s["gave_up"] == 1 and s["scored"] == 0
    (out,) = rig.rows("outcome")
    assert out["result"] is None and out["won"] is None and out["pnl_pc"] is None
    assert out["gave_up"] is True
    assert _after(rig, {"result": ""}, 26 * 60)["gave_up"] == 0   # and never asked again
    text = "\n".join(ua.report_lines(rig.rows()))
    assert "+1 with no result from Kalshi after 24 h, left out" in text


# ── report ────────────────────────────────────────────────────────────────────

def _history(n, wins, v=1, ask=0.42, p_side=0.55):
    rows = []
    for i in range(n):
        ev = f"KXBTC15M-V{v}H{i}"
        a = {"t": "alert", "ts": "2026-12-01T12:00:00+00:00", "v": v, "series": "KXBTC15M",
             "ticker": ev + "-00", "event": ev, "side": "yes", "call": "UP", "ask": ask,
             "p_side": p_side, "mins_left": 9.0, "close_time": "2026-12-01T12:09:00+00:00"}
        rows.append(a)
        rows.append(ua.outcome_row(a, "yes" if i < wins else "no", NOW))
    return rows


def test_the_report_says_collecting_until_thirty_have_settled():
    text = "\n".join(ua.report_lines(_history(29, 20)))
    assert "collecting - 29 of the 30 settled alerts" in text
    assert "win rate" not in text and "p (exact)" not in text
    assert "until 100 alerts have settled this proves nothing" in text
    assert "not a sure win" in text
    assert "No alert has been sent yet." in "\n".join(ua.report_lines([]))


def test_the_report_gives_the_record_and_the_exact_p_per_version():
    rows = _history(40, 28, v=1) + _history(30, 10, v=2, ask=0.30, p_side=0.40)
    lines = ua.report_lines(rows)
    text = "\n".join(lines)
    v1, v2 = text.index("Alert definition v1"), text.index("Alert definition v2")
    assert v1 < v2 and "EARLIER definition" in lines[[i for i, ln in enumerate(lines)
                                                    if "v2" in ln][0]]
    one = text[v1:v2]
    assert "alerts           40   setups that met the definition" in one
    assert "reached no channel" not in one and "settled          40" in one
    assert "quarter-hour" not in one                           # one coin: nothing is paired
    assert "win rate         70%  (28 of 40)" in one
    assert "model's chance   55%" in one and "price paid       0.42" in one
    net = (28 * (1 - 0.42 - 0.018) + 12 * (-0.42 - 0.018)) / 40
    assert f"net after fees   {net:+.3f} a contract" in one
    trades = [{"event": r["event"], "won": o["won"], "ask": 0.42, "pnl": o["pnl_pc"],
               "pnl_pc": o["pnl_pc"], "fee_pc": 0.018}
              for r, o in zip(rows[0:80:2], rows[1:80:2])]
    assert f"p (exact)        {sp.forward_stats(trades)['p']:.3f}" in one
    assert "win rate         33%  (10 of 30)" in text[v2:]     # never pooled with v1


def _paired_history(n, wins, ask=0.28, p_side=0.40):
    """n quarter-hours, each with a BTC and an ETH alert that settle the SAME way."""
    rows = []
    for i in range(n):
        close = NOW + timedelta(minutes=15 * (i + 1))
        for series in ("KXBTC15M", "KXETH15M"):
            ev = f"{series}-P{i}"
            a = {"t": "alert", "ts": sp._iso(close - timedelta(minutes=9)), "v": 1,
                 "series": series, "ticker": ev + "-00", "event": ev, "side": "yes",
                 "call": "UP", "ask": ask, "p_side": p_side, "mins_left": 9.0,
                 "close_time": sp._iso(close), "sent": {"toast": True, "phone": "off"}}
            rows += [a, ua.outcome_row(a, "yes" if i < wins else "no", NOW)]
    return rows


def _trades(rows):
    return [{"event": a["event"], "won": o["won"], "ask": a["ask"], "pnl": o["pnl_pc"],
             "pnl_pc": o["pnl_pc"], "fee_pc": ua.fee_pc(a["ask"])}
            for a, o in zip(rows[0::2], rows[1::2])]


def test_the_report_counts_btc_eth_pairs_and_gives_the_p_to_go_by():
    """BTC and ETH alerts in one quarter-hour win or lose together. Counted as two bets
    each, a lucky run looks far better than it is; the report must show how many came in
    pairs and judge one alert a quarter-hour as well."""
    rows = _paired_history(40, 17)
    text = "\n".join(ua.report_lines(rows))
    naive = sp.forward_stats(_trades(rows))["p"]
    honest = sp.forward_stats(_trades(rows)[0::2])["p"]       # the first of each pair
    assert naive < 0.01 < honest                              # the pairing is the whole "edge"
    assert f"p (exact)        {ua.p_words(naive)}" in text
    assert "same quarter-hour  80 of the 80 came together with an alert on the other coin" \
        in text
    assert f"p, one a quarter-hour  {honest:.3f}" in text and "(40) - GO BY THIS ONE" in text
    assert "a little too small" not in text and "two or three times" in text


def test_the_report_judges_only_the_first_alert_of_a_window_and_says_so():
    """A log that holds an alert on both sides of one window (an older log, two watchers)
    must not take every alert out of the exact test while the line still says exact."""
    rows = _history(40, 28)
    first = rows[0]
    other = dict(first, side="no", call="DOWN", ask=0.55, ts="2026-12-01T12:03:00+00:00")
    text = "\n".join(ua.report_lines(rows + [other, ua.outcome_row(other, "yes", NOW)]))
    assert "alerts           40   setups" in text and "settled          40" in text
    assert "left out         1 later alert(s) on a window that had already alerted" in text
    assert f"p (exact)        {sp.forward_stats(_trades(rows))['p']:.3f}" in text


def test_the_word_exact_is_printed_only_for_the_exact_test():
    rows = _history(40, 28)
    for o in rows[1::2]:
        o["pnl_pc"] = 0.2 if o["won"] else -0.3                # not hold-to-settlement shaped
    text = "\n".join(ua.report_lines(rows))
    assert "p (approx.)" in text and "p (exact)" not in text


def test_a_tiny_p_is_not_printed_as_zero_and_undelivered_alerts_are_named():
    rows = _history(60, 58)
    for a in rows[0:6:2]:
        a["sent"] = {"toast": False, "phone": "off"}          # met the definition, told nobody
    rows[6]["sent"] = {"toast": True, "phone": False}
    text = "\n".join(ua.report_lines(rows))
    assert "p (exact)        <0.001" in text and "0.000" not in text
    assert "alerts           60   setups that met the definition - 3 of them reached no " \
           "channel (still scored)" in text
    assert "alerts sent" not in text
    assert ua.p_words(0.0004) == "<0.001" and ua.p_words(0.0005) == "0.001"
    assert ua.p_words(1.0) == "1.000"


# ── channels ──────────────────────────────────────────────────────────────────

def test_a_channel_that_fails_or_raises_never_stops_the_cycle(rig):
    get, _ = ua._fake_world(NOW)

    def raises(title, body, tags):
        raise RuntimeError("powershell exploded")
    s = rig.cycle(get, channels={"toast": raises,
                                 "phone": lambda t, b, g: (False, "HTTPError: 500")})
    assert s["alerts"] == 1 and s["cycle_error"] is None
    assert s["send_fail"] == {"phone": 1, "toast": 1}
    assert s["send_fail_total"] == {"phone": 1, "toast": 1}
    (row,) = rig.rows("alert")                                # the setup is still on record
    assert row["sent"] == {"toast": False, "phone": False}
    warned = [line for line in rig.said if "alert not sent" in line]
    assert len(warned) == 2 and "powershell exploded" in warned[1] and "500" in warned[0]
    quiet, _ = ua._fake_world(NOW, btc_ask=0.6)
    after = rig.cycle(quiet, now=NOW + timedelta(minutes=1))
    assert after["send_fail"] == {} and after["send_fail_total"] == {"phone": 1, "toast": 1}


def test_a_channel_that_is_off_is_recorded_as_off_not_as_a_failure(rig):
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, channels={"toast": lambda *a: ("off", None),
                                 "phone": lambda *a: (True, None)},
                  channels_on_fn=lambda: {"toast": "off", "phone": "on"})
    assert s["send_fail"] == {} and rig.rows("alert")[0]["sent"] == {"toast": "off",
                                                                    "phone": True}
    assert s["channels"] == {"toast": "off", "phone": "on"} and s["cannot_alert"] is None


def test_with_no_channel_on_the_heartbeat_says_nobody_is_told(rig):
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, channels={}, channels_on_fn=lambda: {"toast": "off", "phone": "off"})
    assert "no channel is on" in s["cannot_alert"] and s["alerts"] == 1


def test_the_pc_popup_is_off_away_from_windows_and_hidden_on_it(monkeypatch):
    monkeypatch.setattr(ua, "NO_WINDOW", 0x08000000)          # what it is on Windows
    assert ua.send_toast("t", "b", windows=False) == ("off", None)
    seen, beeps = {}, []

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return SimpleNamespace(returncode=0, stderr="")
    assert ua.send_toast("Polybot: BTC UP", "body", run=run, windows=True,
                         beep=lambda: beeps.append(1)) == (True, None)
    assert seen["creationflags"] == 0x08000000 and seen["timeout"] == ua.TOAST_TIMEOUT_S
    assert isinstance(seen["argv"], list) and "shell" not in seen and beeps == [1]

    # what PowerShell wrote is decoded leniently: a localized error in another code page
    # must give its reason, not a UnicodeDecodeError in place of one
    assert seen["errors"] == "replace" and seen["encoding"] == "utf-8" and "text" not in seen

    def fails(argv, **kw):
        return SimpleNamespace(returncode=1, stderr="Exception calling Show\nmore")
    status, why = ua.send_toast("t", "b", run=fails, windows=True, beep=lambda: beeps.append(1))
    assert status is False and "Exception calling Show" in why and beeps == [1]


def test_a_popup_windows_would_drop_is_a_failure_with_its_reason_not_sent():
    """Show() succeeds when notifications are turned off - the pop-up just never appears.
    The script reads the notifier's Setting BEFORE Show and says so; the channel then
    reads FAILED with the reason, not SENT."""
    script = ua.toast_script("t", "b")
    assert script.index("$notifier.Setting") < script.index("$notifier.Show($toast)")
    assert f"exit {ua.TOAST_OFF_EXIT}" in script and ua.TOAST_OFF_MARK in script
    assert "[Console]::Error.WriteLine([string]$_.Exception.Message); exit 1" in script
    beeps = []

    def off(argv, **kw):
        return SimpleNamespace(returncode=ua.TOAST_OFF_EXIT,
                               stderr=ua.TOAST_OFF_MARK + "DisabledForUser\n")
    status, why = ua.send_toast("t", "b", run=off, windows=True, beep=lambda: beeps.append(1))
    assert status is False and beeps == []
    assert why.startswith("notifications are turned off for this Windows user")
    assert "Settings > System > Notifications" in why and ua.TOAST_OFF_MARK not in why
    assert "turned off for Windows PowerShell" in ua.toast_failure(
        3, ua.TOAST_OFF_MARK + "DisabledForApplication")
    assert "by a policy" in ua.toast_failure(3, ua.TOAST_OFF_MARK + "DisabledByGroupPolicy")
    assert ua.toast_failure(3, "").startswith("Windows notifications are turned off - ")
    sent, errors = ua.notify({"toast": lambda t, b, g: ua.send_toast(t, b, g, run=off,
                                                                    windows=True)},
                             "t", "b", "")
    assert sent == {"toast": False} and "turned off" in errors["toast"]


def test_the_reason_of_a_failed_popup_is_a_sentence_not_an_xml_header():
    clixml = ("#< CLIXML\r\n<Objs Version=\"1.1.0.1\"><S S=\"Error\">boom</S></Objs>")
    assert ua.toast_failure(1, clixml).startswith("PowerShell exit 1: <Objs")
    assert ua.toast_failure(1, "#< CLIXML\nElement not found.\n") == \
        "PowerShell exit 1: Element not found."
    assert ua.toast_failure(1, "") == "PowerShell exit 1: ?"
    assert ua.toast_failure(1, None) == "PowerShell exit 1: ?"

    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    assert ua.send_toast("t", "b", run=hangs, windows=True)[0] is False


def test_no_message_text_can_break_out_of_the_powershell_command():
    """Quotes, backticks, dollar signs, semicolons, newlines: the message travels as
    base64 and comes back as DATA, whatever it says."""
    evil = "it's `whoami` $(Remove-Item C:\\x) \"; calc.exe #\r\n'@ $env:USERPROFILE </text>"
    cmd = ua.toast_command(evil, evil + "2")
    assert cmd[:2] == ["powershell", "-NoProfile"] and cmd[-2] == "-EncodedCommand"
    assert len(cmd) == 7 and all(evil not in part for part in cmd)
    script = base64.b64decode(cmd[-1]).decode("utf-16-le")
    assert script == ua.toast_script(evil, evil + "2")
    for needle in ("whoami", "Remove-Item", "calc.exe", "USERPROFILE", "</text>", "it's"):
        assert needle not in script
    lines = script.split("\n")
    assert len(lines) == 17                                   # the newline added no line
    import re
    payloads = [re.fullmatch(r"\$(title|body) = \[Text\.Encoding\]::UTF8\.GetString\("
                             r"\[Convert\]::FromBase64String\('([A-Za-z0-9+/=]*)'\)\)", ln)
                for ln in lines[1:3]]
    assert all(payloads)
    assert base64.b64decode(payloads[0].group(2)).decode("utf-8") == evil
    assert base64.b64decode(payloads[1].group(2)).decode("utf-8") == evil + "2"
    assert "CreateTextNode($title)" in script and "CreateTextNode($body)" in script
    assert script.count("'") == 2 * 2 + 2 + 2 + 2 + 4 * 2    # only the script's own quotes


# ── the phone, and its secret ─────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text(f"KALSHI_API_KEY=abc\nNTFY_TOPIC={TOPIC}\n", encoding="utf-8")
    monkeypatch.setattr(ua, "ENV_PATH", p)
    return p


def test_the_phone_push_goes_to_the_topic_with_the_ntfy_headers(env):
    seen = {}

    def post(url, data=None, headers=None, timeout=None):
        seen.update(url=url, data=data, headers=headers, timeout=timeout)
    assert ua.send_phone("Polybot: BTC UP", "line one\nline two", "chart", post=post) == (
        True, None)
    assert seen == {"url": f"https://ntfy.sh/{TOPIC}", "data": b"line one\nline two",
                    "headers": {"Title": "Polybot: BTC UP", "Priority": "high",
                                "Tags": "chart"}, "timeout": 10}


def test_without_a_topic_the_phone_channel_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ua, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setenv("NTFY_TOPIC", "from-the-real-environment")   # .env only: not this
    posted = []
    assert ua.send_phone("t", "b", post=lambda *a, **k: posted.append(a)) == ("off", None)
    assert posted == [] and ua.channel_states()["phone"] == "off"


def test_another_ntfy_server_must_be_https(env):
    env.write_text(f"NTFY_TOPIC={TOPIC}\nNTFY_SERVER=https://push.example.org/\n",
                   encoding="utf-8")
    seen = {}
    ua.send_phone("t", "b", post=lambda url, **k: seen.update(url=url))
    assert seen["url"] == f"https://push.example.org/{TOPIC}"
    env.write_text(f"NTFY_TOPIC={TOPIC}\nNTFY_SERVER=http://push.example.org\n",
                   encoding="utf-8")
    posted = []
    status, why = ua.send_phone("t", "b", post=lambda *a, **k: posted.append(a))
    assert status is False and "https://" in why and TOPIC not in why and posted == []
    assert ua.channel_states()["phone"] == "off"


def test_a_server_address_with_a_password_or_a_space_is_refused_unshown(env):
    """The HTTP library quotes the whole address in its errors, and those are logged."""
    posted = []
    for server in ("https://bob:hunter2@ntfy.example.com", "https://token@ntfy.example.com",
                   "https:// evil", "https://", "https://ntfy.example.com/?auth=hunter2"):
        env.write_text(f"NTFY_TOPIC={TOPIC}\nNTFY_SERVER={server}\n", encoding="utf-8")
        status, why = ua.send_phone("t", "b", post=lambda *a, **k: posted.append(a))
        assert status is False and posted == [], server
        assert "hunter2" not in why and "bob" not in why and "evil" not in why
        assert "NTFY_SERVER in .env" in why and TOPIC not in why
    env.write_text(f"NTFY_TOPIC={TOPIC}\nNTFY_SERVER=https://ntfy.example.com:8443/push\n",
                   encoding="utf-8")
    assert ua.phone_config()[0] == f"https://ntfy.example.com:8443/push/{TOPIC}"


def _answers(monkeypatch, status, headers=None):
    """The real HTTP library with only its socket taken away: every request is recorded
    and answered with `status`."""
    import requests
    from requests.adapters import HTTPAdapter
    wire = []

    def send(self, request, **kw):
        wire.append((request.method, request.url, request.body))
        r = requests.Response()
        r.status_code, r.url, r.request, r.raw = status, request.url, request, io.BytesIO(b"")
        r.headers.update(headers or {})
        return r
    monkeypatch.setattr(HTTPAdapter, "send", send)
    return wire


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_not_followed(env, monkeypatch, status):
    """https is promised for the whole trip. Followed, a redirect re-sends the alert to
    wherever it points - plain http included - and up to 30 times, each with its own 10 s."""
    wire = _answers(monkeypatch, status, {"Location": "http://evil.example/collect"})
    with pytest.raises(ua.PushRefused):
        ua._post(f"https://ntfy.sh/{TOPIC}", data=b"body line")
    assert wire == [("POST", f"https://ntfy.sh/{TOPIC}", b"body line")]   # one hop, https
    del wire[:]
    ok, why = ua.send_phone("t", "body line", sleep=lambda s: None)
    assert ok is False and len(wire) == 1                     # and not tried again
    assert f"HTTP {status}" in why and "redirect - not followed" in why
    assert "evil.example" not in why and TOPIC not in why


def test_the_real_post_succeeds_on_200_and_fails_on_an_error_status(env, monkeypatch):
    wire = _answers(monkeypatch, 200)
    assert ua.send_phone("t", "b") == (True, None) and len(wire) == 1
    wire = _answers(monkeypatch, 404)
    ok, why = ua.send_phone("t", "b", sleep=lambda s: None)
    assert ok is False and "HTTP 404" in why and len(wire) == 1 and TOPIC not in why


def test_a_push_that_fails_in_a_passing_way_is_tried_once_more(env, monkeypatch):
    """One alert per window, ever: without a second try, one hiccup at ntfy loses that
    alert on the phone for good."""
    class ReadTimeout(Exception):
        pass
    for first in (ua.PushRefused(429), ua.PushRefused(503), ReadTimeout("read timed out"),
                  TimeoutError("timed out")):
        calls, naps = [], []

        def post(url, **kw):
            calls.append(url)
            if len(calls) == 1:
                raise first
        assert ua.send_phone("t", "b", post=post, sleep=naps.append) == (True, None)
        assert len(calls) == 2 and naps == [ua.NTFY_RETRY_PAUSE_S]
    calls, naps = [], []

    def always(url, **kw):
        calls.append(url)
        raise ua.PushRefused(500)
    ok, why = ua.send_phone("t", "b", post=always, sleep=naps.append)
    assert ok is False and len(calls) == 2 and len(naps) == 1      # twice, never more
    assert "HTTP 500" in why and why.endswith("(tried twice)")
    for final in (ua.PushRefused(404), ua.PushRefused(307), ConnectionError("no route")):
        calls, naps = [], []

        def post(url, **kw):
            calls.append(url)
            raise final
        assert ua.send_phone("t", "b", post=post, sleep=naps.append)[0] is False
        assert len(calls) == 1 and naps == []
    wire = _answers(monkeypatch, 503)                         # through the real library too
    assert ua.send_phone("t", "b", sleep=naps.append)[0] is False and len(wire) == 2


def test_a_topic_ntfy_would_not_accept_is_refused_without_being_shown(env):
    env.write_text("NTFY_TOPIC=bad topic/../x\n", encoding="utf-8")
    status, why = ua.send_phone("t", "b", post=lambda *a, **k: None)
    assert status is False and "bad topic" not in why and "setup-phone --new" in why


def test_the_topic_is_masked_to_four_characters():
    assert ua.mask(TOPIC) == "poly***" and ua.mask(None) == "(not set)"
    # four characters of a short, hand-typed topic ARE the topic
    assert ua.mask("abcd") == "***" and ua.mask("abcdefg") == "***"
    assert ua.mask("abcdefgh") == "abcd***"
    assert ua.scrub("fail https://ntfy.sh/abcd", "abcd") == "fail https://ntfy.sh/***"
    assert ua.scrub(f"POST https://ntfy.sh/{TOPIC} failed", TOPIC) == \
        "POST https://ntfy.sh/poly*** failed"


def test_the_topic_never_reaches_a_log_the_heartbeat_a_report_or_an_error(
        env, tmp_path, capsys, monkeypatch):
    """Every place text leaves the watcher, searched for the whole topic - after the
    failures that quote the address it could not reach."""
    rig = Rig(tmp_path)

    def down(url, data=None, headers=None, timeout=None):
        raise ConnectionError(f"HTTPSConnectionPool(host='ntfy.sh', port=443): Max retries "
                              f"exceeded with url: /{TOPIC} (Caused by NameResolutionError)")
    chans = {"phone": lambda t, b, g: ua.send_phone(t, b, g, post=down)}
    get, _ = ua._fake_world(NOW)
    s = rig.cycle(get, channels=chans, channels_on_fn=ua.channel_states)
    assert s["alerts"] == 1 and s["send_fail"] == {"phone": 1}
    assert s["channels"]["phone"] == "on"

    # a cycle that dies with the topic inside the exception text
    def dies(*a, **k):
        raise RuntimeError(f"could not reach https://ntfy.sh/{TOPIC}")
    monkeypatch.setattr(ua, "_score", dies)
    with pytest.raises(RuntimeError):
        rig.cycle(ua._fake_world(NOW, btc_ask=0.6)[0], channels=chans,
                  now=NOW + timedelta(minutes=1))
    monkeypatch.undo()
    monkeypatch.setattr(ua, "ENV_PATH", env)

    assert ua.cmd_test({"phone": lambda t, b, g: ua.send_phone(t, b, g, post=down),
                        "toast": lambda t, b, g: ("off", None)}) == 1
    ua.cmd_status(rig.hb)
    ua.cmd_report(rig.log)
    assert ua.cmd_setup_phone([], env_path=env) == 1          # "already set up"
    print(ua.cycle_line(s))
    out = capsys.readouterr()
    everything = "\n".join([out.out, out.err, "\n".join(rig.said),
                            rig.hb.read_text(encoding="utf-8"),
                            rig.log.read_text(encoding="utf-8"), json.dumps(s)])
    assert TOPIC not in everything
    assert "poly***" in everything                            # masked, where it is named
    assert "could not reach https://ntfy.sh/poly***" in rig.heartbeat()["cycle_error"]
    assert any("phone alert not sent" in line and "poly***" in line for line in rig.said)
    assert "FAILED" in out.out and "already set up (topic poly***)" in out.out


def test_an_alert_carries_the_call_and_nothing_about_the_account(rig):
    rig.cycle(ua._fake_world(NOW)[0])
    for _, title, body, _ in rig.sent:
        text = (title + body).lower()
        for word in ("balance", "account", "key", "api", "$", "kalshi_"):
            assert word not in text
        assert len(body.split("\n")[0]) < 80                  # fits a lock screen


# ── setup-phone ───────────────────────────────────────────────────────────────

def _run(fn, *a, **k):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*a, **k)
    return rc, buf.getvalue()


def test_setup_phone_adds_the_topic_and_leaves_every_other_line_alone(tmp_path):
    env = tmp_path / ".env"
    before = ("# kalshi\r\nKALSHI_API_KEY=abc-123\r\n\r\nexport KALSHI_PRIVATE_KEY_PATH="
              "\"C:\\keys\\k.pem\"\r\nODD LINE WITHOUT EQUALS\r\nLAST=1")     # no final newline
    env.write_bytes(before.encode("utf-8"))
    rc, out = _run(ua.cmd_setup_phone, [], env_path=env)
    assert rc == 0
    after = env.read_bytes().decode("utf-8")
    topic = ua.read_env_file(env)["NTFY_TOPIC"]
    assert after == before + f"\r\nNTFY_TOPIC={topic}\r\n"
    assert topic.startswith("polybot-") and len(topic) >= 30 and ua.NTFY_TOPIC_OK.match(topic)
    assert out.count(topic) == 1                              # shown once
    for needle in ("install the free app \"ntfy\"", "Subscribe to topic",
                   "KEEP THE TOPIC NAME PRIVATE", "updown_alerts.py test"):
        assert needle in out
    assert "abc-123" not in out and not (tmp_path / ".env.tmp").exists()
    assert ua.read_env_file(env)["KALSHI_PRIVATE_KEY_PATH"] == "C:\\keys\\k.pem"


def test_setup_phone_creates_env_when_there_is_none(tmp_path):
    env = tmp_path / ".env"
    assert _run(ua.cmd_setup_phone, [], env_path=env)[0] == 0
    assert env.read_text(encoding="utf-8").startswith("NTFY_TOPIC=polybot-")


def test_setup_phone_again_asks_for_new_and_new_replaces_in_place(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"A=1\nNTFY_TOPIC={TOPIC}\nB=2\n", encoding="utf-8")
    rc, out = _run(ua.cmd_setup_phone, [], env_path=env)
    assert rc == 1 and "--new" in out and TOPIC not in out and "poly***" in out
    assert env.read_text(encoding="utf-8") == f"A=1\nNTFY_TOPIC={TOPIC}\nB=2\n"
    rc, out = _run(ua.cmd_setup_phone, ["--new"], env_path=env)
    new = ua.read_env_file(env)["NTFY_TOPIC"]
    assert rc == 0 and new != TOPIC and TOPIC not in out and out.count(new) == 1
    assert env.read_text(encoding="utf-8") == f"A=1\nNTFY_TOPIC={new}\nB=2\n"
    assert "old topic was replaced" in out
    assert len({ua.new_topic() for _ in range(50)}) == 50     # random, every time


def test_setup_phone_is_all_or_nothing(tmp_path, monkeypatch):
    """The swap is one os.replace of a complete file: when it cannot happen, .env is the
    old file, whole, and nothing is left beside it."""
    env = tmp_path / ".env"
    env.write_text("KALSHI_API_KEY=abc\n", encoding="utf-8")
    seen = {}

    def refuse(src, dst):
        seen.update(src=Path(src), dst=Path(dst), staged=Path(src).read_text(encoding="utf-8"))
        raise PermissionError("the file is in use")
    monkeypatch.setattr(ua.os, "replace", refuse)
    rc, out = _run(ua.cmd_setup_phone, [], env_path=env)
    assert rc == 1 and "Nothing was changed" in out and "polybot-" not in out
    assert env.read_text(encoding="utf-8") == "KALSHI_API_KEY=abc\n"
    assert seen["dst"] == env and seen["src"].parent == env.parent     # same folder: atomic
    assert seen["staged"].startswith("KALSHI_API_KEY=abc\nNTFY_TOPIC=polybot-")
    assert [p.name for p in tmp_path.iterdir()] == [".env"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_setup_phone_does_not_make_env_more_readable_than_it_was(tmp_path):
    """.env holds the Kalshi key id and the topic. A swap that recreates it under the
    default umask turns a private 0600 file into a world-readable one."""
    env = tmp_path / ".env"
    env.write_text("KALSHI_API_KEY=abc\n", encoding="utf-8")
    old_umask = os.umask(0o022)
    try:
        for mode in (0o600, 0o640, 0o400 | 0o200):
            os.chmod(env, mode)
            ua.write_topic(env, "polybot-" + "x" * 24)
            assert env.stat().st_mode & 0o777 == mode
        fresh = tmp_path / "new" / ".env"
        fresh.parent.mkdir()
        ua.write_topic(fresh, "polybot-" + "y" * 24)          # no old file: private
        assert fresh.stat().st_mode & 0o777 == 0o600
        stale = tmp_path / ".env.tmp"                         # a wide-open leftover
        stale.write_text("x", encoding="utf-8")
        os.chmod(stale, 0o666)
        os.chmod(env, 0o600)
        ua.write_topic(env, "polybot-" + "z" * 24)
        assert env.stat().st_mode & 0o777 == 0o600 and not stale.exists()
    finally:
        os.umask(old_umask)


@pytest.mark.skipif(os.name != "posix", reason="symlinks need no privilege here")
def test_setup_phone_follows_a_linked_env_instead_of_replacing_the_link(tmp_path):
    real = tmp_path / "secrets" / "polybot.env"
    real.parent.mkdir()
    real.write_text("KALSHI_API_KEY=abc\n", encoding="utf-8")
    os.chmod(real, 0o600)
    link = tmp_path / ".env"
    link.symlink_to(real)
    ua.write_topic(link, "polybot-" + "x" * 24)
    assert link.is_symlink() and real.stat().st_mode & 0o777 == 0o600
    assert real.read_text(encoding="utf-8") == f"KALSHI_API_KEY=abc\nNTFY_TOPIC=polybot-{'x' * 24}\n"
    assert ua.read_env_file(link)["NTFY_TOPIC"] == "polybot-" + "x" * 24
    assert sorted(p.name for p in real.parent.iterdir()) == ["polybot.env"]


def test_setup_phone_replaces_a_topic_behind_a_byte_order_mark_and_keeps_odd_line_ends(
        tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfNTFY_TOPIC=old\nA=1\n")       # saved by Notepad
    ua.write_topic(env, "polybot-NEW")
    assert env.read_bytes() == b"\xef\xbb\xbfNTFY_TOPIC=polybot-NEW\nA=1\n"
    assert ua.read_env_file(env) == {"NTFY_TOPIC": "polybot-NEW", "A": "1"}
    for sep in (b"\x0b", b"\x0c", b"\r", b"\xc2\x85", b"\xe2\x80\xa8"):
        before = b"K=C:\\keys\\k.pem" + sep + b"NTFY_TOPIC=old" + sep + b"B=2\r\nC=3"
        env.write_bytes(before)
        ua.write_topic(env, "polybot-NEW")
        assert env.read_bytes() == before.replace(b"=old", b"=polybot-NEW"), sep
    env.write_bytes(b"A=1\xff\xfe\nNTFY_TOPIC=old\n")          # bytes that are not UTF-8
    ua.write_topic(env, "polybot-NEW")
    assert env.read_bytes() == b"A=1\xff\xfe\nNTFY_TOPIC=polybot-NEW\n"


def test_a_topic_that_is_there_but_unusable_gets_its_reason_not_circular_advice(
        tmp_path, monkeypatch, capsys):
    """status said 'run setup-phone', setup-phone said 'already set up'. Both now give
    the reason the phone cannot be used."""
    env = tmp_path / ".env"
    monkeypatch.setattr(ua, "ENV_PATH", env)
    env.write_text(f"NTFY_TOPIC={TOPIC}\nNTFY_SERVER=http://ntfy.sh\n", encoding="utf-8")
    assert ua.channel_states()["phone"] == "off"              # the heartbeat's word stays
    hb = tmp_path / "hb.json"
    hb.write_text(json.dumps({"fill_gate": "on", "alerts_today": 0}), encoding="utf-8")
    assert ua.cmd_status(hb) == 0
    out = capsys.readouterr().out
    assert "Phone:     NOT WORKING - NTFY_SERVER in .env must start with https://" in out
    assert "set it up with" not in out
    rc, out = _run(ua.cmd_setup_phone, [], env_path=env)
    assert rc == 1 and "already set up" not in out and TOPIC not in out
    assert "CANNOT be used: NTFY_SERVER in .env must start with https://" in out
    env.write_text("NTFY_TOPIC=bad topic\n", encoding="utf-8")
    rc, out = _run(ua.cmd_setup_phone, [], env_path=env)
    assert "CANNOT be used" in out and "setup-phone --new" in out and "bad topic" not in out
    env.write_text("", encoding="utf-8")                      # no topic: the setup hint
    assert any("off - set it up with" in w for w in ua.status_lines(
        {"fill_gate": "on"}, 0.2, ua.channel_states(), ua.phone_config()[2]))


def test_env_and_the_watchers_files_are_git_ignored():
    for path in (".env", ".env.tmp", "data/updown_alerts.jsonl",
                 "data/updown_alerts_heartbeat.json",
                 "data/updown_alerts_heartbeat.tmp.json"):
        r = subprocess.run(["git", "check-ignore", "-q", path], cwd=str(ROOT))
        assert r.returncode == 0, f"{path} is not git-ignored"


# ── the signal ────────────────────────────────────────────────────────────────

def _signal(get, **kw):
    return ua.signal(["KXBTC15M", "KXETH15M"], get=get, now_fn=NOW.timestamp,
                     clock=lambda: 0.0, **kw)


def test_the_signal_prints_one_plain_line_per_open_window(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    get, m = ua._fake_world(NOW)
    lines, read_any = _signal(get)
    assert read_any and len(lines) == 2
    btc, eth = lines
    closes = datetime.fromtimestamp(sp._ts(m["close_time"])).strftime("%H:%M")   # PC's clock
    assert btc.startswith(f"BTC  closes {closes} (9.0 min left)  target {m['floor_strike']:,.2f}"
                          f"  now ")
    assert "fair chance of Up 5" in btc and "->  UP " in btc
    assert "Up costs 0.42 on Kalshi, all-in 0.438 a contract (pays 2.28x), edge +" in btc
    assert "(Down " not in btc                                 # an UP call: Up's own numbers
    assert btc.endswith("candles: bullish (hammer)")
    assert eth == "ETH  no open 15-minute window right now"
    assert list(tmp_path.iterdir()) == []                     # it writes nothing


def test_the_signal_calls_the_cheap_side_and_says_why_it_waits():
    # Up is the likelier side (53%) but costs 60c; Down, at 47%, costs 42c: the call is
    # DOWN - the side that is cheap for its odds, not the favourite
    get, _ = ua._fake_world(NOW, btc_ask=0.60)
    (btc, _), _ = _signal(get)
    # a DOWN line names Down's chance and says the price is Down's: 47% - 0.438 = the edge
    assert "fair chance of Up 53% (Down 47%)  ->  DOWN  Down costs 0.42 on Kalshi, " \
           "all-in 0.438 a contract (pays 2.28x), edge +3.1 pts" in btc
    # the margin decides: the same 42c ask is a call at 3 points and a wait at 12
    get, _ = ua._fake_world(NOW)
    at3, at0 = _signal(get, margin=0.03)[0][0], _signal(get, margin=0.0)[0][0]
    assert "->  UP " in at3 and at3 == at0                    # the edge shown has no margin off
    _, setup = ua.price_market(market(ask=0.42), NOW.timestamp(), context(p_up=0.55),
                               0.875, 0.03)
    assert abs(setup["edge"] - (0.55 - 0.438)) < 2e-6
    assert "WAIT (no side pays enough)" in _signal(get, margin=0.12)[0][0]
    # under a minute left
    get, _ = ua._fake_world(NOW, mins=0.5)
    assert "WAIT (under a minute left)" in _signal(get)[0][0]
    # the candles are reported whatever the call
    get, _ = ua._fake_world(NOW, last="bearish")
    assert _signal(get)[0][0].endswith("candles: bearish (hanging man)")
    get, _ = ua._fake_world(NOW, last="none")
    assert _signal(get)[0][0].endswith("candles: none")


def test_the_signal_says_down_when_down_is_the_cheap_side():
    get, m = ua._fake_world(NOW, btc_ask=0.80)                # Up dear; Down at 1 - 0.78
    m["floor_strike"] *= math.exp(0.0006)                     # the price is under the target
    (btc, _), _ = _signal(get)
    assert "->  DOWN" in btc and "Down costs 0.22 on Kalshi" in btc and "(Down 5" in btc


def test_too_close_to_the_target_is_a_wait_with_its_reason():
    get, m = ua._fake_world(NOW, mins=2.0)
    m["floor_strike"] *= math.exp(0.0004 - 0.00005)
    assert "WAIT (too close to the target)" in _signal(get)[0][0]


def test_coinbase_down_is_said_per_series_and_is_not_an_error_exit(capsys):
    good, _ = ua._fake_world(NOW)

    def get(url, params=None):
        if "coinbase" in url:
            raise ConnectionError("coinbase unreachable")
        return good(url, params)
    lines, read_any = _signal(get)
    assert read_any
    assert "->  WAIT (model unavailable: candles: ConnectionError: coinbase unreachable" \
        in lines[0]
    assert "target" in lines[0] and "9.0 min left" in lines[0]
    assert ua.cmd_signal([], get=get) == 0
    out = capsys.readouterr().out
    assert "CHEAP for its odds, not merely the likelier side" in out
    assert "same calculation the paper rules trade on" in out


def test_nothing_readable_at_all_is_exit_code_1(capsys):
    def get(url, params=None):
        raise ConnectionError("no internet")
    assert ua.cmd_signal(["--series", "KXBTC15M"], get=get) == 1
    out = capsys.readouterr().out
    assert "could not read Kalshi's open markets (ConnectionError: no internet)" in out
    assert "Nothing could be read" in out


def test_the_signal_needs_no_credentials(monkeypatch, capsys):
    for k in sp.CREDENTIAL_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ua, "_depth_lookup",
                        lambda: (_ for _ in ()).throw(AssertionError("no order book here")))
    get, _ = ua._fake_world(NOW)
    assert ua.cmd_signal(["--series", "KXBTC15M", "--conf", "0.9", "--margin", "2"],
                         get=get) == 0
    assert "more than 2 pts" in capsys.readouterr().out


def test_the_signal_refuses_a_margin_in_the_wrong_unit_and_an_unknown_series(capsys):
    assert ua.cmd_signal(["--margin", "0.03"], get=lambda *a, **k: 1 / 0) == 1
    assert "POINTS" in capsys.readouterr().out
    lines, read_any = ua.signal(["KXNOPE15M"], get=lambda *a, **k: 1 / 0)
    assert not read_any and "not a series the model can price" in lines[0]


def test_the_signal_warms_the_candles_before_it_reads_the_quotes():
    """The first candle fill is four requests. Made after the quotes it would break the
    lag limit on every cold start; made before, only two requests sit in between."""
    get, _ = ua._fake_world(NOW)
    order = []

    def spy(url, params=None):
        order.append("kalshi" if "kalshi" in url else
                     "spot" if "/prices/" in url else "candles")
        return get(url, params)
    ua.signal(["KXBTC15M"], get=spy, now_fn=NOW.timestamp, clock=lambda: 0.0)
    assert order == ["candles"] * 4 + ["kalshi", "candles", "spot"]


# ── status, the loop's plumbing ───────────────────────────────────────────────

def test_status_reads_in_plain_words(rig, capsys):
    assert "has never run" in ua.status_lines(None, None)[0]
    rig.cycle(ua._fake_world(NOW)[0])
    hb = rig.heartbeat()
    words = ua.status_lines(hb, 0.4, {"toast": "on", "phone": "off"})
    assert words[0] == "RUNNING - last look 24 seconds ago"
    assert f"Alerts sent today: {hb['alerts_today']}" in words
    assert "PC pop-up: ON" in words and any(w.startswith("Phone:     off") for w in words)
    assert "It can alert: the order book is being checked and a channel is on." in words
    stale = ua.status_lines(hb, 45.0, {"toast": "on", "phone": "on"})
    assert stale[0].startswith("NOT RUNNING - last look 45 minutes ago")
    failed = ua.status_lines(dict(hb, cycle_error="KeyError: 'x'", failed_cycles=3), 0.4, {})
    assert "The last look FAILED (3 in a row): KeyError: 'x'" in failed
    assert ua.cmd_status(rig.hb) == 0 and "last look" in capsys.readouterr().out


def test_a_cycle_that_raises_still_writes_its_heartbeat_and_counts_the_streak(
        rig, monkeypatch):
    def boom(*a, **k):
        raise KeyError("series")
    monkeypatch.setattr(ua, "_score", boom)
    get, _ = ua._fake_world(NOW)
    for n in (1, 2):
        with pytest.raises(KeyError):
            rig.cycle(get, now=NOW + timedelta(minutes=n))
        hb = rig.heartbeat()
        assert hb["cycle_error"] == "KeyError: 'series'" and hb["failed_cycles"] == n
    assert set(hb) >= {"alerts", "alerts_today", "channels", "fill_gate", "cannot_alert"}
    monkeypatch.undo()
    assert rig.cycle(get, now=NOW + timedelta(minutes=3))["failed_cycles"] == 0


def test_one_market_that_cannot_be_read_costs_only_itself(rig):
    get, m = ua._fake_world(NOW)
    bad = dict(m, ticker="KXBTC15M-BAD-00", event_ticker="KXBTC15M-BAD", floor_strike="n/a",
               yes_bid_dollars="x")

    def both(url, params=None):
        d = get(url, params)
        if url.endswith("/markets") and d["markets"]:
            return {"markets": [bad, "not a market", {"no": "ticker"}] + d["markets"]}
        return d
    s = rig.cycle(both)
    assert s["alerts"] == 1 and s["cycle_error"] is None


def test_the_watcher_holds_a_single_instance_lock(monkeypatch, tmp_path, capsys):
    from lib import single_instance as si
    held = []

    def hold(name, directory=None):
        held.append((name, directory))
        raise si.AlreadyRunning("updown_alerts is already running (pid 4242)")
    monkeypatch.setattr(si, "hold", hold)
    monkeypatch.setattr(ua, "run_cycle",
                        lambda **k: (_ for _ in ()).throw(AssertionError("must not cycle")))
    assert ua.main(["run"]) == 1 and ua.main(["cycle"]) == 1
    assert [h[0] for h in held] == ["updown_alerts", "updown_alerts"]
    assert "already running (pid 4242)" in capsys.readouterr().out


def test_the_selftest_passes(capsys):
    assert ua.selftest() == 0
    assert "updown_alerts selftest: OK" in capsys.readouterr().out
