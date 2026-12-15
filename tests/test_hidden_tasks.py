"""The scheduled tasks run windowless: pythonw.exe + scripts/windows/run_hidden.py, and
every helper program a bot starts is created with CREATE_NO_WINDOW (lib/winproc)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "windows"))

import healthcheck as hc  # noqa: E402
import run_dashboards as rd  # noqa: E402
import run_hidden as rh  # noqa: E402
from lib import winproc  # noqa: E402


def test_run_hidden_selftest():
    assert rh._selftest() == 0


def test_run_hidden_puts_output_and_crashes_in_the_task_log(tmp_path):
    (tmp_path / "scripts").mkdir()
    s = tmp_path / "scripts" / "bot.py"
    s.write_text("import sys\nprint('cycle', sys.argv[1:])\nraise ValueError('bad')\n",
                 encoding="utf-8")
    before = (sys.stdout, sys.stderr, list(sys.argv))
    assert rh.run("PolybotSleeves", "scripts/bot.py", ["run"], root=tmp_path) == 1
    assert (sys.stdout, sys.stderr, list(sys.argv)) == before
    text = (tmp_path / "logs" / "task_PolybotSleeves.log").read_text(encoding="utf-8")
    assert "cycle ['run']" in text and "ValueError: bad" in text and "exit PolybotSleeves: code 1" in text


def test_console_python_maps_pythonw_to_python(tmp_path):
    (tmp_path / "pythonw.exe").write_text("")
    (tmp_path / "python.exe").write_text("")
    assert winproc.console_python(str(tmp_path / "pythonw.exe")) == str(tmp_path / "python.exe")
    assert winproc.console_python(str(tmp_path / "python.exe")) == str(tmp_path / "python.exe")
    lone = tmp_path / "lone"
    lone.mkdir()
    (lone / "pythonw.exe").write_text("")
    assert winproc.console_python(str(lone / "pythonw.exe")) == str(lone / "pythonw.exe")
    assert winproc.NO_WINDOW == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_the_watchdog_starts_powershell_and_selftests_without_a_window(monkeypatch):
    calls = []

    class R:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return R()
    monkeypatch.setattr(hc.subprocess, "run", fake_run)
    monkeypatch.setattr(hc, "IS_WIN", True)
    monkeypatch.setattr(hc, "NO_WINDOW", 0x08000000)
    hc._ps("Get-ScheduledTask")
    monkeypatch.setattr(hc, "record", lambda *a, **k: None)
    hc.check_selftests()
    assert calls and all(kw.get("creationflags") == 0x08000000 for _, kw in calls), calls


def test_the_dashboard_sweep_starts_its_helpers_without_a_window(monkeypatch):
    seen = []

    class R:
        stdout = "  TCP    127.0.0.1:5153    0.0.0.0:0    LISTENING    4242\n"

    def run(args, **kw):
        seen.append(kw.get("creationflags"))
        r = R()
        if args[0] == "powershell":
            r.stdout = "python main.py kalshi-dashboard --port=5153"
        return r
    monkeypatch.setattr(rd, "NO_WINDOW", 0x08000000)
    monkeypatch.setattr(rd.time, "sleep", lambda s: None)
    assert rd._sweep_stale(run=run, windows=True) == 1
    assert seen and all(f == 0x08000000 for f in seen), seen


def test_the_installer_registers_windowless_tasks():
    ps = (ROOT / "scripts" / "windows" / "install_autostart.ps1").read_text(encoding="utf-8")
    assert "pythonw.exe" in ps and "scripts\\windows\\run_hidden.py $($t.Name) $($t.Args)" in ps
    assert "[switch]$ShowWindows" in ps


FLAG = 0x08000000


def test_each_dashboard_child_is_python_exe_with_no_window(monkeypatch, tmp_path):
    seen = {}

    def popen(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return object()
    monkeypatch.setattr(rd, "NO_WINDOW", FLAG)
    monkeypatch.setattr(rd, "console_python", lambda: "C:/Py/python.exe")
    monkeypatch.setattr(rd, "ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    rd._spawn_dashboard("crypto", "kalshi-dashboard", 5153, {"A": "1"}, None, popen=popen)
    assert seen["cmd"][0] == "C:/Py/python.exe" and seen["creationflags"] == FLAG
    assert seen["stdout"].name.endswith("dash_crypto.log")
    seen["stdout"].close()


def test_a_first_run_dependency_install_is_hidden_and_logged(monkeypatch, tmp_path):
    import builtins
    seen = {}
    real_import = builtins.__import__

    def no_flask(name, *a, **k):
        if name == "flask":
            raise ImportError("no flask")
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_flask)
    monkeypatch.setattr(rd.subprocess, "check_call",
                        lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    monkeypatch.setattr(rd, "NO_WINDOW", FLAG)
    log = open(tmp_path / "task.log", "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", log)
    rd.ensure_deps()
    log.close()
    assert seen["creationflags"] == FLAG and seen["stdout"] is log      # pip's errors kept
    assert "pip" in seen["cmd"]


def test_the_doctor_helper_runs_hidden(monkeypatch):
    seen = {}

    class R:
        stdout, stderr = "ok", ""
    monkeypatch.setattr(rd.subprocess, "run", lambda cmd, **kw: seen.update(kw) or R())
    monkeypatch.setattr(rd, "NO_WINDOW", FLAG)
    assert rd._run(["where", "py"]) == "ok" and seen["creationflags"] == FLAG


def test_the_watchdog_runs_selftests_with_python_exe(monkeypatch):
    seen = []

    class R:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(hc.subprocess, "run", lambda cmd, **kw: seen.append(cmd[0]) or R())
    monkeypatch.setattr(hc, "console_python", lambda: "C:/Py/python.exe")
    monkeypatch.setattr(hc, "record", lambda *a, **k: None)
    hc.check_selftests()
    assert seen and set(seen) == {"C:/Py/python.exe"}


def test_the_installer_executes_pythonw_not_py():
    ps = (ROOT / "scripts" / "windows" / "install_autostart.ps1").read_text(encoding="utf-8")
    assert "-Execute $pyw `" in ps
    assert 'Join-Path (Split-Path -Parent $exe.Trim()) "pythonw.exe"' in ps
    assert '$ErrorActionPreference = "Continue"' in ps        # the probe cannot abort it


def test_a_log_that_cannot_be_opened_goes_to_the_temp_folder(tmp_path, monkeypatch):
    import tempfile
    blocker = tmp_path / "logs"
    blocker.write_text("a file where the logs folder should be")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    log = rh.open_log(blocker / "task_X.log")
    print("still written", file=log)
    log.close()
    assert "still written" in (tmp_path / "polybot_task_X.log").read_text(encoding="utf-8")


def test_the_failure_hint_names_the_task_log():
    assert "logs\\task_PolybotSleeves.log" in hc._by_hand("PolybotSleeves")


def test_the_installer_registers_the_alert_watcher_like_the_other_long_running_bots():
    ps = (ROOT / "scripts" / "windows" / "install_autostart.ps1").read_text(encoding="utf-8")
    assert '@{ Name = "PolybotAlerts";     Args = "scripts\\updown_alerts.py run" }' in ps
    block = ps[ps.index("$tasks = @("):ps.index("\n$retired = @(")]
    line = next(ln for ln in block.splitlines() if '"PolybotAlerts"' in ln)
    assert "Every" not in line and "LimitMin" not in line     # no time limit: it runs for ever
    assert "PolybotSleeves,PolybotAlerts,PolybotNews" in ps    # and the status hint names it
    assert "py scripts\\updown_alerts.py signal" in ps and "setup-phone" in ps
    assert (ROOT / "scripts" / "updown_alerts.py").exists()


def test_the_doctor_lists_every_task_the_watchdog_knows():
    """run_dashboards --doctor shows the scheduled tasks by name; a task missing from its
    list simply never appears there, whatever state it is in."""
    src = (ROOT / "scripts" / "run_dashboards.py").read_text(encoding="utf-8")
    block = src[src.index('"Get-ScheduledTask '):src.index("-ErrorAction SilentlyContinue")]
    for task in hc.TASKS:
        assert task in block, f"{task} is not in the --doctor task list"


def test_the_installer_is_plain_ascii():
    """Windows PowerShell 5.1 reads a script without a byte-order mark in the PC's own
    code page: one typographic dash in it is three stray characters there."""
    raw = (ROOT / "scripts" / "windows" / "install_autostart.ps1").read_bytes()
    assert all(b < 128 for b in raw), [i for i, b in enumerate(raw) if b >= 128][:5]


def test_the_failure_hint_names_the_alert_task_log():
    assert "logs\\task_PolybotAlerts.log" in hc._by_hand("PolybotAlerts")
