"""Fingerprint history survives two recordings of one job in the same second."""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite
import pytest
from app.domain.models.identity import JobFingerprintSet
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory

NOW = datetime(2026, 3, 1, tzinfo=UTC)
STAMP = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint(url_key: str) -> JobFingerprintSet:
    return JobFingerprintSet(
        url_key=url_key,
        ats_key=None,
        company_id="co_1",
        title_key="data engineer",
        title_family=None,
        location_key="remote",
        desc_exact_hash="hash",
        desc_simhash64=7,
        desc_minhash=(1, 2, 3),
    )


@pytest.mark.asyncio
async def test_two_fingerprints_in_the_same_second_keep_the_latest(tmp_path) -> None:
    """A duplicate in the same second must not fail the crawl.

    ``job_fingerprints`` is keyed by (job_id, created_at) at second resolution,
    and a posting can reach the writer twice in one batch - listed twice on a
    board, or present on two sources. That used to raise "UNIQUE constraint
    failed: job_fingerprints.job_id, job_fingerprints.created_at" and abort the
    crawl.
    """
    db = tmp_path / "fingerprints.sqlite"
    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=lambda: NOW)
    await factory.initialize()
    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            "INSERT INTO companies(id, canonical_name, normalized_name, created_at) "
            "VALUES ('co_1', 'Acme', 'acme', ?)",
            (STAMP,),
        )
        await conn.execute(
            "INSERT INTO sources(id, url, kind, created_at, updated_at) "
            "VALUES ('src_1', 'https://acme.test/careers', 'ats', ?, ?)",
            (STAMP, STAMP),
        )
        await conn.execute(
            "INSERT INTO jobs(id, company_id, title, normalized_title, "
            "description_text, source_id, canonical_url, posting_status, "
            "content_hash, posted_at, first_seen_at, last_seen_at, fetched_at, "
            "created_at, updated_at) VALUES ('job_1', 'co_1', 'Data Engineer', "
            "'data engineer', 'Own ingestion.', 'src_1', "
            "'https://acme.test/jobs/1', 'active', 'hash-1', ?, ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        await conn.commit()

    async with factory() as uow:
        await uow.dedup.add_fingerprint(
            "job_1", _fingerprint("https://acme.test/jobs/1"), snapshot_id=None,
            created_at=NOW,
        )
        await uow.dedup.add_fingerprint(
            "job_1",
            _fingerprint("https://acme.test/jobs/1?ref=repeat"),
            snapshot_id=None,
            created_at=NOW,
        )
        await uow.commit()

    async with aiosqlite.connect(db) as conn:
        rows = await (
            await conn.execute(
                "SELECT url_key FROM job_fingerprints WHERE job_id = 'job_1'"
            )
        ).fetchall()

    assert rows == [("https://acme.test/jobs/1?ref=repeat",)]
