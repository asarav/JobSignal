"""Calibrate the heuristic fit against observed relevance (Phase 5).

The fit score orders postings but is not a probability.  This service reads the
stored fit of every posting the candidate saved, applied to or dismissed and
learns an isotonic ``fit -> relevance`` curve from that feedback, holding out
every fifth observation so the reported calibration error and save-rate proxy are
measured on feedback the curve did not see.  Nothing is written until the
proposal is explicitly confirmed, and the ordering never changes: the curve is
monotone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.domain.services.calibration import (
    apply_curve,
    expected_calibration_error,
    fit_isotonic,
    holdout_curve,
)

#: States that count as a relevant outcome (the candidate kept the posting).
RELEVANT_STATES = frozenset(
    {"saved", "applied", "interested", "interviewing", "offer", "answered"}
)
#: States that count as a negative outcome.
DISMISSED_STATES = frozenset({"dismissed", "hidden"})
#: Fewer confirmed observations than this never become a proposal.
MIN_CALIBRATION_SAMPLE = 20
#: One in this many observations is held out of the learned curve.
HOLDOUT_EVERY = 5


class FitCalibrationService:
    def __init__(self, container: Any) -> None:
        self._container = container

    async def _points(
        self, uow: Any, profile_id: str
    ) -> list[tuple[float, float]]:
        rows = await uow.matches.list_results(profile_id, limit=2_000)
        states = await uow.job_user_state.get_many(
            [str(row.get("job_id")) for row in rows]
        )
        points: list[tuple[float, float]] = []
        for row in rows:
            state = states.get(str(row.get("job_id")))
            if state in RELEVANT_STATES:
                outcome = 1.0
            elif state in DISMISSED_STATES:
                outcome = 0.0
            else:
                continue
            fit = row.get("fit_score")
            if not isinstance(fit, (int, float)):
                continue
            points.append((float(fit), outcome))
        return points

    async def evaluate(
        self, profile_id: str = "default"
    ) -> dict[str, Any]:
        """Report the feedback sample and the curve it supports."""
        async with self._container.uow_factory() as uow:
            points = await self._points(uow, profile_id)
            stored = await uow.fit_calibrations.get(profile_id)
            await uow.commit()
        curve, holdout_ece, save_rate, holdout_n = holdout_curve(
            points, holdout_every=HOLDOUT_EVERY
        )
        raw_ece = expected_calibration_error(
            [score for score, _outcome in points],
            [outcome for _score, outcome in points],
        )
        applied = stored.get("curve") if isinstance(stored, Mapping) else None
        calibration_gain = (
            round(float(raw_ece) - float(holdout_ece), 6)
            if raw_ece is not None and holdout_ece is not None
            else 0.0
        )
        proposal = None
        if len(points) >= MIN_CALIBRATION_SAMPLE and curve:
            proposal = {
                "curve": [[round(x, 4), round(y, 4)] for x, y in curve],
                "sample_size": len(points),
                "holdout_size": holdout_n,
                "calibration_error": holdout_ece,
                "save_rate_proxy": save_rate,
                "requires_confirmation": True,
                "effect": (
                    "Saving recalibrates the displayed fit from your saved, "
                    "applied and dismissed feedback. Ranking order and the "
                    "stored heuristic are unchanged."
                ),
            }
        return {
            "profile_id": profile_id,
            "sample_size": len(points),
            "min_sample": MIN_CALIBRATION_SAMPLE,
            "holdout_size": holdout_n,
            "raw_calibration_error": raw_ece,
            "calibration_error": holdout_ece,
            "calibration_gain": calibration_gain,
            "save_rate_proxy": save_rate,
            "accepted_curve_points": len(applied) if isinstance(applied, list) else 0,
            "proposal": proposal,
            "note": (
                "Calibration compares the heuristic fit with your own saved, "
                "applied and dismissed feedback. A missing outcome is ignored, "
                "and nothing changes unless a proposal is confirmed."
            ),
        }

    async def confirm(
        self, profile_id: str = "default"
    ) -> dict[str, Any]:
        """Persist the learned curve only when it is explicitly confirmed."""
        async with self._container.uow_factory() as uow:
            points = await self._points(uow, profile_id)
            if len(points) < MIN_CALIBRATION_SAMPLE:
                await uow.commit()
                return {
                    "saved": False,
                    "reason": (
                        f"only {len(points)} confirmed observations; "
                        f"{MIN_CALIBRATION_SAMPLE} are needed before a curve "
                        "can be saved"
                    ),
                }
            curve, _holdout_ece, _save_rate, _n = holdout_curve(
                points, holdout_every=HOLDOUT_EVERY
            )
            if not curve:
                await uow.commit()
                return {"saved": False, "reason": "no calibration evidence yet"}
            await uow.fit_calibrations.set(
                profile_id, curve, sample_size=len(points)
            )
            await uow.commit()
        return {
            "saved": True,
            "profile_id": profile_id,
            "curve_points": len(curve),
            "sample_size": len(points),
        }

    async def clear(self, profile_id: str = "default") -> dict[str, Any]:
        async with self._container.uow_factory() as uow:
            await uow.fit_calibrations.set(profile_id, [], sample_size=0)
            await uow.commit()
        return {"cleared": True, "profile_id": profile_id}


def curve_for(stored: Mapping[str, object] | None) -> tuple[tuple[float, float], ...]:
    """The accepted curve as points, or ``()`` when nothing was confirmed."""
    raw = stored.get("curve") if isinstance(stored, Mapping) else None
    if not isinstance(raw, list):
        return ()
    points: list[tuple[float, float]] = []
    for point in raw:
        if isinstance(point, (list, tuple)) and len(point) == 2:
            points.append((float(point[0]), float(point[1])))
    return tuple(sorted(points))


def calibrate(score: float | None, curve: Any) -> float | None:
    """Apply an accepted curve to a fit score (monotone; order is unchanged)."""
    points = curve_for(curve) if isinstance(curve, Mapping) else tuple(curve)
    return apply_curve(score, points) if points else score


__all__ = [
    "FitCalibrationService",
    "HOLDOUT_EVERY",
    "MIN_CALIBRATION_SAMPLE",
    "calibrate",
    "curve_for",
    "fit_isotonic",
]
