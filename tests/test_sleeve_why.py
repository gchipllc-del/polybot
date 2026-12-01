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
