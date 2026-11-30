"""The expert skill answer survives the real worker's migration and IPC path.

The earlier migration test wrote through the repository.  This one drives the
same sequence the desktop client does: a pre-0022 data directory is populated
with the user's existing answers and a 58,870-row catalogue, the worker applies
pending migrations while starting, then the real IPC handlers save the expert
answer, read it back into the Resume payload, and score a job with it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from app.application.config import AppConfig
from app.domain.models.company import CompanyRef
from app.domain.models.enums import (
    EmploymentType,
    ExtractionStatus,
    PostingStatus,
    Seniority,
    WorkplaceType,
)
from app.domain.models.job import LocationRef, NormalizedJob, SalaryRange
from app.domain.models.source import SourceConfig
from app.infrastructure.persistence.sqlite.adoption import shipped_schema_version
from app.infrastructure.persistence.sqlite.migrator import (
    _checksum,
    _iso_now,
    list_migration_files,
)
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory
from tests.integration.test_worker_process import spawn_worker

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
SOURCE_COUNT = 58_870


async def _populate_pre_0022(data_dir: Path, source_count: int) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / AppConfig().paths.db_name
    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            """
            CREATE TABLE schema_migrations (
              version INTEGER PRIMARY KEY,
              name TEXT NOT NULL,
              applied_at TEXT NOT NULL,
              checksum TEXT NOT NULL
            ) STRICT
            """
        )
        for path in list_migration_files():
            version = int(path.name.split("_", 1)[0])
            if version > 21:
                continue
            sql = path.read_text(encoding="utf-8")
            await conn.executescript(sql)
            await conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at, checksum) "
                "VALUES (?, ?, ?, ?)",
                (version, path.name, _iso_now(), _checksum(sql)),
            )
        stamp = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        await conn.executemany(
            """
            INSERT INTO sources(
              id, url, kind, extraction_order, limits_json, schedule_json,
              created_at, updated_at, catalog, discovered
            ) VALUES (?, ?, 'ats', '[]', '{}', '{"probe_status":"hiring"}', ?, ?, 1, 1)
            """,
            [
                (
                    f"catalog_{index:05d}",
                    f"https://catalog-{index}.example/jobs",
                    stamp,
                    stamp,
                )
                for index in range(source_count)
            ],
        )
        await conn.commit()

    factory = SqliteUnitOfWorkFactory(db_path=db, clock_now=lambda: NOW)
    try:
        async with factory() as uow:
            await uow.companies.upsert("co_a", "Acme", domain="acme.test")
            await uow.sources.add(
                SourceConfig(
                    id="src_user",
                    url="https://acme.test/careers",
                    kind="ats",
                    connector_id="ats.greenhouse",
                    ats_tenant_key="acme",
                )
            )
            await uow.resumes.add_profile("default", "Default")
            await uow.resumes.add_resume_file(
                "rf_1",
                "sha-resume",
                "resume.txt",
                "text/plain",
                32,
                str(data_dir / "resume.txt"),
            )
            await uow.resumes.add_resume_version(
                "rv_1",
                "default",
                "rf_1",
                "Imported",
                "txt",
                "1",
                "text-hash",
                json.dumps(
                    {
                        "text": "Python and SQL data pipelines.",
                        "sections": {"skills": "Python, SQL"},
                        "parser_id": "txt",
                        "experience": [],
                        "education": [],
                        "certifications": [],
                        "projects": [],
                        "contact": {},
                        "years_experience": 5,
                    }
                ),
                is_active=True,
            )
            await uow.resumes.set_active("default", "rv_1")
            await uow.resumes.save_skills(
                "rv_1",
                [
                    {
                        "keyword_id": "python",
                        "evidence": "explicit_with_experience",
                        "confidence": 0.9,
                        "duration_years": 5.0,
                        "recency_years": 0.0,
                        "evidence_refs": [],
                    },
                    {
                        "keyword_id": "sql",
                        "evidence": "explicit",
                        "confidence": 0.8,
                        "duration_years": 5.0,
                        "recency_years": 0.0,
                        "evidence_refs": [],
                    },
                ],
            )
            # Valid pre-0022 answers, exactly as an upgraded install has them.
            await uow.resumes.set_skill_status(
                "default", "python", "have_experience"
            )
            await uow.resumes.set_skill_status("default", "sql", "no_experience")
            await uow.jobs.upsert(
                "job_1",
                company_id="co_a",
                source_id="src_user",
                job=_job("job_1"),
                content_hash="hash-1",
            )
            await uow.commit()
    finally:
        await factory.aclose()

    async with aiosqlite.connect(db) as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM sources")
        assert (await cur.fetchone())[0] == source_count + 1
    return db


def _job(job_id: str) -> NormalizedJob:
    return NormalizedJob(
        company_ref=CompanyRef(name="Acme"),
        title="Senior Data Engineer",
        normalized_title="senior data engineer",
        title_family="data_engineer",
        description_text=(
            "Required: Python\nPreferred: SQL\nBuild data pipelines."
        ),
        description_html=None,
        locations=[LocationRef(raw="Berlin, Germany", city="Berlin", country="DE")],
        workplace_type=WorkplaceType.REMOTE,
        employment_type=EmploymentType.FULL_TIME,
        salary=SalaryRange(
            min_amount=80000,
            max_amount=105000,
            currency="EUR",
            period="year",
            annualized_min=80000,
            annualized_max=105000,
            raw_text="EUR 80,000 - 105,000",
        ),
        posted_at=NOW - timedelta(days=2),
        source_id="src_user",
        source_posting_id=job_id,
        canonical_url=f"https://acme.test/jobs/{job_id}",
        original_urls=[],
        department="Data",
        seniority=Seniority.SENIOR,
        required_skills=["python"],
        preferred_skills=["sql"],
        extraction_status=ExtractionStatus.COMPLETE,
        extraction_confidence=1.0,
        field_confidence={},
        provenance=[],
        posting_status_hint=PostingStatus.ACTIVE,
        fetched_at=NOW,
    )


def _result(response: dict[str, Any]) -> dict[str, Any]:
    assert response.get("ok") is True, response
    result = response.get("result")
    assert isinstance(result, dict), response
    return result


def _statuses(profile_payload: dict[str, Any]) -> dict[str, str]:
    profile = profile_payload["profile"]
    assert isinstance(profile, dict)
    return {
        str(skill["keyword_id"]): str(skill["status"])
        for skill in profile["skills"]
    }


async def _results(worker: Any) -> dict[str, Any]:
    return _result(
        await worker.request(
            "matching.get_results",
            {
                "profile_id": "default",
                "limit": 10,
                "include_out_of_area": True,
                "include_missing_skills": True,
            },
        )
    )


def _skills_dimension(payload: dict[str, Any], job_id: str) -> float:
    row = next(item for item in payload["results"] if item["job_id"] == job_id)
    dimension = next(
        item for item in row["dimensions"] if item["dimension"] == "skills_resume"
    )
    return float(dimension["score"])


@pytest.mark.asyncio
async def test_worker_migrates_and_saves_extensive_experience(tmp_path) -> None:
    data_dir = tmp_path / "data"
    await _populate_pre_0022(data_dir, SOURCE_COUNT)
    worker = await spawn_worker(data_dir)
    try:
        hello = _result(
            await worker.request(
                "system.hello",
                {"protocol_version": 1, "ui_version": "integration"},
            )
        )
        assert hello["schema_version"] == shipped_schema_version()

        before = _result(
            await worker.request("resume.get_profile", {"profile_id": "default"})
        )
        # The upgrade kept both pre-existing answers.
        assert _statuses(before) == {
            "python": "have_experience",
            "sql": "no_experience",
        }

        baseline_run = _result(
            await worker.request(
                "matching.run",
                {"profile_id": "default", "job_ids": ["job_1"]},
            )
        )
        assert baseline_run["scored"] == 1
        baseline_fit = float(baseline_run["results"][0]["fit_score"])
        baseline_skill = _skills_dimension(await _results(worker), "job_1")

        saved = _result(
            await worker.request(
                "resume.set_skill_status",
                {
                    "profile_id": "default",
                    "keyword_id": "python",
                    "status": "extensive_experience",
                },
            )
        )
        assert saved["ok"] is True

        after = _result(
            await worker.request("resume.get_profile", {"profile_id": "default"})
        )
        # The Resume form's own read returns the expert answer and leaves the
        # other stored answer untouched.
        assert _statuses(after) == {
            "python": "extensive_experience",
            "sql": "no_experience",
        }

        expert_run = _result(
            await worker.request(
                "matching.run",
                {"profile_id": "default", "job_ids": ["job_1"]},
            )
        )
        assert expert_run["scored"] == 1
        expert_fit = float(expert_run["results"][0]["fit_score"])
        expert_skill = _skills_dimension(await _results(worker), "job_1")

        assert expert_fit > baseline_fit
        assert expert_skill > baseline_skill
        # have_experience (0.9) -> extensive_experience (1.0) moves the skills
        # dimension by 0.90 * 0.80 * 0.10; a missing/fallback status would not.
        assert expert_skill - baseline_skill == pytest.approx(0.072, abs=1e-6)
    finally:
        await worker.close()
