"""Adopt shipped checksums when a migration file changed after it was applied.

A data directory records the digest of every migration file it ran.  When a
build edits an already-applied migration -- which only happens between
development builds -- the record stops matching and the worker refuses to
start, because a different file may have meant a different schema.  That
refusal is correct, but it is also a dead end unless there is a deliberate way
out.

This module is that way out, and it is narrow on purpose:

* every applied migration must still be shipped (no downgrade),
* nothing may be pending (a later migration could depend on the drifted file),
* the drifted file must contain no schema DDL (``CREATE``/``ALTER``/``DROP``):
  a comment or data rewrite cannot leave the database on a schema the code
  does not expect, while a DDL change can,
* ``PRAGMA quick_check`` must pass,
* the database, WAL and SHM are copied into ``backups/`` first.

Only then are the recorded digests updated.  Statements a shipped migration
performed that a draft did not are replayed from :data:`REPLAY_STATEMENTS`,
which is deliberately a hand-written list, not a guess.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.infrastructure.persistence.sqlite.migrator import MIGRATIONS_DIR

#: Derived data that a drifted migration should have invalidated.  Only
#: statements that are safe to replay belong here; 0023 ends with this delete
#: so the next matching pass recomputes against the new weights.
REPLAY_STATEMENTS: dict[int, tuple[str, ...]] = {
    23: ("DELETE FROM matching_results",),
}

_DDL = re.compile(
    r"^\s*(CREATE|ALTER|DROP|RENAME|VACUUM|REINDEX)\b", re.IGNORECASE | re.MULTILINE
)


class RepairRefused(RuntimeError):
    """The drift is not the harmless kind this tool is allowed to adopt."""


@dataclass(frozen=True)
class Drift:
    version: int
    name: str
    recorded: str
    shipped: str
    has_ddl: bool


@dataclass(frozen=True)
class RepairPlan:
    db_path: Path
    drifts: tuple[Drift, ...]
    replayed: tuple[str, ...] = field(default=())

    @property
    def needed(self) -> bool:
        return bool(self.drifts)


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _migration_files(migrations_dir: Path) -> dict[int, Path]:
    files: dict[int, Path] = {}
    for path in sorted(migrations_dir.glob("*.sql")):
        files[int(path.name.split("_", 1)[0])] = path
    return files


def plan_repair(
    db_path: Path, migrations_dir: Path = MIGRATIONS_DIR
) -> RepairPlan:
    """Work out whether the drift is adoptable, or raise :class:`RepairRefused`."""
    if not db_path.exists():
        raise RepairRefused(f"no database at {db_path}")
    files = _migration_files(migrations_dir)
    if not files:
        raise RepairRefused(f"no migrations found in {migrations_dir}")
    shipped_max = max(files)

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            rows = conn.execute(
                "SELECT version, checksum FROM schema_migrations"
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise RepairRefused(
                f"this database has no schema_migrations table ({exc})"
            ) from exc
        applied = {int(version): str(checksum) for version, checksum in rows}
        quick = str(conn.execute("PRAGMA quick_check").fetchone()[0])

    newer = sorted(version for version in applied if version > shipped_max)
    if newer:
        raise RepairRefused(
            "this data directory was written by a newer build "
            f"(schema {newer[-1]}, this repo ships {shipped_max})"
        )
    pending = sorted(version for version in files if version not in applied)
    if pending:
        names = ", ".join(files[version].name for version in pending)
        raise RepairRefused(
            "migrations are still pending, so the drifted file's schema cannot "
            f"be assumed ({names}); start the current build so they apply"
        )
    if quick != "ok":
        raise RepairRefused(f"the database does not pass quick_check ({quick})")

    drifts: list[Drift] = []
    for version, path in sorted(files.items()):
        sql = path.read_text(encoding="utf-8")
        shipped = _checksum(sql)
        if version not in applied or applied[version] == shipped:
            continue
        drifts.append(
            Drift(
                version=version,
                name=path.name,
                recorded=applied[version],
                shipped=shipped,
                has_ddl=bool(_DDL.search(sql)),
            )
        )
    schema_drift = [drift for drift in drifts if drift.has_ddl]
    if schema_drift:
        names = ", ".join(drift.name for drift in schema_drift)
        raise RepairRefused(
            f"{names} changed schema after it was applied; a checksum update "
            "cannot reconcile that. Restore a backup or write a new migration."
        )

    replayed: list[str] = []
    for drift in drifts:
        replayed.extend(REPLAY_STATEMENTS.get(drift.version, ()))
    return RepairPlan(db_path=db_path, drifts=tuple(drifts), replayed=tuple(replayed))


def apply_repair(plan: RepairPlan, *, backup_dir: Path | None = None) -> list[Path]:
    """Back up the database, adopt the shipped digests, replay safe statements."""
    if not plan.needed:
        return []
    lock = plan.db_path.parent / "worker.lock"
    if lock.exists():
        raise RepairRefused(
            f"{lock} exists; close Job Signal before repairing its database"
        )
    backups = backup_dir or plan.db_path.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    written: list[Path] = []
    for suffix in ("", "-wal", "-shm"):
        source = plan.db_path.with_name(plan.db_path.name + suffix)
        if not source.exists():
            continue
        target = backups / f"{source.name}.{stamp}.pre-repair"
        shutil.copy2(source, target)
        written.append(target)

    with sqlite3.connect(plan.db_path) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executemany(
            "UPDATE schema_migrations SET checksum = ? WHERE version = ?",
            [(drift.shipped, drift.version) for drift in plan.drifts],
        )
        for statement in plan.replayed:
            conn.execute(statement)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
        quick = str(conn.execute("PRAGMA quick_check").fetchone()[0])
    if quick != "ok":
        raise RepairRefused(
            f"the database stopped passing quick_check after the repair ({quick}); "
            f"restore {written[-3] if written else 'a backup'}"
        )
    return written


def default_data_dir() -> Path | None:
    """The desktop app's worker directory for the current user, if known."""
    explicit = os.environ.get("LODESTAR_DATA_DIR")
    if explicit:
        return Path(explicit)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "com.jobsignal.desktop" / "worker"
    return None
