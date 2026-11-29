#!/usr/bin/env python3
"""Soak the write path: eight crawl-shaped writers plus two pollers.

The phase-3 gate is a soak with zero ``database is locked`` errors and a WAL
that stays small. Run it from the repository root:

    python scripts/soak_writes.py             # 10 minutes (the gate)
    python scripts/soak_writes.py --seconds 60

Each writer performs the write mix a crawl does — a crawl run at start, a
tiering batch, a finish — inside one unit of work, and each poller performs the
status reads. Both go through the pooled connection manager exactly as the
worker does; the script reports the write transactions, polls, errors and final
WAL size and exits non-zero if anything failed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.infrastructure.persistence.sqlite.migrator import migrate  # noqa: E402
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory  # noqa: E402

WRITERS = 8
POLLERS = 2
NOW = datetime.now(UTC)


async def _seed_boards(db: Path, count: int) -> None:
    """The writers crawl real boards; ``crawl_runs.source_id`` is a foreign key."""
    stamp = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    async with aiosqlite.connect(db) as conn:
        await conn.executemany(
            "INSERT INTO sources(id, url, kind, created_at, updated_at) "
            "VALUES (?, ?, 'ats', ?, ?)",
            [
                (f"src_{index}", f"https://boards.example.com/{index}", stamp, stamp)
                for index in range(count)
            ],
        )
        await conn.commit()


async def soak(seconds: float, *, books: int = WRITERS) -> int:
    with tempfile.TemporaryDirectory(prefix="jobsignal-soak-") as tmp:
        db = Path(tmp) / "soak.sqlite"
        await migrate(db)
        await _seed_boards(db, books)
        factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=lambda: NOW)
        errors: list[str] = []
        writes = 0
        polls = 0
        stop = asyncio.Event()

        async def writer(index: int) -> None:
            nonlocal writes
            turn = 0
            while not stop.is_set():
                try:
                    async with factory() as uow:
                        run_id = f"run_{index}_{turn}"
                        await uow.crawl_runs.create(
                            run_id, f"src_{index}", started_at=NOW
                        )
                        due = await uow.sources.due_page(5)
                        tiered = [
                            replace(
                                source,
                                schedule={**dict(source.schedule), "tier": "warm"},
                            )
                            for source, _last in due
                        ]
                        if tiered:
                            await uow.sources.save_many(tiered)
                        await uow.crawl_runs.finish(
                            run_id,
                            status="completed",
                            finished_at=NOW,
                            stats={"new": 25},
                        )
                        await uow.commit()
                    writes += 1
                except Exception as exc:  # noqa: BLE001 - collected and reported
                    errors.append(str(exc))
                turn += 1
                await asyncio.sleep(0.05)

        async def poller() -> None:
            nonlocal polls
            while not stop.is_set():
                try:
                    async with factory() as uow:
                        await uow.sources.counts()
                        await uow.crawl_runs.list(limit=25)
                        await uow.crawl_runs.count_running()
                    polls += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))
                await asyncio.sleep(0.05)

        tasks = [asyncio.create_task(writer(i)) for i in range(WRITERS)]
        tasks += [asyncio.create_task(poller()) for _ in range(POLLERS)]
        await asyncio.sleep(seconds)
        stop.set()
        await asyncio.gather(*tasks)
        wal = db.with_name(db.name + "-wal")
        size = wal.stat().st_size if wal.exists() else 0
        await factory.aclose()

    print(
        f"{seconds:.0f}s soak: {writes} write transactions, {polls} polls, "
        f"{len(errors)} errors, WAL {size / 1024:.0f} KB"
    )
    for error in errors[:5]:
        print("  ", error)
    return 0 if not errors else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=600.0)
    args = parser.parse_args()
    return asyncio.run(soak(args.seconds))


if __name__ == "__main__":
    raise SystemExit(main())
