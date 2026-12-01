"""A worker that cannot migrate says why, instead of looking like a bad network.

The shell answers every request before ``worker.ready`` with "worker is not
available"; the only way it can show the real cause is the structured line the
worker writes on the way out.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _drifted_data_dir(tmp_path: Path) -> Path:
    """A migrated database whose newest migration now hashes differently."""
    from app.infrastructure.persistence.sqlite.migrator import migrate

    data = tmp_path / "data"
    data.mkdir()
    db = data / "lodestar.sqlite"
    asyncio.run(migrate(db))
    con = sqlite3.connect(db)
    # 0023 is a data-only migration, so checksum drift is repairable.  The
    # newest migration now changes the FTS schema, and the repair tool refuses
    # to adopt a checksum for a schema-changing migration (by design).
    con.execute(
        "UPDATE schema_migrations SET checksum = 'draft' WHERE version = 23"
    )
    con.commit()
    con.close()
    return data


def _startup_failure(stderr: str) -> dict:
    for line in stderr.splitlines():
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("event") == "worker.startup_failed":
            return record
    raise AssertionError(f"no worker.startup_failed line in:\n{stderr}")


def test_migration_failure_is_readable_and_repairable(tmp_path: Path) -> None:
    data = _drifted_data_dir(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "app.worker.main", "--data-dir", str(data)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 4, result.stderr
    failure = _startup_failure(result.stderr)
    assert failure["code"] == "storage.migration_required"
    assert "checksum mismatch" in failure["message"]
    assert "repair_migration_checksums.py" in failure["hint"]
    assert "--apply" in failure["hint"]
    assert Path(failure["data_dir"]).resolve() == data.resolve()

    # stdout stays protocol-only: nothing was ready to speak to.
    assert result.stdout.strip() == ""

    # The same reason lands in the worker log, where the shell's log viewer
    # and a person reading the file will look.
    log = (data / "logs" / "worker.log").read_text(encoding="utf-8")
    assert "worker.startup_failed" in log
    assert "checksum mismatch" in log


def test_the_repair_script_makes_the_worker_start(tmp_path: Path) -> None:
    data = _drifted_data_dir(tmp_path)
    repair = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "repair_migration_checksums.py"),
            "--data-dir",
            str(data),
            "--apply",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert repair.returncode == 0, repair.stderr
    assert "repaired" in repair.stdout

    again = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "repair_migration_checksums.py"),
            "--data-dir",
            str(data),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert again.returncode == 0
    assert "nothing to repair" in again.stdout

    # The worker now reaches its handshake on that directory.
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app.worker.main",
            "--data-dir",
            str(data),
            "--no-background-discovery",
        ],
        cwd=str(ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert worker.stdout is not None
        ready = json.loads(worker.stdout.readline())
        assert ready["type"] == "event"
        assert ready["topic"] == "worker.ready"
    finally:
        worker.kill()
        worker.wait(timeout=60)
