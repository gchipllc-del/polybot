"""sleeve_why - WHERE a forward rule's result comes from. Reads the ledger, changes nothing.

  py scripts/sleeve_why.py HOURLY_FAV            the breakdown
  py scripts/sleeve_why.py HOURLY_FAV --losses 80   list more of the losing bets
  py scripts/sleeve_why.py selftest

A favorite bought at 97-99c wins 1-3c and loses 97-99c, so the whole result is decided by
a handful of losses. This prints the rule's settled forward bets cut several ways - city,
entry price, side, minutes left at entry, hour of day, day, book depth, regime, strike
kind - each with the win rate it NEEDED to break even beside the win rate it GOT, then
every losing bet.

READ IT AS A DESCRIPTION, NOT A TEST. These cuts are chosen after the result is known:
with a dozen cuts, some cell always looks bad by luck. A cell can nominate a NEW rule to
pre-register and test forward; it can never rescue or re-tune the rule it came from.
"""
from __future__ import annotations

import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import sleeve_paper as sp  # noqa: E402

# city of a series, for the local hour (falls back to UTC when tz data is missing)
TZ = {"NYC": "America/New_York", "NY": "America/New_York", "PHIL": "America/New_York",
      "MIA": "America/New_York", "CHI": "America/Chicago", "AUS": "America/Chicago",
      "DEN": "America/Denver", "LAX": "America/Los_Angeles"}


def _tz(series: str):
    try:
        from zoneinfo import ZoneInfo
        for city, name in TZ.items():
            if city in (series or ""):
                return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - no tz database on this machine
        pass
    return None


def bets(rows: list[dict], rule: str, named_at: float = 0.0) -> list[dict]:
    """The rule's settled bets (one per ticker, opened after named_at), each with what
    its open row recorded. Same selection as sleeve_paper.trades_of."""
    opens = {r.get("ticker"): r for r in rows
             if r.get("t") == "open" and r.get("rule") == rule}
    out, seen = [], set()
    for r in rows:
        tk = r.get("ticker")
        if r.get("t") != "close" or r.get("rule") != rule or tk in seen:
            continue
        seen.add(tk)
        o = opens.get(tk) or {}
        t_open = sp._ts(o.get("ts"))
        if (t_open or 0) < named_at:
            continue
        n = sp.contracts_of(o)
        price = float(r.get("price") or o.get("price") or 0.5)
        fee = o.get("fee")
        fee = float(sp.kalshi_fee(price, n) if fee is None else fee)
        t_close = sp._ts(o.get("close_time"))
        series = r.get("series") or o.get("series") or "?"
        tz = _tz(series)
        when = t_close if t_close is not None else t_open
        local = (datetime.fromtimestamp(when, tz or timezone.utc) if when is not None else None)
        out.append({
            "ticker": tk, "event": r.get("event") or o.get("event"), "series": series,
            "side": r.get("side") or o.get("side") or "?", "price": price, "n": n,
            "won": bool(r.get("won")), "pnl": float(r.get("pnl") or 0.0),
            "need": price + fee / n,                 # win rate that breaks even
            "t_open": t_open, "mins_left": (None if None in (t_open, t_close)
                                            else (t_close - t_open) / 60.0),
            "life_frac": o.get("life_frac"), "depth": o.get("depth"),
            "regime": o.get("regime") or "?", "v": o.get("v"),
            "hour": None if local is None else local.hour, "tz": tz is not None,
            "day": None if t_open is None else
            datetime.fromtimestamp(t_open, timezone.utc).strftime("%Y-%m-%d"),
            "strike": (tk or "").rsplit("-", 1)[-1][:1].upper() or "?",
        })
    return out


def _bucket(v, edges, fmt="{:g}"):
    if v is None:
        return "unknown"
    lo = None
    for e in edges:
        if v < e:
            return (f"under {fmt.format(e)}" if lo is None
                    else f"{fmt.format(lo)}-{fmt.format(e)}")
        lo = e
    return f"{fmt.format(lo)}+"


