"""Role relevance: the title family decides what is a recommendation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.domain.models.matching import ScoringConfig
from app.domain.services.matching import (
    CompensationStrategy,
    ExperienceSeniorityStrategy,
    FreshnessStrategy,
    LocationWorkplaceStrategy,
    ResponsibilitiesStrategy,
    SkillsResumeStrategy,
    WeightedScoringModel,
)
from app.domain.services.role_family import (
    ADJACENT_ROLE_FIT_CAP,
    UNRELATED_ROLE_FIT_CAP,
    candidate_role_families,
    capped_fit,
    role_family,
    role_verdict,
)

STRATEGIES = [
    SkillsResumeStrategy(),
    ExperienceSeniorityStrategy(),
    ResponsibilitiesStrategy(),
    LocationWorkplaceStrategy(),
    CompensationStrategy(),
    FreshnessStrategy(),
]
CFG = ScoringConfig(model_id="fit.weighted_v1", model_version="1.7.0", weights={})


@pytest.mark.parametrize(
    ("title", "family"),
    [
        ("Software Engineer", "software"),
        ("Senior Backend Developer", "software"),
        ("Full Stack Engineer", "software"),
        ("Data Engineer", "data"),
        ("Machine Learning Engineer", "data"),
        ("DevOps Engineer", "infrastructure"),
        ("Site Reliability Engineer", "infrastructure"),
        ("Platform Engineer", "infrastructure"),
        ("Security Engineer", "security_engineering"),
        ("Security Guard", "protective_services"),
        ("Security Officer", "protective_services"),
        ("Sales Engineer", "sales"),
        ("Registered Nurse", "healthcare"),
        ("Account Executive", "sales"),
        ("Warehouse Associate", "logistics"),
        ("Staff Engineer", "software"),
        ("Engineering Manager", "management"),
        ("General Manager", "business_management"),
        ("Staffing Business Developer/ Sales Manager", "sales"),
        ("Structural Design Engineer", "engineering_other"),
        ("Instrumentation & Controls Engineer", "engineering_other"),
        (
            "Systems Engineering Technical Assistance (SETA), Policy Project Leader",
            "systems_engineering",
        ),
        ("Systems Engineering Intern - Edge AI", "systems_engineering"),
        ("Validation Engineer", "quality"),
        ("Software QA Specialist", "quality"),
        ("Power Engineering Technologist", "engineering_other"),
        ("Process Water Engineer", "engineering_other"),
        ("Lead Tech Safety Engineer", "engineering_other"),
        ("Graduate Piping Engineer", "engineering_other"),
        ("11 kV, 33 kV or 132 kV Resident Engineer", "engineering_other"),
        ("Software Process Engineer", "software"),
        ("Power BI Developer", "data"),
        ("Customer Reliability Engineer", "infrastructure"),
        ("Business Analyst - Verification Engineer", "quality"),
        ("Engineering Management Trainee", "management"),
        ("Untitled", "other"),
        ("", "other"),
    ],
)
def test_titles_classify_into_role_families(title: str, family: str) -> None:
    assert role_family(title) == family


def test_candidate_families_ignore_unclassified_titles() -> None:
    families = candidate_role_families(
        ["Software Engineer", "Senior Developer", "Wizard", ""]
    )
    assert families == frozenset({"software"})


def test_a_software_engineer_sees_devops_as_adjacent_and_a_guard_as_unrelated() -> None:
    targets = candidate_role_families(["Software Engineer", "Backend Developer"])

    assert role_verdict("Software Engineer", targets).relevance == 1.0
    assert role_verdict("Data Engineer", targets).relevance == 0.5
    assert role_verdict("DevOps Engineer", targets).relevance == 0.5
    assert role_verdict("Security Guard", targets).relevance == 0.0
    # A placeholder title names no role, so it is not a recommendation; an
    # unclassified but real title stays neutral.
    assert role_verdict("Untitled", targets).relevance == 0.0
    assert role_verdict("Wizard", targets).relevance is None
    # A profile without titles disables the gate rather than hiding everything.
    assert role_verdict("Security Guard", frozenset()).relevance is None


def test_caps_apply_only_to_known_families() -> None:
    targets = candidate_role_families(["Software Engineer"])
    assert capped_fit(0.9, role_verdict("DevOps Engineer", targets)) == pytest.approx(
        ADJACENT_ROLE_FIT_CAP
    )
    assert capped_fit(0.9, role_verdict("Security Guard", targets)) == pytest.approx(
        UNRELATED_ROLE_FIT_CAP
    )
    assert capped_fit(0.9, role_verdict("Software Engineer", targets)) == 0.9
    assert capped_fit(None, role_verdict("Security Guard", targets)) is None


def _profile() -> SimpleNamespace:
    return SimpleNamespace(
        skills=["python", "sql"],
        titles=["Software Engineer", "Backend Developer"],
        years_experience_total=8,
        resume_text="Python services, SQL, distributed systems.",
        skill_status={},
    )


def _job(title: str) -> dict[str, object]:
    return {
        "title": title,
        "required_skills": ["python", "sql"],
        "description_text": "Build python services with sql and kubernetes.",
        "seniority": "senior",
        "salary": {"min": 150000},
        "posted_at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
    }


def _fit(title: str) -> float:
    result = WeightedScoringModel().evaluate(
        _profile(), _job(title), None, STRATEGIES, CFG
    )
    return result.fit_score


def test_an_adjacent_role_scores_below_the_candidates_own_family() -> None:
    software = _fit("Software Engineer")
    devops = _fit("DevOps Engineer")
    data = _fit("Data Engineer")

    assert software > devops
    assert software > data
    assert devops <= ADJACENT_ROLE_FIT_CAP
    assert data <= ADJACENT_ROLE_FIT_CAP


def test_an_unrelated_title_cannot_be_recommended_as_a_strong_fit() -> None:
    guard = _fit("Security Guard")
    assert guard <= UNRELATED_ROLE_FIT_CAP
    assert _fit("Software Engineer") > guard
