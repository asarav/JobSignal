"""Unit tests for matching."""
from __future__ import annotations

from types import SimpleNamespace

from app.domain.models.matching import MatchContext, ScoringConfig
from app.domain.services.matching import (
    BELOW_EXPERIENCE_FIT_CAP,
    DEFAULT_WEIGHTS,
    MISSING_JOB_EVIDENCE_FIT_CAP,
    MISSING_JOB_SKILLS_FIT_CAP,
    STALE_FIT_CAP,
    CompensationStrategy,
    ExperienceSeniorityStrategy,
    FreshnessStrategy,
    LocationWorkplaceStrategy,
    ResponsibilitiesStrategy,
    SkillsResumeStrategy,
    WeightedScoringModel,
    normalize_weights,
    skill_idf_weights,
    stated_min_years,
    token_idf_weights,
)


def test_matching_produces_score():
    profile = SimpleNamespace(skills=["python", "sql"], years_experience_total=3)
    job = {"required_skills": ["python"], "description_text": "build things", "seniority": "mid", "salary": {"min": 100000}}
    strategies = [
        SkillsResumeStrategy(),
        ExperienceSeniorityStrategy(),
        ResponsibilitiesStrategy(),
        LocationWorkplaceStrategy(),
        CompensationStrategy(),
        FreshnessStrategy(),
    ]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.0.0", weights={})
    model = WeightedScoringModel()
    result = model.evaluate(profile, job, None, strategies, cfg)
    assert 0.0 <= result.fit_score <= 1.0
    assert len(result.dimensions) == 6


def test_skill_evidence_strength_changes_coverage():
    job = {"required_skills": ["python", "sql"]}
    ctx = MatchContext()
    strategy = SkillsResumeStrategy()

    strong = SimpleNamespace(
        skills=["python", "sql"],
        skill_evidence={"python": "explicit_with_experience", "sql": "explicit"},
    )
    weak = SimpleNamespace(
        skills=["python", "sql"],
        skill_evidence={"python": "limited", "sql": "limited"},
    )
    strong_score = strategy.score(strong, job, ctx).score
    weak_score = strategy.score(weak, job, ctx).score
    assert strong_score is not None and weak_score is not None
    assert strong_score > weak_score


def test_responsibilities_reward_relevant_sentences_not_keyword_stuffing():
    profile = SimpleNamespace(resume_text="Python services, SQL, distributed systems.")
    strategy = ResponsibilitiesStrategy()
    relevant = strategy.score(
        profile,
        {"description_text": "Build python services with sql for distributed systems."},
        MatchContext(),
    ).score
    stuffed = strategy.score(
        profile,
        {
            "description_text": (
                "Build python services. "
                + " ".join(f"unrelated{index}" for index in range(80))
            )
        },
        MatchContext(),
    ).score
    assert relevant is not None and stuffed is not None
    # The old min()-denominator overlap scored this stuffing 1.0 against a
    # three-term resume; sentence coverage must not.
    assert relevant > stuffed
    assert stuffed < 0.2


def test_rarer_skills_get_higher_idf_weight_and_stay_bounded():
    weights = skill_idf_weights({"python": 100, "sql": 40, "rust": 1}, 100)
    assert weights["rust"] > weights["sql"] > weights["python"]
    assert all(0.5 <= weight <= 1.5 for weight in weights.values())
    # Deterministic for the same corpus, regardless of input order.
    assert weights == skill_idf_weights({"rust": 1, "python": 100, "sql": 40}, 100)
    assert skill_idf_weights({"python": 100}, 100) == {"python": 1.0}


def test_rare_token_match_beats_common_token_match_at_equal_overlap():
    # One shared token out of three in both descriptions: the nominal overlap
    # is identical, but only the rare-token sentence is discriminating.
    token_idf = {"python": 0.1, "sql": 0.1, "aws": 0.1, "rust": 1.0}
    profile = SimpleNamespace(resume_text="python rust", token_idf=token_idf)
    common = ResponsibilitiesStrategy().score(
        profile, {"description_text": "python sql aws."}, MatchContext()
    ).score
    rare = ResponsibilitiesStrategy().score(
        profile, {"description_text": "rust sql aws."}, MatchContext()
    ).score
    assert common is not None and rare is not None
    assert rare > common + 0.4


