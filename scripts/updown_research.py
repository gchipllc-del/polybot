#!/usr/bin/env python3
"""updown_research - what HISTORY says about the "Up or Down" fair-odds method.

WHAT THIS IS. The owner's friend prices Kalshi's 15-minute crypto "Up or Down" markets
with a TradingView indicator (lib/updown_model.py is its exact port). The owner asked
three things about it: WHEN to enter, whether a TAKE-PROFIT helps, and whether textbook
CANDLESTICK patterns add anything. scripts/stage0_collector.py has logged every open
KXBTC15M / KXETH15M market once a minute for months, with settlements, so those three
questions can be asked of the past. This script asks them. It is read-only: it places
nothing, registers nothing, and never writes to a ledger.

WHAT IT CAN AND CANNOT SAY. History can NOMINATE a variant for forward registration; it
can never PROVE one. Every number here was produced after the fact, on quotes logged once
a minute, with the method's constants already known. The indicator's own notes say the
app's prices usually already reflect these odds, so "nothing is nominated" is a valid and
likely answer - and nothing in this file may be tuned to change it. A nominated cell gets
one thing: the exact command that registers it as a forward paper rule, where the record
after registration is the only judge.

HOW THE STUDY IS KEPT HONEST.
  * THE UNIT IS ONE 15-MINUTE WINDOW per series - not one quote, not one market. Every
    strike of a window settles on one price path, so a variant places at most ONE bet per
    window (the largest edge among the window's markets at the first observation where
    any side qualifies), as the trader does.
  * NO LOOKAHEAD. A decision at an observation reads only that row's quotes, strike and
    spot, and candles that had CLOSED by the row's timestamp (candle epoch + 60 <= ts).
    The settlement result is read only to score a bet already decided. The test suite
    perturbs everything after a moment and checks no decision up to it moves.
  * THE MODEL IS NOT TUNED. conf is 0.875 for BTC and ETH - the midpoint of the
    indicator's stated "around 0.85-0.9". 0.85 and 0.90 are printed beside it as
    SENSITIVITY ONLY: they are never cells, are never tested and can never be nominated,
    because choosing the better of three after seeing the result is tuning.
  * REAL COSTS. Entry at the ask on the chosen side (NO ask = 1 - YES bid, as the trader
    books it), the real ceil-to-cent Kalshi fee for a 10-contract order, the same fee
    again on a take-profit exit, which sells at the OBSERVED bid. When the row recorded
    an order book, the order's whole size must be resting at that price (entry and exit
    alike); when it did not, the fill is admitted and COUNTED as unchecked.
  * EVERY CELL THAT COULD BECOME A RULE IS ONE TEST, and Benjamini-Hochberg runs across
    all of them at once (sleeve_scan.bh_select, the house's 10% false-discovery level).
    The number of cells tested is printed: a "significant" cell among hundreds is
    expected by luck alone, which is exactly what the correction is for.
  * A TIME SPLIT. Cells are tested on the first two thirds of the windows by time. The
    last third is then shown for the SAME cells. A cell is NOMINATED only when it
    survives the correction on the first part AND its net is positive on the last part,
    over at least 15 last-part bets (a "positive" mean of three bets confirms nothing).
  * A VARIANT MUST EARN ITS OWN NAME. Where the plain rule makes money, every
    take-profit and every candlestick copy of it makes money too - that is one result,
    not many. So a take-profit cell is a test only when the take-profit really triggered
    (30+ windows), and is not nominated when selling early reliably made less than
    holding; a candlestick cell is not nominated unless the filter picks out the better
    of the plain rule's own bets by more than chance. Both conditions can only remove a
    nomination, never add one. The candlestick condition is a SECOND TEST and is run as
    one: its interval is widened for the number of pattern cells it is asked of, it is
    measured on the first part, and it must hold its sign on the last part. (As one
    plain 95% interval per cell on all the data it let through 2 pattern rules in 60
    simulated studies in which the patterns were noise by construction.)
  * ONE COMMAND PER HYPOTHESIS. Margins 0, 2, 3 and 5 on one entry band are not four
    rules: the bets at margin 5 are a subset of those at margin 0, and 73-97% of them
    are the very same bet. Where a method works at all, dozens of cells are nominated;
    registering each would put dozens of near-copies of one result into the forward
    family every other rule is corrected against, for good (the registry is
    append-only). So at most ONE register command is printed per series, entry band and
    kind of rule (hold / take-profit / candlestick filter): the pre-declared baseline
    margin when it is nominated, otherwise the nominated cell with the most first-part
    bets. The rest are listed as the same bets and are not separately registrable.

THE TABLES.
  A  calibration   Is the model better calibrated than the market, or the same odds?
                   One observation per window; Brier score and log loss for both, with a
                   paired bootstrap interval over windows on the difference.
  B  entry timing  For each minutes-left band (13-11, 11-9, 9-7, 7-5, 5-3, 3-1; a band
                   holds lo <= minutes left < hi) and margin (0, 2, 3, 5 points): windows
                   bet, win rate, net cents per contract after fees, interval, p-value
                   (sleeve_paper.forward_stats - exact for hold-to-settlement).
  C  take-profit   The Table B bets, held to settlement versus sold when the held side's
                   bid at a LATER observation of the same window is at least entry + 5,
                   10, 15 or 20 cents. Compared window by window (take-profit minus
                   hold): a take-profit always changes the variance; it helps the MEAN
                   only if the market overshoots and comes back. The table says which.
  D  candlesticks  The baseline rule (12-minutes-left band, margin 3). First its own
                   bets, split by the candlestick picture at entry: pattern agrees with
                   the bet / conflicts / no signal, and each single pattern seen 30+
                   times. Win rate is shown against the model's OWN probability for
                   those bets, and `lift` says whether the group beat those odds by more
                   than the rest - the question is whether a pattern adds information
                   BEYOND the model. Then the two filters a forward rule can carry
                   (agree, no_conflict), each simulated as a rule and each one cell. D2
                   DESCRIBES the book's bare claim: after a bullish (bearish) pattern
                   completes inside the window, is Up (Down) more frequent than the
                   market's price already says? It nominates nothing, and a row is
                   marked only past a threshold set for the number of rows printed.

KNOWN LIMITS OF THE HISTORY (they are why a nomination is only a nomination): quotes are
sampled about once a minute, so a real order could have met a different price; the
collector logs every minute and the trader cycles every two, so a registered rule sees
every second look and takes roughly 55-90% of the bets its history cell took (measured by
replaying the trader's own decision on the history rows: identical at every row, 535 of
686 / 330 of 507 / 225 of 370 at every second one); a take-profit here sells as
a taker at a sampled bid, where a resting order could have filled earlier and better or
not at all; volatility is one continuous run of the indicator's averages along the
candle file, required to hold at least updown_model.WARMUP_MIN one-minute returns inside
the last 1200 minutes - the same number the live cache would give to within the seed's
0.01% weight, not bit for bit.

THE DATA. Quotes: data/stage0_crypto.jsonl plus its rotation archive (rows older than 30
days move to data/archive/stage0_crypto-YYYY-MM.jsonl.gz; both are read, in order, and a
row present in both is counted once). Candles: Coinbase one-minute candles, downloaded
once by `fetch` into data/candles/<PRODUCT>_1m.jsonl. The dev sandbox reaches neither
Kalshi nor Coinbase: `fetch` takes an injectable get and is tested with a fake; the owner
runs the real thing on the host.

  py scripts/updown_research.py fetch       # download the candles the study needs (resumable)
  py scripts/updown_research.py study       # print the study, write data/updown_study.json
  py scripts/updown_research.py selftest
  options: --log PATH  --archive DIR  --candles DIR  --out PATH
"""
from __future__ import annotations

import bisect
import gzip
import json
import math
import os
import random
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from lib import updown_model as um  # noqa: E402 - needs ROOT on sys.path
from lib.jsonl_io import append_lines  # noqa: E402
import sleeve_paper as sp  # noqa: E402
import stage0_collector as s0  # noqa: E402
from forecast_replay import mean_ci  # noqa: E402
from shadow_book import liftable_depth  # noqa: E402
from sleeve_scan import FDR_Q, bh_select  # noqa: E402

CANDLE_DIR = ROOT / "data" / "candles"
STUDY_OUT = ROOT / "data" / "updown_study.json"

# ---------------------------------------------------------------------------- the design
# Everything below is fixed BEFORE the data is looked at. Changing any of it after seeing
# a study is a new study, and its cells are new tests.
CONTRACTS = sp.NEW_RULE_CONTRACTS          # 10: the size every new forward rule trades
CONF = 0.875                               # midpoint of the indicator's "0.85-0.9"
CONF_SENS = (0.85, 0.90)                   # printed beside it; never a cell
CONFS = (CONF,) + CONF_SENS
BANDS = ((11, 13), (9, 11), (7, 9), (5, 7), (3, 5), (1, 3))   # lo <= minutes left < hi
MARGINS = (0, 2, 3, 5)                     # points (cents of probability)
TP_GAINS = (0.05, 0.10, 0.15, 0.20)        # dollars per contract above the entry ask
BASE_BAND = (11, 13)                       # holds the indicator's 12-minutes-left check
BASE_MARGIN = 3                            # "at least 3 points" on BTC and ETH
PATTERN_RULES = ("agree", "no_conflict")   # the filters a forward rule can carry
PATTERN_LOOKBACK = 3                       # updown_model.pattern_signal's default
SIGMA_BARS = 1200                          # the window the live cache prices from
MAX_LAG_S = 180                            # newest closed candle may be this old, no more
WINDOW_MIN = 15.0
SPLIT = 2.0 / 3.0                          # first part nominates, last part is shown
MIN_CELL = sp.MIN_TESTABLE_EVENTS          # 30 windows on the first part, or no test
MIN_LAST = MIN_CELL // 2                   # 15 bets on the last part, or no confirmation
ALPHA_ONE_SIDED = 0.025                    # the one-sided level of a 95% interval's edge
BOOT = 1000
SEED = 20261214
PAGE_S = um.PAGE_BARS * um.BAR_SECONDS     # one fetch page: 300 minutes
FETCH_LEAD_S = (SIGMA_BARS + um.PAGE_BARS) * um.BAR_SECONDS
FETCH_PAUSE_S = 0.35
FETCH_TRIES = 3


def _num(x) -> float | None:
    """A finite float, or None. bool is refused: True is not a price."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def z_for(looks: int) -> float:
    """The z a one-sided 2.5% claim must reach when `looks` of them are made at once
    (Bonferroni): 1.96 for one look, 2.24 for two, 2.50 for four, 2.73 for eight. An
    interval "above zero" at 1.96 is a 2.5% event; asked of four cells it is a 10% one."""
    return NormalDist().inv_cdf(1.0 - ALPHA_ONE_SIDED / max(1, int(looks)))


def _epoch(iso) -> float | None:
    """An ISO-8601 stamp as epoch seconds; None for anything else. No zone = UTC."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _day(ts) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------- candles
