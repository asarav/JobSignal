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
    python scripts/eval_quality.py --archive --data-dir <dir>  # this install

``--check`` fails when a core metric falls more than ``TOLERANCE`` below the
committed baseline.  It is a regression gate, not a quality floor.

``--archive`` adds read-only diagnostics from a real data directory: the
archive-wide share of postings with any requirement, the share with at least one
required skill, the stored fit histogram, dimension availability and the stored
reason-code counts.  It never writes to the archive.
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
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.application.config import AppConfig  # noqa: E402
from app.domain.models.matching import ScoringConfig  # noqa: E402
from app.domain.services.calibration import (  # noqa: E402
    apply_curve,
    expected_calibration_error,
    holdout_curve,
)
from app.domain.services.job_requirements import (  # noqa: E402
    _normalizer,
    analyze_job,
)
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
#: ``archive`` is the committed gold taken from real archive records (the
#: baseline and CI gate); ``fixture`` is the small authored corpus.
GOLD_DIRS = {
    "archive": QUALITY_DIR / "archive",
    "fixture": QUALITY_DIR / "fixture",
}
BASELINES = {
    "archive": QUALITY_DIR / "baseline.json",
    "fixture": QUALITY_DIR / "fixture" / "baseline.json",
}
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


def load(name: str, gold: str = "archive") -> dict[str, Any]:
    return json.loads((GOLD_DIRS[gold] / name).read_text(encoding="utf-8"))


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


def recall_at_k(labels: list[int], k: int = 20) -> float:
    """The share of relevant pairs that reach the top ``k``."""
    relevant = sum(1 for label in labels if label > 0)
    if relevant == 0:
        return 0.0
    return sum(1 for label in labels[:k] if label > 0) / relevant


FIT_BUCKETS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0001))


def _bucket(low: float, high: float) -> str:
    return f"{low:.1f}-{min(high, 1.0):.1f}"


