"""The offline text helpers the matcher relies on."""

from __future__ import annotations

from app.domain.services.text import (
    bigrams,
    is_negated,
    negated_spans,
    one_to_one_coverage,
    responsibility_text,
    sentence_units,
    stem,
    tokens,
    weighted_cosine,
)

WORDS = [
    "running",
    "tests",
    "studies",
    "boxes",
    "classes",
    "database",
    "databases",
    "testing",
    "engineering",
    "analysis",
    "quickly",
    "python",
    "kubernetes",
    "go",
]


def test_stem_is_idempotent_and_handles_common_endings() -> None:
    for word in WORDS:
        once = stem(word)
        assert stem(once) == once, word
    assert stem("running") == stem("run")
    assert stem("tests") == stem("test")
    assert stem("studies") == "study"
    assert stem("boxes") == "box"
    assert stem("analysis") == "analysis"
    assert stem("go") == "go"


def test_tokens_drop_stopwords_and_keep_technical_terms() -> None:
    assert tokens("The job is for you and your team") == set()
    found = tokens("Experience with Python, Kubernetes and C++ required")
    assert {"python", "kubernet", "c++"} <= found
    assert "experience" not in found
    assert "required" not in found


def test_bigrams_keep_phrases_together() -> None:
    found = bigrams("Machine learning and Python")
    assert "learn python" in found
    assert "machin learn" in found


def test_weighted_cosine_penalises_ubiquitous_terms() -> None:
    weights = {"python": 0.1, "sql": 1.0, "excel": 1.0, "kafka": 1.0}
    boilerplate = weighted_cosine({"python"}, {"python", "excel"}, weights)
    distinctive = weighted_cosine({"kafka"}, {"kafka", "sql"}, weights)
    assert distinctive > boilerplate
    assert weighted_cosine(set(), {"python"}) == 0.0
    assert weighted_cosine({"python"}, {"sql"}) == 0.0


def test_negation_only_covers_its_own_clause() -> None:
    text = "No Java required. Python required."
    spans = negated_spans(text)
    assert spans
    java_start = text.lower().index("java")
    python_start = text.lower().index("python")
    assert is_negated(text, java_start, java_start + 4)
    assert not is_negated(text, python_start, python_start + 6)


def test_responsibility_text_drops_benefits_and_company_sections() -> None:
    text = (
        "Responsibilities:\n"
        "- Build APIs in Python.\n"
        "Benefits:\n"
        "- Free lunch.\n"
        "About us:\n"
        "We are a great place to work."
    )
    kept = responsibility_text(text)
    assert "Build APIs in Python." in kept
    assert "Free lunch" not in kept
    assert "great place to work" not in kept


def test_sentences_are_token_sets_with_bigrams() -> None:
    units = sentence_units("Build APIs in Python. Own the SQL layer.")
    assert len(units) == 2
    assert "python" in units[0]
    assert "sql" in units[1]
    assert sentence_units("") == []


def test_one_resume_sentence_cannot_satisfy_two_job_sentences() -> None:
    job = [{"python", "sql"}, {"python", "spark"}]
    resume = [{"python", "sql"}]
    coverage = one_to_one_coverage(job, resume)
    assert coverage == 0.5
    assert one_to_one_coverage([], resume) is None
    assert one_to_one_coverage(job, []) is None


def test_responsibility_only_sentences_ignore_benefits() -> None:
    text = "Build services.\nBenefits:\nFree lunch and a gym."
    units = sentence_units(text, responsibilities_only=True)
    assert units
    assert all("gym" not in unit for unit in units)