class Candles:
    """One product's closed one-minute bars, with the indicator's two volatility averages
    run ONCE along the whole series so any moment's sigma is a lookup, not a re-run.

    Why not call updown_model.sigma_from_closes at every observation: months of
    observations times 1200 bars each is hundreds of millions of steps in pure Python.
    The recursion is the same one (same constants, imported; same rule that only bars
    exactly 60 s apart make a return), run from the first bar on file, and the tests pin
    it to sigma_from_closes - equal on a whole prefix, and within a hair on the last 1200
    bars, which is what the live cache holds.

    sigma_at(ts) answers only from bars that had closed by ts, and refuses (None) when
    the newest of them ended more than MAX_LAG_S before ts - a hole in the candle file
    must not price a market off a volatility that had stopped updating - or when fewer
    than WARMUP_MIN one-minute returns lie inside the last SIGMA_BARS minutes.
    """

    def __init__(self, bars):
        seen: dict[int, tuple] = {}
        for b in bars or ():
            try:
                t = _num(b[0])
                o, h, l, c = (_num(v) for v in b[1:5])
            except (TypeError, IndexError, KeyError, ValueError):
                continue
            if t is None or None in (o, h, l, c) or min(o, h, l, c) <= 0:
                continue
            if t != int(t) or int(t) % um.BAR_SECONDS or h < max(o, c) or l > min(o, c):
                continue
            seen[int(t)] = (int(t), o, h, l, c)          # a re-fetched minute: last wins
        self.bars = [seen[t] for t in sorted(seen)]
        self.t = [b[0] for b in self.bars]
        n = len(self.bars)
        self._sig: list[float | None] = [None] * n
        self._cnt = [0] * n          # one-minute returns up to and including bar i
        self._run = [1] * n          # consecutive-minute bars ending at bar i
        self._pat: dict[int, dict] = {}
        vf = vs = None
        cnt = 0
        for i in range(1, n):
            if self.t[i] - self.t[i - 1] == um.BAR_SECONDS:
                self._run[i] = self._run[i - 1] + 1
                r2 = math.log(self.bars[i][4] / self.bars[i - 1][4]) ** 2
                if vf is None:
                    vf = vs = r2
                else:
                    vf += um.ALPHA_FAST * ((min(r2, um.CAP2 * vf) if vf > 0 else r2) - vf)
                    vs += um.ALPHA_SLOW * ((min(r2, um.CAP2 * vs) if vs > 0 else r2) - vs)
                cnt += 1
            self._cnt[i] = cnt
            if vf is not None:
                self._sig[i] = math.sqrt(0.5 * vf + 0.5 * vs)

    def __len__(self) -> int:
        return len(self.bars)

    def index_at(self, ts) -> int:
        """Index of the newest bar CLOSED by ts (epoch + 60 <= ts), or -1."""
        return bisect.bisect_right(self.t, ts - um.BAR_SECONDS) - 1

    def fresh_index(self, ts) -> int:
        """index_at, or -1 when that bar ended more than MAX_LAG_S before ts."""
        i = self.index_at(ts)
        if i < 0 or ts - (self.t[i] + um.BAR_SECONDS) > MAX_LAG_S:
            return -1
        return i

    def sigma_at(self, ts) -> tuple[float | None, int]:
        """(sigma per minute, one-minute returns inside the last SIGMA_BARS minutes)."""
        i = self.fresh_index(ts)
        if i < 0:
            return None, 0
        j0 = bisect.bisect_left(self.t, self.t[i] - (SIGMA_BARS - 1) * um.BAR_SECONDS)
        n = self._cnt[i] - self._cnt[j0]
        if n < um.WARMUP_MIN:
            return None, n
        return self._sig[i], n

    def _tail(self, i: int) -> list[tuple]:
        """The bars a pattern ending at bar i may read: at most 8, consecutive minutes
        only. A pattern drawn across a hole in the data is not a pattern."""
        k = min(self._run[i], um.TREND_BARS + 3)
        return self.bars[i - k + 1:i + 1]

    def patterns_on(self, i: int) -> dict:
        """What completes ON bar i alone -> {"dir", "names", "pairs"} (cached)."""
        got = self._pat.get(i)
        if got is None:
            pairs = um.detect_patterns(self._tail(i)) if i >= 0 else []
            dirs = {d for _, d in pairs if d}
            got = {"dir": dirs.pop() if len(dirs) == 1 else 0,
                   "names": [n for n, _ in pairs], "pairs": pairs}
            self._pat[i] = got
        return got

    def signal_at(self, ts) -> dict:
        """The filter a rule reads at ts: updown_model.pattern_signal's answer over the
        last PATTERN_LOOKBACK closed bars -> {"dir", "names", "pairs"}. dir is +1 when
        every directional pattern is bullish, -1 when every one is bearish, else 0."""
        i = self.fresh_index(ts)
        if i < 0:
            return {"dir": 0, "names": [], "pairs": []}
        names, pairs, dirs = [], [], set()
        for back in range(min(PATTERN_LOOKBACK, self._run[i]) - 1, -1, -1):
            for name, d in self.patterns_on(i - back)["pairs"]:
                if name not in names:
                    names.append(name)
                    pairs.append((name, d))
                if d:
                    dirs.add(d)
        return {"dir": dirs.pop() if len(dirs) == 1 else 0, "names": names, "pairs": pairs}


def candle_path(directory: Path, product: str) -> Path:
    return Path(directory) / f"{product}_1m.jsonl"


def read_candle_file(path: Path) -> tuple[list[tuple], set[int], int]:
    """A candle file -> (bars, pages done, bad lines).

    The file is append-only and holds two kinds of line: a candle, [epoch, o, h, l, c],
    and a page marker, {"page": start, ...}, written after a page that was fully in the
    past came back whole. `fetch` skips marked pages - Coinbase omits a minute with no
    trades, so "300 bars on disk" cannot be the test for "this page is done". A torn or
    foreign line costs only itself; a missing file is an empty one."""
    bars: list[tuple] = []
    pages: set[int] = set()
    bad = 0
    try:
        f = open(path, "rb")
    except OSError:
        return bars, pages, bad
    with f:
        for raw in f:
            if not raw.strip():
                continue
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                bad += 1
                continue
            if isinstance(d, list) and len(d) >= 5:
                bars.append(tuple(d[:5]))
            elif isinstance(d, dict) and _num(d.get("page")) is not None:
                pages.add(int(d["page"]))
            else:
                bad += 1
    return bars, pages, bad


# ---------------------------------------------------------------------------- fetch
_NotCandles = um.NotCandles
"""Coinbase answered with something that is not a list of candles (an error object, a
rate-limit message). updown_model.fetch_candles raises it - for the trader and for this
script alike - so an old page is never marked done with nothing in it."""


def _default_get(url: str, params: dict | None = None):
    import requests
    r = requests.get(url, params=params or {}, timeout=20,
                     headers={"User-Agent": "candle-fetch/1.0"})
    r.raise_for_status()
    return r.json()


def fetch_range(product: str, start, end, get, path: Path, now_ts=None, sleep=time.sleep,
                pause: float = FETCH_PAUSE_S, say=print) -> dict:
    """Download one-minute candles for [start, end] into `path`. Resumable.

    The span is cut into fixed pages of 300 minutes on a grid that never moves (page k
    starts at k * 18000 s), each one request (Coinbase's limit). A page already marked
    done in the file is skipped without a request. A page is marked only when it lies
    wholly in the past and came back as a non-empty list; the page still being written
    by the present, and an empty one, are fetched again next run (their bars are simply
    re-read - the loader keeps one bar per minute). A minute still forming is never
    stored. Each page gets FETCH_TRIES attempts; when one page keeps failing the product
    stops THERE, keeping everything already written, and the next run picks up at the
    same page. Returns counters; "complete" is True when no page was left unfetched."""
    now_ts = time.time() if now_ts is None else now_ts
    end = min(int(end), int(now_ts))
    _, done, _ = read_candle_file(path)
    c = {"product": product, "requests": 0, "pages": 0, "skipped": 0, "bars": 0,
         "empty": 0, "errors": 0, "complete": True, "stopped_at": None}

    first = int(start) // PAGE_S * PAGE_S
    for page in range(first, end + 1, PAGE_S):
        if page in done:
            c["skipped"] += 1
            continue
        page_end = page + PAGE_S - um.BAR_SECONDS
        rows = None
        for attempt in range(1, FETCH_TRIES + 1):
            c["requests"] += 1
            try:
                rows = um.fetch_candles(product, get, page, page_end)
                break
            except Exception as e:  # noqa: BLE001 - counted; the run stops if it persists
                c["errors"] += 1
                say(f"  [warn] {product} page {_day(page)}: {type(e).__name__}: {e}"[:160])
                sleep(pause * 4 * attempt)
        if rows is None:
            c["complete"], c["stopped_at"] = False, page
            break
        keep = [b for b in rows
                if page <= b[0] <= page_end and b[0] + um.BAR_SECONDS <= now_ts]
        lines = [json.dumps(list(b), separators=(",", ":")) for b in keep]
        whole = page_end + um.BAR_SECONDS <= now_ts
        if whole and keep:
            lines.append(json.dumps({"page": page, "n": len(keep)}, separators=(",", ":")))
        elif whole:
            c["empty"] += 1
        append_lines(path, lines)
        c["pages"] += 1
        c["bars"] += len(keep)
        sleep(pause)
    return c


def wanted_spans(windows: dict) -> dict[str, tuple[int, int]]:
    """product -> (first second, last second) of candles the study needs: from
    FETCH_LEAD_S before the first observation (so the first window already has a settled
    volatility) to the last window's close."""
    out: dict[str, tuple[int, int]] = {}
    for w in windows.values():
        product = um.PRODUCTS.get(w.series)
        if product is None:
            continue
        first = min(o.ts for obs in w.markets.values() for o in obs)
        lo, hi = out.get(product, (first, w.close))
        out[product] = (int(min(lo, first)), int(max(hi, w.close)))
    return {p: (lo - FETCH_LEAD_S, hi) for p, (lo, hi) in out.items()}


# ---------------------------------------------------------------------------- stage0 rows
class Obs(NamedTuple):
    """One logged minute of one market, reduced to what the study reads. depth_yes /
    depth_no: contracts resting AT the price for a 10-lot buying that side at its ask
    (None = the row recorded no usable book)."""
    ts: float
    tm: float                    # minutes left
    yb: float | None
    ya: float | None
    spot: float | None
    strike: float | None
    depth_yes: float | None
    depth_no: float | None


class Window:
    """One 15-minute window of one series: its markets' observations and their results."""
    __slots__ = ("series", "close", "markets", "results", "steps")

    def __init__(self, series: str, close: int):
        self.series, self.close = series, close
        self.markets: dict[str, list[Obs]] = {}
        self.results: dict[str, str] = {}
        self.steps: list[tuple[float, list[tuple[str, int]]]] = []

    @property
    def event(self) -> str:
        return f"{self.series}@{self.close}"


def stage0_parts(log: Path, archive: Path | None = None) -> list[Path]:
    """The files that hold the collector's history, oldest first: every monthly archive
    (stage0_collector.rotate_log moves rows older than 30 days to
    <archive>/<log stem>-YYYY-MM.jsonl.gz), then the live log."""
    log = Path(log)
    arch = Path(archive) if archive else s0._archive_dir(log)
    parts = sorted(arch.glob(f"{log.stem}-????-??.jsonl.gz")) if arch.exists() else []
    return parts + ([log] if log.exists() else [])


