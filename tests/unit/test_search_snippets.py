"""Search snippets: matched windows, the no-window fallback and NEAR queries."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
from app.application.dto import JobSummary
from app.infrastructure.persistence.sqlite.migrator import migrate
from app.infrastructure.persistence.sqlite.repositories import SqliteJobRepository

NOW = datetime(2026, 12, 4, tzinfo=UTC)

_SOURCE_INSERT = (
    "INSERT INTO sources(id, url, kind, created_at, updated_at) "
    "VALUES ('snippet_source', 'https://snippet.test', 'snippet', ?, ?)"
)
_COMPANY_INSERT = (
    "INSERT INTO companies(id, canonical_name, normalized_name, created_at) "
    "VALUES ('co_snippet', 'Snippet Co', 'snippet co', ?)"
)
_JOB_INSERT = """
INSERT INTO jobs(id, company_id, title, normalized_title, description_text,
  source_id, canonical_url, posted_at, first_seen_at, last_seen_at,
  fetched_at, created_at, updated_at, requirements_json)
VALUES (?, 'co_snippet', ?, ?, ?, 'snippet_source', ?, ?, ?, ?, ?, ?, ?, ?)
"""

POSTINGS: list[dict[str, Any]] = [
    {
        "id": "p01",
        "title": "Platform Engineer",
        "description": "We build Python services and operate Kafka, mostly streaming.",
        "requirements": {"required_skills": ["python"]},
    },
    {
        "id": "p02",
        "title": "Data Engineer",
        "description": "Kafka pipelines for the analytics team, with some Scala.",
        "requirements": {"required_skills": ["kafka"]},
    },
    {
        "id": "p03",
        "title": "Kafka Engineer",
        "description": "",
        "requirements": {"required_skills": []},
    },
]


async def _open(tmp_path: Path) -> tuple[SqliteJobRepository, aiosqlite.Connection]:
    db = tmp_path / "snippet.sqlite"
    await migrate(db)
    conn = await aiosqlite.connect(db)
    conn.row_factory = aiosqlite.Row
    stamp = NOW.isoformat()
    await conn.execute(_SOURCE_INSERT, (stamp, stamp))
    await conn.execute(_COMPANY_INSERT, (stamp,))
    for posting in POSTINGS:
        await conn.execute(
            _JOB_INSERT,
            (
                posting["id"],
                posting["title"],
                posting["title"].lower(),
                posting["description"],
                f"https://snippet.test/{posting['id']}",
                stamp,
                stamp,
                stamp,
                stamp,
                stamp,
                stamp,
                json.dumps(posting["requirements"]),
            ),
        )
    await conn.commit()
    return SqliteJobRepository(conn, clock_now=lambda: NOW), conn


async def test_search_returns_the_matched_window_with_emphasis(tmp_path: Path) -> None:
    repo, conn = await _open(tmp_path)
    try:
        rows = await repo.search("kafka")
    finally:
        await conn.close()
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == {"p01", "p02", "p03"}
    assert "[Kafka]" in str(by_id["p01"]["snippet"])
    assert "[Kafka]" in str(by_id["p02"]["snippet"])
    # p03 has no body: the title window is still a matched-text window.
    assert "[Kafka]" in str(by_id["p03"]["snippet"])


async def test_a_non_search_list_has_no_snippet(tmp_path: Path) -> None:
    repo, conn = await _open(tmp_path)
    try:
        rows = await repo.list(limit=5)
    finally:
        await conn.close()
    assert rows
    assert all(row["snippet"] is None for row in rows)


async def test_filtered_search_pages_carry_snippets(tmp_path: Path) -> None:
    repo, conn = await _open(tmp_path)
    try:
        rows, total = await repo.filtered_page({}, query="kafka", limit=5)
    finally:
        await conn.close()
    assert total == 3
    assert rows
    assert all(row["snippet"] and "[Kafka]" in str(row["snippet"]) for row in rows)


async def test_a_near_query_finds_the_pair_and_keeps_snippets(tmp_path: Path) -> None:
    repo, conn = await _open(tmp_path)
    try:
        rows = await repo.search("python NEAR kafka")
    finally:
        await conn.close()
    assert [row["id"] for row in rows] == ["p01"]
    assert "[Python]" in str(rows[0]["snippet"]) or "[Kafka]" in str(rows[0]["snippet"])


async def test_a_rejected_expression_degrades_to_the_plain_shape(
    tmp_path: Path, monkeypatch
) -> None:
    repo, conn = await _open(tmp_path)
    monkeypatch.setattr(
        "app.infrastructure.persistence.sqlite.repositories.match_expressions",
        lambda query: ('NEAR(', ""),
    )
    try:
        rows = await repo.search("kafka")
    finally:
        await conn.close()
    # The plain-AND retry still finds the rows instead of raising.
    assert {row["id"] for row in rows} == {"p01", "p02", "p03"}


async def test_a_query_with_no_positive_part_stays_empty(tmp_path: Path) -> None:
    repo, conn = await _open(tmp_path)
    try:
        rows = await repo.search("-kafka")
    finally:
        await conn.close()
    assert rows == []


def test_a_summary_without_a_snippet_defaults_to_none() -> None:
    assert JobSummary(job_id="p01", title="Platform Engineer").snippet is None
