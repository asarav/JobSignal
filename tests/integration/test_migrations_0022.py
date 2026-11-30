"""Upgrade a 0021 database so the expert skill status can be stored."""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite
import pytest
from app.infrastructure.persistence.sqlite.adoption import shipped_schema_version
from app.infrastructure.persistence.sqlite.migrator import (
    _checksum,
    _iso_now,
    list_migration_files,
    migrate,
)
from app.infrastructure.persistence.sqlite.resume_match import SqliteResumeRepository


@pytest.mark.asyncio
async def test_upgrade_preserves_answers_and_accepts_extensive_experience(
    tmp_path,
) -> None:
    db = tmp_path / "upgrade.sqlite"
    async with aiosqlite.connect(db) as conn:
        await conn.execute(
            """
            CREATE TABLE schema_migrations (
              version INTEGER PRIMARY KEY,
              name TEXT NOT NULL,
              applied_at TEXT NOT NULL,
              checksum TEXT NOT NULL
            ) STRICT
            """
        )
        for path in list_migration_files():
            version = int(path.name.split("_", 1)[0])
            if version > 21:
                continue
            sql = path.read_text(encoding="utf-8")
            await conn.executescript(sql)
            await conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at, checksum) "
                "VALUES (?, ?, ?, ?)",
                (version, path.name, _iso_now(), _checksum(sql)),
            )
        await conn.execute(
            "INSERT INTO candidate_profiles(id, display_name, created_at, updated_at) "
            "VALUES ('default', 'Default', '2026-01-01T00:00:00Z', "
            "'2026-01-01T00:00:00Z')"
        )
        await conn.execute(
            "INSERT INTO user_skill_status(candidate_profile_id, keyword_id, status, "
            "updated_at) VALUES ('default', 'python', 'have_experience', "
            "'2026-01-01T00:00:00Z')"
        )
        await conn.commit()

    assert await migrate(db) == shipped_schema_version()
    assert await migrate(db) == shipped_schema_version()

    async with aiosqlite.connect(db) as conn:
        repo = SqliteResumeRepository(conn, lambda: datetime.now(UTC))
        assert await repo.get_skill_status("default") == {
            "python": "have_experience"
        }
        await repo.set_skill_status(
            "default", "python", "extensive_experience"
        )
        await repo.set_skill_status("default", "kubernetes", "extensive_experience")
        assert await repo.get_skill_status("default") == {
            "python": "extensive_experience",
            "kubernetes": "extensive_experience",
        }
        with pytest.raises(aiosqlite.IntegrityError):
            await conn.execute(
                "INSERT INTO user_skill_status(candidate_profile_id, keyword_id, "
                "status, updated_at) VALUES ('default', 'rust', 'expert', "
                "'2026-01-01T00:00:00Z')"
            )
        await conn.rollback()
