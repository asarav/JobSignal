"""A ranked list separates fit from credibility and honours the policy."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.application.commands.jobs import JobsUseCase
from app.application.dto import JobsListSavedParams, RankedJobParams
from app.domain.models.posting import Explanation, RiskAssessment, RiskAssessmentRecord, RiskClass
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
        "description_text": "Own ingestion.",
        "first_seen_at": NOW.isoformat(),
        "fetched_at": NOW.isoformat(),
    }


async def _seed(container) -> None:
    for job_id, title in (
        ("job_a", "Strong fit"),
        ("job_b", "Likely inactive"),
        ("job_c", "Unscored"),
    ):
        container.uow_factory.jobs[job_id] = _job(job_id, title)
    async with container.uow_factory() as uow:
        for job_id, fit in (("job_a", 0.9), ("job_b", 0.8)):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                "resume_1",
                "fit.weighted_v1",
                "1",
                {},
                f"hash_{job_id}",
                fit,
                0.8,
                [],
                NOW,
            )
        await uow.intelligence.assessments.add(
            RiskAssessmentRecord(
                id="risk_a",
                job_id="job_a",
                model_version_id="model_1",
                signal_observation_ids=(),
                input_hash="hash_a",
                assessment=RiskAssessment(
                    model_id="risk.heuristic_v1",
                    model_version="1",
                    risk=0.1,
                    confidence=0.8,
                    risk_class=RiskClass.LIKELY_ACTIVE,
                    explanation=Explanation(summary="Fresh posting.", reasons=()),
                    evaluated_at=NOW,
                ),
            )
        )
        await uow.intelligence.assessments.add(
            RiskAssessmentRecord(
                id="risk_b",
                job_id="job_b",
                model_version_id="model_1",
                signal_observation_ids=(),
                input_hash="hash_b",
                assessment=RiskAssessment(
                    model_id="risk.heuristic_v1",
                    model_version="1",
                    risk=0.9,
                    confidence=0.8,
                    risk_class=RiskClass.LIKELY_INACTIVE,
                    explanation=Explanation(summary="Closed wording.", reasons=()),
                    evaluated_at=NOW,
                ),
            )
        )
        await uow.commit()


@pytest.mark.asyncio
async def test_default_policy_deprioritises_without_hiding() -> None:
    container = build_test_container()
    await _seed(container)

    result = await JobsUseCase(container).ranked(RankedJobParams(limit=10))

    assert [job.job_id for job in result.jobs] == ["job_a", "job_b", "job_c"]
    assert result.total == 3
    assert result.hidden_by_policy == 0
    assert result.policy == "deprioritize"
    scored = result.jobs[1]
    assert scored.risk_class == "likely_inactive"
    assert scored.rank_score == pytest.approx(0.8 * (1 - 0.5 * 0.9))
    assert any("credibility policy" in reason for reason in scored.rank_reasons)


@pytest.mark.asyncio
async def test_hide_high_risk_removes_low_credibility_rows() -> None:
    container = build_test_container()
    await _seed(container)

    result = await JobsUseCase(container).ranked(
        RankedJobParams(limit=10, ranking_policy="hide_high_risk")
    )

    assert [job.job_id for job in result.jobs] == ["job_a", "job_c"]
    assert result.hidden_by_policy == 1
    assert result.jobs[0].rank_score == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_include_hidden_shows_the_row_marked_hidden() -> None:
    container = build_test_container()
    await _seed(container)

    result = await JobsUseCase(container).ranked(
        RankedJobParams(limit=10, ranking_policy="require_evidence", include_hidden=True)
    )

    by_id = {job.job_id: job for job in result.jobs}
    assert by_id["job_b"].hidden_by_policy is True
    assert by_id["job_a"].hidden_by_policy is False


@pytest.mark.asyncio
async def test_headline_counts_cover_the_whole_corpus_not_the_page() -> None:
    container = build_test_container()
    await _seed(container)
    for index in range(9):
        job_id = f"job_x{index}"
        container.uow_factory.jobs[job_id] = _job(job_id, f"Extra {index}")
    async with container.uow_factory() as uow:
        # A second risky job: the page below holds one row, so a page-derived
        # count could not report both.
        await uow.intelligence.assessments.add(
            RiskAssessmentRecord(
                id="risk_c",
                job_id="job_c",
                model_version_id="model_1",
                signal_observation_ids=(),
                input_hash="hash_c",
                assessment=RiskAssessment(
                    model_id="risk.heuristic_v1",
                    model_version="1",
                    risk=0.6,
                    confidence=0.4,
                    risk_class=RiskClass.NEEDS_VERIFICATION,
                    explanation=Explanation(summary="Needs a check.", reasons=()),
                    evaluated_at=NOW,
                ),
            )
        )
        await uow.commit()

    result = await JobsUseCase(container).ranked(
        RankedJobParams(
            limit=1,
            seen_since="2025-01-01T00:00:00Z",
        )
    )

    assert len(result.jobs) == 1
    assert result.total == 12
    # job_b (likely_inactive) plus job_c (needs_verification), regardless of
    # the single-row page.
    assert result.needs_attention == 2
    assert result.new_since == 12

    future = await JobsUseCase(container).ranked(
        RankedJobParams(limit=1, seen_since="2027-01-01T00:00:00Z")
    )
    assert future.new_since == 0

    first_visit = await JobsUseCase(container).ranked(RankedJobParams(limit=1))
    assert first_visit.new_since == 12


@pytest.mark.asyncio
async def test_the_window_is_reported() -> None:
    container = build_test_container()
    await _seed(container)

    result = await JobsUseCase(container).ranked(RankedJobParams(limit=1, window=2))

    assert len(result.jobs) == 1
    assert result.window == 2
    assert result.window_truncated is True


@pytest.mark.asyncio
async def test_unrelated_roles_are_not_recommended_and_adjacent_rank_below() -> None:
    """A software engineer's shortlist is software roles first, then adjacent.

    DevOps and data roles can still be inspected, but they never outrank the
    candidate's own family even with a higher stored fit; a security-guard
    posting is not part of the shortlist at all.
    """
    container = build_test_container()
    for job_id, title in (
        ("job_sw", "Software Engineer"),
        ("job_data", "Data Engineer"),
        ("job_devops", "DevOps Engineer"),
        ("job_guard", "Security Guard"),
        ("job_unknown", "Wizard"),
    ):
        container.uow_factory.jobs[job_id] = _job(job_id, title)
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides(
            "default", {"titles": ["Software Engineer", "Backend Developer"]}
        )
        for job_id, fit in (
            ("job_sw", 0.72),
            ("job_data", 0.94),
            ("job_devops", 0.90),
            ("job_guard", 0.88),
            ("job_unknown", 0.99),
        ):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                "resume_1",
                "fit.weighted_v1",
                "1.7.0",
                {},
                f"hash_{job_id}",
                fit,
                0.8,
                [],
                NOW,
            )
        await uow.commit()

    result = await JobsUseCase(container).ranked(RankedJobParams(limit=10))

    assert [job.job_id for job in result.jobs] == ["job_sw", "job_data", "job_devops"]
    assert result.total == 3
    # The guard (unrelated) and the unclassifiable title are both withheld:
    # the feed only recommends roles it can place in the candidate's area, and
    # the two reasons are reported separately.
    assert result.hidden_unrelated_roles == 1
    assert result.hidden_unclassifiable_roles == 1
    # Adjacent roles carry the role ceiling even though a higher fit was stored.
    assert result.jobs[1].fit_score == pytest.approx(0.45)
    assert result.jobs[2].fit_score == pytest.approx(0.45)
    assert any(
        "adjacent" in reason for reason in result.jobs[1].rank_reasons
    )


@pytest.mark.asyncio
async def test_saved_by_rank_cannot_put_an_unrelated_role_first() -> None:
    """The Saved view's SQL orders on the raw fit; the gate must re-sort it."""
    container = build_test_container()
    container.uow_factory.jobs["job_sw"] = _job("job_sw", "Software Engineer")
    container.uow_factory.jobs["job_guard"] = _job("job_guard", "Security Guard")
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides("default", {"titles": ["Software Engineer"]})
        for job_id, fit in (("job_sw", 0.2), ("job_guard", 0.9)):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                "resume_1",
                "fit.weighted_v1",
                "1.7.0",
                {},
                f"hash_{job_id}",
                fit,
                0.8,
                [],
                NOW,
            )
            await uow.job_user_state.set(job_id, "saved", note="", updated_at=NOW)
        await uow.commit()

    result = await JobsUseCase(container).list_saved(
        JobsListSavedParams(view="all", sort="rank", limit=5)
    )

    assert [job.job_id for job in result.jobs] == ["job_sw", "job_guard"]
    assert result.jobs[1].fit_score == pytest.approx(0.10)


