"""Resume matches apply the same role-family rule as the ranked feed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.application.commands.matching import MatchingUseCase
from app.domain.services.matching import token_idf_weights
from tests.support.containers import build_test_container

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _job(job_id: str, title: str, skills: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "id": job_id,
        "company_id": "co_1",
        "source_id": "src_1",
        "title": title,
        "posting_status": "active",
        "canonical_url": f"https://acme.test/jobs/{job_id}",
        "description_text": "Build reliable systems.",
        "required_skills": list(skills),
        "preferred_skills": [],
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


@pytest.mark.asyncio
async def test_equal_fit_ranks_the_better_evidenced_match_first() -> None:
    container = build_test_container()
    for job_id in ("job_thin", "job_rich"):
        container.uow_factory.jobs[job_id] = _job(job_id, "Software Engineer")
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides(
            "default", {"titles": ["Software Engineer"]}
        )
        for job_id, coverage in (("job_thin", 0.3), ("job_rich", 1.0)):
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                None,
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

    payload = await MatchingUseCase(container).get_results("default", limit=10)

    assert [row["job_id"] for row in payload["results"]] == [
        "job_rich",
        "job_thin",
    ]


@pytest.mark.asyncio
async def test_matching_derives_idf_from_the_stored_corpus() -> None:
    """A rare skill outranks a ubiquitous one at the same nominal coverage."""
    container = build_test_container()
    for index in range(10):
        container.uow_factory.jobs[f"job_filler_{index}"] = _job(
            f"job_filler_{index}", "Software Engineer", ("python", "sql")
        )
    container.uow_factory.jobs["job_common"] = _job(
        "job_common", "Software Engineer", ("python", "sql")
    )
    container.uow_factory.jobs["job_rare"] = _job(
        "job_rare", "Software Engineer", ("rust", "sql")
    )
    # Keep freshness out of the comparison: stale postings hit a 0.3499 cap.
    recent = datetime.now(UTC).isoformat()
    for job in container.uow_factory.jobs.values():
        job["posted_at"] = recent
        job["first_seen_at"] = recent
        job["fetched_at"] = recent
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.update_overrides(
            "default",
            {
                "titles": ["Software Engineer"],
                "skills_added": ["python", "rust"],
            },
        )
        await uow.commit()

    await MatchingUseCase(container).run("default", ["job_common", "job_rare"])
    payload = await MatchingUseCase(container).get_results("default", limit=10)

    fits = {row["job_id"]: row["fit_score"] for row in payload["results"]}
    assert fits["job_rare"] > fits["job_common"]
    assert payload["results"][0]["job_id"] == "job_rare"


@pytest.mark.asyncio
async def test_lexical_pool_excludes_stale_postings() -> None:
    container = build_test_container()
    recent = datetime.now(UTC)
    stale = recent - timedelta(days=120)
    container.uow_factory.jobs["job_new"] = {
        **_job("job_new", "Software Engineer", ("python",)),
        "description_text": "python sql aws",
        "first_seen_at": recent.isoformat(),
    }
    container.uow_factory.jobs["job_old"] = {
        **_job("job_old", "Software Engineer", ("cobol",)),
        "description_text": "cobol cobol cobol",
        "first_seen_at": stale.isoformat(),
    }

    async with container.uow_factory() as uow:
        texts = await uow.jobs.recent_description_texts(
            since=recent - timedelta(days=90), limit=2000
        )

    weights = token_idf_weights(texts)
    assert texts == ["python sql aws"]
    assert "cobol" not in weights
    assert "python" in weights


@pytest.mark.asyncio
async def test_matching_uses_recent_corpus_for_lexical_idf() -> None:
    """The real use case weights a rare overlapping token above a common one."""
    container = build_test_container()
    recent = datetime.now(UTC).isoformat()
    for index in range(10):
        container.uow_factory.jobs[f"job_filler_{index}"] = {
            **_job(f"job_filler_{index}", "Software Engineer", ("sql",)),
            "description_text": "python sql aws",
            "first_seen_at": recent,
        }
    container.uow_factory.jobs["job_common"] = {
        **_job("job_common", "Software Engineer", ("sql",)),
        "description_text": "python sql aws",
        "first_seen_at": recent,
    }
    container.uow_factory.jobs["job_rare"] = {
        **_job("job_rare", "Software Engineer", ("sql",)),
        "description_text": "rust sql aws",
        "first_seen_at": recent,
    }
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        await uow.resumes.add_resume_version(
            "rv_lex",
            "default",
            None,
            "lexical",
            "parser",
            "1",
            "hash_lex",
            json.dumps({"text": "python rust"}),
        )
        await uow.resumes.set_active("default", "rv_lex")
        await uow.resumes.save_skills(
            "rv_lex", [{"keyword_id": "sql", "evidence": "explicit"}]
        )
        await uow.resumes.update_overrides(
            "default", {"titles": ["Software Engineer"]}
        )
        await uow.commit()

    await MatchingUseCase(container).run(
        "default", ["job_common", "job_rare"]
    )
    payload = await MatchingUseCase(container).get_results("default", limit=10)
    rows = {row["job_id"]: row for row in payload["results"]}
    scores = {
        job_id: {
            dimension["dimension"]: dimension["score"]
            for dimension in row["dimensions"]
        }
        for job_id, row in rows.items()
    }

    assert scores["job_rare"]["responsibilities"] > scores["job_common"]["responsibilities"]
    assert rows["job_rare"]["fit_score"] > rows["job_common"]["fit_score"]
    assert payload["results"][0]["job_id"] == "job_rare"
