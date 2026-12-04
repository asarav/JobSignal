"""Lazy, bounded requirement analysis for postings already in the database.

Normalization runs the analyzer for new postings.  Rows written before the
requirements column existed (or before an analyzer version bump) are corrected
when a matching/ranking call touches them, without a manual backfill button.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.domain.services.job_features import FEATURES_VERSION, extract_job_features
from app.domain.services.job_requirements import (
    REQUIREMENTS_VERSION,
    analysis_hash_for,
    analyze_job,
)
from app.shared.cpu import UI_EXECUTOR, run_cpu


def location_text(row: Mapping[str, Any]) -> str:
    locations = row.get("locations") or []
    if not isinstance(locations, (list, tuple)):
        return ""
    values: list[str] = []
    for item in locations:
        if isinstance(item, Mapping):
            value = item.get("raw") or item.get("city")
        else:
            value = item
        if value:
            values.append(str(value))
    return ", ".join(values)


async def ensure_requirements(
    uow: Any, row: Mapping[str, Any]
) -> dict[str, Any]:
    """Return a job dict with current analyzer output, persisting it if stale."""
    job = dict(row)
    title = str(job.get("title") or "")
    description = str(job.get("description_text") or "")
    location = location_text(job)
    workplace = str(job.get("workplace_type") or "unknown")
    expected = analysis_hash_for(title, description, location, workplace)
    existing = job.get("requirements")
    requirements = dict(existing) if isinstance(existing, Mapping) else {}
    if (
        requirements.get("version") == REQUIREMENTS_VERSION
        and requirements.get("analysis_hash") == expected
        and str(job.get("features_version") or "") == FEATURES_VERSION
    ):
        job["requirements"] = requirements
        if str(job.get("requirements_version") or "") != REQUIREMENTS_VERSION:
            # The payload is current but the denormalized version column is
            # blank (written by an older path).  Repair it through the same
            # write the analyzer uses so selection and analysis agree.
            await uow.jobs.update_requirements(
                str(job.get("id")),
                requirements,
                str(requirements.get("analysis_hash") or ""),
                required_skills=[
                    str(value)
                    for value in (requirements.get("required_skills") or [])
                ],
                preferred_skills=[
                    str(value)
                    for value in (requirements.get("preferred_skills") or [])
                ],
                version=REQUIREMENTS_VERSION,
                features=job.get("features"),
            )
            job["requirements_version"] = REQUIREMENTS_VERSION
        return job

    # ``analyze_job`` is a CPU/regex pass.  Ranking touches a bounded window
    # of up to 2,000 rows; doing that synchronously on the event loop starved
    # the IPC reader long enough that status/profile polls timed out under a
    # crawl.  Keep the analysis bounded but off the loop.
    analysis = await run_cpu(
        UI_EXECUTOR,
        analyze_job,
        title,
        description,
        location_text=location,
        workplace_type=workplace,
    )
    # A connector can provide explicit required skills even when the body has
    # no section labels for the analyzer to read.  Do not erase that stronger
    # evidence just because the heuristic returned an empty list.
    required_skills = list(analysis.required_skills) or [
        str(value) for value in (job.get("required_skills") or []) if value
    ]
    preferred_skills = list(analysis.preferred_skills) or [
        str(value) for value in (job.get("preferred_skills") or []) if value
    ]
    payload = analysis.to_dict()
    payload["required_skills"] = required_skills
    payload["preferred_skills"] = preferred_skills
    features = extract_job_features(
        title,
        description,
        seniority=str(job.get("seniority") or "unknown"),
        employment_type=str(job.get("employment_type") or "unknown"),
        workplace_type=workplace,
        source_department=job.get("department"),
    )
    await uow.jobs.update_requirements(
        str(job.get("id")),
        payload,
        analysis.analysis_hash,
        required_skills=required_skills,
        preferred_skills=preferred_skills,
        version=analysis.analysis_version,
        features=features,
    )
    experience = features.get("experience")
    if not isinstance(experience, Mapping):
        experience = {}
    job["requirements"] = payload
    job["requirements_hash"] = analysis.analysis_hash
    job["required_skills"] = required_skills
    job["preferred_skills"] = preferred_skills
    job["features"] = features
    job["features_version"] = str(features.get("version") or "")
    job["department"] = str(features.get("department") or "") or None
    job["job_category"] = str(features.get("category") or "unknown")
    job["job_subcategory"] = str(features.get("subcategory") or "unknown")
    job["experience_min_years"] = experience.get("min_years")
    job["experience_max_years"] = experience.get("max_years")
    job["experience_leeway_years"] = experience.get("leeway_years") or 0.0
    return job


__all__ = ["ensure_requirements", "location_text"]
