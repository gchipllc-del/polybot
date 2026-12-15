"""sleeve_why: the read-only breakdown of where a forward rule's result comes from."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import sleeve_paper as sp  # noqa: E402
import sleeve_why as sw  # noqa: E402


def test_selftest_passes():
    assert sw._selftest() == 0


def test_the_bets_are_the_ones_the_report_scores(tmp_path):
    """Same selection as sleeve_paper.trades_of: one bet per ticker, only after
    named_at, only this rule - so the breakdown adds up to the report's numbers."""
    rows = []
    for i, won in enumerate([True, True, False, True]):
        tk = f"KXTEMPMIAH-X{i}-T{i}"
        rows.append({"t": "open", "ts": f"2026-11-2{i}T10:00:00+00:00", "ticker": tk,
                     "rule": "R", "event": f"E{i}", "series": "KXTEMPMIAH", "side": "no",
                     "price": 0.97, "contracts": 10, "fee": 0.03, "depth": None})
        rows.append({"t": "close", "ticker": tk, "rule": "R", "event": f"E{i}",
                     "series": "KXTEMPMIAH", "side": "no", "price": 0.97, "won": won,
                     "pnl": 0.27 if won else -9.73})
    rules = {"R": {"name": "R", "named_at": "2026-11-21T00:00:00+00:00"}}
    mine = sw.bets(rows, "R", sp._ts(rules["R"]["named_at"]))
    theirs = sp.trades_of(rows, rules)["R"]
    assert len(mine) == len(theirs) == 3
    assert abs(sum(b["pnl"] for b in mine) - sum(t["pnl"] for t in theirs)) < 1e-9
    c = sw.cell(mine)
    assert c["losses"] == 1 and abs(c["need"] - 0.973) < 1e-9
    text = sw.render("R", mine)
    assert "none" in text and "T" in dict(sw.table(mine, sw.CUTS[3][1]))


def test_it_never_writes(tmp_path, monkeypatch, capsys):
    led, reg = tmp_path / "l.jsonl", tmp_path / "r.jsonl"
    reg.write_text('{"t": "rule", "name": "R", "named_at": "2026-11-01T00:00:00+00:00"}\n')
    led.write_text("")
    monkeypatch.setattr(sp, "LEDGER", led)
    monkeypatch.setattr(sp, "RULES", reg)
    monkeypatch.setattr(sp.registered_rules, "__defaults__", (reg,))
    before = (led.read_bytes(), reg.read_bytes())
    monkeypatch.setattr(sys, "argv", ["sleeve_why.py", "R"])
    assert sw.main() == 0 and "no settled forward bets" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["sleeve_why.py", "NOPE"])
    assert sw.main() == 1
    assert (led.read_bytes(), reg.read_bytes()) == before


# ── a rule that sells early (an updown rule with a take-profit) ──────────────

def _tp_ledger(n_tp=11, n_win=6, n_loss=6, price=0.70):
    """23 closed bets of one rule at 70c x 10: 11 sold early at +10c (two fees), 6 held
    and won, 6 held and lost - the shape the review found described upside down."""
    rows = []
    fee = sp.kalshi_fee(price, 10)
    for i in range(n_tp + n_win + n_loss):
        tk = f"KXBTC15M-W{i:03d}-00"
        o = {"t": "open", "ts": f"2026-12-01T10:{i:02d}:00+00:00", "ticker": tk,
             "rule": "UD_TP", "event": f"KXBTC15M-W{i:03d}", "series": "KXBTC15M",
             "side": "no", "price": price, "contracts": 10, "fee": fee, "depth": 40,
             "kind": "updown", "tp": round(price + 0.10, 2)}
        rows.append(o)
        if i < n_tp:
            pos = dict(o)
            rows.append(sp.take_profit_close(pos, round(price + 0.10, 2), 40,
                                             sp._now()))
        else:
            won = i < n_tp + n_win
            pnl = 10 * ((1 - price) if won else -price) - fee
            rows.append({"t": "close", "ticker": tk, "rule": "UD_TP", "event": o["event"],
                         "series": "KXBTC15M", "side": "no", "price": price,
                         "result": "no" if won else "yes", "won": won, "pnl": round(pnl, 4)})
    return rows


