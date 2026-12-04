"""SQLite stores for the Phase 3 phrases and the Phase 5 fit curve."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import aiosqlite


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class SqliteFitCalibrationRepository:
    """One accepted fit curve per candidate profile."""

    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn
        self._now = clock_now
        self._conn.row_factory = aiosqlite.Row

    async def get(self, profile_id: str) -> Mapping[str, object] | None:
        cur = await self._conn.execute(
            "SELECT * FROM fit_calibrations WHERE candidate_profile_id = ?",
            (profile_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        try:
            points = json.loads(row["curve_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            return None
        curve = [
            (float(point[0]), float(point[1]))
            for point in points
            if isinstance(point, (list, tuple)) and len(point) == 2
        ]
        return {
            "candidate_profile_id": str(row["candidate_profile_id"]),
            "curve": curve,
            "sample_size": int(row["sample_size"]),
            "created_at": row["created_at"],
        }

    async def set(
        self,
        profile_id: str,
        curve: Sequence[Sequence[float]],
        *,
        sample_size: int,
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO fit_calibrations(
              candidate_profile_id, curve_json, sample_size, created_at
            )
            VALUES (?,?,?,?)
            ON CONFLICT(candidate_profile_id) DO UPDATE SET
              curve_json = excluded.curve_json,
              sample_size = excluded.sample_size,
              created_at = excluded.created_at
            """,
            (
                profile_id,
                json.dumps(
                    [[float(point[0]), float(point[1])] for point in curve],
                    separators=(",", ":"),
                ),
                int(sample_size),
                _iso(self._now()),
            ),
        )


class SqliteJobPhraseRepository:
    """The append-only phrases of each posting revision."""

    def __init__(self, conn: aiosqlite.Connection, clock_now: Any) -> None:
        self._conn = conn

    async def replace_revision(
        self,
        job_id: str,
        revision_hash: str,
        rows: Sequence[Mapping[str, object]],
    ) -> None:
        await self._conn.execute(
            "DELETE FROM job_phrases WHERE job_id = ? AND revision_hash = ?",
            (job_id, revision_hash),
        )
        if not rows:
            return
        await self._conn.executemany(
            """
            INSERT OR REPLACE INTO job_phrases(
              id, job_id, revision_hash, phrase, mentions, score,
              taxonomy_version, extracted_at
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            [
                (
                    str(row["id"]),
                    job_id,
                    revision_hash,
                    str(row["phrase"]),
                    max(1, int(row.get("mentions") or 1)),
                    float(row.get("score") or 0.0),
                    str(row.get("taxonomy_version") or ""),
                    str(row.get("extracted_at") or ""),
                )
                for row in rows
            ],
        )

    async def phrases_for_jobs(
        self, job_ids: Sequence[str]
    ) -> Sequence[Mapping[str, object]]:
        wanted = [str(value) for value in job_ids if value]
        if not wanted:
            return []
        self._conn.row_factory = aiosqlite.Row
        placeholders = ",".join("?" for _ in wanted)
        cur = await self._conn.execute(
            f"SELECT * FROM job_phrases WHERE job_id IN ({placeholders}) "
            "ORDER BY score DESC, phrase",
            wanted,
        )
        return [dict(row) for row in await cur.fetchall()]