def iter_stage0(parts, problems: list | None = None):
    """Every parseable row of the given files, streamed. Undecodable bytes are replaced,
    a line that is not JSON is skipped, and a file that cannot be read to its end (a
    truncated archive, one that is not gzip at all) gives what it could before failing.
    Never raised - but never silent either: each file that failed, and each that held no
    line at all, is appended to `problems` as {"file", "lines", "why"}, and the caller
    says so. A study built on two thirds of an archive must not read as built on all of
    it: "unreadable 2" in the coverage line was the only trace."""
    for part in parts:
        opener = gzip.open if str(part).endswith(".gz") else open
        lines, why = 0, None
        try:
            with opener(part, "rb") as f:
                for raw in f:
                    lines += 1
                    try:
                        yield json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        yield None
        except (OSError, EOFError, zlib.error) as e:
            why = f"{type(e).__name__}: {e}"[:120]
            yield None
        if problems is not None and (why is not None or lines == 0):
            problems.append({"file": str(part), "lines": lines,
                             "why": why or "holds no lines"})


def _formed(yb, ya) -> bool:
    """A real two-sided quote - the trader's own test (sleeve_paper.candidates)."""
    return (yb is not None and ya is not None
            and 0.01 <= yb < ya <= 0.99 and ya - yb <= sp.MAX_SPREAD)


def build_windows(rows) -> tuple[dict, dict]:
    """Collector rows -> ({(series, close epoch): Window}, counters).

    Robust by construction: a row that is not a dict, has no ticker, no time, no close,
    or belongs to a series the model has no product for, is counted and skipped. An
    observation outside its own window (more than 15 minutes left, or none) is not part
    of the window. Quotes, spot and strike may be missing on a kept row - it then cannot
    be priced, but its bid can still be a take-profit exit. A row seen twice (the
    archive and the live log can overlap across an interrupted rotation) counts once."""
    c = {"rows": 0, "bad_rows": 0, "obs": 0, "dup_obs": 0, "other_series": 0,
         "outside_window": 0, "no_spot": 0, "no_strike": 0, "no_quote": 0, "with_book": 0,
         "settles": 0, "settle_conflicts": 0}
    windows: dict[tuple, Window] = {}
    seen: set[tuple] = set()
    settles: dict[str, str] = {}
    where: dict[str, tuple] = {}
    for row in rows:
        c["rows"] += 1
        if not isinstance(row, dict):
            c["bad_rows"] += 1
            continue
        kind, ticker = row.get("t"), row.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            c["bad_rows"] += 1
            continue
        if kind == "settle":
            res = row.get("result")
            if res not in ("yes", "no"):
                c["bad_rows"] += 1
            elif settles.setdefault(ticker, res) != res:
                c["settle_conflicts"] += 1
            continue
        if kind != "obs":
            c["bad_rows"] += 1
            continue
        series = row.get("series")
        if not isinstance(series, str):          # a list here is unhashable: bad, not fatal
            c["bad_rows"] += 1
            continue
        if series not in um.PRODUCTS:
            c["other_series"] += 1
            continue
        ts, close = _epoch(row.get("ts")), _epoch(row.get("close_ts"))
        if ts is not None and close is None and _num(row.get("mins_left")) is not None:
            close = round((ts + float(row["mins_left"]) * 60.0) / 60.0) * 60.0
        if ts is None or close is None:
            c["bad_rows"] += 1
            continue
        tm = (close - ts) / 60.0
        if not 0.0 < tm <= WINDOW_MIN:
            c["outside_window"] += 1
            continue
        if (ticker, ts) in seen:
            c["dup_obs"] += 1
            continue
        seen.add((ticker, ts))
        yb, ya = _num(row.get("yes_bid")), _num(row.get("yes_ask"))
        spot, strike = _num(row.get("spot")), _num(row.get("strike"))
        spot = spot if spot and spot > 0 else None
        strike = strike if strike and strike > 0 else None
        c["no_spot"] += spot is None
        c["no_strike"] += strike is None
        c["no_quote"] += not _formed(yb, ya)
        dy = dn = None
        book = row.get("book")
        if isinstance(book, dict) and _formed(yb, ya):
            # one tick INSIDE the ask: liftable_depth forgives a tick of skew, which is
            # right for a 1-lot and wrong for a sized order booked at the ask itself
            dy = liftable_depth(book, "yes", round(ya - 0.01, 4))
            dn = liftable_depth(book, "no", round(1.0 - yb - 0.01, 4))
            if dy is None or dn is None:
                dy = dn = None
            else:
                c["with_book"] += 1
        key = (series, int(round(close)))
        prev = where.setdefault(ticker, key)
        if prev != key:                      # one ticker, two closes: keep the first
            c["bad_rows"] += 1
            continue
        w = windows.get(key)
        if w is None:
            w = windows[key] = Window(series, key[1])
        w.markets.setdefault(ticker, []).append(Obs(ts, tm, yb, ya, spot, strike, dy, dn))
        c["obs"] += 1
    for w in windows.values():
        merged: dict[float, list[tuple[str, int]]] = {}
        for ticker in sorted(w.markets):
            w.markets[ticker].sort(key=lambda o: o.ts)
            for i, o in enumerate(w.markets[ticker]):
                merged.setdefault(o.ts, []).append((ticker, i))
            if ticker in settles:
                w.results[ticker] = settles[ticker]
        w.steps = sorted(merged.items())
    c["settles"] = len(settles)
    return windows, c


# ---------------------------------------------------------------------------- pricing
class Px(NamedTuple):
    """What the model says about one observation, from information available AT it."""
    lr: float
    sigma: float
    p: tuple                     # P(Up) per conf in CONFS (None where it cannot be priced)
    yes_cost: float              # ask + fee per contract, all-in
    no_cost: float
    no_ask: float


def fee_pc(price: float) -> float:
    """The real fee PER CONTRACT of one CONTRACTS-sized order at `price`: Kalshi rounds
    the order's fee up to the cent, so a 10-lot at 50c pays 18c - 1.8c a contract."""
    return sp.kalshi_fee(price, CONTRACTS) / CONTRACTS


def price_obs(o: Obs, candles: Candles | None) -> Px | None:
    """The model's view of one observation, or None when it cannot be priced: no formed
    quote, no spot or strike, no candles, or a volatility that is missing, stale or not
    warmed up. Reads the row and candles closed by o.ts - nothing else."""
    if candles is None or o.spot is None or o.strike is None or not _formed(o.yb, o.ya):
        return None
    sigma, _ = candles.sigma_at(o.ts)
    if sigma is None or sigma <= 0:
        return None
    lr = math.log(o.spot / o.strike)
    ps = tuple(um.fair_up(lr, sigma, o.tm, conf) for conf in CONFS)
    if ps[0] is None:
        return None
    na = round(1.0 - o.yb, 4)
    return Px(lr, sigma, ps, o.ya + fee_pc(o.ya), na + fee_pc(na), na)


def pattern_ok(filt: str | None, sig: dict, side: str) -> bool:
    """Does the candlestick picture at entry pass the filter?

    The two filters a forward rule can carry (sleeve_paper's --pattern, same meaning):
      "agree"        every directional pattern points the way of the bet
      "no_conflict"  no signal against the bet: agreeing, or no direction at all
    Three more, used only to DESCRIBE the plain rule's bets in Table D:
      "conflict"     every directional pattern points against the bet
      "no_signal"    no direction: no pattern, a neutral one only, or a mixed picture
      <name>         that pattern is among those seen and does not point against the bet
    None is no filter.
    """
    if filt is None:
        return True
    want = 1 if side == "yes" else -1
    if filt == "agree":
        return sig["dir"] == want
    if filt == "no_conflict":
        return sig["dir"] != -want
    if filt == "conflict":
        return sig["dir"] == -want
    if filt == "no_signal":
        return sig["dir"] == 0
    return any(n == filt and d in (0, want) for n, d in sig["pairs"])


class Study:
    """Windows + candles, priced once; every variant's bets are found from that."""

    def __init__(self, windows: dict, candles: dict):
        self.windows = windows
        self.candles = candles                       # product -> Candles
        self.order = sorted(windows, key=lambda k: (windows[k].close, k[0]))
        self.px: dict[tuple, dict[str, list]] = {}
        for key in self.order:
            w = windows[key]
            cs = candles.get(um.PRODUCTS.get(w.series))
            self.px[key] = {tk: [price_obs(o, cs) for o in obs]
                            for tk, obs in w.markets.items()}
        closes = [windows[k].close for k in self.order]
        self.cut = closes[int(len(closes) * SPLIT)] if closes else 0

    def candles_of(self, w: Window) -> Candles | None:
        return self.candles.get(um.PRODUCTS.get(w.series))

    def entry(self, key, lo, hi, conf_i: int = 0, margin: int = BASE_MARGIN,
              filt: str | None = None) -> dict | None:
        """The ONE bet a variant places in a window, or None.

        Observations are walked in time order; only those with lo <= minutes left < hi
        are looked at. At the first moment any market of the window qualifies, the
        market with the largest edge is taken and the walk stops - nothing after that
        moment is read. A market qualifies when the model can price it, it is not "too
        close to call", a side's all-in cost is below p_side - margin
        (updown_model.pick_side), the recorded book (if any) holds the whole order at
        the ask, and the candlestick filter (if any) passes."""
        w = self.windows[key]
        px = self.px[key]
        cs = self.candles_of(w)
        for ts, group in w.steps:
            best = None
            for ticker, i in group:
                o, p = w.markets[ticker][i], px[ticker][i]
                if p is None or not lo <= o.tm < hi or p.p[conf_i] is None:
                    continue
                if um.too_close(p.lr, o.tm):
                    continue
                pick = um.pick_side(p.p[conf_i], p.yes_cost, p.no_cost, margin / 100.0)
                if pick is None:
                    continue
                side, edge = pick
                depth = o.depth_yes if side == "yes" else o.depth_no
                if depth is not None and depth < CONTRACTS:
                    continue                          # the book could not fill the order
                sig = cs.signal_at(ts) if cs is not None else {"dir": 0, "names": [],
                                                               "pairs": []}
                if not pattern_ok(filt, sig, side):
                    continue
                if best is None or edge > best["edge"]:
                    ask = o.ya if side == "yes" else p.no_ask
                    best = {"event": w.event, "series": w.series, "close": w.close,
                            "ts": ts, "tm": o.tm, "ticker": ticker, "i": i, "side": side,
                            "ask": ask, "edge": edge,
                            "p_side": p.p[conf_i] if side == "yes" else 1 - p.p[conf_i],
                            "gated": depth is not None, "pattern_dir": sig["dir"],
                            "patterns": list(sig["names"]), "sig": sig}
            if best is not None:
                return best
        return None

    def entries(self, series, lo, hi, conf_i=0, margin=BASE_MARGIN, filt=None) -> list[dict]:
        out = []
        for key in self.order:
            if key[0] == series:
                e = self.entry(key, lo, hi, conf_i, margin, filt)
                if e is not None:
                    out.append(e)
        return out