CUTS = [
    ("city / series", lambda b: b["series"]),
    ("entry price", lambda b: f"{round(b['price'] * 100):d}c"),
    ("side bought", lambda b: b["side"]),
    ("strike kind (ticker suffix: B = a band, T = a threshold/tail)", lambda b: b["strike"]),
    ("minutes left at entry", lambda b: _bucket(b["mins_left"], (10, 20, 30, 40, 50, 60))),
    ("book depth at the ask (contracts)",
     lambda b: _bucket(b["depth"], (20, 50, 100, 300, 1000))),
    ("hour the market closes (city time; UTC where marked)",
     lambda b: "unknown" if b["hour"] is None
     else f"{b['hour']:02d}h" + ("" if b["tz"] else " UTC")),
    ("news regime at entry", lambda b: b["regime"]),
    ("trader version", lambda b: f"v{b['v']}"),
    ("day opened (UTC)", lambda b: b["day"] or "unknown"),
]


def cell(group: list[dict]) -> dict:
    n = len(group)
    w = sum(b["won"] for b in group)
    ct = sum(b["n"] for b in group)
    net = sum(b["pnl"] for b in group)
    return {"n": n, "losses": n - w, "wr": w / n, "need": sum(b["need"] for b in group) / n,
            "net": net, "cpc": 100.0 * net / ct if ct else 0.0}


def table(bs: list[dict], key) -> list[tuple[str, dict]]:
    groups = defaultdict(list)
    for b in bs:
        groups[key(b)].append(b)
    return sorted(((k, cell(g)) for k, g in groups.items()), key=lambda kv: kv[0])


def clusters(bs: list[dict]) -> list[tuple[str, list[dict]]]:
    """Losses that share a UTC hour of opening: several cities losing together is one
    event (a front, a data problem), not several."""
    by = defaultdict(list)
    for b in bs:
        if not b["won"] and b["t_open"] is not None:
            by[datetime.fromtimestamp(b["t_open"], timezone.utc).strftime("%Y-%m-%d %Hh")].append(b)
    return sorted((k, v) for k, v in by.items() if len(v) > 1)


def render(rule: str, bs: list[dict], max_losses: int = 40) -> str:
    out = ["=" * 78, f"WHY - {rule}: where its forward result comes from (description, "
                     f"not a test)", "=" * 78]
    if not bs:
        return "\n".join(out + [f"no settled forward bets for {rule}."])
    c = cell(bs)
    wins = [b for b in bs if b["won"]]
    lost = [b for b in bs if not b["won"]]
    avg_win = sum(b["pnl"] for b in wins) / len(wins) if wins else 0.0
    avg_loss = sum(b["pnl"] for b in lost) / len(lost) if lost else 0.0
    out += [f"{c['n']} settled bets, {c['losses']} lost.  net ${c['net']:+.2f}  "
            f"({c['cpc']:+.2f}c per contract)",
            f"win rate got {c['wr']:.2%}   win rate NEEDED to break even {c['need']:.2%}",
            f"average win ${avg_win:+.2f}   average loss ${avg_loss:+.2f}"
            + (f"   -> one loss costs {abs(avg_loss / avg_win):.0f} wins" if avg_win > 0 and lost
               else ""),
            f"losses it could afford at these prices: about {c['n'] * (1 - c['need']):.1f}; "
            f"it had {c['losses']}", ""]
    for title, key in CUTS:
        rows = table(bs, key)
        if len(rows) > 40:                      # e.g. days: keep the ones that matter
            rows = [kv for kv in rows if kv[1]["losses"]]
            title += " - only those with a loss"
        out.append(title)
        out.append(f"  {'':<22}{'bets':>6}{'lost':>6}{'got':>9}{'needed':>9}{'net$':>10}{'c/ct':>8}")
        for k, v in rows:
            flag = "  <" if v["wr"] < v["need"] and v["losses"] else ""
            out.append(f"  {str(k):<22}{v['n']:>6}{v['losses']:>6}{v['wr']:>9.2%}"
                       f"{v['need']:>9.2%}{v['net']:>10.2f}{v['cpc']:>8.2f}{flag}")
        out.append("")
    cl = clusters(bs)
    out.append(f"losses opened in the same UTC hour: {sum(len(v) for _, v in cl)} of "
               f"{len(lost)} losses fall in {len(cl)} shared hour(s)")
    for k, v in cl:
        out.append(f"  {k}: " + ", ".join(sorted(b["series"] for b in v)))
    out += ["", f"every losing bet (newest first, up to {max_losses}):",
            f"  {'opened (UTC)':<17}{'ticker':<34}{'side':<5}{'price':>6}{'min left':>9}"
            f"{'depth':>7}{'pnl$':>8}"]
    for b in sorted(lost, key=lambda b: -(b["t_open"] or 0))[:max_losses]:
        ts = ("?" if b["t_open"] is None else
              datetime.fromtimestamp(b["t_open"], timezone.utc).strftime("%Y-%m-%d %H:%M"))
        ml = "?" if b["mins_left"] is None else f"{b['mins_left']:.0f}"
        dp = "none" if b["depth"] is None else f"{b['depth']:g}"
        out.append(f"  {ts:<17}{str(b['ticker']):<34}{b['side']:<5}{b['price']:>6.2f}"
                   f"{ml:>9}{dp:>7}{b['pnl']:>8.2f}")
    out += ["", "'<' marks a cell whose win rate is below what its prices needed. These cuts were",
            "chosen after the result was known: a bad cell can nominate a NEW rule to register",
            "and test forward; it cannot re-tune this one."]
    return "\n".join(out)


