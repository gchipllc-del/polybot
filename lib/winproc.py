"""winproc - start helper programs without flashing a window on Windows.

The scheduled tasks run windowless (pythonw.exe, see scripts/windows/run_hidden.py). A
console program started from a windowless process - PowerShell, netstat, taskkill,
python.exe - gets a NEW console window of its own unless it is created with
CREATE_NO_WINDOW. Every helper the bots start passes NO_WINDOW; off Windows it is 0,
which changes nothing.

console_python() is the python to start a child script with: pythonw.exe has no console
streams to inherit, so a child that prints must be python.exe (started with NO_WINDOW).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def console_python(exe: str | None = None) -> str:
    """python.exe beside a pythonw.exe; any other interpreter unchanged."""
    exe = exe or sys.executable
    p = Path(exe)
    if p.name.lower() == "pythonw.exe":
        c = p.with_name("python.exe")
        if c.exists():
            return str(c)
    return exe
