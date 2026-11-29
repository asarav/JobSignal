"""The connection pool closes deterministically (spec §14.1 lifecycle)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from app.infrastructure.persistence.sqlite.connections import close_all_pools
from app.infrastructure.persistence.sqlite.migrator import migrate
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory
from tests.support.fakes import FakeClock


def _new_threads(before: set[int | None]) -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.ident not in before and thread.is_alive()
    ]


async def _wait_for_workers_to_stop(before: set[int | None]) -> list[threading.Thread]:
    """Give aiosqlite a moment to end its worker threads, then report them."""
    deadline = time.monotonic() + 2.0
    leftover = _new_threads(before)
    while leftover and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        leftover = _new_threads(before)
    return leftover


@pytest.mark.asyncio
async def test_aclose_closes_every_pooled_connection_and_its_worker(
    tmp_path: Path,
) -> None:
    db = tmp_path / "pool.sqlite"
    await migrate(db)
    before = {thread.ident for thread in threading.enumerate()}

    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    async with factory() as uow:
        await uow.settings.put("probe", {"ok": True})
        await uow.commit()
    async with factory() as uow:
        assert await uow.settings.get("probe") == {"ok": True}

    pooled = list(factory.connections._all)
    assert pooled, "the pool should have opened a connection"

    await factory.aclose()

    # Every leased connection is closed: aiosqlite reports no active
    # connection, and close() becomes a no-op.
    for conn in pooled:
        with pytest.raises(ValueError, match="no active connection"):
            _ = conn.in_transaction
        await conn.close()

    # Its worker thread ended too, so no thread outlives the loop that owns it.
    assert await _wait_for_workers_to_stop(before) == []
    # And the process-wide registry has nothing left to close.
    assert await close_all_pools() == 0


@pytest.mark.asyncio
async def test_a_pool_reopens_after_a_shutdown_close(tmp_path: Path) -> None:
    db = tmp_path / "pool.sqlite"
    await migrate(db)
    before = {thread.ident for thread in threading.enumerate()}

    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    async with factory() as uow:
        await uow.settings.put("round", {"n": 1})
        await uow.commit()
    await factory.aclose()

    # A module-scoped factory in tests can be used again; it opens fresh
    # connections, and the next shutdown closes those too.
    async with factory() as uow:
        assert await uow.settings.get("round") == {"n": 1}
    assert await close_all_pools() == 1
    assert await close_all_pools() == 0
    assert await _wait_for_workers_to_stop(before) == []
