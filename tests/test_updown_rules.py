"""sleeve_paper - the "updown" rule kind (the Up/Down fair-odds model as a forward rule).

Two promises are tested here, and the first matters more than the second:

  1. NOTHING CHANGED FOR THE RULES THAT WERE ALREADY RUNNING. The differential tests load
     the trader as it was before this rule kind existed (git, a pinned commit) and run it
     beside the current one through the same simulated world: the same requests in the
     same order, the same order-book questions, byte-identical ledger rows, the same
     heartbeat values, the same printed lines. Then again with an updown rule registered:
     what the OTHER rules do is still identical.
  2. An updown rule does what docs/UPDOWN.md says: prices with lib/updown_model, buys only
     below the model's probability by its margin after the real fee, goes through the same
     gate as every rule, exits by take-profit only at a bid the book holds, and is counted
     - never silently skipped - when its feed fails.
"""
import importlib.util
import io
import json
import math
import random
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import shadow_book  # noqa: E402
import sleeve_paper as sp  # noqa: E402
from lib import updown_model as um  # noqa: E402

# The last commit of scripts/sleeve_paper.py BEFORE the updown rule kind. Pinned, not
# "HEAD": once this change is committed, HEAD is the new code and a comparison with it
# would prove nothing.
BASELINE = "1cbdb0ce8cba944945100293b2f6fe65cf68bc0b"

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
T0 = int(NOW.timestamp())
GOOD = {"regime": "good", "mult": 1.0}
STRIKE = 100.0


# ── a small world: Kalshi listings + a fake Coinbase ──────────────────────────

BARS = sp._selftest_bars(T0)                      # hammer on the newest closed bar: +1
FLAT = sp._selftest_bars(T0, last="flat")
SIGMA, N_RET = um.sigma_from_closes(um.closes_of(BARS[-1199:]))
N_RET_ALL = N_RET                                 # what a whole first backfill gives


def spot_for(z: float, tm: float = 12.0, sigma: float = SIGMA) -> float:
    """The price that puts the model's z-score at `z` with `tm` minutes left."""
    return STRIKE * math.exp(z * sigma * math.sqrt(tm - um.AVG_OFF))


def p_up_for(z: float, tm: float = 12.0, conf: float = 0.9) -> float:
    return um.fair_up(math.log(spot_for(z, tm) / STRIKE), SIGMA, tm, conf)


def mk(tk, ya_c, yb_c, closes_min=12.0, strike=STRIKE, **kw):
    return dict({"ticker": tk, "event_ticker": tk.rsplit("-", 1)[0], "yes_ask": ya_c,
                 "yes_bid": yb_c, "floor_strike": strike, "result": "",
                 "open_time": (NOW + timedelta(minutes=closes_min - 15)).isoformat(),
                 "close_time": (NOW + timedelta(minutes=closes_min)).isoformat()}, **kw)


class World:
    """get(url, params) for Kalshi listings, Kalshi markets and Coinbase, with a log."""

    def __init__(self, book, spot, bars=BARS, results=None):
        self.book, self.spot, self.results = book, spot, results or {}
        self.bars = {p: bars for p in um.PRODUCTS.values()}
        self.log: list[str] = []
        self.fail: set[str] = set()               # "candles" / "spot" / a series name

    def coinbase(self):
        return [u for u in self.log if "coinbase.com" in u]

    def get(self, url, params=None):
        self.log.append(url if not params or "series_ticker" not in params
                        else f"{url}?series_ticker={params['series_ticker']}")
        if "coinbase.com" in url:
            if ("candles" in url and "candles" in self.fail) or (
                    "/prices/" in url and "spot" in self.fail):
                raise ConnectionError("coinbase unreachable")
            return sp._selftest_coinbase(self.bars, self.spot)(url, params)
        if url.endswith("/markets"):
            series = params["series_ticker"]
            if series in self.fail:
                raise ConnectionError("kalshi unreachable")
            return {"markets": self.book.get(series, [])}
        tk = url.rsplit("/", 1)[-1]
        return {"market": {"ticker": tk, "result": self.results.get(tk, "")}}


def register(rp, *rules, named=NOW - timedelta(days=1)):
    return sp.register(list(rules), rp, named)


def ud(name="UD", series=("KXBTC15M",), lo=11, hi=13, conf=0.9, margin=0.03, **kw):
    return sp.updown_rule(name, list(series), lo, hi, conf, margin, **kw)


def cycle(world, rp, lp, now=NOW, depth=50, state=None, **kw):
    depth_fn = depth if callable(depth) else (lambda t, s, p: depth)
    kw.setdefault("depth_fn", depth_fn)
    with redirect_stdout(io.StringIO()) as said:
        s = sp.run_cycle(world.get, now, rp, lp, regime_fn=lambda: GOOD, heartbeat=None,
                         state=state, **kw)
    s["_said"] = said.getvalue()
    return s


def rows(lp, t=None):
    return [r for r in sp._load_jsonl(lp) if t is None or r.get("t") == t]


@pytest.fixture
def paths(tmp_path):
    return tmp_path / "rules.jsonl", tmp_path / "ledger.jsonl"


# ── 1. the differential: the trader as it was, beside the trader as it is ──────

