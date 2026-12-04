"""Matching use case (M5)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.application.container import Container
from app.application.requirements import ensure_requirements, location_text
from app.application.role_gate import load_role_families, role_tier
from app.domain.models.fit_weight import FitWeightVersionRecord
from app.domain.models.matching import ScoringConfig
from app.domain.services.keywords import normalize_skill_ids
from app.domain.services.location_prefs import job_in_area
from app.domain.services.matching import (
    DEFAULT_WEIGHTS,
    CompensationStrategy,
    ExperienceSeniorityStrategy,
    FreshnessStrategy,
    LocationWorkplaceStrategy,
    ResponsibilitiesStrategy,
    SkillsResumeStrategy,
    WeightedScoringModel,
    normalize_weights,
    required_skill_coverage,
    skill_idf_weights,
    token_idf_weights,
)
from app.domain.services.role_family import (
    capped_fit,
    role_verdict,
)

_STRATEGIES = [
    SkillsResumeStrategy(),
    ExperienceSeniorityStrategy(),
    ResponsibilitiesStrategy(),
    LocationWorkplaceStrategy(),
    CompensationStrategy(),
    FreshnessStrategy(),
]
_MODEL = WeightedScoringModel()

#: Jobs one unbounded run scores, newest first.  The corpus can be much larger;
#: the summary reports the truncation instead of implying full coverage.
MATCHING_JOB_WINDOW = 2_000

#: Lexical IDF is calibrated against the postings a candidate is actually
#: competing against, not the whole archive. The 90-day window and a bounded
#: sample keep the description scan cheap;
#: reading thousands of full descriptions took seconds per run.
RECENT_LEXICAL_WINDOW_DAYS = 90
RECENT_LEXICAL_TEXT_LIMIT = 200

#: Jobs scored between commits.  A whole run in one transaction held the
#: SQLite write lock long enough that a concurrent crawl gave up
#: (``database is locked``); scoring is idempotent per ``input_hash``, so a
#: partial run is safe to resume.
MATCHING_COMMIT_EVERY = 25

#: CPU-bound scoring runs off the event loop (spec §17.2), bounded to the
#: machine's cores minus one so the worker still serves IPC. Keep at least two
#: workers even on a small machine: one background evaluation must not occupy
#: the only scoring thread while a user-initiated ranked refresh is waiting.
_CPU_POOL = ThreadPoolExecutor(
    max_workers=max(2, min(4, (os.cpu_count() or 2) - 1)),
    thread_name_prefix="matching-cpu",
)


def _evaluate(
    profile: Any, job: Mapping[str, Any], cfg: Any
) -> Any:
    return _MODEL.evaluate(profile, job, None, _STRATEGIES, cfg)


class MatchingUseCase:
    def __init__(self, container: Container) -> None:
        self._container = container

    async def run(
        self, profile_id: str = "default", job_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Score jobs and return the per-job results."""
        results, _summary = await self.run_with_summary(profile_id, job_ids)
        return results

    async def run_with_summary(
        self,
        profile_id: str = "default",
        job_ids: list[str] | None = None,
        *,
        full_corpus: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Score jobs and report what was considered.

        An empty or omitted ``job_ids`` means "everything collected": the UI
        sends an empty list for its Recompute button, and an empty list must
        never be read as an explicit empty target set.

        ``full_corpus`` turns one window into one page of a full pass: it pages
        through the rest of the eligible corpus and rescores every posting, so a
        recompute after an extractor change covers the whole archive instead of
        the newest window and the summary reports ``truncated: False``.
        """
        explicit = [str(job_id) for job_id in (job_ids or []) if job_id]
        async with self._container.uow_factory() as uow:
            profile = await uow.resumes.get_profile(profile_id)
            version_id = str(profile.get("active_resume_version_id") or "") if profile else ""
            version = await uow.resumes.get_version(version_id) if version_id else None
            parsed = _parsed_json(version.get("parsed_json") if version else None)
            skills: list[str] = []
            skill_evidence: dict[str, str] = {}
            if version_id:
                rows = await uow.resumes.get_skills(version_id)
                skills = [str(row["keyword_id"]) for row in rows]
                skill_evidence = {str(row["keyword_id"]): str(row["evidence"]) for row in rows}
            overrides = await uow.resumes.get_overrides(profile_id)
            statuses = await uow.resumes.get_skill_status(profile_id)
            for key in normalize_skill_ids(overrides.get("skills_added")):
                if key not in skill_evidence:
                    skills.append(key)
                    skill_evidence[key] = "explicit"
            years = overrides.get("years_experience_total")
            preferences = overrides.get("preferences")
            if not isinstance(preferences, dict):
                preferences = overrides
            titles = _titles(overrides, parsed)
            # Skills every posting asks for should not carry the same weight as
            # a rare, discriminating one. Derive IDF from the stored corpus once
            # per run; no hardcoded vocabulary.
            corpus_total = await uow.jobs.count()
            skill_idf = skill_idf_weights(
                await uow.jobs.skill_document_frequencies(), corpus_total
            )
            cand = SimpleNamespace(
                skills=skills,
                skill_evidence=skill_evidence,
                skill_status=dict(statuses),
                years_experience_total=years,
                resume_text=str(parsed.get("text") or ""),
                titles=titles,
                preferences=preferences,
                skill_idf=skill_idf,
                token_idf={},
            )
            weights = normalize_weights(
                dict(await uow.matches.get_weights(profile_id) or DEFAULT_WEIGHTS)
            )
            profile_hash = _profile_hash(version, overrides, statuses, skills)
            cfg = ScoringConfig(
                model_id=_MODEL.id, model_version=_MODEL.version, weights=weights
            )

            # One stable page order for explicit, windowed and full runs:
            # newest ``last_seen_at`` first.  Scoring writes only matching
            # rows, so paging with an offset never skips a posting.
            pages: list[list[Mapping[str, object]]]
            if explicit:
                jobs = []
                for job_id in explicit:
                    job = await uow.jobs.get(job_id)
                    if job:
                        jobs.append(job)
                pages = [jobs]
                available = len(jobs)
                truncated = False
            elif full_corpus:
                # The window bounds one page, not how much exists; the loop
                # stops on an empty page, so the remainder is paged instead
                # of being reported as truncated.
                pages = []
                offset = 0
                while True:
                    page = list(
                        await uow.jobs.list(
                            limit=MATCHING_JOB_WINDOW, offset=offset
                        )
                    )
                    if not page:
                        break
                    pages.append(page)
                    offset += len(page)
                available = corpus_total
                truncated = False
            else:
                pages = [list(await uow.jobs.list(limit=MATCHING_JOB_WINDOW))]
                available = corpus_total
                truncated = available > len(pages[0])

            # One stable pool for explicit and windowed runs: a per-batch
            # sample would make the same job score differently depending on
            # which batch happened to include it.
            lexical_pool = await uow.jobs.recent_description_texts(
                since=datetime.now(UTC)
                - timedelta(days=RECENT_LEXICAL_WINDOW_DAYS),
                limit=RECENT_LEXICAL_TEXT_LIMIT,
            )
            cand.token_idf = token_idf_weights(lexical_pool)

            results: list[dict[str, Any]] = []
            scored = 0
            reused = 0
            considered = 0
            loop = asyncio.get_running_loop()
            for page in pages:
                for job in page:
                    considered += 1
                    if considered % 200 == 0:
                        print(
                            f"matching: {considered}/{available} scored",
                            file=sys.stderr,
                            flush=True,
                        )
                    job_dict = await ensure_requirements(uow, job)
                    job_id = str(job_dict.get("id"))
                    input_hash = _input_hash(job_dict, profile_hash, weights)
                    # A full recompute rescores every eligible posting: a
                    # reuse here would keep serving rows computed by the
                    # extractor the caller is recomputing for.
                    if not full_corpus:
                        existing = await uow.matches.find_result(
                            profile_id, job_id, input_hash
                        )
                        if existing is not None:
                            results.append(_summary(existing, reused=True))
                            reused += 1
                            continue
                    match = await loop.run_in_executor(
                        _CPU_POOL, _evaluate, cand, job_dict, cfg
                    )
                    await uow.matches.delete_results(profile_id, job_id)
                    result_id = f"mr_{uuid.uuid4().hex[:12]}"
                    dimensions = [
                        {
                            "dimension": dimension.dimension,
                            "strategy_id": dimension.strategy_id,
                            "strategy_version": dimension.strategy_version,
                            "score": dimension.score,
                            "available": dimension.available,
                            "weight": weights.get(dimension.dimension, dimension.weight),
                            "details": {
                                "summary": dimension.explanation.summary
                                if dimension.explanation
                                else "",
                                "reasons": [
                                    reason.message for reason in dimension.explanation.reasons
                                ]
                                if dimension.explanation
                                else [],
                            },
                        }
                        for dimension in match.dimensions
                    ]
                    explanations = _explanations(match.dimensions)
                    await uow.matches.save_result(
                        result_id,
                        job_id,
                        profile_id,
                        version_id or None,
                        match.model_id,
                        match.model_version,
                        dict(match.weights),
                        input_hash,
                        match.fit_score,
                        match.dimension_coverage,
                        dimensions,
                        match.evaluated_at.isoformat() if match.evaluated_at else "",
                        explanations=explanations,
                    )
                    results.append(
                        {
                            "result_id": result_id,
                            "job_id": job_id,
                            "fit_score": match.fit_score,
                            "dimension_coverage": match.dimension_coverage,
                            "reused": False,
                        }
                    )
                    scored += 1
                    if considered % MATCHING_COMMIT_EVERY == 0:
                        # Release the write lock between chunks.
                        await uow.commit()
            await uow.commit()
            summary = {
                "available_jobs": available,
                "considered": considered,
                "scored": scored,
                "reused": reused,
                "truncated": truncated,
            }
        return results, summary

    async def get_results(
        self,
        profile_id: str = "default",
        limit: int = 50,
        *,
        include_out_of_area: bool = False,
        include_missing_skills: bool = False,
    ) -> dict[str, Any]:
        async with self._container.uow_factory() as uow:
            # Read past the page so that hiding an unrelated role does not
            # silently shorten the list: the page is filled after the gate.
            fetch_limit = max(limit, min(500, limit * 5))
            rows = await uow.matches.list_results(profile_id, limit=fetch_limit)
            # One read per relation for the whole page: a per-row lookup scanned
            # every dimension row in the archive once per result, which made a
            # refresh of the Matches tab take tens of seconds.
            result_ids = [str(row.get("id")) for row in rows]
            dimensions_by_result: dict[str, list[dict[str, Any]]] = {}
            for dimension in await uow.matches.dimensions_for_results(result_ids):
                dimensions_by_result.setdefault(
                    str(dimension.get("matching_result_id")), []
                ).append(dict(dimension))
            explanations_by_result: dict[str, list[dict[str, Any]]] = {}
            for explanation in await uow.matches.explanations_for_results(result_ids):
                explanations_by_result.setdefault(
                    str(explanation.get("matching_result_id")), []
                ).append(dict(explanation))
            stored_weights = await uow.matches.get_weights(profile_id)
            weights = normalize_weights(dict(stored_weights or DEFAULT_WEIGHTS))
            overrides = await uow.resumes.get_overrides(profile_id)
            preferences = overrides.get("preferences")
            if not isinstance(preferences, dict):
                preferences = dict(overrides)
            profile = await uow.resumes.get_profile(profile_id)
            version_id = (
                str(profile.get("active_resume_version_id") or "") if profile else ""
            )
            # The same role-family rule the ranking applies: an unrelated title
            # is not a match, an adjacent one is capped below the own family.
            role_families = await load_role_families(uow, profile_id)
            skills = [
                str(row["keyword_id"])
                for row in await uow.resumes.get_skills(version_id)
            ] if version_id else []
            statuses = await uow.resumes.get_skill_status(profile_id)
            for key in normalize_skill_ids(overrides.get("skills_added")):
                if key not in skills:
                    skills.append(key)
            candidate = SimpleNamespace(skills=skills, skill_status=dict(statuses))
            saved_states = await uow.job_user_state.get_many(
                [str(row.get("job_id")) for row in rows]
            )
            results: list[dict[str, Any]] = []
            hidden_out_of_area = 0
            hidden_missing_skills = 0
            hidden_unrelated_roles = 0
            tiers: dict[str, float] = {}
            for row in rows:
                result = dict(row)
                result_id = str(result["id"])
                result["result_id"] = result_id
                result["weights"] = _json(result.pop("weights_json", None), {})
                result["dimensions"] = [
                    _dimension_row(dimension)
                    for dimension in dimensions_by_result.get(result_id, [])
                ]
                result["explanations"] = [
                    _explanation_row(explanation)
                    for explanation in explanations_by_result.get(result_id, [])
                ]
                job = await uow.jobs.get(str(result.get("job_id")))
                if job is None:
                    continue
                role = role_verdict(job.get("title"), role_families)
                if role.unrelated:
                    hidden_unrelated_roles += 1
                    continue
                tiers[str(result.get("job_id"))] = role_tier(str(job.get("title")), role_families)
                raw_fit = result.get("fit_score")
                result["fit_score"] = capped_fit(
                    float(raw_fit) if isinstance(raw_fit, (int, float)) else None,
                    role,
                )
                job = await ensure_requirements(uow, job)
                requirements = job.get("requirements")
                requirements = requirements if isinstance(requirements, dict) else {}
                coverage, missing = required_skill_coverage(
                    candidate, job.get("required_skills") or []
                )
                scope = requirements.get("location_scope")
                scope = scope if isinstance(scope, dict) else {}
                verdict = job_in_area(
                    location_text(job),
                    str(job.get("workplace_type") or "unknown"),
                    preferences,
                    requirements,
                )
                if verdict is False:
                    hidden_out_of_area += 1
                    if not include_out_of_area:
                        continue
                if coverage is not None and coverage < 0.5:
                    if not include_missing_skills:
                        hidden_missing_skills += 1
                        continue
                result.update(
                    {
                        "job_title": result.get("job_title") or job.get("title"),
                        "job_url": result.get("job_url")
                        or job.get("canonical_url"),
                        "location_text": location_text(job),
                        "workplace_type": job.get("workplace_type") or "unknown",
                        "required_skills": list(job.get("required_skills") or []),
                        "preferred_skills": list(job.get("preferred_skills") or []),
                        "missing_required_skills": missing,
                        "required_skill_coverage": coverage,
                        "location_scope": scope,
                        "saved": saved_states.get(str(result.get("job_id"))) == "saved",
                        "outside_area": verdict is False,
                        "hidden_for_missing_skills": (
                            coverage is not None and coverage < 0.5
                        ),
                    }
                )
                results.append(result)
            # The stored order is by uncapped fit; re-sort once the role ceiling
            # has been applied so an adjacent role cannot lead the tab.
            results.sort(
                key=lambda row: (
                    tiers.get(str(row.get("job_id")), 1),
                    -(row.get("fit_score") or -1.0),
                    -(row.get("dimension_coverage") or 0.0),
                    str(row.get("job_title") or ""),
                )
            )
            del results[limit:]
            await uow.commit()
        return {
            "results": results,
            "weights": weights,
            "hidden_out_of_area": hidden_out_of_area,
            "hidden_missing_skills": hidden_missing_skills,
            "hidden_unrelated_roles": hidden_unrelated_roles,
            # The Matches tab keeps unclassifiable scored rows for inspection,
            # so it never withholds them.
            "hidden_unclassifiable_roles": 0,
        }

    async def update_weights(
        self, profile_id: str, weights: dict[str, Any]
    ) -> dict[str, float]:
        normalized = normalize_weights(weights)
        async with self._container.uow_factory() as uow:
            stored = await uow.matches.get_weights(profile_id)
            previous = normalize_weights(dict(stored or DEFAULT_WEIGHTS))
            await uow.weight_versions.add(
                FitWeightVersionRecord(
                    id=f"fwt_{uuid.uuid4().hex[:16]}",
                    profile_id=profile_id,
                    weights=normalized,
                    previous_weights=previous if stored else None,
                    source="manual",
                    created_by="user",
                    created_at=self._container.clock.now(),
                    evidence={},
                )
            )
            await uow.matches.set_weights(profile_id, normalized)
            await uow.commit()
        return normalized


def _profile_hash(
    version: Mapping[str, Any] | None,
    overrides: Mapping[str, Any],
    statuses: Mapping[str, str],
    skills: list[str],
) -> str:
    payload = {
        "resume_version_id": version.get("id") if version else None,
        "text_hash": version.get("text_hash") if version else None,
        "overrides": overrides,
        "skill_status": statuses,
        "skills": sorted(skills),
    }
    return _hash(payload)


def _input_hash(
    job: dict[str, Any], profile_hash: str, weights: dict[str, float]
) -> str:
    snapshot = job.get("content_hash") or _hash(
        {
            "title": job.get("title"),
            "description": job.get("description_text"),
            "posted_at": job.get("posted_at"),
            "fetched_at": job.get("fetched_at"),
        }
    )
    # The extracted requirement set decides the fit and the missing-skills cap,
    # so an analyzer or taxonomy upgrade must invalidate the stored result too.
    # The raw content hash alone would keep a stale row "current" forever and
    # reuse would silently serve a match computed from an older extraction.
    requirements = job.get("requirements")
    requirements = requirements if isinstance(requirements, Mapping) else {}
    analysis = {
        "version": requirements.get("version"),
        "analysis_hash": requirements.get("analysis_hash"),
        "required": sorted(requirements.get("required_skills") or []),
        "preferred": sorted(requirements.get("preferred_skills") or []),
    }
    return _hash(
        {
            "model": _MODEL.id,
            "model_version": _MODEL.version,
            "weights": weights,
            "profile": profile_hash,
            "job": snapshot,
            "analysis": analysis,
        }
    )


def _hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parsed_json(value: object) -> dict[str, Any]:
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json(value: object, fallback: Any) -> Any:
    if isinstance(value, str) and value:
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return fallback


def _titles(overrides: Mapping[str, Any], parsed: dict[str, Any]) -> list[str]:
    explicit = overrides.get("titles")
    if isinstance(explicit, list):
        return [str(title) for title in explicit]
    titles: list[str] = []
    for source in (overrides.get("experience"), parsed.get("experience")):
        if isinstance(source, list):
            for entry in source:
                if isinstance(entry, dict) and entry.get("title"):
                    titles.append(str(entry["title"]))
    return titles


def _explanations(dimensions: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for dimension in dimensions:
        if not dimension.available:
            rows.append(
                {
                    "reason_code": "dimension.unavailable",
                    "message": f"{dimension.dimension}: no data, excluded from the fit score",
                    "evidence": [],
                }
            )
        explanation = dimension.explanation
        if explanation is None:
            continue
        for reason in explanation.reasons:
            code = reason.code if "." in reason.code else f"{dimension.dimension}.{reason.code}"
            rows.append(
                {"reason_code": code, "message": reason.message, "evidence": []}
            )
    return rows


def _summary(row: Any, *, reused: bool) -> dict[str, Any]:
    data = dict(row)
    return {
        "result_id": data.get("id"),
        "job_id": data.get("job_id"),
        "fit_score": data.get("fit_score"),
        "dimension_coverage": data.get("dimension_coverage"),
        "reused": reused,
    }


def _dimension_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["available"] = bool(data.get("available"))
    data["details"] = _json(data.pop("details_json", None), {})
    return data


def _explanation_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["evidence"] = _json(data.pop("evidence_json", None), [])
    return {
        "reason_code": data.get("reason_code"),
        "message": data.get("message"),
        "evidence": data.get("evidence"),
    }
