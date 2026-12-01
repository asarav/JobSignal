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
import math
import statistics
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from app.application.auto_discover import AUTO_DISCOVER_STATE_KEY, AutoDiscoverUseCase
from app.application.commands.matching import MatchingUseCase
from app.application.commands.sources import SourcesUseCase
from app.application.intelligence import RiskEvaluationService
from app.application.sources import SourceRegistry
from app.application.tiers import TierService
from app.infrastructure.persistence.sqlite.connections import reserved_read
from app.infrastructure.persistence.sqlite.migrator import migrate
from app.infrastructure.persistence.sqlite.repositories import (
    SOURCE_COUNTS_SQL,
    SOURCE_PAGE_COUNT_SQL,
    SOURCE_PAGE_SQL,
    SOURCE_SCHEDULING_SQL,
    SqliteSourceRepository,
)
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory
from tests.support.containers import build_test_container

TOTAL_SOURCES = 58_870
ACTIVE_SOURCES = 2_000
#: The posting-intelligence pass writes its assessments in batches of this size.
SEEDED_JOBS = 200
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

#: A warm ``SELECT * FROM sources`` on the real 59k install took 294 ms; these
#: budgets are what an index-backed status/list call must cost instead, taken
#: as p95 over a few hundred warm samples.
STATUS_P95_MS = 20.0
LIST_P95_MS = 30.0
IS_DUE_P95_MS = 1.0

#: Enough draws that p95 is the 15th-worst sample rather than the second-worst
#: of ~30: one scheduler hiccup on a shared runner must not fail a gate, while
#: a whole-table read still moves every sample.
SAMPLES = 300
WARMUP = 25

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


_COMPANY_INSERT = """
INSERT INTO companies(id, canonical_name, normalized_name, created_at)
VALUES (?, ?, ?, ?)
"""

_JOB_INSERT = """
INSERT INTO jobs(id, company_id, title, normalized_title, description_text,
  source_id, canonical_url, posting_status, content_hash, posted_at,
  first_seen_at, last_seen_at, fetched_at, created_at, updated_at)
VALUES (?, ?, 'Senior Data Engineer', 'senior data engineer',
  'Own ingestion pipelines with python and sql. Work with kubernetes.',
  'src_000000', ?, 'active', ?, ?, ?, ?, ?, ?, ?)
"""


async def _seed_jobs(path: Path, count: int) -> None:
    """Postings for the intelligence pass: it writes assessments per job."""
    stamp = NOW.isoformat()
    posted = (NOW - timedelta(days=3)).isoformat()
    async with aiosqlite.connect(path) as conn:
        # Matching writes results against the default profile; the id must exist
        # or every scored row fails its foreign key.
        await conn.execute(
            "INSERT INTO candidate_profiles(id, display_name, created_at, updated_at) "
            "VALUES ('default', 'Default', ?, ?)",
            (stamp, stamp),
        )
        await conn.executemany(
            _COMPANY_INSERT,
            [(f"co_{index}", f"Company {index}", f"company {index}", stamp) for index in range(2)],
        )
        await conn.executemany(
            _JOB_INSERT,
            [
                (
                    f"job_{index}",
                    f"co_{index % 2}",
                    f"https://acme.test/jobs/{index}",
                    f"hash-{index}",
                    posted,
                    posted,
                    posted,
                    posted,
                    stamp,
                    stamp,
                )
                for index in range(count)
            ],
        )
        await conn.commit()


@pytest.fixture(scope="module")
def scale_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("scale") / "catalogue.sqlite"
    asyncio.run(_seed(path, TOTAL_SOURCES, ACTIVE_SOURCES))
    asyncio.run(_seed_jobs(path, SEEDED_JOBS))
    return path


def p95(values: Sequence[float]) -> float:
    """The 95th percentile in milliseconds (nearest-rank)."""
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[index] * 1000.0


def measured(label: str, values: Sequence[float]) -> str:
    """A failure reports the distribution, not just the verdict."""
    return (
        f"{label} p95 {p95(values):.1f} ms over {len(values)} samples "
        f"(p50 {statistics.median(values) * 1000:.1f} ms, "
        f"max {max(values) * 1000:.1f} ms)"
    )


