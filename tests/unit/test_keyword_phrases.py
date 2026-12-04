"""The phrases beyond the taxonomy carry stable ids and a TF-IDF score."""

from __future__ import annotations

from app.domain.services.keyword_phrases import (
    idf_weights,
    noun_phrases,
    phrase_id,
    phrase_mentions,
)


def test_phrase_ids_are_stable_and_spelling_insensitive() -> None:
    assert phrase_id("Payroll Reconciliation") == phrase_id("payroll  reconciliation")
    assert phrase_id("payroll reconciliation") != phrase_id("warehouse picking")
    assert phrase_id("warehouse picking").startswith("kw_")


def test_phrases_are_stopword_free_runs() -> None:
    counts = phrase_mentions(
        "You will own payroll reconciliation and the payroll reconciliation "
        "report. You will excel with Excel."
    )
    # The run is maximal: the second occurrence is the longer noun phrase.
    assert counts["payroll reconciliation"] == 1
    assert counts["payroll reconciliation report"] == 1
    # A run never starts or ends on a function word.
    assert all("you" not in phrase.split() for phrase in counts)
    assert all(2 <= len(phrase.split()) <= 4 for phrase in counts)


def test_rarer_phrases_outrank_ubiquitous_ones() -> None:
    documents = [
        "warehouse picking and stock rotation",
        "warehouse picking and stock rotation",
        "warehouse picking and payroll reconciliation",
        "warehouse picking and stock rotation",
    ]
    weights = idf_weights(documents)
    assert weights["payroll reconciliation"] > weights["warehouse picking"]

    phrases = noun_phrases(
        "warehouse picking and payroll reconciliation", weights=weights, limit=2
    )
    assert phrases[0][0] == "payroll reconciliation"
    phrase, mentions, score = phrases[0]
    assert phrase == "payroll reconciliation"
    assert mentions == 1
    assert score > 0.0


def test_no_phrases_when_the_text_has_none() -> None:
    assert noun_phrases("") == []
    assert noun_phrases("we are hiring you will join us") == []
    assert idf_weights([]) == {}
