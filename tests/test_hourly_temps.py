"""hourly_temps: settlements, index reading at entry, the conditional pick. Fakes only."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import hourly_temps as ht  # noqa: E402

T0 = 1_794_798_000.0          # an exact hour (2026-11-16 03:00Z)


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _market(ev, settle, strike, value, result=None):
    res = result or ("yes" if value > strike else "no")
    return {"ticker": f"{ev}-T{strike}", "event_ticker": ev, "strike_type": "greater",
            "floor_strike": strike, "open_time": _iso(settle - 3600),
            "close_time": _iso(settle), "result": res, "expiration_value": f"{value:.2f}"}


def test_selftest_passes():
    assert ht._selftest() == 0


def test_margin_is_distance_to_the_strike_line_on_the_favored_side():
    assert ht.favored(66.99, 68.0) == ("yes", 1.0)       # '67 or above' at 68
    assert ht.favored(68.99, 68.0) == ("no", 1.0)        # '69 or above' at 68
    assert ht.favored(67.99, 68.0) == ("yes", 0.0)       # sitting on the line
    assert ht.favored(40.99, 38.84) == ("no", 2.16)      # index values are not integers
    assert ht.favored(35.99, 39.56) == ("yes", 3.56)


def test_fetch_settled_paginates_and_event_rows_groups():
    pages = [{"markets": [_market("S-A", T0, 66.99, 68.0), _market("S-A", T0, 68.99, 68.0)],
              "cursor": "c1"},
             {"markets": [_market("S-B", T0 + 3600, 66.99, 66.0)], "cursor": ""}]
    calls = []

    def get(url, params):
        calls.append(dict(params))
        return pages[len(calls) - 1]
    ms = ht.fetch_settled("S", get=get, sleep_s=0)
    assert len(ms) == 3 and calls[1]["cursor"] == "c1"
    assert all(c["status"] == "settled" for c in calls)
    evs = ht.event_rows(ms)
    assert [e["event"] for e in evs] == ["S-A", "S-B"]
    assert evs[0]["value"] == 68.0 and evs[0]["settle_ts"] == T0
    assert [s["strike"] for s in evs[0]["strikes"]] == [66.99, 68.99]
    assert all(ht.consistent(e) for e in evs)
    bad = ht.event_rows([_market("S-C", T0, 66.99, 68.0, result="no")])
    assert not ht.consistent(bad[0])


def test_parse_iem_csv_both_formats_skip_missing():
    a = "station,valid,tmpf\nLAX,2026-11-16 02:53,68.00\nLAX,2026-11-16 02:55,M\n"
    b = "station,station_name,valid(UTC),tmpf\nMIA,MIAMI,2026-11-16 02:00,77\n"
    assert ht.parse_iem_csv(a) == {"LAX": [(T0 - 7 * 60, 68.0)]}
    assert ht.parse_iem_csv(b)["MIA"] == [(T0 - 3600, 77.0)]


def test_fetch_1min_chunks_the_range():
    seen = []

    def get_text(url, params):
        seen.append((params["sts"], params["ets"]))
        return "station,station_name,valid(UTC),tmpf\nMIA,MIAMI,%s,70\n" % (
            params["sts"].replace("T", " ").replace("Z", ""))
    obs = ht.fetch_1min("MIA", T0, T0 + 25 * 86400, get_text=get_text, chunk_days=10)
    assert len(seen) == 3 and len(obs) == 3


def test_reading_at_entry_uses_previous_value_and_delayed_proxy_change():
    evs = [{"event": "S-0", "settle_ts": T0, "value": 50.0, "strikes": []},
           {"event": "S-1", "settle_ts": T0 + 3600, "value": 53.0, "strikes": []},
           {"event": "S-3", "settle_ts": T0 + 3 * 3600, "value": 40.0, "strikes": []}]
    prev = ht.prev_values(evs)
    assert prev == {"S-1": 50.0}                 # S-3 has no previous hour
    one = {"A": [(T0, 60.0), (T0 + 24 * 60, 61.0), (T0 + 25 * 60, 64.0)],
           "B": [(T0, 40.0), (T0 + 25 * 60, 42.0)]}
    e = evs[1]
    assert ht.reading_at_entry(e, 60, prev, one, ["A", "B"]) == 50.0
    # entry 30m before, the app shows the index 5 minutes late -> change to T0+25m
    assert ht.reading_at_entry(e, 30, prev, one, ["A", "B"]) == 53.0
    assert ht.reading_at_entry(evs[2], 30, prev, one, ["A"]) is None
    # a station missing at either end is left out (no mix shift)
    one["C"] = [(T0 + 25 * 60, 99.0)]
    assert ht.reading_at_entry(e, 30, prev, one, ["A", "B", "C"]) == 53.0
    assert ht.quote_time(T0 + 3600, 60) == T0 + 300
    assert ht.quote_time(T0 + 3600, 30) == T0 + 1800


def _ev(strikes, value, settle=T0):
    return {"event": "S-X", "settle_ts": settle, "value": value,
            "strikes": [{"ticker": f"S-X-T{k}", "strike": k,
                         "result": "yes" if value > k else "no"} for k in strikes]}


def test_pick_largest_in_band_margin_and_statuses():
    e = _ev([63.99, 64.99, 65.99, 66.99, 68.99, 70.99], value=68.0)
    q = T0 - 1800
    c = {  # (end_ts, yes_bid, yes_ask, lo, hi, vol)
        "S-X-T63.99": [(q - 30, 0.99, 1.0, None, None, 0)],   # yes priced out
        "S-X-T64.99": [(q - 30, 0.98, 0.99, 0.99, 0.99, 3), (q + 30, 0.98, 0.99, 0.99, 0.99, 3)],
        "S-X-T65.99": [(q - 30, 0.96, 0.98, None, None, 0)],
        "S-X-T66.99": [(q - 30, 0.90, 0.95, None, None, 0)],  # margin 1 only
        "S-X-T68.99": [(q - 30, 0.02, 0.04, None, None, 0)],  # NO at 98c, margin 1
        "S-X-T70.99": [(q - 30, 0.0, 0.01, None, None, 0)],   # NO priced out (no bid)
    }
    got = ht.pick(e, 68.0, c, q, 2.0)
    assert got["status"] == "bet" and got["strike"] == 64.99 and got["side"] == "yes"
    assert got["margin"] == 3.0 and got["ask"] == 0.99 and got["won"] and got["trade_ok"]
    assert ht.pick(e, 68.0, c, q, 5.0)["status"] == "none"
    only_out = {k: v for k, v in c.items() if k in ("S-X-T63.99", "S-X-T70.99")}
    assert ht.pick(e, 68.0, only_out, q, 2.0)["status"] == "priced_out"
    assert ht.pick(e, 68.0, {}, q, 2.0)["status"] == "no_quote"
    stale = {"S-X-T64.99": [(q - 3600, 0.98, 0.99, None, None, 0)]}
    assert ht.pick(e, 68.0, stale, q, 2.0)["status"] == "no_quote"


def test_trade_confirmed_needs_a_print_through_the_price():
    q = T0
    yes_ok = [(q + 60, 0.97, 0.98, 0.98, 0.98, 5)]
    assert ht.trade_confirmed(yes_ok, q, "yes", 0.98)
    assert not ht.trade_confirmed([(q + 60, 0.97, 0.98, 0.99, 0.99, 5)], q, "yes", 0.98)
    assert not ht.trade_confirmed([(q + 60, 0.97, 0.98, 0.98, 0.98, 0)], q, "yes", 0.98)
    # buying NO at 0.98 = selling YES at 0.02: needs a YES print >= 0.02
    assert ht.trade_confirmed([(q + 60, 0.02, 0.03, 0.02, 0.03, 1)], q, "no", 0.98)


def test_score_fee_breakeven_and_exact_p():
    bets = [{"event": f"E{i}", "ask": 0.98, "won": True} for i in range(50)]
    t = ht.score(bets)
    # 10-lot fee at 98c: ceil(0.07*10*.98*.02*100)/100 = $0.02 -> 0.2c per contract
    assert abs(t["breakeven"] - 0.982) < 1e-9
    assert abs(t["pnl_pc"] - 0.018) < 1e-9 and t["wins"] == 50
    assert abs(t["p"] - 0.982 ** 50) < 1e-6           # 50 straight wins is weak evidence
    m = ht.score(bets, maker=True)
    assert abs(m["pnl_pc"] - 0.02) < 1e-9 and m["p"] < t["p"]
    lost = ht.score(bets + [{"event": "L", "ask": 0.98, "won": False}])
    assert lost["pnl_pc"] < t["pnl_pc"] and lost["p"] > t["p"]


def test_flip_table_counts_strikes_and_events():
    e1 = _ev([63.99, 66.99, 69.99], value=68.0)
    e1["event"] = "E1"
    e2 = _ev([63.99, 66.99, 69.99], value=70.5)
    e2["event"] = "E2"
    rows = ht.flip_table([e1, e2], {"E1": 68.0, "E2": 68.0}, edges=(0, 2, 4))
    # reading 68 for both: 66.99 yes m1, 69.99 no m2, 63.99 yes m4
    by = {r["lo"]: r for r in rows}
    assert by[0]["strikes"] == 2 and by[0]["flips"] == 0
    assert by[2]["strikes"] == 2 and by[2]["flips"] == 1 and by[2]["events_flipped"] == 1
    assert by[4]["strikes"] == 2 and by[4]["flips"] == 0


def test_calibrate_and_run_conditional_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    s = "KXTEMPMIAH"
    evs = []
    for i in range(4):
        settle = T0 + i * 3600
        evs.append({"event": f"{s}-H{i}", "series": s, "open_ts": settle - 3600,
                    "settle_ts": settle, "value": 70.0 + i,
                    "strikes": [{"ticker": f"{s}-H{i}-T{k}", "strike": k,
                                 "result": "yes" if 70.0 + i > k else "no"}
                                for k in (65.99, 66.99, 74.99, 76.99)]})
    (tmp_path / f"settle_{s}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")
    # proxy: MIA warms 1 degF per hour, linearly
    rows = ["station,valid,tmpf"]
    for k in range(0, 4 * 60 + 1):
        ts = T0 - 3600 + k * 60
        rows.append(f"MIA,{datetime.fromtimestamp(ts, tz=timezone.utc):%Y-%m-%d %H:%M},"
                    f"{69.0 + k / 60.0:.2f}")
    (tmp_path / "asos1min_MIA.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    cal = ht.calibrate(s, evs, ht.load_1min(ht.PROXY[s]))
    assert cal["persistence"]["n"] == 3 and abs(cal["persistence"]["mae"] - 1.0) < 1e-9
    assert cal["proxy"]["mae"] < 1e-6

    final = tmp_path / "final"
    final.mkdir()
    lines = []
    for e in evs:
        for st in e["strikes"]:
            for mins in range(0, 61):
                ts = e["settle_ts"] - 3600 + mins * 60
                yes_fav = st["result"] == "yes"
                yb, ya = (0.97, 0.98) if yes_fav else (0.02, 0.03)
                lines.append(json.dumps({"t": "candle", "series": s, "ticker": st["ticker"],
                                         "end_period_ts": ts,
                                         "yes_bid": {"close_dollars": f"{yb:.4f}"},
                                         "yes_ask": {"close_dollars": f"{ya:.4f}"},
                                         "price": {}, "volume_fp": "0.00"}))
    (final / f"{s}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    res = ht.run_conditional([s], final, margins=(2.0,), entries=(60, 30))
    c60 = res[(60, 2.0)]
    assert c60["counts"].get("no_reading") == 1          # the first hour has no previous
    assert len(c60["bets"]) == 3 and all(b["won"] for b in c60["bets"])
    assert all(b["ask"] == 0.98 for b in c60["bets"])
    assert len(res[(30, 2.0)]["bets"]) == 3
    txt = ht.report_conditional(res)
    assert "60m" in txt and "30m" in txt


# ── stations tops up its files; settlements pages to the end (research-tools#4) ──

def _evs(s, first_settle, n):
    return [{"event": f"{s}-H{i}", "series": s, "open_ts": first_settle + i * 3600 - 3600,
             "settle_ts": first_settle + i * 3600, "value": 70.0, "strikes": []}
            for i in range(n)]


def _write_settle(tmp_path, s, evs):
    (tmp_path / f"settle_{s}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")


class FakeIem:
    """The IEM 1-minute archive: one reading a minute up to `upto` (it lags real time),
    minus the minutes in `holes`; value = base + minute index / 600 (or `override`)."""

    def __init__(self, upto, holes=(), override=None):
        self.upto, self.holes, self.override, self.calls = upto, set(holes), override or {}, []

    def __call__(self, url, params):
        st = params["station"]
        f = "%Y-%m-%dT%H:%MZ"
        a = datetime.strptime(params["sts"], f).replace(tzinfo=timezone.utc).timestamp()
        b = datetime.strptime(params["ets"], f).replace(tzinfo=timezone.utc).timestamp()
        self.calls.append((st, a, b))
        rows = ["station,station_name,valid(UTC),tmpf"]
        t = a - a % 60
        while t < min(b, self.upto):
            if t not in self.holes:
                v = self.override.get(t, round(60 + (t - T0) / 36000.0, 2))
                rows.append(f"{st},X,{datetime.fromtimestamp(t, tz=timezone.utc):%Y-%m-%d %H:%M},{v}")
            t += 60
        return "\n".join(rows) + "\n"


def _stored(tmp_path, st):
    return ht.parse_iem_csv((tmp_path / f"asos1min_{st}.csv").read_text(encoding="utf-8"))[st]


def test_stations_tops_up_a_station_file_once_newer_events_have_settled(tmp_path,
                                                                        monkeypatch, capsys):
    """Before: a station file on disk was skipped however old it was - 0 downloads, no
    line printed, exit 0 - and every event settled since had no 30-minute reading."""
    s = "KXTEMPMIAH"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["MIA", "OPF"]})
    _write_settle(tmp_path, s, _evs(s, T0, 24))
    day1 = T0 + 23 * 3600 + 7200
    iem = FakeIem(upto=day1 - 19 * 3600)                # the archive lags 19 h
    assert ht.cmd_stations([s], get_text=iem, now=lambda: day1) == 0
    first = _stored(tmp_path, "MIA")
    assert first[-1][0] < T0 + 23 * 3600 - 3600       # short at the newest end
    out = capsys.readouterr().out
    assert out.count("downloaded") == 2 and "[note] MIA" in out

    # eight days on: 192 more events settled, the archive has caught up to 19 h ago
    _write_settle(tmp_path, s, _evs(s, T0, 24 * 9))
    day9 = T0 + (24 * 9 - 1) * 3600 + 7200
    iem2 = FakeIem(upto=day9 - 19 * 3600)
    assert ht.cmd_stations([s], get_text=iem2, now=lambda: day9) == 0
    assert {c[0] for c in iem2.calls} == {"MIA", "OPF"}
    got = _stored(tmp_path, "MIA")
    assert got[0] == first[0] and got[-1][0] >= day9 - 19 * 3600 - 60
    assert len({ts for ts, _ in got}) == len(got)              # no minute twice
    # the top-up starts 2 days before the last stored minute, not at the span's start
    assert min(c[1] for c in iem2.calls) >= first[-1][0] - 2 * 86400 - 60
    lines = capsys.readouterr().out.splitlines()
    assert sum("topped up" in x for x in lines) == 2


def test_stations_refills_minutes_the_archive_filled_in_late(tmp_path, monkeypatch, capsys):
    s = "KXTEMPMIAH"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["MIA"]})
    _write_settle(tmp_path, s, _evs(s, T0, 48))
    now = T0 + 49 * 3600
    late = {T0 + 40 * 3600 + k * 60 for k in range(30)}   # missing on the first pull
    ht.cmd_stations([s], get_text=FakeIem(upto=T0 + 42 * 3600, holes=late), now=lambda: now)
    assert not late & {ts for ts, _ in _stored(tmp_path, "MIA")}
    fixed = {T0 + 39 * 3600: 99.0}                        # and one minute corrected
    ht.cmd_stations([s], get_text=FakeIem(upto=now, override=fixed), now=lambda: now)
    got = dict(_stored(tmp_path, "MIA"))
    assert late <= set(got) and got[T0 + 39 * 3600] == 99.0


def test_stations_fetches_the_start_a_file_is_missing_and_says_when_up_to_date(
        tmp_path, monkeypatch, capsys):
    s = "KXTEMPMIAH"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["MIA"]})
    _write_settle(tmp_path, s, _evs(s, T0 + 48 * 3600, 24))
    now = T0 + 80 * 3600
    ht.cmd_stations([s], get_text=FakeIem(upto=now), now=lambda: now)
    # older settlements arrive (e.g. a run without --max): the file now starts too late
    _write_settle(tmp_path, s, _evs(s, T0, 72))
    iem = FakeIem(upto=now)
    ht.cmd_stations([s], get_text=iem, now=lambda: now)
    assert _stored(tmp_path, "MIA")[0][0] <= T0 - 3 * 3600 + 60
    assert iem.calls[0][1] == T0 - 3 * 3600
    capsys.readouterr()
    iem3 = FakeIem(upto=now)
    assert ht.cmd_stations([s], get_text=iem3, now=lambda: now) == 0
    assert iem3.calls == [] and "MIA: up to date" in capsys.readouterr().out


def test_stations_refresh_downloads_again_and_a_failed_write_keeps_the_old_file(
        tmp_path, monkeypatch, capsys):
    s = "KXTEMPMIAH"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["MIA"]})
    _write_settle(tmp_path, s, _evs(s, T0, 6))
    now = T0 + 8 * 3600
    ht.cmd_stations([s], get_text=FakeIem(upto=now), now=lambda: now)
    iem = FakeIem(upto=now, override={T0: 12.5})
    ht.cmd_stations([s], get_text=iem, refresh=True, now=lambda: now)
    assert iem.calls[0][1] == T0 - 3 * 3600 and dict(_stored(tmp_path, "MIA"))[T0] == 12.5
    before = (tmp_path / "asos1min_MIA.csv").read_bytes()

    def refuse(src, dst):
        raise PermissionError("in use")
    monkeypatch.setattr(ht.os, "replace", refuse)
    assert ht.cmd_stations([s], get_text=FakeIem(upto=now), refresh=True,
                           now=lambda: now) == 1
    assert (tmp_path / "asos1min_MIA.csv").read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))
    assert "could not write" in capsys.readouterr().out


def _listing(n_markets):
    """A settled-market listing of n_markets (10 per hourly event), newest first."""
    def get(url, params):
        start = int(params.get("cursor") or 0)
        lim = int(params["limit"])
        ms = []
        for k in range(start, min(n_markets, start + lim)):
            ev = n_markets // 10 - 1 - k // 10
            ms.append(_market(f"S-{ev:06d}", T0 + ev * 3600, 60.99 + k % 10, 65.0))
        nxt = start + lim
        return {"markets": ms, "cursor": str(nxt) if nxt < n_markets else ""}
    return get


def test_settlements_pages_past_30000_markets(tmp_path, monkeypatch, capsys):
    """Before: the listing stopped at 30,000 markets without a word, so from ~125 days
    after a series listed every re-run dropped its oldest events."""
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht.time, "sleep", lambda s: None)
    assert ht.cmd_settlements(["S"], get=_listing(35_000)) == 0
    evs = ht.load_settlements("S")
    assert len(evs) == 3_500 and evs[0]["settle_ts"] == T0
    assert "[warn]" not in capsys.readouterr().out


def test_settlements_says_loudly_when_an_explicit_cap_cut_the_history(tmp_path, monkeypatch,
                                                                     capsys):
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht.time, "sleep", lambda s: None)
    assert ht.cmd_settlements(["S"], get=_listing(5_000), max_markets=2_000) == 0
    out = capsys.readouterr().out
    first = ht.load_settlements("S")[0]["settle_ts"]
    assert "[warn] S: STOPPED at the --max cap of 2000" in out
    assert f"{datetime.fromtimestamp(first, tz=timezone.utc):%Y-%m-%d}" in out.split("[warn]")[1]
    ht.cmd_settlements(["S"], get=_listing(2_000), max_markets=2_000)
    assert "[warn]" not in capsys.readouterr().out       # the cap took everything


def test_minute_parse_matches_strptime():
    cases = ["2026-11-16 02:53", " 2026-11-16 02:53 ", "2026-12-31 23:59", "2024-02-29 00:00",
             "2026-11-16 24:00", "2026-11-16 23:60", "2026-02-30 01:00", "2026-11-16 2:53",
             "2026-1-16 02:53", "2026-11-16T02:53", "garbage", "", "2026-11-16 ٠٢:53"]
    for t in cases:
        try:
            want = datetime.strptime(t.strip(), "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            want = ValueError
        try:
            got = ht._minute_ts(t)
        except ValueError:
            got = ValueError
        assert got == want, t
    for k in range(0, 3 * 86400, 47 * 60):
        t = f"{datetime.fromtimestamp(T0 + k, tz=timezone.utc):%Y-%m-%d %H:%M}"
        assert ht._minute_ts(t) == T0 + k - (T0 + k) % 60


def test_report_parses_each_station_file_once(tmp_path, monkeypatch, capsys):
    """Before: load_1min ran three times per series (calibration, base rate, conditional)
    - most of the report's run time, and it grows with every day of history."""
    s = "KXTEMPMIAH"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["MIA"]})
    evs = _evs(s, T0, 6)
    for e in evs:
        e["strikes"] = [{"ticker": f"{e['event']}-T66.99", "strike": 66.99, "result": "yes"}]
    _write_settle(tmp_path, s, evs)
    ht.cmd_stations([s], get_text=FakeIem(upto=T0 + 8 * 3600), now=lambda: T0 + 8 * 3600)
    (tmp_path / "final").mkdir()
    (tmp_path / "final" / f"{s}.jsonl").write_text(
        "\n".join(json.dumps({"t": "candle", "ticker": e["strikes"][0]["ticker"],
                              "end_period_ts": e["settle_ts"] - 1800,
                              "yes_bid": {"close_dollars": "0.97"},
                              "yes_ask": {"close_dollars": "0.98"}}) for e in evs) + "\n",
        encoding="utf-8")
    real, calls = ht.load_1min, []
    monkeypatch.setattr(ht, "load_1min", lambda st: calls.append(st) or real(st))
    capsys.readouterr()
    assert ht.cmd_report([s], tmp_path / "final") == 0
    assert calls == [["MIA"]]
    assert "proxy" in capsys.readouterr().out


def test_stations_skips_a_station_iem_has_no_data_for_unless_refreshed(tmp_path, monkeypatch,
                                                                      capsys):
    s = "KXTEMPCHIHS"
    monkeypatch.setattr(ht, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ht, "PROXY", {s: ["DPA"]})
    _write_settle(tmp_path, s, _evs(s, T0, 6))
    now = T0 + 8 * 3600
    empty = FakeIem(upto=0)
    ht.cmd_stations([s], get_text=empty, now=lambda: now)
    assert (tmp_path / "asos1min_DPA.csv").read_text() == "station,valid,tmpf\n"
    again = FakeIem(upto=0)
    assert ht.cmd_stations([s], get_text=again, now=lambda: now) == 0
    assert again.calls == [] and "DPA: no readings on file" in capsys.readouterr().out
    ht.cmd_stations([s], get_text=again, refresh=True, now=lambda: now)
    assert again.calls