# ---------------------------------------------------------------------------- scoring
def hold_trade(e: dict, result: str) -> dict:
    """A bet held to settlement, in forward_stats' shape. Dollars at CONTRACTS."""
    fee = sp.kalshi_fee(e["ask"], CONTRACTS)
    won = result == e["side"]
    pnl = (CONTRACTS * (1.0 - e["ask"]) if won else -CONTRACTS * e["ask"]) - fee
    return {"event": e["event"], "close": e["close"], "won": won, "ask": e["ask"],
            "pnl": pnl, "pnl_pc": pnl / CONTRACTS, "fee_pc": fee / CONTRACTS,
            "p_side": e["p_side"], "gated": e["gated"], "exit": None}


def tp_exit(obs: list[Obs], i_entry: int, side: str, ask: float, gain: float):
    """The take-profit of a bet entered at obs[i_entry] -> (obs index, bid, book seen),
    or None when it never triggers.

    Walks LATER observations of the same market. It triggers at the first one where the
    held side's bid (YES bid; for NO, 1 - YES ask) is at least ask + gain, and sells at
    that observed bid. When the row recorded a book, the whole order must be resting at
    that bid - selling YES at its bid meets the same resting orders as buying NO at its
    ask, so the depth is the opposite side's - and a row whose book is too thin is
    passed over. With no book recorded the exit is taken and reported as unchecked."""
    for j in range(i_entry + 1, len(obs)):
        o = obs[j]
        if o.yb is None or o.ya is None or not 0.0 < o.yb < o.ya < 1.0:
            continue
        bid = o.yb if side == "yes" else round(1.0 - o.ya, 4)
        if bid + 1e-9 < ask + gain:
            continue
        depth = o.depth_no if side == "yes" else o.depth_yes
        if depth is not None and depth < CONTRACTS:
            continue
        return j, bid, depth is not None
    return None


def tp_trade(e: dict, result: str, obs: list[Obs], gain: float) -> dict:
    """The same bet with a take-profit: sold at the observed bid with the exit fee
    charged if it triggers, otherwise exactly the held trade."""
    t = hold_trade(e, result)
    hit = tp_exit(obs, e["i"], e["side"], e["ask"], gain)
    if hit is None:
        return t
    _, bid, checked = hit
    fee_in, fee_out = sp.kalshi_fee(e["ask"], CONTRACTS), sp.kalshi_fee(bid, CONTRACTS)
    pnl = CONTRACTS * (bid - e["ask"]) - fee_in - fee_out
    return dict(t, won=pnl > 0, pnl=pnl, pnl_pc=pnl / CONTRACTS,
                exit={"bid": bid, "checked": checked})


def light_stats(trades: list[dict]) -> dict:
    """n, win rate, mean net per contract and its interval - no p-value."""
    m, lo, hi = mean_ci([t["pnl_pc"] for t in trades])
    return {"n": len(trades), "wr": (sum(t["won"] for t in trades) / len(trades)
                                     if trades else None),
            "mean": m, "lo": lo, "hi": hi}


def tested_stats(trades: list[dict]) -> dict:
    """light_stats plus the one-sided p that the cell makes money, from the house scorer
    (sleeve_paper.forward_stats): an exact Poisson-binomial tail when every trade was
    held to settlement, the null-variance-floored normal test otherwise."""
    st = light_stats(trades)
    if not trades:
        return dict(st, p=1.0, test="none")
    fs = sp.forward_stats(trades)
    held = all(t["exit"] is None for t in trades)
    losses = sum(1 for t in trades if not t["won"])
    exact = held and sp._pb_exact(len(trades), losses)
    return dict(st, p=fs["p"], test="exact" if exact else "approx")


def score_cell(cell: dict, trades: list[dict], cut: float) -> dict:
    """Fill a cell: all windows, the first part (tested) and the last part (shown)."""
    first = [t for t in trades if t["close"] < cut]
    last = [t for t in trades if t["close"] >= cut]
    cell.update(all=light_stats(trades), first=tested_stats(first), last=light_stats(last),
                ungated=sum(1 for t in trades if not t["gated"]),
                testable=len(first) >= MIN_CELL, survives=False, nominated=False)
    return cell


def nominate(cells: list[dict]) -> int:
    """Benjamini-Hochberg across EVERY testable cell at once, then the time split.

    Testable = at least MIN_CELL windows bet on the first part (a count, not an outcome,
    so the choice of what to test cannot favour a lucky cell). A cell is NOMINATED only
    when its first-part p survives the correction, its first-part net is positive, AND
    its last-part net is positive too, over at least MIN_LAST bets: a last part of three
    bets with a positive mean is not a confirmation, and counted as one before.

    A TAKE-PROFIT cell carries two more conditions, both of which only ever remove a
    nomination. It is a test only when the take-profit actually triggered in at least
    MIN_CELL first-part windows: one that never triggers IS the hold rule under another
    name, and would be the same result counted twice. And it is not nominated when
    selling early reliably made LESS than holding (the paired interval is below zero): a
    rule that still earns, but earns less than its own plain version, is not a variant
    worth a forward slot.

    A CANDLESTICK cell likewise: it is not nominated unless the filter picks out the
    better of the baseline's own bets by more than chance (lift_gate). Where the plain
    rule earns, every filtered copy of it earns as well; that is the plain rule's
    result, and registering five copies of it would spend five forward tests on one
    hypothesis. Returns the number of cells tested."""
    idx = [i for i, c in enumerate(cells) if c["testable"]]
    keep = bh_select([cells[i]["first"]["p"] for i in idx]) if idx else set()
    for j, i in enumerate(idx):
        c = cells[i]
        c["survives"] = j in keep and c["first"]["mean"] > 0
        c["nominated"] = bool(c["survives"] and c["last"]["n"] >= MIN_LAST
                              and c["last"]["mean"] > 0
                              and not c.get("worse_than_hold")
                              and not c.get("no_better_than_baseline"))
    return len(idx)


def _short(series: str) -> str:
    return series.replace("KX", "").replace("15M", "")


def rule_name(cell: dict) -> str:
    """The forward rule name of a cell: UD_<coin>_E<hi>_<lo>_M<margin>[_P..][_TP..]."""
    name = f"UD_{_short(cell['series'])}_E{cell['hi']}_{cell['lo']}_M{cell['margin']}"
    if cell.get("pattern"):
        name += "_P" + cell["pattern"].upper().replace("_", "")
    if cell.get("tp_gain"):
        name += f"_TP{round(cell['tp_gain'] * 100)}"
    return name


def advise(cells: list[dict]) -> list[dict]:
    """Of the nominated cells, the ones worth a forward rule: at most ONE per series,
    entry band and kind of rule (Table B hold / C take-profit / D candlestick filter).

    Nominated cells on one band are not separate findings. Margin 5's bets are a subset
    of margin 0's (measured: every window bet at margin 5 was bet at margin 0, and 73-97%
    were the very same minute and side); take-profits of +5c to +20c sell the same
    entries. In a market the method beats, 28-48 cells were nominated and each printed
    its own register command - 48 near-copies of one result, every one of them enlarging
    for good the family all forward rules are corrected in.

    The choice is fixed in advance and reads no outcome:
      hold         the baseline margin (BASE_MARGIN) if it is nominated, else the cell
                   with the most first-part bets (ties: the smaller margin)
      take-profit  the same choice of margin, then the gain that triggered in the most
                   first-part windows (ties: the smaller gain)
      candlestick  the first of PATTERN_RULES that is nominated ("agree" - the owner's
                   question, a signal REQUIRED - before "no_conflict", which is mostly
                   the plain rule again)
    The chosen cell gets advised=True; every other nominated cell of its group gets
    same_bets_as=<the chosen rule's name>. Returns the chosen cells in table order."""
    groups: dict[tuple, list[dict]] = {}
    for c in cells:
        c["advised"], c["same_bets_as"] = False, None
        if c["nominated"]:
            groups.setdefault((c["series"], c["lo"], c["hi"], c["table"]), []).append(c)
    for (_, _, _, table), group in groups.items():
        def rank(c):
            base = c["margin"] != BASE_MARGIN              # False sorts first
            if table == "C":
                return (base, -c["first"]["n"], c["margin"], -c.get("exits_first", 0),
                        c["tp_gain"])
            if table == "D":
                return (PATTERN_RULES.index(c["pattern"]),)
            return (base, -c["first"]["n"], c["margin"])
        best = min(group, key=rank)
        best["advised"] = True
        for c in group:
            if c is not best:
                c["same_bets_as"] = rule_name(best)
    return [c for c in cells if c["advised"]]


def register_command(cell: dict, span: str) -> str:
    """The exact line that registers a nominated cell as a forward paper rule."""
    name = rule_name(cell)
    parts = ["py scripts\\sleeve_paper.py register-updown", f"--name {name}",
             f"--series {cell['series']}", f"--enter-lo {cell['lo']}",
             f"--enter-hi {cell['hi']}", f"--conf {cell['conf']}",
             f"--margin {cell['margin']}"]
    if cell.get("pattern"):
        parts.append(f"--pattern {cell['pattern']}")
    if cell.get("tp_gain"):
        parts.append(f"--tp-gain {cell['tp_gain']:.2f}")
    f, l = cell["first"], cell["last"]
    thesis = (f"Nominated by updown_research on history {span}: first part "
              f"{f['n']} windows {f['mean'] * 100:+.1f}c/contract p={f['p']:.4f}, last part "
              f"{l['n']} windows {l['mean'] * 100:+.1f}c/contract. History only nominates; "
              f"this forward record decides.")
    return " ".join(parts) + f' --thesis "{thesis}"'


# ---------------------------------------------------------------------------- table A
def _clamp(p: float) -> float:
    return min(0.99, max(0.01, p))


def _boot_ci(diffs: list[float], rng: random.Random, n_boot: int = BOOT):
    """Percentile 95% interval of the mean of paired per-window differences."""
    n = len(diffs)
    if n < 2:
        return None, None
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(n_boot))
    return means[int(0.025 * n_boot)], means[min(n_boot - 1, int(0.975 * n_boot))]


def calibration(study: Study, series: str, rng: random.Random, n_boot: int = BOOT) -> dict:
    """Model against market, one observation per settled window per band.

    The observation is the first one in the band the model can price; the market's
    probability of Up is the YES mid (the ask alone overstates it by half the spread,
    and is shown beside it). Brier and log loss are means over windows; `diff` is model
    minus market (negative = the model is the better forecaster), with a paired
    bootstrap interval over windows. The decile table is for the baseline band."""
    out = {"bands": [], "deciles": []}
    for lo, hi in BANDS:
        rows = []
        for key in study.order:
            w = study.windows[key]
            if key[0] != series:
                continue
            got = None
            for _, group in w.steps:
                for ticker, i in group:
                    o, p = w.markets[ticker][i], study.px[key][ticker][i]
                    if p is not None and lo <= o.tm < hi and ticker in w.results:
                        got = (p.p[0], (o.yb + o.ya) / 2.0, o.ya,
                               1.0 if w.results[ticker] == "yes" else 0.0)
                        break
                if got:
                    break
            if got:
                rows.append(got)
        n = len(rows)
        band = {"lo": lo, "hi": hi, "n": n}
        if n:
            bm = [(m - y) ** 2 for m, _, _, y in rows]
            bk = [(k - y) ** 2 for _, k, _, y in rows]
            lm = [-math.log(_clamp(m) if y else 1 - _clamp(m)) for m, _, _, y in rows]
            lk = [-math.log(_clamp(k) if y else 1 - _clamp(k)) for _, k, _, y in rows]
            db = [a - b for a, b in zip(bm, bk)]
            dl = [a - b for a, b in zip(lm, lk)]
            b_lo, b_hi = _boot_ci(db, rng, n_boot)
            l_lo, l_hi = _boot_ci(dl, rng, n_boot)
            band.update(brier_model=sum(bm) / n, brier_market=sum(bk) / n,
                        brier_diff=sum(db) / n, brier_lo=b_lo, brier_hi=b_hi,
                        logloss_model=sum(lm) / n, logloss_market=sum(lk) / n,
                        logloss_diff=sum(dl) / n, logloss_lo=l_lo, logloss_hi=l_hi)
        out["bands"].append(band)
        if (lo, hi) == BASE_BAND:
            for which, col in (("model", 0), ("market", 1)):
                for d in range(10):
                    sel = [r for r in rows if min(9, int(r[col] * 10)) == d]
                    if sel:
                        k = len(sel)
                        out["deciles"].append({
                            "by": which, "bin": f"{d * 10}-{d * 10 + 10}%", "n": k,
                            "model": sum(r[0] for r in sel) / k,
                            "market": sum(r[1] for r in sel) / k,
                            "ask": sum(r[2] for r in sel) / k,
                            "up": sum(r[3] for r in sel) / k})
    return out


