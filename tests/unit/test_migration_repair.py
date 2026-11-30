"""The checksum-repair path: only harmless drift is adopted, and never twice."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest
from app.infrastructure.persistence.sqlite.repair import (
    REPLAY_STATEMENTS,
    RepairRefused,
    apply_repair,
    plan_repair,
)


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _write_migrations(directory: Path, files: dict[str, str]) -> dict[int, str]:
    directory.mkdir(parents=True, exist_ok=True)
    shipped: dict[int, str] = {}
    for name, sql in files.items():
        (directory / name).write_text(sql, encoding="utf-8")
        shipped[int(name.split("_", 1)[0])] = _checksum(sql)
    return shipped


def _database(
    path: Path,
    applied: dict[int, str],
    *,
    matching_rows: int = 0,
) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE schema_migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "applied_at TEXT NOT NULL, checksum TEXT NOT NULL) STRICT"
    )
    con.executemany(
        "INSERT INTO schema_migrations VALUES (?, 'fixture', '2026-01-01T00:00:00Z', ?)",
        sorted(applied.items()),
    )
    if matching_rows:
        con.execute("CREATE TABLE matching_results (id INTEGER PRIMARY KEY)")
        con.executemany(
            "INSERT INTO matching_results DEFAULT VALUES", [()] * matching_rows
        )
    con.commit()
    con.close()


#: The shape of the real drift: 0023 was applied from a draft of a file whose
#: shipped version only rewrites data.
DRAFT_0023 = "-- draft: normalise weights\nUPDATE t SET id = id;\n"
SHIPPED_0023 = (
    "-- shipped: repoint weights\n"
    "UPDATE t SET id = id + 1;\n"
    "DELETE FROM matching_results;\n"
)


def _drifted(
    tmp_path: Path, *, extra: dict[str, str] | None = None
) -> tuple[Path, Path, dict[int, str]]:
    migrations = tmp_path / "migrations"
    files = {"0001_init.sql": "CREATE TABLE t(id INTEGER);\n", **(extra or {})}
    shipped = _write_migrations(migrations, files)
    (migrations / "0023_fit.sql").write_text(SHIPPED_0023, encoding="utf-8")
    return tmp_path / "lodestar.sqlite", migrations, {**shipped, 23: _checksum(DRAFT_0023)}


def test_adopts_data_only_drift_and_replays_safe_statements(tmp_path: Path) -> None:
    db, migrations, applied = _drifted(tmp_path)
    _database(db, applied, matching_rows=3)

    plan = plan_repair(db, migrations)
    assert [drift.version for drift in plan.drifts] == [23]
    assert plan.replayed == REPLAY_STATEMENTS[23]

    written = apply_repair(plan)
    assert written, "the database is backed up before it is changed"
    assert all(path.exists() for path in written)

    con = sqlite3.connect(db)
    try:
        stored = con.execute(
            "SELECT checksum FROM schema_migrations WHERE version = 23"
        ).fetchone()[0]
        remaining = con.execute("SELECT COUNT(*) FROM matching_results").fetchone()[0]
    finally:
        con.close()
    assert stored == _checksum(SHIPPED_0023)
    assert remaining == 0
    # Re-running the repair is a no-op, not a second rewrite.
    assert not plan_repair(db, migrations).needed
    assert apply_repair(plan_repair(db, migrations)) == []


def test_refuses_schema_drift(tmp_path: Path) -> None:
    db, migrations, applied = _drifted(tmp_path)
    migrations.joinpath("0023_fit.sql").write_text(
        "CREATE TABLE added_after_the_fact(id INTEGER);\n", encoding="utf-8"
    )
    _database(db, applied)
    with pytest.raises(RepairRefused, match="changed schema"):
        plan_repair(db, migrations)


def test_refuses_while_migrations_are_pending(tmp_path: Path) -> None:
    db, migrations, applied = _drifted(
        tmp_path, extra={"0024_later.sql": "ALTER TABLE t ADD COLUMN note TEXT;\n"}
    )
    # 0024 is shipped but not applied: adopting 0023's checksum could hide a
    # schema the pending migration expects.
    applied.pop(24, None)
    _database(db, applied)
    with pytest.raises(RepairRefused, match="still pending"):
        plan_repair(db, migrations)


def test_refuses_a_newer_database(tmp_path: Path) -> None:
    db, migrations, applied = _drifted(tmp_path)
    _database(db, {1: applied[1], 23: applied[23]})
    con = sqlite3.connect(db)
    con.execute("INSERT INTO schema_migrations VALUES (99, 'newer', 'x', 'abc')")
    con.commit()
    con.close()
    with pytest.raises(RepairRefused, match="newer build"):
        plan_repair(db, migrations)


def test_refuses_while_the_worker_holds_the_data_dir(tmp_path: Path) -> None:
    db, migrations, applied = _drifted(tmp_path)
    _database(db, applied)
    (db.parent / "worker.lock").write_text("", encoding="utf-8")
    plan = plan_repair(db, migrations)
    with pytest.raises(RepairRefused, match="close Job Signal"):
        apply_repair(plan)


def test_a_clean_directory_needs_nothing(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    shipped = _write_migrations(
        migrations,
        {
            "0001_init.sql": "CREATE TABLE t(id INTEGER);\n",
            "0023_fit.sql": SHIPPED_0023,
        },
    )
    db = tmp_path / "lodestar.sqlite"
    _database(db, shipped)
    plan = plan_repair(db, migrations)
    assert not plan.needed
    assert apply_repair(plan) == []
