#!/usr/bin/env python3
"""sleeve_paper - forward-only paper trading across many Kalshi sleeves.

The crypto paper trader (scripts/paper_trader.py) tests rules on 15-min crypto. This does
the same, to the same standard, on every other sleeve worth watching - and nothing here
places a real order.

WHAT IT TRADES - PRE-REGISTERED RULES ONLY. Rules live in an append-only registry
(data/sleeve_rules.jsonl). Each carries a `named_at` stamp; only trades opened AFTER it
count, and a rule is never edited - it can only be retired by a later row. Two sources:
  register-probes       the favorite-longshot probe pair for each top sleeve: buy the
                        favorite at 80-95c, and its mirror, the longshot at 5-20c, in the
                        mid-life band. The most documented pricing bias in betting
                        markets, tested the same way everywhere - a small, theory-driven
                        family instead of a grid (docs/SLEEVES.md says why that matters).
  register-nominations  clean nominations from `sleeve_scan.py screen`.
A third KIND of rule, "updown" (register-updown), picks its bets differently: instead of
a price bucket it prices each 15-minute crypto "Up or Down" market with the fair-odds
model in lib/updown_model.py and buys a side only when ask + fee is below the model's
probability by the rule's margin; it may also carry a candlestick filter and a
take-profit exit. From the pick onward it is traded, gated, settled and judged exactly
like every other rule (the section "updown rules" below, and docs/UPDOWN.md).

HOW IT TRADES - the house realism, shared code where it exists:
  * enter at the ASK on the rule's side, pay the real ceil-to-cent Kalshi fee
  * the fill gate: refuse when the captured order book has no liftable size behind the
    quote (shadow_book.liftable_depth - the parser fixed 2026-09-25); a sized order needs
    its whole size AT the ask, the price it is booked at (the book's one-tick skew
    tolerance is for 1-lots only). A fill check that cannot be made - the lookup failed,
    or credentials are configured but cannot be used this cycle - skips the candidate for
    this cycle (counted: depth_errors, depth_error_streak) and it is asked about again
    next cycle (VERSION 3). Only a trader with NO credentials configured admits entries
    without a check, COUNTED as ungated, never hidden
  * ONE bet per (event, rule): every strike of an event resolves on one outcome
  * the rule's own ORDER SIZE (10 contracts for every rule registered since sizes were
    stored): Kalshi rounds the fee per order UP to the cent, so a 1-lot at 99c pays a 1c
    fee on a 1c win - a 1-lot test would judge the rounding, not the rule
  * each entry is stamped with the news regime (lib/news_regime.py) - a stamp only
  * settle only from Kalshi's own result

ONE HYPOTHESIS = ONE RULE = ONE TEST. A rule may span many series (a friend's method on
seven weather cities is one rule); splitting it per series would multiply the tests and
divide each one's sample. Pooling ASSUMES the series settle independently: each series'
event is its own bet, so series on one underlying (two S&P 500 series) must never be
pooled - a shared outcome would count twice and the exact p would be too small. `report`
and `register-rule` say so whenever a rule spans several series.

HOW IT IS JUDGED - `report`: per rule, the forward record after named_at, per EVENT and
per CONTRACT, with EXACT p-values (forward_stats: a favorite that hasn't lost yet is not
proof). Benjamini-Hochberg runs across ALL forward rules at once - the command center's
family: every sleeve rule, RETIRED ones included, and the crypto rules on fill-checked
trades - so adding sleeves never lowers the bar, and retiring one never raises another.

HOW IT RUNS - `run` loops every 120 s (the PolybotSleeves task), `cycle` is one pass.
Both hold a single-instance lock - one trader per ledger - and append what they print to
logs/sleeve_paper.log. Every cycle writes data/sleeve_paper_heartbeat.json, ALSO a cycle
that raises (`cycle_error` then holds the exception), with the failed list calls and
settlement polls counted and their streaks: alive must never read as trading. One
malformed market, ledger row or registry row costs only itself; a position more than
24 h past its close with no result is counted (`overdue`) and asked about hourly.

  py scripts/sleeve_paper.py register-probes [--top 20 | --series A,B]   # the FLB probe pair
  py scripts/sleeve_paper.py register-nominations         # after sleeve_scan screen
  py scripts/sleeve_paper.py register-rule --name F9799 --series KXHIGHNY,KXHIGHCHI \
        --side favorite --lo 0.97 --hi 0.995 --band any [--contracts 10] \
        [--min-hours 6 --max-hours 12]                    # an outside method, named now
  py scripts/sleeve_paper.py register-updown --name UD_BTC_12 --series KXBTC15M \
        --enter-lo 11 --enter-hi 13 --conf 0.875 --margin 3 [--min-fav 0] \
        [--pattern none|agree|no_conflict] [--take-profit 0.90 | --tp-gain 0.10] \
        [--contracts 10]                                  # the Up/Down model, named now
  py scripts/sleeve_paper.py run                          # loop (PolybotSleeves task)
  py scripts/sleeve_paper.py cycle                        # one pass
  py scripts/sleeve_paper.py report
  py scripts/sleeve_paper.py rules
  py scripts/sleeve_paper.py retire <NAME> [<NAME> ...] | --prefix F9799_
  py scripts/sleeve_paper.py selftest
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
DATA = Path(os.environ.get("SLEEVE_PAPER_DIR") or (ROOT / "data"))
RULES = DATA / "sleeve_rules.jsonl"
LEDGER = DATA / "paper_sleeves.jsonl"
HEARTBEAT = DATA / "sleeve_paper_heartbeat.json"
# What `run` and `cycle` print is also appended here (see _log_path): the scheduled task
# runs in a hidden window with nothing redirected, so until this file existed a warning
# was gone the moment it was printed.
LOG = Path(os.environ.get("SLEEVE_PAPER_LOG") or (ROOT / "logs" / "sleeve_paper.log"))
LOG_MAX_BYTES = 5_000_000  # past this the log rolls to <name>.1 (one old file kept)
CATALOG = Path(os.environ.get("SLEEVE_DIR") or (ROOT / "data" / "sleeves")) / "catalog.json"
SCREEN = CATALOG.parent / "screen.json"

VERSION = 3                # 2: sized orders need all n contracts AT the ask (2026-11-16)
# 3: a candidate whose fill check cannot be made (lookup failed, or credentials configured
#    but unusable this cycle) is skipped and asked about next cycle, never booked
#    ungated (owner decision A, 2026-11-25)
CONTRACTS = 1             # the size of rules (and positions) from before sizes were stored
NEW_RULE_CONTRACTS = 10   # stamped on every rule registered from now on - see contracts_of
CYCLE_S = 120
SLEEP_S = 0.35
MAX_SPREAD = 0.15
MAX_OPEN_PER_RULE = 50
OVERDUE_H = 24.0           # an open position this long past its market's close is "overdue"
OVERDUE_POLL_S = 3600      # ... and is asked about once an hour instead of every cycle,
OVERDUE_ROOM = MAX_OPEN_PER_RULE // 2   # while its rule uses fewer slots than this
# covered by scripts/paper_trader.py - never double-trade a sleeve
EXCLUDED_SERIES = {"KXBTC15M", "KXETH15M"}
LIFE_BANDS = (("early", 0.00, 0.25), ("mid", 0.25, 0.75),
              ("late", 0.75, 0.95), ("final", 0.95, 1.0001))
PROBES = (("FLB_FAV", "favorite", 0.80, 0.95,
           "favorite-longshot bias: favorites underpriced - buy the favorite at 80-95c"),
          ("FLB_LONG", "longshot", 0.05, 0.20,
           "mirror control: longshots overpriced - buying them at 5-20c should LOSE"))
MIN_EVENTS_VERDICT = 100
MIN_TESTABLE_EVENTS = 30
VERDICT_TEXT = {
    "collecting": "collecting ({n}/{need} events)",
    "edge": "EDGE - survives the forward family correction",
    "promising": "promising - significant, needs {need} events",
    "negative": "NEGATIVE (significant)",
    "positive_ns": "positive, not significant",
    "negative_ns": "negative, not significant",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _ts(iso) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


# ── prices: the FIELD NAME decides the unit, never a magnitude guess ──────────

def price(m: dict, name: str) -> float | None:
    """Kalshi serves `<name>_dollars` as dollar strings and `<name>` as integer CENTS.
    Guessing the unit from the magnitude is how a 1-cent bid once read as $1.00."""
    v = m.get(f"{name}_dollars")
    if v is not None:
        try:
            x = float(v)
            return x if math.isfinite(x) else None
        except (TypeError, ValueError):
            return None
    v = m.get(name)
    if v is None:
        return None
    try:
        x = float(v) / 100.0
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def band_of(frac: float) -> str | None:
    for name, lo, hi in LIFE_BANDS:
        if lo <= frac < hi:
            return name
    return None


def event_of(m: dict) -> str:
    ev = m.get("event_ticker")
    if ev:
        return str(ev)
    parts = str(m.get("ticker") or "").rsplit("-", 1)
    return parts[0] if len(parts) == 2 else str(m.get("ticker"))


# ── registry: append-only ─────────────────────────────────────────────────────

def _load_jsonl(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict):
                rows.append(d)
    return rows


def _append(path: Path, rows: list[dict]) -> None:
    """Append rows in ONE write, never onto a torn line: a process killed mid-append
    leaves the file without its final newline, and the next row glued to that line was
    lost with it - an entry that then never settled (lib.jsonl_io.append_lines)."""
    if not rows:
        return
    from lib.jsonl_io import append_lines
    append_lines(path, [json.dumps(r, separators=(",", ":"), default=str) for r in rows])


def active_rules(path: Path = RULES) -> dict[str, dict]:
    """name -> rule, for registered and not retired. First registration of a name wins:
    a later row with the same name can never silently redefine a rule."""
    rules: dict[str, dict] = {}
    retired: set[str] = set()
    for r in _load_jsonl(path):
        if r.get("t") == "rule" and r.get("name") and r["name"] not in rules:
            rules[r["name"]] = r
        elif r.get("t") == "retire":
            retired.add(r.get("name"))
    return {n: r for n, r in rules.items() if n not in retired}


def all_registered(path: Path = RULES) -> set[str]:
    return {r["name"] for r in _load_jsonl(path) if r.get("t") == "rule" and r.get("name")}


def registered_rules(path: Path = RULES) -> dict[str, dict]:
    """name -> rule for EVERY registered name, retired ones included (first registration
    wins, as in active_rules)."""
    rules: dict[str, dict] = {}
    for r in _load_jsonl(path):
        if r.get("t") == "rule" and r.get("name") and r["name"] not in rules:
            rules[r["name"]] = r
    return rules


class RegistryError(ValueError):
    """Active rules whose registry row cannot be traded. Raised at the END of a cycle:
    every other rule has traded and settled, and the rows are in the ledger."""


def rule_problem(r: dict) -> str | None:
    """Why this registry row cannot be traded - None for a usable one. These are exactly
    the rows candidates() and run_cycle raise on: band, side, lo, hi or named_at missing,
    or a lo / hi / min_h / max_h that is not a number. (register-rule writes none of
    these; it takes a hand edit or another writer.) An updown row must also pass
    updown_problem."""
    missing = [k for k in ("band", "side", "lo", "hi", "named_at") if k not in r]
    if missing:
        return "lacks " + ", ".join(missing)
    bad = []
    for key, default in (("lo", 0.0), ("hi", 0.0), ("min_h", 0.0), ("max_h", 1e9)):
        try:
            r.get(key, default) <= 0.5          # noqa: B015 - what candidates() compares
        except TypeError:
            bad.append(key)
    try:
        hash(r["side"])
    except TypeError:
        bad.append("side")
    try:
        series_of(r)
    except TypeError:
        bad.append("series")
    if bad:
        return "has an unusable " + ", ".join(bad)
    if r.get("kind") == "updown":
        return updown_problem(r)
    return None


def unusable_rules(rules: dict[str, dict]) -> dict[str, str]:
    """name -> why, for every rule whose registry row cannot be traded."""
    out = {}
    for name, r in sorted(rules.items()):
        why = rule_problem(r)
        if why is not None:
            out[name] = why
    return out


def series_of(rule: dict) -> list[str]:
    """The series a rule trades: one (older rules store a string) or many (a list). Either
    way it is ONE hypothesis and ONE test."""
    s = rule.get("series")
    items = s if isinstance(s, list) else [s]
    return list(dict.fromkeys(x for x in items if x))


def series_label(rule: dict) -> str:
    s = series_of(rule)
    return ",".join(s) if len(s) <= 2 else f"{s[0]} +{len(s) - 1} more"


def contracts_of(rule_or_pos: dict) -> int:
    """Order size of a rule or a position. Absent on anything from before sizes were
    stored, which traded CONTRACTS."""
    try:
        return max(1, int(rule_or_pos.get("contracts") or CONTRACTS))
    except (TypeError, ValueError):
        return CONTRACTS


def register(rules: list[dict], path: Path = RULES, now: datetime | None = None) -> list[str]:
    """Append new rules (never re-register an existing name). Returns names added."""
    now = now or _now()
    have = all_registered(path)
    new = []
    for r in rules:
        if r["name"] in have:
            continue
        new.append(dict(r, t="rule", named_at=_iso(now), v=VERSION))
        have.add(r["name"])
    _append(path, new)
    return [r["name"] for r in new]


def probe_rules(series_list: list[str]) -> list[dict]:
    out = []
    for s in series_list:
        if s in EXCLUDED_SERIES:
            continue
        for tag, side, lo, hi, thesis in PROBES:
            out.append({"name": f"{tag}_{s}", "series": s, "band": "mid", "side": side,
                        "lo": lo, "hi": hi, "contracts": NEW_RULE_CONTRACTS,
                        "source": "probe", "thesis": thesis})
    return out


def nomination_rules(screen: dict) -> list[dict]:
    out = []
    for c in screen.get("nominated") or []:
        if c.get("verdict") != "NOMINATED" or c.get("series") in EXCLUDED_SERIES:
            continue                      # phantom-risk nominations are never traded
        lo_c, hi_c = (int(x) for x in str(c["bucket"]).rstrip("c").split("-"))
        out.append({"name": f"NOM_{c['series']}_{c['band']}_{c['side']}_{c['bucket']}",
                    "series": c["series"], "band": c["band"], "side": c["side"],
                    "lo": lo_c / 100.0, "hi": hi_c / 100.0, "contracts": NEW_RULE_CONTRACTS,
                    "source": "sleeve_scan",
                    "thesis": f"scanner nomination, out-of-sample p={c.get('p_out'):.2g}"})
    return out


# ── evaluation (pure) ─────────────────────────────────────────────────────────

def candidates(m: dict, now_ts: float, rules: list[dict]) -> list[dict]:
    """Which rules fire on this open market right now. Pure."""
    o, c = _ts(m.get("open_time")), _ts(m.get("close_time"))
    if o is None or c is None or not (o < now_ts < c):
        return []
    band = band_of((now_ts - o) / (c - o))
    hours_left = (c - now_ts) / 3600.0
    yb, ya = price(m, "yes_bid"), price(m, "yes_ask")
    if band is None or yb is None or ya is None:
        return []
    if not (0.01 <= yb < ya <= 0.99 and ya - yb <= MAX_SPREAD):
        return []                          # unformed / placeholder book
    na = round(1.0 - yb, 4)               # buying NO = selling YES at the bid
    fav = ("yes", ya) if ya >= na else ("no", na)
    lng = ("no", na) if ya >= na else ("yes", ya)
    out = []
    for r in rules:
        if r["band"] not in (band, "any"):        # "any": the rule trades at any time
            continue
        if not (r.get("min_h", 0.0) <= hours_left <= r.get("max_h", 1e9)):
            continue                              # optional hours-before-close window
        side, ask = {"favorite": fav, "longshot": lng, "yes": ("yes", ya),
                     "no": ("no", na)}.get(r["side"], (None, None))
        if side is None or not (r["lo"] <= ask < r["hi"]):
            continue
        out.append({"rule": r["name"], "side": side, "price": round(ask, 4),
                    "band": band, "life_frac": round((now_ts - o) / (c - o), 3)})
    return out


def kalshi_fee(p: float, contracts: int = CONTRACTS) -> float:
    """The real fee for ONE ORDER of `contracts` at price p (ceil to the cent per order)."""
    from shadow_book import kalshi_taker_fee
    return kalshi_taker_fee(p, contracts)


def settle(pos: dict, result: str) -> dict:
    won = result == pos["side"]
    n, fee = contracts_of(pos), pos.get("fee", 0.0)
    pnl = (n * (1.0 - pos["price"]) if won else -n * pos["price"]) - fee
    return {"t": "close", "ts": _iso(_now()), "ticker": pos["ticker"], "rule": pos["rule"],
            "event": pos["event"], "series": pos["series"], "side": pos["side"],
            "price": pos["price"], "result": result, "won": won, "pnl": round(pnl, 4)}


def _key(*parts) -> tuple | None:
    """The parts as a dict key - None when one is missing or cannot be a key. A ledger
    row is whatever JSON was on the line: a row without a ticker or a rule is no
    position, and one malformed row must not stop every cycle with a KeyError."""
    if not all(parts):
        return None
    try:
        hash(parts)
    except TypeError:
        return None
    return parts


def open_positions(rows: list[dict]) -> dict[tuple, dict]:
    """(ticker, rule) -> the open row of every bet not settled yet. Rows that lack a
    ticker or a rule are skipped."""
    opened: dict[tuple, dict] = {}
    for r in rows:
        key = _key(r.get("ticker"), r.get("rule")) if r.get("t") == "open" else None
        if key is not None:
            opened[key] = r
    for r in rows:
        key = _key(r.get("ticker"), r.get("rule")) if r.get("t") == "close" else None
        if key is not None:
            opened.pop(key, None)
    return opened


# ── updown rules: the 15-minute "Up or Down" fair-odds model, as a forward rule ──
#
# kind "updown" is a second way for a rule to pick its bets. A plain rule buys a side in a
# price bucket. An updown rule prices the market itself: lib/updown_model.py turns the
# Coinbase price, the market's own target (floor_strike), the recent one-minute volatility
# and the minutes left into a probability that the window ends Up, and the rule buys a
# side only when its all-in cost (ask + fee per contract) is below that probability by the
# rule's margin. Everything AFTER the pick is the house's: the same gate, the same one bet
# per (event, rule), the same fee, the same settlement, the same report and family
# correction. docs/UPDOWN.md has the whole account.
#
# The registry row keeps side "model", band "any", lo 0, hi 1: candidates() has no entry
# for the side "model", so no price-bucket path can ever fire on it.

UPDOWN_PATTERNS = ("none", "agree", "no_conflict")
COINBASE_SPOT = "https://api.coinbase.com/v2/prices/{product}/spot"   # as stage0_collector
TP_MAX = 0.99              # no bid above 99c exists: a take-profit past it can never fire
UPDOWN_MAX_LAG_S = 5.0
"""Most seconds that may pass between ASKING Kalshi for a series' quotes and HOLDING the
Coinbase price they are judged against.