# ---------------------------------------------------------------------------- table D2
def _z(hits: float, probs: list[float]) -> float | None:
    """(observed - expected) / sd for a count of independent events with those odds."""
    var = sum(p * (1 - p) for p in probs)
    return (hits - sum(probs)) / math.sqrt(var) if var > 0 else None


def pattern_lift(base: list[tuple[dict, bool]], filt: str, z: float = 1.96) -> dict:
    """Does a candlestick filter pick out the BETTER of the baseline's own bets?

    `base` is the unfiltered baseline's settled bets as (entry, won). Each bet's surprise
    is won - p_side: how much better it did than the model's own odds said. The bets are
    split by whether the filter passes at the moment of entry; lift = mean surprise of
    those that pass minus mean surprise of the rest, with an interval of +-z standard
    errors (1.96 = 95%). This is the question "does the pattern add information BEYOND
    the model": a filtered rule in a market where the plain rule already earns will earn
    too, and that says nothing about the pattern.

    ONE interval above zero is a description, not a finding: it happens by luck one time
    in forty, and a study prints a dozen of them. Whether a lift may let a rule through
    is decided by lift_gate, which pays for the number of times it is asked."""
    inside = [w - e["p_side"] for e, w in base if pattern_ok(filt, e["sig"], e["side"])]
    outside = [w - e["p_side"] for e, w in base
               if not pattern_ok(filt, e["sig"], e["side"])]
    out = {"n_in": len(inside), "n_out": len(outside), "lift": None, "lo": None, "hi": None}
    if len(inside) >= 2 and len(outside) >= 2:
        mi, mo = sum(inside) / len(inside), sum(outside) / len(outside)
        se = math.sqrt(_sd(inside) ** 2 / len(inside) + _sd(outside) ** 2 / len(outside))
        out.update(lift=mi - mo, lo=mi - mo - z * se, hi=mi - mo + z * se)
    return out


def lift_gate(base: list[tuple[dict, bool]], filt: str, cut: float, looks: int) -> dict:
    """The second test a candlestick cell must pass to be nominated -> {"first", "last",
    "z", "looks", "passes"}.

    Where the plain rule earns, EVERY filtered copy of it survives the false-discovery
    correction (171 of 240 pattern cells did, in 60 simulated worlds whose patterns were
    noise by construction). The correction therefore decides nothing for these cells:
    the only thing between a noise filter and a register command is this gate. As a
    single 95% interval on all the data, asked once per cell with no allowance for the
    asking, it let 2 such rules through - both showing a "lift" of 8-9 points where the
    true one was 0.0 and 0.3.

    So it is run like the P&L test it stands beside:
      * on the FIRST part only (bets whose window closed before `cut`), with the
        interval widened for the `looks` pattern cells the study asks it of
        (z_for(looks): 2.50 for two filters on two series) - its lower edge must be
        above zero;
      * and the lift on the LAST part, which took no part in that, must be positive.
    Both can only remove a nomination. On the same 60 worlds this gate let 1 of the 240
    cells through instead of 2: it is a filter against luck, not a proof, and a pattern
    rule it passes is still only a candidate for the forward record."""
    z = z_for(looks)
    first = pattern_lift([b for b in base if b[0]["close"] < cut], filt, z)
    last = pattern_lift([b for b in base if b[0]["close"] >= cut], filt)
    passes = bool(first["lo"] is not None and first["lo"] > 0
                  and last["lift"] is not None and last["lift"] > 0)
    return {"first": first, "last": last, "z": z, "looks": int(looks), "passes": passes}


def pattern_claim(study: Study, series: str) -> list[dict]:
    """The book's bare claim, without the model choosing the bet: after a bullish
    (bearish) pattern COMPLETES inside the window, is Up (Down) more frequent than the
    model and the market say at that moment?

    Per window: the first candle closing inside it (and at least a minute before the
    end) on which a one-directional pattern completes; then the first observation at or
    after that candle's close, within two minutes, that the model can price. One row per
    window at most, so rows are independent. z_market compares the count of windows that
    went the pattern's way with what the market mid's probabilities imply.

    A DESCRIPTION, AND READ AS ONE. Each series prints two of these rows; in 30 simulated
    studies where the candles were a random walk (patterns carry no information at all)
    some z reached +2 in 9 - the old reading rule, "about +2 would mean the pattern
    knows something", called noise a signal about one time in three. Two reasons, both
    fixed in how the rows are read (claim_reads):
      * z against the MODEL is not evidence about the pattern. The model's probability is
        shrunk toward 50% by conf and is not the truth, so that z is biased (mean +0.5
        in the fair worlds) and measures the model's calibration as much as anything. It
        is still computed (z_model) and stored, and is not printed as a test.
      * several rows are looked at together, so a row is marked only past z_for(rows) -
        the level for that many looks - not past 2.
    Even a marked row nominates nothing (see claim_reads for how far the level itself can
    be trusted): at most it is a reason to consider a pattern rule, and the forward
    record is the judge."""
    got: dict[int, list] = {1: [], -1: []}
    for key in study.order:
        w = study.windows[key]
        cs = study.candles_of(w)
        if key[0] != series or cs is None or not w.results:
            continue
        ticker = sorted(w.results)[0]
        obs, px = w.markets[ticker], study.px[key][ticker]
        i0 = bisect.bisect_right(cs.t, w.close - WINDOW_MIN * 60 - um.BAR_SECONDS)
        for i in range(i0, len(cs.t)):
            done = cs.t[i] + um.BAR_SECONDS
            if done > w.close - um.BAR_SECONDS:
                break
            d = cs.patterns_on(i)["dir"]
            if not d:
                continue
            for o, p in zip(obs, px):
                if o.ts >= done:
                    if p is not None and o.ts - done <= 120:
                        up = w.results[ticker] == "yes"
                        side = "yes" if d > 0 else "no"
                        ask = o.ya if d > 0 else p.no_ask
                        e = {"event": w.event, "close": w.close, "side": side, "ask": ask,
                             "p_side": p.p[0] if d > 0 else 1 - p.p[0], "gated": False}
                        mid = (o.yb + o.ya) / 2.0
                        got[d].append((e["p_side"], mid if d > 0 else 1 - mid,
                                       up == (d > 0), hold_trade(e, w.results[ticker])))
                    break
            break
    out = []
    for d, label in ((1, "bullish -> Up"), (-1, "bearish -> Down")):
        rows = got[d]
        n = len(rows)
        row = {"claim": label, "n": n}
        if n:
            hits = sum(r[2] for r in rows)
            row.update(freq=hits / n, model=sum(r[0] for r in rows) / n,
                       market=sum(r[1] for r in rows) / n,
                       z_model=_z(hits, [r[0] for r in rows]),
                       z_market=_z(hits, [_clamp(r[1]) for r in rows]),
                       net=light_stats([r[3] for r in rows]))
        out.append(row)
    return out


def claim_reads(z_market, looks: int) -> str:
    """How a Table D2 row is to be read: "past the level" only when the market-based z
    reaches the level for `looks` rows printed together, else "within luck".

    The level is a guide, not a guarantee. In 80 simulated fair studies with this
    script's own generator a row passed it in 4 (nominal: 2); in 30 from a harsher one
    (changing volatility, two correlated coins) in 5 - against 9 of 30 for the old "any
    z of +2". And on real data the market mid is not the truth either: a row past the
    level can mean the mid is biased, not that the pattern knows anything. Hence the
    wording, and hence a marked row still nominates nothing."""
    if z_market is None:
        return "n/a"
    return "past the level" if z_market >= z_for(looks) else "within luck"


