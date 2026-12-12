"""run_hidden - run one polybot script with no window, its output in a log file.

The scheduled tasks start this with pythonw.exe (Python's windowless launcher):

    pythonw.exe scripts\\windows\\run_hidden.py <TaskName> scripts\\sleeve_paper.py run

pythonw opens no console window - but it also has nowhere to print, so whatever the
script prints, and any crash traceback, goes to logs\\task_<TaskName>.log instead
(UTF-8, appended; rolled to .log.1 whenever it passes 5 MB, while the bot runs too, so
a bot that runs for months keeps at most about 10 MB). If that file cannot be opened,
the log goes to %TEMP%\\polybot_task_<TaskName>.log rather than nowhere. The script
runs in THIS process (runpy), so stopping the scheduled task stops the bot itself, and
the exit code is the script's. Output from a thread still running after the script
returns is not logged (no scheduled script leaves one).

    py scripts\\windows\\run_hidden.py selftest
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
ROLL_BYTES = 5 * 1024 * 1024


def log_path(task: str, root: Path = ROOT) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in task) or "task"
    return root / "logs" / f"task_{safe}.log"


class RollingLog:
    """A line-buffered UTF-8 append log that rolls itself to <name>.1 past roll_bytes.
    The size is looked at every CHECK_EVERY writes; on Windows an open file cannot be
    renamed, so it is closed first, then renamed, then reopened. A roll that fails
    (another program has the file open) just appends and tries again later."""
    CHECK_EVERY = 200

    def __init__(self, path: Path, roll_bytes: int = ROLL_BYTES):
        self.path, self.roll_bytes, self._n = Path(path), roll_bytes, 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = None
        self._roll_if_big()
        if self._f is None:
            self._f = self._open()

    def _open(self):
        return open(self.path, "a", encoding="utf-8", errors="replace", buffering=1)

    def _roll_if_big(self) -> None:
        try:
            if self.path.stat().st_size <= self.roll_bytes:
                return
        except OSError:
            return                              # no log yet
        if self._f is not None:
            self._f.close()
            self._f = None
        try:
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        except OSError:
            pass                                # in use elsewhere: append, retry later
        self._f = self._open()

    def write(self, text: str) -> int:
        n = self._f.write(text)
        self._n += 1
        if self._n >= self.CHECK_EVERY:
            self._n = 0
            try:
                self._roll_if_big()
            except OSError:
                if self._f is None or self._f.closed:
                    self._f = self._open()
        return n

    def flush(self) -> None:
        self._f.flush()

    def fileno(self) -> int:
        return self._f.fileno()

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        if self._f is not None:
            self._f.close()

    @property
    def encoding(self) -> str:
        return "utf-8"

    @property
    def closed(self) -> bool:
        return self._f is None or self._f.closed


def open_log(path: Path, roll_bytes: int = ROLL_BYTES):
    """The task's log; if it cannot be opened, one in the temp folder, so a crash is
    never written nowhere."""
    try:
        return RollingLog(path, roll_bytes)
    except OSError:
        import tempfile
        return RollingLog(Path(tempfile.gettempdir()) / f"polybot_{path.name}", roll_bytes)


def run(task: str, script: str, args: list[str], root: Path = ROOT,
        roll_bytes: int = ROLL_BYTES) -> int:
    """Run `script` as __main__ with `args`, stdout/stderr into the task's log."""
    log = open_log(log_path(task, root), roll_bytes)
    old = sys.stdout, sys.stderr, sys.argv[:]
    sys.stdout = sys.stderr = log
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    target = Path(script)
    if not target.is_absolute():
        target = root / target
    print(f"=== {datetime.now(timezone.utc).isoformat()} start {task}: "
          f"{target.name} {' '.join(args)} (pid {os.getpid()})")
    code = 0
    try:
        sys.argv = [str(target), *args]
        sys.path.insert(0, str(target.parent))
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if not isinstance(e.code, (int, type(None))):
            print(e.code)
    except BaseException:  # noqa: BLE001 - the traceback is the only trace left
        traceback.print_exc()
        code = 1
    finally:
        print(f"=== {datetime.now(timezone.utc).isoformat()} exit {task}: code {code}")
        sys.stdout, sys.stderr, sys.argv = old
        try:
            log.close()
        except Exception:  # noqa: BLE001
            pass
    return code


def _selftest() -> int:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "scripts").mkdir()
        ok = root / "scripts" / "ok.py"
        ok.write_text("import sys\nprint('hello', sys.argv[1:])\nprint('─ utf8')\n"
                      "sys.exit(3)\n", encoding="utf-8")
        boom = root / "scripts" / "boom.py"
        boom.write_text("raise RuntimeError('kaput')\n", encoding="utf-8")
        before = sys.stdout
        assert run("T/1", "scripts/ok.py", ["a", "b"], root=root) == 3
        assert sys.stdout is before
        text = log_path("T/1", root).read_text(encoding="utf-8")
        assert "hello ['a', 'b']" in text and "─ utf8" in text and "code 3" in text
        assert run("T/1", str(boom), [], root=root) == 1
        text = log_path("T/1", root).read_text(encoding="utf-8")
        assert "RuntimeError: kaput" in text and "code 1" in text
        assert run("T/1", "scripts/ok.py", [], root=root, roll_bytes=10) == 3
        assert log_path("T/1", root).with_name("task_T_1.log.1").exists()
        # a long-running bot's log rolls while it runs, not only at its next start
        lp = root / "logs" / "live.log"
        log = RollingLog(lp, roll_bytes=1000)
        for i in range(RollingLog.CHECK_EVERY * 3):
            print(f"cycle {i:05d} " + "x" * 40, file=log)
        log.close()
        assert lp.stat().st_size < 1000 + RollingLog.CHECK_EVERY * 60
        assert lp.with_name("live.log.1").exists()
    print("selftest OK")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["selftest"]:
        return _selftest()
    if len(argv) < 2:
        print(__doc__)
        return 2
    return run(argv[0], argv[1], argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
