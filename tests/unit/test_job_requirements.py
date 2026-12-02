"""Requirements are section-aware; mentions are not hard requirements."""

from __future__ import annotations

from app.domain.services.job_requirements import analyze_job, plain_description

DESCRIPTION = """Requirements:
- Python and PostgreSQL
- Five years of Go
Nice to have:
- Docker
Responsibilities:
- Build React applications
"""


def test_required_preferred_and_mentioned_are_separate() -> None:
    analysis = analyze_job("Backend Engineer", DESCRIPTION)
    assert set(analysis.required_skills) == {"python", "postgres", "go"}
    assert analysis.preferred_skills == ("docker",)
    assert analysis.mentioned_skills == ("react",)


def test_ats_keywords_keep_importance_frequency_and_wording() -> None:
    analysis = analyze_job("Backend Engineer", DESCRIPTION)
    by_id = {item.keyword_id: item for item in analysis.ats_keywords}
    assert by_id["python"].importance == "required"
    assert by_id["python"].phrase.lower() == "python"
    assert by_id["docker"].importance == "preferred"
    assert by_id["react"].importance == "mentioned"
    assert by_id["docker"].section == "preferred"


def test_a_mention_is_never_promoted_to_required_without_a_cue() -> None:
    analysis = analyze_job(
        "Backend Engineer",
        "You will build services in Python and deploy them with Docker.",
    )
    assert analysis.required_skills == ()
    assert analysis.preferred_skills == ()
    assert set(analysis.mentioned_skills) == {"python", "docker"}


def test_inline_cues_mark_only_the_cued_line() -> None:
    analysis = analyze_job(
        "Platform Engineer",
        "Requirements: Python, SQL\n\nResponsibilities:\n- We also use React on the dashboard.",
    )
    assert set(analysis.required_skills) == {"python", "sql"}
    assert set(analysis.mentioned_skills) == {"react"}


def test_escaped_html_keeps_sections_and_go_to_market_is_not_go() -> None:
    description = (
        "&lt;h2&gt;About Vercel&lt;/h2&gt;&lt;p&gt;We build with Next.js and AI.&lt;/p&gt;"
        "&lt;h2&gt;What you’ll do&lt;/h2&gt;"
        "&lt;ul&gt;&lt;li&gt;Sell the platform.&lt;/li&gt;&lt;/ul&gt;"
        "&lt;h2&gt;What you bring&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Background as a technical "
        "go-to-market professional with knowledge of modern web "
        "infrastructure.&lt;/li&gt;&lt;/ul&gt;"
    )
    analysis = analyze_job("Account Executive", description)
    assert analysis.required_skills == ()
    assert "go" not in analysis.mentioned_skills
    assert set(analysis.sections) == {"other", "required"}


def test_unpunctuated_requirement_headings_keep_their_items() -> None:
    analysis = analyze_job(
        "Unarmed Security Guard",
        "REQUIREMENTS\n"
        "Strong customer service and communication skills.\n"
        "Must pass a background check.\n"
        "Responsibilities:\n- Patrol the campus.\n",
    )
    assert "customer_service" in analysis.required_skills


def test_heading_and_first_item_on_one_line() -> None:
    analysis = analyze_job(
        "Security Guard",
        "REQUIREMENTS Ability to de-escalate conflicts and write reports.\n"
        "Qualifications & Pay Range | Customer service experience.\n"
        "Certifications CPR certification.\n",
    )
    assert "customer_service" in analysis.required_skills
    assert "cpr" in analysis.required_skills


def test_what_you_bring_to_the_team_is_a_requirement_section() -> None:
    analysis = analyze_job(
        "Physical Therapy Technician",
        "What You Bring to the Team:\n"
        "- Customer service and patient care experience\n"
        "- CPR certification\n"
        "What You Will Do:\n- Support the therapist.\n",
    )
    assert {"customer_service", "patient_care", "cpr"} <= set(
        analysis.required_skills
    )


def test_plain_description_strips_stored_html() -> None:
    text = plain_description(
        "&lt;p&gt;Build APIs.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Own SQL.&lt;/li&gt;&lt;/ul&gt;"
    )
    assert text == "Build APIs.\nOwn SQL."
