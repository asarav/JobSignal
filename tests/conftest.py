"""Shared test setup.

The worker closes its connection pool during shutdown.  Tests create a pool per
case (and an event loop per case), so they close it the same way, while the loop
is still running: otherwise aiosqlite's worker threads outlive the loop and
report into it, which is the "Event loop is closed" noise the suite used to
print at teardown.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from app.infrastructure.persistence.sqlite.connections import close_all_pools


@pytest.fixture(autouse=True)
async def _close_sqlite_pools() -> AsyncIterator[None]:
    """Deterministic pool shutdown after every test."""
    yield
    await close_all_pools()
