#!/usr/bin/env python
"""Offline accuracy harness for matching, skill extraction and search.

The corpus in ``benchmarks/quality`` is hand-labelled: each posting lists the
skills a human reads as required/preferred, each resume is a realistic profile,
and relevance pairs are derived from those skill labels.  Everything runs on a
temporary SQLite database, so CI can measure accuracy without the network or a
user's data directory.

Usage::

    python scripts/eval_quality.py                # print the metrics
    python scripts/eval_quality.py --write-baseline
    python scripts/eval_quality.py --check        # regression gate

``--check`` fails when a core metric falls more than ``TOLERANCE`` below the
committed baseline.  It is a regression gate, not a quality floor.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sqlite3
import statistics
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.models.matching import ScoringConfig  # noqa: E402
from app.domain.services.calibration import expected_calibration_error  # noqa: E402
from app.domain.services.job_requirements import analyze_job  # noqa: E402
from app.domain.services.matching import (  # noqa: E402
    CompensationStrategy,
    ExperienceSeniorityStrategy,
    FreshnessStrategy,
    LocationWorkplaceStrategy,
    ResponsibilitiesStrategy,
    SkillsResumeStrategy,
    WeightedScoringModel,
    skill_idf_weights,
    token_idf_weights,
)
from app.infrastructure.persistence.sqlite.migrator import migrate  # noqa: E402
from app.infrastructure.persistence.sqlite.uow import SqliteUnitOfWorkFactory  # noqa: E402

QUALITY_DIR = ROOT / "benchmarks" / "quality"
BASELINE_PATH = QUALITY_DIR / "baseline.json"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
TOLERANCE = 0.02

STRATEGIES = [
    SkillsResumeStrategy(),
    ExperienceSeniorityStrategy(),
    ResponsibilitiesStrategy(),
    LocationWorkplaceStrategy(),
    CompensationStrategy(),
    FreshnessStrategy(),
]
MODEL = WeightedScoringModel()
CONFIG = ScoringConfig(model_id="fit.weighted_v1", model_version="eval", weights={})


def load(name: str) -> dict[str, Any]:
    return json.loads((QUALITY_DIR / name).read_text(encoding="utf-8"))


def ndcg_at_k(labels: list[int], k: int = 10) -> float:
    """Graded NDCG with gain ``2**label - 1``."""
    scores = labels[:k]
    if not scores:
        return 0.0

    def dcg(values: list[int]) -> float:
        return sum(
            ((2**value) - 1) / math.log2(index + 2)
            for index, value in enumerate(values)
        )

    ideal = sorted(labels, reverse=True)[:k]
    best = dcg(ideal)
    return dcg(scores) / best if best > 0 else 0.0


def precision_at_k(labels: list[int], k: int = 3) -> float:
    top = labels[:k]
    if not top:
        return 0.0
    return sum(1 for value in top if value > 0) / len(top)


def mrr_at_k(relevance: list[int], k: int = 10) -> float:
    for index, value in enumerate(relevance[:k]):
        if value > 0:
            return 1.0 / (index + 1)
    return 0.0


def prf(predicted: set[str], truth: set[str]) -> tuple[int, int, int]:
    """(true positives, predicted, actual) for micro aggregation."""
    return len(predicted & truth), len(predicted), len(truth)


def _job_dict(posting: dict[str, Any]) -> dict[str, Any]:
    posted = NOW - timedelta(days=int(posting.get("posted_days_ago") or 0))
    return {
        "title": posting["title"],
        "description_text": posting["description"],
        "required_skills": list(posting.get("required_skills") or []),
        "preferred_skills": list(posting.get("preferred_skills") or []),
        "seniority": posting.get("seniority") or "mid",
        "locations": [{"name": posting.get("location") or ""}],
        "workplace_type": posting.get("workplace_type") or "unknown",
        "salary": None,
        "posted_at": posted.isoformat(),
        "requirements": None,
    }


def _profile(resume: dict[str, Any], skill_idf: dict[str, float], token_idf: dict[str, float]):
    return SimpleNamespace(
        skills=list(resume.get("skills") or []),
        skill_evidence={},
        skill_status={},
        resume_text=resume.get("text") or "",
        titles=list(resume.get("titles") or []),
        years_experience_total=resume.get("years"),
        preferences=dict(resume.get("preferences") or {}),
        skill_idf=skill_idf,
        token_idf=token_idf,
    )


def evaluate_matching(
    postings: list[dict[str, Any]],
    resumes: list[dict[str, Any]],
    pairs: list[dict[str, Any]],
) -> dict[str, Any]:
    labels = {(pair["resume_id"], pair["job_id"]): int(pair["label"]) for pair in pairs}
    frequencies: dict[str, int] = {}
    documents = 0
    for posting in postings:
        skills = set(posting.get("required_skills") or []) | set(
            posting.get("preferred_skills") or []
        )
        if skills:
            documents += 1
        for skill in skills:
            frequencies[skill] = frequencies.get(skill, 0) + 1
    skill_idf = skill_idf_weights(frequencies, documents)
    token_idf = token_idf_weights([posting["description"] for posting in postings])

    ndcgs: list[float] = []
    precisions: list[float] = []
    fits: list[float] = []
    relevant_fits: list[float] = []
    outcomes: list[float] = []
    skills_available = 0
    total = 0
    for resume in resumes:
        profile = _profile(resume, skill_idf, token_idf)
        scored = []
        for posting in postings:
            result = MODEL.evaluate(
                profile,
                _job_dict(posting),
                profile.preferences,
                STRATEGIES,
                CONFIG,
            )
            label = labels.get((resume["id"], posting["id"]), 0)
            scored.append((float(result.fit_score), label, result))
            fits.append(float(result.fit_score))
            if label == 2:
                relevant_fits.append(float(result.fit_score))
            outcomes.append(1.0 if label == 2 else 0.0)
            total += 1
            if any(
                dimension.dimension == "skills_resume" and dimension.available
                for dimension in result.dimensions
            ):
                skills_available += 1
        scored.sort(key=lambda item: -item[0])
        ordered = [label for _fit, label, _result in scored]
        ndcgs.append(ndcg_at_k(ordered))
        precisions.append(precision_at_k(ordered))
    return {
        "matching_ndcg10": round(statistics.fmean(ndcgs), 6),
        "matching_precision3": round(statistics.fmean(precisions), 6),
        # The cap shares describe the postings the labels call relevant; a
        # cross-role pair is capped by the role gate on purpose.
        "relevant_fit_mean": round(statistics.fmean(relevant_fits), 6)
        if relevant_fits
        else 0.0,
        "relevant_fit_median": round(statistics.median(relevant_fits), 6)
        if relevant_fits
        else 0.0,
        "relevant_at_or_below_035": round(
            sum(1 for fit in relevant_fits if fit <= 0.3501) / max(1, len(relevant_fits)),
            6,
        ),
        "relevant_at_or_below_040": round(
            sum(1 for fit in relevant_fits if fit <= 0.4001) / max(1, len(relevant_fits)),
            6,
        ),
        "skills_dimension_available": round(skills_available / total, 6),
        "fit_ece": expected_calibration_error(fits, outcomes) or 0.0,
        "pairs": total,
    }


def evaluate_skills(postings: list[dict[str, Any]]) -> dict[str, Any]:
    tp = predicted = actual = 0
    for posting in postings:
        analysis = analyze_job(posting["title"], posting["description"])
        found = set(analysis.required_skills) | set(analysis.preferred_skills)
        truth = set(posting.get("required_skills") or []) | set(
            posting.get("preferred_skills") or []
        )
        hit, got, want = prf(found, truth)
        tp += hit
        predicted += got
        actual += want
    precision = tp / predicted if predicted else 0.0
    recall = tp / actual if actual else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "skill_precision": round(precision, 6),
        "skill_recall": round(recall, 6),
        "skill_f1": round(f1, 6),
    }


_SOURCE_INSERT = (
    "INSERT INTO sources(id, url, kind, created_at, updated_at) "
    "VALUES ('eval_source', 'https://eval.test', 'eval', ?, ?)"
)
_COMPANY_INSERT = (
    "INSERT INTO companies(id, canonical_name, normalized_name, created_at) "
    "VALUES (?, ?, ?, ?)"
)
_JOB_INSERT = """
INSERT INTO jobs(id, company_id, title, normalized_title, description_text,
  source_id, canonical_url, posted_at, first_seen_at, last_seen_at,
  fetched_at, created_at, updated_at, requirements_json)