def _selftest() -> int:
    t0 = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc).timestamp()

    def pair(i, series, price, won, mins=50, depth=40):
        tk = f"{series}-26NOV20{i:02d}-B{i}"
        o = {"t": "open", "ts": sp._iso(datetime.fromtimestamp(t0 + 3600 * (i // 2), timezone.utc)),
             "ticker": tk, "rule": "R", "event": f"{series}-E{i}", "series": series,
             "side": "yes", "price": price, "contracts": 10, "fee": sp.kalshi_fee(price, 10),
             "depth": depth, "regime": "good", "v": 3,
             "close_time": sp._iso(datetime.fromtimestamp(t0 + 3600 * (i // 2) + mins * 60,
                                                          timezone.utc))}
        pnl = 10 * ((1 - price) if won else -price) - o["fee"]
        c = {"t": "close", "ticker": tk, "rule": "R", "event": o["event"], "series": series,
             "side": "yes", "price": price, "result": "yes" if won else "no", "won": won,
             "pnl": round(pnl, 4)}
        return [o, c]
    rows = []
    for i in range(10):
        rows += pair(i, "KXTEMPMIAH" if i % 2 else "KXTEMPNYCHS", 0.98, won=i not in (0, 1))
    rows += [rows[-1]]                                   # a duplicated close: counted once
    rows += pair(50, "KXTEMPNYCHS", 0.97, True)[:1]      # still open: not a settled bet
    other = pair(60, "KXTEMPNYCHS", 0.97, False)
    rows += [dict(r, rule="OTHER") for r in other]       # another rule's bet
    bs = bets(rows, "R")
    assert len(bs) == 10 and sum(not b["won"] for b in bs) == 2, len(bs)
    assert bets(rows, "R", named_at=t0 + 3600 * 2) and len(bets(rows, "R", t0 + 7200)) == 6
    c = cell(bs)
    assert abs(c["wr"] - 0.8) < 1e-9 and abs(c["need"] - (0.98 + sp.kalshi_fee(0.98, 10) / 10)) < 1e-9
    by = dict(table(bs, CUTS[0][1]))
    assert by["KXTEMPMIAH"]["losses"] == 1 and by["KXTEMPNYCHS"]["n"] == 5
    assert bs[0]["mins_left"] == 50 and bs[0]["strike"] == "B"
    assert [k for k, _ in clusters(bs)] == ["2026-11-20 15h"]       # both losses, one hour
    text = render("R", bs)
    assert "10 settled bets, 2 lost" in text and "one loss costs" in text
    assert "2 of 2 losses fall in 1 shared hour" in text
    assert _bucket(None, (1, 2)) == "unknown" and _bucket(0, (1, 2)) == "under 1"
    assert _bucket(1.5, (1, 2)) == "1-2" and _bucket(9, (1, 2)) == "2+"
    assert "no settled forward bets" in render("NONE", [])
    print("selftest OK")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if args[0] == "selftest":
        return _selftest()
    rule = args[0]
    max_losses = int(args[args.index("--losses") + 1]) if "--losses" in args else 40
    known = sp.registered_rules()
    if rule not in known:
        print(f"no rule named {rule}. Registered: {', '.join(sorted(known)) or 'none'}")
        return 1
    named_at = sp._ts(known[rule].get("named_at")) or 0.0
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    print(render(rule, bets(sp._load_jsonl(sp.LEDGER), rule, named_at), max_losses))
    return 0


if __name__ == "__main__":
    sys.exit(main())
