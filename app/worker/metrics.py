"""Process-local diagnostics for the worker (spec §17.5).

The status line and ``system.health`` need to answer "is the worker keeping
up?" without a profiler: event-loop lag is the honest signal, because every
stall this app has shown the user (a 60 s ``task.timeout`` on a status poll) is
the loop failing to return to the IPC reader in time.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
from typing import Any


class LoopLagMonitor:
    """Measures how late a periodic sleep wakes up: the loop's worst stall."""

    def __init__(self, sample_s: float = 0.5) -> None:
        self._sample_s = sample_s
        self.latest_ms = 0.0
        self.max_ms = 0.0
        self._task: asyncio.Task[None] | None = None
        self._stop = threading.Event()
        self._heartbeat = time.monotonic()
        self._watchdog: threading.Thread | None = None

    def start(self, logger: Any = None, warn_ms: float = 250.0) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._heartbeat = time.monotonic()
        self._watchdog = threading.Thread(
            target=self._watch,
            args=(logger, max(500.0, warn_ms * 2)),
            name="lodestar-loop-watchdog",
            daemon=True,
        )
        self._watchdog.start()
        self._task = asyncio.create_task(self._run(logger, warn_ms))

    async def _run(self, logger: Any, warn_ms: float) -> None:
        loop = asyncio.get_running_loop()
        while True:
            before = loop.time()
            await asyncio.sleep(self._sample_s)
            self._heartbeat = time.monotonic()
            lag_ms = (loop.time() - before - self._sample_s) * 1000.0
            self.latest_ms = max(0.0, lag_ms)
            self.max_ms = max(self.max_ms, self.latest_ms)
            if logger is not None and self.latest_ms >= warn_ms:
                logger.warning("worker.loop_lag", lag_ms=round(self.latest_ms))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        self._stop.set()
        if self._watchdog is not None:
            self._watchdog.join(timeout=1.0)
            self._watchdog = None

    def _watch(self, logger: Any = None, warn_ms: float = 500.0) -> None:
        """Capture the main-thread stack when the event loop stops moving.

        The async sampler cannot report a stack while the loop is blocked,
        which is exactly when that stack is useful.  This daemon thread only
        reads the heartbeat and formats the main thread's frames; it never
        touches application state.
        """
        while not self._stop.wait(0.5):
            blocked_ms = (time.monotonic() - self._heartbeat) * 1000.0
            if blocked_ms < warn_ms:
                continue
            frame = sys._current_frames().get(threading.main_thread().ident or -1)
            stack = "".join(traceback.format_stack(frame, limit=16)) if frame else ""
            if logger is not None:
                logger.warning(
                    "worker.loop_blocked",
                    blocked_ms=round(blocked_ms),
                    stack=stack[-4000:],
                )
            # One report per stall; wait for the loop heartbeat to move again.
            while not self._stop.wait(0.25):
                if (time.monotonic() - self._heartbeat) * 1000.0 < warn_ms:
                    break

    def snapshot(self) -> dict[str, float]:
        return {
            "loop_lag_ms": round(self.latest_ms, 1),
            "loop_lag_max_ms": round(self.max_ms, 1),
        }


def rss_bytes() -> int | None:
    """Resident set size of this process, when the platform can report it."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _Counters()
            counters.cb = ctypes.sizeof(counters)
            process = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(  # type: ignore[attr-defined]
                process, ctypes.byref(counters), counters.cb
            )
            return int(counters.WorkingSetSize) if ok else None
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports kilobytes, macOS bytes.
        return int(usage) if sys.platform == "darwin" else int(usage) * 1024
    except Exception:  # noqa: BLE001 - diagnostics must never break a health call
        return None


__all__ = ["LoopLagMonitor", "rss_bytes"]
