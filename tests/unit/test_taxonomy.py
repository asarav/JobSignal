"""Taxonomy v2 must be broad, unambiguous and stable to match against."""

from __future__ import annotations

from app.domain.services.job_requirements import analyze_job
from app.domain.services.keywords import KeywordExtractor, KeywordNormalizer, load_taxonomy


def test_taxonomy_v2_is_large_and_internally_consistent() -> None:
    taxonomy = load_taxonomy()
    assert taxonomy["version"].startswith("taxonomy.v2")
    skills = taxonomy["skills"]
    assert len(skills) >= 300
    ids = [skill["id"] for skill in skills]
    assert len(ids) == len(set(ids))
    aliases = [alias.lower() for skill in skills for alias in skill.get("aliases", [])]
    assert len(aliases) == len(set(aliases))
    idset = set(ids)
    for implication in taxonomy.get("implications", []):
        assert implication["from"] in idset
        assert implication["to"] in idset
        assert 0.0 < float(implication["strength"]) <= 1.0


def test_multi_word_and_versioned_aliases_match() -> None:
    extractor = KeywordExtractor()
    assert "node" in extractor.mentions("We use Node.js and NodeJS services.")
    assert "nextjs" in extractor.mentions("Built with Next.js")
    assert "jetpack_compose" in extractor.mentions("Jetpack-Compose screens")
    assert "spring" in extractor.mentions("Spring-Boot services")
    assert "python" in extractor.mentions("Python 3.12 services")
    assert "csharp" in extractor.mentions("C# and ASP.NET")
    assert "cpp" in extractor.mentions("C++ tooling")


def test_prose_urls_seasons_and_go_idioms_are_not_skills() -> None:
    """A URL is not HTTPS experience and "go the extra mile" is not Go."""
    extractor = KeywordExtractor()
    assert "https" not in extractor.mentions("Apply at https://example.com/jobs")
    assert "go" not in extractor.mentions("We go the extra mile for customers.")
    assert "spring" not in extractor.mentions("Spring/Summer 2027 co-op")
    assert "spring" in extractor.mentions("Spring Boot services")


def test_required_experience_heading_is_a_requirement_section() -> None:
    analysis = analyze_job(
        "Platform Engineer",
        "Required Experience: Python and Kubernetes\n"
        "Responsibilities:\n- Operate the platform.",
    )
    assert set(analysis.required_skills) == {"python", "kubernetes"}


def test_ambiguous_product_names_only_match_qualified_forms() -> None:
    normalizer = KeywordNormalizer()
    extractor = KeywordExtractor(normalizer)
    assert extractor.mentions("We are hiring a chef for the kitchen.") == []
    assert extractor.mentions("Every workday starts early.") == []
    assert "dbt" not in extractor.mentions("Provide DBT therapy to patients.")
    assert "confluence" in extractor.mentions("Pages live in Atlassian Confluence.")
    assert "workday" in extractor.mentions("Administer Workday HCM.")
    assert "dbt" in extractor.mentions("Models run in dbt cloud.")


def test_requirements_ignore_negated_skills() -> None:
    analysis = analyze_job(
        "Backend Engineer",
        "Requirements:\n- Python\n- No Java required.\nResponsibilities:\n- Build services.",
    )
    assert analysis.required_skills == ("python",)
    assert "java" not in analysis.mentioned_skills


def test_per_skill_years_and_repeated_phrases_are_recorded() -> None:
    analysis = analyze_job(
        "ML Engineer",
        "Requirements:\n- Python\n- 5+ years with Go\n"
        "Responsibilities:\n- Own machine learning systems.\n"
        "- Improve machine learning quality.",
    )
    assert analysis.min_years.get("go") == 5
    assert "machine learning" in analysis.phrases
