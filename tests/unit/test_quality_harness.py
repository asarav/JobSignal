"""The offline accuracy harness must stay runnable and honest."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import eval_quality  # noqa: E402


def test_ndcg_prefers_the_ideal_order() -> None:
    assert eval_quality.ndcg_at_k([2, 1, 0]) == 1.0
    assert eval_quality.ndcg_at_k([0, 1, 2]) < 1.0
    assert eval_quality.ndcg_at_k([]) == 0.0
    assert eval_quality.ndcg_at_k([0, 0, 0]) == 0.0


def test_mrr_and_precision_use_the_first_relevant_result() -> None:
    assert eval_quality.mrr_at_k([0, 0, 1]) == 1 / 3
    assert eval_quality.mrr_at_k([0, 0, 0]) == 0.0
    assert eval_quality.precision_at_k([1, 0, 1], 3) == 2 / 3
    assert eval_quality.precision_at_k([], 3) == 0.0


def test_prf_counts_micro_aggregates() -> None:
    assert eval_quality.prf({"a", "b"}, {"b", "c"}) == (1, 2, 2)


def test_the_fixture_gold_set_meets_its_own_floors() -> None:
    metrics = eval_quality.run("fixture")
    assert metrics["pairs"] == 200
    assert metrics["matching_ndcg10"] > 0.7
    assert metrics["matching_precision3"] > 0.6
    assert metrics["matching_recall20"] > 0.7
    assert metrics["skill_f1"] > 0.9
    assert metrics["required_skill_coverage"] > 0.9
    assert metrics["search_mrr10"] > 0.7
    assert metrics["search_ndcg10"] > 0.7
    histogram = metrics["fit_histogram"]
    assert sum(histogram.values()) == metrics["pairs"]
    assert metrics["cap_reason_counts"] == {"missing_job_skills_fit_cap": 4}


def test_the_archive_gold_set_meets_its_own_floors() -> None:
    # The archive-grounded corpus is harder than the fixture on purpose: the
    # floors here are wide bounds, not the measured values.
    metrics = eval_quality.run("archive")
    assert metrics["gold"] == "archive"
    assert metrics["pairs"] == 200
    assert metrics["matching_ndcg10"] > 0.5
    assert metrics["matching_precision3"] > 0.9
    assert metrics["matching_recall20"] > 0.6
    assert 0.3 < metrics["skill_f1"] < 0.8
    assert metrics["skill_precision"] < 0.8
    assert 0.5 < metrics["required_skill_coverage"] < 0.9
    assert metrics["search_mrr10"] > 0.8
    assert metrics["search_ndcg10"] > 0.8
    assert sum(metrics["fit_histogram"].values()) == metrics["pairs"]
