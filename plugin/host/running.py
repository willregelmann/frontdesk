"""Which Claude Code processes are running. Each has the plugin's tools beside it, whatever kind of session it runs, and
a listener while a message can start a turn in it. Neither outlives it, however it ends, and each holds a lock on a file
named after it for as long as it runs. So does the one that attends to chats, so that only one does.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import IO

TOOLS, LISTENER = "tools", "listener"
ATTENDANT = 0, "attendant"    # what brings back the sessions of chats, beside no session


class Running:
    def __init__(self, data: Path) -> None:
        self._files = data / "running"
        self._files.mkdir(parents=True, exist_ok=True)

    def beside(self, process: int, what: str) -> IO | None:
        """Hold that ``what`` is running beside a process, until the file returned is closed or this process ends. None
        when it can't be held just now: another may hold it, or be looking whether anyone does."""
        path = self._files / f"{process}.{what}"
        file = path.open("a")
        if _lock(file, fcntl.LOCK_EX) and _is_at(file, path):
            return file
        file.close()
        return None

    def has(self, process: int, what: str) -> bool:
        try:
            with (self._files / f"{process}.{what}").open() as file:
                return not _lock(file, fcntl.LOCK_SH)
        except FileNotFoundError:
            return False

    def forget_ended(self) -> None:
        for path in self._files.iterdir():
            with path.open("a") as file:
                if _lock(file, fcntl.LOCK_EX):
                    path.unlink(missing_ok=True)


def _lock(file: IO, how: int) -> bool:
    try:
        fcntl.flock(file, how | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _is_at(file: IO, path: Path) -> bool:
    """Whether this is still the file at ``path``, and not one that was removed as it was opened."""
    try:
        return os.path.samestat(os.fstat(file.fileno()), path.stat())
    except FileNotFoundError:
        return False
