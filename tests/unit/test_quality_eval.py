"""The accuracy harness is only useful if its gold corpus is consistent."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import eval_quality  # noqa: E402


def _gold(name: str) -> dict:
    return eval_quality.load(name)


def test_gold_postings_use_taxonomy_ids_and_are_internally_consistent() -> None:
    taxonomy = eval_quality.load("../../data/taxonomy/v2.json")
    ids = {skill["id"] for skill in taxonomy["skills"]}
    postings = _gold("postings.json")["postings"]
    resumes = _gold("resumes.json")["resumes"]
    pairs = _gold("pairs.json")["pairs"]
    queries = _gold("queries.json")["queries"]

    assert 20 <= len(postings) <= 60
    posting_ids = {posting["id"] for posting in postings}
    resume_ids = {resume["id"] for resume in resumes}
    assert len(posting_ids) == len(postings)
    assert len(resume_ids) == len(resumes)

    for posting in postings:
        assert posting["description"].strip()
        for skill in posting["required_skills"] + posting["preferred_skills"]:
            assert skill in ids, (posting["id"], skill)

    assert len(pairs) == 200
    for pair in pairs:
        assert pair["job_id"] in posting_ids
        assert pair["resume_id"] in resume_ids
        assert pair["label"] in {0, 1, 2}

    assert len(queries) == 26
    for query in queries:
        assert query["query"].strip()
        assert query["expected"], query["query"]
        for job_id in query["expected"]:
            assert job_id in posting_ids


def test_check_metrics_reports_regressions_and_missing_keys() -> None:
    baseline = {
        "matching_ndcg10": 0.9,
        "matching_precision3": 0.9,
        "skill_f1": 0.9,
        "search_mrr10": 0.9,
        "search_ndcg10": 0.9,
    }
    current = dict(baseline)
    current["matching_ndcg10"] = 0.5
    del current["search_mrr10"]
    problems = eval_quality.check_metrics(current, baseline)
    assert len(problems) == 2
