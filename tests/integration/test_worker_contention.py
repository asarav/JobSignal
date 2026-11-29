"""Production-scale contention and registry latency (spec §14.1, §17.5).

The real install had 58,870 seed boards, every status poll rebuilt all of them,
a pass re-read the whole registry per scheduled board, and eight concurrent
crawls wrote through their own connections.  The result was 100 %
``database is locked`` crawl failures.

This file builds the same shape of database and asserts the two gates from the
plan: registry calls stay indexed (no whole-table reads, millisecond budgets)
and concurrent writers never see a lock error.
"""

from __future__ import annotations

import asyncio
import statistics
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from app.application.auto_discover import AutoDiscoverUseCase
from app.application.commands.sources import SourcesUseCase
from app.application.sources import SourceRegistry
from app.infrastructure.persistence.sqlite.migrator import migrate
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory
from tests.support.containers import build_test_container

TOTAL_SOURCES = 58_870
ACTIVE_SOURCES = 2_000
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

#: A warm ``SELECT * FROM sources`` on the real 59k install took 294 ms; these
#: budgets are what an index-backed status/list call must cost instead.  The
#: steady-state median is the gate, not a tail percentile: a shared CI runner
#: adds tens of milliseconds to a single sample now and then, while a whole
#: table load moves every sample.
STATUS_MS = 20.0
LIST_MS = 30.0
IS_DUE_MS = 1.0

_SOURCE_INSERT = """
INSERT INTO sources(id, url, kind, company_id, connector_id, ats_tenant_key,
  enabled, extraction_order, limits_json, schedule_json, catalog, discovered,
  created_at, updated_at)
VALUES (?, ?, 'ats', NULL, 'ats.greenhouse', ?, 1, '[]', '{}', '{}', ?, 1,
  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
"""


async def _seed(path: Path, total: int, active: int) -> None:
    """Write a production-sized registry in bulk (a test helper, not the app)."""
    await migrate(path)
    rows: Iterator[tuple[Any, ...]] = (
        (
            f"src_{index:06d}",
            f"https://boards.example.com/{index}",
            f"tenant_{index}",
            0 if index >= total - active else 1,
        )
        for index in range(total)
    )
    async with aiosqlite.connect(path) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.executemany(_SOURCE_INSERT, rows)
        await conn.commit()


@pytest.fixture(scope="module")
def scale_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("scale") / "catalogue.sqlite"
    asyncio.run(_seed(path, TOTAL_SOURCES, ACTIVE_SOURCES))
    return path


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, int(round(0.95 * (len(ordered) - 1))))
    return ordered[index] * 1000.0


def median_ms(values: list[float]) -> float:
    return statistics.median(values) * 1000.0


class _Wire:
    """The discovery use cases wired against a real 59k-row database."""

    def __init__(self, factory: SqliteUnitOfWorkFactory) -> None:
        self.factory = factory
        self.container = build_test_container(
            sqlite_db=factory.db_path, uow_factory=factory
        )
        self.registry = SourceRegistry(self.container.uow_factory, [])
        self.discovery = AutoDiscoverUseCase(
            self.container, self.registry, self.container.http
        )
        self.sources = SourcesUseCase(self.container, self.registry)

    async def close(self) -> None:
        await self.factory.aclose()


@pytest.mark.asyncio
async def test_status_list_and_is_due_stay_indexed_at_59k(scale_db: Path) -> None:
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)
    try:
        # Warm the pool the way the worker does before its first poll.
        await wire.discovery.status()

        status_ms: list[float] = []
        for _ in range(15):
            started = time.perf_counter()
            await wire.discovery.status()
            status_ms.append(time.perf_counter() - started)
        status_median = median_ms(status_ms)
        assert status_median <= STATUS_MS, f"status median {status_median:.1f} ms"

        # The first page also pays for touching a cold file; the gate is about
        # the steady-state cost of a page, so warm it like ``status`` above.
        await wire.sources.list()
        list_ms: list[float] = []
        for _ in range(30):
            started = time.perf_counter()
            result = await wire.sources.list()
            list_ms.append(time.perf_counter() - started)
        assert result.total == TOTAL_SOURCES
        assert len(result.sources) <= 500
        list_median = median_ms(list_ms)
        assert list_median <= LIST_MS, f"list median {list_median:.1f} ms"

        async with factory() as uow:
            due = await uow.sources.due_page(50)
        assert due
        per_source: list[float] = []
        for source, _last in due:
            started = time.perf_counter()
            assert await wire.discovery.is_due(source) is True
            per_source.append(time.perf_counter() - started)
        is_due_median = median_ms(per_source)
        assert is_due_median <= IS_DUE_MS, f"is_due median {is_due_median:.3f} ms"

        status = await wire.discovery.status()
        assert status["sources"] == TOTAL_SOURCES
        assert status["catalogue_total"] == TOTAL_SOURCES - ACTIVE_SOURCES
        assert status["active_total"] == ACTIVE_SOURCES
        # Only the bounded working set is a crawl queue, so the phase settles
        # instead of reporting "first_run" forever (ADR 0006).
        assert status["initial_total"] == ACTIVE_SOURCES
        assert status["phase"] != "first_run"
    finally:
        await wire.close()


@pytest.mark.asyncio
async def test_concurrent_writers_and_pollers_never_lock(scale_db: Path) -> None:
    """Eight crawl-shaped writers + a status poller: zero lock errors."""
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)
    errors: list[str] = []
    status_ms: list[float] = []
    stop = asyncio.Event()

    async def writer(index: int) -> None:
        source_id = f"src_{index:06d}"
        try:
            for turn in range(12):
                async with factory() as uow:
                    run_id = f"run_{index}_{turn}"
                    await uow.crawl_runs.create(run_id, source_id, started_at=NOW)
                    await uow.crawl_runs.finish(
                        run_id,
                        status="completed",
                        finished_at=NOW,
                        stats={"new": 3, "updated": 1},
                    )
                    # Promotion is the other write a crawl performs.
                    streaks = await uow.crawl_runs.list(source_id=source_id, limit=1)
                    assert streaks
                    await uow.commit()
                await asyncio.sleep(0.05)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(f"writer {index}: {exc}")

    async def poller() -> None:
        while not stop.is_set():
            started = time.perf_counter()
            await wire.discovery.status()
            status_ms.append(time.perf_counter() - started)
            await asyncio.sleep(0.02)

    poll = asyncio.create_task(poller())
    try:
        await asyncio.gather(*(writer(index) for index in range(8)))
    finally:
        stop.set()
        await poll
        await wire.close()

    assert errors == []
    # Phase 4's gate: even while eight writers hold the pool, a status poll
    # stays well inside the interactive budget.
    assert len(status_ms) >= 10
    assert p95(status_ms) <= 100.0, f"status under load p95 {p95(status_ms):.1f} ms"
