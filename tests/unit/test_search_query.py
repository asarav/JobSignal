"""Search queries keep their shape: phrases, exclusions, prefixes, synonyms."""

from __future__ import annotations

from app.domain.services.search_query import (
    fallback_expression,
    match_expressions,
    parse,
)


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


def test_near_joins_the_operands_and_leaves_them_out_of_terms() -> None:
    plan = parse("python NEAR kafka")
    assert plan.near == (("python", "kafka"),)
    assert plan.terms == ()
    assert plan.positive == 1


def test_near_becomes_a_valid_fts5_window() -> None:
    strict, _ = match_expressions("python NEAR kafka", synonyms={})
    assert strict == 'NEAR("python" "kafka", 10)'


def test_near_keeps_the_other_parts_of_the_query() -> None:
    strict, _ = match_expressions('python NEAR kafka "explicit"', synonyms={})
    assert 'NEAR("python" "kafka", 10)' in strict
    assert '"explicit"' in strict
    assert " AND " in strict


def test_a_near_without_both_operands_degrades_to_plain_terms() -> None:
    assert parse("python NEAR").terms == ("python",)
    assert parse("python NEAR").near == ()
    assert parse("NEAR kafka").terms == ("kafka",)
    assert parse("NEAR kafka").near == ()


def test_a_near_operand_cannot_be_an_exclusion() -> None:
    plan = parse("python NEAR -recruiter")
    assert plan.near == ()
    assert plan.terms == ("python",)
    assert plan.excluded == ("recruiter",)


def test_a_chain_of_nears_does_not_lose_the_terms() -> None:
    plan = parse("python NEAR kafka NEAR streaming")
    assert plan.near == (("python", "kafka"),)
    assert plan.terms == ("streaming",)


def test_a_query_made_only_of_near_parts_has_no_relaxed_shape() -> None:
    strict, relaxed = match_expressions("python NEAR kafka", synonyms={})
    assert relaxed == ""
    assert match_expressions("NEAR NEAR", synonyms={}) == ("", "")


def test_the_fallback_expression_stays_a_plain_quoted_and() -> None:
    fallback = fallback_expression("python NEAR kafka -recruiter")
    assert 'NEAR(' not in fallback
    assert '"python"' in fallback
    assert '"kafka"' in fallback
    assert 'NOT "recruiter"' in fallback
    assert fallback_expression("-recruiter") == ""
