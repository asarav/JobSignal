"""TF-IDF noun phrases for the work the taxonomy does not name.

The taxonomy is deliberately finite: a posting whose work is "payroll
reconciliation" or "warehouse picking" gets no keyword row when neither phrase
is a skill.  These phrases are the terms the posting itself repeats, weighted by
how rare they are in the recent posting pool, so Keyword Insights can cover a
real ad.  Every phrase has a stable id derived from its text, so re-extraction
across postings and runs points at the same row.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#]*(?:[./-][A-Za-z0-9+#]+)*")
#: Function words never carry a phrase's meaning; a run stops at one.
_STOPWORDS = frozenset(
    """
    a about above after again against all am an and any are as at be because
    been before being below between both but by can cannot could did do does
    doing down during each few for from further had has have having he her here
    hers him his how i if in into is it its itself just me more most my no nor
    not of off on once only or other our out over own same she should so some
    such than that the their them then there these they this those through to
    too under until up very was we were what when where which while who whom
    why will with would you your
    """.split()
)
_MAX_WORDS = 4
_MIN_WORD_LENGTH = 3


def phrase_id(phrase: str) -> str:
    """A stable id for one phrase across postings, revisions and runs."""
    normalized = " ".join(str(phrase).lower().split())
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"kw_{digest}"


def _runs(text: str) -> list[str]:
    #: Every stopword-free run of two to four words is a candidate; a run that
    #: starts or ends on a function word is not a phrase.
    words = _WORD_RE.findall(text or "")
    phrases: list[str] = []
    for start in range(len(words)):
        run: list[str] = []
        for word in words[start : start + _MAX_WORDS]:
            lowered = word.lower()
            if lowered in _STOPWORDS or len(lowered) < _MIN_WORD_LENGTH:
                break
            run.append(lowered)
        if len(run) >= 2:
            phrases.append(" ".join(run))
    return phrases


def phrase_mentions(text: str) -> dict[str, int]:
    """How often each candidate phrase appears in one text."""
    counts: dict[str, int] = {}
    for phrase in _runs(text):
        counts[phrase] = counts.get(phrase, 0) + 1
    return counts


def idf_weights(documents: Sequence[object]) -> dict[str, float]:
    """``log((N + 1) / (df + 1))`` per phrase, normalized into ``[0.1, 1]``."""
    document_frequency: dict[str, int] = {}
    total = 0
    for document in documents:
        text = str(document or "")
        if not text:
            continue
        total += 1
        for phrase in set(_runs(text)):
            document_frequency[phrase] = document_frequency.get(phrase, 0) + 1
    if not document_frequency:
        return {}
    raw = {
        phrase: math.log((total + 1) / (count + 1))
        for phrase, count in document_frequency.items()
    }
    low = min(raw.values())
    span = max(raw.values()) - low
    if span <= 0:
        return {phrase: 1.0 for phrase in raw}
    return {phrase: 0.1 + (value - low) / span * 0.9 for phrase, value in raw.items()}


def noun_phrases(
    text: str,
    *,
    weights: Mapping[str, float] | None = None,
    limit: int = 8,
) -> list[tuple[str, int, float]]:
    """The text's strongest phrases as ``(phrase, mentions, tf-idf score)``.

    ``weights`` is the corpus IDF map; without it the score is the term
    frequency alone, which still orders the posting's own phrases.
    """
    counts = phrase_mentions(text)
    scored = [
        (
            phrase,
            mentions,
            round((1.0 + math.log(mentions)) * (weights or {}).get(phrase, 1.0), 6),
        )
        for phrase, mentions in counts.items()
    ]
    scored.sort(key=lambda item: (-item[2], -item[1], item[0]))
    return scored[: max(1, limit)]


__all__ = [
    "idf_weights",
    "noun_phrases",
    "phrase_id",
    "phrase_mentions",
]
