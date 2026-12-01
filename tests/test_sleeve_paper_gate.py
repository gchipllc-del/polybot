"""sleeve_paper - the fill gate does not leak (VERSION 3, owner decision A, 2026-11-25).

A candidate the gate refused for its thin book was booked 'ungated' the first time its
order-book lookup errored, and every candidate was booked ungated in a cycle where the key
file could not be read. A fill check that cannot be made now skips the candidate for that
cycle; only a trader with NO credentials configured books without a check."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import sleeve_paper as sp  # noqa: E402

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
GOOD = {"regime": "good", "mult": 1.0}


def mk(tk, ev, ya_c=3, yb_c=2):
    """A 98c NO favorite, mid-life."""
    return {"ticker": tk, "event_ticker": ev, "yes_ask": ya_c, "yes_bid": yb_c,
            "open_time": (NOW - timedelta(hours=10)).isoformat(),
            "close_time": (NOW + timedelta(hours=10)).isoformat()}


def listing(*markets):
    def get(url, params=None):
        if url.endswith("/markets"):
            return {"markets": list(markets)}
        return {"market": {"result": ""}}
    return get


@pytest.fixture
def rp(tmp_path):
    p = tmp_path / "rules.jsonl"
    sp.register([{"name": "R", "series": ["S"], "band": "any", "side": "favorite",
                  "lo": 0.97, "hi": 0.995, "contracts": 10}], p, NOW - timedelta(days=3))
    return p


def at(i):
    return NOW + timedelta(minutes=2 * i)


def opens(lp):
    return [r for r in sp._load_jsonl(lp) if r.get("t") == "open"]


def test_a_refused_strike_is_not_booked_when_its_lookup_errors(rp, tmp_path):
    """The leak: refused for depth every cycle, then ONE lookup errors - and the old
    trader booked it with depth null. Now that cycle skips it, and it is asked again."""
    lp, answers = tmp_path / "ledger.jsonl", iter([0, 0, None, 0, 50])
    get = listing(mk("S-E1-A", "S-E1"))
    seen = [sp.run_cycle(get, at(i), rp, lp, depth_fn=lambda t, s, p: next(answers),
                         regime_fn=lambda: GOOD, heartbeat=None) for i in range(5)]
    assert [(s["opened"], s["ungated"], s["depth_errors"]) for s in seen] == [
        (0, 0, 0), (0, 0, 0), (0, 0, 1), (0, 0, 0), (1, 0, 0)]
    assert [s["skipped"].get("no_depth", 0) for s in seen] == [1, 1, 0, 1, 0]
    # booked only once the book really holds the size, fill-checked, stamped VERSION 3
    [row] = opens(lp)
    assert (row["ticker"], row["depth"], row["v"]) == ("S-E1-A", 50, 3) == (
        "S-E1-A", 50, sp.VERSION)


def test_a_lookup_that_raises_is_a_depth_error_not_a_market_error(rp, tmp_path):
    lp = tmp_path / "ledger.jsonl"

    def boom(t, s, p):
        raise TimeoutError("orderbook timed out")
    s = sp.run_cycle(listing(mk("S-E1-A", "S-E1")), NOW, rp, lp, depth_fn=boom,
                     regime_fn=lambda: GOOD, heartbeat=None)
    assert (s["opened"], s["depth_errors"], s["market_errors"]) == (0, 1, 0)
    # the event is not used up: the next cycle with a readable book enters it
    s = sp.run_cycle(listing(mk("S-E1-A", "S-E1")), at(1), rp, lp,
                     depth_fn=lambda t, s, p: 10, regime_fn=lambda: GOOD, heartbeat=None)
    assert s["opened"] == 1 and opens(lp)[0]["depth"] == 10


def test_another_strike_of_the_event_can_still_be_checked_and_entered(tmp_path):
    """One bet per (event, rule): a strike skipped for a failed lookup does not take the
    event, so a strike whose book CAN be read is entered in the same cycle."""
    rp, lp = tmp_path / "rules.jsonl", tmp_path / "ledger.jsonl"
    sp.register([{"name": "R", "series": ["S"], "band": "any", "side": "favorite",
                  "lo": 0.97, "hi": 0.995, "contracts": 10}], rp, NOW - timedelta(days=3))
    get = listing(mk("S-E1-A", "S-E1"), mk("S-E1-B", "S-E1"))
    s = sp.run_cycle(get, NOW, rp, lp, depth_fn=lambda t, s, p: None if t.endswith("A") else 20,
                     regime_fn=lambda: GOOD, heartbeat=None)
    assert (s["opened"], s["depth_errors"]) == (1, 1)
    assert [r["ticker"] for r in opens(lp)] == ["S-E1-B"]


def test_credentials_configured_but_unusable_skips_every_candidate(rp, tmp_path,
                                                                   monkeypatch):
    """The second door: the key file could not be read for one cycle, so that cycle had
    no depth function at all - and with none, every candidate was admitted ungated."""
    lp = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(sp, "_default_depth_fn", lambda: None)     # cannot sign now
    get = listing(mk("S-E1-A", "S-E1"), mk("S-E2-A", "S-E2"))
    s = sp.run_cycle(get, NOW, rp, lp, regime_fn=lambda: GOOD, heartbeat=None,
                     creds_fn=lambda: True)
    assert (s["opened"], s["ungated"], s["depth_errors"], s["fill_gate"]) == (0, 0, 2, "down")
    # genuinely not configured: the one case still booked without a check, and counted
    s = sp.run_cycle(get, NOW, rp, lp, regime_fn=lambda: GOOD, heartbeat=None,
                     creds_fn=lambda: False)
    assert (s["opened"], s["ungated"], s["depth_errors"], s["fill_gate"]) == (2, 2, 0, "off")
    assert all(r["depth"] is None for r in opens(lp))


def test_configured_is_read_from_the_environment_not_from_signing(rp, tmp_path,
                                                                  monkeypatch):
    """The real default, end to end: KALSHI_API_KEY / KALSHI_PRIVATE_KEY_PATH set but the
    key file missing - the production lookup cannot be built, and nothing is booked."""
    import lib.envload
    monkeypatch.setattr(lib.envload, "load_env", lambda *a, **k: False)   # not the host's .env
    for k in sp.CREDENTIAL_VARS:
        monkeypatch.delenv(k, raising=False)
    assert sp.credentials_configured() is False
    monkeypatch.setenv("KALSHI_API_KEY", "dummy-key-id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(tmp_path / "gone.pem"))
    assert sp.credentials_configured() is True
    lp = tmp_path / "ledger.jsonl"
    s = sp.run_cycle(listing(mk("S-E1-A", "S-E1")), NOW, rp, lp, regime_fn=lambda: GOOD,
                     heartbeat=None)
    assert (s["opened"], s["ungated"], s["depth_errors"], s["fill_gate"]) == (0, 0, 1, "down")
    monkeypatch.delenv("KALSHI_API_KEY")
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH")
    s = sp.run_cycle(listing(mk("S-E1-A", "S-E1")), NOW, rp, lp, regime_fn=lambda: GOOD,
                     heartbeat=None)
    assert (s["opened"], s["ungated"], s["fill_gate"]) == (1, 1, "off")


def test_the_heartbeat_counts_depth_errors_and_their_streak(rp, tmp_path):
    """A lookup that fails EVERY time (a revoked key, a changed payload) now books nothing
    instead of everything - so the heartbeat must say so (contract 1, wave 2): depth_errors
    this cycle, depth_error_streak = cycles in a row that needed a check and made none."""
    lp, hb, state = tmp_path / "ledger.jsonl", tmp_path / "hb.json", {}
    script = [                       # (markets listed, the lookup) -> want (errors, streak)
        ([mk("S-E1-A", "S-E1")], None, (1, 1)),
        ([mk("S-E1-A", "S-E1"), mk("S-E2-A", "S-E2")], None, (2, 2)),
        ([], None, (0, 0)),                                 # no check needed: back to 0
        ([mk("S-E1-A", "S-E1")], None, (1, 1)),
        ([mk("S-E1-A", "S-E1"), mk("S-E2-A", "S-E2")], "E2", (1, 0)),   # one succeeded
    ]
    for i, (markets, ok, want) in enumerate(script):
        def depth(t, s, p, ok=ok):
            return 50 if ok and ok in t else None
        s = sp.run_cycle(listing(*markets), at(i), rp, lp, depth_fn=depth,
                         regime_fn=lambda: GOOD, heartbeat=hb, state=state)
        got = json.loads(hb.read_text(encoding="utf-8"))
        assert (got["depth_errors"], got["depth_error_streak"]) == want, i
        assert got["version"] == sp.VERSION == 3
        line = sp.cycle_line(s)
        assert ("depth_errors=" in line) == bool(want[0])
        assert ("depth_error_streak=" in line) == bool(want[1])
    # every key readers indexed before is still there
    assert {"ts", "rules", "series", "opened", "closed", "skipped", "ungated", "errors",
            "regime", "open_now", "all_failed_streak", "cycle_error"} <= set(got)


def test_a_cycle_that_raised_before_any_check_keeps_the_streak(rp, tmp_path):
    lp, state = tmp_path / "ledger.jsonl", {}
    sp.run_cycle(listing(mk("S-E1-A", "S-E1")), NOW, rp, lp, depth_fn=lambda t, s, p: None,
                 regime_fn=lambda: GOOD, heartbeat=None, state=state)

    def boom():
        raise RuntimeError("regime unreadable")
    with pytest.raises(RuntimeError):
        sp.run_cycle(listing(mk("S-E1-A", "S-E1")), at(1), rp, lp,
                     depth_fn=lambda t, s, p: None, regime_fn=boom, heartbeat=None,
                     state=state)
    assert state["last"]["depth_error_streak"] == 1 and state["last"]["depth_errors"] == 0


def test_the_run_loop_logs_skipped_fill_checks_once_a_cycle(rp, tmp_path, capsys):
    lp, log = tmp_path / "ledger.jsonl", tmp_path / "sleeve.log"
    get = listing(mk("S-E1-A", "S-E1"), mk("S-E2-A", "S-E2"))
    sp.run_cycle(get, NOW, rp, lp, depth_fn=lambda t, s, p: None, regime_fn=lambda: GOOD,
                 heartbeat=None, log=log)
    lines = [l for l in log.read_text(encoding="utf-8").splitlines() if "fill check" in l]
    assert len(lines) == 1 and "2 candidate(s) skipped" in lines[0]


def test_report_says_when_fill_checks_are_failing(tmp_path, monkeypatch, capsys):
    import lib.command_center as cc
    monkeypatch.setattr(cc, "CRYPTO_LEDGER", tmp_path / "crypto.jsonl")
    for name, file in (("RULES", "rules.jsonl"), ("LEDGER", "ledger.jsonl"),
                       ("HEARTBEAT", "hb.json")):
        monkeypatch.setattr(sp, name, tmp_path / file)
    sp.register([{"name": "R", "series": ["S"], "band": "any", "side": "favorite",
                  "lo": 0.97, "hi": 0.995, "contracts": 10}], sp.RULES, NOW - timedelta(days=3))
    state = {}
    for i in range(3):
        sp.run_cycle(listing(mk("S-E1-A", "S-E1")), at(i), sp.RULES, sp.LEDGER,
                     depth_fn=lambda t, s, p: None, regime_fn=lambda: GOOD,
                     heartbeat=sp.HEARTBEAT, state=state)
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["sleeve_paper.py", "report"])
    assert sp.main() == 0
    out = capsys.readouterr().out
    assert ("FILL CHECKS FAILING: 1 candidate(s) skipped in the last cycle because the order "
            "book could not be read; 3 cycle(s) in a row with none read.") in out