VALUES (?, ?, ?, ?, ?, 'eval_source', ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _seed_search_db(path: Path, postings: list[dict[str, Any]]) -> None:
    stamp = NOW.isoformat()
    with sqlite3.connect(path) as conn:
        conn.execute(_SOURCE_INSERT, (stamp, stamp))
        companies: dict[str, str] = {}
        for posting in postings:
            companies.setdefault(
                posting["company"],
                f"co_{posting['company'].lower().replace(' ', '_')}",
            )
        for name, company_id in companies.items():
            conn.execute(_COMPANY_INSERT, (company_id, name, name.lower(), stamp))
        for posting in postings:
            company_id = f"co_{posting['company'].lower().replace(' ', '_')}"
            posted = (NOW - timedelta(days=int(posting.get("posted_days_ago") or 0))).isoformat()
            conn.execute(
                _JOB_INSERT,
                (
                    posting["id"],
                    company_id,
                    posting["title"],
                    posting["title"].lower(),
                    posting["description"],
                    f"https://eval.test/{posting['id']}",
                    posted,
                    posted,
                    posted,
                    posted,
                    stamp,
                    stamp,
                    json.dumps(
                        {
                            "required_skills": posting.get("required_skills") or [],
                            "preferred_skills": posting.get("preferred_skills") or [],
                        }
                    ),
                ),
            )
        conn.commit()


async def _search_metrics(path: Path, queries: list[dict[str, Any]]) -> dict[str, Any]:
    factory = SqliteUnitOfWorkFactory(db_path=path, clock_now=lambda: NOW)
    reciprocal: list[float] = []
    ndcgs: list[float] = []
    try:
        for item in queries:
            expected = set(item.get("expected") or [])
            async with factory() as uow:
                rows = await uow.jobs.search(str(item["query"]), limit=10)
                await uow.commit()
            ordered = [str(row["id"]) for row in rows]
            relevance = [1 if job_id in expected else 0 for job_id in ordered]
            reciprocal.append(mrr_at_k(relevance))
            ndcgs.append(ndcg_at_k(relevance))
    finally:
        await factory.aclose()
    return {
        "search_mrr10": round(statistics.fmean(reciprocal), 6),
        "search_ndcg10": round(statistics.fmean(ndcgs), 6),
    }


def evaluate_search(
    postings: list[dict[str, Any]], queries: list[dict[str, Any]]
) -> dict[str, Any]:
    path = Path(tempfile.mkdtemp()) / "quality.sqlite"
    asyncio.run(migrate(path))
    _seed_search_db(path, postings)
    return asyncio.run(_search_metrics(path, queries))


def run() -> dict[str, Any]:
    postings = load("postings.json")["postings"]
    resumes = load("resumes.json")["resumes"]
    pairs = load("pairs.json")["pairs"]
    queries = load("queries.json")["queries"]
    metrics: dict[str, Any] = {"version": "quality.v1"}
    metrics.update(evaluate_matching(postings, resumes, pairs))
    metrics.update(evaluate_skills(postings))
    metrics.update(evaluate_search(postings, queries))
    return metrics


CORE = (
    "matching_ndcg10",
    "matching_precision3",
    "skill_f1",
    "search_mrr10",
    "search_ndcg10",
)


def check_metrics(
    current: dict[str, Any],
    baseline: dict[str, Any],
    *,
    tolerance: float = TOLERANCE,
) -> list[str]:
    """A regression list: missing metrics and drops beyond ``tolerance``."""
    return [
        f"{key}: {current.get(key)} < baseline {baseline[key]} - {tolerance}"
        for key in CORE
        if key not in current
        or key not in baseline
        or float(current[key]) < float(baseline[key]) - tolerance
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-baseline", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    metrics = run()
    if args.write_baseline:
        BASELINE_PATH.write_text(
            json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(metrics, indent=2, sort_keys=True))
        return 0
    if args.check:
        if not BASELINE_PATH.exists():
            print(f"missing baseline: {BASELINE_PATH}", file=sys.stderr)
            return 1
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        failures = check_metrics(metrics, baseline)
        if failures:
            print("\n".join(failures), file=sys.stderr)
            return 1
        print("quality check passed")
        return 0
    print(json.dumps(metrics, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