async def _timed(
    call: Callable[[], Awaitable[Any]],
    *,
    samples: int = SAMPLES,
    warmup: int = WARMUP,
) -> list[float]:
    """Warm-up is discarded: the gate is the steady state of a warm pool."""
    for _ in range(warmup):
        await call()
    values: list[float] = []
    for _ in range(samples):
        started = time.perf_counter()
        await call()
        values.append(time.perf_counter() - started)
    return values


async def _query_plan(path: Path, sql: str, params: tuple[Any, ...] = ()) -> str:
    """The plan SQLite really picks for one of the production statements."""
    async with aiosqlite.connect(path) as conn:
        cur = await conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)
        rows = await cur.fetchall()
        await cur.close()
    return "\n".join(str(row[3]) for row in rows)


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
        # These are the exact statements the two reads issue.  A plan that
        # touches the table for the page, or sorts the catalogue, is the
        # regression these gates exist for, so check the plan before timing.
        page_plan = await _query_plan(scale_db, SOURCE_PAGE_SQL, (500,))
        assert "idx_sources_page" in page_plan, page_plan
        assert "TEMP B-TREE" not in page_plan.upper(), page_plan
        count_plan = await _query_plan(scale_db, SOURCE_PAGE_COUNT_SQL)
        assert "COVERING INDEX" in count_plan.upper(), count_plan
        # The totals are index ranges: the working set and the catalogue are
        # seeks on ``idx_sources_catalog``, and the whole-table count reads the
        # narrow ``idx_sources_archived`` entries.  No statement touches the
        # table rows and none sorts.
        counts_plan = await _query_plan(scale_db, SOURCE_COUNTS_SQL)
        assert (
            "idx_sources_catalog (catalog=? AND enabled=? AND archived_at=?)"
            in counts_plan
        ), counts_plan
        assert "TEMP B-TREE" not in counts_plan.upper(), counts_plan
        for line in counts_plan.splitlines():
            if "SCAN sources" in line:
                assert "COVERING INDEX" in line, line

        async def status() -> dict[str, Any]:
            # Both caches are stale-while-revalidate, so a warm call returns
            # instantly and would time nothing.  The gate is the cold path: the
            # SQL aggregates a first poll (or a post-mutation poll) runs.
            wire.discovery._status_cache = None
            wire.discovery._snapshot_cache = None
            return await wire.discovery.status()

        status_ms = await _timed(status)
        assert p95(status_ms) <= STATUS_P95_MS, measured("status", status_ms)

        async def list_page() -> Any:
            wire.sources._list_cache = None
            return await wire.sources.list()

        list_ms = await _timed(list_page)
        assert p95(list_ms) <= LIST_P95_MS, measured("list", list_ms)

        result = await wire.sources.list()
        assert result.total == TOTAL_SOURCES
        assert len(result.sources) <= 500

        async with factory() as uow:
            due = await uow.sources.due_page(50)
        assert due
        rotation = 0

        async def is_due_one() -> bool:
            nonlocal rotation
            source = due[rotation % len(due)][0]
            rotation += 1
            return await wire.discovery.is_due(source)

        is_due_ms = await _timed(is_due_one)
        assert p95(is_due_ms) <= IS_DUE_P95_MS, measured("is_due", is_due_ms)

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
async def test_the_scheduler_reads_ids_and_schedules_only(scale_db: Path) -> None:
    """A source edit resyncs from a bounded index page, not full rows."""
    plan = await _query_plan(scale_db, SOURCE_SCHEDULING_SQL, (10,))
    assert "idx_sources_scheduling" in plan, plan
    assert "TEMP B-TREE" not in plan.upper(), plan

    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)
    try:
        entries = await wire.registry.scheduling(10)
        assert len(entries) == 10
        assert all(isinstance(schedule, dict) for _, schedule in entries)
        # Only the working set is scheduled; the catalogue is reference data.
        ids = [source_id for source_id, _ in entries]
        async with factory() as uow:
            for source_id in ids:
                source = await uow.sources.get(source_id)
                assert source is not None and not source.catalog
    finally:
        await wire.close()


