"""In-memory stores for the Phase 3 phrases and the Phase 5 fit curve."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any


class InMemoryFitCalibrationRepository:
    def __init__(self, store: dict[str, dict[str, Any]] | None = None) -> None:
        self._store: dict[str, dict[str, Any]] = (
            store if store is not None else {}
        )

    async def get(self, profile_id: str) -> Mapping[str, object] | None:
        value = self._store.get(profile_id)
        return copy.deepcopy(value) if value is not None else None

    async def set(
        self,
        profile_id: str,
        curve: Sequence[Sequence[float]],
        *,
        sample_size: int,
    ) -> None:
        self._store[profile_id] = {
            "candidate_profile_id": profile_id,
            "curve": [(float(point[0]), float(point[1])) for point in curve],
            "sample_size": int(sample_size),
            "created_at": None,
        }


class InMemoryJobPhraseRepository:
    def __init__(self) -> None:
        self._rows: dict[str, list[dict[str, Any]]] = {}

    async def replace_revision(
        self,
        job_id: str,
        revision_hash: str,
        rows: Sequence[Mapping[str, object]],
    ) -> None:
        kept = [
            row
            for row in self._rows.get(job_id, [])
            if str(row.get("revision_hash")) != revision_hash
        ]
        self._rows[job_id] = [*kept, *(dict(row) for row in rows)]

    async def phrases_for_jobs(
        self, job_ids: Sequence[str]
    ) -> Sequence[Mapping[str, object]]:
        out: list[dict[str, Any]] = []
        for job_id in job_ids:
            out.extend(
                copy.deepcopy(row) for row in self._rows.get(str(job_id), [])
            )
        out.sort(key=lambda row: -float(row.get("score") or 0.0))
        return out