def fit_histogram(fits: list[float]) -> dict[str, int]:
    """Count fits per 0.2 bucket, from 0.0-0.2 through 0.8-1.0."""
    histogram = {_bucket(low, high): 0 for low, high in FIT_BUCKETS}
    for fit in fits:
        for low, high in FIT_BUCKETS:
            if low <= fit < high:
                histogram[_bucket(low, high)] += 1
                break
    return histogram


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
    recalls: list[float] = []
    fits: list[float] = []
    calibration_points: list[tuple[float, float]] = []
    relevant_fits: list[float] = []
    outcomes: list[float] = []
    skills_available = 0
    total = 0
    for resume in resumes:
        profile = _profile(resume, skill_idf, token_idf)
        scored = []
        for posting in postings:
            # Unlabelled pairs are unjudged, not negative: scoring them as a
            # zero label would punish every posting outside the labelled set.
            if (resume["id"], posting["id"]) not in labels:
                continue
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
            calibration_points.append(
                (float(result.fit_score), 1.0 if label == 2 else 0.0)
            )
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
        recalls.append(recall_at_k(ordered))
    # Phase 5 gate: learn the fit curve on the sample and score it on the
    # held-out fifth.  A calibrated fit is an observed rate, not a ranking: the
    # order of the pairs is unchanged, so the NDCG above is the heuristic's.
    curve, holdout_ece, save_rate, holdout_n = holdout_curve(calibration_points)
    calibrated = [apply_curve(fit, curve) or 0.0 for fit in fits]
    return {
        "matching_ndcg10": round(statistics.fmean(ndcgs), 6),
        "matching_precision3": round(statistics.fmean(precisions), 6),
        "matching_recall20": round(statistics.fmean(recalls), 6)
        if recalls
        else 0.0,
        "fit_histogram": fit_histogram(fits),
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
        "fit_ece_calibrated": holdout_ece if holdout_ece is not None else 0.0,
        "matching_save_rate_proxy": save_rate if save_rate is not None else 0.0,
        "fit_calibration_points": len(curve),
        "fit_calibration_holdout": holdout_n,
        "fit_histogram_calibrated": fit_histogram(calibrated),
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
    with_required = sum(1 for posting in postings if posting.get("required_skills"))
    return {
        "skill_precision": round(precision, 6),
        "skill_recall": round(recall, 6),
        "skill_f1": round(f1, 6),
        "required_skill_coverage": round(with_required / max(1, len(postings)), 6),
        "cap_reason_counts": {
            "missing_job_skills_fit_cap": len(postings) - with_required
        },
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
    precisions: list[float] = []
    recalls: list[float] = []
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
            precisions.append(precision_at_k(relevance))
            recalls.append(recall_at_k(relevance))
    finally:
        await factory.aclose()
    return {
        "search_mrr10": round(statistics.fmean(reciprocal), 6),
        "search_ndcg10": round(statistics.fmean(ndcgs), 6),
        "search_precision3": round(statistics.fmean(precisions), 6),
        "search_recall20": round(statistics.fmean(recalls), 6),
    }


def evaluate_search(
    postings: list[dict[str, Any]], queries: list[dict[str, Any]]
) -> dict[str, Any]:
    path = Path(tempfile.mkdtemp()) / "quality.sqlite"
    asyncio.run(migrate(path))
    _seed_search_db(path, postings)
    return asyncio.run(_search_metrics(path, queries))


def taxonomy_version() -> str:
    """The taxonomy version the extractor currently resolves aliases with."""
    return str(_normalizer().taxonomy_version())


def evaluate_archive(
    data_dir: Path, *, stored_only: bool = False
) -> dict[str, Any]:
    """Read-only diagnostics from a real install; it never writes there."""
    path = data_dir / AppConfig().paths.db_name
    if not path.exists():
        raise FileNotFoundError(f"no archive database at {path}")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        rows = conn.execute(
            "SELECT requirements_json FROM jobs WHERE requirements_json IS NOT NULL"
        ).fetchall()
        required = 0
        versions: dict[str, dict[str, int]] = {}
        for raw in rows:
            try:
                parsed = json.loads(raw[0] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            version = str(parsed.get("version") or "unknown")
            counts = versions.setdefault(version, {"rows": 0, "with_required": 0})
            counts["rows"] += 1
            if parsed.get("required_skills"):
                counts["with_required"] += 1
                required += 1
        # Every stored posting goes through the current extractor: a mixed
        # analysis version can make the stored figure understate the code.
        # Bulk crawl sources repeat the same ad text, so the description text
        # is extracted once and reused; progress goes to stderr.
        current: int | None = None if stored_only else 0
        seen: dict[str, bool] = {}
        done = 0
        live_rows: list[tuple[Any, Any]] = []
        if not stored_only:
            live_rows = list(
                conn.execute("SELECT title, description_text FROM jobs")
            )
        for title, description in live_rows:
            done += 1
            text = description or ""
            found = seen.get(text)
            if found is None:
                found = bool(analyze_job(title or "", text).required_skills)
                seen[text] = found
            if found:
                current += 1
            if done % 2000 == 0:
                print(
                    f"archive: {done} postings extracted",
                    file=sys.stderr,
                    flush=True,
                )
        keyword_rows = int(
            conn.execute("SELECT COUNT(*) FROM job_keywords").fetchone()[0]
        )
        revisions = int(
            conn.execute(
                "SELECT COUNT(*) FROM job_keyword_revisions"
            ).fetchone()[0]
        )
        current_revisions = int(
            conn.execute(
                "SELECT COUNT(*) FROM job_keyword_revisions "
                "WHERE taxonomy_version = ?",
                (taxonomy_version(),),
            ).fetchone()[0]
        )
        fits = [
            float(row[0])
            for row in conn.execute(
                "SELECT fit_score FROM matching_results WHERE fit_score IS NOT NULL"
            )
        ]
        coverage = [
            float(row[0])
            for row in conn.execute(
                "SELECT dimension_coverage FROM matching_results "
                "WHERE dimension_coverage IS NOT NULL"
            )
        ]
        available = conn.execute(
            "SELECT SUM(available), COUNT(*) FROM matching_dimension_scores"
        ).fetchone()
        reasons = dict(
            conn.execute(
                "SELECT reason_code, COUNT(*) FROM matching_explanations "
                "GROUP BY reason_code ORDER BY reason_code"
            ).fetchall()
        )
    metrics: dict[str, Any] = {
        "archive.postings": total,
        "archive.requirements_share": round(len(rows) / total, 6) if total else 0.0,
        "archive.stored_required_skill_coverage": round(required / total, 6)
        if total
        else 0.0,
        "archive.keyword_revisions": revisions,
        "archive.keyword_rows": keyword_rows,
        "archive.current_keyword_revisions": current_revisions,
        "archive.requirements_versions": versions,
        "archive.matches": len(fits),
        "archive.fit_mean": round(statistics.fmean(fits), 6) if fits else 0.0,
        "archive.fit_histogram": fit_histogram(fits),
        "archive.dimension_coverage": round(statistics.fmean(coverage), 6)
        if coverage
        else 0.0,
        "archive.dimension_available": round((available[0] or 0) / available[1], 6)
        if available[1]
        else 0.0,
        "archive.cap_reason_counts": reasons,
    }
    if current is not None:
        metrics["archive.current_required_skill_coverage"] = (
            round(current / total, 6) if total else 0.0
        )
    return metrics


def run(gold: str = "archive") -> dict[str, Any]:
    postings = load("postings.json", gold)["postings"]
    resumes = load("resumes.json", gold)["resumes"]
    pairs = load("pairs.json", gold)["pairs"]
    queries = load("queries.json", gold)["queries"]
    metrics: dict[str, Any] = {"version": "quality.v2", "gold": gold}
    metrics.update(evaluate_matching(postings, resumes, pairs))
    metrics.update(evaluate_skills(postings))
    metrics.update(evaluate_search(postings, queries))
    return metrics


CORE = (
    "matching_ndcg10",
    "matching_precision3",
    "matching_recall20",
    "fit_ece_calibrated",
    "matching_save_rate_proxy",
    "skill_precision",
    "skill_recall",
    "skill_f1",
    "search_mrr10",
    "search_ndcg10",
    "search_precision3",
    "search_recall20",
)

#: Metrics where a lower value is better, so a regression is an increase.
LOWER_IS_BETTER = frozenset({"fit_ece", "fit_ece_calibrated"})


def check_metrics(
    current: dict[str, Any],
    baseline: dict[str, Any],
    *,
    tolerance: float = TOLERANCE,
) -> list[str]:
    """A regression list: missing metrics and drops beyond ``tolerance``.

    A metric in ``LOWER_IS_BETTER`` regresses when it rises, not when it falls.
    """
    failures: list[str] = []
    for key in CORE:
        if key not in current or key not in baseline:
            failures.append(f"{key}: missing")
            continue
        value = float(current[key])
        base = float(baseline[key])
        if key in LOWER_IS_BETTER:
            if value > base + tolerance:
                failures.append(
                    f"{key}: {value} > baseline {base} + {tolerance}"
                )
        elif value < base - tolerance:
            failures.append(
                f"{key}: {value} < baseline {base} - {tolerance}"
            )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--gold",
        choices=sorted(GOLD_DIRS),
        default="archive",
        help="which committed gold sets to score (default: archive)",
    )
    parser.add_argument("--write-baseline", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument(
        "--stored-only",
        action="store_true",
        help="with --archive: read the stored picture, skip the costly live scan",
    )
    parser.add_argument(
        "--archive",
        action="store_true",
        help="add read-only diagnostics from a real data directory",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="the data directory for --archive (it is only ever opened read-only)",
    )
    args = parser.parse_args()
    if args.archive and args.data_dir is None:
        parser.error("--archive needs --data-dir")
    metrics = run(args.gold)
    if args.archive:
        metrics.update(
        evaluate_archive(args.data_dir, stored_only=args.stored_only)
    )
    baseline_path = BASELINES[args.gold]
    if args.write_baseline:
        baseline_path.write_text(
            json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(metrics, indent=2, sort_keys=True))
        return 0
    if args.check:
        if not baseline_path.exists():
            print(f"missing baseline: {baseline_path}", file=sys.stderr)
            return 1
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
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
