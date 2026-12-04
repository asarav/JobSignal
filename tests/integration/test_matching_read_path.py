"""The Matches page batches its reads and reports the latest run's error."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest
from app.application.commands.matching import MatchingUseCase
from app.infrastructure.persistence.sqlite.migrator import migrate
from tests.support.containers import build_test_container

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _job(job_id: str, title: str) -> dict[str, object]:
    return {
        "id": job_id,
        "company_id": "co_1",
        "source_id": "src_1",
        "title": title,
        "posting_status": "active",
        "canonical_url": f"https://acme.test/jobs/{job_id}",
        "description_text": "Build reliable systems.",
        "required_skills": [],
        "preferred_skills": [],
        "first_seen_at": NOW.isoformat(),
        "fetched_at": NOW.isoformat(),
    }


def _forbidden(method: str):
    async def fail(*_args, **_kwargs):
        raise AssertionError(f"per-row {method} read on a results page")

    return fail


@pytest.mark.asyncio
async def test_results_page_reads_dimensions_and_explanations_in_one_batch() -> None:
    container = build_test_container()
    container.uow_factory.jobs["job_sw"] = _job("job_sw", "Software Engineer")
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.matches.save_result(
            "match_job_sw",
            "job_sw",
            "default",
            None,
            "fit.weighted_v1",
            "1.7.0",
            {},
            "hash",
            0.8,
            0.9,
            [{"dimension": "skills_resume", "score": 0.8, "available": 1}],
            NOW,
            [{"reason_code": "skills.match", "message": "Shared skills", "evidence": []}],
        )
        await uow.commit()

    matches = container.uow_factory.matches
    for method in ("list_dimensions", "list_explanations"):
        setattr(matches, method, _forbidden(method))

    payload = await MatchingUseCase(container).get_results("default", limit=10)

    [row] = payload["results"]
    assert row["dimensions"][0]["dimension"] == "skills_resume"
    assert row["explanations"][0]["reason_code"] == "skills.match"


@pytest.mark.asyncio
async def test_status_reports_the_latest_runs_error_not_a_stale_one() -> None:
    container = build_test_container()
    async with container.uow_factory() as uow:
        await uow.crawl_runs.create("run_old", "src_1", NOW)
        await uow.crawl_runs.finish(
            "run_old",
            status="completed_with_errors",
            finished_at=NOW,
            stats={},
            error="plugin.circuit_open: circuit breaker open for plugin",
        )
        await uow.crawl_runs.create("run_new", "src_1", NOW + timedelta(minutes=5))
        await uow.crawl_runs.finish(
            "run_new", status="completed", finished_at=NOW, stats={}
        )
        await uow.commit()
        latest, running, last_error = await uow.crawl_runs.status_snapshot()

    assert latest is not None
    assert running == 0
    # The old failure is replaced by the newest, clean pass.
    assert last_error is None

    async with container.uow_factory() as uow:
        await uow.crawl_runs.finish(
            "run_new",
            status="failed",
            finished_at=NOW,
            stats={},
            error="network.offline",
        )
        await uow.commit()
    async with container.uow_factory() as uow:
        _latest, _running, last_error = await uow.crawl_runs.status_snapshot()
    assert last_error == "network.offline"


@pytest.mark.asyncio
async def test_migration_adds_the_matching_read_indexes(tmp_path) -> None:
    db = tmp_path / "indexes.sqlite"
    await migrate(db)

    async with aiosqlite.connect(db) as conn:
        dimensions = {
            row[1]
            for row in await (
                await conn.execute("PRAGMA index_list(matching_dimension_scores)")
            ).fetchall()
        }
        results = {
            row[1]
            for row in await (
                await conn.execute("PRAGMA index_list(matching_results)")
            ).fetchall()
        }

    assert "idx_match_dimensions_result" in dimensions
    assert "idx_match_results_rank" in results
