"""Role-family relevance for ranking (spec sec 11).

Token overlap is not role fit: "DevOps Engineer" and "Software Engineer" share
the word *Engineer*, and a "Security Guard" posting has no engineering terms at
all yet still scored on freshness and description overlap.  That is how a
software engineer's feed filled with infrastructure and protective-services
roles.

This module classifies a posting title into a role family and compares it with
the families the candidate's own titles imply:

* same family   -> rank first, no fit cap
* adjacent      -> rank after every same-family role, fit capped
* unrelated     -> not part of the shortlist at all (search still finds it)
* unknown title -> neutral, never hidden or capped

Titles are classified in two passes.  Strong engineering tokens
("software", "developer", "data engineer", "devops") win first, because an
organisation name in the title ("Director I Software Engineering (Claims)")
must not let a non-engineering vocabulary word decide the family.  The
ordered patterns below handle the rest, most specific first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: An adjacent engineering family can still be inspected, but it must never
#: present itself as a strong fit or outrank a role in the candidate's family.
ADJACENT_ROLE_FIT_CAP = 0.45
#: A posting outside the candidate's role area is not a recommendation.
UNRELATED_ROLE_FIT_CAP = 0.10

FAMILY_LABELS = {
    "software": "software engineering",
    "data": "data / ML",
    "infrastructure": "infrastructure / DevOps",
    "systems_engineering": "systems engineering",
    "security_engineering": "security engineering",
    "quality": "quality engineering",
    "embedded": "embedded engineering",
    "management": "engineering management",
    "business_management": "business management",
    "engineering_other": "another engineering discipline",
    "protective_services": "protective services",
    "sales": "sales",
    "healthcare": "healthcare",
    "education": "education",
    "finance": "finance",
    "legal": "legal",
    "marketing": "marketing",
    "customer_support": "customer support",
    "food_service": "food service",
    "trades": "the trades",
    "logistics": "logistics",
    "administration": "administration",
    "human_resources": "human resources",
    "other": "an unclassified role",
}

#: Engineering vocabulary that decides the family before any other word.
_STRONG_TOKENS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "data",
        re.compile(
            r"\b(data engineer|data scientist|data analyst|machine learning|"
            r"ml engineer|data architect|data warehouse|business intelligence|"
            r"bi developer|data quality|databricks)\b"
        ),
    ),
    (
        "software",
        re.compile(
            r"\b(software|developer|full[- ]?stack|back[ -]?end|programmer|"
            r"computer scientist)\b"
        ),
    ),
    (
        "infrastructure",
        re.compile(
            r"\b(devops|dev ops|sre|site reliability|data cent(?:er|re)|"
            r"network operations|noc|sharepoint)\b"
        ),
    ),
)

_SALES_VOCAB = re.compile(
    r"\b(sales|account executive|account manager|business development|"
    r"sdr|bdr|customer success|pre-?sales)\b"
)

#: QA vocabulary wins over a borrowed "Software": a software QA specialist is
#: quality engineering, not a software-engineering role.
_QUALITY_VOCAB = re.compile(
    r"\b(qa|quality assurance|software tester|test analyst|test specialist|"
    r"automation tester|validation engineer|verification engineer)\b"
)

#: Most specific first: "Security Guard" must be protective services before
#: "security" reaches the engineering family, and "Sales Engineer" is sales.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "protective_services",
        re.compile(
            r"\b(security guard|security officer|security agent|guard|doorman|"
            r"bouncer|loss prevention|patrol|surveillance|security specialist)\b"
        ),
    ),
    (
        "sales",
        _SALES_VOCAB,
    ),
    (
        "healthcare",
        re.compile(
            r"\b(nurse|nursing|physician|doctor|clinician|caregiver|medical assistant|"
            r"pharmacist|pharmacy|pharmacy technician|therapist|physical therapy|"
            r"occupational therapy|dental|dentist|surgeon|paramedic|radiologist|"
            r"phlebotomist|sonographer|hygienist|home health|home health aide|"
            r"health aide|veterinary|optician|medical|patient|patient care|clinical|"
            r"mental health|behavior analyst|bcba|audiologist|speech language|"
            r"dietitian|dietary aide)\b"
        ),
    ),
    (
        "education",
        re.compile(
            r"\b(teacher|professor|faculty|instructor|tutor|lecturer|educator|"
            r"pilates|yoga|fitness|personal trainer|coach|teaching assistant)\b"
        ),
    ),
    (
        "finance",
        re.compile(
            r"\b(finance|accountant|bookkeeper|financial analyst|financial advisor|auditor|"
            r"controller|tax preparer|payroll|insurance|underwriter|claims|"
            r"loan|mortgage|banker|teller|loss control|surveyor|actuary)\b"
        ),
    ),
    (
        "legal",
        re.compile(r"\b(attorney|lawyer|paralegal|counsel|legal assistant)\b"),
    ),
    (
        "marketing",
        re.compile(
            r"\b(marketing|seo|content writer|copywriter|social media|brand "
            r"manager|growth hacker|merchandiser|merchandising|product demonstrator)\b"
        ),
    ),
    (
        "management",
        re.compile(
            r"\b(engineering manager|engineering director|engineering management|"
            r"head of engineering|director of engineering|vp of engineering|"
            r"chief technology officer|"
            r"cto|technical program manager|engineering program manager)\b"
        ),
    ),
    # Generic business management is not engineering management: a CTO profile
    # must not treat "General Manager" or "Front of House Manager" as its own
    # family just because both contain "Manager".
    (
        "business_management",
        re.compile(
            r"\b(project manager|program manager|operations manager|general manager|"
            r"store manager|restaurant manager|event manager|front of house "
            r"manager|scrum master|product manager|product owner|business manager|"
            r"office manager|manager|director)\b"
        ),
    ),
    (
        "customer_support",
        re.compile(
            r"\b(customer support|support specialist|help desk|call center|"
            r"customer service)\b"
        ),
    ),
    (
        "food_service",
        re.compile(
            r"\b(cook|chef|barista|server|server assistant|waiter|waitress|"
            r"bartender|dishwasher|kitchen|host|food service)\b"
        ),
    ),
    (
        "trades",
        re.compile(
            r"\b(electrician|plumber|klempner|mechanic|welder|carpenter|hvac|"
            r"machinist|locksmith|installer|technician|maintenance|janitor|"
            r"janitorial|cleaner|custodian|landscaper|painter|roofer|automotive|"
            r"handyman|landscape architect|building architect|architectural designer)\b"
        ),
    ),
    (
        "logistics",
        re.compile(
            r"\b(driver|warehouse|forklift|delivery|courier|dispatcher|expeditor|"
            r"stock associate)\b"
        ),
    ),
    (
        "administration",
        re.compile(
            r"\b(administrative assistant|receptionist|office manager|"
            r"executive assistant|data entry)\b"
        ),
    ),
    (
        "human_resources",
        re.compile(r"\b(recruiter|human resources|talent acquisition|hr generalist)\b"),
    ),
    (
        "security_engineering",
        re.compile(
            r"\b(security engineer|security analyst|security architect|appsec|"
            r"application security|infosec|penetration test|pentest|soc analyst|"
            r"cyber ?security|cyber)\b"
        ),
    ),
    (
        "quality",
        re.compile(
            r"\b(qa|quality assurance|test engineers?|sdet|automation engineer|"
            r"software tester)\b"
        ),
    ),
    # Systems engineering is a distinct discipline (defense SETA, MBSE,
    # requirements, mission engineering), adjacent to software but not itself
    # a software-engineering role.
    (
        "systems_engineering",
        re.compile(
            r"\b(systems engineer(?:ing)?|technical assistance|\bseta\b|"
            r"model-based systems|\bmbse\b|mission engineer|requirements "
            r"engineer|defense systems|weapon systems)\b"
        ),
    ),
    (
        "infrastructure",
        re.compile(
            r"\b(platform engineer|infrastructure|cloud engineer|cloud architect|"
            r"reliability engineer|"
            r"network architect|network engineer|infrastructure architect|"
            r"linux architect|storage architect|systems architect|systems engineer|"
            r"enterprise architect|it architect|system administrator|sysadmin|"
            r"database administrator|dba)\b"
        ),
    ),
    (
        "embedded",
        re.compile(r"\b(embedded|firmware|hardware engineer|fpga)\b"),
    ),
    (
        "data",
        re.compile(
            r"\b(data engineer|data scientist|data architect|data analyst|"
            r"warehouse architect|bi architect|analytics engineer|"
            r"machine learning|ml engineer|ai engineer|business intelligence|"
            r"bi developer|database engineer)\b"
        ),
    ),
    # Non-software engineering is a different job family even though the title
    # says "Engineer": a structural or instrumentation engineer is not a
    # software recommendation for a software profile.
    (
        "engineering_other",
        re.compile(
            r"\b(mechanical|civil|structural|electrical|electronics|analog|"
            r"instrumentation|controls engineer|chemical|aerospace|aircraft|"
            r"manufacturing|industrial|process|nuclear|energy systems|"
            r"automotive|environmental|geotechnical|materials engineer|robotics|"
            r"mechatronics|water|wastewater|piping|substation|voltage|\bkv\b|"
            r"power|plant engineer|facilities engineer|commissioning engineer|"
            r"field engineer|safety|integrity engineer|resident engineer|"
            r"technologist|construction)\b"
        ),
    ),
    (
        "software",
        re.compile(
            r"\b(software engineer|software developer|software architect|"
            r"backend|frontend|web developer|application developer|"
            r"application architect|applications architect|mobile developer|"
            r"mobile architect|solution architect|solutions architect|"
            r"technical architect|solution architecture|software architecture|"
            r"architecture lead|solutions engineer|ios|android|programmer|"
            r"developer|computer scientist|technical staff|application engineer|"
            r"software|engineering|engineer)\b"
        ),
    ),
    # Architecture without a discipline is technical infrastructure, not an
    # unknown: "Energy Systems Architect" is adjacent, never silently dropped.
    ("infrastructure", re.compile(r"\barchitect\b")),
)

#: Related engineering families: readable, but never a "best fit".
ADJACENT_FAMILIES: dict[str, frozenset[str]] = {
    "software": frozenset(
        {
            "data",
            "infrastructure",
            "security_engineering",
            "quality",
            "embedded",
            "management",
            "systems_engineering",
        }
    ),
    "systems_engineering": frozenset(
        {"software", "infrastructure", "embedded", "data"}
    ),
    "data": frozenset({"software", "infrastructure"}),
    "infrastructure": frozenset({"software", "data", "security_engineering", "quality"}),
    "security_engineering": frozenset({"software", "infrastructure"}),
    "quality": frozenset({"software", "infrastructure"}),
    "embedded": frozenset({"software"}),
    "management": frozenset({"software"}),
}

#: Titles that name no role at all.  With a known candidate these cannot be
#: recommendations; without one they stay neutral like any other unknown.
_PLACEHOLDER_TITLES = frozenset(
    {"", "-", "n/a", "na", "none", "untitled", "unknown", "initiativbewerbung"}
)


@dataclass(frozen=True, slots=True)
class RoleVerdict:
    """One posting's role family against the candidate's families.

    ``relevance`` is ``None`` when either side is unknown: an unclassifiable
    title (or a profile with no classifiable titles) must not be hidden or
    capped on a guess.
    """

    family: str
    relevance: float | None

    @property
    def unrelated(self) -> bool:
        return self.relevance == 0.0

    @property
    def adjacent(self) -> bool:
        return self.relevance is not None and 0.0 < self.relevance < 1.0

    def fit_cap(self) -> float | None:
        if self.unrelated:
            return UNRELATED_ROLE_FIT_CAP
        if self.adjacent:
            return ADJACENT_ROLE_FIT_CAP
        return None

    def label(self) -> str:
        return FAMILY_LABELS.get(self.family, FAMILY_LABELS["other"])


def role_family(title: object) -> str:
    """The first family whose vocabulary the title uses, or ``other``."""
    text = str(title or "").strip().lower()
    if not text:
        return "other"
    # "Business Developer" is sales, not engineering: a sales title that only
    # borrowed the word "developer" must not win the strong-token pass.
    if _SALES_VOCAB.search(text) and not re.search(
        r"\b(software|engineer|engineering)\b", text
    ):
        return "sales"
    if _QUALITY_VOCAB.search(text):
        return "quality"
    for family, pattern in _STRONG_TOKENS:
        if pattern.search(text):
            return family
    for family, pattern in _PATTERNS:
        if pattern.search(text):
            return family
    return "other"


def is_placeholder_title(title: object) -> bool:
    return str(title or "").strip().lower() in _PLACEHOLDER_TITLES


def titles_from_profile(
    overrides: Mapping[str, Any], parsed: Mapping[str, Any] | None = None
) -> list[str]:
    """Explicit titles win, then experience entries from overrides or resume."""
    explicit = overrides.get("titles")
    if isinstance(explicit, list) and explicit:
        return [str(title) for title in explicit if str(title).strip()]
    titles: list[str] = []
    for source in (overrides.get("experience"), (parsed or {}).get("experience")):
        if isinstance(source, list):
            for entry in source:
                if isinstance(entry, dict) and entry.get("title"):
                    titles.append(str(entry["title"]))
    return titles


def candidate_role_families(titles: Sequence[object]) -> frozenset[str]:
    """Families the candidate's own job titles imply (empty when unknown).

    Skills are deliberately not used as a fallback: a marketer with SQL on a
    resume is not asking for data-engineering roles, and guessing here would
    hide postings on weak evidence.
    """
    families = {role_family(title) for title in titles if str(title or "").strip()}
    families.discard("other")
    return frozenset(families)


def role_verdict(title: object, families: Sequence[str] | frozenset[str]) -> RoleVerdict:
    """Classify one posting title against the candidate's role families."""
    family = role_family(title)
    if not families:
        return RoleVerdict(family=family, relevance=None)
    if family == "other":
        # A title that names no role cannot be recommended to a known
        # candidate; an unclassified but real title stays neutral.
        if is_placeholder_title(title):
            return RoleVerdict(family=family, relevance=0.0)
        return RoleVerdict(family=family, relevance=None)
    targets = set(families)
    if family in targets:
        return RoleVerdict(family=family, relevance=1.0)
    if targets & ADJACENT_FAMILIES.get(family, frozenset()):
        return RoleVerdict(family=family, relevance=0.5)
    return RoleVerdict(family=family, relevance=0.0)


def capped_fit(fit: float | None, verdict: RoleVerdict) -> float | None:
    """Apply the role cap to a fit score, leaving an absent score absent."""
    if fit is None:
        return None
    cap = verdict.fit_cap()
    return fit if cap is None else min(fit, cap)