# ---------------------------------------------------------------------------- the study
def run_study(rows, candles: dict, n_boot: int = BOOT, seed: int = SEED) -> dict:
    """Collector rows + {product: Candles} -> the whole study as one JSON-safe dict."""
    windows, counters = build_windows(rows)
    study = Study(windows, candles)
    rng = random.Random(seed)
    series_list = sorted({k[0] for k in windows})
    cov, warnings = coverage(study, counters)
    cells: list[dict] = []
    per_series: dict[str, dict] = {}
    d_looks = len(PATTERN_RULES) * len(series_list)      # pattern cells the gate is asked of
    claim_looks = 2 * len(series_list)                   # Table D2 rows printed together
    for series in series_list:
        sens: dict[tuple, dict] = {}
        tp_rows = []
        for lo, hi in BANDS:
            for margin in MARGINS:
                per_conf = []
                for ci in range(len(CONFS)):
                    ents = study.entries(series, lo, hi, ci, margin)
                    settled = [(e, windows[(series, e["close"])]) for e in ents]
                    settled = [(e, w) for e, w in settled if e["ticker"] in w.results]
                    per_conf.append((len(ents), settled))
                n_ents, settled = per_conf[0]
                hold = [hold_trade(e, w.results[e["ticker"]]) for e, w in settled]
                base = {"table": "B", "series": series, "lo": lo, "hi": hi, "conf": CONF,
                        "margin": margin, "pattern": None, "tp_gain": None,
                        "unsettled": n_ents - len(settled)}
                cells.append(score_cell(base, hold, study.cut))
                sens[(lo, hi, margin)] = {
                    str(CONFS[ci]): light_stats(
                        [hold_trade(e, w.results[e["ticker"]]) for e, w in per_conf[ci][1]])
                    for ci in (1, 2)}
                for gain in TP_GAINS:
                    tp = [tp_trade(e, w.results[e["ticker"]], w.markets[e["ticker"]], gain)
                          for e, w in settled]
                    diffs = [a["pnl_pc"] - b["pnl_pc"] for a, b in zip(tp, hold)]
                    m, dlo, dhi = mean_ci(diffs)
                    exits = [t for t in tp if t["exit"]]
                    cell = score_cell(dict(base, table="C", tp_gain=gain), tp, study.cut)
                    cell["exits_first"] = sum(1 for t in exits if t["close"] < study.cut)
                    cell["testable"] = cell["testable"] and cell["exits_first"] >= MIN_CELL
                    cell["worse_than_hold"] = len(exits) >= MIN_CELL and dhi < 0
                    cells.append(cell)
                    tp_rows.append({
                        "lo": lo, "hi": hi, "margin": margin, "gain": gain, "n": len(tp),
                        "exits": len(exits),
                        "exits_no_book": sum(1 for t in exits if not t["exit"]["checked"]),
                        "diff": m, "diff_lo": dlo, "diff_hi": dhi,
                        "sd_hold": _sd([t["pnl_pc"] for t in hold]),
                        "sd_tp": _sd([t["pnl_pc"] for t in tp]),
                        "reads": ("never triggered" if not exits else
                                  "too few exits" if len(exits) < MIN_CELL else
                                  "helps the mean" if dlo > 0 else
                                  "hurts the mean" if dhi < 0 else "variance only")})
        # Table D: the baseline rule behind a candlestick filter
        lo, hi = BASE_BAND
        base_ents = study.entries(series, lo, hi, 0, BASE_MARGIN)
        names = sorted({n for e in base_ents for n in e["patterns"]})
        base_won = [(e, windows[(series, e["close"])].results[e["ticker"]] == e["side"])
                    for e in base_ents
                    if e["ticker"] in windows[(series, e["close"])].results]
        # ... as a RULE: the two filters register-updown accepts, each one cell
        for filt in PATTERN_RULES:
            ents = study.entries(series, lo, hi, 0, BASE_MARGIN, filt)
            settled = [(e, windows[(series, e["close"])]) for e in ents]
            trades = [hold_trade(e, w.results[e["ticker"]]) for e, w in settled
                      if e["ticker"] in w.results]
            cell = score_cell({"table": "D", "series": series, "lo": lo, "hi": hi,
                               "conf": CONF, "margin": BASE_MARGIN, "pattern": filt,
                               "tp_gain": None, "unsettled": len(ents) - len(trades)},
                              trades, study.cut)
            cell["lift"] = pattern_lift(base_won, filt)          # all data: shown
            cell["lift_gate"] = lift_gate(base_won, filt, study.cut, d_looks)
            cell["no_better_than_baseline"] = not cell["lift_gate"]["passes"]
            cells.append(cell)
        # ... and as a DESCRIPTION of the plain rule's own bets: no cell, no test
        split = []
        for filt in ["agree", "conflict", "no_signal"] + names:
            mine = [(e, w) for e, w in base_won if pattern_ok(filt, e["sig"], e["side"])]
            if filt in names and len(mine) < MIN_CELL:
                continue                 # a single pattern seen too rarely to say anything
            trades = [hold_trade(e, e["side"] if w else "-") for e, w in mine]
            probs = [e["p_side"] for e, _ in mine]
            split.append(dict(light_stats(trades), group=filt,
                              model_wr=sum(probs) / len(probs) if probs else None,
                              lift=pattern_lift(base_won, filt)))
        claim = pattern_claim(study, series)
        for row in claim:
            row["reads"] = claim_reads(row.get("z_market"), claim_looks)
        per_series[series] = {"calibration": calibration(study, series, rng, n_boot),
                              "sensitivity": {f"{k[0]}-{k[1]}-{k[2]}": v
                                              for k, v in sens.items()},
                              "take_profit": tp_rows, "pattern_split": split,
                              "pattern_claim": claim}
    tested = nominate(cells)
    span = f"{cov['first']} to {cov['last']} UTC" if cov["windows"] else "none"
    advised = advise(cells)
    for c in advised:                # one command per hypothesis, not one per cell
        c["command"] = register_command(c, span)
    return {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model_version": um.MODEL_VERSION,
            "design": {"contracts": CONTRACTS, "conf": CONF, "conf_sensitivity": CONF_SENS,
                       "bands": BANDS, "margins": MARGINS, "tp_gains": TP_GAINS,
                       "baseline": {"band": BASE_BAND, "margin": BASE_MARGIN},
                       "fdr_q": FDR_Q, "min_cell": MIN_CELL, "min_last": MIN_LAST,
                       "split": SPLIT,
                       "split_at": _day(study.cut) if study.cut else None,
                       "lift_gate": {"looks": d_looks, "z": z_for(d_looks)},
                       "claim_gate": {"looks": claim_looks, "z": z_for(claim_looks)}},
            "coverage": cov, "warnings": warnings, "series": per_series, "cells": cells,
            "cells_defined": len(cells), "cells_tested": tested,
            "nominated": [c for c in cells if c["nominated"]], "advised": advised}


