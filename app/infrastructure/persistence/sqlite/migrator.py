from __future__ import annotations

import hashlib
import shutil
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
#: Applied to every connection.  Deliberately no ``journal_mode``: WAL belongs
#: to the file, not to a connection, and is switched once in ``_migrate``.
#: Re-issuing the switch here fails with "database is locked" the moment
#: another connection is mid-transaction -- immediately, without consulting
#: ``busy_timeout`` -- so a data directory that cannot host WAL (a synced or
#: network folder) would fail every crawl until the mode stuck.
PRAGMAS = (
    "PRAGMA busy_timeout = 5000;",
    "PRAGMA foreign_keys = ON;",
    "PRAGMA synchronous = NORMAL;",
    "PRAGMA temp_store = MEMORY;",
    "PRAGMA cache_size = -20000;",
)


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class MigrationError(RuntimeError):
    """A schema problem the worker cannot start past.

    ``code`` stays inside the protocol's error enum so the shell can show it,
    and ``hint`` is the actionable half: what the user (or the app) can do
    instead of a bare "Connection Failed".
    """

    def __init__(self, message: str, *, code: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint


def list_migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


async def repair_job_titles(conn: aiosqlite.Connection) -> None:
    """Recompute the derived title columns with the current normalizer.

    SQLite has no Unicode case folding, so a migration cannot fix stored
    ``normalized_title``/``title_family`` values itself.
    """
    from app.domain.services.normalizer import normalize_title, title_family

    cur = await conn.execute("SELECT id, title, normalized_title, title_family FROM jobs")
    updates = []
    for job_id, title, stored_normalized, stored_family in await cur.fetchall():
        normalized = normalize_title(title or "")
        family = title_family(normalized)
        if (normalized, family) != (stored_normalized, stored_family):
            updates.append((normalized, family, job_id))
    if updates:
        await conn.executemany(
            "UPDATE jobs SET normalized_title = ?, title_family = ? WHERE id = ?",
            updates,
        )


#: One-off repairs SQLite cannot express, keyed by the migration version they
#: complete. Each runs once, right after that migration, and commits with it.
MIGRATION_REPAIRS = {11: repair_job_titles}


async def apply_pragmas(conn: aiosqlite.Connection) -> None:
    for pragma in PRAGMAS:
        await conn.execute(pragma)


async def backup_database(db_path: Path) -> Path | None:
    """Snapshot the database into ``backups/`` before migrations run.

    The snapshot sits beside the JSON archives, which is where the integrity
    error tells users to look for a copy they can restore.
    """
    if not db_path.exists():
        return None
    folder = db_path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = folder / f"{db_path.stem}-{stamp}.bak"
    shutil.copy2(db_path, dest)
    return dest


#: Raised when SQLite reports a damaged file. The worker blocks startup
#: rather than writing into a database it cannot trust.
INTEGRITY_ERROR = (
    "database integrity check failed; restore a backup from <data-dir>/backups "
    "before starting Job Signal again"
)


async def check_integrity(conn: aiosqlite.Connection) -> None:
    """Run ``PRAGMA quick_check`` and refuse a damaged database (spec §17.4)."""
    cur = await conn.execute("PRAGMA quick_check")
    rows = [str(row[0]) for row in await cur.fetchall()]
    if rows != ["ok"]:
        detail = ", ".join(rows[:5]) or "no result"
        raise MigrationError(
            f"{INTEGRITY_ERROR} ({detail})",
            code="internal.unexpected",
            hint=(
                "Close Job Signal and restore the newest file from the "
                "data directory's backups folder before starting it again."
            ),
        )


async def migrate(db_path: Path) -> int:
    try:
        return await _migrate(db_path)
    except aiosqlite.DatabaseError as exc:
        raise MigrationError(
            INTEGRITY_ERROR,
            code="internal.unexpected",
            hint=(
                "Close Job Signal and restore the newest file from the "
                "data directory's backups folder before starting it again."
            ),
        ) from exc


async def _migrate(db_path: Path) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    files = list_migration_files()
    async with aiosqlite.connect(db_path) as conn:
        await apply_pragmas(conn)
        # WAL is a property of the file, so ask for it exactly once, while this
        # is the only connection open.  A filesystem that cannot host SQLite's
        # shared-memory WAL (a synced or network folder) keeps its own journal
        # mode instead; the app still runs, and no later connection re-asks and
        # fails on the database-wide lock that switch needs.
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version INTEGER PRIMARY KEY,
              name TEXT NOT NULL,
              applied_at TEXT NOT NULL,
              checksum TEXT NOT NULL
            ) STRICT
            """
        )
        await conn.commit()
        cur = await conn.execute("SELECT version, checksum FROM schema_migrations")
        applied = {int(row[0]): str(row[1]) for row in await cur.fetchall()}
        shipped = max(
            (int(path.name.split("_", 1)[0]) for path in files),
            default=0,
        )
        newer = sorted(version for version in applied if version > shipped)
        if newer:
            # An older build cannot know what a newer migration changed. Refuse
            # rather than write into a schema it was not written for.
            raise MigrationError(
                "this data directory was written by a newer version of Job "
                f"Signal (schema {newer[-1]}, this build ships schema {shipped}).",
                code="storage.migration_required",
                hint=(
                    "Reinstall the newer version of Job Signal, or restore a "
                    f"copy from {db_path.parent / 'backups'}."
                ),
            )
        pending = []
        for path in files:
            version = int(path.name.split("_", 1)[0])
            sql = path.read_text(encoding="utf-8")
            checksum = _checksum(sql)
            if version in applied:
                if applied[version] != checksum:
                    # The file changed after this directory applied it.  Say
                    # which file, both digests, and the command that repairs
                    # it: a bare "Connection Failed" in the shell sent the
                    # last user looking for a network problem.
                    raise MigrationError(
                        f"migration checksum mismatch: {path.name} "
                        f"(recorded {applied[version][:12]}, shipped "
                        f"{checksum[:12]})",
                        code="storage.migration_required",
                        hint=(
                            "Close Job Signal and run: python "
                            "scripts/repair_migration_checksums.py --data-dir "
                            f'"{db_path.parent}" --apply   (or restore a copy '
                            f"from {db_path.parent / 'backups'})."
                        ),
                    )
                continue
            pending.append((version, path.name, sql, checksum))
        if pending:
            await backup_database(db_path)
        latest = max(applied) if applied else 0
        for version, name, sql, checksum in pending:
            await conn.executescript(sql)
            repair = MIGRATION_REPAIRS.get(version)
            if repair is not None:
                await repair(conn)
            await conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at, checksum) "
                "VALUES (?, ?, ?, ?)",
                (version, name, _iso_now(), checksum),
            )
            await conn.commit()
            latest = version
        await check_integrity(conn)
        return latest


def migration_checksum(path: Path) -> str:
    return _checksum(path.read_text(encoding="utf-8"))
