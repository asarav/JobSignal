"""One writer plus a bounded pool of readers over the worker's WAL database.

Spec §14.1: "Single writer connection (serialized via an async queue) + a small
pool of read connections (default 4)."  The previous shape opened a fresh
connection per unit of work — three to five per posting during a crawl — so
hundreds of short writers raced for the write lock and the losers reported
``database is locked`` after waiting out ``busy_timeout``.

This module keeps the same unit-of-work API but leases connections from a
small pool.  A session that is about to write serializes on one asyncio lock
(a fair queue) and opens its transaction with ``BEGIN IMMEDIATE``, so a write
never fails on a read-to-write upgrade and never waits on the busy handler.

``begin_write`` is idempotent for the session that already holds the lock.
Nested write sessions from the same task are a programming error, not a
timeout: they would deadlock, so they raise instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import aiosqlite

from app.infrastructure.persistence.sqlite.migrator import apply_pragmas

#: Sessions that can be leased at once: the writer plus the reader pool.
DEFAULT_READERS = 4

#: A statement slower than this explains a slow UI read, so it is logged with
#: its duration (spec 17.5). ``ipc.slow`` covers the request as a whole; this
#: names the query that made it slow.
SLOW_QUERY_MS = 200.0

#: Statements that need the write lock.  Anything that is not an unambiguous
#: read is treated as a write: taking the lock needlessly only serializes,
#: while missing it produces exactly the ``database is locked`` this module
#: exists to remove.
_READ_PREFIXES = ("select", "pragma", "explain", "values")

#: Set while an essential UI read is being served.  It selects the reserved
#: reader lease, so a shell request cannot queue behind eight crawl units of
#: work that have taken every normal reader.
_RESERVED_READ: ContextVar[bool] = ContextVar("sqlite_reserved_read", default=False)


@contextmanager
def reserved_read() -> Iterator[None]:
    """Serve the enclosed unit(s) of work from the reserved reader lease."""
    token = _RESERVED_READ.set(True)
    try:
        yield
    finally:
        _RESERVED_READ.reset(token)

#: Pools alive in this process, so their connections can be closed before the
#: event loop that owns them goes away.  Strong on purpose: a pool that is
#: merely garbage-collected would take its aiosqlite worker threads with it
#: through ``Connection.__del__``, which schedules a callback into whatever
#: loop happens to be current — possibly a closed one.  The worker owns one
#: pool and closes it on shutdown; tests close theirs after each case.
_LIVE_POOLS: set[SqliteConnections] = set()


def statement_is_write(sql: object) -> bool:
    """Whether a statement must run inside the single writer's transaction."""
    if not isinstance(sql, str):
        return True
    head = sql.lstrip()[:16].lower()
    return not head.startswith(_READ_PREFIXES)


