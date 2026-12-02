"""Structured posting features derived from the title and description.

These are deliberately separate from the skill taxonomy: the taxonomy answers
"which concrete skills does this posting require", while these features answer
"what kind of role is this, where does it sit, and what experience floor does
it state".  Both are stored per posting so search, ranking and discovery can
reuse one analysis instead of re-parsing descriptions.

Only explicit evidence is asserted.  A posting with no stated experience floor
stores ``None`` rather than a guessed number.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.domain.services.role_family import role_family

FEATURES_VERSION = "job_features.v1"

#: A one-year grace period is stored with the floor rather than subtracted from
#: it, so callers can choose how strictly to apply the stated requirement.
EXPERIENCE_LEEWAY_YEARS = 1.0

#: Broad category and the department label shown to readers, keyed by the
#: existing role-family classifier.  Families stay the finer-grained
#: subcategory; this mapping only groups them for navigation and filters.
_FAMILY_META: dict[str, tuple[str, str]] = {
    "software": ("engineering", "Engineering"),
    "data": ("engineering", "Data & Analytics"),
    "infrastructure": ("engineering", "Engineering"),
    "systems_engineering": ("engineering", "Engineering"),
    "security_engineering": ("engineering", "Security"),
    "quality": ("engineering", "Engineering"),
    "embedded": ("engineering", "Engineering"),
    "management": ("management", "Engineering"),
    "engineering_other": ("engineering", "Engineering"),
    "business_management": ("business", "Operations"),
    "protective_services": ("protective_services", "Security"),
    "sales": ("sales", "Sales"),
    "healthcare": ("healthcare", "Healthcare"),
    "education": ("education", "Education"),
    "finance": ("finance", "Finance"),
    "legal": ("legal", "Legal"),
    "marketing": ("marketing", "Marketing"),
    "customer_support": ("customer_support", "Customer Support"),
    "food_service": ("food_service", "Food Service"),
    "trades": ("trades", "Trades"),
    "logistics": ("logistics", "Logistics"),
    "administration": ("administration", "Administration"),
    "human_resources": ("human_resources", "Human Resources"),
    "other": ("other", "General"),
}

_NUMBER = r"(\d{1,2}(?:\.\d)?)"
_EXPERIENCE_TAIL = r"(?:\s+of)?(?:\s+[a-z][a-z\-]*){0,4}\s+experience\b"

_RANGE_RE = re.compile(
    rf"{_NUMBER}\s*(?:-|–|—|\bto\b)\s*{_NUMBER}\s*(?:\+)?\s*"
    rf"(?:years?|yrs?){_EXPERIENCE_TAIL}",
    re.IGNORECASE,
)
_MIN_RE = re.compile(
    rf"(?:at\s+least|minimum(?:\s+of)?|min\.?|requires?|must\s+have)\s*"
    rf"{_NUMBER}\s*\+?\s*(?:years?|yrs?){_EXPERIENCE_TAIL}",
    re.IGNORECASE,
)
_PLUS_RE = re.compile(
    rf"{_NUMBER}\s*\+\s*(?:years?|yrs?){_EXPERIENCE_TAIL}",
    re.IGNORECASE,
)
_GENERAL_RE = re.compile(
    rf"{_NUMBER}\s*(?:years?|yrs?){_EXPERIENCE_TAIL}",
    re.IGNORECASE,
)
#: Text before a floor that usually means the writer is describing the company,
#: not the candidate.  "Our team has 20 years of experience" is not a gate.
_COMPANY_CONTEXT_RE = re.compile(
    r"\b(?:our|the)\s+(?:company|team|firm|agency|business)\b"
    r"|\b(?:company|team|firm|agency|business)\s+(?:has|have|with|of)\b"
    r"|\b(?:founded|history|since)\b"
    r"|\bwe\s+(?:have|were)\b",
    re.IGNORECASE,
)
_MAX_YEARS = 40.0


@dataclass(frozen=True, slots=True)
class ExperienceFloor:
    """The stated experience gate, with an explicit leeway for judgement."""

    min_years: float | None = None
    max_years: float | None = None
    leeway_years: float = EXPERIENCE_LEEWAY_YEARS
    confidence: float = 0.0
    evidence: str = ""

    @property
    def effective_min_years(self) -> float | None:
        if self.min_years is None:
            return None
        return max(0.0, self.min_years - self.leeway_years)

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_years": self.min_years,
            "max_years": self.max_years,
            "leeway_years": self.leeway_years,
            "effective_min_years": self.effective_min_years,
            "confidence": self.confidence,
            "evidence": self.evidence,
        }


@dataclass(frozen=True, slots=True)
class JobFeatures:
    role_family: str
    category: str
    subcategory: str
    department: str
    seniority: str = "unknown"
    employment_type: str = "unknown"
    workplace_type: str = "unknown"
    experience: ExperienceFloor = field(default_factory=ExperienceFloor)
    version: str = FEATURES_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "role_family": self.role_family,
            "category": self.category,
            "subcategory": self.subcategory,
            "department": self.department,
            "seniority": self.seniority,
            "employment_type": self.employment_type,
            "workplace_type": self.workplace_type,
            "experience": self.experience.to_dict(),
        }


def _number(value: str) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0 or parsed > _MAX_YEARS:
        return None
    return parsed


def _evidence(sentence: str) -> str:
    return re.sub(r"\s+", " ", sentence).strip()[:180]


def experience_floor(description: str | None) -> ExperienceFloor:
    """The first explicit overall experience floor in the posting.

    Per-skill lines such as "3+ years with Go" are intentionally not treated as
    an overall floor; this reads only sentences that say "years of experience"
    (or an explicit minimum/range of such experience).
    """
    body = description or ""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", body):
        text = sentence.strip()
        if not text:
            continue
        for pattern, confidence, is_range in (
            (_RANGE_RE, 0.9, True),
            (_MIN_RE, 0.9, False),
            (_PLUS_RE, 0.7, False),
            (_GENERAL_RE, 0.6, False),
        ):
            match = pattern.search(text)
            if match is None:
                continue
            if _COMPANY_CONTEXT_RE.search(text[: match.start()]):
                continue
            low = _number(match.group(1))
            if low is None:
                continue
            high = _number(match.group(2)) if is_range else None
            if is_range and high is None:
                continue
            if is_range and high is not None and high < low:
                low, high = high, low
            return ExperienceFloor(
                min_years=low,
                max_years=high,
                confidence=confidence,
                evidence=_evidence(text),
            )
    return ExperienceFloor()


def _clean_department(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:80]


def _infer_seniority(title: str) -> str:
    """A small fallback for callers that do not already have the column."""
    lowered = title.lower()
    for pattern, label in (
        ("intern", "intern"),
        ("entry level", "entry"),
        ("junior", "entry"),
        ("principal", "principal"),
        ("staff", "staff"),
        ("director", "director"),
        ("head of", "director"),
        ("vp", "director"),
        ("chief", "executive"),
        ("cto", "executive"),
        ("ceo", "executive"),
        ("manager", "manager"),
        ("senior", "senior"),
        ("sr.", "senior"),
        ("lead", "senior"),
        ("mid", "mid"),
        ("intermediate", "mid"),
    ):
        if pattern in lowered:
            return label
    return "unknown"


def extract_job_features(
    title: str,
    description: str | None,
    *,
    seniority: str = "unknown",
    employment_type: str = "unknown",
    workplace_type: str = "unknown",
    source_department: object = None,
) -> dict[str, Any]:
    """Build the stored feature record for one posting.

    ``source_department`` is an ATS-provided department when the connector has
    one; it wins over the title-derived label because it is employer data.
    """
    family = role_family(title)
    category, inferred_department = _FAMILY_META.get(
        family, _FAMILY_META["other"]
    )
    department = _clean_department(source_department) or inferred_department
    resolved_seniority = (
        seniority if str(seniority or "unknown") != "unknown" else _infer_seniority(title)
    )
    return JobFeatures(
        role_family=family,
        category=category,
        subcategory=family,
        department=department,
        seniority=str(resolved_seniority or "unknown"),
        employment_type=str(employment_type or "unknown"),
        workplace_type=str(workplace_type or "unknown"),
        experience=experience_floor(description),
    ).to_dict()


def features_from_payload(
    payload: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    """The features mapping stored in a job payload, or an empty mapping."""
    if not isinstance(payload, Mapping):
        return {}
    features = payload.get("features")
    return features if isinstance(features, Mapping) else {}
