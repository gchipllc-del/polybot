# Watchdog (`scripts/healthcheck.py`) - change notes

The watchdog runs every 15 minutes as `PolybotHealth`
(`healthcheck.py --repair --quiet --log --fast`) and writes one line per run to
`logs/healthcheck.log`, plus detail for anything that is not OK. These notes record what
changed in it and what to look at on the host afterwards. Nothing here changes a trade,
a price, a size or a score: the watchdog only reads.

## 2026-11-25 - audit wave 2

### The collector log is read as its tail (news-health#4)

Before: `[model]` parsed every row of `data/stage0_crypto.jsonl` every run to judge its
last 24 hours (8-10 s and 1.2 GB at today's size; about 50 s and 5.7 GB at five times
that, and `MemoryError` under a 1 GB cap). Now `[depth]` and `[model]` share one parse
of the log's tail: the last 8 MB, doubled until it reaches 48 h before the newest row.
The one case a tail cannot see by itself - one series missing for days and back within
the last day - is found by a byte search for that series' last row before the tail.
Measured on synthetic host-sized data (the four file checks together):

| log size | before | after |
|---|---|---|
| 100 MB (today) | 8.0-8.4 s, 1,156 MB | 1.3 s, 242 MB |
| 500 MB (5x) | 40.1 s, 5,725 MB | 5.1 s, 805 MB |

Fifteen planted defects gave the same failing checks as the full read. What remains is
the crypto ledger, still read in full (now once per run, not twice).

The `[data]` line reports the collector log's size (`stage0 fresh (0.5 min, 99.7 MB)`)
instead of a row count. The 'history' notes about rows older than a day no longer
appear in the watchdog's detail; `py scripts\diagnostics.py run` still reads every row
and prints them.

Each read is one open + read + close, so the collector's daily rotation (rows past 30
days moved to `data\archive\`) can replace the file between two reads.

**On the host:** the `PolybotHealth` run should take a few seconds; nothing to do.

### `[api]` judges the crypto page's snapshot rebuild (dashboards#3, watchdog half)

The crypto page serves its last `/api/all` snapshot while it rebuilds the next one in
the background. A rebuild that hangs, or one that cannot start, froze the page behind
HTTP 200, and the watchdog said `/api/all healthy`. It now reads the body's
`rebuild_started` and `last_rebuild_error` (added to the dashboard in wave 1):

- `last_rebuild_error` set: WARN; still set at the next run: FAIL ("numbers are frozen").
- a rebuild running more than 3 min: WARN; more than 10 min: FAIL ("stuck"; restart
  PolybotDashboards). A rebuild takes about 15 s today.
- neither key (a dashboard still on older code): judged as before. `age_s` is not
  judged - the watchdog's own lone request always gets an old snapshot.

**On the host:** restart PolybotDashboards after the pull so the page sends the keys.

### `[sleeves]` judges failing fill checks (sleeve trader VERSION 3)

With owner decision A the sleeve fill gate skips a candidate whose order-book lookup
fails (it used to book it unchecked). Lookups that keep failing would leave the trader
cycling with a clean heartbeat and entering nothing, so the watchdog reads two new
heartbeat keys:

- `depth_error_streak` >= 5 (every needed fill check failed for five cycles running):
  FAIL - "the sleeve trader is entering NOTHING".
- `depth_errors` > 0 at two runs in a row: WARN - entries are being lost.
- keys absent (a trader not restarted since the pull): unknown, as before.

**On the host:** restart PolybotSleeves after the pull so the heartbeat carries them.

### Retired: PolybotHermes, the weather page, the trend snapshot (owner decision E)

- `install_autostart.ps1` no longer registers **PolybotHermes** and removes a
  registration left by an earlier install (silently when there is none; `-Uninstall`
  removes it too). `py scripts\hermes.py review` still runs by hand.
- `[tasks]` never expected PolybotHermes; a host that still has it registered gets an
  OK note, `PolybotHermes is retired (...) - re-run install_autostart.ps1 to remove it`,
  never a fault and never a repair.
- The installer no longer advertises the weather page on port 5154 (its summary lists
  5153 and the command center on 5155). The `[ports]` list itself is changed with the
  dashboards (`run_dashboards` no longer starts that page).
- `[data]` no longer reports the hourly trend snapshot (`stage0_history.jsonl`), which
  the collector no longer writes: no "no trend snapshots yet" warning on a fresh install.

**On the host:** re-run `install_autostart.ps1` once (it also applies the PolybotNews /
PolybotHealth time limits); it prints `removed retired task PolybotHermes`.