def test_a_take_profit_rule_is_not_described_with_settlement_arithmetic():
    """Before: 'win rate got 73.91%  win rate NEEDED to break even 69.77%' and 'losses it
    could afford: about 7.0; it had 6' for a rule that was $12 down - price + fee is the
    break-even only when a win pays $1, and a take-profit win pays the exit gain less
    two fees."""
    bs = sw.bets(_tp_ledger(), "UD_TP")
    c = sw.cell(bs)
    assert (c["n"], c["tp"], c["losses"]) == (23, 11, 6) and c["net"] < 0
    assert c["need"] is None
    # the settlement figure it used to print would have called this rule a winner
    old_need = sum(b["need"] for b in bs) / len(bs)
    assert c["wr"] > old_need and len(bs) * (1 - old_need) > c["losses"]
    # ... and the realised break-even says what happened: it needed more than it got
    assert c["need_real"] > c["wr"]
    text = sw.render("UD_TP", bs)
    assert "23 closed bets (11 sold early by take-profit, 12 held to settlement), 6 lost" in text
    assert "NEEDED to break even" not in text and "could afford" not in text
    assert "settled bets" not in text
    assert f"loss: {c['need_real']:.2%}" in text
    by = dict(sw.table(bs, lambda b: b["via"]))
    assert by["take_profit"]["n"] == 11 and by["take_profit"]["need"] is None
    assert by["settlement"]["n"] == 12 and by["settlement"]["need"] is not None
    lines = text.splitlines()
    i = lines.index("how the bet closed")
    cut = "\n".join(lines[i:i + 4])
    assert "take_profit" in cut and "settlement" in cut and "n/a" in cut
    # a cut that mixes the two has no entry-price break-even: n/a, and '<' = lost money
    row = next(ln for ln in lines if ln.strip().startswith("KXBTC15M"))
    assert "n/a" in row and row.endswith("<")
    assert "'<' marks" in text and "needed = n/a" in text


def test_a_take_profit_rule_with_no_loss_yet_does_not_divide_by_zero():
    bs = sw.bets(_tp_ledger(n_tp=3, n_win=0, n_loss=0), "UD_TP")
    assert sw.cell(bs)["need_real"] is None
    assert "cannot be said yet" in sw.render("UD_TP", bs)


def test_a_rule_held_to_settlement_reads_exactly_as_it_did(tmp_path):
    """The description of every rule already running is byte for byte what the committed
    sleeve_why printed. Pinned to the commit that added the script - once this change is
    committed HEAD is the new code and a comparison with it would prove nothing."""
    import importlib.util
    import subprocess
    import pytest
    baseline = "4d7a8a6642527cd8fa9ac8c7b8ead0f141fda6ba"
    try:
        src = subprocess.run(["git", "show", f"{baseline}:scripts/sleeve_why.py"],
                             cwd=ROOT, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        pytest.skip(f"git is not available to load the baseline: {e}")
    if src.returncode != 0:
        pytest.skip("the baseline commit is not in this checkout (a shallow clone?)")
    path = tmp_path / "sleeve_why_baseline.py"
    path.write_bytes(src.stdout)
    spec = importlib.util.spec_from_file_location("sleeve_why_baseline", path)
    old = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(old)
    finally:
        sys.path[:] = saved
    assert "tp" not in old.cell([{"won": True, "n": 1, "pnl": 1.0, "need": 0.5}])
    rows = []
    for i in range(60):
        series = ("KXTEMPNYCHS", "KXTEMPMIAH", "KXHIGHCHI")[i % 3]
        tk = f"{series}-26NOV{i:02d}-{'BT'[i % 2]}{i}"
        price = (0.97, 0.98, 0.93, 0.55)[i % 4]
        won = i % 9 != 0
        o = {"t": "open", "ts": f"2026-11-{1 + i % 28:02d}T{i % 24:02d}:00:00+00:00",
             "ticker": tk, "rule": "R", "event": f"E{i}", "series": series,
             "side": ("yes", "no")[i % 2], "price": price, "contracts": (10, 1)[i % 5 == 0],
             "depth": (None, 15, 400)[i % 3], "regime": "good", "v": 3, "life_frac": 0.5,
             "close_time": f"2026-11-{1 + i % 28:02d}T{i % 24:02d}:45:00+00:00"}
        o["fee"] = sp.kalshi_fee(price, o["contracts"])
        n = o["contracts"]
        rows += [o, {"t": "close", "ticker": tk, "rule": "R", "event": o["event"],
                     "series": series, "side": o["side"], "price": price,
                     "result": "yes", "won": won,
                     "pnl": round(n * ((1 - price) if won else -price) - o["fee"], 4)}]
    assert sw.render("R", sw.bets(rows, "R")) == old.render("R", old.bets(rows, "R"))
    assert sw.render("R", sw.bets(rows, "R"), 5) == old.render("R", old.bets(rows, "R"), 5)
    assert sw.render("NONE", []) == old.render("NONE", [])