def test_token_weights_are_percentile_calibrated_and_repeatable():
    pool = ["python sql aws", "python sql docker", "python kubernetes"]
    weights = token_idf_weights(pool)
    assert weights["python"] == 0.1
    assert weights["kubernetes"] > weights["sql"]
    assert weights == token_idf_weights(list(reversed(pool)))
    assert token_idf_weights([]) == {}


def test_repeated_lexical_scoring_is_identical():
    profile = SimpleNamespace(
        skills=[],
        resume_text="python sql",
        token_idf={"python": 0.1, "sql": 0.4},
    )
    job = {"description_text": "Build python sql services."}
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.10.0", weights={})
    model = WeightedScoringModel()
    strategies = [SkillsResumeStrategy(), ResponsibilitiesStrategy()]
    first = model.evaluate(profile, job, None, strategies, cfg)
    second = model.evaluate(profile, job, None, strategies, cfg)
    assert first.fit_score == second.fit_score
    assert [(d.dimension, d.score) for d in first.dimensions] == [
        (d.dimension, d.score) for d in second.dimensions
    ]


def test_rare_skill_match_beats_common_skill_match_at_equal_count():
    profile = SimpleNamespace(
        skills=["python", "rust"],
        skill_evidence={},
        skill_idf={"python": 0.5, "sql": 1.0, "rust": 1.5},
    )
    strategy = SkillsResumeStrategy()
    common = strategy.score(
        profile, {"required_skills": ["python", "sql"]}, MatchContext()
    ).score
    rare = strategy.score(
        profile, {"required_skills": ["rust", "sql"]}, MatchContext()
    ).score
    assert common is not None and rare is not None
    # Both postings ask for two skills and the candidate covers one, but the
    # rare skill is the discriminating one.
    assert rare > common


def test_unavailable_dimension_handled():
    profile = SimpleNamespace(skills=[], years_experience_total=None)
    job = {"description_text": ""}
    strategies = [ResponsibilitiesStrategy()]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.0.0", weights={})
    model = WeightedScoringModel()
    result = model.evaluate(profile, job, None, strategies, cfg)
    # responsibilities available=False (empty desc) -> score None, not crash
    assert result.dimensions[0].available is False


def test_location_is_a_zero_weight_gate():
    assert DEFAULT_WEIGHTS["location_workplace"] == 0.0
    assert DEFAULT_WEIGHTS["skills_resume"] > DEFAULT_WEIGHTS["freshness"]
    weights = normalize_weights(
        {"skills_resume": 0.3, "freshness": 0.1, "location_workplace": 0.0}
    )
    assert weights["location_workplace"] == 0.0
    assert abs(sum(weights.values()) - 1.0) < 1e-9


def test_legacy_location_weight_resets_to_skills_first_defaults():
    legacy = normalize_weights(
        {
            "skills_resume": 0.35,
            "experience_seniority": 0.2,
            "responsibilities": 0.2,
            "location_workplace": 1.0,
            "compensation": 0.1,
            "freshness": 0.05,
        }
    )
    assert legacy == DEFAULT_WEIGHTS


def test_stated_minimum_years_is_extracted_from_requirement_phrases():
    assert stated_min_years("You have 5+ years of experience with Python.") == 5
    assert stated_min_years("Minimum of 3 years in backend engineering.") == 3
    assert stated_min_years("Our company is 12 years old.") is None


def test_below_minimum_experience_caps_fit():
    profile = SimpleNamespace(
        skills=["python"],
        years_experience_total=2,
        preferences={"seniority": "mid"},
    )
    job = {
        "required_skills": ["python"],
        "description_text": "Requirements: 8+ years of professional experience with Python.",
        "seniority": "senior",
    }
    strategies = [
        SkillsResumeStrategy(),
        ExperienceSeniorityStrategy(),
        LocationWorkplaceStrategy(),
        FreshnessStrategy(),
    ]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.4.0", weights={})
    result = WeightedScoringModel().evaluate(profile, job, None, strategies, cfg)
    reasons = [
        reason.code
        for dimension in result.dimensions
        for reason in (dimension.explanation.reasons if dimension.explanation else [])
    ]
    assert "experience.below_minimum" in reasons
    assert result.fit_score <= BELOW_EXPERIENCE_FIT_CAP
    assert result.fit_score < 0.35, "capped roles must lose an uncapped 0.35 tie"


