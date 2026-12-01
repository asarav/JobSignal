"""Search queries keep their shape: phrases, exclusions, prefixes, synonyms."""

from __future__ import annotations

from app.domain.services.search_query import match_expressions, parse


def test_parse_separates_phrases_terms_and_exclusions() -> None:
    plan = parse('"machine learning" python -java')
    assert plan.phrases == ("machine learning",)
    assert plan.terms == ("python",)
    assert plan.excluded == ("java",)


def test_strict_query_ands_and_relaxed_query_ors() -> None:
    strict, relaxed = match_expressions("python kafka", synonyms={})
    assert " AND " in strict
    assert " OR " in relaxed
    assert strict != relaxed


def test_short_terms_are_not_prefixes_but_long_ones_are() -> None:
    strict, _ = match_expressions("go kuber", synonyms={})
    assert '"go"' in strict
    assert "kuber*" in strict


def test_phrases_are_quoted_and_exclusions_are_negated() -> None:
    strict, _ = match_expressions('"data modeling" -recruiter', synonyms={})
    assert '"data modeling"' in strict
    assert 'NOT "recruiter"' in strict


def test_taxonomy_aliases_expand_a_term() -> None:
    strict, _ = match_expressions("js", synonyms={"js": ("javascript",)})
    assert "javascript" in strict.lower()
    assert "js" in strict.lower()


def test_an_unsafe_or_empty_query_returns_no_expression() -> None:
    assert match_expressions("", synonyms={}) == ("", "")
    assert match_expressions("   ", synonyms={}) == ("", "")
    assert match_expressions("-recruiter", synonyms={}) == ("", "")