An updown entry compares two things read at different moments: the Kalshi ask (from the
series' listing, fetched first) and the Coinbase spot (fetched last, after the candles).
The model says the quote is wrong; a quote that is merely OLDER than the price says the
same thing. Measured with a Coinbase that took 1.5 s a request on a first cycle: the bet
was booked 7.5 s after its quote was read, at that quote, and stamped inside an entry
window it had already left. So the wall clock is read on both sides, and past this limit
the series enters nothing this cycle - counted (updown "slow", and a model error for the
watchdog's streak), said once in the log, tried again next cycle. A warm cycle makes
three requests in this span and takes about a second; five is slow by a wide margin.
The measured lag is stamped on every entry as `lag_s`, so the forward record can be cut
by it. (The cycle clock itself - `now`, taken once when the cycle starts and used for
minutes-left - is not corrected: series are listed one after another, so a late series'
minutes-left is overstated by however long the earlier ones took. docs/UPDOWN.md.)"""


def _um():
    """lib/updown_model, imported when an updown rule first needs it - a trader with no
    updown rule never loads it."""
    from lib import updown_model
    return updown_model


def _real(x) -> float | None:
    """x as a float when it IS a finite number, else None. A numeric STRING is refused:
    "11" in a hand-edited registry row passed a float() check and then raised on every
    market ('<=' between str and float), so the rule traded nothing and was never named
    as unusable."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _f(x) -> float | None:
    """A finite float or None (bool refused: True is not a number here)."""
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def updown_rule(name: str, series: list[str], enter_lo: float, enter_hi: float,
                conf: float, margin: float, min_fav: float = 0.0, pattern: str = "none",
                take_profit: float | None = None, tp_gain: float | None = None,
                contracts: int = NEW_RULE_CONTRACTS, thesis: str | None = None) -> dict:
    """The registry row of an updown rule (register() adds t, named_at and v). margin and
    min_fav are PROBABILITIES here (0.03 = 3 points); the command line takes points.

      enter_lo, enter_hi  the entry window, in minutes left by the cycle clock, both ends
                          included. The trader looks every 120 s, so a window should be
                          at least 2 minutes wide to be seen once in every market.
      conf                the model's shrink toward 50% (the author: 0.95 on BNB, "around
                          0.85-0.9" on BTC and ETH)
      margin              how far below the model's probability the all-in cost must be
      min_fav             only take a side the model gives at least this (0 = off)
      pattern             "none" | "agree" (a candlestick signal in the bet's direction is
                          required) | "no_conflict" (one against it forbids the bet)
      take_profit         sell when the held side's bid reaches this PRICE, or
      tp_gain             ... reaches the entry price plus this. At most one of the two;
                          neither = hold to settlement like every other rule.
    model_v pins the rule to the model arithmetic it was named under."""
    return {"name": name, "kind": "updown", "series": list(dict.fromkeys(series)),
            "band": "any", "side": "model", "lo": 0.0, "hi": 1.0,
            "enter_lo": float(enter_lo), "enter_hi": float(enter_hi),
            "conf": float(conf), "margin": float(margin), "min_fav": float(min_fav),
            "pattern": pattern,
            "take_profit": None if take_profit is None else float(take_profit),
            "tp_gain": None if tp_gain is None else float(tp_gain),
            "contracts": int(contracts), "source": "named",
            "thesis": thesis or f"{name}: Up/Down fair-odds model",
            "model_v": _um().MODEL_VERSION}


def updown_problem(r: dict) -> str | None:
    """Why an updown registry row cannot be traded - None for a usable one. Checked
    before every cycle (rule_problem), so a hand-edited or half-written row is named and
    left out instead of pricing markets with a missing margin. A row registered under
    another MODEL_VERSION is unusable too: the arithmetic it was named for is gone, and
    trading it on the new one would mix two hypotheses in one record. Every number must
    BE a number (_real): register-updown always writes floats, so a string is a hand
    edit, and it is named here rather than left to raise on each market."""
    um = _um()
    series = series_of(r)
    unknown = [x for x in series if not isinstance(x, str) or x not in um.PRODUCTS]
    if not series or unknown:
        return ("has no series" if not series else
                "names series the model has no Coinbase product for: "
                + ", ".join(map(str, unknown)))
    bad = []
    lo, hi = _real(r.get("enter_lo")), _real(r.get("enter_hi"))
    if lo is None or lo < 1:
        bad.append("enter_lo (must be a number >= 1: the model makes no pick in the last "
                   "minute)")
    if hi is None or (lo is not None and hi < lo):
        bad.append("enter_hi")
    conf, margin = _real(r.get("conf")), _real(r.get("margin"))
    if conf is None or not 0 < conf <= 2:
        bad.append("conf")
    if margin is None or not 0 <= margin < 0.5:
        bad.append("margin (a probability: 0.03 = 3 points)")
    fav = _real(r.get("min_fav", 0.0))
    if fav is None or not 0 <= fav < 1:
        bad.append("min_fav")
    if r.get("pattern", "none") not in UPDOWN_PATTERNS:
        bad.append("pattern")
    tp, gain = r.get("take_profit"), r.get("tp_gain")
    if tp is not None and gain is not None:
        bad.append("take_profit AND tp_gain (at most one)")
    if tp is not None and (_real(tp) is None or not 0 < _real(tp) <= TP_MAX):
        bad.append("take_profit")
    if gain is not None and (_real(gain) is None or not 0 < _real(gain) < 1):
        bad.append("tp_gain")
    try:
        if int(r.get("contracts") or 0) < 1:
            bad.append("contracts")
    except (TypeError, ValueError):
        bad.append("contracts")
    if bad:
        return "has an unusable " + ", ".join(bad)
    if r.get("model_v") != um.MODEL_VERSION:
        return (f"was named for model version {r.get('model_v')}, the code is version "
                f"{um.MODEL_VERSION}")
    return None


def mins_left(m: dict, now_ts: float) -> float | None:
    """Minutes until the market closes, by the cycle clock; None without a close time."""
    ct = _ts(m.get("close_time"))
    return None if ct is None else (ct - now_ts) / 60.0


def held_bid(m: dict, side: str) -> float | None:
    """What the held side could be sold for right now: the YES bid for a YES position,
    1 - the YES ask for a NO position (selling NO = someone buying YES at the ask - the
    mirror of how candidates() prices buying NO). None when that quote is missing, off
    the 1-99c grid, or the book is crossed - a price nobody can be sold to."""
    yb, ya = price(m, "yes_bid"), price(m, "yes_ask")
    if yb is not None and ya is not None and yb >= ya:
        return None
    bid = yb if side == "yes" else (None if ya is None else round(1.0 - ya, 4))
    if bid is None or not 0.01 <= bid <= 0.99:
        return None
    return bid


def model_context(series: str, get, now_ts: float, cache) -> tuple[dict | None, str | None]:
    """(context, None), or (None, why) when the model cannot price this series now.

    context = {"spot", "sigma", "n_ret", "pat_dir", "pat_names"}: the Coinbase spot price
    and, from CLOSED one-minute Coinbase candles, the indicator's volatility and the
    candlestick signal. Two requests once the cache is warm (candles, then spot - the
    price is fetched last so it is as fresh as it can be); four more the first time.

    NEVER A GUESS. A failed request, candles that stopped updating, too short a history
    or a dead-flat one all return None with the reason: the caller counts it and enters
    nothing for the series this cycle. A volatility that is merely old would price every
    market wrongly in the same direction, silently."""
    um = _um()
    product = um.PRODUCTS.get(series)
    if not product:
        return None, "no Coinbase product for this series"
    bars = cache.update(product, get, now_ts)
    if cache.error_streak.get(product):
        return None, f"candles: {cache.last_error.get(product, 'request failed')[:80]}"
    if not um.is_fresh(bars, now_ts):
        return None, (f"candles stale ({len(bars)} bars; the newest closed one is older "
                      f"than 3 minutes)")
    sigma, n_ret = um.sigma_from_closes(um.closes_of(bars))
    if sigma is None:
        return None, f"only {n_ret} one-minute returns (needs {um.WARMUP_MIN})"
    if not sigma > 0:
        return None, "the price has not moved in the candle history (volatility 0)"
    try:
        spot = _f(get(COINBASE_SPOT.format(product=product))["data"]["amount"])
    except Exception as e:  # noqa: BLE001 - counted by the caller, with this reason
        return None, f"spot: {type(e).__name__}: {str(e)[:60]}"
    if spot is None or spot <= 0:
        return None, "spot: not a price"
    pat = um.pattern_signal(bars)
    return {"spot": spot, "sigma": sigma, "n_ret": n_ret, "pat_dir": pat["dir"],
            "pat_names": list(pat["names"])}, None


def updown_candidate(m: dict, now_ts: float, rule: dict, ctx: dict):
    """(verdict, None) or ("ok", (cand, extra)): what one updown rule says about one open
    market. Pure. `cand` is the shape candidates() returns - the gate takes either - and
    `extra` is what the entry row records on top: the model's numbers, so every bet can
    be re-derived from its own row.

    The steps, each a named verdict when it stops the bet:
      window     minutes left outside [enter_lo, enter_hi], or under 1
      strike     no usable target: floor_strike missing, or a market that is not "above
                 or equal" (the model prices P(result >= target) and nothing else)
      book       the same unformed-book guard as candidates(): 1c <= bid < ask <= 99c and
                 a spread of at most MAX_SPREAD
      too_close  the indicator's own "too close to call"
      no_edge    neither side's all-in cost (ask + this order's fee per contract) is
                 below the model's probability by the margin
      min_fav    the model does not favour the picked side enough
      pattern    the candlestick filter refuses
    YES is bought at the YES ask, NO at 1 - the YES bid, exactly as candidates() does."""
    um = _um()
    tm = mins_left(m, now_ts)
    if tm is None or tm < 1 or not (rule["enter_lo"] <= tm <= rule["enter_hi"]):
        return "window", None
    strike = _f(m.get("floor_strike"))
    if strike is None or strike <= 0 or m.get("strike_type", "greater_or_equal") not in (
            "greater_or_equal", "greater"):
        return "strike", None
    yb, ya = price(m, "yes_bid"), price(m, "yes_ask")
    if yb is None or ya is None or not (0.01 <= yb < ya <= 0.99 and ya - yb <= MAX_SPREAD):
        return "book", None
    na = round(1.0 - yb, 4)               # buying NO = selling YES at the bid
    n = contracts_of(rule)
    lr = math.log(ctx["spot"] / strike)
    if um.too_close(lr, tm):
        return "too_close", None
    p_up = um.fair_up(lr, ctx["sigma"], tm, rule["conf"])
    if p_up is None:
        return "no_model", None
    pick = um.pick_side(p_up, ya + kalshi_fee(ya, n) / n, na + kalshi_fee(na, n) / n,
                        rule["margin"])
    if pick is None:
        return "no_edge", None
    side, edge = pick
    p_side = p_up if side == "yes" else 1.0 - p_up
    if p_side < (rule.get("min_fav") or 0.0):
        return "min_fav", None
    want, pat = (1 if side == "yes" else -1), rule.get("pattern", "none")
    if (pat == "agree" and ctx["pat_dir"] != want) or (
            pat == "no_conflict" and ctx["pat_dir"] == -want):
        return "pattern", None
    ask = round(ya if side == "yes" else na, 4)
    o, ct = _ts(m.get("open_time")), _ts(m.get("close_time"))
    frac = (now_ts - o) / (ct - o) if o is not None and o < now_ts < ct else None
    cand = {"rule": rule["name"], "side": side, "price": ask,
            "band": None if frac is None else band_of(frac),
            "life_frac": None if frac is None else round(frac, 3)}
    extra = {"kind": "updown", "p_up": round(p_up, 6), "p_side": round(p_side, 6),
             "edge": round(edge, 6), "sigma": ctx["sigma"], "n_ret": ctx["n_ret"],
             "spot": ctx["spot"], "strike": strike, "mins_left": round(tm, 3),
             "pat_dir": ctx["pat_dir"], "pat_names": list(ctx["pat_names"]),
             "conf": rule["conf"], "margin": rule["margin"],
             "model_v": um.MODEL_VERSION, "tp": tp_price(rule, ask),
             "lag_s": ctx.get("lag_s")}
    return "ok", (cand, extra)


def tp_price(rule: dict, ask: float) -> float | None:
    """The bid at which this entry will be sold - fixed at entry, stamped on the open row
    as `tp`, never recomputed. None = held to settlement: the rule has no take-profit, or
    its target is not ABOVE this entry's price (an absolute 90c target on a 93c entry
    would "take profit" at a loss on the very next look), or it is past 99c, where no
    bid can exist."""
    if rule.get("take_profit") is not None:
        tp = round(float(rule["take_profit"]), 4)
    elif rule.get("tp_gain") is not None:
        tp = round(ask + float(rule["tp_gain"]), 4)
    else:
        return None
    return tp if ask < tp <= TP_MAX else None


def take_profit_close(pos: dict, bid: float, exit_depth, now: datetime) -> dict:
    """The close row of a position sold before settlement at `bid`. A second order, so a
    second real fee: pnl = contracts x (bid - entry price) - entry fee - exit fee.
    `result` is None - the market had not resolved, and nothing here guesses how it would
    have. `won` is simply whether money was made. `via` marks the row: forward_stats
    sees it is not a hold-to-settlement outcome and uses the normal test for the rule."""
    n, fee = contracts_of(pos), pos.get("fee", 0.0)
    exit_fee = kalshi_fee(bid, n)
    pnl = round(n * (bid - pos["price"]) - fee - exit_fee, 4)
    return {"t": "close", "ts": _iso(now), "ticker": pos["ticker"], "rule": pos["rule"],
            "event": pos["event"], "series": pos["series"], "side": pos["side"],
            "price": pos["price"], "result": None, "won": pnl > 0, "pnl": pnl,
            "via": "take_profit", "exit_price": bid, "exit_fee": exit_fee,
            "exit_depth": exit_depth}


def updown_words(r: dict) -> str:
    """An updown rule's parameters in plain words - what `rules` lists and what
    register-updown prints back, so the owner reads exactly what was stored."""
    parts = [f"enter {r['enter_lo']:g}-{r['enter_hi']:g} min left", f"conf {r['conf']:g}",
             f"margin {100 * r['margin']:g} pts"]
    if r.get("min_fav"):
        parts.append(f"model must give the side {100 * r['min_fav']:g}%+")
    parts.append({"agree": "candlestick signal must AGREE",
                  "no_conflict": "no candlestick signal AGAINST"}.get(
                      r.get("pattern", "none"), "no candlestick filter"))
    if r.get("take_profit") is not None:
        parts.append(f"take-profit when the bid reaches {100 * r['take_profit']:g}c")
    elif r.get("tp_gain") is not None:
        parts.append(f"take-profit {100 * r['tp_gain']:g}c above the entry price")
    else:
        parts.append("held to settlement")
    return ", ".join(parts)


def take_profit_exits(rows: list[dict]) -> dict[str, int]:
    """rule -> how many of its bets left by take-profit (first close row per bet)."""
    seen: set[tuple] = set()
    out: dict[str, int] = {}
    for r in rows:
        if r.get("t") != "close":
            continue
        key = (r.get("ticker"), r.get("rule"))
        if key not in seen and r.get("via") == "take_profit":
            out[str(key[1])] = out.get(str(key[1]), 0) + 1
        seen.add(key)
    return out


# ── network (injectable) ──────────────────────────────────────────────────────

def _get(url: str, params: dict | None = None) -> dict:
    import requests
    r = requests.get(url, params=params or {}, timeout=20)
    r.raise_for_status()
    return r.json()


def fetch_open(series: str, get=_get, cap: int = 1000) -> list[dict]:
    out, cursor = [], None
    while len(out) < cap:
        params = {"series_ticker": series, "status": "open", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        d = get(f"{KALSHI}/markets", params)
        ms = d.get("markets", []) or []
        out.extend(ms)
        cursor = d.get("cursor")
        if not cursor or not ms:
            break
        time.sleep(SLEEP_S)
    return out[:cap]


def fetch_market(ticker: str, get=_get) -> dict:
    d = get(f"{KALSHI}/markets/{ticker}")
    return d.get("market", d) or {}


def _default_depth_fn():
    try:
        import paper_trader
        return paper_trader._depth_fetcher()
    except Exception:  # noqa: BLE001
        return None


# The variables lib/kalshi_auth reads. Set (in the environment or .env) = the owner has
# configured credentials, whether or not the key can be loaded and used this cycle.
CREDENTIAL_VARS = ("KALSHI_API_KEY", "KALSHI_PRIVATE_KEY_PATH")


def credentials_configured() -> bool:
    """Whether Kalshi credentials are CONFIGURED - read from the environment (after .env),
    never from whether signing works right now. A key file that cannot be found or read
    for one cycle used to leave that cycle with no depth function, and with no depth
    function every candidate was admitted ungated (8 unfillable positions in one cycle in
    the audit's run). Only a trader with no credentials configured at all trades ungated."""
    try:
        from lib.envload import load_env
        load_env()
    except Exception:  # noqa: BLE001 - an unreadable .env: the real environment decides
        pass
    return any(os.environ.get(k, "").strip() for k in CREDENTIAL_VARS)


def _default_regime():
    try:
        import paper_trader
        return paper_trader._regime_now()
    except Exception:  # noqa: BLE001
        return {"regime": "unknown", "mult": 0.5}


# ── one cycle ─────────────────────────────────────────────────────────────────

def _roll_log(log: Path) -> None:
    """Keep the log bounded: once it reaches LOG_MAX_BYTES it becomes <name>.1 (replacing
    the previous .1) and a new file starts. A roll that fails - Windows refuses to rename
    a file another process has open - is simply tried again on the next line; it never
    stops a cycle, and the line is still written."""
    try:
        if log.stat().st_size < LOG_MAX_BYTES:
            return
        os.replace(log, log.with_name(log.name + ".1"))
    except OSError:
        pass


def _log_line(log: Path | None, msg: str) -> None:
    """Append one UTC-stamped line to the trader's log. Never raises: a locked or
    unwritable log file is no reason to stop trading."""
    if log is None:
        return
    _roll_log(log)
    try:
        from lib.jsonl_io import append_lines
        append_lines(log, [f"{_iso(_now())[:19]}Z {msg}"])
    except Exception:  # noqa: BLE001
        pass


def _say(msg: str, log: Path | None = None) -> None:
    """Print a line and, when a log is given, append it there too. The scheduled task's
    console is a hidden window nobody reads, so the file is the only lasting record of
    what the trader said. Neither half may ever stop a cycle."""
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        pass
    _log_line(log, msg)


def cycle_line(s: dict) -> str:
    """One cycle on one line. A healthy line reads as it always did, plus how long the
    cycle took; every failure count that is not zero is named, so six hours of failed
    requests no longer print the same line as six healthy hours."""
    parts = [f"[{s['ts'][:19]}]", f"rules={_known(s['rules'])}", f"opened={s['opened']}",
             f"closed={s['closed']}", f"open_now={_known(s['open_now'])}",
             f"regime={s['regime']}"]
    parts += [f"{k}={v}" for k, v in s["skipped"].items()]
    if s["ungated"]:
        parts.append(f"UNGATED={s['ungated']}")
    if s.get("errors"):
        parts.append(f"errors={s['errors']}/{s['series']}")
    if s.get("all_failed_streak"):
        parts.append(f"all_failed_streak={s['all_failed_streak']}")
    if s.get("poll_errors"):
        parts.append(f"poll_errors={s['poll_errors']}")
    if s.get("market_errors"):
        parts.append(f"market_errors={s['market_errors']}")
    if s.get("depth_errors"):
        parts.append(f"depth_errors={s['depth_errors']}")
    if s.get("depth_error_streak"):
        parts.append(f"depth_error_streak={s['depth_error_streak']}")
    if (s.get("overdue") or {}).get("n"):
        parts.append(f"overdue={s['overdue']['n']}")
    if s.get("model_errors"):
        parts.append(f"model_errors={s['model_errors']}")
    if s.get("tp_exits"):
        parts.append(f"tp_exits={s['tp_exits']}")
    if s.get("tp_depth_errors"):
        parts.append(f"tp_depth_errors={s['tp_depth_errors']}")
    if s.get("tp_ungated"):
        parts.append(f"TP_UNGATED={s['tp_ungated']}")
    if s.get("took_s") is not None:
        parts.append(f"took={s['took_s']:.1f}s")
    return " ".join(parts)


def _write_heartbeat(path: Path, summary: dict, log: Path | None = None) -> None:
    """Write the heartbeat whole or not at all (a temp file, then os.replace), so a
    reader never finds half a file. Where the swap is refused - Windows, while a reader
    has the file open - write it in place as before. A heartbeat that cannot be written
    is a warning, never a failed cycle: the rows are already in the ledger."""
    data = json.dumps(summary, default=str)
    tmp = path.with_name(path.stem + ".tmp" + path.suffix)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, path)
        return
    except OSError:
        pass
    try:
        path.write_text(data, encoding="utf-8")
    except OSError as e:
        _say(f"[warn] heartbeat not written: {type(e).__name__}: {str(e)[:80]}", log)
    try:
        tmp.unlink()
    except OSError:
        pass


def _last_heartbeat(state: dict, heartbeat: Path | None) -> dict:
    """The previous heartbeat: this process's last one, else the file's."""
    last = state.get("last")
    if isinstance(last, dict):
        return last
    try:
        d = json.loads(heartbeat.read_text(encoding="utf-8")) if heartbeat else {}
    except (OSError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def _heartbeat_of(c: SimpleNamespace, now: datetime, state: dict, error: Exception | None,
                  took_s: float, heartbeat: Path | None) -> dict:
    """What this cycle did, as the heartbeat. Readers (the watchdog, the command center,
    `report`) index the first ten keys, so ALL of them are ALWAYS there with the meaning
    they always had - also after a cycle that raised: whatever that cycle did not get far
    enough to learn is carried over from the last heartbeat, never reported as zero
    ("0 rules" would send the owner off to register rules he already has). With no
    heartbeat to carry from, `rules`, `series` and `open_now` are null (unknown); such a
    heartbeat always carries `cycle_error`, which every reader looks at first."""
    prev = _last_heartbeat(state, heartbeat) if error is not None else {}
    new, closes = (c.new, c.closes) if c.appended else ([], [])
    regime = c.regime.get("regime") if isinstance(c.regime, dict) else None
    open_now, overdue = None, prev.get("overdue")
    if c.rows is not None:
        try:
            still_open_now = open_positions(c.rows + new + closes)
            open_now, overdue = len(still_open_now), _overdue(still_open_now, now.timestamp())
        except Exception:  # noqa: BLE001 - the cycle already failed; report what we can
            pass
    # consecutive failed list calls, per series and for all of them at once. A cycle that
    # raised before it had asked every series says nothing about the ones it never asked.
    fails = state.setdefault("series_fail", {})
    for series, ok in c.listed.items():
        if ok:
            fails.pop(series, None)
        else:
            fails[series] = fails.get(series, 0) + 1
    if c.list_done:
        for series in [k for k in fails if k not in c.listed]:
            del fails[series]                           # no longer traded
    if any(c.listed.values()) or (c.list_done and not c.listed):
        state["all_failed"] = 0
    elif c.list_done:
        state["all_failed"] = state.get("all_failed", 0) + 1
    state["failed_cycles"] = state.get("failed_cycles", 0) + 1 if error is not None else 0
    # consecutive cycles that needed a fill check and could make NONE: a revoked key or a
    # changed order-book payload no longer books everything ungated - it books nothing,
    # and this streak is what says so. A cycle that raised before it needed any check
    # says nothing either way and leaves the streak as it was.
    if c.depth_needed:
        state["depth_streak"] = 0 if c.depth_ok else state.get("depth_streak", 0) + 1
    elif error is None:
        state["depth_streak"] = 0
    summary = {
        "ts": _iso(now),
        # null = UNKNOWN: a first-ever cycle that died before it read the registry has
        # nothing to carry over, and 0 would read as "no rules registered" (the
        # watchdog's advice for that is to register rules the owner already has)
        "rules": c.rules if c.rules is not None else prev.get("rules"),
        "series": c.series if c.series is not None else prev.get("series"),
        "opened": len(new), "closed": len(closes), "skipped": c.skipped,
        "ungated": c.ungated, "errors": c.errors,
        "regime": regime if regime is not None else prev.get("regime", "unknown"),
        "open_now": open_now if open_now is not None else prev.get("open_now"),
        # ── added 2026-11: why a trader that is alive may not be trading ──
        "poll_errors": c.poll_errors,
        "market_errors": c.market_errors,
        "all_failed_streak": state.get("all_failed", 0),
        "series_fail_streak": dict(sorted(fails.items())),
        "cycle_error": None if error is None else f"{type(error).__name__}: {error}"[:300],
        "failed_cycles": state["failed_cycles"],
        "took_s": took_s,
        "bad_rules": c.bad_rules,
        # ── added 2026-11-25 (VERSION 3): fill checks that could not be made ──
        "depth_errors": c.depth_errors,
        "depth_error_streak": state.get("depth_streak", 0),
        "fill_gate": c.fill_gate,
        "version": VERSION,
    }
    # absent = unknown: a cycle that died before it read the ledger, with no earlier
    # heartbeat to carry the figure over from
    if overdue is not None:
        summary["overdue"] = overdue
    # ── added with the updown rule kind: all zero / empty when no such rule exists ──
    # model_errors: series whose model context was NEEDED this cycle and could not be
    # built, or arrived too long after the quotes it would be judged against (their
    # updown rules entered nothing); the streak counts such cycles in a row per series.
    # updown: what the updown rules said about the markets in their window.
    summary.update(
        model_errors=c.model_errors,
        model_error_streak=(c.model_streak if c.model_streak is not None
                            else dict(sorted((state.get("model_fail") or {}).items()))),
        tp_exits=c.tp_exits if c.appended else 0, tp_depth_errors=c.tp_depth_errors,
        tp_ungated=c.tp_ungated, updown=dict(sorted(c.updown.items())))
    return summary


_NO_ANSWER = object()          # a settlement poll that failed this cycle


def _overdue(positions: dict, now_ts: float) -> dict:
    """Open positions more than OVERDUE_H hours past their market's close with no yes/no
    result yet: how many, the ticker overdue the longest, and for how many hours. A
    market that never reports yes or no (voided, settled as something else, a ticker the
    endpoint stops serving) is never closed and keeps one of its rule's MAX_OPEN_PER_RULE
    slots for good - fifty of them and the rule stops entering. Nothing said so."""
    late = []
    for (tk, _), pos in positions.items():
        ct = _ts(pos.get("close_time"))
        if ct is not None and now_ts - ct > OVERDUE_H * 3600.0:
            late.append((now_ts - ct, str(tk)))
    if not late:
        return {"n": 0, "oldest": None, "oldest_h": None}
    age, tk = max(late)
    return {"n": len(late), "oldest": tk, "oldest_h": round(age / 3600.0, 1)}


def _trade_and_settle(c: SimpleNamespace, get, now: datetime, rules_path: Path, ledger: Path,
                      depth_fn, regime_fn, log: Path | None, state: dict,
                      creds_fn=None) -> None:
    """The work of one cycle, up to (not including) the ledger append. Everything it
    decides or counts goes into `c` as it happens, so run_cycle can record the decided
    rows and say what happened even when this raises.

    One malformed thing costs that one thing: a market or a position whose handling
    raises is skipped and counted (market_errors), a registry row that cannot be traded
    is left out and named (bad_rules - and the cycle raises RegistryError at its END, so
    it is never a silent skip). Before, any of these aborted the whole cycle, every
    cycle, and threw away the entries it had already decided."""
    active = active_rules(rules_path)
    c.rules = len(active)
    c.bad_rules = unusable_rules(active)
    rules = {n: r for n, r in active.items() if n not in c.bad_rules}
    rows = c.rows = _load_jsonl(ledger)
    live = open_positions(rows)
    used = {k for k in (_key(r.get("event"), r.get("rule")) for r in rows
                        if r.get("t") == "open") if k is not None}
    per_rule_open: dict[str, int] = {}
    for (_, rule) in live:
        per_rule_open[rule] = per_rule_open.get(rule, 0) + 1
    # The fill gate: "on" = a depth function to ask; "off" = no credentials configured,
    # candidates admitted ungated and counted as before; "down" = credentials configured
    # but no depth function this cycle (key unreadable, signing unavailable) - every
    # candidate that needs a fill check is a depth error and waits for the next cycle.
    if depth_fn is None:
        depth_fn = _default_depth_fn()
        if depth_fn is None:
            c.fill_gate = "down" if (creds_fn or credentials_configured)() else "off"
    regime = c.regime = (regime_fn or _default_regime)()
    new, skipped, closes = c.new, c.skipped, c.closes

    def skip(what: str, e: Exception) -> None:
        c.market_errors += 1
        if c.first_skipped is None:
            c.first_skipped = f"{what}: {type(e).__name__}: {str(e)[:80]}"

    by_series: dict[str, list] = {}
    for r in rules.values():
        for s_ in series_of(r):
            by_series.setdefault(s_, []).append(r)
    c.series = len(by_series)
    named = {n: _ts(r["named_at"]) for n, r in rules.items()}
    now_ts = now.timestamp()

    def offer(cand: dict, m: dict, tk, ev, series: str, extra: dict | None = None) -> bool:
        """THE gate, for every rule kind: one bet per (event, rule), only after the rule
        was named, the open-position cap, then the fill check. Appends the entry and
        returns True when the candidate is booked. `extra` is what an updown entry
        records beyond the usual fields; a plain rule passes none and its row is what it
        always was."""
        key = (ev, cand["rule"])
        if key in used:
            return False                              # one bet per event per rule
        if now.timestamp() < (named.get(cand["rule"]) or 0):
            return False
        if per_rule_open.get(cand["rule"], 0) >= MAX_OPEN_PER_RULE:
            skipped["open_cap"] = skipped.get("open_cap", 0) + 1
            return False
        n = contracts_of(rules[cand["rule"]])
        # liftable_depth counts resting size up to one tick PAST the price (a
        # tolerance for quote-vs-book skew). Harmless for a 1-lot - a live
        # quote always has 1 at the ask - but a sized order booked at the ask
        # must find all n AT the ask: probe one tick inside it. 1-lots keep
        # the old probe.
        probe = (cand["price"] if n == CONTRACTS
                 else round(cand["price"] - 0.01, 4))
        depth = None
        if c.fill_gate != "off":
            # VERSION 3: a fill check that cannot be made is no fill check
            # passed. The candidate is skipped THIS cycle and asked about
            # again next cycle. Admitting it ungated let a strike the gate
            # had refused for its thin book in the moment one lookup errored.
            c.depth_needed += 1
            try:
                depth = (depth_fn(tk, cand["side"], probe)
                         if c.fill_gate == "on" else None)
            except Exception:  # noqa: BLE001 - a lookup that raised: failed
                depth = None
            if depth is None:
                c.depth_errors += 1
                return False
            c.depth_ok += 1
        if depth is not None and depth < n:
            skipped["no_depth"] = skipped.get("no_depth", 0) + 1
            return False
        entry = dict(cand, t="open", ts=_iso(now), ticker=tk, event=ev,
                     series=series, contracts=n,
                     fee=kalshi_fee(cand["price"], n), depth=depth,
                     close_time=m.get("close_time"), regime=regime["regime"],
                     regime_mult=regime["mult"], v=VERSION)
        if extra:
            entry.update(extra)
        new.append(entry)
        used.add(key)
        per_rule_open[cand["rule"]] = per_rule_open.get(cand["rule"], 0) + 1
        if depth is None:
            c.ungated += 1                # admitted without a fill check
        return True

    def count(what: str) -> None:
        c.updown[what] = c.updown.get(what, 0) + 1

    exited: set[tuple] = set()            # (ticker, rule) sold by take-profit this cycle
    tp_live = [(k, pos) for k, pos in live.items() if pos.get("tp") is not None]
    model_fail = state.setdefault("model_fail", {})   # series -> cycles in a row
    model_why: list[str] = []

    def clock() -> float:
        """Wall time for UPDOWN_MAX_LAG_S (a test passes its own as state["clock"]). Read
        only for a series that has an updown rule: a trader without one never calls it."""
        return (state.get("clock") or time.monotonic)()

    def take_profits(series: str, markets: list) -> None:
        """Sell what reached its take-profit (see take_profit_close). Only a position
        whose OPEN row carries `tp` is ever looked at, only while its market is still in
        this cycle's listing, and only at a bid the book is seen to hold in full size."""
        mine = [(k, pos) for k, pos in tp_live if pos.get("series") == series]
        if not mine:
            return
        by_tk = {m.get("ticker"): m for m in markets if isinstance(m, dict)}
        for (tk, rule), pos in mine:
            try:
                m = by_tk.get(tk)
                if m is None:
                    continue                          # no longer listed: settlement decides
                ct = _ts(m.get("close_time"))
                if ct is None or ct <= now_ts:
                    continue
                bid = held_bid(m, pos["side"])
                if bid is None or bid < float(pos["tp"]):
                    continue
                n = contracts_of(pos)
                depth = None
                if c.fill_gate != "off":
                    # the sell-side fill check. Selling our side at `bid` is the same
                    # trade as buying the OTHER side at 1 - bid, and liftable_depth
                    # counts, for that purchase, OUR side's resting bids. Its one tick
                    # of tolerance would also count bids one cent below ours, so the
                    # probe is one tick inside: exactly the bids at `bid` or better.
                    try:
                        depth = (depth_fn(tk, "no" if pos["side"] == "yes" else "yes",
                                          round(1.0 - bid - 0.01, 4))
                                 if c.fill_gate == "on" else None)
                    except Exception:  # noqa: BLE001 - a lookup that raised: failed
                        depth = None
                    if depth is None:
                        c.tp_depth_errors += 1        # no exit this cycle; asked again
                        continue
                    if depth < n:
                        count("tp_no_depth")
                        continue
                else:
                    c.tp_ungated += 1                 # no credentials: sold unchecked
                closes.append(take_profit_close(pos, bid, depth, now))
                exited.add((tk, rule))
                c.tp_exits += 1
                per_rule_open[rule] = max(0, per_rule_open.get(rule, 0) - 1)
            except Exception as e:  # noqa: BLE001 - this position only
                skip(f"take-profit {tk}/{rule}", e)

    def updown_pass(series: str, ups: list[dict], markets: list, asked_at: float) -> None:
        """Offer each updown rule its best-priced strike of each event to the gate. The
        model context (Coinbase spot + candles) is built at most once, and only when a
        market is inside some rule's entry window with its event still untaken - most
        cycles of a 15-minute window need no Coinbase request at all. `asked_at` is the
        wall clock just before this series' quotes were requested: a context that
        arrives more than UPDOWN_MAX_LAG_S after it is not used (verdict "slow")."""
        ctx, tried, no_ctx = None, False, "no_model"
        best: dict[tuple, tuple] = {}                 # (rule, event) -> (edge, cand, ...)
        for m in markets:
            if not isinstance(m, dict) or not m.get("ticker"):
                continue                              # the plain pass counted it already
            try:
                tk, ev = m["ticker"], event_of(m)
                tm = mins_left(m, now_ts)
                for r in ups:
                    name = r["name"]
                    if (ev, name) in used or now_ts < (named.get(name) or 0):
                        continue
                    if tm is None or tm < 1 or not (r["enter_lo"] <= tm <= r["enter_hi"]):
                        continue
                    if not tried:
                        tried = True
                        ctx, why = model_context(series, get, now_ts,
                                                 state.setdefault("updown_cache",
                                                                  _um().CandleCache()))
                        lag = clock() - asked_at
                        if ctx is not None and lag > UPDOWN_MAX_LAG_S:
                            ctx, no_ctx = None, "slow"
                            why = (f"the quotes were {lag:.1f} s old when the Coinbase "
                                   f"price arrived (limit {UPDOWN_MAX_LAG_S:g} s)")
                        if ctx is None:
                            c.model_errors += 1
                            model_fail[series] = model_fail.get(series, 0) + 1
                            model_why.append(f"{series}: {why}")
                        else:
                            ctx["lag_s"] = round(max(0.0, lag), 1)
                            model_fail.pop(series, None)
                    if ctx is None:
                        count(no_ctx)
                        continue
                    verdict, found = updown_candidate(m, now_ts, r, ctx)
                    count(verdict)
                    if found is None:
                        continue
                    cand, extra = found
                    if (name, ev) not in best or extra["edge"] > best[(name, ev)][0]:
                        best[(name, ev)] = (extra["edge"], cand, extra, m, tk)
            except Exception as e:  # noqa: BLE001 - this market only
                skip(f"a {series} market (updown)", e)
        for (name, ev), (_, cand, extra, m, tk) in best.items():
            try:
                if offer(cand, m, tk, ev, series, extra):
                    count("entered")
            except Exception as e:  # noqa: BLE001 - this offer only
                skip(f"updown {tk}/{name}", e)

    handled = unhandled = 0               # markets looked at without / with a raise
    for series, rs in sorted(by_series.items()):
        ups = [r for r in rs if r.get("kind") == "updown"]
        asked_at = clock() if ups else 0.0
        try:
            markets = fetch_open(series, get=get)
        except Exception as e:  # noqa: BLE001
            c.errors += 1
            c.listed[series] = False
            _say(f"[warn] {series}: {type(e).__name__}: {str(e)[:80]}", log)
            continue
        c.listed[series] = True
        # an updown rule never fires through candidates() (its side is "model"); it is
        # kept out of that pass altogether and priced in updown_pass below
        plain = [r for r in rs if r.get("kind") != "updown"]
        for m in markets:
            try:
                tk = m.get("ticker")
                if not tk:
                    handled += 1
                    continue
                ev = event_of(m)
                for cand in candidates(m, now.timestamp(), plain):
                    offer(cand, m, tk, ev, series)
                handled += 1
            except Exception as e:  # noqa: BLE001 - this market only; the rest still trade
                unhandled += 1
                skip(f"a {series} market", e)
        take_profits(series, markets)     # no-ops unless an updown position / rule exists
        if ups:
            updown_pass(series, ups, markets, asked_at)
        time.sleep(SLEEP_S if get is _get else 0)
    c.list_done = True
    for gone in [k for k in model_fail if k not in by_series]:
        del model_fail[gone]                           # no longer traded
    c.model_streak = dict(sorted(model_fail.items()))
    if model_why:                                      # ONE line a cycle
        _say(f"[warn] updown model unavailable for {len(model_why)} series - their updown "
             f"rules entered nothing this cycle: " + "; ".join(model_why)[:300], log)
    if c.tp_depth_errors:
        _say(f"[warn] {c.tp_depth_errors} take-profit exit(s) not made, no fill check "
             f"could be made - asked again next cycle", log)
    if c.depth_errors:                                 # ONE line a cycle, not one a lookup
        why = ("credentials are configured but the depth lookup is unavailable (key file "
               "unreadable or signing failed)" if c.fill_gate == "down"
               else "the order-book lookup failed")
        _say(f"[warn] {c.depth_errors} candidate(s) skipped, no fill check could be made: "
             f"{why} - asked again next cycle", log)

    first_failed = None
    positions = ([kv for kv in live.items() if kv[0] not in exited]   # sold = closed
                 + [((e["ticker"], e["rule"]), e) for e in new])
    # A position more than OVERDUE_H past its close is asked about once an hour, not every
    # cycle: a market that never reports yes or no was polled 720 times a day for good.
    # A late answer only delays the close row - but until then the position also keeps
    # its cap slot, so this applies ONLY while its rule uses fewer than OVERDUE_ROOM of
    # its MAX_OPEN_PER_RULE slots: a rule at or near its cap keeps the every-cycle poll,
    # and the cap could only bind before the next one if that rule made more than
    # MAX_OPEN_PER_RULE - OVERDUE_ROOM entries in a single cycle. The hour is counted in
    # `state`: a one-shot `cycle`, or the first cycle after a restart, asks about all.
    asked = state.setdefault("overdue_asked", {})     # ticker -> when last asked, overdue
    late, wait = set(), {}                            # tickers overdue / that can wait
    for (tk, rule), pos in positions:
        ct = _ts(pos.get("close_time"))
        if ct is not None and ct > now.timestamp():
            continue
        overdue = ct is not None and now.timestamp() - ct > OVERDUE_H * 3600.0
        if overdue:
            late.add(tk)
        wait[tk] = (wait.get(tk, True) and overdue             # every holder must agree
                    and per_rule_open.get(rule, 0) < OVERDUE_ROOM
                    and now.timestamp() - asked.get(tk, float("-inf")) < OVERDUE_POLL_S)
    for tk in [k for k in asked if k not in late]:
        del asked[tk]                                  # settled, or no longer held
    # ticker -> its market, asked ONCE a cycle however many rules hold it (a probe pair
    # holds every market twice, and used to fetch it twice)
    answers: dict = {}
    for (tk, rule), pos in positions:
        try:
            ct = _ts(pos.get("close_time"))
            if ct is not None and ct > now.timestamp():
                continue                               # not closed yet - don't ask
            if wait.get(tk):
                continue                               # overdue, asked within the hour
            if tk not in answers:
                try:
                    answers[tk] = fetch_market(tk, get=get)
                    if tk in late:
                        asked[tk] = now.timestamp()    # answered: ask again in an hour
                except Exception as e:  # noqa: BLE001 - no answer: ask again next cycle
                    answers[tk] = _NO_ANSWER
                    c.poll_errors += 1                 # counted: it used to vanish here
                    first_failed = first_failed or f"{tk}: {type(e).__name__}: {str(e)[:80]}"
            m = answers[tk]
            if m is _NO_ANSWER:
                continue
            if m.get("result") in ("yes", "no"):
                closes.append(settle(pos, m["result"]))
        except Exception as e:  # noqa: BLE001 - this position only; the rest still settle
            skip(f"position {tk}/{rule}", e)
    if c.poll_errors:                                  # ONE line a cycle, not one a poll
        _say(f"[warn] {c.poll_errors} settlement poll(s) failed - first {first_failed}", log)
    if c.market_errors:
        _say(f"[warn] {c.market_errors} market(s) or position(s) skipped - first "
             f"{c.first_skipped}", log)
    if unhandled and not handled:
        # a guard per market must not turn "the trader can no longer read ANY market"
        # (a changed payload, a bug) into a counter: that stays a failed cycle
        raise RuntimeError(f"none of the {unhandled} market(s) listed this cycle could be "
                           f"handled - first {c.first_skipped}")
    if c.bad_rules:
        raise RegistryError(
            f"{len(c.bad_rules)} rule(s) NOT TRADED - registry row unusable: "
            + "; ".join(f"{n} {why}" for n, why in c.bad_rules.items())
            + f". Retire and re-register under a new name. The other {len(rules)} rule(s) "
              f"traded as usual.")


def run_cycle(get=_get, now: datetime | None = None, rules_path: Path = RULES,
              ledger: Path = LEDGER, depth_fn=None, regime_fn=None,
              heartbeat: Path | None = HEARTBEAT, state: dict | None = None,
              log: Path | None = None, creds_fn=None) -> dict:
    """One pass: enter what the rules call for, settle what Kalshi has resolved, append
    both to the ledger, write the heartbeat, return it.

    state      a dict the caller keeps from one cycle to the next (the `run` loop does):
               the heartbeat's streaks - consecutive cycles in which a series' list call
               failed, in which EVERY list call failed, in which the cycle raised - are
               counted in it. Without one, each call counts from zero.
    log        also append this cycle's warnings to that file (main() passes LOG; tests
               and the selftest pass nothing and write nothing).
    depth_fn   fn(ticker, side, price) -> contracts at the ask, or None when the lookup
               failed. None (the default): build the production lookup; when there is
               none, creds_fn (default credentials_configured) decides between "no
               credentials" (admitted ungated, as always) and "configured but unusable
               this cycle" (every candidate needing a fill check is skipped).

    The heartbeat is written by EVERY cycle, also one that raises: it then carries the
    exception text in `cycle_error` and every key it always had, and the cycle re-raises.
    A cycle that died used to leave the old heartbeat in place - ten minutes later the
    watchdog could only say "alive but not cycling", and the reason was gone with the
    console.

    The rows a cycle has decided are appended even when it then raises: an entry that
    passed the fill gate is a bet the rule made, whatever went wrong afterwards. The
    append is tried ONCE - if it is the append that fails, nothing is retried (a second
    try after a partial write would duplicate rows) and the next cycle starts from
    whatever reached the file."""
    t0 = time.time()
    now = now or _now()
    state = {} if state is None else state
    c = SimpleNamespace(new=[], closes=[], skipped={}, ungated=0, errors=0, poll_errors=0,
                        market_errors=0, first_skipped=None, bad_rules={},
                        rules=None, series=None, regime=None, rows=None, listed={},
                        list_done=False, appended=False, fill_gate="on", depth_needed=0,
                        depth_ok=0, depth_errors=0,
                        # updown rules (all zero / empty when none is registered)
                        model_errors=0, model_streak=None, tp_exits=0,
                        tp_depth_errors=0, tp_ungated=0, updown={})
    error: Exception | None = None
    try:
        _trade_and_settle(c, get, now, rules_path, ledger, depth_fn, regime_fn, log, state,
                          creds_fn)
    except Exception as e:  # noqa: BLE001 - reported in the heartbeat, then re-raised
        error = e
    try:
        _append(ledger, c.new + c.closes)
        c.appended = True
    except Exception as e:  # noqa: BLE001
        error = error or e
    summary = _heartbeat_of(c, now, state, error, round(max(0.0, time.time() - t0), 2),
                            heartbeat)
    state["last"] = summary
    if heartbeat is not None:
        _write_heartbeat(heartbeat, summary, log)
    if error is not None:
        raise error
    return summary


# ── report ────────────────────────────────────────────────────────────────────

def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


PB_EXACT_STEPS = 3_000_000    # the exact DP's work budget, n * min(k, n-k): ~0.2 s


def _pb_exact(n: int, k: int) -> bool:
    """Whether the exact DP runs for P(K <= k) over n trades. It costs n * min(k, n-k)
    steps: always up to 200 of the rarer outcome, and beyond that within PB_EXACT_STEPS -
    favorite and longshot rules (a skewed K, where approximations go wrong) to thousands
    of events. Past it, in practice mid-price rules with thousands of events (nearly
    symmetric), the skewness-corrected normal is used and a refresh stays fast."""
    r = min(k, n - k)
    return r <= 200 or n * r <= PB_EXACT_STEPS


def _pb_head(qs: list[float], m: int) -> list[float]:
    """[P(K=0), ..., P(K=m)] exactly, by dynamic programming truncated at m."""
    dp = [1.0] + [0.0] * m
    for q in qs:
        r = 1.0 - q
        dp = [dp[0] * r] + [a * r + b * q for a, b in zip(dp[1:], dp)]
    return dp


def _pb_skew_cdf(qs: list[float], k: int) -> float:
    """P(K <= k) by the normal limit with a continuity correction AND a skewness
    correction (the first Edgeworth term). The plain normal is 15-45% off at p ~ 1e-3
    for favorites and longshots, whose K is skewed (anti-conservative for longshots);
    corrected, the error where _pb_exact hands over is under 1% at p >= 2e-3 and a few
    percent at 5e-4."""
    mu = sum(qs)
    var = sum(q * (1.0 - q) for q in qs)
    if var <= 0:
        return 1.0 if k + 0.5 >= mu else 0.0
    sd = math.sqrt(var)
    g = sum(q * (1.0 - q) * (1.0 - 2.0 * q) for q in qs) / sd ** 3
    x = (k + 0.5 - mu) / sd
    phi = math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)
    return min(1.0, max(0.0, _norm_cdf(x) + g * (1.0 - x * x) * phi / 6.0))


def _pb_cdf(qs: list[float], k: int) -> float:
    """P(K <= k), K = the number of successes among independent Bernoulli(q_i): the
    Poisson-binomial CDF, exact by dynamic programming (truncated at k, or run from the
    other side when that is shorter) wherever _pb_exact allows; the skewness-corrected
    normal past it."""
    n = len(qs)
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if not _pb_exact(n, k):
        return _pb_skew_cdf(qs, k)
    if k > n - k:                       # P(K <= k) = 1 - P(n-K <= n-k-1)
        return min(1.0, max(0.0, 1.0 - _pb_cdf([1.0 - q for q in qs], n - k - 1)))
    return min(1.0, max(0.0, sum(_pb_head(qs, k))))


def _pb_tails(qs: list[float], k: int) -> tuple[float, float]:
    """(P(K <= k), P(K >= k)) for 0 <= k <= n: forward_stats' p and p_neg, from ONE
    exact pass (half the cost of two _pb_cdf calls - a refresh scores every rule)."""
    n = len(qs)
    if not _pb_exact(n, k):
        return _pb_skew_cdf(qs, k), 1.0 - _pb_skew_cdf(qs, k - 1)
    flip = k > n - k                    # run from the shorter side: W = n - K
    head = _pb_head([1.0 - q for q in qs] if flip else qs, n - k if flip else k)
    inner = sum(head[:-1])              # P(K <= k-1), or P(W <= n-k-1) = P(K >= k+1)
    total = inner + head[-1]            # P(K <= k),   or P(W <= n-k)   = P(K >= k)
    lo, hi = (1.0 - inner, total) if flip else (total, 1.0 - inner)
    return min(1.0, max(0.0, lo)), min(1.0, max(0.0, hi))


def _house_shaped(t: dict) -> bool:
    """A settled hold-to-expiry trade: a win paid 1-ask-fee per contract, a loss cost
    ask+fee. Anything else (a test fixture, an early exit) gets the normal test."""
    want = (1.0 - t["ask"] - t["fee_pc"]) if t["won"] else (-t["ask"] - t["fee_pc"])
    return abs(t["pnl_pc"] - want) < 0.005


def forward_stats(trades: list[dict]) -> dict:
    """The one scorer for every forward ledger - this report and the command center.

    trades: dicts with event, won, ask (price per contract) and pnl (dollars at the real
    size); optional pnl_pc / fee_pc (per contract - default: a 1-lot).

    Judged per EVENT and per CONTRACT, so order size never changes a verdict. Under the
    house rule - one bet per (event, rule), held to settlement - every outcome is a win or
    a loss that differ by exactly $1 per contract, so a rule's total is decided by HOW
    MANY trades lost. With no edge, a trade at ask A and fee f loses with probability
    1-(A+f), so both p-values are exact Poisson-binomial tails (_pb_tails; past the exact
    DP's work budget - mid-price rules with thousands of events - a skewness-corrected
    normal, within 1% of exact at p >= 0.002):
        p      = P(this few losses or fewer | no edge)   evidence the rule makes money
        p_neg  = P(this many losses or more | no edge)   evidence it loses money
    A normal approximation goes badly wrong on 97-99c favorites, where losses are rare and
    large: 100 straight wins at 98c (10-lot) has p = 0.982**100 = 0.16 - ordinary luck.
    Any other shape falls back to sleeve_scan.p_value, the null-variance-floored test."""
    from forecast_replay import mean_ci
    rows = []
    for t in trades:
        ask = float(t["ask"])
        fee_pc = t.get("fee_pc")
        rows.append(dict(t, ask=ask, pnl_pc=float(t.get("pnl_pc", t["pnl"])),
                         fee_pc=float(kalshi_fee(ask, 1) if fee_pc is None else fee_pc)))
    ev: dict[str, list[dict]] = {}
    for t in rows:
        ev.setdefault(str(t["event"]), []).append(t)
    per = [sum(x["pnl_pc"] for x in v) / len(v) for v in ev.values()]
    m, lo, hi = mean_ci(per)
    n = len(per)
    if n == 0:
        p = p_neg = 1.0
    elif all(len(v) == 1 for v in ev.values()) and all(_house_shaped(t) for t in rows):
        # [0, 1], not [0.001, 0.999]: a 1-lot at 99c pays a 1c fee, so with no edge it
        # cannot lose (q = 0) - a 0.001 floor shrank p by 0.999 per such win, for nothing
        qs = [1.0 - min(1.0, max(0.0, t["ask"] + t["fee_pc"])) for t in rows]
        k = sum(1 for t in rows if not t["won"])
        p, p_neg = _pb_tails(qs, k)
    elif n >= 2:
        from sleeve_scan import p_value
        se = (hi - m) / 1.96
        p, p_neg = p_value(m, se, rows), p_value(-m, se, rows)
    else:
        p = p_neg = 1.0
    return {"n": n, "trades": len(rows), "mean": m, "lo": lo, "hi": hi, "p": p,
            "p_neg": p_neg,
            "wr": (sum(t["won"] for t in rows) / len(rows)) if rows else None,
            "net": sum(t["pnl"] for t in rows)}


def survivors(stats: list[dict]) -> set[int]:
    """Indices whose p survives Benjamini-Hochberg across every testable rule at once."""
    from sleeve_scan import bh_select
    testable = [i for i, s_ in enumerate(stats) if s_["n"] >= MIN_TESTABLE_EVENTS]
    if not testable:
        return set()
    return {testable[j] for j in bh_select([stats[i]["p"] for i in testable])}


def classify(st: dict, survives: bool) -> str:
    """The verdict category - one standard for this report and the command center."""
    if st["n"] < MIN_TESTABLE_EVENTS:
        return "collecting"
    if survives and st["mean"] > 0:
        return "edge" if st["n"] >= MIN_EVENTS_VERDICT else "promising"
    if st["p_neg"] < 0.025:
        return "negative"
    return "positive_ns" if st["mean"] > 0 else "negative_ns"


def duplicate_closes(rows: list[dict]) -> dict[str, int]:
    """rule -> close rows beyond the first for one (ticker, rule). Two traders writing one
    ledger leave them (the single-instance lock in main() now prevents that); the ledger
    is append-only, so they stay - trades_of scores each bet once and `report` says how
    many rows that left out."""
    seen: set[tuple] = set()
    out: dict[str, int] = {}
    for r in rows:
        if r.get("t") != "close":
            continue
        key = (r.get("ticker"), r.get("rule"))
        if key in seen:
            out[str(key[1])] = out.get(str(key[1]), 0) + 1
        seen.add(key)
    return out


def trades_of(rows: list[dict], rules: dict[str, dict]) -> dict[str, list[dict]]:
    """rule -> its closed trades opened AFTER its named_at, in forward_stats' shape.

    ONE trade per (ticker, rule): a second close row for the same bet is ignored. One
    duplicated close used to count that trade twice AND give its event two trades, which
    moved the whole rule off the exact test onto the approximate one (120 straight wins
    at 97-99c read p = 0.025 instead of 0.113)."""
    opens = {(r.get("ticker"), r.get("rule")): r for r in rows if r.get("t") == "open"}
    out: dict[str, list[dict]] = {name: [] for name in rules}
    settled: set[tuple] = set()
    for r in rows:
        name = r.get("rule")
        if r.get("t") != "close" or name not in rules:
            continue
        if (r.get("ticker"), name) in settled:
            continue                                  # the same bet, closed twice: one trade
        settled.add((r.get("ticker"), name))
        o = opens.get((r.get("ticker"), name)) or {}
        if (_ts(o.get("ts")) or 0) < (_ts(rules[name].get("named_at")) or 0):
            continue                                  # only trades after pre-registration
        n = contracts_of(o)
        ask = float(r.get("price") or o.get("price") or 0.5)
        fee = o.get("fee")
        fee = float(kalshi_fee(ask, n) if fee is None else fee)
        out[name].append({"rule": name, "event": r.get("event") or o.get("event"),
                          "series": r.get("series") or o.get("series"),
                          "won": bool(r.get("won")), "ask": ask, "pnl": float(r["pnl"]),
                          "pnl_pc": float(r["pnl"]) / n, "fee_pc": fee / n,
                          "depth": o.get("depth"), "ts": _ts(r.get("ts")) or 0.0})
    return out


def still_open(rows: list[dict], rules: dict[str, dict]) -> dict[str, list[dict]]:
    """rule -> its positions opened AFTER its named_at and not settled yet: the bets that
    will join the rule's record. (Rows are read with .get - a junk row is no position.)"""
    opens = {(r.get("ticker"), r.get("rule")): r for r in rows
             if r.get("t") == "open" and r.get("ticker") and r.get("rule")}
    for r in rows:
        if r.get("t") == "close":
            opens.pop((r.get("ticker"), r.get("rule")), None)
    out: dict[str, list[dict]] = {name: [] for name in rules}
    for (_, name), o in opens.items():
        if name in rules and (_ts(o.get("ts")) or 0) >= (_ts(rules[name].get("named_at")) or 0):
            out[name].append(o)
    return out


def retired_stats(rows: list[dict], path: Path = RULES) -> list[dict]:
    """forward_stats of every RETIRED rule's record after its named_at. Never shown, but
    kept in the false-discovery family: retiring is decided after seeing results, and
    dropping those tests would loosen the bar for every rule still running."""
    live = active_rules(path)
    gone = {n: r for n, r in registered_rules(path).items() if n not in live}
    return [forward_stats(ts) for _, ts in sorted(trades_of(rows, gone).items())]


def family_extra(rows: list[dict], path: Path = RULES) -> list[dict]:
    """The rest of the ONE forward family the command center corrects over: the retired
    sleeve rules' records and the crypto rules' fill-checked records (built by the command
    center's own code - a plain module; Flask loads only when its server starts)."""
    from lib.command_center import crypto_family
    return retired_stats(rows, path) + crypto_family()


def evaluate(rows: list[dict], rules: dict[str, dict], extra_stats=()) -> list[dict]:
    """Per rule: closed trades after named_at, per EVENT and per CONTRACT, exact p-values
    (forward_stats), BH across every rule with enough events - these rules plus
    extra_stats, the forward_stats of every other member of the forward family (retired
    and crypto rules: family_extra). Only `rules` are classified and returned."""
    by_rule = trades_of(rows, rules)
    waiting = still_open(rows, rules)
    names = sorted(rules)
    stats = [forward_stats(by_rule[nm]) for nm in names]
    keep = survivors(stats + list(extra_stats))     # rules come first: index i is names[i]
    out = []
    for i, name in enumerate(names):
        st, rule, ts = stats[i], rules[name], by_rule[name]
        cat = classify(st, i in keep)
        per_series: dict[str, list] = {}
        for t in ts:
            b = per_series.setdefault(str(t["series"]), [0, 0.0])
            b[0] += 1
            b[1] += t["pnl"]
        out.append({"rule": name, "series": series_label(rule), "source": rule.get("source"),
                    "contracts": contracts_of(rule), "events": st["n"], "trades": st["trades"],
                    "wr": st["wr"], "net": round(st["net"], 2), "mean": st["mean"],
                    "lo": st["lo"], "hi": st["hi"], "p": st["p"], "p_neg": st["p_neg"],
                    "category": cat,
                    "verdict": VERDICT_TEXT[cat].format(n=st["n"], need=MIN_EVENTS_VERDICT),
                    "by_series": {k: (v[0], round(v[1], 2)) for k, v in sorted(per_series.items())},
                    "gated_share": (sum(1 for t in ts if t["depth"] is not None) / len(ts))
                    if ts else None,
                    # booked with NO fill check (the depth lookup failed): of the settled
                    # trades the verdict counts, and of the bets still waiting to settle
                    "ungated_settled": sum(1 for t in ts if t["depth"] is None),
                    "open": len(waiting[name]),
                    "ungated_open": sum(1 for o in waiting[name] if o.get("depth") is None)})
    return out


def _known(v) -> str:
    """A heartbeat figure for print: '?' for null (unknown), never 'None' or 0."""
    return "?" if v is None else str(v)


def cmd_report() -> int:
    rules = active_rules(RULES)
    rows = _load_jsonl(LEDGER)
    print("=" * 78)
    print("SLEEVE PAPER - forward-only, out of sample, every sleeve. NO REAL ORDERS.")
    print("=" * 78)
    if not rules:
        print("no rules registered. Run: py scripts/sleeve_scan.py discover, then")
        print("py scripts/sleeve_paper.py register-probes")
        return 0
    extra = family_extra(rows, RULES)
    res = evaluate(rows, rules, extra)
    hb = _last_heartbeat({}, HEARTBEAT)                 # {} when missing or unreadable
    print(f"{len(rules)} active rules on "
          f"{len({x for r in rules.values() for x in series_of(r)})} "
          f"sleeves | last cycle {str(hb.get('ts', 'never'))[:19]} | open now "
          f"{_known(hb.get('open_now', 0))} | regime {hb.get('regime', '?')}")
    if hb.get("cycle_error"):
        print(f"THE LAST CYCLE FAILED ({hb.get('failed_cycles', '?')} in a row): "
              f"{hb['cycle_error']}")
    late = hb.get("overdue") or {}
    if late.get("n"):
        print(f"{late['n']} open position(s) more than {OVERDUE_H:g} h past their market's "
              f"close with no yes/no result (the oldest:")
        print(f"{late.get('oldest')}, {late.get('oldest_h')} h). Each holds one of its rule's "
              f"{MAX_OPEN_PER_RULE} slots until Kalshi reports a result.")
    if hb.get("depth_errors") or hb.get("depth_error_streak"):
        print(f"FILL CHECKS FAILING: {hb.get('depth_errors', 0)} candidate(s) skipped in the "
              f"last cycle because the order book could not be read; "
              f"{hb.get('depth_error_streak', 0)} cycle(s) in a row with none read.")
        print("Nothing is booked without a fill check while credentials are configured - check "
              "the key (KALSHI_PRIVATE_KEY_PATH) and the orderbook endpoint.")
    elif hb.get("fill_gate") == "off":
        print("NO CREDENTIALS CONFIGURED: entries are booked without a fill check (ungated).")
    if hb.get("model_errors") or hb.get("model_error_streak"):
        streaks = ", ".join(f"{k} {v} in a row" for k, v in
                            sorted((hb.get("model_error_streak") or {}).items()))
        print(f"UPDOWN MODEL UNAVAILABLE in the last cycle for {hb.get('model_errors', 0)} "
              f"series ({streaks or 'none now'}): the Coinbase price or")
        print("candles could not be read, so the updown rules on them entered nothing. "
              "logs/sleeve_paper.log has the reason.")
    print()
    print(f"  {'rule':30} {'events':>6} {'WR':>6} {'net$':>9} {'c/ct':>6} "
          f"{'95% CI (c/ct)':>15} {'p':>6} {'ungated':>7}  verdict")
    tp_out = {k: v for k, v in take_profit_exits(rows).items() if k in rules}
    for r in sorted(res, key=lambda x: (-x["events"], x["rule"])):
        wr = f"{r['wr']:.1%}" if r["wr"] is not None else "-"
        ci = f"[{100 * r['lo']:+.1f},{100 * r['hi']:+.1f}]" if r["events"] >= 2 else "-"
        pv = f"{r['p']:.3f}" if r["events"] else "-"
        ug = r["ungated_settled"] + r["ungated_open"]
        print(f"  {r['rule'][:30]:30} {r['events']:>6} {wr:>6} {r['net']:>+9.2f} "
              f"{100 * r['mean']:>+6.1f} {ci:>15} {pv:>6} {ug:>7}  {r['verdict']}")
        if len(r["by_series"]) > 1:
            print("      by series (descriptive, not tested): " + "  ".join(
                f"{k} {n}ev {v:+.2f}" for k, (n, v) in r["by_series"].items()))
        if ug:
            print(f"      no fill check: {r['ungated_settled']} of {r['trades']} settled trades "
                  f"(counted in the verdict), {r['ungated_open']} of {r['open']} still open")
        if tp_out.get(r["rule"]):
            print(f"      take-profit: {tp_out[r['rule']]} of {r['trades']} closed trades were "
                  f"sold before settlement (WR = share that made money)")
    print()
    for name, why in unusable_rules(rules).items():
        print(f"NOT TRADED: {name} - its registry row {why}, so the trader leaves it out")
        print("(and says so every cycle). Retire it and register the corrected rule under a")
        print("new name; a registered rule is never edited.")
        print()
    dups = duplicate_closes(rows)
    if dups:
        print(f"LEDGER: {sum(dups.values())} duplicate close row(s) are NOT counted above ("
              + ", ".join(f"{k} {v}" for k, v in sorted(dups.items())) + "). Two traders once")
        print("wrote this ledger at the same time; every bet is scored once, on its first close")
        print("row (`py scripts/diagnostics.py` reports them as structure defects).")
        print()
    pooled = sorted(n for n, r in rules.items() if len(series_of(r)) > 1)
    if pooled:
        more = f" +{len(pooled) - 3} more" if len(pooled) > 3 else ""
        print(f"POOLED SERIES ARE ASSUMED INDEPENDENT ({', '.join(pooled[:3])}{more}): a "
              f"pooled rule counts")
        print("each series' event as its own bet, so its p holds only if those series settle")
        print("independently. Series on one underlying (two S&P 500 series, a BTC range and a")
        print("BTC above/below series) share outcomes: one bust day counts twice, p too small.")
        print()
    if tp_out:
        print("TAKE-PROFIT RULES (" + ", ".join(f"{k} {v}" for k, v in sorted(tp_out.items()))
              + " early exits): a bet sold before settlement is not a")
        print("win-or-lose-$1 outcome, so the exact test does not apply to it. A rule with ANY")
        print("early exit is judged by the normal test with the no-edge variance as its floor")
        print("(sleeve_scan.p_value) - approximate, and its p is not comparable digit for digit")
        print("with the exact p of the rules above that hold to settlement.")
        print()
    testable = (sum(r["events"] >= MIN_TESTABLE_EVENTS for r in res)
                + sum(s_["n"] >= MIN_TESTABLE_EVENTS for s_ in extra))
    print("c/ct = cents per contract per event, after fees. p = the EXACT chance of a")
    print("record this good with no edge (a favorite that hasn't lost yet is not proof).")
    print("ungated = positions booked with NO fill check. Since VERSION 3 (2026-11-25) only a")
    print("trader with no credentials configured books them; before, a failed lookup did too.")
    print("They are counted, never hidden - and sleeve verdicts count them, so a rule whose")
    print("ungated number is not small is partly judged on fills nobody checked the book for.")
    print("Benjamini-Hochberg runs across ALL forward rules, the command center's family:")
    print("these, the retired rules' records and the crypto rules' fill-checked records -")
    print(f"{testable} rules with {MIN_TESTABLE_EVENTS}+ events now. Adding sleeves never "
          f"lowers the bar, and retiring")
    print("a rule never raises another's verdict. EDGE needs 100+ events AND survival of")
    print("that correction. Live money stays off until a rule earns EDGE here.")
    print("=" * 78)
    return 0


def cmd_rules() -> int:
    rules = active_rules(RULES)
    retired = all_registered(RULES) - set(rules)
    bad = unusable_rules(rules)
    print(f"{len(rules)} active, {len(retired)} retired"
          + (f" - {len(bad)} active rule(s) NOT TRADED (registry row unusable)" if bad else ""))
    for n, r in sorted(rules.items()):
        if n in bad:
            print(f"  {n:30} NOT TRADED: its registry row {bad[n]}. Retire it and register "
                  f"the corrected rule under a new name.")
            continue
        if r.get("kind") == "updown":
            print(f"  {n:30} updown   {updown_words(r)}, x{contracts_of(r)} on "
                  f"{series_label(r)}  named {str(r['named_at'])[:16]}  [{r.get('source')}]")
            continue
        win = (f" {r['min_h']:g}-{r['max_h']:g}h" if r.get("max_h", 1e9) < 1e9 or
               r.get("min_h", 0.0) > 0 else "")
        print(f"  {n:30} {r['side']:8} {r['lo']:.2f}-{r['hi']:.3g} {r['band']:5}{win} "
              f"x{contracts_of(r)} on {series_label(r)}  named {str(r['named_at'])[:16]}"
              f"  [{r.get('source')}]")
    return 0


UPDOWN_USAGE = (
    "usage: register-updown --name NAME --series KXBTC15M,KXETH15M --enter-lo 11 "
    "--enter-hi 13\n"
    "         --conf 0.875 --margin 3 [--min-fav 0] [--pattern none|agree|no_conflict]\n"
    "         [--take-profit 0.90 | --tp-gain 0.10] [--contracts 10] [--thesis TEXT]\n"
    "  --enter-lo/--enter-hi  minutes left in the 15-minute window (both ends included)\n"
    "  --margin, --min-fav    in POINTS: 3 = 3 points, 60 = 60%\n"
    "  --take-profit          a PRICE in dollars (0.90 = sell when the bid reaches 90c)\n"
    "  --tp-gain              dollars above the entry price (0.10 = +10c)")


def cmd_register_updown(args: list[str], path: Path | None = None) -> int:
    """Pre-register ONE updown rule, named now. Prints back what was stored, in words.

    The crypto 15-minute series (EXCLUDED_SERIES) are ALLOWED here, on purpose. That
    exclusion stops the favorite/longshot probes and the scanner's nominations from
    trading the markets paper_trader already trades with the same kind of rule - one
    hypothesis booked twice. An updown rule is a different hypothesis with its own name,
    its own bets and its own record; paper_trader's ledger and rules are not touched."""
    path = RULES if path is None else path

    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args and \
            args.index(name) + 1 < len(args) else default
    twice = sorted({a for a in args if a.startswith("--") and args.count(a) > 1})
    if twice:
        # a registered rule is never edited: which of two values was meant is not a guess
        print(f"not registered - {', '.join(twice)} given more than once.")
        return 1
    name = opt("--name")
    need = ("--series", "--enter-lo", "--enter-hi", "--conf", "--margin")
    if not name or any(opt(k) is None for k in need):
        print(UPDOWN_USAGE)
        return 1
    try:
        margin_pts, fav_pts = float(opt("--margin")), float(opt("--min-fav", 0))
        tp = None if opt("--take-profit") is None else float(opt("--take-profit"))
        gain = None if opt("--tp-gain") is None else float(opt("--tp-gain"))
        rule = updown_rule(
            name, [x.strip() for x in opt("--series").split(",") if x.strip()],
            float(opt("--enter-lo")), float(opt("--enter-hi")), float(opt("--conf")),
            margin_pts / 100.0, fav_pts / 100.0, opt("--pattern", "none"), tp, gain,
            int(opt("--contracts", NEW_RULE_CONTRACTS)), opt("--thesis"))
    except ValueError as e:
        print(f"not registered - a number could not be read: {e}")
        print(UPDOWN_USAGE)
        return 1
    # points, not probabilities: "--margin 0.03" would register a margin of 0.03 POINTS,
    # a rule that takes nearly every bet - and a registered rule is never edited
    if 0 < margin_pts < 0.5 or 0 < fav_pts < 1:
        print("not registered - --margin and --min-fav are in POINTS (3 = 3 points, "
              "60 = 60%); a value under 1 looks like a probability.")
        return 1
    why = updown_problem(rule)
    if why is not None:
        print(f"not registered - the rule {why}.")
        if "series" in why:
            print("series the model can price: " + ", ".join(sorted(_um().PRODUCTS)))
        return 1
    if not register([rule], path):
        print(f"{name} is already registered - a rule is never redefined. "
              f"Pick a new name (`py scripts/sleeve_paper.py rules` lists them).")
        return 1
    print(f"registered {name} (named now): ONE rule, ONE test - Up/Down fair-odds model "
          f"v{rule['model_v']}:")
    print(f"  {updown_words(rule)},")
    print(f"  {rule['contracts']} contracts/order, on {len(rule['series'])} series: "
          f"{', '.join(rule['series'])}")
    print("  A side is bought only when ask + fee per contract is below the model's "
          f"probability by {100 * rule['margin']:g} points.")
    if rule["enter_hi"] - rule["enter_lo"] < CYCLE_S / 60.0:
        print(f"NOTE: the trader looks every {CYCLE_S} s; an entry window narrower than "
              f"{CYCLE_S / 60:g} minutes is missed in some markets.")
    if len(rule["series"]) > 1:
        print("NOTE: each series' window is its own bet - the p-value ASSUMES these series")
        print("settle independently. Crypto prices move together: BTC and ETH windows are NOT")
        print("independent, so a pooled rule's p is too small. One series per rule is the")
        print("clean test (docs/UPDOWN.md).")
    return 0


# ── selftest ──────────────────────────────────────────────────────────────────

def _selftest() -> int:
    import tempfile
    from datetime import timedelta
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

    # the unit comes from the field name: 1 CENT is never a dollar
    assert price({"yes_bid": 1}, "yes_bid") == 0.01
    assert price({"yes_bid_dollars": "0.0100", "yes_bid": 99}, "yes_bid") == 0.01
    assert price({"yes_bid": None}, "yes_bid") is None

    def mk(tk, ev, ya_c, yb_c, opened_h=-10, closes_h=10, result=""):
        return {"ticker": tk, "event_ticker": ev, "yes_ask": ya_c, "yes_bid": yb_c,
                "open_time": _iso(now + timedelta(hours=opened_h)),
                "close_time": _iso(now + timedelta(hours=closes_h)), "result": result}

    with tempfile.TemporaryDirectory() as td:
        rp, lp = Path(td) / "rules.jsonl", Path(td) / "ledger.jsonl"
        added = register(probe_rules(["KXINX", "KXBTC15M"]), rp, now - timedelta(days=1))
        assert added == ["FLB_FAV_KXINX", "FLB_LONG_KXINX"]          # crypto-15 excluded
        assert register(probe_rules(["KXINX"]), rp, now) == []         # never re-registered
        rules = active_rules(rp)
        assert set(rules) == {"FLB_FAV_KXINX", "FLB_LONG_KXINX"}

        # mid band (life fraction 0.5): favorite at 88c fires FAV, 12c longshot fires LONG
        m1 = mk("KXINX-E1-A", "KXINX-E1", 88, 86)
        c1 = candidates(m1, now.timestamp(), list(rules.values()))
        assert {c["rule"] for c in c1} == {"FLB_FAV_KXINX", "FLB_LONG_KXINX"}
        fav = next(c for c in c1 if c["rule"] == "FLB_FAV_KXINX")
        assert fav["side"] == "yes" and fav["price"] == 0.88
        assert candidates(mk("X", "E", 88, 86, opened_h=-1, closes_h=19),
                          now.timestamp(), list(rules.values())) == []   # early band
        assert candidates(mk("X", "E", 99, 1), now.timestamp(),
                          list(rules.values())) == []                      # unformed shell

        markets = [m1, mk("KXINX-E1-B", "KXINX-E1", 90, 88),   # same event: no 2nd bet
                   mk("KXINX-E2-A", "KXINX-E2", 85, 83)]

        def fake_get(url, params=None):
            if url.endswith("/markets"):
                return {"markets": markets, "cursor": None}
            tk = url.rsplit("/", 1)[-1]
            return {"market": {"ticker": tk, "result": "yes"}}

        # VERSION 3: a fill check that cannot be made books nothing (asked again next
        # cycle) - both rules on all three strikes, E1-B included: E1 was never taken
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            s = run_cycle(fake_get, now, rp, lp, depth_fn=lambda t, sd, p: None,
                          regime_fn=lambda: {"regime": "good", "mult": 1.0}, heartbeat=None)
        assert (s["opened"], s["ungated"], s["depth_errors"]) == (0, 0, 6), s
        assert not _load_jsonl(lp) and s["version"] == VERSION == 3

        depth = {"KXINX-E2-A": 0}                    # E2's book is empty behind the quote
        s = run_cycle(fake_get, now, rp, lp, depth_fn=lambda t, sd, p: depth.get(t, 50),
                      regime_fn=lambda: {"regime": "cautious", "mult": 0.5}, heartbeat=None)
        opens = [r for r in _load_jsonl(lp) if r.get("t") == "open"]
        assert s["opened"] == 2 and len(opens) == 2, s          # E1 FAV + E1 LONG only
        assert {(o["event"], o["rule"]) for o in opens} == {
            ("KXINX-E1", "FLB_FAV_KXINX"), ("KXINX-E1", "FLB_LONG_KXINX")}
        assert s["skipped"].get("no_depth") == 2                 # E2 refused, both rules
        assert all(o["regime"] == "cautious" and o["contracts"] == 10 for o in opens)
        assert all(o["fee"] == kalshi_fee(o["price"], 10) for o in opens)  # ONE order's fee
        s2 = run_cycle(fake_get, now, rp, lp, depth_fn=lambda t, sd, p: 50,
                       regime_fn=lambda: {"regime": "good", "mult": 1.0}, heartbeat=None)
        assert {o["event"] for o in _load_jsonl(lp) if o.get("t") == "open"} == {
            "KXINX-E1", "KXINX-E2"} and s2["opened"] == 2        # E1 never re-entered

        # settlement after close, 10-lots: YES won -> FAV (yes @.88, fee .08) +1.12,
        # LONG (no @.14, fee .09) -1.49
        later = now + timedelta(hours=11)
        s3 = run_cycle(fake_get, later, rp, lp, depth_fn=lambda t, sd, p: 50,
                       regime_fn=lambda: {"regime": "good", "mult": 1.0}, heartbeat=None)
        closes = {(c["ticker"], c["rule"]): c for c in _load_jsonl(lp) if c.get("t") == "close"}
        assert s3["closed"] == 4, s3
        assert abs(closes[("KXINX-E1-A", "FLB_FAV_KXINX")]["pnl"] - (1.20 - 0.08)) < 1e-9
        long_row = closes[("KXINX-E1-A", "FLB_LONG_KXINX")]
        assert long_row["side"] == "no" and abs(long_row["pnl"] - (-1.40 - 0.09)) < 1e-9
        assert not open_positions(_load_jsonl(lp))

        # retire: append-only, and a retired rule stops trading
        _append(rp, [{"t": "retire", "name": "FLB_LONG_KXINX", "ts": _iso(now)}])
        assert set(active_rules(rp)) == {"FLB_FAV_KXINX"}

        # evaluation: per event; too few events -> collecting, never a verdict
        res = {r["rule"]: r for r in evaluate(_load_jsonl(lp), active_rules(rp))}
        assert res["FLB_FAV_KXINX"]["events"] == 2
        assert res["FLB_FAV_KXINX"]["verdict"].startswith("collecting")
        # per CONTRACT: E1 won 1.12 on a 10-lot, E2 (yes @.85, fee .09) won 1.41
        assert abs(res["FLB_FAV_KXINX"]["mean"] - (0.112 + 0.141) / 2) < 1e-9

        # the heartbeat says WHY a live trader is not trading: failed calls are counted
        # with their streak, and a cycle that raises still writes it - every key the
        # watchdog indexes, plus the exception
        hb, st = Path(td) / "hb.json", {}

        def down(url, params=None):
            raise ConnectionError("exchange unreachable")

        def no_regime():
            raise RuntimeError("regime unreadable")

        with contextlib.redirect_stdout(io.StringIO()):
            for want in (1, 2):
                h = run_cycle(down, later, rp, lp, depth_fn=lambda t, sd, p: 50,
                              regime_fn=lambda: {"regime": "good", "mult": 1.0},
                              heartbeat=hb, state=st)
                assert (h["errors"], h["all_failed_streak"], h["cycle_error"]) == (1, want, None)
            try:
                run_cycle(down, later, rp, lp, depth_fn=lambda t, sd, p: 50,
                          regime_fn=no_regime, heartbeat=hb, state=st)
                raise AssertionError("a failing cycle must still raise")
            except RuntimeError:
                pass
        failed = json.loads(hb.read_text(encoding="utf-8"))
        assert failed["cycle_error"] == "RuntimeError: regime unreadable"
        assert failed["failed_cycles"] == 1 and list(failed)[:10] == list(h)[:10]
        assert (failed["rules"], failed["series"], failed["regime"]) == (1, 1, "good")

        # one malformed thing costs that one thing: a null market entry, a ledger row
        # with no ticker, a registry row with no band - the valid rule still trades, its
        # rows are written, and the cycle still ends in an error naming the unusable rule
        rp2, lp2, st2 = Path(td) / "rules2.jsonl", Path(td) / "ledger2.jsonl", {}
        register(probe_rules(["KXINX"])[:1], rp2, now - timedelta(days=1))
        _append(rp2, [{"t": "rule", "name": "NOBAND", "series": "KXINX", "side": "yes",
                       "lo": 0.1, "hi": 0.2, "named_at": _iso(now - timedelta(days=1))}])
        _append(lp2, [{"t": "open", "ts": _iso(now)}])
        markets.insert(0, None)
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                run_cycle(fake_get, now, rp2, lp2, depth_fn=lambda t, sd, p: 50,
                          regime_fn=lambda: {"regime": "good", "mult": 1.0},
                          heartbeat=None, state=st2)
                raise AssertionError("an unusable registry row must end the cycle in an error")
            except RegistryError as e:
                assert "NOBAND lacks band" in str(e), e
        assert [r["event"] for r in _load_jsonl(lp2) if r.get("t") == "open" and
                r.get("rule") == "FLB_FAV_KXINX"] == ["KXINX-E1", "KXINX-E2"]
        assert st2["last"]["market_errors"] == 1 and st2["last"]["opened"] == 2
        assert st2["last"]["bad_rules"] == {"NOBAND": "lacks band"}

    # exact p: 100 straight wins on 98c 10-lots is ordinary luck under no edge
    fee10 = kalshi_fee(0.98, 10)
    wins = [{"event": f"E{i}", "won": True, "ask": 0.98, "fee_pc": fee10 / 10,
             "pnl": 10 * 0.02 - fee10, "pnl_pc": (10 * 0.02 - fee10) / 10} for i in range(100)]
    st = forward_stats(wins)
    assert abs(st["p"] - (0.98 + fee10 / 10) ** 100) < 1e-9 and st["p"] > 0.15, st
    assert classify(st, st["p"] < 0.05) == "positive_ns"

    # nominations: clean only, phantom-risk never registered
    noms = nomination_rules({"nominated": [
        {"series": "KXA", "band": "mid", "side": "no", "bucket": "80-90c",
         "verdict": "NOMINATED", "p_out": 1e-5},
        {"series": "KXB", "band": "late", "side": "yes", "bucket": "05-10c",
         "verdict": "NOMINATED - phantom risk", "p_out": 1e-6}]})
    assert [n["name"] for n in noms] == ["NOM_KXA_mid_no_80-90c"]
    assert noms[0]["lo"] == 0.80 and noms[0]["hi"] == 0.90
    _selftest_updown()
    print("selftest OK")
    return 0


def _selftest_bars(end_ts: int, n: int = 1300, last: str = "hammer") -> list[tuple]:
    """n closed one-minute bars ending at end_ts, as (epoch, o, h, l, c): a seeded random
    walk of about 0.06% a minute, then five falling bars and a hammer - a bullish
    candlestick signal on the newest closed bar (last="flat": no signal instead)."""
    x, px, out = 12345, 100.0, []
    for _ in range(n - 6):
        x = (1103515245 * x + 12345) % 2 ** 31
        o, px = px, px * math.exp((x / 2 ** 31 - 0.5) * 0.002)
        out.append((o, max(o, px) * 1.0002, min(o, px) * 0.9998, px))
    b = px - 0.5
    tail = [(b - 0.5 * i + 0.5, b - 0.5 * i + 0.6, b - 0.5 * i - 0.1, b - 0.5 * i)
            for i in range(5)]
    tail.append((b - 2.1, b - 2.0, b - 2.4, b - 2.0) if last == "hammer"
                else (b - 2.0, b - 1.99, b - 2.01, b - 2.0))
    out += tail
    t0 = end_ts - 60 * len(out)
    return [(t0 + 60 * i,) + bar for i, bar in enumerate(out)]


def _selftest_coinbase(bars_by_product: dict, spot: dict, log: list | None = None):
    """A fake Coinbase: get(url, params) for the candle and the spot endpoints, None for
    any other url. Candles come back as Coinbase sends them: newest first, rows of
    [time, low, high, open, close, volume], at most 300, start/end inclusive."""
    def get(url, params=None):
        if "coinbase.com" not in url:
            return None
        if log is not None:
            log.append(url)
        product = url.split("/products/")[-1].split("/")[0] if "/products/" in url \
            else url.split("/prices/")[-1].split("/")[0]
        if "/prices/" in url:
            return {"data": {"amount": str(spot[product])}}
        rows = bars_by_product[product]
        lo, hi = _ts((params or {}).get("start")), _ts((params or {}).get("end"))
        rows = [r for r in rows if (lo is None or r[0] >= lo) and (hi is None or r[0] <= hi)]
        return [[t, l, h, o, c, 1.0] for (t, o, h, l, c) in reversed(rows[-300:])]
    return get


def _selftest_updown() -> None:
    """The updown rule kind end to end on fakes: an entry, a no-edge skip, a skip by the
    candlestick filter, a take-profit exit and a settlement."""
    import contextlib
    import io
    import tempfile
    from datetime import timedelta
    um = _um()
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    end = int(now.timestamp())
    bars = _selftest_bars(end)
    # the cache pages back 4 x 300 minutes from the minute now forming, which is not a
    # closed bar: the model sees the newest 1199 closed bars
    sigma, n_ret = um.sigma_from_closes(um.closes_of(bars[-1199:]))
    assert sigma and n_ret == 1198 and um.pattern_signal(bars)["dir"] == 1
    strike = 100.0
    spot = {"BTC-USD": strike * math.exp(-1.2 * sigma * math.sqrt(12 - um.AVG_OFF)),
            "ETH-USD": strike}                       # BTC well below target, ETH on it

    def mk(tk, ya_c, yb_c, closes_min, result=""):
        return {"ticker": tk, "event_ticker": tk.rsplit("-", 1)[0], "yes_ask": ya_c,
                "yes_bid": yb_c, "floor_strike": strike, "result": result,
                "open_time": _iso(now + timedelta(minutes=closes_min - 15)),
                "close_time": _iso(now + timedelta(minutes=closes_min))}
    book = {"KXBTC15M": [mk("KXBTC15M-W1-00", 32, 30, 12)],
            "KXETH15M": [mk("KXETH15M-W1-00", 51, 49, 12)]}
    seen: list[str] = []
    coinbase = _selftest_coinbase({"BTC-USD": bars, "ETH-USD": bars}, spot, seen)

    def get(url, params=None):
        if "coinbase.com" in url:
            return coinbase(url, params)
        if url.endswith("/markets"):
            return {"markets": book[params["series_ticker"]]}
        tk = url.rsplit("/", 1)[-1]
        return {"market": {"ticker": tk, "result": "no"}}

    asked: list[tuple] = []

    def depth(tk, side, px):
        asked.append((tk, side, px))
        return 50

    with tempfile.TemporaryDirectory() as td:
        rp, lp, st = Path(td) / "rules.jsonl", Path(td) / "ledger.jsonl", {}
        both = ["KXBTC15M", "KXETH15M"]
        named = now - timedelta(days=1)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            assert cmd_register_updown(["--name", "UD_X", "--series", "KXBTC15M", "--enter-lo",
                                        "11", "--enter-hi", "13", "--conf", "0.9", "--margin",
                                        "0.03"], rp) == 1          # points, not probability
            assert cmd_register_updown(["--name", "UD_X", "--series", "KXINX", "--enter-lo",
                                        "11", "--enter-hi", "13", "--conf", "0.9", "--margin",
                                        "3"], rp) == 1             # no product for KXINX
        assert not rp.exists() and "POINTS" in said.getvalue()
        assert register([updown_rule("UD_HOLD", both, 11, 13, 0.9, 0.03),
                         updown_rule("UD_TP", both, 11, 13, 0.9, 0.03, tp_gain=0.10),
                         updown_rule("UD_PAT", both, 11, 13, 0.9, 0.03, pattern="agree")],
                        rp, named) == ["UD_HOLD", "UD_TP", "UD_PAT"]
        assert unusable_rules(active_rules(rp)) == {}
        # the price-bucket path can never fire on an updown row
        assert candidates(dict(book["KXBTC15M"][0]), now.timestamp(),
                          list(active_rules(rp).values())) == []
        run = dict(rules_path=rp, ledger=lp, depth_fn=depth, heartbeat=None, state=st,
                   regime_fn=lambda: {"regime": "good", "mult": 1.0})

        # cycle 1, 12 minutes left. BTC: the model gives NO ~89%, NO costs 70c + 1.5c fee:
        # UD_HOLD and UD_TP buy NO; UD_PAT wants a bearish signal, the tape shows a
        # hammer (bullish) - skipped. ETH: price on the target, 50/50, 51c asks: no edge.
        s1 = run_cycle(get, now, **run)
        opens = {o["rule"]: o for o in _load_jsonl(lp) if o.get("t") == "open"}
        assert set(opens) == {"UD_HOLD", "UD_TP"} and s1["opened"] == 2, s1
        assert s1["updown"] == {"entered": 2, "no_edge": 3, "ok": 2, "pattern": 1}, s1
        o = opens["UD_TP"]
        lr = math.log(spot["BTC-USD"] / strike)
        p_up = um.fair_up(lr, sigma, 12.0, 0.9)
        assert (o["side"], o["price"], o["contracts"], o["fee"]) == ("no", 0.70, 10, 0.15)
        assert o["p_up"] == round(p_up, 6) and 0.85 < o["p_side"] < 0.93
        assert abs(o["edge"] - ((1 - p_up) - 0.03 - (0.70 + 0.15 / 10))) < 1e-6
        assert (o["kind"], o["mins_left"], o["pat_dir"], o["tp"]) == ("updown", 12.0, 1, 0.80)
        assert opens["UD_HOLD"]["tp"] is None and "hammer" in o["pat_names"]
        assert o["sigma"] == sigma and o["n_ret"] == 1198 and o["strike"] == strike
        # 4 candle pages + 1 spot per series, once; both entries probed one tick inside
        assert len(seen) == 10 and s1["model_errors"] == 0
        assert asked == [("KXBTC15M-W1-00", "no", 0.69)] * 2

        # cycle 2, 10 minutes left: NO can be sold at 81c >= the 80c target. UD_TP sells
        # (the book is asked for OUR side's resting bids at 81c or better), UD_HOLD holds.
        # Nothing is in an entry window, so Coinbase is not asked at all.
        book["KXBTC15M"][0].update(yes_ask=19, yes_bid=17)
        del asked[:], seen[:]
        s2 = run_cycle(get, now + timedelta(minutes=2), **run)
        assert (s2["tp_exits"], s2["closed"], s2["opened"], s2["open_now"]) == (1, 1, 0, 1), s2
        assert asked == [("KXBTC15M-W1-00", "yes", 0.18)] and seen == []
        sold = [r for r in _load_jsonl(lp) if r.get("t") == "close"][0]
        assert (sold["rule"], sold["via"], sold["result"]) == ("UD_TP", "take_profit", None)
        assert sold["exit_price"] == 0.81 and sold["exit_fee"] == kalshi_fee(0.81, 10) == 0.11
        assert sold["pnl"] == round(10 * (0.81 - 0.70) - 0.15 - 0.11, 4) == 0.84 and sold["won"]

        # cycle 3, after the close: Kalshi says NO. UD_HOLD settles as every rule does;
        # the sold position is closed for good and is not settled a second time.
        s3 = run_cycle(get, now + timedelta(minutes=13), **run)
        closes = [r for r in _load_jsonl(lp) if r.get("t") == "close"]
        assert s3["closed"] == 1 and [r["rule"] for r in closes] == ["UD_TP", "UD_HOLD"]
        assert closes[1]["result"] == "no" and closes[1]["pnl"] == round(3.0 - 0.15, 4)
        assert not open_positions(_load_jsonl(lp)) and not duplicate_closes(_load_jsonl(lp))
        res = {r["rule"]: r for r in evaluate(_load_jsonl(lp), active_rules(rp))}
        assert res["UD_TP"]["events"] == res["UD_HOLD"]["events"] == 1
        assert take_profit_exits(_load_jsonl(lp)) == {"UD_TP": 1}

        # a feed that fails is counted and nothing is entered - never a guess
        book["KXBTC15M"] = [mk("KXBTC15M-W2-00", 32, 30, 27)]
        book["KXETH15M"] = []

        def no_candles(url, params=None):
            if "candles" in url:
                raise ConnectionError("coinbase unreachable")
            return get(url, params)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            s4 = run_cycle(no_candles, now + timedelta(minutes=15), **run)
        assert (s4["opened"], s4["model_errors"]) == (0, 1), s4
        assert s4["model_error_streak"] == {"KXBTC15M": 1} and s4["updown"] == {"no_model": 3}
        assert said.getvalue().count("[warn] updown model unavailable") == 1

        # a Coinbase price that arrives long after the Kalshi quote is not used: the
        # wall clock (here a fake one, 4 s a Coinbase request) is read on both sides.
        # A fresh ledger at cycle 1's moment: the same BTC market, 12 minutes left.
        book["KXBTC15M"] = [mk("KXBTC15M-W1-00", 32, 30, 12)]
        tick = [0.0]

        def slow(url, params=None):
            if "coinbase.com" in url:
                tick[0] += 4.0
            return get(url, params)
        st2 = {"clock": lambda: tick[0], "updown_cache": st["updown_cache"]}
        run2 = dict(run, ledger=Path(td) / "ledger2.jsonl", state=st2)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            s5 = run_cycle(slow, now, **run2)
        assert (s5["opened"], s5["updown"]) == (0, {"slow": 3}), s5
        assert s5["model_error_streak"] == {"KXBTC15M": 1} and "8.0 s old" in said.getvalue()
        del st2["clock"]                              # the real clock: milliseconds
        s6 = run_cycle(get, now, **run2)
        assert s6["opened"] == 2 and s6["model_error_streak"] == {}, s6
        assert all(0 <= o["lag_s"] <= UPDOWN_MAX_LAG_S
                   for o in _load_jsonl(run2["ledger"]) if o.get("t") == "open")
        # a number written as a string in a row is named, not left to raise per market
        assert "enter_lo" in updown_problem(dict(updown_rule("X", both, 11, 13, 0.9, 0.03),
                                                 enter_lo="11"))


def _lock_dir() -> Path | None:
    """Where the single-instance lock lives. The lock guards a LEDGER: the shared lock
    folder for the real one (None = lib.single_instance's default, or POLYBOT_LOCK_DIR),
    a folder next to the ledger when this trader was pointed somewhere else - a scratch
    run or a test must neither wait for the live trader nor take its lock."""
    if os.environ.get("POLYBOT_LOCK_DIR") or LEDGER.parent == ROOT / "data":
        return None
    return LEDGER.parent / "locks"


def _log_path() -> Path:
    """The log `run` and `cycle` append to: logs/sleeve_paper.log (or SLEEVE_PAPER_LOG) for
    the real ledger; a file next to the ledger when this trader was pointed somewhere
    else. Like the lock: only the live trader writes the live log."""
    if os.environ.get("SLEEVE_PAPER_LOG") or LEDGER.parent == ROOT / "data":
        return LOG
    return LEDGER.parent / "sleeve_paper.log"


def _only_trader() -> bool:
    """Take the single-instance lock for the life of this process. False = another
    sleeve trader is running on this ledger: stand down. run_cycle reads the ledger at
    the start and appends at the end, so a second process inside that window writes
    every entry and settlement of the cycle a second time - and the ledger is
    append-only. Called from main() only, for `run` and `cycle`: tests and the selftest
    call run_cycle directly and must never be blocked by the live task. If locking
    itself is broken, hold() says so and the trader runs unlocked (fail open)."""
    from lib.single_instance import AlreadyRunning, hold
    try:
        hold("sleeve_paper", _lock_dir())
    except AlreadyRunning as e:
        print(f"not starting: {e}. One sleeve trader per ledger - a second one would "
              f"write every entry and settlement twice.")
        return False
    return True


def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "selftest":
        return _selftest()
    if cmd == "register-probes":
        # --series A,B,C: the probe pair on sleeves YOU chose (pick ones that settle often
        # and are still listing events). Otherwise the catalog's top N by recent settled
        # events - which can be one-off elections that will never list another event.
        if "--series" in args and args.index("--series") + 1 < len(args):
            cat = list(dict.fromkeys(x.strip() for x in
                                     args[args.index("--series") + 1].split(",") if x.strip()))
        else:
            if not CATALOG.exists():
                print("run `py scripts/sleeve_scan.py discover` first (or pass --series A,B)")
                return 1
            top = int(args[args.index("--top") + 1]) if "--top" in args else 20
            cat = [r["series"] for r in json.loads(CATALOG.read_text(encoding="utf-8"))
                   if r["series"] not in EXCLUDED_SERIES][:top]
        skipped = [x for x in cat if x in EXCLUDED_SERIES]
        cat = [x for x in cat if x not in EXCLUDED_SERIES]
        added = register(probe_rules(cat), RULES)
        print(f"registered {len(added)} probe rules on {len(cat)} sleeves (named now)"
              + (f"; skipped {', '.join(skipped)} (traded by paper_trader)" if skipped else ""))
        return 0
    if cmd == "register-nominations":
        if not SCREEN.exists():
            print("run `py scripts/sleeve_scan.py screen` first")
            return 1
        added = register(nomination_rules(json.loads(SCREEN.read_text(encoding="utf-8"))), RULES)
        print(f"registered {len(added)} nomination rule(s): {', '.join(added) or '-'}")
        return 0
    if cmd == "register-rule":
        # A named outside hypothesis (e.g. a friend's method), pre-registered NOW as ONE
        # rule over the series given - or every catalog series starting with --series-prefix.
        def opt(name, default=None):
            return args[args.index(name) + 1] if name in args else default
        prefix, side = opt("--name"), opt("--side", "favorite")
        if not prefix or side not in ("favorite", "longshot", "yes", "no"):
            print("usage: register-rule --name NAME (--series A,B | --series-prefix KXHIGH)"
                  " --side favorite|longshot|yes|no --lo 0.97 --hi 0.995 [--band any]"
                  " [--contracts 10] [--min-hours 6 --max-hours 12] [--thesis TEXT]")
            return 1
        if opt("--series"):
            series = [x.strip() for x in opt("--series").split(",") if x.strip()]
        elif opt("--series-prefix"):
            if not CATALOG.exists():
                print("--series-prefix reads the series catalog, which does not exist yet.")
                print("Run `py scripts/sleeve_scan.py discover` first, or name the series:")
                print("  --series KXHIGHNY,KXHIGHCHI,KXHIGHMIA,...")
                return 1
            series = [r["series"] for r in json.loads(CATALOG.read_text(encoding="utf-8"))
                      if r["series"].startswith(opt("--series-prefix"))]
        else:
            print("give --series A,B (or --series-prefix after sleeve_scan.py discover)")
            return 1
        series = [x for x in dict.fromkeys(series) if x not in EXCLUDED_SERIES]
        if not series:
            print("no series left to trade (the crypto 15-min series belong to paper_trader)")
            return 1
        rule = {"name": prefix, "series": series, "band": opt("--band", "any"),
                "side": side, "lo": float(opt("--lo", 0.97)), "hi": float(opt("--hi", 0.995)),
                "contracts": int(opt("--contracts", NEW_RULE_CONTRACTS)),
                "min_h": float(opt("--min-hours", 0.0)), "max_h": float(opt("--max-hours", 1e9)),
                "source": "named", "thesis": opt("--thesis", f"{prefix}: outside hypothesis")}
        if not register([rule], RULES):
            print(f"{prefix} is already registered - a rule is never redefined. "
                  f"Pick a new name (`py scripts/sleeve_paper.py rules` lists them).")
            return 1
        win = (f", {rule['min_h']:g}-{rule['max_h']:g}h before close"
               if rule["max_h"] < 1e9 or rule["min_h"] > 0 else "")
        print(f"registered {prefix} (named now): ONE rule, ONE test - {side} "
              f"{rule['lo']:g}-{rule['hi']:g}, band {rule['band']}{win}, "
              f"{rule['contracts']} contracts/order, on {len(series)} series: "
              f"{', '.join(series)}")
        if len(series) > 1:
            print("NOTE: each series' event is its own bet - the exact p ASSUMES these series")
            print("settle independently. Never pool series on one underlying (e.g. two S&P 500")
            print("series): their shared outcomes would count twice.")
        return 0
    if cmd == "register-updown":
        return cmd_register_updown(args[1:])
    if cmd == "retire" and len(args) > 1:
        live = active_rules(RULES)
        if args[1] == "--prefix" and len(args) > 2:
            names = sorted(n for n in live if n.startswith(args[2]))
        else:
            names = args[1:]
        missing = [n for n in names if n not in live]
        if not names or missing:
            print(f"no active rule named {', '.join(missing) or args[-1]} - nothing retired "
                  f"(`py scripts/sleeve_paper.py rules` lists them)")
            return 1
        _append(RULES, [{"t": "retire", "name": n, "ts": _iso(_now())} for n in names])
        print(f"retired {len(names)}: {', '.join(names)} (their records stay in the ledger)")
        return 0
    if cmd == "rules":
        return cmd_rules()
    if cmd == "report":
        return cmd_report()
    if cmd in ("cycle", "run") and not _only_trader():
        return 1
    # the paths are passed at call time (run_cycle's defaults were bound at import)
    paths = {"rules_path": RULES, "ledger": LEDGER, "heartbeat": HEARTBEAT}
    if cmd == "cycle":
        log = _log_path()
        try:
            s = run_cycle(log=log, **paths)
        except Exception as e:  # noqa: BLE001 - into the log, then the traceback as before
            _log_line(log, f"[warn] cycle failed: {type(e).__name__}: {e}")
            raise
        _log_line(log, cycle_line(s))
        print(s)
        return 0
    if cmd == "run":
        log = _log_path()
        _say(f"sleeve paper - every {CYCLE_S}s -> {LEDGER}. FORWARD-ONLY, no real orders.",
             log)
        state: dict = {}                 # the heartbeat's streaks live here between cycles
        while True:
            t0 = time.time()
            try:
                _say(cycle_line(run_cycle(state=state, log=log, **paths)), log)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                last = state.get("last") or {}       # what it recorded before it failed
                did = (f" [recorded first: opened={last['opened']} closed={last['closed']}]"
                       if last.get("opened") or last.get("closed") else "")
                _say(f"[warn] cycle failed ({state.get('failed_cycles', 1)} in a row): "
                     f"{type(e).__name__}: {e}{did}", log)
            time.sleep(max(1.0, CYCLE_S - (time.time() - t0)))
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