@pytest.mark.asyncio
async def test_equal_fit_ranks_the_better_evidenced_role_first() -> None:
    """Fit ties use dimension coverage, not the alphabetical title fallback."""
    container = build_test_container()
    container.uow_factory.jobs["job_thin"] = _job("job_thin", "Software Engineer")
    container.uow_factory.jobs["job_rich"] = _job("job_rich", "Software Engineer")
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides("default", {"titles": ["Software Engineer"]})
        for job_id, coverage in (("job_thin", 0.3), ("job_rich", 1.0)):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                "resume_1",
                "fit.weighted_v1",
                "1.9.0",
                {},
                f"hash_{job_id}",
                0.6,
                coverage,
                [],
                NOW,
            )
        await uow.commit()

    result = await JobsUseCase(container).ranked(RankedJobParams(limit=10))

    assert [job.job_id for job in result.jobs] == ["job_rich", "job_thin"]


@pytest.mark.asyncio
async def test_recommended_feed_interleaves_employers() -> None:
    """No employer takes more than two of the first slots when others exist."""
    container = build_test_container()
    seeded = (
        ("job_a1", "co_a", 0.90),
        ("job_a2", "co_a", 0.89),
        ("job_a3", "co_a", 0.88),
        ("job_b1", "co_b", 0.50),
        ("job_b2", "co_b", 0.49),
        ("job_c1", "co_c", 0.40),
    )
    for job_id, company_id, _fit in seeded:
        job = _job(job_id, "Software Engineer")
        job["company_id"] = company_id
        container.uow_factory.jobs[job_id] = job
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides("default", {"titles": ["Software Engineer"]})
        for job_id, _company, fit in seeded:
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                "resume_1",
                "fit.weighted_v1",
                "1.10.0",
                {},
                f"hash_{job_id}",
                fit,
                0.8,
                [],
                NOW,
            )
        await uow.commit()

    result = await JobsUseCase(container).ranked(RankedJobParams(limit=6))

    assert [job.job_id for job in result.jobs] == [
        "job_a1",
        "job_a2",
        "job_b1",
        "job_b2",
        "job_c1",
        "job_a3",
    ]
    assert result.total == 6
