"""Resume matches apply the same role-family rule as the ranked feed."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.application.commands.matching import MatchingUseCase
from tests.support.containers import build_test_container

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _job(job_id: str, title: str) -> dict[str, Any]:
    return {
        "id": job_id,
        "company_id": "co_1",
        "source_id": "src_1",
        "title": title,
        "posting_status": "active",
        "canonical_url": f"https://acme.test/jobs/{job_id}",
        "description_text": "Build python services.",
        "first_seen_at": NOW.isoformat(),
        "fetched_at": NOW.isoformat(),
    }


@pytest.mark.asyncio
async def test_resume_matches_hide_unrelated_roles_and_cap_adjacent_ones() -> None:
    container = build_test_container()
    for job_id, title in (
        ("job_sw", "Software Engineer"),
        ("job_devops", "DevOps Engineer"),
        ("job_guard", "Security Guard"),
    ):
        container.uow_factory.jobs[job_id] = _job(job_id, title)
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides(
            "default", {"titles": ["Software Engineer"]}
        )
        for job_id, fit in (("job_sw", 0.8), ("job_devops", 0.9), ("job_guard", 0.85)):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                None,
                "fit.weighted_v1",
                "1.7.0",
                {},
                f"hash_{job_id}",
                fit,
                0.9,
                [],
                NOW,
            )
        await uow.commit()

    payload = await MatchingUseCase(container).get_results("default", limit=10)

    assert [row["job_id"] for row in payload["results"]] == [
        "job_sw",
        "job_devops",
    ]
    assert payload["hidden_unrelated_roles"] == 1
    assert payload["results"][1]["fit_score"] == pytest.approx(0.45)
