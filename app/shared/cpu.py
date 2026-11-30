"""Fixed executors for work that must not block the event loop.

This is a dependency-free shared kernel: application, infrastructure and
plugins may all use it without breaching the import-linter contracts.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

#: Crawl normalization, extraction and fingerprinting.  Keeping the pool at a
#: fixed small size avoids the default executor's grow-on-demand thread starts
#: (which themselves can stall the loop for hundreds of milliseconds).
CRAWL_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(2, min(4, (os.cpu_count() or 2))),
    thread_name_prefix="crawl-cpu",
)

#: Ranking/window decoding and health measurement.  Separate from the crawl
#: pool so a busy crawler cannot make the shell wait for CPU work.
UI_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="ui-cpu",
)

#: Small reserved pool for the shell's source page and health measurement.
#: Heavy ranked-window work cannot occupy this thread.
ESSENTIAL_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="essential-cpu",
)

#: NDJSON encoding is on every response path; one dedicated thread keeps a
#: large sources/ranked payload from delaying a small health response.
TRANSPORT_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="ipc-transport",
)


async def run_cpu[T](
    executor: ThreadPoolExecutor, func: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    """Run one CPU function on the selected fixed pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(executor, partial(func, *args, **kwargs))


__all__ = [
    "CRAWL_EXECUTOR",
    "ESSENTIAL_EXECUTOR",
    "TRANSPORT_EXECUTOR",
    "UI_EXECUTOR",
    "run_cpu",
]
