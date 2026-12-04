"""The accuracy harness is only useful if its gold corpora are consistent."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import eval_quality  # noqa: E402


def _gold(name: str, gold: str) -> dict:
    return eval_quality.load(name, gold)


def _taxonomy_ids() -> set[str]:
    taxonomy = json.loads(
        (ROOT / "data" / "taxonomy" / "v2.json").read_text(encoding="utf-8")
    )
    return {skill["id"] for skill in taxonomy["skills"]}


def _check_common(
    postings: list[dict],
    resumes: list[dict],
    pairs: list[dict],
    queries: list[dict],
) -> None:
    ids = _taxonomy_ids()
    posting_ids = {posting["id"] for posting in postings}
    resume_ids = {resume["id"] for resume in resumes}
    assert len(posting_ids) == len(postings)
    assert len(resume_ids) == len(resumes)
    assert len(pairs) == 200
    assert len(queries) == 40

    for posting in postings:
        assert posting["description"].strip()
        for skill in posting["required_skills"] + posting["preferred_skills"]:
            assert skill in ids, (posting["id"], skill)

    for pair in pairs:
        assert pair["job_id"] in posting_ids
        assert pair["resume_id"] in resume_ids
        assert pair["label"] in {0, 1, 2}

    by_id = {posting["id"]: posting for posting in postings}
    for query in queries:
        assert query["query"].strip()
        assert query["expected"], query["query"]
        term = query["query"].strip('"').lower()
        for job_id in query["expected"]:
            assert job_id in posting_ids
            # Relevance must be visible in the posting text, not inferred from
            # what the current search engine happens to return.
            posting = by_id[job_id]
            haystack = " ".join(
                [posting["title"], posting["company"], posting["description"]]
            ).lower()
            assert term in haystack, (query["query"], job_id)


def test_fixture_gold_stays_internally_consistent() -> None:
    _check_common(
        _gold("postings.json", "fixture")["postings"],
        _gold("resumes.json", "fixture")["resumes"],
        _gold("pairs.json", "fixture")["pairs"],
        _gold("queries.json", "fixture")["queries"],
    )


def test_archive_gold_is_traceable_and_consistent() -> None:
    postings = _gold("postings.json", "archive")["postings"]
    resumes = _gold("resumes.json", "archive")["resumes"]
    pairs = _gold("pairs.json", "archive")["pairs"]
    queries = _gold("queries.json", "archive")["queries"]
    assert 90 <= len(postings) <= 120
    assert len(resumes) == 2
    _check_common(postings, resumes, pairs, queries)

    row_ids = [posting["source"]["rowid"] for posting in postings]
    assert len(set(row_ids)) == len(row_ids)
    for posting in postings:
        assert posting["source"]["table"] == "jobs"
        assert posting["source"]["row_id"] == posting["id"]
        assert isinstance(posting["redactions"], list)
    for resume in resumes:
        assert resume["source"]["table"] == "resume_versions"
        assert resume["source"]["row_id"].startswith("rv_")
        assert resume["redactions"], "a redacted resume must record its redactions"
        assert "redacted-name" in resume["text"]
        assert "redacted-home-location" in resume["text"]
        assert "@" not in resume["text"]


def test_check_metrics_reports_regressions_and_missing_keys() -> None:
    baseline = {
        "matching_ndcg10": 0.9,
        "matching_precision3": 0.9,
        "matching_recall20": 0.9,
        "fit_ece_calibrated": 0.1,
        "matching_save_rate_proxy": 0.8,
        "skill_precision": 0.7,
        "skill_recall": 0.7,
        "skill_f1": 0.9,
        "search_mrr10": 0.9,
        "search_ndcg10": 0.9,
        "search_precision3": 0.9,
        "search_recall20": 0.9,
    }
    current = dict(baseline)
    current["matching_ndcg10"] = 0.5
    del current["search_mrr10"]
    problems = eval_quality.check_metrics(current, baseline)
    assert len(problems) == 2
