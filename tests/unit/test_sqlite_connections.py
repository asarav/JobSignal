"""The connection pool closes deterministically (spec §14.1 lifecycle)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from app.infrastructure.persistence.sqlite.connections import (
    SqliteSession,
    close_all_pools,
)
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
async def test_a_cancelled_lease_returns_its_slot_and_closes_its_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling a lease mid-setup must not strand a slot or a connection.

    A stranded slot shrinks the pool for the rest of the process, and a
    half-opened connection is not tracked by the pool, so nothing would close
    its aiosqlite worker thread — a non-daemon thread that keeps the worker
    alive after ``main()`` returned (the CI shutdown hang).
    """
    db = tmp_path / "pool.sqlite"
    await migrate(db)
    before = {thread.ident for thread in threading.enumerate()}

    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    pool = factory.connections
    opening = asyncio.Event()

    async def stall(conn: object) -> None:
        opening.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(
        "app.infrastructure.persistence.sqlite.connections.apply_pragmas", stall
    )
    lease = asyncio.create_task(pool.acquire())
    await asyncio.wait_for(opening.wait(), 5)
    lease.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lease
    monkeypatch.undo()

    # The half-opened connection was closed instead of being left behind, so
    # its worker thread is gone and the pool never gained it.
    assert pool._all == []
    assert await _wait_for_workers_to_stop(before) == []

    async def lease_everything() -> list[object]:
        # One reserved slot plus the normal capacity make up the pool.
        return [await pool.acquire(reserved=True)] + [
            await pool.acquire() for _ in range(pool._pool_size - 1)
        ]

    # Every slot is still available, so no lease was lost.
    leased = await asyncio.wait_for(lease_everything(), 10)
    for conn in leased:
        await pool.release(conn)  # type: ignore[arg-type]
    await pool.aclose()
    assert await _wait_for_workers_to_stop(before) == []


@pytest.mark.asyncio
async def test_a_write_abandoned_mid_flight_is_cleaned_before_reuse(
    tmp_path: Path,
) -> None:
    """A cancelled writer can leave ``BEGIN IMMEDIATE`` queued on its thread.

    Until that call runs, ``in_transaction`` reports the state before it, so
    the next writer's ``BEGIN`` fails with "cannot start a transaction within a
    transaction".  That error used to escape the worker's shutdown cleanup,
    which skipped closing the pool and left the process alive forever.
    """
    db = tmp_path / "pool.sqlite"
    await migrate(db)
    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    pool = factory.connections

    occupied = threading.Event()
    unblock = threading.Event()

    def hold() -> None:
        occupied.set()
        unblock.wait(5)

    uow = await factory().__aenter__()
    session = uow._conn
    raw = session.raw
    # Occupy the connection's thread, so the writer's BEGIN is still queued
    # when its task is cancelled.
    raw._tx.put_nowait((None, hold))
    await asyncio.to_thread(occupied.wait, 5)

    async def write() -> None:
        await uow.settings.put("probe", {"ok": True})

    writer = asyncio.create_task(write())
    await asyncio.sleep(0.05)
    writer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writer
    unblock.set()

    await uow.__aexit__()

    # The queued BEGIN ran and was rolled back: the lease is clean again.
    assert raw.in_transaction is False
    async with factory() as next_uow:
        await next_uow.settings.put("probe", {"ok": True})
        await next_uow.commit()
        assert await next_uow.settings.get("probe") == {"ok": True}
    await pool.aclose()


@pytest.mark.asyncio
async def test_a_cancelled_unit_of_work_still_returns_its_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel during unit-of-work exit must return the writer lease.

    The worker cancels its maintenance task on shutdown; if that cancel lands
    inside ``__aexit__`` and the lease is dropped, the following write waits on
    the writer lock forever and the process never exits.
    """
    db = tmp_path / "pool.sqlite"
    await migrate(db)
    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    pool = factory.connections

    uow = await factory().__aenter__()
    await uow.settings.put("probe", {"ok": True})  # takes the writer lock

    async def cancelled_rollback(self: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "app.infrastructure.persistence.sqlite.connections.SqliteSession.rollback",
        cancelled_rollback,
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await uow.__aexit__(
                asyncio.CancelledError(), asyncio.CancelledError(), None
            )
    finally:
        monkeypatch.undo()

    async def write_again() -> object:
        async with factory() as next_uow:
            await next_uow.settings.put("probe", {"ok": False})
            await next_uow.commit()
            return await next_uow.settings.get("probe")

    assert await asyncio.wait_for(write_again(), 10) == {"ok": False}
    await pool.aclose()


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


class _CaptureLogger:
    """Records structured log calls instead of writing them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def warning(self, event: str, **fields: object) -> None:
        self.calls.append((event, dict(fields)))


@pytest.mark.asyncio
async def test_a_slow_statement_is_logged_with_its_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "slow.sqlite"
    await migrate(db)
    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)
    logger = _CaptureLogger()
    factory.connections.set_logger(logger)
    # Two reads of the clock around one statement: 300 ms, over the 200 ms
    # threshold, without making the test sleep.
    clock = iter([10.0, 10.3])
    monkeypatch.setattr(
        "app.infrastructure.persistence.sqlite.connections.time.perf_counter",
        lambda: next(clock),
    )
    conn = await factory.connections.acquire()
    session = SqliteSession(conn, factory.connections)
    try:
        await session.execute("SELECT 1")
    finally:
        await factory.connections.release(conn)
        await factory.aclose()

    assert factory.connections.stats["slow_queries"] == 1
    assert [event for event, _ in logger.calls] == ["sql.slow"]
    _, fields = logger.calls[0]
    assert fields["duration_ms"] == 300.0
    assert fields["statement"] == "SELECT 1"