class SqliteConnections:
    """Leases pooled connections and serializes writers."""

    def __init__(
        self,
        db_path: Any,
        *,
        readers: int = DEFAULT_READERS,
        logger: Any = None,
        reserved_readers: int = 1,
    ) -> None:
        self._db_path = db_path
        self._pool_size = max(1, int(readers)) + 1
        self._reserved_capacity = max(1, min(int(reserved_readers), self._pool_size - 1))
        self._logger = logger
        self._slots: asyncio.Semaphore | None = None
        self._reserved_slots: asyncio.Semaphore | None = None
        self._write_lock: asyncio.Lock | None = None
        self._idle: list[aiosqlite.Connection] = []
        self._all: list[aiosqlite.Connection] = []
        self._reserved_leases: set[int] = set()
        self._write_owner: asyncio.Task[Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        _LIVE_POOLS.add(self)
        #: Rolling counters for diagnostics (``system.health``, slow-session logs).
        self.stats: dict[str, float] = {
            "writes": 0,
            "write_wait_ms_total": 0.0,
            "write_wait_ms_max": 0.0,
            "leases": 0,
            "reserved_leases": 0,
            "slow_queries": 0,
        }

    # ------------------------------------------------------------------ lifecycle

    def set_logger(self, logger: Any) -> None:
        self._logger = logger

    def record_slow_query(self, sql: Any, elapsed_ms: float) -> None:
        """Log a statement that ran long enough to explain a slow read."""
        if elapsed_ms < SLOW_QUERY_MS or self._logger is None:
            return
        self.stats["slow_queries"] += 1
        head = " ".join(str(sql).split())[:160]
        self._logger.warning(
            "sql.slow",
            duration_ms=round(elapsed_ms, 1),
            statement=head,
        )

    async def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            if self._slots is None:
                # One connection is kept out of the normal lease pool for the
                # essential UI path; it is still one of the four readers, not
                # an extra connection beyond the spec's pool.
                self._slots = asyncio.Semaphore(
                    self._pool_size - self._reserved_capacity
                )
                self._reserved_slots = asyncio.Semaphore(self._reserved_capacity)
                self._write_lock = asyncio.Lock()
            return
        # A new loop (tests create one per case) cannot reuse pooled
        # connections: they belong to the old one.  Close them here, while a
        # loop is running, instead of leaving their aiosqlite worker threads
        # alive to report back into a loop that has already closed.
        if self._loop is not None:
            await self._close_connections()
        self._slots = asyncio.Semaphore(self._pool_size - self._reserved_capacity)
        self._reserved_slots = asyncio.Semaphore(self._reserved_capacity)
        self._write_lock = asyncio.Lock()
        self._write_owner = None
        self._reserved_leases.clear()
        self._loop = loop
        self._closed = False

    async def acquire(self, *, reserved: bool | None = None) -> aiosqlite.Connection:
        await self._ensure_loop()
        # Reusing a pool after a shutdown close is legitimate (a module-scoped
        # factory in tests); it reopens connections, so it must be visible to
        # the next shutdown again.
        self._closed = False
        _LIVE_POOLS.add(self)
        use_reserved = _RESERVED_READ.get() if reserved is None else reserved
        slot = self._reserved_slots if use_reserved else self._slots
        assert slot is not None
        await slot.acquire()
        reused: aiosqlite.Connection | None = None
        opened: aiosqlite.Connection | None = None
        try:
            while self._idle:
                reused = self._idle.pop()
                if reused.in_transaction:
                    await reused.rollback()
                if use_reserved:
                    self._reserved_leases.add(id(reused))
                    self.stats["reserved_leases"] += 1
                self.stats["leases"] += 1
                return reused
            opened = await aiosqlite.connect(self._db_path)
            opened.row_factory = aiosqlite.Row
            await apply_pragmas(opened)
        except BaseException:
            # A lease cancelled while it is still being set up must hand its
            # slot back: a few of those starve the pool for the rest of the
            # process.  And a half-opened connection is not in ``_all``, so
            # nothing would ever close it — its aiosqlite worker thread is not
            # a daemon, which keeps the worker alive after ``main()`` returns.
            slot.release()
            if reused is not None:
                self._idle.append(reused)
            if opened is not None:
                with contextlib.suppress(Exception):
                    await opened.close()
            raise
        assert opened is not None
        self._all.append(opened)
        if use_reserved:
            self._reserved_leases.add(id(opened))
            self.stats["reserved_leases"] += 1
        self.stats["leases"] += 1
        return opened

    async def _drain(self, conn: aiosqlite.Connection) -> None:
        """Wait for statements still queued on this connection's thread.

        ``aiosqlite`` puts a call in the thread's queue and then awaits its
        future, so a task cancelled at that await abandons a statement that is
        still going to run.  Until it runs, ``in_transaction`` reports the
        state *before* it: an abandoned ``BEGIN IMMEDIATE`` would make the next
        ``BEGIN`` fail with "cannot start a transaction within a transaction".
        A queued no-op is the barrier that makes the state readable again.
        """
        cur = await conn.execute("SELECT 1")
        await cur.fetchall()
        await cur.close()

    async def release(
        self, conn: aiosqlite.Connection, *, drain: bool = False
    ) -> None:
        """Return a connection; always drop the write lock this session held."""
        reserved = id(conn) in self._reserved_leases
        self._reserved_leases.discard(id(conn))
        try:
            if drain:
                await self._drain(conn)
            if conn.in_transaction:
                await conn.rollback()
        except Exception:  # noqa: BLE001 - a broken connection must not keep the slot
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass
        else:
            self._idle.append(conn)
        finally:
            # The lease is going back to the pool, so the write lock has to
            # follow: a sibling task that was cancelled mid-write is finished
            # and would otherwise strand it, blocking every later writer.
            owner = self._write_owner
            if (
                owner is not None
                and (owner is asyncio.current_task() or owner.done())
                and self._write_lock is not None
                and self._write_lock.locked()
            ):
                self._write_owner = None
                self._write_lock.release()
            slot = self._reserved_slots if reserved else self._slots
            assert slot is not None
            slot.release()

    async def _close_connections(self) -> None:
        """Close every pooled connection.  Callers still hold a live loop."""
        connections, self._idle, self._all = self._all, [], []
        self._reserved_leases.clear()
        for conn in connections:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001 - shutting down is best effort
                pass
        self._write_owner = None

    async def aclose(self) -> None:
        """Close the pool.  Idempotent; the worker calls this on shutdown."""
        self._closed = True
        _LIVE_POOLS.discard(self)
        await self._close_connections()

    # --------------------------------------------------------------------- writer

    async def begin_write(self, conn: aiosqlite.Connection) -> None:
        """Take the writer slot and start an ``IMMEDIATE`` transaction."""
        await self._ensure_loop()
        assert self._write_lock is not None
        task = asyncio.current_task()
        if self._write_lock.locked() and self._write_owner is task:
            if not conn.in_transaction:
                await conn.execute("BEGIN IMMEDIATE")
            return
        started = time.perf_counter()
        await self._write_lock.acquire()
        waited_ms = (time.perf_counter() - started) * 1000.0
        self._write_owner = task
        self.stats["writes"] += 1
        self.stats["write_wait_ms_total"] += waited_ms
        self.stats["write_wait_ms_max"] = max(
            self.stats["write_wait_ms_max"], waited_ms
        )
        if not conn.in_transaction:
            await conn.execute("BEGIN IMMEDIATE")

    @property
    def writer_wait_ms(self) -> float:
        return float(self.stats["write_wait_ms_max"])

    @property
    def busy_writers(self) -> int:
        return 1 if self._write_lock is not None and self._write_lock.locked() else 0


class SqliteSession:
    """The connection a unit of work sees: a pool lease plus write intent.

    Repositories call ``execute``/``executemany``/``commit`` on this object;
    the first statement that mutates anything takes the writer slot and opens
    an immediate transaction, so ordering is decided by one fair queue instead
    of by SQLite's busy handler.
    """

    def __init__(self, conn: aiosqlite.Connection, connections: SqliteConnections) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_connections", connections)
        object.__setattr__(self, "_statements", 0)
        #: Set while a write is in flight.  It stays set if the task is
        #: cancelled, because then a statement may still be queued on the
        #: connection's thread and the lease must be drained before reuse.
        object.__setattr__(self, "_write_in_flight", False)

    @property
    def statements(self) -> int:
        return int(object.__getattribute__(self, "_statements"))

    @property
    def write_in_flight(self) -> bool:
        """Whether a write was abandoned mid-flight (a cancelled session)."""
        return bool(object.__getattribute__(self, "_write_in_flight"))

    @property
    def raw(self) -> aiosqlite.Connection:
        """The leased connection (the pool releases it, not the session)."""
        return object.__getattribute__(self, "_conn")  # type: ignore[no-any-return]

    async def execute(self, sql: Any, parameters: Any = ()) -> Any:
        conn = object.__getattribute__(self, "_conn")
        write = statement_is_write(sql)
        if write:
            object.__setattr__(self, "_write_in_flight", True)
            await object.__getattribute__(self, "_connections").begin_write(conn)
        object.__setattr__(self, "_statements", self.statements + 1)
        started = time.perf_counter()
        result = (
            await conn.execute(sql)
            if parameters == ()
            else await conn.execute(sql, parameters)
        )
        self._record_duration(sql, started)
        if write:
            object.__setattr__(self, "_write_in_flight", False)
        return result

    async def executemany(self, sql: Any, parameters: Any) -> Any:
        conn = object.__getattribute__(self, "_conn")
        write = statement_is_write(sql)
        if write:
            object.__setattr__(self, "_write_in_flight", True)
            await object.__getattribute__(self, "_connections").begin_write(conn)
        rows = list(parameters)
        object.__setattr__(self, "_statements", self.statements + len(rows))
        started = time.perf_counter()
        result = await conn.executemany(sql, rows)
        self._record_duration(sql, started)
        if write:
            object.__setattr__(self, "_write_in_flight", False)
        return result

    async def executescript(self, sql: str) -> Any:
        conn = object.__getattribute__(self, "_conn")
        object.__setattr__(self, "_write_in_flight", True)
        await object.__getattribute__(self, "_connections").begin_write(conn)
        started = time.perf_counter()
        result = await conn.executescript(sql)
        self._record_duration(sql, started)
        object.__setattr__(self, "_write_in_flight", False)
        return result

    def _record_duration(self, sql: Any, started: float) -> None:
        connections = object.__getattribute__(self, "_connections")
        connections.record_slow_query(
            sql, (time.perf_counter() - started) * 1000.0
        )

    async def commit(self) -> None:
        """Commit the session's transaction; re-arm it for further writes."""
        conn = object.__getattribute__(self, "_conn")
        if conn.in_transaction:
            await conn.commit()

    async def rollback(self) -> None:
        conn = object.__getattribute__(self, "_conn")
        if conn.in_transaction:
            await conn.rollback()

    async def close(self) -> None:
        """Sessions never close pooled connections; release does that."""

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_conn"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(object.__getattribute__(self, "_conn"), name, value)


async def close_all_pools() -> int:
    """Close every pool alive in this process; return how many were open.

    The worker owns exactly one pool and closes it on shutdown.  Tests create a
    pool (and therefore a handful of aiosqlite worker threads) per case, so
    they close them at teardown rather than leaving the threads alive past the
    loop that can close them.
    """
    pools = [pool for pool in list(_LIVE_POOLS) if not pool._closed]
    for pool in pools:
        await pool.aclose()
    return len(pools)


__all__ = [
    "DEFAULT_READERS",
    "SqliteConnections",
    "SqliteSession",
    "close_all_pools",
    "reserved_read",
    "statement_is_write",
]
