"""Offline text normalisation for job/resume similarity.

Everything here is pure Python and deterministic: the matcher may run it on
thousands of postings, and the product promises that no resume text leaves the
machine.  The helpers deliberately stay conservative.  A light stemmer that
merges ``testing`` and ``test`` is useful; one that turns ``analysis`` into
``analysi`` only makes scores harder to explain.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

#: Common English and boilerplate posting vocabulary.  A token in this set
#: carries no signal about whether a role fits, so it never enters a token set.
STOPWORDS: frozenset[str] = frozenset(
    """
    a about above after again against all also am an and any are as at be
    because been before being below between both but by can cannot could did
    do does doing down during each either else etc even ever every few first
    for from further experience experiences get gets getting had has have having
    he her here hers him including preferred require required requirement
    requirements requires
    his how however i if in into is it its itself job jobs just least less
    like made make makes making many may me might more most much must my
    need needs neither never no nor not now of off often on once one only or
    other others otherwise our ours out over own per perhaps please plus
    rather really role roles same say says she should since so some such team
    teams than that the their theirs them then there these they this those
    though through thus to too under until up upon us use used uses using
    very via was we well were what when where whether which while who whom
    why will with within without work working works would year years yet you
    your yours
    """.split()
)

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#.]*")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_CLAUSE_RE = re.compile(r"[.;\n]|\bbut\b|\bhowever\b|\band\b", re.IGNORECASE)
_NEGATION_RE = re.compile(
    r"\b(?:no|not|without|never|don'?t\s+need|doesn'?t\s+require)\b",
    re.IGNORECASE,
)

#: Sections whose prose describes the employer rather than the work.
_DROP_HEADINGS = frozenset(
    {
        "benefits",
        "perks",
        "compensation",
        "salary",
        "about us",
        "about the company",
        "why join",
        "why join us",
        "how to apply",
        "equal opportunity",
        "eeo",
        "our values",
        "life at",
    }
)
_KEEP_HEADINGS = frozenset(
    {
        "responsibilities",
        "what you'll do",
        "what you will do",
        "the role",
        "about the role",
        "requirements",
        "required",
        "qualifications",
        "minimum qualifications",
        "skills",
        "experience",
        "who you are",
        "what you bring",
        "nice to have",
        "preferred",
        "must have",
    }
)
_HEADING_RE = re.compile(r"^[#*\s]*(?P<head>[A-Za-z][A-Za-z &'/’\-]{2,48})\s*:?\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•·▪◦]|\d+[.)])\s*")

_DOUBLED = frozenset({"b", "d", "f", "g", "m", "n", "p", "r", "t", "z"})
_VOWELS = frozenset("aeiou")


def stem(token: str) -> str:
    """A conservative light English stem, idempotent for ordinary words.

    The rules only remove suffixes when the remaining stem still reads as a
    word.  ``running`` becomes ``run``; ``analysis`` is left alone because the
    rules never touch ``-is``.
    """
    value = (token or "").strip().lower()
    if len(value) <= 3:
        return value

    # Plural and third-person endings.  ``-ss``/``-us``/``-is`` are kept so
    # "class", "status" and "analysis" stay recognisable.
    if value.endswith("ies") and len(value) > 4:
        value = value[:-3] + "y"
    elif value.endswith("sses"):
        value = value[:-2]
    elif value.endswith("ses"):
        # "databases" is the plural of "database"; removing both letters
        # would leave a bare "s" that the next pass strips again.
        value = value[:-1]
    elif value.endswith(("ches", "shes", "xes", "zes")):
        value = value[:-2]
    elif value.endswith(("ss", "us", "is")):
        pass
    elif value.endswith("s"):
        value = value[:-1]

    # Progressive and past tense.  Only strip when at least four characters
    # remain, and collapse a doubled consonant so "running" meets "run".
    if value.endswith("ing") and len(value) - 3 >= 4:
        base = value[:-3]
        value = _undouble(base) or base
    elif value.endswith("ed") and len(value) - 2 >= 4:
        base = value[:-2]
        value = _undouble(base) or base

    if value.endswith("ly") and len(value) - 2 >= 3:
        value = value[:-2]

    # A trailing "e" is mostly silent; dropping it merges machine/machines.
    # After a sibilant it marks the plural (database, language, service), so
    # that form keeps it and stays stable across repeated passes.
    if (
        len(value) >= 5
        and value.endswith("e")
        and not value.endswith(("se", "ce", "ge", "ve", "ze"))
    ):
        value = value[:-1]

    return value


def _undouble(value: str) -> str | None:
    """Drop one of a doubled final consonant, when the result stays a word."""
    if (
        len(value) >= 4
        and value[-1] == value[-2]
        and value[-1] in _DOUBLED
        and len(value) - 1 >= 3
    ):
        return value[:-1]
    return None


def _surface_tokens(text: object) -> list[tuple[str, int, int]]:
    """Word matches with trailing sentence dots removed.

    ``[a-z0-9+#.]*`` keeps internal dots so ``node.js`` stays one token, but a
    sentence-ending period must not become part of the token: ``python.`` and
    ``python`` are the same skill.
    """
    if not isinstance(text, str) or not text:
        return []
    found: list[tuple[str, int, int]] = []
    for match in _WORD_RE.finditer(text.lower()):
        value = match.group(0).rstrip(".")
        if len(value) < 2 or value in STOPWORDS:
            continue
        found.append((value, match.start(), match.start() + len(value)))
    return found


def tokens(text: object) -> set[str]:
    """Signal-bearing, stemmed tokens from a block of text."""
    return {stem(value) for value, _start, _end in _surface_tokens(text)}


def tokens_with_positions(text: object) -> list[tuple[str, int, int]]:
    """Surface tokens with offsets, for negation checks."""
    return _surface_tokens(text)


def bigrams(text: object) -> set[str]:
    """Adjacent token pairs, which keep "machine learning" distinct from both."""
    if not isinstance(text, str) or not text:
        return set()
    words = [value for value, _start, _end in _surface_tokens(text)]
    return {
        f"{stem(left)} {stem(right)}"
        for left, right in zip(words, words[1:], strict=False)
    }


def weighted_cosine(
    left: set[str],
    right: set[str],
    weights: Mapping[str, float] | None = None,
) -> float:
    """IDF-weighted cosine similarity in ``[0, 1]``.

    Dividing by the smaller set (the previous fallback) let a two-word posting
    score 1.0 against a long resume.  Cosine is symmetric and penalises a
    shared boilerplate term by the weight the corpus gives it.
    """
    if not left or not right:
        return 0.0

    def weight(token: str) -> float:
        if not weights:
            return 1.0
        value = weights.get(token)
        return float(value) if isinstance(value, (int, float)) else 1.0

    shared = left & right
    if not shared:
        return 0.0
    numerator = sum(weight(token) ** 2 for token in shared)
    left_norm = math.sqrt(sum(weight(token) ** 2 for token in left))
    right_norm = math.sqrt(sum(weight(token) ** 2 for token in right))
    if left_norm <= 0 or right_norm <= 0:
        return 0.0
    return numerator / (left_norm * right_norm)


def negated_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of clauses introduced by a negation cue."""
    if not isinstance(text, str) or not text:
        return []
    spans: list[tuple[int, int]] = []
    for match in _NEGATION_RE.finditer(text):
        boundary = _CLAUSE_RE.search(text, match.end())
        end = boundary.start() if boundary is not None else len(text)
        if end > match.start():
            spans.append((match.start(), end))
    return spans


def is_negated(text: str, start: int, end: int) -> bool:
    """Whether ``[start, end)`` falls inside a negated clause."""
    for span_start, span_end in negated_spans(text):
        if start >= span_start and end <= span_end:
            return True
    return False


def _heading(line: str) -> str | None:
    stripped = line.strip().rstrip(":").strip()
    if not stripped or len(stripped) > 48:
        return None
    match = _HEADING_RE.match(stripped)
    if not match:
        return None
    return " ".join(match.group("head").lower().split())


def responsibility_text(text: str) -> str:
    """Drop benefits/about-the-employer sections from a posting body."""
    if not isinstance(text, str) or not text:
        return ""
    kept: list[str] = []
    dropping = False
    for raw in text.splitlines():
        line = _BULLET_RE.sub("", raw).strip()
        if not line:
            continue
        heading = _heading(line)
        if heading is not None:
            if heading in _DROP_HEADINGS or any(
                heading.startswith(value) for value in _DROP_HEADINGS
            ):
                dropping = True
                continue
            if heading in _KEEP_HEADINGS or any(
                heading.startswith(value) for value in _KEEP_HEADINGS
            ):
                dropping = False
                kept.append(line)
                continue
            # An unknown heading starts a new section, so stop dropping.
            if dropping:
                dropping = False
        if not dropping:
            kept.append(line)
    return "\n".join(kept)


def sentence_units(
    text: str, *, responsibilities_only: bool = False
) -> list[set[str]]:
    """Sentence token sets, each also carrying its adjacent bigrams."""
    body = responsibility_text(text) if responsibilities_only else text
    if not isinstance(body, str) or not body:
        return []
    units: list[set[str]] = []
    for part in _SENTENCE_RE.split(body):
        part = part.strip()
        if not part:
            continue
        unit = tokens(part) | bigrams(part)
        if unit:
            units.append(unit)
    return units


def one_to_one_coverage(
    job_sentences: list[set[str]],
    resume_sentences: list[set[str]],
    weights: Mapping[str, float] | None = None,
    top_k: int = 8,
) -> float | None:
    """Share of each job sentence covered by a distinct resume sentence.

    A repeated resume bullet used to satisfy every job sentence it resembled.
    Assigning each resume sentence at most once keeps a long resume from
    inflating a posting's responsibility score.
    """
    if not job_sentences or not resume_sentences:
        return None

    def weight(token: str) -> float:
        if not weights:
            return 1.0
        value = weights.get(token)
        return float(value) if isinstance(value, (int, float)) else 1.0

    pairs: list[tuple[float, int, int]] = []
    totals: list[float] = []
    for job_index, sentence in enumerate(job_sentences):
        total = sum(weight(token) for token in sentence)
        totals.append(total)
        if total <= 0:
            continue
        for resume_index, resume_sentence in enumerate(resume_sentences):
            shared = sentence & resume_sentence
            if not shared:
                continue
            score = sum(weight(token) for token in shared) / total
            if score > 0:
                pairs.append((score, job_index, resume_index))

    pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_jobs: set[int] = set()
    used_resume: set[int] = set()
    best: dict[int, float] = {}
    for score, job_index, resume_index in pairs:
        if job_index in used_jobs or resume_index in used_resume:
            continue
        used_jobs.add(job_index)
        used_resume.add(resume_index)
        best[job_index] = score

    # Weight each sentence by how much text it carries, so a posting padded
    # with eighty irrelevant words cannot score on one matching sentence.  The
    # strongest ``top_k`` sentences are the ones that describe the work.
    ranked = sorted(
        range(len(job_sentences)),
        key=lambda index: (-best.get(index, 0.0), -totals[index], index),
    )[: max(1, top_k)]
    weight_sum = sum(totals[index] for index in ranked)
    if weight_sum <= 0:
        return None
    return sum(best.get(index, 0.0) * totals[index] for index in ranked) / weight_sum


__all__ = [
    "STOPWORDS",
    "bigrams",
    "is_negated",
    "negated_spans",
    "one_to_one_coverage",
    "responsibility_text",
    "sentence_units",
    "stem",
    "tokens",
    "tokens_with_positions",
    "weighted_cosine",
]