def _sd(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def coverage(study: Study, counters: dict) -> tuple[dict, list[str]]:
    """What the study actually stands on, and what is missing. Printed FIRST: a table
    built on a third of the windows should not be read as if it were all of them."""
    ws = study.windows
    cov = dict(counters, windows=len(ws), first=None, last=None, series={})
    warnings: list[str] = []
    if not ws:
        return cov, ["no 15-minute windows found - is data/stage0_crypto.jsonl here? "
                     "(the collector writes it on the host)"]
    closes = [w.close for w in ws.values()]
    cov["first"], cov["last"] = _day(min(closes) - 900), _day(max(closes))
    for series in sorted({k[0] for k in ws}):
        mine = [k for k in study.order if k[0] == series]
        n = len(mine)
        priced = sum(1 for k in mine
                     if any(p is not None for pl in study.px[k].values() for p in pl))
        settled = sum(1 for k in mine if ws[k].results)
        book = sum(1 for k in mine if any(o.depth_yes is not None
                                          for ol in ws[k].markets.values() for o in ol))
        multi = sum(1 for k in mine if len(ws[k].markets) > 1)
        product = um.PRODUCTS.get(series)
        cov["series"][series] = {
            "windows": n, "with_candles": priced, "with_result": settled,
            "with_book": book, "several_strikes": multi, "product": product,
            "candles": len(study.candles.get(product) or ())}
        if not study.candles.get(product):
            warnings.append(f"{series}: no candles for {product} - run "
                            f"`py scripts\\updown_research.py fetch` first; nothing can "
                            f"be priced without them")
        elif priced < 0.9 * n:
            warnings.append(f"{series}: only {priced}/{n} windows could be priced "
                            f"(candles missing or stale for the rest - run fetch)")
        if settled < 0.9 * n:
            warnings.append(f"{series}: only {settled}/{n} windows have a settle result; "
                            f"the rest are not scored")
        if n < 3 * MIN_CELL:
            n_first = sum(1 for k in mine if ws[k].close < study.cut)
            warnings.append(
                f"{series}: only {n} windows ({n_first} on the first part, {n - n_first} on "
                f"the last). A cell is tested once it BET in {MIN_CELL} first-part windows, "
                f"so few cells can be, and whatever is tested or nominated here rests on "
                f"very little")
        if study.candles.get(product) and book < 0.9 * n:
            warnings.append(
                f"{series}: an order book was recorded in only {book}/{n} windows. Fills in "
                f"the rest are admitted UNCHECKED - the count is printed beside every "
                f"command")
    return cov, warnings


# ---------------------------------------------------------------------------- printing
def _c(x, nd: int = 1) -> str:
    """Dollars per contract as signed cents."""
    return "   n/a" if x is None else f"{x * 100:+.{nd}f}"


def _u(x) -> str:
    """Dollars per contract as unsigned whole cents (a spread, not a result)."""
    return "n/a" if x is None else f"{x * 100:.0f}c"


def _pct(x) -> str:
    return " n/a" if x is None else f"{x * 100:.0f}%"


def _ci(st: dict) -> str:
    if st["n"] < 2:
        return "[     n/a     ]"
    return f"[{st['lo'] * 100:+6.1f},{st['hi'] * 100:+6.1f}]"


def _p(st: dict) -> str:
    if st.get("test") in (None, "none"):
        return "    n/a"
    return f"{st['p']:.4f}{'e' if st['test'] == 'exact' else '~'}"


def _mark(c: dict) -> str:
    if c["nominated"]:
        return "NOMINATED"
    if c["survives"]:
        if c.get("worse_than_hold"):
            return "worse than hold"
        if c.get("no_better_than_baseline"):
            return "no better than plain"
        if 0 < c["last"]["n"] < MIN_LAST and c["last"]["mean"] > 0:
            return "last part too thin"
        return "failed last part"
    return "-" if c["testable"] else "too few"


def render(study: dict) -> list[str]:
    """The study as ASCII lines (the owner reads this in a Windows console)."""
    L: list[str] = []
    cov = study["coverage"]
    L += ["=" * 100,
          "UP OR DOWN - what history says about the fair-odds method (15-minute crypto)",
          "History can NOMINATE a variant for a forward paper rule. It can never PROVE one.",
          "=" * 100, "", "DATA COVERAGE"]
    L.append(f"  windows: {cov['windows']}   from {cov['first']} to {cov['last']} UTC")
    L.append(f"  rows read {cov['rows']}, observations kept {cov['obs']}, "
             f"unreadable/foreign {cov['bad_rows']}, duplicates {cov['dup_obs']}, "
             f"outside their window {cov['outside_window']}")
    L.append(f"  observations without spot {cov['no_spot']}, without strike "
             f"{cov['no_strike']}, without a formed quote {cov['no_quote']}, with book "
             f"depth {cov['with_book']}; settle rows {cov['settles']}"
             + (f" ({cov['settle_conflicts']} conflicting)" if cov["settle_conflicts"]
                else ""))
    for s, v in cov["series"].items():
        n = max(1, v["windows"])
        L.append(f"  {s} ({v['product']}): {v['windows']} windows; priced "
                 f"{_pct(v['with_candles'] / n)}, with result {_pct(v['with_result'] / n)}, "
                 f"with book depth {_pct(v['with_book'] / n)}, several strikes "
                 f"{v['several_strikes']}; {v['candles']} candles")
    for w in study["warnings"]:
        L.append(f"  [warn] {w}")
    d = study["design"]
    L += ["", "DESIGN (fixed before the data was read)",
          f"  {d['contracts']} contracts a bet, real ceil-to-cent fee; conf {d['conf']} "
          f"(sensitivity only, never selectable: {d['conf_sensitivity'][0]}, "
          f"{d['conf_sensitivity'][1]});",
          f"  first part = windows closing before {d['split_at']} UTC (tested), last part "
          f"= the rest (shown);",
          f"  a cell is tested with >= {d['min_cell']} windows on the first part; "
          f"Benjamini-Hochberg at {d['fdr_q']:.0%} across all tested cells;",
          f"  nominated = survives that, and positive over >= {d['min_last']} bets on the "
          f"last part.",
          "  p: e = exact, ~ = approximate. Net = cents per contract after fees. "
          "Intervals are 95%."]
    cells = study["cells"]
    for series, ps in study["series"].items():
        L += ["", "-" * 100, f"{series}", "-" * 100]
        cal = ps["calibration"]
        L += ["", "TABLE A - calibration: is the model a better forecaster than the "
              "market's own price?",
              "  one observation per settled window; diff = model minus market, "
              "NEGATIVE = model better",
              "  band     n    Brier model  market    diff  [95% CI]             "
              "logloss model  market    diff  [95% CI]"]
        for b in cal["bands"]:
            if not b["n"]:
                L.append(f"  {b['hi']:>2}-{b['lo']:<2} {b['n']:>5}   (nothing to score)")
                continue
            L.append(
                f"  {b['hi']:>2}-{b['lo']:<2} {b['n']:>5}   {b['brier_model']:.4f}       "
                f"{b['brier_market']:.4f}  {b['brier_diff']:+.4f} "
                f"{_bci(b['brier_lo'], b['brier_hi'])}   {b['logloss_model']:.4f}        "
                f"{b['logloss_market']:.4f}  {b['logloss_diff']:+.4f} "
                f"{_bci(b['logloss_lo'], b['logloss_hi'])}")
        base = next((b for b in cal["bands"] if (b["lo"], b["hi"]) == BASE_BAND), None)
        if base and base["n"] >= 2 and base.get("brier_lo") is not None:
            if base["brier_hi"] < 0:
                L.append("  reads: at the baseline band the model forecasts BETTER than "
                         "the market price (interval below zero).")
            elif base["brier_lo"] > 0:
                L.append("  reads: at the baseline band the MARKET forecasts better than "
                         "the model (interval above zero).")
            else:
                L.append("  reads: at the baseline band the model and the market cannot "
                         "be told apart - the same odds, as the indicator's notes expect.")
        for which in ("model", "market"):
            rows = [r for r in cal["deciles"] if r["by"] == which]
            if rows:
                L.append(f"  baseline band {BASE_BAND[1]}-{BASE_BAND[0]}, windows grouped "
                         f"by the {which}'s probability of Up:")
                L.append("    bin         n   model   market mid   yes ask   went Up")
                for r in rows:
                    L.append(f"    {r['bin']:>8} {r['n']:>5}   {r['model'] * 100:5.1f}%"
                             f"      {r['market'] * 100:5.1f}%    {r['ask'] * 100:5.1f}%"
                             f"    {r['up'] * 100:5.1f}%")
        L += ["", "TABLE B - entry timing x margin (bet held to settlement)",
              "  band  margin |  all: bets win%    net  [95% CI]       | first: bets    "
              "net       p | last: bets    net | conf .85 / .90 net | verdict"]
        for c in cells:
            if c["series"] != series or c["table"] != "B":
                continue
            se = ps["sensitivity"][f"{c['lo']}-{c['hi']}-{c['margin']}"]
            a, f, l = c["all"], c["first"], c["last"]
            L.append(
                f"  {c['hi']:>2}-{c['lo']:<2}  {c['margin']:>3}   | {a['n']:>9} "
                f"{_pct(a['wr']):>4} {_c(a['mean']):>6}  {_ci(a)} | {f['n']:>11} "
                f"{_c(f['mean']):>6} {_p(f):>8} | {l['n']:>10} {_c(l['mean']):>6} | "
                f"{_c(se[str(CONF_SENS[0])]['mean']):>7} / {_c(se[str(CONF_SENS[1])]['mean']):<7}"
                f" | {_mark(c)}")
        L += ["", "TABLE C - take-profit: sell when the held side's bid is >= entry + "
              "gain at a later observation",
              "  diff = take-profit minus hold, per window, cents per contract. A "
              "take-profit always changes the",
              "  variance; it helps the mean only if the market overshoots and comes back. "
              "A cell is tested only",
              f"  when the take-profit triggered in >= {MIN_CELL} first-part windows "
              "(otherwise it is the hold rule again).",
              "  band  margin gain |  bets exits (no book) |   diff  [95% CI]        | sd "
              "hold -> tp | reads            | first: net       p | last: net | verdict"]
        tp_cells = {(c["lo"], c["hi"], c["margin"], c["tp_gain"]): c for c in cells
                    if c["series"] == series and c["table"] == "C"}
        for r in ps["take_profit"]:
            c = tp_cells[(r["lo"], r["hi"], r["margin"], r["gain"])]
            di = {"n": r["n"], "lo": r["diff_lo"], "hi": r["diff_hi"]}
            L.append(
                f"  {r['hi']:>2}-{r['lo']:<2}  {r['margin']:>3}   +{r['gain'] * 100:>2.0f}c |"
                f" {r['n']:>5} {r['exits']:>5} ({r['exits_no_book']:>5})   | "
                f"{_c(r['diff']):>6}  {_ci(di)} | {_u(r['sd_hold']):>5} -> "
                f"{_u(r['sd_tp']):<5} | {r['reads']:<16} | {_c(c['first']['mean']):>10} "
                f"{_p(c['first']):>8} | {_c(c['last']['mean']):>9} | {_mark(c)}")
        L += ["", f"TABLE D - candlesticks and the baseline rule (band "
              f"{BASE_BAND[1]}-{BASE_BAND[0]}, margin {BASE_MARGIN})",
              "  lift = among the PLAIN baseline's bets, how much better (points of win "
              "rate beyond the model's own",
              "  odds) the ones in the group did than the rest.",
              "  the plain rule's bets, split by the candlestick picture at entry. A "
              "DESCRIPTION, NOT A TEST: each",
              f"  interval is a plain 95% one and {len(ps['pattern_split'])} are shown per "
              "series, so one above zero is expected by luck",
              "  every few studies (4 of 30 simulated studies with meaningless patterns "
              "had one). No group here",
              "  can be registered; only the two filters below are tested.",
              "  group                | bets win% model |    net  [95% CI]       | lift  "
              "[95% CI]"]
        for r in ps["pattern_split"]:
            L.append(f"  {r['group']:<20} | {r['n']:>4} {_pct(r['wr']):>4}  "
                     f"{_pct(r['model_wr']):>4} | {_c(r['mean']):>6}  {_ci(r)} | "
                     f"{_lift(r['lift'])}")
        L += ["  the two filters a rule can carry (each one cell). Where the plain rule "
              "earns, every filtered copy",
              "  earns too, so the correction decides nothing here. A SECOND TEST does: "
              "the lift on the first part",
              f"  must be above zero at z = {d['lift_gate']['z']:.2f} (the 2.5% level "
              f"shared across the {d['lift_gate']['looks']} pattern cells of this study),",
              "  and the lift on the last part must be positive too.",
              "  --pattern            |  all: bets win%    net  [95% CI]       | first: "
              "bets    net       p | last: bets    net | lift  [95% CI]        | gate: "
              "first lift [lower edge] / last lift | verdict"]
        for c in cells:
            if c["series"] != series or c["table"] != "D":
                continue
            a, f, l = c["all"], c["first"], c["last"]
            L.append(
                f"  {c['pattern']:<20} | {a['n']:>9} {_pct(a['wr']):>4} {_c(a['mean']):>6}  "
                f"{_ci(a)} | {f['n']:>11} {_c(f['mean']):>6} {_p(f):>8} | {l['n']:>10} "
                f"{_c(l['mean']):>6} | {_lift(c['lift']):<21} | {_gate(c['lift_gate']):<37} "
                f"| {_mark(c)}")
        L += ["", "TABLE D2 - the book's bare claim (a DESCRIPTION: not a rule cell, "
              "nominates nothing)",
              "  after a pattern completes inside the window: how often did the window "
              "go the pattern's way,",
              "  against what the market mid said at that moment? z is against the "
              "MARKET only - the model's odds",
              "  are shrunk toward 50% and are not the truth, so a z against them says "
              "nothing about the pattern.",
              f"  {d['claim_gate']['looks']} such rows are printed per study: a z of +2 "
              "turns up by luck in one study out of every few.",
              f"  A row reads 'past the level' only at z >= {d['claim_gate']['z']:.2f} (the "
              f"2.5% level shared across those rows). Even that is a guide:",
              "  in simulated fair markets a row passed it in 1 study in 6 to 1 in 20, "
              "and the market mid is not the truth.",
              "  claim              windows  went that way   model said   market said   "
              "z vs market   net buying it  [95% CI]        reads"]
        for r in ps["pattern_claim"]:
            if not r["n"]:
                L.append(f"  {r['claim']:<18} {r['n']:>7}   (none seen)")
                continue
            zk = "n/a" if r["z_market"] is None else f"{r['z_market']:+.1f}"
            L.append(f"  {r['claim']:<18} {r['n']:>7}   {r['freq'] * 100:10.1f}%   "
                     f"{r['model'] * 100:9.1f}%   {r['market'] * 100:10.1f}%   {zk:>11}   "
                     f"{_c(r['net']['mean']):>8}      {_ci(r['net'])}   {r['reads']}")
    noms, advised = study["nominated"], study["advised"]
    L += ["", "=" * 100, "VERDICT", "=" * 100,
          f"  cells defined: {study['cells_defined']}   cells tested (>= "
          f"{study['design']['min_cell']} windows on the first part): "
          f"{study['cells_tested']}",
          f"  survived the false-discovery correction on the first part: "
          f"{sum(1 for c in cells if c['survives'])}",
          f"  NOMINATED (also positive on the last part over >= "
          f"{study['design']['min_last']} bets, and not a plain rule's result under "
          f"another name): {len(noms)}",
          "    (for a candlestick cell that last condition is a second test: the "
          "corrected lift gate of Table D)",
          f"  ADVISED TO REGISTER (one per series, entry band and kind of rule - the rest "
          f"are the same bets): {len(advised)}"]
    if not noms:
        L += ["",
              "  NOTHING IS NOMINATED. No entry time, take-profit or candlestick filter "
              "beat its costs by more than",
              "  luck explains across this many cells. That is a valid result, and the "
              "one the indicator's own notes",
              "  predict: the app's prices usually already reflect these odds. Do not "
              "register a cell from the tables",
              "  above because its row looks good - that is what the correction exists "
              "to prevent."]
    else:
        L += ["", "  A nomination is a reason to run a FORWARD paper rule, nothing more.",
              f"  {len(noms)} cells are nominated, but they are {len(advised)} "
              f"hypothes{'i' if len(advised) == 1 else 'e'}s: margins and take-profit "
              "gains on one entry band place",
              "  largely the very same bets. Every registered rule enlarges, for good, "
              "the family all forward rules",
              f"  are corrected in - so register AT MOST the {len(advised)} below, and "
              "fewer if you only want the main question",
              "  answered (the plain rule at the 13-11 band is the indicator's own "
              "check).",
              "  The trader looks every 120 s and this history every 60 s: a registered "
              "rule will take roughly",
              "  55-90% of the bets counted here, so expect fewer events than these "
              "window counts."]
        for c in advised:
            same = [x for x in noms if x.get("same_bets_as") == rule_name(c)]
            a = c["all"]
            L += ["", "  " + c["command"],
                  f"    fills: {a['n'] - c['ungated']} of {a['n']} bets were checked "
                  f"against a recorded order book, {c['ungated']} admitted unchecked"]
            if same:
                L.append(f"    also nominated on the same bets, NOT separately "
                         f"registrable ({len(same)}): "
                         + ", ".join(_variant(x) for x in same))
    L += ["", "  History nominates; only the forward record after registration can call "
          "a rule proven.", ""]
    return L


def _variant(c: dict) -> str:
    """A nominated cell named by what sets it apart from the advised one on its band."""
    out = f"margin {c['margin']}"
    if c.get("tp_gain"):
        out += f" +{c['tp_gain'] * 100:.0f}c"
    if c.get("pattern"):
        out += f" {c['pattern']}"
    return out


def _gate(g: dict) -> str:
    f, l = g["first"], g["last"]
    if f["lift"] is None:
        return "first n/a"
    last = "n/a" if l["lift"] is None else f"{l['lift'] * 100:+.1f}"
    return f"first {f['lift'] * 100:+5.1f} [{f['lo'] * 100:+6.1f}] / last {last}"


def _lift(lf: dict) -> str:
    if lf["lift"] is None:
        return "  n/a"
    return f"{lf['lift'] * 100:+5.1f} [{lf['lo'] * 100:+6.1f},{lf['hi'] * 100:+6.1f}]"


def _bci(lo, hi) -> str:
    return "[       n/a       ]" if lo is None else f"[{lo:+.4f},{hi:+.4f}]"


# ---------------------------------------------------------------------------- commands
def load_candles(directory: Path, products) -> dict:
    out = {}
    for product in sorted(set(products)):
        bars, _, _ = read_candle_file(candle_path(directory, product))
        if bars:
            out[product] = Candles(bars)
    return out


def cmd_study(log: Path, archive: Path | None, candle_dir: Path, out: Path | None,
              say=print) -> int:
    parts = stage0_parts(log, archive)
    problems: list[dict] = []
    study = run_study(iter_stage0(parts, problems),
                      load_candles(candle_dir, um.PRODUCTS.values()))
    for pr in reversed(problems):                # a study on part of the history says so
        study["warnings"].insert(0, (
            f"{pr['file']} could not be read past line {pr['lines']} ({pr['why']}) - "
            f"everything after that line is MISSING from this study"
            if pr["lines"] else
            f"{pr['file']} gave no rows at all ({pr['why']}) - its whole period is "
            f"MISSING from this study"))
    study["read_problems"] = problems
    arch = Path(archive) if archive else s0._archive_dir(Path(log))
    if not any(str(p).endswith(".gz") for p in parts):
        study["warnings"].insert(0, f"no rotation archive found in {arch} - only the live "
                                 f"log was read (fine if the collector has not rotated "
                                 f"yet; otherwise copy the archive folder here)")
    if not Path(log).exists():
        study["warnings"].insert(0, f"the live log {log} is missing")
    study["sources"] = [str(p) for p in parts]
    for line in render(study):
        say(line)
    if out is not None:
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_text(json.dumps(study, indent=1), encoding="utf-8")
        os.replace(tmp, out)
        say(f"written: {out}")
    return 0


def cmd_fetch(log: Path, archive: Path | None, candle_dir: Path, get=None, now_ts=None,
              sleep=time.sleep, say=print) -> int:
    windows, _ = build_windows(iter_stage0(stage0_parts(log, archive)))
    spans = wanted_spans(windows)
    if not spans:
        say("fetch: no 15-minute windows in the collector's log - nothing to download")
        return 1
    get = get or _default_get
    ok = True
    for product, (lo, hi) in sorted(spans.items()):
        say(f"fetch {product}: {_day(lo)} to {_day(hi)} UTC")
        c = fetch_range(product, lo, hi, get, candle_path(candle_dir, product),
                        now_ts=now_ts, sleep=sleep, say=say)
        say(f"  {c['pages']} pages fetched ({c['bars']} candles), {c['skipped']} already "
            f"on disk, {c['empty']} came back empty, {c['errors']} failed requests")
        if not c["complete"]:
            ok = False
            say(f"  [warn] stopped at {_day(c['stopped_at'])} UTC - run fetch again to "
                f"resume from there")
    say("fetch: done" if ok else "fetch: INCOMPLETE - run it again")
    return 0 if ok else 1


# ---------------------------------------------------------------------------- synthetic
def make_world(seed: int, n_windows: int = 300, mode: str = "fair",
               series: str = "KXBTC15M", sigma: float = 0.0006, book: bool = True,
               start: int = 1_780_000_200) -> tuple[list[dict], list[tuple]]:
    """A synthetic history for the tests and the selftest -> (collector rows, candles).

    The price is a random walk with a known per-minute volatility, so the TRUE chance of
    Up at any moment is known exactly. Two markets can be written on it:
      "fair"   quotes the true probability, 1c either side. No rule can beat it: every
               bet pays the half-spread and the fee for a fair coin. The study must
               nominate nothing here, almost always.
      "stale"  quotes only 30% of the way from 50c to the truth - a market that has not
               caught up with the price. Buying the favoured side is then worth far
               more than its cost, and the study must find it.
      "noisy"  the same fair quotes, but the SPOT the rows record is off by a random
               error, so the model sees an edge in most windows where there is none. A
               busy null: many bets, every one of them a fair coin less costs.
    Rows are in the collector's own shape (obs each minute a few seconds after the
    candle closes, a settle row after the window)."""
    rng = random.Random(seed)
    base = start // 900 * 900
    warm = SIGMA_BARS + 100
    n_min = warm + n_windows * 15
    t0 = base - warm * 60
    price = [50_000.0]
    candles = []
    for m in range(n_min):
        o = price[-1]
        c = o * math.exp(sigma * rng.gauss(0, 1))
        h = max(o, c) * (1 + abs(rng.gauss(0, 1)) * sigma * 0.3)
        l = min(o, c) * (1 - abs(rng.gauss(0, 1)) * sigma * 0.3)
        candles.append((t0 + 60 * m, o, h, l, c))
        price.append(c)

    def at(ts):                                  # price once the candle ending at ts closed
        return price[(ts - t0) // 60]

    def iso(ts):
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    rows = []
    for k in range(n_windows):
        w0 = base + 900 * k
        close = w0 + 900
        strike = at(w0)
        ticker = f"{series}-W{k:05d}-00"
        for j in range(15):
            spot = at(w0 + 60 * j)
            left = 15 - j
            true = 0.5 * (1 + math.erf(math.log(spot / strike)
                                       / (sigma * math.sqrt(left)) / math.sqrt(2)))
            mid = 0.5 + 0.3 * (true - 0.5) if mode == "stale" else true
            if mode == "noisy":
                spot *= math.exp(1.5 * sigma * rng.gauss(0, 1))
            yb = min(0.97, max(0.01, round(mid - 0.01, 2)))
            ya = round(yb + 0.02, 2)
            ts = w0 + 60 * j + 5
            row = {"t": "obs", "ts": iso(ts), "series": series, "ticker": ticker,
                   "strike": strike, "close_ts": iso(close), "mins_left": (close - ts) / 60,
                   "yes_bid": yb, "yes_ask": ya, "no_bid": round(1 - ya, 2),
                   "no_ask": round(1 - yb, 2), "volume": 100, "oi": 100, "spot": spot}
            if book:
                row["book"] = {"yes": [[yb, 500]], "no": [[round(1 - ya, 2), 500]]}
            rows.append(row)
        rows.append({"t": "settle", "ts": iso(close + 70), "series": series,
                     "ticker": ticker, "result": "yes" if at(close) >= strike else "no"})
    return rows, candles


def _selftest() -> int:
    """Offline checks of the things a silent error here would hurt most."""
    import tempfile
    # the fee of a 10-lot at 50c is 18c: 1.8c a contract
    assert abs(fee_pc(0.50) - 0.018) < 1e-12
    e = {"event": "E", "close": 0, "side": "yes", "ask": 0.50, "p_side": 0.6,
         "gated": True, "i": 0}
    assert abs(hold_trade(e, "yes")["pnl"] - 4.82) < 1e-9
    assert abs(hold_trade(e, "no")["pnl"] + 5.18) < 1e-9
    # take-profit: bought 50c, bid 62c later -> 10 * 12c - 18c in - 17c out = 85c
    obs = [Obs(0, 12, 0.48, 0.50, 1, 1, None, None), Obs(60, 11, 0.55, 0.57, 1, 1, None, None),
           Obs(120, 10, 0.62, 0.64, 1, 1, None, None)]
    assert abs(tp_trade(e, "no", obs, 0.10)["pnl"] - 0.85) < 1e-9
    assert tp_trade(e, "no", obs, 0.15)["exit"] is None
    # sigma by lookup = updown_model's own function on the same bars
    rows, bars = make_world(3, n_windows=4)
    cs = Candles(bars)
    ts = bars[-1][0] + 65
    want, n = um.sigma_from_closes(um.closes_of(bars))
    assert abs(cs.sigma_at(ts)[0] - want) / want < 1e-9
    assert cs.index_at(bars[-1][0] + 59) == len(bars) - 2      # a forming bar is not read
    # a stale market is found; a fair one is not
    stale = run_study(*_world(11, 600, "stale"), n_boot=50)
    assert stale["nominated"] and stale["advised"]
    assert all("register-updown" in c["command"] for c in stale["advised"])
    # one command per series, band and kind of rule - not one per margin
    assert len(stale["advised"]) < len(stale["nominated"])
    assert len({(c["series"], c["lo"], c["hi"], c["table"]) for c in stale["advised"]}) \
        == len(stale["advised"])
    assert all("command" not in c for c in stale["nominated"] if not c["advised"])
    assert abs(z_for(1) - 1.96) < 0.001 and abs(z_for(4) - 2.498) < 0.001
    fair = run_study(*_world(11, 300, "fair"), n_boot=50)
    assert not fair["nominated"] and fair["cells_tested"] > 0
    assert any("NOTHING IS NOMINATED" in ln for ln in render(fair))
    assert all(ord(ch) < 128 for ln in render(stale) + render(fair) for ch in ln)
    # fetch pages, resumes and never stores the forming minute
    calls = []

    def fake(url, params):
        calls.append(params)
        lo, hi = _epoch(params["start"]), _epoch(params["end"])
        return [[t, 9, 12, 10, 11, 1] for t in range(int(hi), int(lo) - 1, -60)]
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "BTC-USD_1m.jsonl"
        c1 = fetch_range("BTC-USD", PAGE_S, 4 * PAGE_S - 60, fake, path,
                         now_ts=10 * PAGE_S, sleep=lambda s: None)
        assert c1["pages"] == 3 and c1["bars"] == 900 and c1["complete"]
        c2 = fetch_range("BTC-USD", PAGE_S, 4 * PAGE_S - 60, fake, path,
                         now_ts=10 * PAGE_S, sleep=lambda s: None)
        assert c2["requests"] == 0 and c2["skipped"] == 3 and len(calls) == 3
        assert len(Candles(read_candle_file(path)[0])) == 900
    print("updown_research selftest: OK")
    return 0


def _world(seed: int, n: int, mode: str):
    rows, bars = make_world(seed, n_windows=n, mode=mode)
    return rows, {"BTC-USD": Candles(bars)}


def _arg(args: list[str], name: str, default=None):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) \
        else default


def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    log = Path(_arg(args, "--log", s0.LOG))
    archive = _arg(args, "--archive")
    archive = Path(archive) if archive else None
    candle_dir = Path(_arg(args, "--candles", CANDLE_DIR))
    if cmd == "selftest":
        return _selftest()
    if cmd == "fetch":
        return cmd_fetch(log, archive, candle_dir)
    if cmd == "study":
        return cmd_study(log, archive, candle_dir, Path(_arg(args, "--out", STUDY_OUT)))
    print(__doc__)
    return 0 if cmd in ("", "help", "--help", "-h") else 2


if __name__ == "__main__":
    raise SystemExit(main())