def _baseline_module(tmp_path):
    try:
        src = subprocess.run(["git", "show", f"{BASELINE}:scripts/sleeve_paper.py"],
                             cwd=ROOT, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        pytest.skip(f"git is not available to load the baseline trader: {e}")
    if src.returncode != 0:
        pytest.skip("the baseline commit is not in this checkout (a shallow clone?) - "
                    "the differential cannot run here")
    path = tmp_path / "sleeve_paper_baseline.py"
    path.write_bytes(src.stdout)
    spec = importlib.util.spec_from_file_location("sleeve_paper_baseline", path)
    mod = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved                       # its ROOT is the temp folder: undo
    assert not hasattr(mod, "updown_candidate")   # it really is the old trader
    return mod


SIM_SERIES = ("KXINX", "KXSOL15M", "KXWTI", "KXBTC15M")
SIM_CYCLES = 60
SIM_BARS = sp._selftest_bars(T0 + 60 * 150, n=1600, last="flat")
SIM_CLOSE = {b[0]: b[4] for b in SIM_BARS}


def _rng(*key):
    return random.Random("|".join(map(str, key)))


def _sim_markets(series, i):
    """The markets a series lists in cycle i. Deterministic in (series, i): both traders
    are shown the same world whatever they ask and in whatever order."""
    now = T0 + 120 * i
    out = []
    if series.endswith("15M"):                    # 15-minute windows, two strikes each
        w = (now // 900) * 900
        for k in (0, 1):
            tk = f"{series}-W{w}-{k}"
            mid = _rng("q", tk, i).randint(8, 92)
            out.append({"ticker": tk, "event_ticker": f"{series}-W{w}",
                        "yes_bid": mid - 1, "yes_ask": mid + _rng("s", tk, i).choice((1, 1, 2, 20)),
                        "floor_strike": SIM_CLOSE[w - 60] * (1 + 0.0004 * k),
                        "open_time": datetime.fromtimestamp(w, timezone.utc).isoformat(),
                        "close_time": datetime.fromtimestamp(w + 900, timezone.utc).isoformat()})
    else:                                         # hourly events, three strikes, staggered
        for h in range(-2, 3):
            start = T0 + 1800 * h + (600 if series == "KXWTI" else 0)
            if not start < now < start + 3600:
                continue
            for k in range(3):
                tk = f"{series}-E{h + 2}-{k}"
                mid = _rng("q", tk, i).choice((4, 9, 13, 50, 84, 88, 91, 97))
                out.append({"ticker": tk, "event_ticker": f"{series}-E{h + 2}",
                            "yes_bid": mid - 1, "yes_ask": mid + 1,
                            "open_time": datetime.fromtimestamp(start, timezone.utc).isoformat(),
                            "close_time": datetime.fromtimestamp(start + 3600,
                                                                 timezone.utc).isoformat()})
    if _rng("junk", series, i).random() < 0.15:
        out.insert(1, None)                       # a malformed entry: costs only itself
    if _rng("junk2", series, i).random() < 0.10:
        out.append({"event_ticker": "NO-TICKER"})
    return out


class Sim:
    """One trader's view of the simulated world, with everything it asked written down."""

    def __init__(self):
        self.i = 0
        self.requests: list[str] = []
        self.depth_calls: list[tuple] = []

    def get(self, url, params=None):
        self.requests.append(f"{url} {json.dumps(params, sort_keys=True)}")
        now = T0 + 120 * self.i
        if "coinbase.com" in url:
            if "/prices/" in url:
                return {"data": {"amount": str(SIM_CLOSE[(now // 60) * 60 - 60]
                                               * (1 + _rng("spot", self.i).uniform(-.002, .002)))}}
            lo, hi = sp._ts((params or {}).get("start")), sp._ts((params or {}).get("end"))
            sel = [b for b in SIM_BARS if b[0] <= now and (lo is None or b[0] >= lo)
                   and (hi is None or b[0] <= hi)]
            return [[t, l, h, o, c, 1.0] for (t, o, h, l, c) in reversed(sel[-300:])]
        if url.endswith("/markets"):
            series = params["series_ticker"]
            if _rng("down", series, self.i).random() < 0.08:
                raise ConnectionError(f"{series} list call failed")
            return {"markets": _sim_markets(series, self.i)}
        tk = url.rsplit("/", 1)[-1]
        if _rng("poll", tk, self.i).random() < 0.10:
            raise TimeoutError("settlement poll timed out")
        if _rng("slow", tk).random() < 0.3 and _rng("slow2", tk, self.i).random() < 0.5:
            return {"market": {"ticker": tk, "result": ""}}       # not resolved yet
        return {"market": {"ticker": tk, "result": _rng("res", tk).choice(("yes", "no"))}}

    def depth(self, tk, side, price):
        self.depth_calls.append((tk, side, price))
        pick = _rng("depth", tk, side, self.i).choice(("raise", None, 0, 4, 50, 50, 50, 200))
        if pick == "raise":
            raise RuntimeError("orderbook lookup failed")
        return pick


def _sim_registry(mod, rp, with_updown=False):
    named = NOW - timedelta(days=2)
    mod.register(mod.probe_rules(["KXINX", "KXWTI"]), rp, named)
    mod.register([{"name": "POOLED_FAV", "series": ["KXINX", "KXWTI", "KXSOL15M"],
                   "band": "any", "side": "favorite", "lo": 0.84, "hi": 0.995,
                   "contracts": 10, "source": "named"},
                  {"name": "OLD_ONE_LOT_YES", "series": "KXSOL15M", "band": "any",
                   "side": "yes", "lo": 0.05, "hi": 0.60},            # a 1-lot, as before
                  {"name": "LAST_3H", "series": ["KXWTI"], "band": "any", "side": "no",
                   "lo": 0.03, "hi": 0.20, "contracts": 10, "min_h": 0.2, "max_h": 0.8},
                  {"name": "NAMED_LATER", "series": "KXINX", "band": "any", "side": "longshot",
                   "lo": 0.01, "hi": 0.30, "contracts": 10}], rp, named)
    mod.register([{"name": "GONE", "series": "KXINX", "band": "any", "side": "yes",
                   "lo": 0.0, "hi": 1.0, "contracts": 10}], rp, named)
    mod._append(rp, [{"t": "retire", "name": "GONE", "ts": named.isoformat()}])
    if with_updown:
        sp.register([ud("UD_SOL", ("KXSOL15M",), 5, 14, 0.9, 0.02, tp_gain=0.05),
                     ud("UD_SOL_HOLD", ("KXSOL15M", "KXBTC15M"), 2, 14, 0.9, 0.0),
                     ud("UD_PAT", ("KXSOL15M",), 5, 14, 0.9, 0.02, pattern="no_conflict",
                        take_profit=0.9)], rp, named)


def _simulate(mod, rp, lp, tmp, creds=True):
    """Run SIM_CYCLES cycles of one trader. -> (sim, heartbeats, what it printed)."""
    sim, state, beats = Sim(), {}, []
    hb, log = tmp / f"{lp.stem}_hb.json", tmp / f"{lp.stem}.log"
    fixed = datetime(2026, 11, 21, tzinfo=timezone.utc)
    real_now, mod._now = mod._now, lambda: fixed     # settle() stamps the wall clock
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            for i in range(SIM_CYCLES):
                sim.i = i
                kw = dict(depth_fn=sim.depth) if creds else dict(creds_fn=lambda: False)
                if not creds:
                    mod._default_depth_fn = lambda: None
                try:
                    beats.append(mod.run_cycle(sim.get, NOW + timedelta(seconds=120 * i), rp,
                                               lp, regime_fn=lambda: GOOD, heartbeat=hb,
                                               state=state, log=log, **kw))
                except Exception as e:  # noqa: BLE001 - a failed cycle is part of the record
                    beats.append({"raised": f"{type(e).__name__}: {e}",
                                  **json.loads(hb.read_text(encoding="utf-8"))})
    finally:
        mod._now = real_now
    return sim, beats, out.getvalue()


def _same_beats(old, new):
    for a, b in zip(old, new):
        for k, v in a.items():                    # new keys may be ADDED, none may change
            if k != "took_s":
                assert b[k] == v, (k, v, b[k])
        assert list(b)[:len(a)] == list(a) or "raised" in a


@pytest.mark.parametrize("creds", [True, False])
def test_with_no_updown_rule_the_trader_is_byte_identical_to_before(tmp_path, creds):
    base = _baseline_module(tmp_path)
    rp = tmp_path / "rules.jsonl"
    _sim_registry(base, rp)
    lp_old, lp_new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    saved = sp._default_depth_fn
    try:
        old, beats_old, said_old = _simulate(base, rp, lp_old, tmp_path, creds)
        new, beats_new, said_new = _simulate(sp, rp, lp_new, tmp_path, creds)
    finally:
        sp._default_depth_fn = saved
    assert lp_old.read_bytes() == lp_new.read_bytes()
    assert old.requests == new.requests and old.depth_calls == new.depth_calls
    assert said_old == said_new
    _same_beats(beats_old, beats_new)
    assert all(b["model_errors"] == 0 and b["tp_exits"] == 0 and b["updown"] == {}
               for b in beats_new)
    assert not any("coinbase" in r for r in new.requests)
    # ... and the world was not a quiet one: the comparison covered real work
    ledger = sp._load_jsonl(lp_new)
    opened = [r for r in ledger if r["t"] == "open"]
    assert len(opened) > 25 and sum(r["t"] == "close" for r in ledger) > 15
    assert {r["contracts"] for r in opened} == {1, 10}
    assert len({r["rule"] for r in opened}) >= 4
    assert sum(b["errors"] for b in beats_new) > 3 and sum(b["poll_errors"] for b in beats_new) > 0
    assert sum(b["market_errors"] for b in beats_new) > 3
    if creds:
        assert sum(b["depth_errors"] for b in beats_new) > 10
        assert sum(b["skipped"].get("no_depth", 0) for b in beats_new) > 10
        assert all(r["depth"] is not None for r in opened)
    else:
        assert sum(b["ungated"] for b in beats_new) == len(opened)


def test_an_updown_rule_changes_nothing_the_other_rules_do(tmp_path):
    base = _baseline_module(tmp_path)
    rp_old, rp_new = tmp_path / "rules_old.jsonl", tmp_path / "rules_new.jsonl"
    _sim_registry(base, rp_old)
    _sim_registry(sp, rp_new, with_updown=True)
    lp_old, lp_new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old, _, _ = _simulate(base, rp_old, lp_old, tmp_path)
    new, beats, _ = _simulate(sp, rp_new, lp_new, tmp_path)
    mine = ("UD_SOL", "UD_SOL_HOLD", "UD_PAT")
    theirs = [json.dumps(r) for r in sp._load_jsonl(lp_new) if r["rule"] not in mine]
    assert theirs == [json.dumps(r) for r in sp._load_jsonl(lp_old)]
    # every request the old trader made, in the same order; the only additions are the
    # Coinbase feed, the series only an updown rule trades, and its own positions' polls
    ud_rows = [r for r in sp._load_jsonl(lp_new) if r["rule"] in mine]
    only_ud = {r["ticker"] for r in ud_rows} - {r["ticker"] for r in sp._load_jsonl(lp_old)}
    kept = [r for r in new.requests if "coinbase.com" not in r and "KXBTC15M" not in r
            and r.split(" ")[0].rsplit("/", 1)[-1] not in only_ud]
    assert kept == old.requests
    # the order-book questions of the other rules are the old trader's, in order: the old
    # sequence runs through the new one unbroken, and everything extra is about a market
    # of a series the updown rules trade
    extra = _not_in_order(old.depth_calls, new.depth_calls)
    assert extra is not None and extra
    assert all(tk.startswith(("KXSOL15M", "KXBTC15M")) for tk, _, _ in extra)
    # ... and the updown rules really traded in that run
    assert sum(r["t"] == "open" for r in ud_rows) > 8
    assert any(r.get("via") == "take_profit" for r in ud_rows)
    assert any(r["t"] == "close" and r.get("via") is None for r in ud_rows)
    assert sum(b["updown"].get("no_edge", 0) for b in beats) > 0
    assert sp.duplicate_closes(sp._load_jsonl(lp_new)) == {}


def _not_in_order(old: list, new: list):
    """`new` with the items of `old` taken out in order - None when `old` does not run
    through `new` in order (something the old trader asked is missing or moved)."""
    rest, i = [], 0
    for x in new:
        if i < len(old) and x == old[i]:
            i += 1
        else:
            rest.append(x)
    return rest if i == len(old) else None


def test_the_differential_would_notice_a_changed_gate(tmp_path, monkeypatch):
    """The comparison is not vacuous: one changed constant in the current trader and the
    ledgers differ."""
    base = _baseline_module(tmp_path)
    rp = tmp_path / "rules.jsonl"
    _sim_registry(base, rp)
    _simulate(base, rp, tmp_path / "old.jsonl", tmp_path)
    monkeypatch.setattr(sp, "MAX_OPEN_PER_RULE", 3)
    _simulate(sp, rp, tmp_path / "new.jsonl", tmp_path)
    assert (tmp_path / "old.jsonl").read_bytes() != (tmp_path / "new.jsonl").read_bytes()


def test_heartbeat_keeps_every_old_key_first_and_adds_the_new_ones(paths):
    rp, lp = paths
    register(rp, {"name": "R", "series": "S", "band": "any", "side": "yes", "lo": 0.1,
                  "hi": 0.9, "contracts": 10})
    s = cycle(World({"S": []}, {}), rp, lp)
    assert list(s)[:10] == ["ts", "rules", "series", "opened", "closed", "skipped",
                            "ungated", "errors", "regime", "open_now"]
    assert list(s)[10:22] == ["poll_errors", "market_errors", "all_failed_streak",
                              "series_fail_streak", "cycle_error", "failed_cycles", "took_s",
                              "bad_rules", "depth_errors", "depth_error_streak", "fill_gate",
                              "version"]
    assert {k: s[k] for k in ("model_errors", "model_error_streak", "tp_exits",
                              "tp_depth_errors", "tp_ungated", "updown")} == {
        "model_errors": 0, "model_error_streak": {}, "tp_exits": 0, "tp_depth_errors": 0,
        "tp_ungated": 0, "updown": {}}
    assert "model" not in sp.cycle_line(s) and "tp_" not in sp.cycle_line(s)


# ── 2. registry ───────────────────────────────────────────────────────────────

def test_the_registry_row_is_what_the_design_says(paths):
    rp, _ = paths
    assert register(rp, ud("UD", ("KXBTC15M", "KXETH15M"), 11, 13, 0.875, 0.03,
                           pattern="agree", take_profit=0.9)) == ["UD"]
    r = sp.active_rules(rp)["UD"]
    assert r == {"name": "UD", "kind": "updown", "series": ["KXBTC15M", "KXETH15M"],
                 "band": "any", "side": "model", "lo": 0.0, "hi": 1.0, "enter_lo": 11.0,
                 "enter_hi": 13.0, "conf": 0.875, "margin": 0.03, "min_fav": 0.0,
                 "pattern": "agree", "take_profit": 0.9, "tp_gain": None, "contracts": 10,
                 "source": "named", "thesis": "UD: Up/Down fair-odds model",
                 "model_v": um.MODEL_VERSION, "t": "rule", "named_at": r["named_at"],
                 "v": sp.VERSION}
    assert sp.rule_problem(r) is None


def test_the_price_bucket_path_never_fires_on_an_updown_row():
    r = dict(ud(), named_at=NOW.isoformat())
    for ya, yb in ((32, 30), (88, 86), (51, 49), (5, 3)):
        assert sp.candidates(mk("KXBTC15M-W-0", ya, yb), NOW.timestamp(), [r]) == []


@pytest.mark.parametrize("change, said", [
    ({"series": ["KXINX"]}, "no Coinbase product for: KXINX"),
    ({"series": ["KXBTC15M", "KXNOPE"]}, "KXNOPE"),
    ({"series": []}, "has no series"),
    ({"enter_lo": 0.5}, "enter_lo"),
    ({"enter_lo": None}, "enter_lo"),
    ({"enter_hi": 10}, "enter_hi"),
    ({"enter_hi": "x"}, "enter_hi"),
    ({"conf": 0}, "conf"),
    ({"conf": float("nan")}, "conf"),
    ({"margin": 3}, "margin"),
    ({"margin": -0.01}, "margin"),
    ({"margin": None}, "margin"),
    ({"min_fav": 60}, "min_fav"),
    ({"pattern": "bullish"}, "pattern"),
    ({"take_profit": 0.9, "tp_gain": 0.1}, "at most one"),
    ({"take_profit": 90}, "take_profit"),
    ({"take_profit": 0.995}, "take_profit"),
    ({"tp_gain": 0}, "tp_gain"),
    ({"tp_gain": True}, "tp_gain"),
    # a number written as a string (a hand edit) used to pass and then raise per market
    ({"enter_lo": "11"}, "enter_lo"),
    ({"enter_hi": "13"}, "enter_hi"),
    ({"conf": "0.9"}, "conf"),
    ({"margin": "0.03"}, "margin"),
    ({"min_fav": "0.6"}, "min_fav"),
    ({"take_profit": "0.9"}, "take_profit"),
    ({"tp_gain": "0.1"}, "tp_gain"),
    ({"conf": True}, "conf"),
    ({"contracts": 0}, "contracts"),
    ({"model_v": um.MODEL_VERSION + 1}, "model version"),
])
def test_an_unusable_updown_row_is_named(change, said):
    r = dict(ud(), named_at=NOW.isoformat(), **change)
    why = sp.rule_problem(r)
    assert why is not None and said in why, why


def test_a_usable_row_passes_at_its_limits():
    for change in ({"enter_lo": 1, "enter_hi": 1}, {"margin": 0.0}, {"take_profit": 0.99},
                   {"tp_gain": 0.01}, {"min_fav": 0.6}, {"pattern": "no_conflict"}):
        assert sp.rule_problem(dict(ud(), named_at=NOW.isoformat(), **change)) is None, change


def test_a_bad_updown_row_is_left_out_named_and_the_rest_still_trade(paths):
    rp, lp = paths
    register(rp, ud("UD_OK"), dict(ud("UD_BAD"), margin=3))
    w = World({"KXBTC15M": [mk("KXBTC15M-W1-0", 32, 30)]}, {"BTC-USD": spot_for(-1.2)})
    with pytest.raises(sp.RegistryError, match="UD_BAD has an unusable margin"):
        cycle(w, rp, lp)
    assert [r["rule"] for r in rows(lp, "open")] == ["UD_OK"]


def test_a_numeric_string_in_a_row_is_named_not_left_to_raise_per_market(paths):
    rp, lp = paths
    register(rp, ud("UD_OK"), dict(ud("UD_STR"), enter_lo="11"))
    w = World({"KXBTC15M": [mk("KXBTC15M-W1-0", 32, 30)]}, {"BTC-USD": spot_for(-1.2)})
    with pytest.raises(sp.RegistryError, match="UD_STR has an unusable enter_lo"):
        cycle(w, rp, lp)
    assert [r["rule"] for r in rows(lp, "open")] == ["UD_OK"]


# ── 3. command line ───────────────────────────────────────────────────────────

ARGS = ["--name", "UD_BTC_12", "--series", "KXBTC15M,KXETH15M", "--enter-lo", "11",
        "--enter-hi", "13", "--conf", "0.875", "--margin", "3"]


def args_with(*pairs):
    """ARGS with options replaced (or added): args_with("--margin", "0.03")."""
    out = list(ARGS)
    for k, v in zip(pairs[::2], pairs[1::2]):
        if k in out:
            out[out.index(k) + 1] = v
        else:
            out += [k, v]
    return out


def test_register_updown_round_trip(paths, capsys):
    rp, _ = paths
    assert sp.cmd_register_updown(ARGS + ["--min-fav", "60", "--pattern", "agree",
                                          "--tp-gain", "0.10", "--contracts", "5"], rp) == 0
    out = capsys.readouterr().out
    r = sp.active_rules(rp)["UD_BTC_12"]
    # POINTS on the command line, probabilities in the registry
    assert (r["margin"], r["min_fav"], r["tp_gain"], r["take_profit"]) == (0.03, 0.6, 0.1, None)
    assert (r["enter_lo"], r["enter_hi"], r["conf"], r["contracts"]) == (11.0, 13.0, 0.875, 5)
    # the crypto 15-minute series are allowed for this kind (they are excluded for probes)
    assert r["series"] == ["KXBTC15M", "KXETH15M"] and set(r["series"]) == sp.EXCLUDED_SERIES
    assert sp.rule_problem(r) is None and r["kind"] == "updown" and r["side"] == "model"
    for words in ("registered UD_BTC_12", "enter 11-13 min left", "conf 0.875",
                  "margin 3 pts", "model must give the side 60%+",
                  "candlestick signal must AGREE", "take-profit 10c above the entry price",
                  "5 contracts/order", "KXBTC15M, KXETH15M", "NOT\nindependent"):
        assert words in out, words
    assert sp.cmd_register_updown(ARGS, rp) == 1               # a name is never redefined
    assert "already registered" in capsys.readouterr().out
    assert len(sp._load_jsonl(rp)) == 1


@pytest.mark.parametrize("extra, said", [
    (["--margin", "0.03"], "POINTS"),
    (["--min-fav", "0.6"], "POINTS"),
    (["--series", "KXINX"], "series the model can price"),
    (["--take-profit", "0.9", "--tp-gain", "0.1"], "at most one"),
    (["--take-profit", "90"], "take_profit"),
    (["--enter-lo", "0.5"], "enter_lo"),
    (["--pattern", "hammer"], "pattern"),
    (["--conf", "high"], "could not be read"),
])
def test_register_updown_refuses_and_writes_nothing(paths, capsys, extra, said):
    rp, _ = paths
    assert sp.cmd_register_updown(args_with(*extra), rp) == 1
    assert said in capsys.readouterr().out and not rp.exists()


def test_register_updown_refuses_an_option_given_twice_and_a_missing_one(paths, capsys):
    """A registered rule is never edited, so which of two values was meant is not guessed."""
    rp, _ = paths
    assert sp.cmd_register_updown(ARGS + ["--margin", "5"], rp) == 1 and not rp.exists()
    assert "--margin given more than once" in capsys.readouterr().out
    assert sp.cmd_register_updown(["--name", "X"], rp) == 1
    assert sp.cmd_register_updown(ARGS[:-2], rp) == 1 and not rp.exists()
    assert capsys.readouterr().out.count("usage: register-updown") == 2


def test_main_dispatches_register_updown_and_rules_lists_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sp, "RULES", tmp_path / "rules.jsonl")
    monkeypatch.setattr(sys, "argv", ["sleeve_paper.py", "register-updown"] + ARGS
                        + ["--take-profit", "0.90"])
    assert sp.main() == 0
    register(sp.RULES, {"name": "PLAIN", "series": "S", "band": "mid", "side": "favorite",
                        "lo": 0.8, "hi": 0.95, "contracts": 10, "source": "probe"})
    capsys.readouterr()
    assert sp.cmd_rules() == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "UD_BTC_12" in ln)
    for words in ("updown", "enter 11-13 min left", "conf 0.875", "margin 3 pts",
                  "no candlestick filter", "take-profit when the bid reaches 90c", "x10",
                  "KXBTC15M,KXETH15M", "[named]"):
        assert words in line, (words, line)
    assert "favorite 0.80-0.95 mid" in next(ln for ln in out.splitlines() if "PLAIN" in ln)


# ── 4. the pick (pure) ────────────────────────────────────────────────────────

def ctx(z=-1.2, tm=12.0, pat=0, names=()):
    return {"spot": spot_for(z, tm), "sigma": SIGMA, "n_ret": N_RET, "pat_dir": pat,
            "pat_names": list(names)}


def test_fee_arithmetic_at_ten_contracts():
    """NO at 70c, 10 contracts: fee = ceil(0.07 x 10 x .70 x .30 x 100) = 15c for the
    order, 1.5c a contract; the cost the model must beat is 71.5c plus the margin."""
    assert sp.kalshi_fee(0.70, 10) == 0.15 and sp.kalshi_fee(0.32, 10) == 0.16
    verdict, (cand, extra) = sp.updown_candidate(mk("KXBTC15M-W1-0", 32, 30), T0, ud(), ctx())
    p_no = 1 - p_up_for(-1.2)
    assert verdict == "ok" and cand == {"rule": "UD", "side": "no", "price": 0.70,
                                        "band": "early", "life_frac": 0.2}
    assert extra["edge"] == round(p_no - 0.03 - (0.70 + 0.15 / 10), 6)
    assert extra["p_up"] == round(1 - p_no, 6) and extra["p_side"] == round(p_no, 6)
    assert extra["kind"] == "updown" and extra["mins_left"] == 12.0 and extra["tp"] is None
    assert (extra["conf"], extra["margin"], extra["model_v"]) == (0.9, 0.03, um.MODEL_VERSION)
    assert (extra["spot"], extra["strike"], extra["sigma"], extra["n_ret"]) == (
        spot_for(-1.2), STRIKE, SIGMA, N_RET)


def test_the_margin_is_exactly_the_line():
    """The bet is on when cost is below p - margin and off when it is not: move the
    margin a hair to either side of the edge and the verdict flips."""
    m = mk("KXBTC15M-W1-0", 32, 30)
    edge0 = (1 - p_up_for(-1.2)) - (0.70 + 0.015)              # the edge at margin 0
    assert sp.updown_candidate(m, T0, ud(margin=edge0 - 1e-9), ctx())[0] == "ok"
    assert sp.updown_candidate(m, T0, ud(margin=edge0 + 1e-9), ctx())[0] == "no_edge"
    # a 1-lot pays a whole cent of fee per contract: the same quote is dearer per contract
    one = ud(contracts=1, margin=edge0 - 0.005)
    assert sp.kalshi_fee(0.70, 1) == 0.02
    assert sp.updown_candidate(m, T0, one, ctx())[0] == "no_edge"
    assert sp.updown_candidate(m, T0, ud(margin=edge0 - 0.005), ctx())[0] == "ok"


def test_yes_is_bought_at_the_ask_and_no_at_one_minus_the_bid():
    v, (cand, extra) = sp.updown_candidate(mk("KXBTC15M-W1-0", 70, 68), T0, ud(), ctx(1.2))
    assert v == "ok" and (cand["side"], cand["price"]) == ("yes", 0.70)
    assert extra["edge"] == round(p_up_for(1.2) - 0.03 - 0.715, 6)
    v, (cand, _) = sp.updown_candidate(mk("KXBTC15M-W1-0", 32, 30), T0, ud(), ctx(-1.2))
    assert (cand["side"], cand["price"]) == ("no", 0.70)        # 1 - the 30c bid


def test_entry_window_is_inclusive_and_never_inside_the_last_minute():
    r = ud(lo=11, hi=13)
    for mins, want in ((13.0, "ok"), (11.0, "ok"), (13.01, "window"), (10.99, "window")):
        m = mk("KXBTC15M-W1-0", 32, 30, closes_min=mins)
        assert sp.updown_candidate(m, T0, r, ctx(tm=mins))[0] == want, mins
    last = ud(lo=1, hi=2)
    assert sp.updown_candidate(mk("K-W-0", 32, 30, closes_min=1.0), T0, last,
                               ctx(-2, 1.0))[0] == "ok"
    assert sp.updown_candidate(mk("K-W-0", 32, 30, closes_min=0.99), T0,
                               dict(last, enter_lo=0.5), ctx(-2, 1.0))[0] == "window"
    assert sp.updown_candidate(dict(mk("K-W-0", 32, 30), close_time=None), T0, r,
                               ctx())[0] == "window"


def test_too_close_to_call_is_no_pick():
    r = ud(lo=1, hi=13, margin=0.0)
    m = mk("K-W-0", 32, 30, closes_min=2.0)
    near = dict(ctx(), spot=STRIKE * math.exp(0.00005))
    assert sp.updown_candidate(m, T0, r, near)[0] == "too_close"
    far = dict(ctx(), spot=STRIKE * math.exp(-0.01))
    assert sp.updown_candidate(m, T0, r, far)[0] == "ok"


@pytest.mark.parametrize("quote", [(99, 1), (32, 32), (30, 32), (100, 98), (40, 20), (2, 0)])
def test_an_unformed_book_is_never_priced(quote):
    assert sp.updown_candidate(mk("K-W-0", *quote), T0, ud(), ctx())[0] == "book"


def test_a_missing_quote_is_never_priced():
    m = mk("K-W-0", 32, 30)
    assert sp.updown_candidate(dict(m, yes_ask=None), T0, ud(), ctx())[0] == "book"
    assert sp.updown_candidate(dict(m, yes_bid=None), T0, ud(), ctx())[0] == "book"


@pytest.mark.parametrize("change", [{"floor_strike": None}, {"floor_strike": 0},
                                    {"floor_strike": "abc"}, {"strike_type": "less"},
                                    {"strike_type": "between"}])
def test_a_market_without_a_usable_target_is_never_priced(change):
    assert sp.updown_candidate(dict(mk("K-W-0", 32, 30), **change), T0, ud(), ctx())[0] == "strike"
    ok = dict(mk("K-W-0", 32, 30), strike_type="greater_or_equal")
    assert sp.updown_candidate(ok, T0, ud(), ctx())[0] == "ok"


def test_min_fav_gates_the_picked_side():
    m = mk("K-W-0", 32, 30)
    p_no = 1 - p_up_for(-1.2)
    assert sp.updown_candidate(m, T0, ud(min_fav=p_no - 0.001), ctx())[0] == "ok"
    assert sp.updown_candidate(m, T0, ud(min_fav=p_no + 0.001), ctx())[0] == "min_fav"


@pytest.mark.parametrize("pattern, pat_dir, yes_bet, no_bet", [
    ("none", 0, "ok", "ok"), ("none", 1, "ok", "ok"), ("none", -1, "ok", "ok"),
    ("agree", 1, "ok", "pattern"), ("agree", -1, "pattern", "ok"),
    ("agree", 0, "pattern", "pattern"),
    ("no_conflict", 1, "ok", "pattern"), ("no_conflict", -1, "pattern", "ok"),
    ("no_conflict", 0, "ok", "ok"),
])
def test_the_candlestick_filter(pattern, pat_dir, yes_bet, no_bet):
    r = ud(pattern=pattern)
    assert sp.updown_candidate(mk("K-W-0", 70, 68), T0, r, ctx(1.2, pat=pat_dir))[0] == yes_bet
    assert sp.updown_candidate(mk("K-W-0", 32, 30), T0, r, ctx(-1.2, pat=pat_dir))[0] == no_bet


@pytest.mark.parametrize("rule_kw, ask, want", [
    ({}, 0.70, None), ({"tp_gain": 0.10}, 0.70, 0.80), ({"take_profit": 0.90}, 0.70, 0.90),
    ({"take_profit": 0.90}, 0.90, None),        # a target not above the entry: hold
    ({"take_profit": 0.90}, 0.93, None),
    ({"tp_gain": 0.10}, 0.89, 0.99), ({"tp_gain": 0.10}, 0.90, None),   # past 99c: hold
])
def test_the_take_profit_price_is_fixed_at_entry(rule_kw, ask, want):
    assert sp.tp_price(ud(**rule_kw), ask) == want


# ── 5. a cycle ────────────────────────────────────────────────────────────────

def one_market(ya=32, yb=30, z=-1.2, **kw):
    return World({"KXBTC15M": [mk("KXBTC15M-W1-0", ya, yb, **kw)]}, {"BTC-USD": spot_for(z)})


def test_an_entry_row_has_the_usual_fields_and_the_models(paths):
    rp, lp = paths
    register(rp, ud(tp_gain=0.1))
    w = one_market()
    asked = []
    s = cycle(w, rp, lp, depth=lambda t, sd, p: asked.append((t, sd, p)) or 40)
    (o,) = rows(lp)
    assert list(o)[:17] == ["rule", "side", "price", "band", "life_frac", "t", "ts", "ticker",
                            "event", "series", "contracts", "fee", "depth", "close_time",
                            "regime", "regime_mult", "v"]           # as every rule's row
    assert list(o)[17:] == ["kind", "p_up", "p_side", "edge", "sigma", "n_ret", "spot",
                            "strike", "mins_left", "pat_dir", "pat_names", "conf", "margin",
                            "model_v", "tp", "lag_s"]
    assert isinstance(o["lag_s"], float) and 0.0 <= o["lag_s"] < sp.UPDOWN_MAX_LAG_S
    assert (o["rule"], o["side"], o["price"], o["contracts"], o["fee"], o["depth"]) == (
        "UD", "no", 0.70, 10, 0.15, 40)
    assert (o["event"], o["series"], o["regime"], o["v"]) == ("KXBTC15M-W1", "KXBTC15M",
                                                              "good", sp.VERSION)
    assert o["tp"] == 0.80 and o["pat_dir"] == 1 and "hammer" in o["pat_names"]
    assert o["p_up"] == round(p_up_for(-1.2), 6) and o["sigma"] == SIGMA
    assert asked == [("KXBTC15M-W1-0", "no", 0.69)]        # a sized order: one tick inside
    assert (s["opened"], s["updown"], s["model_errors"]) == (1, {"entered": 1, "ok": 1}, 0)


def test_no_edge_enters_nothing_and_is_counted(paths):
    rp, lp = paths
    register(rp, ud())
    s = cycle(World({"KXBTC15M": [mk("KXBTC15M-W1-0", 51, 49)]}, {"BTC-USD": STRIKE}), rp, lp)
    assert rows(lp) == [] and s["updown"] == {"no_edge": 1} and s["opened"] == 0


def test_a_failed_feed_enters_nothing_and_is_counted(paths):
    rp, lp = paths
    register(rp, ud("UD_A"), ud("UD_B", margin=0.0))
    w, st = one_market(), {}
    for what, said in (("candles", "candles: ConnectionError"), ("spot", "spot: ConnectionError")):
        w.fail = {what}
        s = cycle(w, rp, lp, state=st)
        assert rows(lp) == [] and (s["opened"], s["model_errors"]) == (0, 1)
        assert s["updown"] == {"no_model": 2}               # both rules, counted
        assert s["_said"].count("[warn] updown model unavailable") == 1 and said in s["_said"]
        assert "model_errors=1" in sp.cycle_line(s)
    assert s["model_error_streak"] == {"KXBTC15M": 2}
    w.fail = set()
    s = cycle(w, rp, lp, state=st)                          # the feed is back
    assert s["opened"] == 2 and s["model_error_streak"] == {} and s["model_errors"] == 0
    assert "updown model" not in s["_said"]


@pytest.mark.parametrize("bars, why", [
    (BARS[-200:], "only 199 one-minute returns"),
    # the indicator's own warm-up, not a shorter one: 999 returns is still too few
    (BARS[-1000:], "only 999 one-minute returns (needs 1000)"),
    (BARS[-300:], "only 299 one-minute returns (needs 1000)"),
    ([(t - 600, o, h, l, c) for (t, o, h, l, c) in BARS], "candles stale"),
    ([(t, 100.0, 100.0, 100.0, 100.0) for (t, *_x) in BARS], "volatility 0"),
    ([], "no usable candle"),
])
def test_a_model_that_cannot_price_is_an_error_never_a_guess(paths, bars, why):
    rp, lp = paths
    register(rp, ud())
    w = one_market()
    w.bars = {p: bars for p in w.bars}
    s = cycle(w, rp, lp)
    assert rows(lp) == [] and s["model_errors"] == 1 and why in s["_said"], s["_said"]


def test_1000_returns_is_enough_and_is_stamped(paths):
    rp, lp = paths
    register(rp, ud())
    w = one_market()
    w.bars = {p: BARS[-1001:] for p in w.bars}
    s = cycle(w, rp, lp)
    (o,) = rows(lp)
    assert o["n_ret"] == 1000 and s["model_errors"] == 0


def test_a_backfill_answered_with_error_objects_is_never_priced(paths):
    """HTTP 200 with {"message": "Public rate limit exceeded"} for the older backfill
    pages: the cache was marked backfilled 300 bars deep, no error was counted, and the
    rule was priced off 298 returns from then on. Now nothing is entered until the
    backfill is whole, and the streak the watchdog reads counts the cycles."""
    rp, lp = paths
    register(rp, ud())
    w = one_market()
    real, broken = w.get, {"on": True}

    def get(url, params=None):
        if (broken["on"] and "candles" in url and "end" in (params or {})
                and sp._ts(params["end"]) < T0 - 300):
            w.log.append(url)
            return {"message": "Public rate limit exceeded"}
        return real(url, params)

    state = {}
    w.get = get
    for k in (1, 2, 3):
        s = cycle(w, rp, lp, state=state)
        assert rows(lp) == [] and s["model_error_streak"] == {"KXBTC15M": k}
        assert "rate limit" in s["_said"]
    broken["on"] = False
    s = cycle(w, rp, lp, state=state)
    (o,) = rows(lp)
    assert o["n_ret"] >= um.WARMUP_MIN and s["model_error_streak"] == {}


class Ticking:
    """A wall clock for state["clock"] that a fake Coinbase can make run slow."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def slow_coinbase(world, clock, seconds):
    real = world.get

    def get(url, params=None):
        if "coinbase.com" in url:
            clock.t += seconds["per_call"]
        return real(url, params)
    world.get = get


def test_a_price_that_arrives_long_after_the_quote_is_not_used(paths):
    """The quote is read first (the series' listing), the Coinbase price last. With a
    Coinbase taking 1.5 s a request on a first cycle (4 candle pages + spot) the bet was
    booked 7.5 s after its quote, at that quote. Now the lag is measured: over the limit
    nothing is entered and the cycle is counted; under it the lag is on the row."""
    rp, lp = paths
    register(rp, ud("UD_A"), ud("UD_B", margin=0.0))
    w = one_market()
    clock, pace = Ticking(), {"per_call": 1.5}
    slow_coinbase(w, clock, pace)
    state = {"clock": clock}
    s = cycle(w, rp, lp, state=state)
    assert rows(lp) == [] and s["opened"] == 0
    assert s["updown"] == {"slow": 2} and s["model_errors"] == 1
    assert s["model_error_streak"] == {"KXBTC15M": 1}
    assert "the quotes were 7.5 s old when the Coinbase price arrived (limit 5 s)" in s["_said"]
    # the cache is warm now: two requests, 3 s - inside the limit, and stamped
    s = cycle(w, rp, lp, state=state)
    assert s["updown"] == {"entered": 2, "ok": 2} and s["model_error_streak"] == {}
    assert [o["lag_s"] for o in rows(lp, "open")] == [3.0, 3.0]
    # exactly at the limit is inside it; a hair over is not
    for per_call, entered in ((2.5, 1), (2.6, 0)):
        rp2, lp2 = rp.with_name(f"r{entered}.jsonl"), lp.with_name(f"l{entered}.jsonl")
        register(rp2, ud())
        pace["per_call"] = per_call
        s = cycle(w, rp2, lp2, state=state)
        assert len(rows(lp2)) == entered, (per_call, s["updown"])


def test_the_lag_clock_is_only_read_for_a_series_with_an_updown_rule(paths):
    rp, lp = paths
    register(rp, {"name": "R", "series": "S", "band": "any", "side": "yes", "lo": 0.1,
                  "hi": 0.9, "contracts": 10})

    def never():
        raise AssertionError("a trader with no updown rule read the lag clock")
    s = cycle(World({"S": [mk("S-W1-0", 32, 30)]}, {}), rp, lp, state={"clock": never})
    assert s["opened"] == 1 and "lag_s" not in rows(lp)[0]


def test_a_candlestick_signal_is_not_read_across_a_hole_in_the_candles(paths):
    """The newest closed bar is a hammer after five falling bars (+1), and the model
    wants NO: `no_conflict` refuses. Take one of the falling minutes out of the feed and
    there is no decline to reverse - the same bars, read across the hole, were still
    called a hammer."""
    rp, lp = paths
    register(rp, ud(pattern="no_conflict"))
    s = cycle(one_market(), rp, lp)
    assert rows(lp) == [] and s["updown"] == {"pattern": 1}
    w = one_market()
    w.bars = {p: BARS[:-3] + BARS[-2:] for p in w.bars}
    s = cycle(w, rp, lp)
    (o,) = rows(lp)
    assert (o["pat_dir"], o["pat_names"], o["n_ret"]) == (0, [], N_RET_ALL - 2)


def test_a_bad_spot_is_an_error(paths):
    rp, lp = paths
    register(rp, ud())
    for bad in (0, "nan", None):
        w = one_market()
        w.spot = {"BTC-USD": bad}
        s = cycle(w, rp, lp)
        assert rows(lp) == [] and s["model_errors"] == 1 and "spot" in s["_said"]


def test_one_series_feed_failing_does_not_stop_another(paths):
    rp, lp = paths
    register(rp, ud("UD", ("KXBTC15M", "KXETH15M")))
    w = World({"KXBTC15M": [mk("KXBTC15M-W1-0", 32, 30)],
               "KXETH15M": [mk("KXETH15M-W1-0", 32, 30)]},
              {"BTC-USD": spot_for(-1.2), "ETH-USD": spot_for(-1.2)})
    w.bars["BTC-USD"] = BARS[-100:]
    s = cycle(w, rp, lp)
    assert [r["series"] for r in rows(lp)] == ["KXETH15M"]
    assert s["model_errors"] == 1 and s["model_error_streak"] == {"KXBTC15M": 1}


def test_the_feed_is_asked_only_when_a_market_is_in_the_window(paths):
    """At most two Coinbase requests a series a cycle once warm - and none at all in the
    cycles where nothing could be entered anyway."""
    rp, lp = paths
    register(rp, ud())
    w, st = one_market(closes_min=14.5), {}
    cycle(w, rp, lp, state=st)                              # 14.5 min left: not yet
    assert w.coinbase() == []
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)      # 12.5: priced
    assert len(w.coinbase()) == 5 and s["opened"] == 1      # 4 backfill pages + the spot
    assert sum("candles" in u for u in w.coinbase()) == 4
    del w.log[:]
    s = cycle(w, rp, lp, NOW + timedelta(minutes=3), state=st)      # 11.5, still in the
    assert w.coinbase() == [] and s["updown"] == {}         # window - but the event is taken
    w.book["KXBTC15M"] = [mk("KXBTC15M-W2-0", 51, 49, closes_min=18.5)]
    w.spot["BTC-USD"] = STRIKE
    w.bars["BTC-USD"] = sp._selftest_bars(T0 + 360)
    del w.log[:]
    cycle(w, rp, lp, NOW + timedelta(minutes=6), state=st)  # next window: a warm cache
    assert len(w.coinbase()) == 2
    assert [("candles" in u, "/prices/" in u) for u in w.coinbase()] == [(True, False),
                                                                         (False, True)]


def test_a_one_shot_cycle_builds_its_own_cache(paths):
    rp, lp = paths
    register(rp, ud("UD_A"))
    w = one_market()
    cycle(w, rp, lp)                                        # no state: `cycle`
    assert len(w.coinbase()) == 5


def test_two_strikes_in_one_window_only_the_best_edge_is_offered(paths):
    rp, lp = paths
    register(rp, ud())
    # same event, same target; the second strike sells NO two cents cheaper
    w = World({"KXBTC15M": [mk("KXBTC15M-W1-0", 32, 30), mk("KXBTC15M-W1-1", 34, 32),
                            mk("KXBTC15M-W1-2", 33, 31)]}, {"BTC-USD": spot_for(-1.2)})
    asked = []
    s = cycle(w, rp, lp, depth=lambda t, sd, p: asked.append(t) or 50)
    (o,) = rows(lp)
    assert o["ticker"] == "KXBTC15M-W1-1" and o["price"] == 0.68
    assert asked == ["KXBTC15M-W1-1"] and s["updown"] == {"entered": 1, "ok": 3}
    # one bet per (event, rule): the other strikes are not taken in a later cycle either
    cycle(w, rp, lp, NOW + timedelta(seconds=30))
    assert len(rows(lp)) == 1


def test_the_best_strike_refused_by_the_gate_is_not_replaced_by_a_worse_one(paths):
    rp, lp = paths
    register(rp, ud())
    w = World({"KXBTC15M": [mk("KXBTC15M-W1-0", 32, 30), mk("KXBTC15M-W1-1", 34, 32)]},
              {"BTC-USD": spot_for(-1.2)})
    s = cycle(w, rp, lp, depth=lambda t, sd, p: 0 if t.endswith("-1") else 50)
    assert rows(lp) == [] and s["skipped"] == {"no_depth": 1}


def test_updown_entries_go_through_the_same_gate(paths):
    rp, lp = paths
    register(rp, ud())
    w, st = one_market(), {}
    answers = iter([None, 9, 10])

    def depth(t, sd, p):
        return next(answers)
    s = cycle(w, rp, lp, depth=depth, state=st)             # the lookup failed: wait
    assert (s["opened"], s["depth_errors"], s["ungated"]) == (0, 1, 0)
    assert "no fill check could be made" in s["_said"]
    s = cycle(w, rp, lp, NOW + timedelta(seconds=20), depth=depth, state=st)
    assert (s["opened"], s["skipped"]) == (0, {"no_depth": 1})      # 9 < 10 contracts
    s = cycle(w, rp, lp, NOW + timedelta(seconds=40), depth=depth, state=st)
    assert s["opened"] == 1 and rows(lp)[0]["depth"] == 10


def test_updown_gate_down_and_gate_off(paths, monkeypatch):
    rp, lp = paths
    register(rp, ud())
    monkeypatch.setattr(sp, "_default_depth_fn", lambda: None)
    s = cycle(one_market(), rp, lp, depth_fn=None, creds_fn=lambda: True)
    assert (s["fill_gate"], s["opened"], s["depth_errors"]) == ("down", 0, 1)
    s = cycle(one_market(), rp, lp, depth_fn=None, creds_fn=lambda: False)
    assert (s["fill_gate"], s["opened"], s["ungated"]) == ("off", 1, 1)
    assert rows(lp)[0]["depth"] is None


def test_updown_respects_named_at_and_the_position_cap(paths, monkeypatch):
    rp, lp = paths
    register(rp, ud("UD_FUTURE"), named=NOW + timedelta(hours=1))
    w = one_market()
    assert cycle(w, rp, lp)["opened"] == 0 and w.coinbase() == []
    register(rp, ud("UD_NOW"))
    monkeypatch.setattr(sp, "MAX_OPEN_PER_RULE", 1)
    w.book["KXBTC15M"].append(mk("KXBTC15M-W9-0", 32, 30))          # a second event
    s = cycle(w, rp, lp)
    assert s["opened"] == 1 and s["skipped"] == {"open_cap": 1}


def test_a_malformed_market_costs_only_itself(paths):
    rp, lp = paths
    register(rp, ud())
    w = one_market()
    w.book["KXBTC15M"] = [None, {"ticker": "KXBTC15M-W0-0", "close_time": 5,
                                 "floor_strike": STRIKE}] + w.book["KXBTC15M"]
    s = cycle(w, rp, lp)
    assert s["opened"] == 1 and s["market_errors"] == 1     # the None, counted once


def test_an_updown_rule_and_a_plain_rule_share_a_series(paths):
    rp, lp = paths
    register(rp, ud("UD", ("KXSOL15M",)),
             {"name": "PLAIN", "series": "KXSOL15M", "band": "any", "side": "no", "lo": 0.6,
              "hi": 0.8, "contracts": 10})
    w = World({"KXSOL15M": [mk("KXSOL15M-W1-0", 32, 30)]}, {"SOL-USD": spot_for(-1.2)})
    s = cycle(w, rp, lp)
    got = {r["rule"]: r for r in rows(lp)}
    assert set(got) == {"UD", "PLAIN"} and s["opened"] == 2
    assert "kind" not in got["PLAIN"] and "tp" not in got["PLAIN"]
    assert list(got["PLAIN"]) == list(got["UD"])[:17]
    assert sum("/markets?series_ticker=KXSOL15M" in u for u in w.log) == 1


# ── 6. take-profit ────────────────────────────────────────────────────────────

BOOK = {"orderbook_fp": {"yes_dollars": [["0.1500", "40.00"], ["0.1600", "7.00"],
                                         ["0.1700", "12.00"]],
                         "no_dollars": [["0.7900", "25.00"], ["0.8000", "6.00"],
                                        ["0.8100", "11.00"]]}}


def test_the_sell_side_probe_counts_our_sides_bids_at_the_bid_or_better():
    """The sell-side algebra, on a real-shaped book: depth_fn(ticker, OTHER side,
    1 - bid - 0.01) makes liftable_depth count OUR side's
    resting bids at >= bid, and nothing one cent below."""
    # held NO, bid 81c: only the 11 contracts bid at 81c count (not the 6 at 80c)
    assert shadow_book.liftable_depth(BOOK, "yes", round(1 - 0.81 - 0.01, 4)) == 11.0
    # held NO, bid 80c: 6 + 11
    assert shadow_book.liftable_depth(BOOK, "yes", round(1 - 0.80 - 0.01, 4)) == 17.0
    # held YES, bid 17c: the 12 at 17c; bid 16c: 7 + 12
    assert shadow_book.liftable_depth(BOOK, "no", round(1 - 0.17 - 0.01, 4)) == 12.0
    assert shadow_book.liftable_depth(BOOK, "no", round(1 - 0.16 - 0.01, 4)) == 19.0
    # the naive probe (1 - bid) would have counted the level one cent BELOW the bid too
    assert shadow_book.liftable_depth(BOOK, "yes", round(1 - 0.81, 4)) == 17.0


def held_bid_cases():
    return [(("yes", 17, 19), 0.17), (("no", 17, 19), 0.81), (("yes", 0, 5), None),
            (("no", 95, 100), None), (("yes", 99, 100), 0.99), (("no", 0, 1), 0.99),
            (("yes", 20, 20), None), (("yes", 30, 20), None), (("yes", None, 19), None),
            (("no", 17, None), None)]


@pytest.mark.parametrize("case, want", held_bid_cases())
def test_held_bid(case, want):
    side, yb, ya = case
    assert sp.held_bid({"yes_bid": yb, "yes_ask": ya}, side) == want


def entered(rp, lp, st, depth=50, **rule_kw):
    """A NO position at 70c with an 80c take-profit, opened by a real cycle."""
    register(rp, ud(**dict({"tp_gain": 0.1}, **rule_kw)))
    w = one_market()
    cycle(w, rp, lp, depth=depth, state=st)
    assert [r["tp"] for r in rows(lp, "open")] == [0.80]
    return w


def test_take_profit_sells_at_the_bid_with_a_second_fee(paths):
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=21, yes_bid=19)            # NO bid 79c: not yet
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    assert (s["tp_exits"], s["closed"]) == (0, 0)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)            # NO bid 81c >= 80c
    asked = []

    def depth(t, sd, p):
        asked.append((t, sd, p))
        return shadow_book.liftable_depth(BOOK, sd, p)              # 11 bid at 81c
    s = cycle(w, rp, lp, NOW + timedelta(minutes=4), depth=depth, state=st)
    assert asked == [("KXBTC15M-W1-0", "yes", 0.18)]
    (c,) = rows(lp, "close")
    assert c == {"t": "close", "ts": (NOW + timedelta(minutes=4)).isoformat(),
                 "ticker": "KXBTC15M-W1-0", "rule": "UD", "event": "KXBTC15M-W1",
                 "series": "KXBTC15M", "side": "no", "price": 0.70, "result": None,
                 "won": True, "pnl": 0.84, "via": "take_profit", "exit_price": 0.81,
                 "exit_fee": 0.11, "exit_depth": 11.0}
    # 10 x (81c - 70c) = 1.10, less the 15c entry fee and the 11c exit fee
    assert sp.kalshi_fee(0.81, 10) == 0.11 and c["pnl"] == round(1.10 - 0.15 - 0.11, 4)
    assert (s["tp_exits"], s["closed"], s["open_now"], s["tp_ungated"]) == (1, 1, 0, 0)
    assert "tp_exits=1" in sp.cycle_line(s)


def test_a_bid_exactly_at_the_target_sells(paths):
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=20, yes_bid=18)            # NO bid 80c == tp
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    assert s["tp_exits"] == 1 and rows(lp, "close")[0]["exit_price"] == 0.80


def test_an_exit_frees_its_slot_of_the_position_cap(paths, monkeypatch):
    rp, lp = paths
    st = {}
    monkeypatch.setattr(sp, "MAX_OPEN_PER_RULE", 1)
    w = entered(rp, lp, st, lo=1, hi=14)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    w.book["KXBTC15M"].append(mk("KXBTC15M-W2-0", 32, 30, closes_min=13))
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    assert (s["tp_exits"], s["opened"], s["skipped"]) == (1, 1, {})
    assert list(sp.open_positions(rows(lp))) == [("KXBTC15M-W2-0", "UD")]


def test_a_position_sold_this_cycle_is_not_also_settled_this_cycle(paths):
    """An open row with no close_time is polled for a result every cycle. If the market
    is still listed with a bid at the target AND the poll already answers, one close row
    is written, not two."""
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    o = dict(rows(lp)[0], close_time=None)
    lp.write_text("", encoding="utf-8")
    sp._append(lp, [o])
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    w.results["KXBTC15M-W1-0"] = "no"
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    assert [c.get("via") for c in rows(lp, "close")] == ["take_profit"] and s["closed"] == 1
    assert sp.duplicate_closes(rows(lp)) == {}


def test_a_position_that_exited_is_never_settled_again(paths):
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    w.results["KXBTC15M-W1-0"] = "yes"                      # NO would have LOST at the end
    w.book["KXBTC15M"] = []
    del w.log[:]
    s = cycle(w, rp, lp, NOW + timedelta(minutes=20), state=st)
    assert s["closed"] == 0 and len(rows(lp, "close")) == 1
    assert not any(u.endswith("/markets/KXBTC15M-W1-0") for u in w.log)     # not even asked
    assert sp.open_positions(rows(lp)) == {} and sp.duplicate_closes(rows(lp)) == {}


def test_exit_and_settlement_never_both_happen_in_one_cycle(paths):
    """The market is still listed with a bid at the target AND already past its close
    with a result: it settles, as every rule does - it is not also sold."""
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    w.results["KXBTC15M-W1-0"] = "no"
    s = cycle(w, rp, lp, NOW + timedelta(minutes=13), state=st)
    (c,) = rows(lp, "close")
    assert c["result"] == "no" and "via" not in c and (s["tp_exits"], s["closed"]) == (0, 1)


@pytest.mark.parametrize("answer, counted", [
    (None, {"tp_depth_errors": 1}), ("raise", {"tp_depth_errors": 1}), (9, {"tp_depth_errors": 0}),
])
def test_no_exit_without_a_fill_check_that_passes(paths, answer, counted):
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)

    def depth(t, sd, p):
        if answer == "raise":
            raise RuntimeError("orderbook down")
        return answer
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), depth=depth, state=st)
    assert rows(lp, "close") == [] and s["tp_exits"] == 0 and s["open_now"] == 1
    assert s["tp_depth_errors"] == counted["tp_depth_errors"]
    assert ("take-profit exit(s) not made" in s["_said"]) == bool(s["tp_depth_errors"])
    assert s["updown"].get("tp_no_depth", 0) == (1 if answer == 9 else 0)
    s = cycle(w, rp, lp, NOW + timedelta(minutes=4), depth=10, state=st)    # asked again
    assert s["tp_exits"] == 1 and rows(lp, "close")[0]["exit_depth"] == 10


def test_take_profit_with_the_gate_down_waits_and_with_no_credentials_is_counted(paths,
                                                                                 monkeypatch):
    rp, lp = paths
    st = {}
    w = entered(rp, lp, st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    monkeypatch.setattr(sp, "_default_depth_fn", lambda: None)
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), depth_fn=None, creds_fn=lambda: True,
              state=st)
    assert (s["fill_gate"], s["tp_exits"], s["tp_depth_errors"]) == ("down", 0, 1)
    s = cycle(w, rp, lp, NOW + timedelta(minutes=4), depth_fn=None, creds_fn=lambda: False,
              state=st)
    assert (s["fill_gate"], s["tp_exits"], s["tp_ungated"]) == ("off", 1, 1)
    assert rows(lp, "close")[0]["exit_depth"] is None and "TP_UNGATED=1" in sp.cycle_line(s)


def test_a_yes_position_exits_on_the_yes_bid(paths):
    rp, lp = paths
    st = {}
    register(rp, ud(take_profit=0.85))
    w = one_market(70, 68, z=1.2)
    cycle(w, rp, lp, state=st)
    assert [(r["side"], r["price"], r["tp"]) for r in rows(lp)] == [("yes", 0.70, 0.85)]
    w.book["KXBTC15M"][0].update(yes_ask=88, yes_bid=86)
    asked = []
    cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st,
          depth=lambda t, sd, p: asked.append((sd, p)) or 50)
    (c,) = rows(lp, "close")
    assert asked == [("no", 0.13)] and c["exit_price"] == 0.86
    assert c["pnl"] == round(10 * 0.16 - sp.kalshi_fee(0.70, 10) - sp.kalshi_fee(0.86, 10), 4)


def test_a_rule_without_take_profit_never_exits_early(paths):
    rp, lp = paths
    st = {}
    register(rp, ud())
    w = one_market()
    cycle(w, rp, lp, state=st)
    w.book["KXBTC15M"][0].update(yes_ask=3, yes_bid=1)              # NO bid 97c
    asked = []
    s = cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st,
              depth=lambda t, sd, p: asked.append(t) or 50)
    assert s["tp_exits"] == 0 and asked == [] and rows(lp, "close") == []


def test_a_plain_rules_position_is_never_sold_early(paths):
    rp, lp = paths
    st = {}
    register(rp, {"name": "PLAIN", "series": "KXBTC15M", "band": "any", "side": "no",
                  "lo": 0.6, "hi": 0.8, "contracts": 10}, ud(tp_gain=0.1))
    w = one_market()
    cycle(w, rp, lp, state=st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    assert [c["rule"] for c in rows(lp, "close")] == ["UD"]
    assert set(k[1] for k in sp.open_positions(rows(lp))) == {"PLAIN"}


def test_a_losing_take_profit_is_not_a_win(paths):
    """A 1c gain does not cover two fees: sold, booked, and `won` is False."""
    pos = {"ticker": "T", "rule": "R", "event": "E", "series": "S", "side": "yes",
           "price": 0.50, "contracts": 10, "fee": 0.18}
    c = sp.take_profit_close(pos, 0.51, 30, NOW)
    assert c["pnl"] == round(0.10 - 0.18 - 0.18, 4) and c["won"] is False


# ── 7. scoring and the readers of the ledger ──────────────────────────────────

def tp_ledger(n=40, tp_every=2):
    """n settled NO bets at 70c for rule UD, every `tp_every`-th sold at 81c instead."""
    out = []
    for i in range(n):
        tk = f"KXBTC15M-W{i}-0"
        o = {"rule": "UD", "side": "no", "price": 0.70, "band": "early", "life_frac": 0.2,
             "t": "open", "ts": (NOW + timedelta(minutes=15 * i)).isoformat(), "ticker": tk,
             "event": f"KXBTC15M-W{i}", "series": "KXBTC15M", "contracts": 10, "fee": 0.15,
             "depth": 50, "close_time": (NOW + timedelta(minutes=15 * i + 12)).isoformat(),
             "regime": "good", "regime_mult": 1.0, "v": 3, "kind": "updown", "p_up": 0.13,
             "p_side": 0.87, "edge": 0.125, "sigma": 0.0006, "n_ret": 1198, "spot": 99.7,
             "strike": 100.0, "mins_left": 12.0, "pat_dir": 0, "pat_names": [], "conf": 0.9,
             "margin": 0.03, "model_v": 1, "tp": 0.80}
        if tp_every and i % tp_every == 0:
            c = sp.take_profit_close(o, 0.81, 50, NOW + timedelta(minutes=15 * i + 4))
        else:
            c = dict(sp.settle(o, "no" if i % 5 else "yes"),
                     ts=(NOW + timedelta(minutes=15 * i + 13)).isoformat())
        out += [o, c]
    return out


RULE = {"UD": dict(ud(tp_gain=0.1), named_at=(NOW - timedelta(days=1)).isoformat())}


def test_take_profit_rows_fall_to_the_normal_test_not_the_exact_one():
    from sleeve_scan import p_value
    ledger = tp_ledger()
    trades = sp.trades_of(ledger, RULE)["UD"]
    assert len(trades) == 40
    sold = [t for t in trades if abs(t["pnl"] - 0.84) < 1e-9]
    assert len(sold) == 20 and not any(sp._house_shaped(dict(t)) for t in sold)
    assert all(sp._house_shaped(dict(t)) for t in trades if t not in sold)
    st = sp.forward_stats(trades)
    se = (st["hi"] - st["mean"]) / 1.96
    want = p_value(st["mean"], se, [dict(t) for t in trades])
    assert st["p"] == want and st["p_neg"] == p_value(-st["mean"], se, [dict(t) for t in trades])
    # ... and that is NOT what the exact Poisson-binomial path would have said
    k = sum(not t["won"] for t in trades)
    exact = sp._pb_tails([1 - (t["ask"] + t["fee_pc"]) for t in trades], k)[0]
    assert abs(st["p"] - exact) > 1e-6
    assert st["n"] == 40 and abs(st["net"] - sum(t["pnl"] for t in trades)) < 1e-9
    # a rule whose every bet was held to settlement keeps the exact test
    held = sp.trades_of(tp_ledger(tp_every=0), RULE)["UD"]
    st = sp.forward_stats(held)
    k = sum(not t["won"] for t in held)
    assert st["p"] == sp._pb_tails([1 - (t["ask"] + t["fee_pc"]) for t in held], k)[0]


def test_the_ledger_helpers_read_the_new_rows():
    ledger = tp_ledger(6) + tp_ledger(7)[-2:-1]             # the 7th bet: still open
    assert len(sp.trades_of(ledger, RULE)["UD"]) == 6
    assert [o["ticker"] for o in sp.still_open(ledger, RULE)["UD"]] == ["KXBTC15M-W6-0"]
    assert sp.duplicate_closes(ledger) == {} and sp.take_profit_exits(ledger) == {"UD": 3}
    assert list(sp.open_positions(ledger)) == [("KXBTC15M-W6-0", "UD")]
    (res,) = sp.evaluate(ledger, RULE)
    assert res["events"] == 6 and res["open"] == 1 and res["category"] == "collecting"
    assert res["gated_share"] == 1.0 and res["by_series"] == {"KXBTC15M": (6, res["net"])}
    # a duplicated take-profit close is still one trade and is reported as a duplicate
    twice = ledger + [ledger[1]]
    assert len(sp.trades_of(twice, RULE)["UD"]) == 6 and sp.duplicate_closes(twice) == {"UD": 1}
    assert sp.take_profit_exits(twice) == {"UD": 3}


def test_report_prints_the_rule_and_says_how_take_profit_rules_are_judged(tmp_path, monkeypatch,
                                                                         capsys):
    monkeypatch.setattr(sp, "RULES", tmp_path / "rules.jsonl")
    monkeypatch.setattr(sp, "LEDGER", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(sp, "HEARTBEAT", tmp_path / "hb.json")
    monkeypatch.setattr(sp, "family_extra", lambda rows, path: [])
    register(sp.RULES, ud(tp_gain=0.1), ud("UD_HOLD"))
    sp._append(sp.LEDGER, tp_ledger())
    (tmp_path / "hb.json").write_text(json.dumps(
        {"ts": NOW.isoformat(), "open_now": 0, "regime": "good", "model_errors": 1,
         "model_error_streak": {"KXBTC15M": 4}}), encoding="utf-8")
    assert sp.cmd_report() == 0
    out = capsys.readouterr().out
    assert "take-profit: 20 of 40 closed trades were sold before settlement" in out
    assert "TAKE-PROFIT RULES (UD 20 early exits)" in out and "normal test" in out
    assert "UPDOWN MODEL UNAVAILABLE in the last cycle for 1 series (KXBTC15M 4 in a row)" in out
    # no take-profit exits, no footer
    sp.LEDGER.write_text("", encoding="utf-8")
    sp._append(sp.LEDGER, tp_ledger(tp_every=0))
    (tmp_path / "hb.json").write_text(json.dumps({"ts": NOW.isoformat()}), encoding="utf-8")
    assert sp.cmd_report() == 0
    out = capsys.readouterr().out
    assert "TAKE-PROFIT" not in out and "UPDOWN MODEL" not in out


def test_sleeve_why_reads_the_new_rows():
    import sleeve_why as sw
    bs = sw.bets(tp_ledger(), "UD")
    assert len(bs) == 40 and sum(b["won"] for b in bs) == 20 + 16
    assert abs(sum(b["pnl"] for b in bs) - sum(r["pnl"] for r in tp_ledger()
                                               if r["t"] == "close")) < 1e-9
    assert bs[0]["mins_left"] == 12 and bs[0]["side"] == "no"
    text = sw.render("UD", bs)
    # half of these were sold early: they are not "settled bets", and the settlement
    # break-even (price + fee, true only when a win pays $1) is not printed for them
    assert "40 closed bets (20 sold early by take-profit, 20 held to settlement), 4 lost" in text
    assert "NEEDED to break even" not in text and "how the bet closed" in text
    assert all(b["via"] in ("take_profit", "settlement") for b in bs)
    assert sum(b["via"] == "take_profit" for b in bs) == 20


def test_command_center_scores_the_new_rows(tmp_path, monkeypatch):
    from lib import command_center as cc
    monkeypatch.setattr(sp, "RULES", tmp_path / "rules.jsonl")
    monkeypatch.setattr(sp, "LEDGER", tmp_path / "ledger.jsonl")
    register(sp.RULES, ud(tp_gain=0.1))
    ledger = tp_ledger() + tp_ledger(41)[-2:-1]
    sp._append(sp.LEDGER, ledger)
    trades, rules, retired = cc.sleeve_trades()
    assert len(trades) == 40 and set(rules) == {"UD"} and retired == []
    assert all(t["venue"] == "sleeves" and t["era"] == "v4 gated" for t in trades)
    (row,) = cc.score_rules(trades, rules, retired, {("sleeves", "UD"): 1})
    assert row["decision"]["n"] == 40 and row["open"] == 1 and row["series"] == "KXBTC15M"
    assert row["decision"]["p"] == sp.forward_stats(sp.trades_of(ledger, rules)["UD"])["p"]
    assert row["money"]["losses"] == 4
    assert cc._open_by_rule(ledger, sp.open_positions) == {"UD": 1}


def test_diagnostics_accept_take_profit_closes_and_still_catch_a_wrong_one():
    import diagnostics as dg
    ledger = tp_ledger()
    for name, ok, detail in dg.run_sleeve_ledger(ledger):
        assert ok, (name, detail)
    bad_pnl = [dict(r, pnl=0.95) if r.get("via") else r for r in ledger]
    got = {name: ok for name, ok, _ in dg.run_sleeve_ledger(bad_pnl)}
    assert got["B2 sleeve ledger conservation"] is False
    lying = [dict(r, won=False) if r.get("via") else r for r in ledger]
    assert {n: ok for n, ok, _ in dg.run_sleeve_ledger(lying)}["C2 sleeve field identity"] is False
    with_result = [dict(r, result="no") if r.get("via") else r for r in ledger]
    assert {n: ok for n, ok, _ in
            dg.run_sleeve_ledger(with_result)}["C2 sleeve field identity"] is False
    no_exit = [dict(r, exit_price=None) if r.get("via") else r for r in ledger]
    assert {n: ok for n, ok, _ in
            dg.run_sleeve_ledger(no_exit)}["B2 sleeve ledger conservation"] is False
    # a settled close without yes/no is still a defect: the exemption is `via` only
    voided = [dict(r, result=None) if r["t"] == "close" and not r.get("via") else r
              for r in ledger]
    assert {n: ok for n, ok, _ in
            dg.run_sleeve_ledger(voided)}["C2 sleeve field identity"] is False


def test_a_real_cycles_rows_pass_the_ledger_diagnostics(paths):
    import diagnostics as dg
    rp, lp = paths
    st = {}
    register(rp, ud("UD_TP", tp_gain=0.1), ud("UD_HOLD"))
    w = one_market()
    cycle(w, rp, lp, state=st)
    w.book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
    cycle(w, rp, lp, NOW + timedelta(minutes=2), state=st)
    w.results["KXBTC15M-W1-0"] = "no"
    cycle(w, rp, lp, NOW + timedelta(minutes=13), state=st)
    assert [(c["rule"], c.get("via"), c["result"]) for c in rows(lp, "close")] == [
        ("UD_TP", "take_profit", None), ("UD_HOLD", None, "no")]
    for name, ok, detail in dg.run_sleeve_ledger(rows(lp)):
        assert ok, (name, detail)


def test_healthcheck_reads_the_new_rows():
    import healthcheck as hc
    ledger = tp_ledger(6) + tp_ledger(7)[-2:-1]
    live = hc._sleeve_live(ledger)
    assert [tk for tk, _ in live] == ["KXBTC15M-W6-0"]
    assert hc._unchecked([r for r in ledger if r["t"] == "open"]) == (0, "")


def test_selftests_pass(capsys):
    assert sp._selftest() == 0
    assert "selftest OK" in capsys.readouterr().out
