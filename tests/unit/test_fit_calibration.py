"""Fit calibration: held-out error, save-rate proxy, and confirmation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.application.fit_calibration import (
    FitCalibrationService,
    calibrate,
    curve_for,
)
from app.domain.services.calibration import apply_curve, fit_isotonic, holdout_curve
from tests.support.containers import build_test_container

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _job(job_id: str) -> dict[str, object]:
    return {
        "id": job_id,
        "company_id": "co_1",
        "source_id": "src_1",
        "title": "Software Engineer",
        "posting_status": "active",
        "canonical_url": f"https://acme.test/jobs/{job_id}",
        "description_text": "Build reliable systems.",
        "required_skills": [],
        "preferred_skills": [],
        "first_seen_at": NOW.isoformat(),
        "fetched_at": NOW.isoformat(),
    }


async def _seed(container, count: int, *, offsets: int = 0) -> None:
    async with container.uow_factory() as uow:
        await uow.resumes.add_profile("default", "Default")
        for index in range(count):
            job_id = f"job_{offsets + index:03d}"
            container.uow_factory.jobs[job_id] = _job(job_id)
            fit = 0.9 if index % 2 == 0 else 0.2
            await uow.matches.save_result(
                f"match_{job_id}",
                job_id,
                "default",
                None,
                "fit.weighted_v1",
                "1.7.0",
                {},
                f"hash_{job_id}",
                fit,
                0.9,
                [],
                NOW,
            )
            state = "saved" if index % 2 == 0 else "dismissed"
            await uow.job_user_state.set(job_id, state, note=None, updated_at=NOW)
        await uow.commit()


def test_holdout_curve_measures_error_on_unseen_feedback() -> None:
    points = [(0.9, 1.0), (0.85, 1.0), (0.8, 1.0), (0.75, 1.0), (0.2, 0.0)]
    points += [(0.15, 0.0), (0.1, 0.0), (0.05, 0.0), (0.3, 0.0), (0.35, 1.0)]
    curve, ece, save_rate, holdout_n = holdout_curve(points, holdout_every=5)
    assert curve
    assert ece is not None and 0.0 <= ece <= 0.5
    assert save_rate is not None and 0.0 <= save_rate <= 1.0
    assert holdout_n == 2


def test_apply_curve_is_monotone_and_clamps() -> None:
    curve = fit_isotonic([(0.2, 0.0), (0.4, 0.0), (0.6, 1.0), (0.8, 1.0)])
    low = apply_curve(0.3, curve)
    high = apply_curve(0.7, curve)
    assert low is not None and high is not None and low <= high
    assert apply_curve(-1.0, curve) == curve[0][1]
    assert apply_curve(2.0, curve) == curve[-1][1]


@pytest.mark.asyncio
async def test_calibration_proposal_needs_enough_feedback_and_confirmation() -> None:
    container = build_test_container()
    await _seed(container, 6)
    service = FitCalibrationService(container)

    short = await service.evaluate("default")
    assert short["sample_size"] == 6
    assert short["proposal"] is None
    stored = await service.confirm("default")
    assert stored["saved"] is False

    await _seed(container, 24, offsets=6)
    long = await service.evaluate("default")
    assert long["sample_size"] == 30
    assert long["proposal"] is not None
    assert long["proposal"]["requires_confirmation"] is True
    assert long["proposal"]["save_rate_proxy"] is not None
    assert long["proposal"]["calibration_error"] is not None
    # Nothing is written before the confirmation.
    assert long["accepted_curve_points"] == 0

    saved = await service.confirm("default")
    assert saved["saved"] is True and saved["curve_points"] >= 1

    accepted = await service.evaluate("default")
    assert accepted["accepted_curve_points"] >= 1


def test_curve_helpers_ignore_unconfirmed_state() -> None:
    assert curve_for(None) == ()
    assert curve_for({}) == ()
    assert calibrate(0.5, curve_for(None)) == 0.5
    curve = ((0.0, 0.1), (1.0, 0.9))
    assert calibrate(0.5, curve) == 0.5
    assert curve_for({"curve": [[0.0, 0.1], [1.0, 0.9]]}) == curve
