"""One worker per data directory (spec §3.2 rule 4).

Two supervisors pointed at the same SQLite file turn every scheduled write
into a race, which is exactly what "database is locked" looks like from the
outside.  An OS advisory lock on a file in the data directory makes the second
worker refuse to start instead of contending for the database.

The lock is released by the operating system when the process exits, so a
crash never leaves a stale lock behind (unlike a PID file).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

LOCK_NAME = "worker.lock"


class InstanceLock:
    """An exclusive, non-blocking advisory lock on ``<data_dir>/worker.lock``."""

    def __init__(self, data_dir: Path) -> None:
        self._path = Path(data_dir) / LOCK_NAME
        self._handle: object | None = None

    def acquire(self) -> bool:
        """Take the lock; ``False`` means another worker owns this directory."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self._path, "a+b")  # noqa: SIM115 - held for the process lifetime
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)  # type: ignore[attr-defined]
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        except OSError:
            pass
        finally:
            try:
                handle.close()  # type: ignore[attr-defined]
            except OSError:
                pass
            self._handle = None
            try:
                os.unlink(self._path)
            except OSError:
                pass


__all__ = ["InstanceLock", "LOCK_NAME"]
