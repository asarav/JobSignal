"""Backfill requirements and keywords for every stored posting (accuracy plan Phase 1).

Runs the app's own pipeline (`KeywordPersistenceService.backfill`) in batches:
each batch analyzes the next postings that are still missing a current revision,
so an interrupted pass resumes where it stopped and no posting is analyzed twice
in one batch.  This is the same call the worker's maintenance loop makes.

Usage:
    python scripts/backfill_quality_corpus.py --data-dir <worker dir>
    python scripts/backfill_quality_corpus.py --data-dir <worker dir> --batch 500
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import importlib  # noqa: E402

from app.application.keywords import KeywordPersistenceService  # noqa: E402
from app.worker.composition_root import build_container  # noqa: E402

# The config module moved once already; resolve it instead of hard-coding a path.
for _name in (
    "app.application.config",
    "app.config",
    "app.settings",
    "app.worker.config",
    "app.shared.config",
):
    try:
        AppConfig = importlib.import_module(_name).AppConfig
        break
    except (ImportError, AttributeError):
        continue
else:  # pragma: no cover - layout changed beyond the known names.
    raise SystemExit("AppConfig not found; check where it lives now")


async def _drain(data_dir: str, batch: int) -> int:
    container = build_container(
        AppConfig().with_data_dir(data_dir),
        log_dir=None,
    )
    await container.uow_factory.initialize()
    try:
        service = KeywordPersistenceService(container)
        total = 0
        while True:
            result = await service.backfill(limit=batch)
            total += int(result["processed"])
            print(
                "backfill: "
                f"processed={result['processed']} total={total} "
                f"remaining={result['remaining']} "
                f"taxonomy={result['taxonomy_version']} "
                f"requirements={result['requirements_version']}",
                flush=True,
            )
            if not result["processed"]:
                return 1 if result["remaining"] else 0
            if not result["remaining"]:
                return 0
    finally:
        # The pool's aiosqlite threads keep the interpreter alive, so a drained
        # pass must close them or the driver would print remaining=0 and hang.
        await container.uow_factory.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, help="worker data directory")
    parser.add_argument("--batch", type=int, default=500, help="postings per batch")
    args = parser.parse_args()
    return asyncio.run(_drain(args.data_dir, args.batch))


if __name__ == "__main__":
    raise SystemExit(main())
