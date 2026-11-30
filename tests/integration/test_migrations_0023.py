"""Upgrade legacy fit weights and retire results from the old model."""

from __future__ import annotations

import json

import aiosqlite
import pytest
from app.infrastructure.persistence.sqlite.adoption import shipped_schema_version
from app.infrastructure.persistence.sqlite.migrator import (
    _checksum,
    _iso_now,
    list_migration_files,
    migrate,
)

LEGACY = {
    "skills_resume": 0.18421052631578946,
    "experience_seniority": 0.10526315789473685,
    "responsibilities": 0.10526315789473685,
    "location_workplace": 0.5263157894736842,
    "compensation": 0.052631578947368425,
    "freshness": 0.026315789473684213,
}
CUSTOM = {
    "skills_resume": 0.70,
    "experience_seniority": 0.10,
    "responsibilities": 0.05,
    "location_workplace": 0.0,
    "compensation": 0.05,
    "freshness": 0.10,
}
DEFAULTS = {
    "skills_resume": 0.6,
    "experience_seniority": 0.15,
    "responsibilities": 0.05,
    "location_workplace": 0.0,
    "compensation": 0.05,
    "freshness": 0.15,
}


async def _build_schema_22(db) -> None:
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
            if version > 22:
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
        for config_id, weights, active in (
            ("legacy", LEGACY, 1),
            ("custom", CUSTOM, 0),
        ):
            await conn.execute(
                "INSERT INTO scoring_configurations(id, candidate_profile_id, name, "
                "weights_json, is_active, created_at, updated_at) "
                "VALUES (?, 'default', ?, ?, ?, '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:00:00Z')",
                (config_id, config_id, json.dumps(weights), active),
            )
        await conn.execute(
            "INSERT INTO matching_results(id, job_id, candidate_profile_id, "
            "model_id, model_version, weights_json, input_hash, fit_score, "
            "dimension_coverage, evaluated_at) VALUES ('result_old', 'job_old', "
            "'default', 'fit.weighted_v1', '1.1.0', ?, 'hash', 0.8, 1.0, "
            "'2026-01-01T00:00:00Z')",
            (json.dumps(LEGACY),),
        )
        await conn.execute(
            "INSERT INTO matching_dimension_scores(id, matching_result_id, "
            "dimension, strategy_id, strategy_version, score, available, weight, "
            "details_json) VALUES ('dim_old', 'result_old', 'location_workplace', "
            "'match.location_workplace', '1.0.0', 1.0, 1, 0.526, '{}')"
        )
        await conn.execute(
            "INSERT INTO matching_explanations(id, matching_result_id, reason_code, "
            "message, evidence_json) VALUES ('exp_old', 'result_old', "
            "'location.match', 'same area', '[]')"
        )
        await conn.commit()


@pytest.mark.asyncio
async def test_legacy_weights_are_persisted_and_old_results_removed(tmp_path) -> None:
    db = tmp_path / "upgrade.sqlite"
    await _build_schema_22(db)

    assert await migrate(db) == shipped_schema_version()

    async with aiosqlite.connect(db) as conn:
        rows = await (
            await conn.execute(
                "SELECT id, weights_json FROM scoring_configurations ORDER BY id"
            )
        ).fetchall()
        assert {row[0]: json.loads(row[1]) for row in rows} == {
            "custom": CUSTOM,
            "legacy": DEFAULTS,
        }
        assert (
            await (await conn.execute("SELECT COUNT(*) FROM matching_results")).fetchone()
        )[0] == 0
        assert (
            await (
                await conn.execute("SELECT COUNT(*) FROM matching_dimension_scores")
            ).fetchone()
        )[0] == 0
        assert (
            await (
                await conn.execute("SELECT COUNT(*) FROM matching_explanations")
            ).fetchone()
        )[0] == 0

    # Running the migrator again must not change the already-migrated rows.
    assert await migrate(db) == shipped_schema_version()
    async with aiosqlite.connect(db) as conn:
        row = await (
            await conn.execute(
                "SELECT weights_json FROM scoring_configurations WHERE id = 'legacy'"
            )
        ).fetchone()
        assert json.loads(row[0]) == DEFAULTS