@pytest.mark.asyncio
async def test_read_paths_never_materialise_the_whole_registry(
    scale_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status and the Sources page must not fall back to a catalogue read."""
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the read path materialised the whole registry")

    monkeypatch.setattr(SqliteSourceRepository, "list", forbidden)
    monkeypatch.setattr(SqliteSourceRepository, "identities", forbidden)
    try:
        # Cold caches: a warm snapshot would answer without touching the store,
        # which would let a whole-table read slip past this guard.
        wire.discovery._status_cache = None
        wire.discovery._snapshot_cache = None
        wire.sources._list_cache = None
        status = await wire.discovery.status()
        listing = await wire.sources.list()
        # The due batch a crawl pass pulls is a page of active boards too; it
        # must come from the scheduling index, not a catalogue rebuild.
        batch = await wire.discovery._due_sources(200)
        assert batch
        assert len(batch) <= 200
        assert all(not source.catalog for source in batch)
        assert isinstance(await wire.discovery.is_due(batch[0]), bool)
    finally:
        await wire.close()

    assert status["sources"] == TOTAL_SOURCES
    assert listing.total == TOTAL_SOURCES


@pytest.mark.asyncio
async def test_reserved_reader_survives_a_saturated_normal_pool(scale_db: Path) -> None:
    """Crawls may hold every normal reader; the shell still has one."""
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    held = [factory() for _ in range(4)]
    for uow in held:
        await uow.__aenter__()
    try:

        async def counts() -> dict[str, int]:
            with reserved_read():
                async with factory() as uow:
                    return await uow.sources.counts()

        result = await asyncio.wait_for(counts(), timeout=1.0)
        assert result["total"] == TOTAL_SOURCES
    finally:
        for uow in held:
            await uow.__aexit__(None, None, None)
        await factory.aclose()


@pytest.mark.asyncio
async def test_concurrent_writers_and_pollers_never_lock(scale_db: Path) -> None:
    """Eight crawls + a matching run + status/list polls: zero lock errors.

    The live failure was every crawl write timing out on ``database is locked``
    while the status poll timed out behind them.  This reproduces the whole
    shape at once and gates the interactive reads on their own budgets.
    """
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)
    errors: list[str] = []
    status_ms: list[float] = []
    list_ms: list[float] = []
    lag_ms: list[float] = []
    stop = asyncio.Event()

    async def writer(index: int) -> None:
        source_id = f"src_{index:06d}"
        try:
            # ~6 s of write load at a crawl-like cadence (a real board commits
            # a few postings at a time, not 160 transactions a second).
            for turn in range(60):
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
                await asyncio.sleep(0.1)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(f"writer {index}: {exc}")

    state_writes = 0

    async def discovery_state() -> None:
        """The pass-state write a discovery run performs between batches."""
        nonlocal state_writes
        try:
            for turn in range(8):
                async with factory() as uow:
                    await uow.settings.put(
                        AUTO_DISCOVER_STATE_KEY,
                        {"last_run_at": NOW.isoformat(), "turn": turn},
                    )
                    await uow.commit()
                state_writes += 1
                await asyncio.sleep(0.05)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(f"discovery state: {exc}")

    async def matching() -> None:
        """The 200-job scoring run shares the same writer and reader pool."""
        try:
            await MatchingUseCase(wire.container).run_with_summary("default")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"matching: {exc}")

    async def poller() -> None:
        while not stop.is_set():
            # Cold caches: a warm snapshot would answer without the SQL the
            # gate is about.  The reserved lease mirrors the essential lane the
            # worker gives this method, so the poll cannot lose every pool slot
            # to the writers.
            wire.discovery._status_cache = None
            wire.discovery._snapshot_cache = None
            started = time.perf_counter()
            with reserved_read():
                await wire.discovery.status()
            status_ms.append(time.perf_counter() - started)
            await asyncio.sleep(0.1)

    async def lister() -> None:
        while not stop.is_set():
            wire.sources._list_cache = None
            started = time.perf_counter()
            with reserved_read():
                await wire.sources.list()
            list_ms.append(time.perf_counter() - started)
            await asyncio.sleep(0.1)

    async def loop_lag() -> None:
        """Drift on a 10 ms sleep: the loop must stay schedulable under load."""
        while not stop.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            lag_ms.append(max(0.0, time.perf_counter() - started - 0.01))

    polls = [
        asyncio.create_task(poller()),
        asyncio.create_task(lister()),
        asyncio.create_task(loop_lag()),
    ]
    try:
        await asyncio.gather(
            *(writer(index) for index in range(8)),
            discovery_state(),
            matching(),
        )
    finally:
        stop.set()
        await asyncio.gather(*polls)
        await wire.close()

    print(
        "contention: "
        f"status p95 {p95(status_ms):.1f} ms over {len(status_ms)}, "
        f"sources.list p95 {p95(list_ms):.1f} ms over {len(list_ms)}, "
        f"loop lag p95 {p95(lag_ms):.1f} ms max {max(lag_ms) * 1000:.1f} ms"
    )
    assert errors == []
    assert state_writes == 8
    # The plan's interactive budgets hold while crawls, discovery state and a
    # matching run all write through the same single-writer pool.
    assert len(status_ms) >= 10
    assert p95(status_ms) <= STATUS_P95_MS, measured("status under load", status_ms)
    # A single WAL checkpoint can land on one sample; p95 over a few dozen
    # draws is the steady state, not "the second-worst of seventeen".
    assert len(list_ms) >= 20
    assert p95(list_ms) <= LIST_P95_MS, measured("sources.list under load", list_ms)
    assert len(lag_ms) >= 10
    assert p95(lag_ms) <= 50.0, f"event-loop lag p95 {p95(lag_ms):.1f} ms"
    assert max(lag_ms) <= 250.0, f"event-loop lag max {max(lag_ms) * 1000:.1f} ms"


@pytest.mark.asyncio
async def test_tiering_and_intelligence_writes_never_lock(scale_db: Path) -> None:
    """The other writers in the pass: a 500-row tier batch and 200 assessments.

    The live log failed all of them the same way as the crawls --
    ``discovery.tiering_failed`` and ``intelligence.pass_failed`` were
    ``database is locked`` -- so they run against the same eight crawl writers
    rather than being asserted from the crawl result alone.
    """
    factory = SqliteUnitOfWorkFactory(db_path=scale_db, clock_now=lambda: NOW)
    wire = _Wire(factory)
    errors: list[str] = []
    written = {"tiers": 0, "assessments": 0}
    stop = asyncio.Event()

    async def crawl_writer(index: int) -> None:
        source_id = f"src_{index:06d}"
        try:
            for turn in range(12):
                async with factory() as uow:
                    run_id = f"run_other_{index}_{turn}"
                    await uow.crawl_runs.create(run_id, source_id, started_at=NOW)
                    await uow.crawl_runs.finish(
                        run_id,
                        status="completed",
                        finished_at=NOW,
                        stats={"new": 2, "updated": 0},
                    )
                    await uow.commit()
                await asyncio.sleep(0.05)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(f"crawl {index}: {exc}")

    async def tierer() -> None:
        try:
            for _ in range(3):
                async with factory() as uow:
                    candidates = await uow.sources.due_page(500)
                sources = [
                    replace(source, schedule={**source.schedule, "tier": "core"})
                    for source, _ in candidates
                ]
                async with factory() as uow:
                    await uow.sources.save_many(sources)
                    await uow.commit()
                # A pass now re-decides the tier in one batch transaction; with
                # no profile signals it clears the tier it just wrote.
                cleared = await TierService(wire.container).assign(sources)
                written["tiers"] += len(cleared)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tiering: {exc}")

    async def intelligence() -> None:
        try:
            for _ in range(2):
                result = await RiskEvaluationService(wire.container).evaluate(
                    job_ids=[f"job_{index}" for index in range(SEEDED_JOBS)],
                    force=True,
                )
                written["assessments"] += int(result["evaluated"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"intelligence: {exc}")

    async def poller() -> None:
        while not stop.is_set():
            await wire.discovery.status()
            await asyncio.sleep(0.02)

    poll = asyncio.create_task(poller())
    try:
        await asyncio.gather(
            *(crawl_writer(index) for index in range(8)),
            tierer(),
            intelligence(),
        )
    finally:
        stop.set()
        await poll
        await wire.close()

    assert errors == []
    # The writes really happened, so "no lock error" is about contention and
    # not about the batch silently doing nothing.
    assert written["tiers"] >= 500, written
    assert written["assessments"] >= SEEDED_JOBS, written
