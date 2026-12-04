"""Turn a user's search string into an FTS5 expression.

The previous builder quoted every word and joined them with AND, so a query
for ``python kafka`` found nothing unless one posting contained both words, and
neither stemming, prefixes nor the taxonomy's own synonyms were available.

This module keeps the input safe (every user word is quoted or restricted to
alphanumerics) while adding the query shapes people actually type:

* ``"machine learning"`` - a phrase;
* ``kuber`` - a prefix, once the term is long enough to be selective;
* ``-recruiter`` - an exclusion;
* ``js`` - expanded to the taxonomy aliases of the same skill;
* ``python NEAR kafka`` - the two words within ten tokens of each other;
* an AND first, with an OR retry only when the strict query found nothing.

A ``NEAR`` that is missing an operand, or that joins an exclusion, is treated
as a stray word rather than as syntax: the rest of the query still runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

_QUERY_PART_RE = re.compile(r'"([^"]+)"|(\S+)')
_PLAIN_TERM_RE = re.compile(r"[a-z0-9]{4,}")
#: Cap synonym fan-out: a broad OR group is a precision loss, not a gain.
_MAX_SYNONYMS = 4
#: FTS5's NEAR() counts tokens between the two phrases.
_NEAR_WINDOW = 10


@dataclass(frozen=True, slots=True)
class QueryPlan:
    phrases: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    #: ``(left, right)`` pairs the query asked to find near each other.
    near: tuple[tuple[str, str], ...] = ()

    @property
    def positive(self) -> int:
        return len(self.phrases) + len(self.terms) + len(self.near)


def parse(query: str) -> QueryPlan:
    """Split a raw query into phrases, terms, exclusions and NEAR pairs."""
    parts = [
        (bool(quoted), (quoted or bare).strip())
        for quoted, bare in _QUERY_PART_RE.findall(query or "")
    ]
    parts = [item for item in parts if item[1]]
    phrases: list[str] = []
    terms: list[str] = []
    excluded: list[str] = []
    near: list[tuple[str, str]] = []
    consumed: set[int] = set()
    for index in range(1, len(parts) - 1):
        quoted, value = parts[index]
        if quoted or value.lower() != "near":
            continue
        left_index, right_index = index - 1, index + 1
        if left_index in consumed or right_index in consumed:
            continue
        left = parts[left_index][1]
        right = parts[right_index][1]
        if "near" in (left.lower(), right.lower()):
            continue
        # An exclusion cannot be an operand: NEAR() needs positive phrases.
        if left.startswith("-") or right.startswith("-"):
            continue
        near.append((left, right))
        consumed.update({left_index, index, right_index})
    for index, (quoted, value) in enumerate(parts):
        if index in consumed:
            continue
        if quoted:
            phrases.append(value)
        elif value.startswith("-") and len(value) > 1:
            excluded.append(value[1:].strip())
        elif value.lower() == "near":
            # A NEAR without both operands is a stray word, not syntax.
            continue
        else:
            terms.append(value)
    return QueryPlan(
        phrases=tuple(dict.fromkeys(phrases)),
        terms=tuple(dict.fromkeys(terms)),
        excluded=tuple(dict.fromkeys(excluded)),
        near=tuple(dict.fromkeys(near)),
    )


def _quoted(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _term(value: str, *, prefix: bool) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    # A bare alphanumeric token may take FTS5's prefix operator; anything with
    # punctuation ("c++", "ci/cd") is quoted so it cannot be parsed as syntax.
    if prefix and _PLAIN_TERM_RE.fullmatch(cleaned.lower()):
        return f"{cleaned.lower()}*"
    return _quoted(cleaned)


@lru_cache(maxsize=1)
def taxonomy_synonyms() -> dict[str, tuple[str, ...]]:
    """Alias spellings for a skill, keyed by every alias of that skill."""
    try:
        from app.domain.services.keywords import KeywordNormalizer
    except Exception:  # pragma: no cover - a broken taxonomy must not break search
        return {}
    normalizer = KeywordNormalizer()
    by_skill: dict[str, list[str]] = {}
    for alias, skill_id in normalizer._alias_map.items():
        by_skill.setdefault(skill_id, []).append(alias)
    synonyms: dict[str, tuple[str, ...]] = {}
    for alias, skill_id in normalizer._alias_map.items():
        others = [value for value in by_skill.get(skill_id, []) if value != alias]
        if others:
            synonyms[alias] = tuple(others[:_MAX_SYNONYMS])
    return synonyms


def _term_group(term: str, synonyms: dict[str, tuple[str, ...]], *, prefix: bool) -> str:
    variants = [term, *synonyms.get(term.lower(), ())]
    expressions = [value for value in (_term(item, prefix=prefix) for item in variants) if value]
    if not expressions:
        return ""
    if len(expressions) == 1:
        return expressions[0]
    return "(" + " OR ".join(dict.fromkeys(expressions)) + ")"


def _expression(
    plan: QueryPlan,
    synonyms: dict[str, tuple[str, ...]],
    *,
    require_all: bool,
    include_near: bool = True,
) -> str:
    parts = [_quoted(phrase) for phrase in plan.phrases if phrase]
    for term in plan.terms:
        group = _term_group(term, synonyms, prefix=True)
        if group:
            parts.append(group)
    if include_near:
        for left, right in plan.near:
            parts.append(f"NEAR({_quoted(left)} {_quoted(right)}, {_NEAR_WINDOW})")
    if not parts:
        return ""
    joiner = " AND " if require_all else " OR "
    expression = joiner.join(parts)
    for value in plan.excluded:
        term = _term(value, prefix=False)
        if term:
            expression += f" NOT {term}"
    return expression


def match_expressions(
    query: str,
    synonyms: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, str]:
    """Return ``(strict, relaxed)`` FTS5 expressions for one query.

    ``relaxed`` is empty when the query has a single positive part; relaxing it
    would be identical to the strict expression.
    """
    plan = parse(query)
    if not plan.positive:
        return "", ""
    mapping = taxonomy_synonyms() if synonyms is None else synonyms
    strict = _expression(plan, mapping, require_all=True)
    if plan.positive < 2:
        return strict, ""
    # The OR retry drops the NEAR groups too: OR-ing a window expression with
    # a term is not what "near" means, and a term-only retry still finds rows.
    relaxed = _expression(plan, mapping, require_all=False, include_near=False)
    return strict, (relaxed if relaxed and relaxed != strict else "")


def fallback_expression(query: str) -> str:
    """Return the plain quoted-AND shape for when FTS5 rejects an expression.

    A parser edge case (a stray operator, a dialect difference) must not turn
    into a failed search, so the repository retries with this shape.
    """
    plan = parse(query)
    parts = [_quoted(value) for value in (*plan.phrases, *plan.terms) if value]
    for left, right in plan.near:
        parts.extend([_quoted(left), _quoted(right)])
    if not parts:
        return ""
    expression = " AND ".join(dict.fromkeys(parts))
    for value in plan.excluded:
        expression += f" NOT {_quoted(value)}"
    return expression


__all__ = [
    "QueryPlan",
    "fallback_expression",
    "match_expressions",
    "parse",
    "taxonomy_synonyms",
]
