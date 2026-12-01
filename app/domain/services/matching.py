"""Matching strategies and scoring model (spec sec 11)."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from app.domain.models.common import Explanation, Reason
from app.domain.models.matching import DimensionScore, MatchContext, MatchScore, ScoringConfig
from app.domain.ports.matching import MatchingStrategy, ScoringModel
from app.domain.services.location_scope import candidate_countries, scope_allows
from app.domain.services.role_family import (
    ADJACENT_ROLE_FIT_CAP,
    UNRELATED_ROLE_FIT_CAP,
    candidate_role_families,
    capped_fit,
    role_verdict,
)
from app.domain.services.text import (
    one_to_one_coverage,
    sentence_units,
    stem,
    tokens_with_positions,
    weighted_cosine,
)
from app.domain.services.text import tokens as text_tokens

DIMENSIONS = [
    "skills_resume",
    "experience_seniority",
    "responsibilities",
    "location_workplace",
    "compensation",
    "freshness",
]
# Spec sec 10.3/11.3: how strongly each resume evidence level supports a skill.
EVIDENCE_STRENGTH = {
    "explicit_with_experience": 1.0,
    "explicit": 0.8,
    "inferred": 0.5,
    "limited": 0.3,
}
#: Spec sec 11.3: user status overrides evidence.  An explicit expert-level
#: answer scores above a plain "have experience", so the extra option changes
#: coverage rather than being cosmetic; existing have-experience answers are
#: rescaled from 1.0 to 0.9.
SKILL_STATUS_STRENGTH = {
    "extensive_experience": 1.0,
    "have_experience": 0.9,
    "learning": 0.4,
    "no_experience": 0.0,
    "not_relevant": None,
}
#: Spec sec 11.3: inverse document frequency is bounded so one rare skill can
#: sharpen coverage without dominating the whole dimension, and a ubiquitous
#: skill still contributes.
IDF_WEIGHT_MIN = 0.5
IDF_WEIGHT_MAX = 1.5
#: Lexical terms are weighted by their percentile in the recent posting pool.
#: A ubiquitous token contributes a tenth of a distinguishing one, so sharing
#: only boilerplate cannot look like sharing a real responsibility.
TOKEN_IDF_WEIGHT_MIN = 0.1
TOKEN_IDF_WEIGHT_MAX = 1.0
#: A token absent from the recent pool has no rarity evidence either way.
TOKEN_IDF_UNSEEN_WEIGHT = 0.55
DEFAULT_WEIGHTS = {
    # Location is a gate, not a tradeable preference: an ineligible posting is
    # removed before scoring, so it must not consume part of the fit budget.
    "skills_resume": 0.60,
    "experience_seniority": 0.15,
    "responsibilities": 0.05,
    "location_workplace": 0.0,
    "compensation": 0.05,
    "freshness": 0.15,
}
#: A posting that explicitly asks for more years than the candidate has can
#: still be inspected, but it must never outrank a role the candidate is
#: qualified for.  This is a ceiling on the weighted fit, not another weight.
#: It sits just below 0.35 so an uncapped 0.35 role wins a score tie.
BELOW_EXPERIENCE_FIT_CAP = 0.3499
#: A posting this old is very unlikely to produce a response.  Like the
#: experience floor, staleness is not allowed to be outvoted by a perfect skill
#: lexical match; it can still be inspected, but only below qualified fresh
#: roles.
STALE_AFTER_DAYS = 180
STALE_FIT_CAP = 0.3499
#: A posting with no description and no extracted requirements has no skill
#: evidence at all.  Excluding the missing 60% skills dimension renormalizes the
#: fit over freshness/experience and lets an off-target title lead the feed, so
#: that shape gets a ceiling until it has something to match against.
MISSING_JOB_EVIDENCE_FIT_CAP = 0.3499
#: A posting with text but no extracted required or preferred skills has only a
#: lexical overlap signal.  That is weak evidence for a skills-first feed, so it
#: cannot rank alongside postings that state the skills they need.
MISSING_JOB_SKILLS_FIT_CAP = 0.40
#: Location is enforced by ``location_prefs.job_in_area``.  Keeping it in the
#: dimensions preserves the explanation, but its weight is always zero.
GATE_DIMENSIONS = frozenset({"location_workplace"})
WEIGHTED_DIMENSIONS = tuple(
    dimension for dimension in DIMENSIONS if dimension not in GATE_DIMENSIONS
)
SENIORITY_RANK = {
    "intern": 0,
    "junior": 1,
    "entry": 1,
    "mid": 2,
    "intermediate": 2,
    "senior": 3,
    "lead": 4,
    "staff": 5,
    "principal": 5,
    "director": 6,
    "executive": 6,
}
#: Sentences considered by responsibilities alignment.  Each resume bullet is
#: assigned at most once (see ``text.one_to_one_coverage``), so a long resume
#: cannot satisfy every posting sentence it vaguely resembles.
_SENTENCE_TOP_K = 8
_MIN_YEARS_PATTERNS = (
    re.compile(
        r"(?:minimum|at least|min\.?|requires?|required)\s*(?:of\s*)?"
        r"(\d{1,2})\s*\+?\s*(?:years|yrs)",
        re.IGNORECASE,
    ),
    re.compile(r"(\d{1,2})\s*\+\s*(?:years|yrs)", re.IGNORECASE),
    re.compile(
        r"(\d{1,2})\s*\+?\s*(?:years|yrs)\s+(?:of\s+)?"
        r"(?:professional\s+|relevant\s+|hands-on\s+)?experience",
        re.IGNORECASE,
    ),
)
def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _tokens(text: object) -> set[str]:
    """Stemmed, stopword-filtered tokens (shared with the text pipeline)."""
    return text_tokens(text)


def _overlap(
    left: set[str],
    right: set[str],
    weights: Mapping[str, float] | None = None,
) -> float:
    return weighted_cosine(left, right, weights)


def _sentence_coverage(
    job_text: object,
    resume_text: object,
    token_idf: Mapping[str, float] | None = None,
) -> float | None:
    """How much of each job sentence is found in the best resume sentence.

    Dividing whole-description overlap by the smaller token set (the old
    behaviour) gave a short keyword-stuffed posting 1.0 against a long resume.
    Scoring each job sentence by the share of its own terms covered by its best
    resume sentence, then averaging the strongest ``k`` sentences, rewards a
    posting whose actual responsibilities match and ignores boilerplate.

    With ``token_idf`` the share is weighted by each term's percentile in the
    recent posting pool. A sentence of ubiquitous boilerplate that matches
    contributes far less than one sharing a distinguishing term, and dividing
    by the job sentence's own weight keeps the result comparable across roles.
    """
    job_sentences = sentence_units(
        job_text if isinstance(job_text, str) else "", responsibilities_only=True
    )
    resume_sentences = sentence_units(
        resume_text if isinstance(resume_text, str) else ""
    )
    if not job_sentences or not resume_sentences:
        return None

    def weight(token: str) -> float:
        if not token_idf:
            return 1.0
        # A phrase is only as distinctive as its most common word: a bigram
        # cannot smuggle a rare weight into a sentence made of boilerplate.
        if " " in token:
            parts = token.split()
            return min(weight(part) for part in parts) if parts else 1.0
        value = token_idf.get(token)
        return float(value) if isinstance(value, (int, float)) else TOKEN_IDF_UNSEEN_WEIGHT

    return one_to_one_coverage(
        job_sentences,
        resume_sentences,
        weights={token: weight(token) for token in set().union(*job_sentences)},
        top_k=_SENTENCE_TOP_K,
    )


def _dimension(
    strategy: MatchingStrategy,
    *,
    score: float | None,
    available: bool,
    summary: str,
    reasons: Sequence[Reason],
    weight: float,
) -> DimensionScore:
    return DimensionScore(
        dimension=strategy.dimension,
        strategy_id=strategy.id,
        strategy_version=strategy.version,
        score=max(0.0, min(1.0, score)) if score is not None else None,
        available=available,
        weight=weight,
        explanation=Explanation(summary=summary, reasons=list(reasons)),
    )


def normalize_weights(weights: Mapping[str, object]) -> dict[str, float]:
    """Normalize ranking weights; location is always removed from the budget.

    Old profiles stored location as a normal weight (often a large one).  That
    expressed relocation as a tradeoff, which is the wrong model.  A legacy
    location weight resets the ranking weights to the new skills-first defaults;
    new saves omit location entirely.
    """
    raw_location = weights.get("location_workplace")
    if (
        isinstance(raw_location, (int, float))
        and not isinstance(raw_location, bool)
        and raw_location > 0
    ):
        return dict(DEFAULT_WEIGHTS)
    merged = dict(DEFAULT_WEIGHTS)
    for dimension in DIMENSIONS:
        raw = weights.get(dimension)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
            merged[dimension] = float(raw)
    for dimension in GATE_DIMENSIONS:
        merged[dimension] = 0.0
    total = sum(merged.values())
    if total <= 0:
        return dict(DEFAULT_WEIGHTS)
    # Normalization must be idempotent: results are read back from JSON and
    # normalized again on every matching run.  Rounding each share can put the
    # sum a few ulps off 1, and re-dividing by that sum would change the value
    # a second time.  Treat a sum already within tolerance as normalized.
    if abs(total - 1.0) <= 1e-9:
        return {dimension: round(merged[dimension], 12) for dimension in DIMENSIONS}
    return {
        dimension: round(merged[dimension] / total, 12) for dimension in DIMENSIONS
    }


def skill_idf_weights(
    document_frequencies: Mapping[str, int], total_documents: int
) -> dict[str, float]:
    """IDF weights from how many stored postings mention each skill.

    ``idf = log((N + 1) / (df + 1))`` is normalized across the observed skills
    into the spec's 0.5-1.5 band, so the rarest skill gets 1.5 and the most
    common gets 0.5. With one distinct frequency every weight is neutral. The
    result depends only on the frequency map and corpus size, never on dict
    order, so a recompute is deterministic.
    """
    if not document_frequencies:
        return {}
    total = max(1, int(total_documents))
    raw = {
        str(skill): math.log((total + 1) / (max(0, int(df)) + 1))
        for skill, df in document_frequencies.items()
    }
    low = min(raw.values())
    high = max(raw.values())
    if high - low < 1e-12:
        return {skill: 1.0 for skill in raw}
    span = high - low
    return {
        skill: round(
            IDF_WEIGHT_MIN
            + (value - low) / span * (IDF_WEIGHT_MAX - IDF_WEIGHT_MIN),
            6,
        )
        for skill, value in raw.items()
    }


def token_idf_weights(texts: Sequence[object]) -> dict[str, float]:
    """Percentile-calibrated token weights from a recent posting pool.

    Each token's raw ``log((N + 1) / (df + 1))`` is mapped to its percentile
    among the pool's tokens: the most ubiquitous token gets 0.1 and the rarest
    1.0. Ties share a weight, and the result depends only on the texts, so a
    recompute produces identical scores.  Surface spellings are included as
    aliases of their stem so a caller holding either form finds the weight.
    """
    document_frequencies: dict[str, int] = {}
    surfaces: dict[str, set[str]] = {}
    documents = 0
    for text in texts:
        tokens = _tokens(text)
        if not tokens:
            continue
        documents += 1
        for token in tokens:
            document_frequencies[token] = document_frequencies.get(token, 0) + 1
        if isinstance(text, str):
            for surface, _start, _end in tokens_with_positions(text):
                surfaces.setdefault(stem(surface), set()).add(surface)
    if not document_frequencies or documents == 0:
        return {}
    raw = {
        token: math.log((documents + 1) / (count + 1))
        for token, count in document_frequencies.items()
    }
    distinct = sorted(set(raw.values()))
    if len(distinct) == 1:
        return {token: TOKEN_IDF_WEIGHT_MAX for token in raw}
    ranks = {value: index / (len(distinct) - 1) for index, value in enumerate(distinct)}
    weights = {
        token: round(
            TOKEN_IDF_WEIGHT_MIN
            + ranks[value] * (TOKEN_IDF_WEIGHT_MAX - TOKEN_IDF_WEIGHT_MIN),
            6,
        )
        for token, value in raw.items()
    }
    for token, spellings in surfaces.items():
        weight = weights.get(token)
        if weight is None:
            continue
        for surface in spellings:
            weights.setdefault(surface, weight)
    return weights


def _token_idf(profile: Any) -> Mapping[str, float]:
    weights = getattr(profile, "token_idf", None)
    return weights if isinstance(weights, Mapping) else {}


def _skill_idf(profile: Any, skill: object) -> float:
    """The corpus weight for one skill; neutral when the corpus is unavailable."""
    weights = getattr(profile, "skill_idf", None) or {}
    if not isinstance(weights, Mapping):
        return 1.0
    raw = weights.get(str(skill))
    return float(raw) if isinstance(raw, (int, float)) else 1.0


def stated_min_years(description: object) -> int | None:
    """The strongest explicit minimum-years requirement in a posting.

    Only phrases that signal a requirement count; a bare "5 years" in a
    company blurb is not enough to gate an otherwise relevant role.
    """
    if not isinstance(description, str) or not description:
        return None
    found: list[int] = []
    for pattern in _MIN_YEARS_PATTERNS:
        for match in pattern.finditer(description):
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 0 < value <= 40:
                found.append(value)
    return max(found) if found else None


def skill_strength(profile: Any, skill: object) -> float:
    """How strongly the candidate covers one skill, including overrides."""
    cand_skills = set(getattr(profile, "skills", []) or [])
    evidence = getattr(profile, "skill_evidence", None) or {}
    statuses = getattr(profile, "skill_status", None) or {}
    status = statuses.get(str(skill)) if isinstance(statuses, Mapping) else None
    if status in SKILL_STATUS_STRENGTH:
        override = SKILL_STATUS_STRENGTH[status]
        return float(override) if override is not None else 0.0
    if skill not in cand_skills:
        return 0.0
    if isinstance(evidence, Mapping) and skill in evidence:
        return EVIDENCE_STRENGTH.get(str(evidence[skill]), 0.8)
    return 1.0


def required_skill_coverage(
    profile: Any, required: Sequence[object]
) -> tuple[float | None, list[str]]:
    """Coverage of confidently extracted required skills, or ``None``.

    ``None`` means there is nothing to gate on; a job with no required skills
    must never be hidden for missing them.
    """
    statuses = getattr(profile, "skill_status", None) or {}
    active = [
        str(skill)
        for skill in required
        if statuses.get(str(skill)) != "not_relevant"
    ]
    if not active:
        return None, []
    missing = [skill for skill in active if skill_strength(profile, skill) == 0.0]
    return 1.0 - len(missing) / len(active), missing


class SkillsResumeStrategy(MatchingStrategy):
    id = "match.skills_resume"
    version = "1.6.0"
    dimension = "skills_resume"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        statuses = getattr(profile, "skill_status", None) or {}
        req = _as_list(job.get("required_skills"))
        pref = _as_list(job.get("preferred_skills"))
        excluded = {skill for skill in req + pref if statuses.get(skill) == "not_relevant"}
        req = [skill for skill in req if skill not in excluded]
        pref = [skill for skill in pref if skill not in excluded]

        def coverage(skills: list[object]) -> float:
            if not skills:
                return 1.0
            weights = [_skill_idf(profile, skill) for skill in skills]
            total = sum(weights)
            if total <= 0:
                return 0.0
            return sum(
                weight * skill_strength(profile, skill)
                for weight, skill in zip(weights, skills, strict=True)
            ) / total

        cov_req = coverage(req)
        cov_pref = coverage(pref)
        lexical = _sentence_coverage(
            job.get("description_text"),
            getattr(profile, "resume_text", ""),
            _token_idf(profile),
        )
        if lexical is None:
            lexical = _overlap(
                _tokens(getattr(profile, "resume_text", "")),
                _tokens(job.get("description_text")),
                _token_idf(profile),
            )
        if req and pref:
            score = 0.90 * (0.80 * cov_req + 0.20 * cov_pref) + 0.10 * lexical
        elif req:
            score = 0.90 * cov_req + 0.10 * lexical
        elif pref:
            score = 0.90 * cov_pref + 0.10 * lexical
        else:
            score = lexical
        available = bool(req or pref or lexical)
        if not available:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no skills or text to compare",
                reasons=[Reason(code="skills.unavailable", message="no skill or text data")],
                weight=0.60,
            )
        missing = [
            skill
            for skill in req
            if skill_strength(profile, skill) == 0 and skill not in excluded
        ]
        reasons: list[Reason] = []
        if missing:
            shown = ", ".join(str(skill) for skill in missing[:6])
            reasons.append(Reason(code="skills.missing", message=f"missing required: {shown}"))
        else:
            reasons.append(Reason(code="skills.ok", message="all required skills covered"))
        if excluded:
            reasons.append(
                Reason(
                    code="skills.excluded",
                    message=f"{len(excluded)} skill(s) marked not relevant were ignored",
                )
            )
        status_overrides = [skill for skill in req + pref if str(skill) in statuses]
        if status_overrides:
            reasons.append(
                Reason(
                    code="skills.user_status",
                    message=f"{len(status_overrides)} skill status override(s) applied",
                )
            )
        reasons.append(
            Reason(code="skills.lexical", message=f"resume/job text overlap {lexical:.0%}")
        )
        return _dimension(
            self,
            score=score,
            available=True,
            summary="required and preferred skills coverage",
            reasons=reasons,
            weight=0.60,
        )


class ExperienceSeniorityStrategy(MatchingStrategy):
    id = "match.experience_seniority"
    version = "1.2.0"
    dimension = "experience_seniority"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        years = getattr(profile, "years_experience_total", None)
        preferences = getattr(profile, "preferences", None) or {}
        candidate_rank = SENIORITY_RANK.get(str(preferences.get("seniority", "")).lower())
        if candidate_rank is None and isinstance(years, (int, float)):
            candidate_rank = 1 if years < 2 else 2 if years < 5 else 3 if years < 9 else 4
        job_rank = SENIORITY_RANK.get(str(job.get("seniority", "")).lower())

        parts: list[tuple[float, float]] = []  # (score, part weight)
        reasons: list[Reason] = []
        if candidate_rank is not None and job_rank is not None:
            distance = abs(job_rank - candidate_rank)
            if distance == 0:
                seniority = 1.0
            elif distance == 1:
                seniority = 0.55 if job_rank > candidate_rank else 0.7
            elif distance == 2:
                seniority = 0.3
            else:
                seniority = 0.1
            parts.append((seniority, 0.5))
            reasons.append(
                Reason(
                    code="experience.seniority",
                    message=f"job seniority is {distance} step(s) away",
                )
            )

        minimum = stated_min_years(job.get("description_text"))
        if isinstance(years, (int, float)) and minimum:
            if years < minimum:
                years_fit = max(0.0, years / minimum) ** 1.5
                reasons.append(
                    Reason(
                        code="experience.below_minimum",
                        message=(
                            f"{years:g} years against {minimum}+ requested; "
                            f"fit capped at {BELOW_EXPERIENCE_FIT_CAP:.0%}"
                        ),
                    )
                )
            else:
                years_fit = 1.0
                reasons.append(
                    Reason(
                        code="experience.years",
                        message=f"{years:g} years against {minimum}+ requested",
                    )
                )
            parts.append((years_fit, 0.3))

        candidate_titles = [str(title) for title in _as_list(getattr(profile, "titles", []))]
        # Role family, not word overlap: "DevOps Engineer" and "Software
        # Engineer" share a word but are different jobs.
        role = role_verdict(
            job.get("title"), candidate_role_families(candidate_titles)
        )
        if candidate_titles and role.relevance is not None:
            parts.append((role.relevance, 0.2))
            reasons.append(
                Reason(
                    code="experience.role_family",
                    message=f"{role.label()} role",
                )
            )
        elif candidate_titles:
            # An unclassifiable title keeps the previous lexical signal rather
            # than dropping the experience dimension entirely.
            title_fit = _overlap(
                _tokens(job.get("title")),
                set().union(*(_tokens(title) for title in candidate_titles)),
            )
            parts.append((title_fit, 0.2))
            reasons.append(
                Reason(code="experience.title", message=f"title overlap {title_fit:.0%}")
            )

        if not parts:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no experience data",
                reasons=[Reason(code="experience.unavailable", message="no stated experience")],
                weight=0.15,
            )
        score = sum(value * weight for value, weight in parts) / sum(
            weight for _value, weight in parts
        )
        return _dimension(
            self,
            score=score,
            available=True,
            summary="seniority, years and title fit",
            reasons=reasons,
            weight=0.15,
        )


class ResponsibilitiesStrategy(MatchingStrategy):
    id = "match.responsibilities"
    version = "1.4.0"
    dimension = "responsibilities"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        job_tokens = _tokens(job.get("description_text"))
        resume_tokens = _tokens(getattr(profile, "resume_text", ""))
        available = bool(job_tokens and resume_tokens)
        if not available:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no responsibilities text",
                reasons=[Reason(code="responsibilities.unavailable", message="missing text")],
                weight=0.05,
            )
        score = _sentence_coverage(
            job.get("description_text"),
            getattr(profile, "resume_text", ""),
            _token_idf(profile),
        )
        if score is None:
            score = _overlap(job_tokens, resume_tokens, _token_idf(profile))
        return _dimension(
            self,
            score=score,
            available=True,
            summary="best-matching responsibilities against resume",
            reasons=[
                Reason(
                    code="responsibilities.overlap",
                    message=(
                        f"{score:.0%} of the strongest job sentences' terms "
                        "appear in the resume"
                    ),
                )
            ],
            weight=0.05,
        )


class LocationWorkplaceStrategy(MatchingStrategy):
    id = "match.location_workplace"
    version = "1.1.0"
    dimension = "location_workplace"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        workplace = str(job.get("workplace_type") or "unknown").lower()
        location_text = _location_text(job.get("locations"))
        preferences = getattr(profile, "preferences", None) or {}
        wanted_types = {
            str(value).lower() for value in _as_list(preferences.get("workplace_types"))
        }
        remote_ok = bool(preferences.get("remote_ok")) or "remote" in wanted_types
        wanted_locations = [str(value).lower() for value in _as_list(preferences.get("locations"))]
        if workplace == "unknown" and not location_text:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no location data",
                reasons=[Reason(code="location.unavailable", message="job location unknown")],
                weight=0.0,
            )

        reasons: list[Reason] = []
        workplace_score = 0.7
        if workplace == "remote":
            workplace_score = 1.0 if remote_ok else 0.2
            requirements = job.get("requirements")
            scope = (
                requirements.get("location_scope")
                if isinstance(requirements, Mapping)
                else {}
            )
            allowed = scope_allows(scope, candidate_countries(preferences))
            if allowed is False:
                workplace_score = 0.0
                restriction = (
                    str(scope.get("restriction_text") or "another country")
                    if isinstance(scope, Mapping)
                    else "another country"
                )
                reasons.append(
                    Reason(
                        code="location.restricted",
                        message=f"remote, but restricted to {restriction}",
                    )
                )
        elif wanted_types:
            workplace_score = 1.0 if workplace in wanted_types else 0.3
        reasons.append(
            Reason(
                code="location.workplace",
                message=f"job is {workplace}; preference {', '.join(sorted(wanted_types)) or 'unset'}",
            )
        )

        location_score = 0.7
        if wanted_locations and location_text:
            matched = any(item in location_text or location_text in item for item in wanted_locations)
            location_score = 1.0 if matched else (0.5 if preferences.get("relocation") else 0.2)
            reasons.append(
                Reason(
                    code="location.match",
                    message=("location matches" if matched else "location differs from preference"),
                )
            )
        elif not wanted_locations:
            reasons.append(
                Reason(code="location.open", message="no location preference; neutral score")
            )

        score = 0.6 * workplace_score + 0.4 * location_score
        return _dimension(
            self,
            score=score,
            available=True,
            summary="workplace and location preferences",
            reasons=reasons,
            weight=0.0,
        )


class CompensationStrategy(MatchingStrategy):
    id = "match.compensation"
    version = "1.1.0"
    dimension = "compensation"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        low, high = _salary_bounds(job.get("salary"))
        if low is None and high is None:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no salary data",
                reasons=[Reason(code="compensation.unavailable", message="salary not listed")],
                weight=0.05,
            )
        low = low if low is not None else high
        high = high if high is not None else low
        assert low is not None and high is not None
        preferences = getattr(profile, "preferences", None) or {}
        target = _number(preferences.get("desired_salary_target"))
        minimum = _number(preferences.get("desired_salary_min"))
        if target is None and minimum is None:
            return _dimension(
                self,
                score=0.6,
                available=True,
                summary="salary listed, no target",
                reasons=[Reason(code="compensation.no_target", message="no salary target set")],
                weight=0.05,
            )
        target = target if target is not None else minimum
        minimum = minimum if minimum is not None else target
        assert target is not None and minimum is not None
        if high >= target:
            score = 1.0
        elif high >= minimum:
            span = max(1.0, target - minimum)
            score = 0.6 + 0.4 * (high - minimum) / span
        else:
            score = max(0.0, 0.6 * (high / max(1.0, minimum)))
        return _dimension(
            self,
            score=score,
            available=True,
            summary="salary against target",
            reasons=[
                Reason(
                    code="compensation.fit",
                    message=f"posted {low:g}–{high:g}; target {target:g}",
                )
            ],
            weight=0.05,
        )


class FreshnessStrategy(MatchingStrategy):
    id = "match.freshness"
    version = "1.2.0"
    dimension = "freshness"

    def score(  # type: ignore[override]
        self, profile: Any, job: Mapping[str, Any], ctx: MatchContext
    ) -> DimensionScore:
        value = job.get("posted_at") or job.get("first_seen_at") or job.get("updated_at_hint")
        when = _parse_datetime(value)
        if when is None:
            return _dimension(
                self,
                score=None,
                available=False,
                summary="no posting date",
                reasons=[Reason(code="freshness.unavailable", message="posting date unknown")],
                weight=0.15,
            )
        now = ctx.now or datetime.now(UTC)
        age_days = max(0.0, (now - when).total_seconds() / 86400)
        score = math.exp(-math.log(2) * age_days / 14)
        reasons = [
            Reason(code="freshness.age", message=f"posted {age_days:.0f} day(s) ago")
        ]
        if age_days > STALE_AFTER_DAYS:
            reasons.append(
                Reason(
                    code="freshness.stale",
                    message=(
                        f"posted {age_days:.0f} day(s) ago; "
                        f"fit capped at {STALE_FIT_CAP:.0%}"
                    ),
                )
            )
        return _dimension(
            self,
            score=score,
            available=True,
            summary="posting age",
            reasons=reasons,
            weight=0.15,
        )


class WeightedScoringModel(ScoringModel):
    id = "fit.weighted_v1"
    version = "1.11.0"

    def evaluate(  # type: ignore[override]
        self,
        profile: Any,
        job: Mapping[str, Any],
        prefs: Any,
        strategies: Sequence[MatchingStrategy],
        cfg: ScoringConfig,
    ) -> MatchScore:
        weights = normalize_weights(cfg.weights)
        now = datetime.now(UTC)
        dim_scores = [
            strategy.score(profile, job, MatchContext(now=now))  # type: ignore[arg-type]
            for strategy in strategies
        ]
        numerator = 0.0
        denominator = 0.0
        for dimension in dim_scores:
            weight = weights.get(dimension.dimension, dimension.weight)
            if dimension.available and dimension.score is not None:
                numerator += weight * dimension.score
                denominator += weight
        fit = numerator / denominator if denominator > 0 else 0.0
        below_experience = any(
            dimension.dimension == "experience_seniority"
            and dimension.explanation is not None
            and any(
                reason.code == "experience.below_minimum"
                for reason in dimension.explanation.reasons
            )
            for dimension in dim_scores
        )
        stale = any(
            dimension.dimension == "freshness"
            and dimension.explanation is not None
            and any(
                reason.code == "freshness.stale"
                for reason in dimension.explanation.reasons
            )
            for dimension in dim_scores
        )
        job_has_skills = bool(
            _as_list(job.get("required_skills")) or _as_list(job.get("preferred_skills"))
        )
        job_has_text = bool(str(job.get("description_text") or "").strip())
        candidate_has_evidence = bool(
            getattr(profile, "skills", None) or getattr(profile, "resume_text", "")
        )
        missing_job_evidence = (
            candidate_has_evidence and not job_has_skills and not job_has_text
        )
        missing_job_skills = candidate_has_evidence and not job_has_skills
        if below_experience or stale or missing_job_evidence:
            fit = min(
                fit,
                max(
                    BELOW_EXPERIENCE_FIT_CAP,
                    STALE_FIT_CAP,
                    MISSING_JOB_EVIDENCE_FIT_CAP,
                ),
            )
        elif missing_job_skills:
            fit = min(fit, MISSING_JOB_SKILLS_FIT_CAP)
        # The role itself is a ceiling, not another tradeable weight: a
        # DevOps role must not out-score a software role for a software
        # engineer, and a security-guard posting must not be recommended.
        verdict = role_verdict(
            job.get("title"),
            candidate_role_families(
                [str(title) for title in _as_list(getattr(profile, "titles", []))]
            ),
        )
        capped = capped_fit(fit, verdict)
        role_reasons: list[Reason] = []
        if capped is not None and capped < fit:
            if verdict.unrelated:
                message = (
                    f"{verdict.label()} role is outside your background; "
                    f"fit capped at {UNRELATED_ROLE_FIT_CAP:.0%}"
                )
            else:
                message = (
                    f"{verdict.label()} role is adjacent; "
                    f"fit capped at {ADJACENT_ROLE_FIT_CAP:.0%}"
                )
            role_reasons.append(
                Reason(
                    code="role.unrelated" if verdict.unrelated else "role.adjacent",
                    message=message,
                )
            )
            fit = capped
        coverage = denominator / sum(weights.values()) if weights else 0.0
        return MatchScore(
            model_id=self.id,
            model_version=self.version,
            fit_score=max(0.0, min(1.0, fit)),
            dimension_coverage=max(0.0, min(1.0, coverage)),
            dimensions=dim_scores,
            explanation=Explanation(
                summary="fit score (heuristic)", reasons=role_reasons
            ),
            weights=weights,
            evaluated_at=now,
        )


def _location_text(locations: object) -> str:
    parts: list[str] = []
    for entry in _as_list(locations):
        if isinstance(entry, Mapping):
            parts.extend(
                str(entry[key])
                for key in ("name", "city", "region", "state", "country")
                if entry.get(key)
            )
        elif entry:
            parts.append(str(entry))
    return ", ".join(parts).lower()


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"\d[\d,]*", value)
        if match:
            return float(match.group(0).replace(",", ""))
    return None


def _salary_bounds(salary: object) -> tuple[float | None, float | None]:
    if isinstance(salary, Mapping):
        # Stored jobs use SalaryRange's annualized_*/min_amount keys; raw
        # dictionaries and fixtures may use min/max. Annualized values are
        # preferred because preferences are expressed per year.
        low = _number(
            salary.get("annualized_min")
            or salary.get("min")
            or salary.get("minimum")
            or salary.get("min_amount")
            or salary.get("amount")
        )
        high = _number(
            salary.get("annualized_max")
            or salary.get("max")
            or salary.get("maximum")
            or salary.get("max_amount")
            or salary.get("amount")
        )
        return low, high
    value = _number(salary)
    return value, value


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(value[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
