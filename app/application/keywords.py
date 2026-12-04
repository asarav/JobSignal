"""Per-posting keyword persistence and insight maths (M9).

Keywords are extracted once per posting revision and stored append-only, so the
normal evaluation pipeline fills prevalence without anyone pressing a button. The
insight layer only describes what it saw: a sample below the threshold shows its
`n` and hides its rate.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from app.application.requirements import ensure_requirements
from app.domain.models.common import PortError
from app.domain.models.enums import UserSkillStatus
from app.domain.models.job_keyword import (
    JobKeywordRecord,
    JobKeywordRevisionRecord,
)
from app.domain.services.company_resolution import canonical_map
from app.domain.services.job_requirements import REQUIREMENTS_VERSION, analyze_job
from app.domain.services.keyword_phrases import (
    idf_weights,
    noun_phrases,
    phrase_id,
)
from app.domain.services.keywords import KeywordExtractor, normalize_skill_ids

#: Below this many postings a prevalence or coverage row shows its count but no
#: rate, so a handful of postings is never presented as a trend.
MIN_SAMPLE = 10


def revision_hash_for(job: Mapping[str, Any]) -> str:
    content = str(job.get("content_hash") or "")
    if content:
        return content
    payload = "\n".join(
        [
            str(job.get("title") or ""),
            str(job.get("description_text") or ""),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def extraction_text(job: Mapping[str, Any]) -> str:
    parts = [
        str(job.get("title") or ""),
        str(job.get("description_text") or ""),
    ]
    for key in ("required_skills", "preferred_skills"):
        values = job.get(key)
        if isinstance(values, (list, tuple)):
            parts.append(" ".join(str(value) for value in values))
    return "\n".join(part for part in parts if part)


class KeywordPersistenceService:
    def __init__(self, container: Any) -> None:
        self._container = container
        self._extractor = KeywordExtractor()

    async def persist_for_job(
        self,
        uow: Any,
        job: Mapping[str, Any],
        now: datetime,
        *,
        phrase_weights: Mapping[str, float] | None = None,
    ) -> bool:
        """Append a revision when the posting content changed. Idempotent."""
        job_id = str(job.get("id") or "")
        if not job_id:
            return False
        taxonomy_version = self._extractor.normalizer.taxonomy_version()
        content_hash = revision_hash_for(job)
        # A taxonomy upgrade changes the extracted set even when the posting is
        # byte-identical.  The revision identity includes the taxonomy version
        # so the append-only ``UNIQUE(job_id, revision_hash)`` row cannot pin
        # the posting to its old keywords.
        revision_hash = f"{content_hash}:{taxonomy_version}"
        latest = await uow.keywords.latest_revision(job_id)
        if (
            latest is not None
            and str(latest.get("revision_hash")) == revision_hash
            and str(latest.get("taxonomy_version") or "") == taxonomy_version
        ):
            return False
        requirements = job.get("requirements")
        current_requirements = (
            isinstance(requirements, Mapping)
            and str(requirements.get("version") or "") == REQUIREMENTS_VERSION
        )
        ats_rows = (
            requirements.get("ats_keywords")
            if isinstance(requirements, Mapping)
            else None
        )
        importance: dict[str, str] = {}
        mentions: dict[str, int] = {}
        if current_requirements and isinstance(ats_rows, list):
            # Use the stored analysis even when it found no keywords: a skill
            # written in a negated clause must not come back through a second
            # raw-mention pass that does not know about negation.
            for item in ats_rows:
                if not isinstance(item, Mapping):
                    continue
                keyword_id = str(item.get("keyword_id") or "")
                if not keyword_id:
                    continue
                importance[keyword_id] = str(item.get("importance") or "mentioned")
                mentions[keyword_id] = max(1, int(item.get("frequency") or 1))
            found = sorted(importance)
        else:
            analysis = analyze_job(
                str(job.get("title") or ""),
                str(job.get("description_text") or ""),
            )
            importance = {
                item.keyword_id: item.importance for item in analysis.ats_keywords
            }
            mentions = {
                item.keyword_id: item.frequency for item in analysis.ats_keywords
            }
            found = sorted(importance)
        revision = JobKeywordRevisionRecord(
            id=f"jkr_{self._container.ids.new_id()[:16]}",
            job_id=job_id,
            revision_hash=revision_hash,
            taxonomy_version=taxonomy_version,
            extracted_at=now,
            keyword_count=len(found),
        )
        records = [
            JobKeywordRecord(
                id=f"jk_{self._container.ids.new_id()[:16]}",
                job_id=job_id,
                revision_hash=revision_hash,
                keyword_id=keyword_id,
                taxonomy_version=taxonomy_version,
                extracted_at=now,
                mentions=mentions.get(keyword_id, 1),
                importance=importance.get(keyword_id, "mentioned"),
            )
            for keyword_id in found
        ]
        await uow.keywords.add_revision(revision, records)
        # The phrases the taxonomy does not name, weighted by the corpus
        # frequency the batch supplies: Keyword Insights then covers the work a
        # posting itself repeats, not only the skills the taxonomy knows.
        stamped = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        await uow.job_phrases.replace_revision(
            job_id,
            revision_hash,
            [
                {
                    "id": phrase_id(phrase),
                    "phrase": phrase,
                    "mentions": mentions,
                    "score": score,
                    "taxonomy_version": taxonomy_version,
                    "extracted_at": stamped,
                }
                for phrase, mentions, score in noun_phrases(
                    extraction_text(job), weights=phrase_weights, limit=8
                )
            ],
        )
        return True

    async def backfill(self, *, limit: int = 100) -> dict[str, Any]:
        """Re-analyze postings whose analyzer or taxonomy is stale.

        Resumable: each call takes the next batch that is still missing a
        current revision, so an interrupted pass continues next time.  The
        requirements analyzer runs first; the keyword revision then uses that
        analysis, so both columns advance together and no posting is analyzed
        twice in one batch.
        """
        now = self._container.clock.now()
        taxonomy_version = self._extractor.normalizer.taxonomy_version()
        options: dict[str, Any] = {
            "limit": limit,
            "taxonomy_version": taxonomy_version,
            "requirements_version": REQUIREMENTS_VERSION,
        }
        async with self._container.uow_factory() as uow:
            job_ids = list(await uow.keywords.jobs_missing_revisions(**options))
            # The batch is the corpus for the phrases' inverse document
            # frequency: one pass over it replaces an unknown global count.
            batch: list[Mapping[str, Any]] = []
            for job_id in job_ids:
                job = await uow.jobs.get(job_id)
                if job is not None:
                    batch.append(job)
            phrase_weights = idf_weights(
                [extraction_text(job) for job in batch]
            )
            processed = 0
            for job in batch:
                job = await ensure_requirements(uow, job)
                await self.persist_for_job(
                    uow, job, now, phrase_weights=phrase_weights
                )
                processed += 1
            count_options = dict(options)
            count_options["limit"] = 1_000_000
            remaining = len(
                await uow.keywords.jobs_missing_revisions(**count_options)
            )
            await uow.commit()
        return {
            "processed": processed,
            "remaining": remaining,
            "taxonomy_version": taxonomy_version,
            "requirements_version": REQUIREMENTS_VERSION,
        }


def _mention_counts(extractor: KeywordExtractor, text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for keyword_id, _start, _end in extractor.mentions_with_spans(text):
        counts[keyword_id] = counts.get(keyword_id, 0) + 1
    return counts


class KeywordInsightsService:
    def __init__(self, container: Any) -> None:
        self._container = container

    async def _scope_job_ids(
        self, uow: Any, company_id: str | None
    ) -> list[str]:
        if company_id is None:
            return list(await uow.keywords.jobs_with_revisions(limit=5000))
        rows = await uow.company_merges.latest_actions()
        merged = canonical_map(rows)
        children = [key for key, value in merged.items() if value == company_id]
        return list(
            await uow.keywords.jobs_with_revisions(
                company_ids=[company_id, *children], limit=5000
            )
        )

    async def prevalence(
        self,
        *,
        company_id: str | None = None,
        min_sample: int = MIN_SAMPLE,
        limit: int = 50,
    ) -> dict[str, Any]:
        async with self._container.uow_factory() as uow:
            resolved = (
                await self._company_survivor(uow, company_id)
                if company_id
                else None
            )
            job_ids = await self._scope_job_ids(uow, resolved)
            mentions = await uow.keywords.keywords_with_mentions(job_ids)
            revisions = await uow.keywords.latest_revisions_for_jobs(job_ids)
            keyword_rows = await uow.keywords.keyword_rows_for_jobs(job_ids)
            await uow.commit()
        from app.application.intelligence import wilson_interval

        n_jobs = len(job_ids)
        counts: dict[str, int] = {}
        for values in mentions.values():
            for keyword_id in values:
                counts[keyword_id] = counts.get(keyword_id, 0) + 1
        latest_hashes = {
            str(job_id): str(revision.get("revision_hash"))
            for job_id, revision in revisions.items()
        }
        required_jobs: dict[str, set[str]] = {}
        for row in keyword_rows:
            job_id = str(row.get("job_id") or "")
            if latest_hashes.get(job_id) != str(row.get("revision_hash") or ""):
                continue
            if str(row.get("importance") or "mentioned") == "required":
                required_jobs.setdefault(str(row.get("keyword_id") or ""), set()).add(
                    job_id
                )
        rows = []
        for keyword_id, jobs in counts.items():
            if n_jobs > 0:
                low, high = wilson_interval(jobs, n_jobs)
            else:
                low = high = 0.0
            rows.append(
                {
                    "keyword_id": keyword_id,
                    "jobs": jobs,
                    "required_jobs": len(required_jobs.get(keyword_id, set())),
                    "required_prevalence": (
                        round(len(required_jobs.get(keyword_id, set())) / n_jobs, 4)
                        if n_jobs
                        else None
                    ),
                    "n": n_jobs,
                    "prevalence": round(jobs / n_jobs, 4) if n_jobs else None,
                    "interval": [round(low, 4), round(high, 4)],
                    "insufficient": n_jobs < min_sample,
                }
            )
        rows.sort(key=lambda row: (-int(str(row["jobs"])), str(row["keyword_id"])))
        return {
            "scope": "company" if resolved else "global",
            "company_id": resolved,
            "n_jobs": n_jobs,
            "min_sample": min_sample,
            "small_sample": n_jobs < min_sample,
            "keywords": rows[:limit],
            "note": (
                "Prevalence is the share of postings whose latest revision mentions "
                "a keyword. Below the sample threshold the count is shown but the "
                "rate is not a trend."
            ),
        }

    async def trends(
        self,
        *,
        company_id: str | None = None,
        bucket: str = "month",
        periods: int = 12,
        min_sample: int = MIN_SAMPLE,
        limit: int = 8,
        keyword_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Per-period mention counts and coverage from stored keyword history.

        Two batched reads feed the whole response: the latest revision per job and
        the keyword rows for the jobs in scope. No query is issued per keyword or
        per job.
        """
        if bucket not in {"month", "week"}:
            raise PortError(
                "validation.invalid_params",
                "bucket must be 'month' or 'week'",
            )
        async with self._container.uow_factory() as uow:
            resolved = (
                await self._company_survivor(uow, company_id)
                if company_id
                else None
            )
            job_ids = await self._scope_job_ids(uow, resolved)
            revisions = await uow.keywords.latest_revisions_for_jobs(job_ids)
            rows = await uow.keywords.keyword_rows_for_jobs(job_ids)
            await uow.commit()

        latest_hash = {
            str(job_id): str(revision.get("revision_hash"))
            for job_id, revision in revisions.items()
        }
        jobs_by_period: dict[str, set[str]] = {}
        keyword_jobs: dict[tuple[str, str], set[str]] = {}
        keyword_mentions: dict[tuple[str, str], int] = {}
        totals: dict[str, int] = {}
        for row in rows:
            job_id = str(row.get("job_id") or "")
            if latest_hash.get(job_id) != str(row.get("revision_hash")):
                continue
            revision = revisions.get(job_id) or {}
            observed = _parse_iso(revision.get("extracted_at"))
            if observed is None:
                continue
            period = _period_key(observed, bucket)
            keyword_id = str(row.get("keyword_id") or "")
            if not keyword_id:
                continue
            jobs_by_period.setdefault(period, set()).add(job_id)
            keyword_jobs.setdefault((period, keyword_id), set()).add(job_id)
            keyword_mentions[(period, keyword_id)] = keyword_mentions.get(
                (period, keyword_id), 0
            ) + int(row.get("mentions") or 1)
            totals[keyword_id] = totals.get(keyword_id, 0) + 1

        if keyword_ids:
            selected = [str(value) for value in keyword_ids if str(value) in totals]
        else:
            ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
            selected = [keyword_id for keyword_id, _ in ranked[:limit]]

        now = self._container.clock.now()
        timeline = _period_sequence(now, bucket, periods)
        timeline = sorted(set(timeline) | set(jobs_by_period))
        result_rows: list[dict[str, Any]] = []
        for period in timeline:
            period_jobs = jobs_by_period.get(period, set())
            n_jobs = len(period_jobs)
            insufficient = n_jobs < min_sample
            values: list[dict[str, Any]] = []
            for keyword_id in selected:
                jobs = len(keyword_jobs.get((period, keyword_id), set()))
                mentions = keyword_mentions.get((period, keyword_id), 0)
                if n_jobs:
                    low, high = _wilson(jobs, n_jobs)
                    prevalence = round(jobs / n_jobs, 4)
                else:
                    low = high = 0.0
                    prevalence = None
                values.append(
                    {
                        "keyword_id": keyword_id,
                        "jobs": jobs,
                        "mentions": mentions,
                        "prevalence": None if insufficient else prevalence,
                        "interval": (
                            None
                            if insufficient
                            else [round(low, 4), round(high, 4)]
                        ),
                        "insufficient": insufficient,
                    }
                )
            result_rows.append(
                {
                    "period": period,
                    "n_jobs": n_jobs,
                    "insufficient": insufficient,
                    "no_data": n_jobs == 0,
                    "keywords": values,
                }
            )

        return {
            "scope": "company" if resolved else "global",
            "company_id": resolved,
            "bucket": bucket,
            "min_sample": min_sample,
            "keywords": [
                {
                    "keyword_id": keyword_id,
                    "jobs": totals.get(keyword_id, 0),
                }
                for keyword_id in selected
            ],
            "periods": result_rows,
            "n_jobs": len(job_ids),
            "note": (
                "Trends count the postings whose latest stored revision mentions a "
                "keyword in each period. A period below the sample threshold keeps "
                "its counts but no rate, and a period with no postings is shown as "
                "missing evidence, not zero demand."
            ),
        }

    async def coverage(
        self,
        *,
        company_id: str | None = None,
        profile_id: str = "default",
        min_sample: int = MIN_SAMPLE,
        limit: int = 50,
    ) -> dict[str, Any]:
        payload = await self.prevalence(
            company_id=company_id, min_sample=min_sample, limit=limit
        )
        async with self._container.uow_factory() as uow:
            profile = await uow.resumes.get_profile(profile_id)
            version_id = (
                str(profile.get("active_resume_version_id") or "") if profile else ""
            )
            skills: set[str] = set()
            if version_id:
                rows = await uow.resumes.get_skills(version_id)
                skills = {str(row["keyword_id"]) for row in rows}
            overrides = await uow.resumes.get_overrides(profile_id)
            skills.update(normalize_skill_ids(overrides.get("skills_added")))
            for keyword_id, status in (
                await uow.resumes.get_skill_status(profile_id)
            ).items():
                if status == UserSkillStatus.NOT_RELEVANT:
                    skills.discard(keyword_id)
                elif status in {
                    UserSkillStatus.EXTENSIVE_EXPERIENCE,
                    UserSkillStatus.HAVE_EXPERIENCE,
                    UserSkillStatus.LEARNING,
                }:
                    skills.add(keyword_id)
            await uow.commit()
        top = [row for row in payload["keywords"] if isinstance(row, Mapping)]
        covered = [row for row in top if str(row["keyword_id"]) in skills]
        missing = [row for row in top if str(row["keyword_id"]) not in skills]
        required = [row for row in top if int(str(row.get("required_jobs") or 0)) > 0]
        missing_required = [
            row for row in required if str(row["keyword_id"]) not in skills
        ]
        ratio = len(covered) / len(top) if top else None
        return {
            **payload,
            "profile_id": profile_id,
            "candidate_skills": len(skills),
            "covered": covered,
            "missing": missing,
            "required_keywords": required,
            "missing_required": missing_required,
            "coverage_ratio": round(ratio, 4) if ratio is not None else None,
            "note": (
                "Coverage compares the most-mentioned keywords in scope with the "
                "skills on your profile. It is descriptive: a missing skill is not "
                "a requirement."
            ),
        }

    async def _company_survivor(self, uow: Any, company_id: str) -> str:
        rows = await uow.company_merges.latest_actions()
        merged = canonical_map(rows)
        return merged.get(company_id, company_id)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _period_key(moment: datetime, bucket: str) -> str:
    if bucket == "week":
        iso = moment.isocalendar()
        return f"{iso.year:04d}-W{iso.week:02d}"
    return f"{moment.year:04d}-{moment.month:02d}"


def _period_sequence(now: datetime, bucket: str, count: int) -> list[str]:
    """The last ``count`` period keys, oldest first, ending at the current one."""
    count = max(1, int(count))
    keys: list[str] = []
    if bucket == "week":
        day = now.date() - timedelta(days=now.date().weekday())
        for offset in range(count - 1, -1, -1):
            iso = (day - timedelta(days=7 * offset)).isocalendar()
            keys.append(f"{iso.year:04d}-W{iso.week:02d}")
        return keys
    index = now.year * 12 + (now.month - 1)
    for offset in range(count - 1, -1, -1):
        value = index - offset
        keys.append(f"{value // 12:04d}-{value % 12 + 1:02d}")
    return keys


def _wilson(jobs: int, n_jobs: int) -> tuple[float, float]:
    from app.application.intelligence import wilson_interval

    return wilson_interval(jobs, n_jobs)


__all__ = [
    "MIN_SAMPLE",
    "KeywordInsightsService",
    "KeywordPersistenceService",
    "extraction_text",
    "revision_hash_for",
]