def test_clearly_stale_posting_caps_fit():
    profile = SimpleNamespace(
        skills=["python"],
        years_experience_total=8,
        preferences={"seniority": "senior"},
    )
    job = {
        "required_skills": ["python"],
        "description_text": "Build Python services. 3+ years of experience.",
        "seniority": "senior",
        "posted_at": "2020-01-01T00:00:00Z",
    }
    strategies = [
        SkillsResumeStrategy(),
        ExperienceSeniorityStrategy(),
        LocationWorkplaceStrategy(),
        FreshnessStrategy(),
    ]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.4.0", weights={})
    result = WeightedScoringModel().evaluate(profile, job, None, strategies, cfg)
    reasons = [
        reason.code
        for dimension in result.dimensions
        for reason in (dimension.explanation.reasons if dimension.explanation else [])
    ]
    assert "freshness.stale" in reasons
    assert result.fit_score <= STALE_FIT_CAP
    assert result.fit_score < 0.35, "capped roles must lose an uncapped 0.35 tie"


def test_posting_with_no_job_evidence_cannot_lead_on_freshness():
    profile = SimpleNamespace(
        skills=["python"],
        years_experience_total=8,
        preferences={"seniority": "mid"},
    )
    job = {
        "required_skills": [],
        "preferred_skills": [],
        "description_text": "",
        "seniority": "mid",
        "posted_at": "2026-11-29T00:00:00Z",
    }
    strategies = [
        SkillsResumeStrategy(),
        ExperienceSeniorityStrategy(),
        FreshnessStrategy(),
    ]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.6.0", weights={})
    result = WeightedScoringModel().evaluate(profile, job, None, strategies, cfg)
    assert result.dimension_coverage < 0.6
    assert result.fit_score <= MISSING_JOB_EVIDENCE_FIT_CAP


def test_posting_without_extracted_skills_cannot_lead_on_text_overlap():
    profile = SimpleNamespace(
        skills=["python", "sql"],
        years_experience_total=8,
        preferences={"seniority": "mid"},
    )
    job = {
        "required_skills": [],
        "preferred_skills": [],
        "description_text": "python sql data engineer build pipeline",
        "seniority": "mid",
        "posted_at": "2026-11-29T00:00:00Z",
    }
    strategies = [
        SkillsResumeStrategy(),
        ExperienceSeniorityStrategy(),
        FreshnessStrategy(),
    ]
    cfg = ScoringConfig(model_id="fit.weighted_v1", model_version="1.6.0", weights={})
    result = WeightedScoringModel().evaluate(profile, job, None, strategies, cfg)
    assert result.dimension_coverage > 0.2
    assert result.fit_score == MISSING_JOB_SKILLS_FIT_CAP


def test_stored_match_is_reused_only_for_the_same_requirement_analysis():
    """A taxonomy or analyzer upgrade must invalidate the stored match.

    The reuse key covered only the raw content hash, so after an extraction
    change every old row still looked current and a recompute scored nothing.
    """
    from app.application.commands.matching import _input_hash

    job = {
        "id": "job_1",
        "title": "Data Analyst",
        "description_text": "Excel and SQL.",
        "content_hash": "content_abc",
    }
    older = dict(
        job,
        requirements={
            "version": "requirements.v11",
            "analysis_hash": "analysis_old",
            "required_skills": ["sql"],
        },
    )
    newer = dict(
        job,
        requirements={
            "version": "requirements.v12",
            "analysis_hash": "analysis_new",
            "required_skills": ["sql", "ms_excel"],
        },
    )
    assert _input_hash(older, "profile", {}) != _input_hash(newer, "profile", {})
    assert _input_hash(older, "profile", {}) == _input_hash(
        dict(older), "profile", {}
    ), "an unchanged analysis must still reuse the stored row"
