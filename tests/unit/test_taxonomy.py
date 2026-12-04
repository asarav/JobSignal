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


def test_occupational_terms_only_match_qualified_forms() -> None:
    """Hiring boilerplate must not become a required domain skill."""
    extractor = KeywordExtractor()
    assert "recruiting" not in extractor.mentions(
        "We are recruiting now; email recruiting@example.com. "
        "All terms of employment including recruiting and hiring."
    )
    assert "recruiting" in extractor.mentions("Full cycle recruiting experience")
    assert "onboarding" not in extractor.mentions(
        "Complete onboarding paperwork after your start date."
    )
    assert "onboarding" in extractor.mentions("New hire onboarding program")
    assert "filing" not in extractor.mentions(
        "Filing cabinets and annual export filings."
    )
    assert "filing" in extractor.mentions("Records filing and file maintenance")
    assert "patient_charting" not in extractor.mentions("Charting a course for growth")


def test_bare_swift_needs_apple_context() -> None:
    extractor = KeywordExtractor()
    assert "swift" not in extractor.mentions(
        "A swift response matters; Taylor Swift tickets are a perk."
    )
    assert "swift" in extractor.mentions(
        "iOS Engineer. Requirements: Swift and SwiftUI."
    )
    analysis = analyze_job(
        "iOS Engineer", "Requirements:\n- Swift\n- iOS\nNice to have:\n- SwiftUI"
    )
    assert "swift" in analysis.required_skills


def test_bare_excel_needs_spreadsheet_context() -> None:
    """A bare "Excel" counts only when its sentence states a capability.

    The word is also a verb and a name in a generic office-suite list, so it is
    a context-guarded alias: qualified forms still match on their own.
    """
    extractor = KeywordExtractor()
    assert "ms_excel" not in extractor.mentions(
        "You will excel in a fast-paced environment; we help you excel here."
    )
    assert "ms_excel" not in extractor.mentions(
        "Strong working knowledge of Word, Outlook, and Excel."
    )
    assert "ms_excel" in extractor.mentions(
        "Proficiency with Excel, including pivot tables and VLOOKUP."
    )
    assert "ms_excel" in extractor.mentions("Build Excel spreadsheets for the team.")
    assert "ms_excel" in extractor.mentions("Advanced Excel required.")
    assert "ms_excel" in extractor.mentions("Proficiency in Microsoft Excel.")
    # "excel formulas" is a qualified alias of VLOOKUP, so only a bare
    # mention with a spreadsheet cue reaches Microsoft Excel here.
    analysis = analyze_job(
        "Data Analyst",
        "Qualifications:\n- Excel pivot tables and charts\n"
        "Responsibilities:\n- Report weekly numbers.",
    )
    assert "ms_excel" in analysis.required_skills


def test_non_technical_requirements_are_extracted() -> None:
    analysis = analyze_job(
        "Caregiver",
        "Qualifications:\n"
        "- Valid driver license\n"
        "- CPR certification\n"
        "- Experience with personal care and light housekeeping\n"
        "Responsibilities:\n- Support clients at home.",
    )
    assert {
        "valid_drivers_license",
        "cpr",
        "caregiving",
        "housekeeping",
    } <= set(analysis.required_skills)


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
