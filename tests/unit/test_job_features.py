"""Per-posting feature extraction: category, department and experience floor."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.domain.models.enums import WorkplaceType
from app.domain.models.source import SourceConfig
from app.domain.services.job_features import (
    EXPERIENCE_LEEWAY_YEARS,
    experience_floor,
    extract_job_features,
)
from app.infrastructure.persistence.memory import InMemoryUnitOfWorkFactory
from app.infrastructure.persistence.sqlite.job_filters import compile_hard_filters
from app.infrastructure.persistence.sqlite.migrator import migrate
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory
from tests.support.fakes import FakeClock


def test_department_and_category_follow_the_role_family() -> None:
    software = extract_job_features("Senior Software Engineer", "Build APIs.")
    assert software["category"] == "engineering"
    assert software["subcategory"] == "software"
    assert software["department"] == "Engineering"

    nurse = extract_job_features("Registered Nurse", "Patient care.")
    assert (nurse["category"], nurse["subcategory"]) == ("healthcare", "healthcare")
    assert nurse["department"] == "Healthcare"


def test_employer_department_wins_over_the_inferred_label() -> None:
    features = extract_job_features(
        "Data Analyst", "SQL reporting.", source_department="  Revenue   Ops "
    )
    assert features["department"] == "Revenue Ops"


def test_experience_ranges_keep_their_leeway() -> None:
    floor = experience_floor("Requirements:\n- 3-5 years of experience building services.")
    assert floor.min_years == 3
    assert floor.max_years == 5
    assert floor.leeway_years == EXPERIENCE_LEEWAY_YEARS
    assert floor.effective_min_years == 2
    assert floor.confidence == 0.9


def test_explicit_minimum_and_plus_forms() -> None:
    assert experience_floor("At least 4 years of experience is required.").min_years == 4
    plus = experience_floor("You have 5+ years of experience with Python.")
    assert plus.min_years == 5
    assert plus.max_years is None
    assert experience_floor("2 years experience in a similar role.").min_years == 2


def test_skill_specific_years_and_company_history_are_not_an_overall_floor() -> None:
    assert experience_floor("- 3+ years with Go\n- 2 years with SQL").min_years is None
    assert experience_floor("Our team has 20 years of experience in logistics.").min_years is None
    assert (
        experience_floor("Our client is seeking a nurse with 5 years of experience.")
        .min_years
        == 5
    )


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.asyncio
async def test_features_are_stored_and_filterable(tmp_path, backend: str) -> None:
    if backend == "memory":
        factory = InMemoryUnitOfWorkFactory()
    else:
        db = tmp_path / "features.sqlite"
        await migrate(db)
        factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=FakeClock().now)

    features = extract_job_features(
        "Registered Nurse",
        "Requirements:\n- 3+ years of experience\n- CPR certification",
        workplace_type="onsite",
        employment_type="full_time",
        seniority="mid",
        source_department="Nursing",
    )
    job = SimpleNamespace(
        title="Registered Nurse",
        normalized_title="registered nurse",
        description_text="Requirements:\n- 3+ years of experience\n- CPR certification",
        canonical_url="https://example.test/nurse",
        source_posting_id="nurse",
        workplace_type=WorkplaceType.ONSITE,
        employment_type="full_time",
        seniority="mid",
        locations=[],
        salary=None,
        posted_at=None,
        provenance=(),
        features=features,
        department="Nursing",
    )

    async with factory() as uow:
        await uow.companies.upsert("co", "Co", normalized_name="co")
        await uow.sources.add(
            SourceConfig(id="src", url="https://example.test", kind="career_site")
        )
        await uow.jobs.upsert("job1", company_id="co", source_id="src", job=job)
        await uow.commit()

    async with factory() as uow:
        row = await uow.jobs.get("job1")
        await uow.commit()
    assert row is not None
    assert row["job_category"] == "healthcare"
    assert row["job_subcategory"] == "healthcare"
    assert row["department"] == "Nursing"
    assert row["experience_min_years"] == 3
    assert row["experience_leeway_years"] == EXPERIENCE_LEEWAY_YEARS
    assert row["features"]["version"] == "job_features.v1"

    assistant = SimpleNamespace(
        title="Nursing Assistant",
        normalized_title="nursing assistant",
        description_text="Support patient care on the ward.",
        canonical_url="https://example.test/nursing-assistant",
        source_posting_id="nurse-assistant",
        workplace_type=WorkplaceType.ONSITE,
        employment_type="full_time",
        seniority="unknown",
        locations=[],
        salary=None,
        posted_at=None,
        provenance=(),
        features=extract_job_features(
            "Nursing Assistant",
            "Support patient care on the ward.",
            source_department="Nursing",
        ),
        department="Nursing",
    )
    async with factory() as uow:
        await uow.jobs.upsert(
            "job2", company_id="co", source_id="src", job=assistant
        )
        await uow.commit()

    async with factory() as uow:
        page, total = await uow.jobs.filtered_page(
            {
                "departments": ["Nursing"],
                "categories": ["healthcare"],
                "subcategories": ["healthcare"],
                "seniorities": ["mid"],
                "experience_max_years": 2.5,
            },
            limit=10,
        )
        await uow.commit()
    assert total == 1
    assert [item["id"] for item in page] == ["job1"]

    # A posting with no stated floor stays eligible at any candidate ceiling.
    async with factory() as uow:
        page, total = await uow.jobs.filtered_page(
            {
                "departments": ["Nursing"],
                "categories": ["healthcare"],
                "subcategories": ["healthcare"],
                "experience_max_years": 1.5,
            },
            limit=10,
        )
        await uow.commit()
    assert total == 1
    assert [item["id"] for item in page] == ["job2"]

    conditions, params = compile_hard_filters(
        {"categories": ["healthcare"], "departments": ["Nursing"]}
    )
    assert conditions and "job_category" in conditions[1]
    assert params == ["Nursing", "healthcare"]

    conditions, params = compile_hard_filters({"experience_max_years": 2})
    assert "experience_min_years" in conditions[0]
    assert params == [2.0]
