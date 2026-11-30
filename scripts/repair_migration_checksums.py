"""Repair migration-checksum drift in a Job Signal data directory.

Usage:
    python scripts/repair_migration_checksums.py                # show the plan
    python scripts/repair_migration_checksums.py --apply        # repair it
    python scripts/repair_migration_checksums.py --data-dir DIR

A data directory records the digest of every migration it applied.  A build
that edits an already-applied migration leaves that record stale, and the
worker refuses to start (the shell shows "Connection Failed" because the
handshake never happens).  This script adopts the shipped digests when the
drift cannot have changed the schema; see
``app/infrastructure/persistence/sqlite/repair.py`` for the exact conditions.
It is safe to run repeatedly: with nothing to repair it changes nothing.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.infrastructure.persistence.sqlite import repair  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="worker data directory (default: this user's desktop app data)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="perform the repair; without it only the plan is printed",
    )
    args = parser.parse_args()

    data_dir = args.data_dir or repair.default_data_dir()
    if data_dir is None:
        print("pass --data-dir: the data directory could not be located", file=sys.stderr)
        return 2
    db_path = data_dir / "lodestar.sqlite"
    try:
        plan = repair.plan_repair(db_path)
    except repair.RepairRefused as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 3

    print(f"database : {db_path}")
    if not plan.needed:
        print("nothing to repair: every applied migration matches its shipped file")
        return 0
    for drift in plan.drifts:
        print(
            f"drift    : {drift.name} recorded {drift.recorded[:12]} "
            f"shipped {drift.shipped[:12]} (no schema DDL)"
        )
    for statement in plan.replayed:
        print(f"replay   : {statement}")
    if not args.apply:
        print("dry run: pass --apply to back up and adopt these checksums")
        return 0

    try:
        written = repair.apply_repair(plan)
    except repair.RepairRefused as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 3
    for path in written:
        print(f"backed up: {path}")
    print("repaired: the worker can start on this data directory again")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
