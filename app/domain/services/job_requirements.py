"""Section-aware job requirements and ATS keyword extraction.

A posting's skills list is not a requirements list.  "Python" in a
responsibilities paragraph, "React is a plus" in a nice-to-have section and
"must have 5 years of Go" are three different signals.  This analyzer keeps
them apart so matching can gate on real required skills instead of treating
every mentioned technology as mandatory.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Any

from app.domain.services.keywords import KeywordExtractor, KeywordNormalizer
from app.domain.services.location_scope import parse_location_scope
from app.domain.services.text import STOPWORDS, is_negated

REQUIREMENTS_VERSION = "requirements.v12"

_REQUIRED_HEADINGS = (
    "requirements",
    "required",
    "required qualifications",
    "minimum qualifications",
    "basic qualifications",
    "must have",
    "must-have",
    "must haves",
    "what you'll need",
    "what you will need",
    "what you need",
    "what we're looking for",
    "what we are looking for",
    "who you are",
    "what you bring",
    "about you",
    "you have",
    "you'll need",
    "you will need",
    "what we need",
    "skills and experience",
    "skills & experience",
    "technical requirements",
    "minimum requirements",
    "key qualifications",
    "required skills",
    "must-have skills",
    "your background",
    "your experience",
    "required experience",
    "required background",
    "experience required",
    "position requirements",
    "job requirements",
    "requirements and qualifications",
    "qualifications and experience",
    "skills and abilities",
    "skills & abilities",
    "technical skills",
    "what you'll bring",
    "what you will bring",
    "what you bring to the team",
    "what you'll bring to the team",
    "what you will bring to the team",
    "who you are",
    "minimum experience",
    "education and experience",
    "experience and skills",
    "certifications",
    "certification",
    "certifications and licenses",
    "certifications & licenses",
    "licenses and certifications",
    "licenses & certifications",
    "licenses",
    "credentials",
    "education",
    "education requirements",
    "minimum education",
    "qualifications and pay range",
    "qualifications & pay range",
    "knowledge skills and abilities",
    "knowledge, skills and abilities",
    "knowledge, skills, and abilities",
    "skills and abilities",
    "qualifications",
    "skills",
    "experience",
)
#: Unambiguous headings that may share a line with their first item
#: ("REQUIREMENTS Ability to lift...").  Generic cues such as "experience"
#: are deliberately excluded: "Experience working with clients" is prose.
_PREFIX_HEADINGS = (
    "required qualifications",
    "minimum qualifications",
    "basic qualifications",
    "qualifications and pay range",
    "qualifications & pay range",
    "what you bring to the team",
    "what you'll bring to the team",
    "what you will bring to the team",
    "certifications and licenses",
    "certifications & licenses",
    "licenses and certifications",
    "licenses & certifications",
    "knowledge, skills, and abilities",
    "knowledge, skills and abilities",
    "requirements and qualifications",
    "qualifications and skills",
    "skills and qualifications",
    "requirements",
    "required",
    "qualifications",
    "certifications",
    "certification",
    "licenses",
    "credentials",
    "who you are",
)
_PREFERRED_HEADINGS = (
    "nice to have",
    "nice-to-have",
    "nice to haves",
    "preferred",
    "preferred qualifications",
    "preferred skills",
    "bonus",
    "bonus points",
    "bonus if you have",
    "bonus if you",
    "a plus",
    "plus",
    "pluses",
    "desired",
    "good to have",
    "good-to-have",
    "it's a bonus",
    "preferred experience",
    "preferred background",
    "desirable",
    "desirable skills",
    "plus points",
    "advantage",
)
_OTHER_HEADINGS = (
    "responsibilities",
    "what you'll do",
    "what you will do",
    "the role",
    "about the role",
    "benefits",
    "perks",
    "why join",
    "about us",
    "about the team",
    "compensation",
    "compensation and benefits",
    "perks and benefits",
    "what we offer",
    "our culture",
    "the team",
    "equal opportunity",
    "how to apply",
)
_REQUIRED_CUE = re.compile(
    r"\b(must(?:\s+have)?|required|requirements?|proficien(?:t|cy)|"
    r"expert(?:ise)?\s+(?:in|with)|experience\s+(?:with|in|using|of)|"
    r"knowledge\s+of|familiar(?:ity)?\s+with|hands[- ]on|"
    r"strong\s+(?:skills?|background)\s+(?:in|with)|"
    r"background\s+in|degree\s+in|certification\s+in|skilled\s+in|"
    r"demonstrated|ability\s+to|you\s+have|we\s+require)\b",
    re.IGNORECASE,
)
_PREFERRED_CUE = re.compile(
    r"\b(preferred|nice\s+to\s+have|bonus|a\s+plus|pluses?|desired|"
    r"good\s+to\s+have|advantage(?:ous)?|ideally)\b",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^[#*\s]*(?P<heading>[A-Za-z][A-Za-z &'/’\-]{2,48})\s*:?\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•·▪◦]|\d+[.)])\s*")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\s*[•·]\s*")
_YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)
_PHRASE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z+#.\-]*")
_PHRASE_STOP = STOPWORDS | {"etc", "including", "strong", "excellent", "good"}


@dataclass(frozen=True, slots=True)
class AtsKeyword:
    keyword_id: str
    canonical: str
    phrase: str
    importance: str
    frequency: int
    section: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "keyword_id": self.keyword_id,
            "canonical": self.canonical,
            "phrase": self.phrase,
            "importance": self.importance,
            "frequency": self.frequency,
            "section": self.section,
        }


@dataclass(frozen=True, slots=True)
class JobRequirements:
    required_skills: tuple[str, ...] = ()
    preferred_skills: tuple[str, ...] = ()
    mentioned_skills: tuple[str, ...] = ()
    #: Per-skill stated minimum years ("3+ years with Go"), when the posting
    #: ties the number to the skill rather than to experience in general.
    min_years: Mapping[str, int] = field(default_factory=dict)
    #: Recurring noun phrases outside the taxonomy, so insight screens are not
    #: limited to the skills the taxonomy happens to know.
    phrases: tuple[str, ...] = ()
    ats_keywords: tuple[AtsKeyword, ...] = ()
    location_scope: Mapping[str, object] = field(default_factory=dict)
    analysis_hash: str = ""
    analysis_version: str = REQUIREMENTS_VERSION
    sections: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.analysis_version,
            "analysis_hash": self.analysis_hash,
            "required_skills": list(self.required_skills),
            "preferred_skills": list(self.preferred_skills),
            "mentioned_skills": list(self.mentioned_skills),
            "min_years": dict(self.min_years),
            "phrases": list(self.phrases),
            "ats_keywords": [item.to_dict() for item in self.ats_keywords],
            "location_scope": dict(self.location_scope),
            "sections": list(self.sections),
        }


_EXTRACTOR: KeywordExtractor | None = None
_NORMALIZER: KeywordNormalizer | None = None


def _extractor() -> KeywordExtractor:
    global _EXTRACTOR
    if _EXTRACTOR is None:
        _EXTRACTOR = KeywordExtractor()
    return _EXTRACTOR


def _normalizer() -> KeywordNormalizer:
    global _NORMALIZER
    if _NORMALIZER is None:
        _NORMALIZER = KeywordNormalizer()
    return _NORMALIZER


def _canonical(keyword_id: str) -> str:
    skill = _normalizer()._by_id.get(keyword_id)
    return str(skill.get("canonical")) if skill else keyword_id


def _clean_heading(value: str) -> str:
    normalized = value.casefold().replace("’", "'")
    return re.sub(r"[^a-z0-9' ]+", " ", normalized).strip()


class _TextBlocks(HTMLParser):
    """Flatten HTML while keeping section headings on their own lines."""

    _BREAKS = frozenset(
        {"p", "div", "li", "ul", "ol", "section", "article", "br", "tr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        elif tag in self._BREAKS or re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BREAKS or re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def plain_description(description: str | None) -> str:
    """Readable posting text, even when a connector stored its HTML body."""
    body = unescape(description or "")
    if not re.search(r"</?[a-z][^>]*>", body, re.IGNORECASE):
        return body
    parser = _TextBlocks()
    try:
        parser.feed(body)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML must not lose the posting
        return re.sub(r"<[^>]+>", " ", body)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in "".join(parser.parts).splitlines()]
    return "\n".join(line for line in lines if line)


def _heading_category(line: str) -> tuple[str | None, str]:
    """Return (category, remainder) when a line is a section heading."""
    stripped = line.strip().rstrip(":").strip()
    if not stripped:
        return None, ""
    match = _HEADING_RE.match(stripped)
    if not match:
        return None, line
    heading = _clean_heading(match.group("heading"))
    if not heading:
        return None, line
    # A heading must be a known heading or clearly one of the three groups.
    for candidate in _PREFERRED_HEADINGS:
        if heading == _clean_heading(candidate):
            return "preferred", ""
    for candidate in _REQUIRED_HEADINGS:
        if heading == _clean_heading(candidate):
            return "required", ""
    for candidate in _OTHER_HEADINGS:
        if heading == _clean_heading(candidate):
            return "other", ""
    # Inline headings ("Requirements: Python, Go") are handled before this.
    return None, line


def _inline_heading(line: str) -> tuple[str | None, str]:
    match = re.match(
        r"^\s*(?P<head>[A-Za-z][A-Za-z &,'/’\-]{2,60})\s*[:|]\s*(?P<rest>.+)$",
        line,
    )
    if match:
        heading = _clean_heading(match.group("head"))
        for candidate in _PREFERRED_HEADINGS:
            if heading == _clean_heading(candidate):
                return "preferred", match.group("rest")
        for candidate in _REQUIRED_HEADINGS:
            if heading == _clean_heading(candidate):
                return "required", match.group("rest")
        for candidate in _OTHER_HEADINGS:
            if heading == _clean_heading(candidate):
                return "other", match.group("rest")
    # Many ATS templates put the heading and the first item on one line with
    # no colon at all.  Only an unambiguous heading may consume that line.
    for candidate in _PREFIX_HEADINGS:
        pattern = re.compile(
            rf"^\s*{re.escape(candidate)}\s+[\-:|]?\s*(?P<rest>\S.+)$",
            re.IGNORECASE,
        )
        found = pattern.match(line)
        if found is not None:
            return "required", found.group("rest")
    return None, line


def _importance(sentence: str, section: str) -> tuple[str, str]:
    if _PREFERRED_CUE.search(sentence):
        return "preferred", section
    if section == "preferred":
        return "preferred", section
    if section == "required" or _REQUIRED_CUE.search(sentence):
        return "required", section
    return "mentioned", section


def analyze_job(
    title: str,
    description: str,
    *,
    location_text: str | None = None,
    workplace_type: str | None = None,
) -> JobRequirements:
    """Analyze one posting into required/preferred/mentioned skills and ATS keywords."""
    body = plain_description(description)
    extractor = _extractor()
    importance_by_skill: dict[str, str] = {}
    phrase_by_skill: dict[str, str] = {}
    frequency: dict[str, int] = {}
    section_by_skill: dict[str, str] = {}
    min_years: dict[str, int] = {}
    sections_seen: list[str] = []
    section = "description"

    def consider(line: str) -> None:
        nonlocal section
        for sentence in _SENTENCE_SPLIT.split(line):
            text = sentence.strip()
            if not text:
                continue
            importance, observed_section = _importance(text, section)
            years = [
                int(match.group(1))
                for match in _YEARS_RE.finditer(text)
                if 0 < int(match.group(1)) <= 40
            ]
            for keyword_id, start, end in extractor.mentions_with_spans(text):
                # "No Java required" is evidence against the requirement, not
                # evidence for it.
                if is_negated(text, start, end):
                    continue
                phrase = text[start:end]
                frequency[keyword_id] = frequency.get(keyword_id, 0) + 1
                if years:
                    min_years[keyword_id] = max(
                        min_years.get(keyword_id, 0), max(years)
                    )
                if keyword_id not in phrase_by_skill:
                    phrase_by_skill[keyword_id] = phrase
                current = importance_by_skill.get(keyword_id)
                rank = _IMPORTANCE_RANK
                if current is None or rank[importance] > rank[current]:
                    importance_by_skill[keyword_id] = importance
                    section_by_skill[keyword_id] = observed_section or section
        if section not in sections_seen and section != "description":
            sections_seen.append(section)

    # The title is useful context but is never a hard requirement by itself.
    title_mentions = extractor.mentions(title or "")
    for keyword_id in title_mentions:
        frequency[keyword_id] = frequency.get(keyword_id, 0) + 1
        phrase_by_skill.setdefault(keyword_id, _canonical(keyword_id))
        importance_by_skill.setdefault(keyword_id, "mentioned")
        section_by_skill.setdefault(keyword_id, "title")

    for raw_line in body.splitlines():
        line = _BULLET_RE.sub("", raw_line).strip()
        if not line:
            continue
        inline_category, remainder = _inline_heading(line)
        if inline_category is not None:
            section = inline_category
            line = remainder
        else:
            category, remainder = _heading_category(line)
            if category is not None:
                section = category
                if remainder:
                    line = remainder
                else:
                    continue
        consider(line)

    required = sorted(
        (keyword for keyword, value in importance_by_skill.items() if value == "required"),
    )
    preferred = sorted(
        (keyword for keyword, value in importance_by_skill.items() if value == "preferred"),
    )
    mentioned = sorted(
        (keyword for keyword, value in importance_by_skill.items() if value == "mentioned"),
    )
    ats_keywords = tuple(
        AtsKeyword(
            keyword_id=keyword_id,
            canonical=_canonical(keyword_id),
            phrase=phrase_by_skill.get(keyword_id, _canonical(keyword_id)),
            importance=importance_by_skill[keyword_id],
            frequency=frequency.get(keyword_id, 1),
            section=section_by_skill.get(keyword_id, "description"),
        )
        for keyword_id in sorted(
            importance_by_skill,
            key=lambda value: (_IMPORTANCE_RANK[importance_by_skill[value]] * -1, value),
        )
    )
    scope = parse_location_scope(
        location_text, body, workplace_type=workplace_type
    )
    digest = analysis_hash_for(title, body, location_text, workplace_type)
    return JobRequirements(
        required_skills=tuple(required),
        preferred_skills=tuple(preferred),
        mentioned_skills=tuple(mentioned),
        min_years=dict(sorted(min_years.items())),
        phrases=_phrases(body),
        ats_keywords=ats_keywords,
        location_scope=scope,
        analysis_hash=digest,
        sections=tuple(sections_seen),
    )


_IMPORTANCE_RANK = {"mentioned": 0, "preferred": 1, "required": 2}


def _phrases(body: str, limit: int = 20) -> tuple[str, ...]:
    """Recurring 2-3 word phrases, so insights cover non-taxonomy vocabulary.

    This is deliberately frequency-based rather than a part-of-speech model:
    it is deterministic, cheap, and honest about what it is (a repeated phrase,
    not an extracted requirement).
    """
    counts: dict[str, int] = {}
    for line in body.splitlines():
        words = [
            match.group(0).lower().rstrip(".")
            for match in _PHRASE_WORD_RE.finditer(line)
            if len(match.group(0)) >= 3
            and match.group(0).lower() not in _PHRASE_STOP
        ]
        for size in (2, 3):
            for index in range(len(words) - size + 1):
                phrase = " ".join(words[index : index + size])
                counts[phrase] = counts.get(phrase, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return tuple(phrase for phrase, count in ranked[:limit] if count >= 2)


def analysis_hash_for(
    title: str,
    description: str,
    location_text: str | None = None,
    workplace_type: str | None = None,
) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "version": REQUIREMENTS_VERSION,
                "title": title,
                "description": description or "",
                "location": location_text or "",
                "workplace": workplace_type or "",
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def requirement_coverage(
    skills: Iterable[str],
    statuses: Mapping[str, str],
    required: Iterable[str],
) -> tuple[float | None, list[str]]:
    """Coverage of required skills by candidate strength.

    ``None`` means the posting has no confidently extracted requirements, so the
    caller must not hide it.  A skill marked ``not_relevant`` is excluded from
    the denominator rather than counted as missing.
    """
    from app.domain.services.matching import SKILL_STATUS_STRENGTH

    required_values = [str(skill) for skill in required if str(skill)]
    if not required_values:
        return None, []
    known = set(str(skill) for skill in skills)
    denominator = 0
    numerator = 0.0
    missing: list[str] = []
    for skill in required_values:
        status = statuses.get(skill)
        if status == "not_relevant":
            continue
        denominator += 1
        if status in SKILL_STATUS_STRENGTH:
            strength = SKILL_STATUS_STRENGTH[status]
            numerator += 1.0 if strength is None else float(strength)
        elif skill in known:
            numerator += 1.0
        else:
            missing.append(skill)
    if denominator == 0:
        return None, []
    return numerator / denominator, missing


__all__ = [
    "AtsKeyword",
    "JobRequirements",
    "REQUIREMENTS_VERSION",
    "analysis_hash_for",
    "analyze_job",
    "plain_description",
    "requirement_coverage",
]
