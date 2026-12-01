"""Calibration must reorder nothing and stay inside [0, 1]."""

from __future__ import annotations

from app.domain.services.calibration import (
    apply_curve,
    expected_calibration_error,
    fit_isotonic,
)


def test_isotonic_curve_is_non_decreasing() -> None:
    curve = fit_isotonic([(0.1, 0.0), (0.2, 1.0), (0.3, 0.0), (0.8, 1.0)])
    values = [rate for _score, rate in curve]
    assert values == sorted(values)
    assert curve[0][0] <= 0.1 and curve[-1][0] >= 0.3


def test_isotonic_pools_violators_and_is_deterministic() -> None:
    points = [(0.9, 1.0), (0.1, 0.0), (0.5, 0.0), (0.5, 1.0)]
    first = fit_isotonic(points)
    second = fit_isotonic(list(reversed(points)))
    assert first == second
    assert all(0.0 <= rate <= 1.0 for _score, rate in first)


def test_apply_curve_clamps_instead_of_extrapolating() -> None:
    curve = ((0.2, 0.05), (0.8, 0.75))
    assert apply_curve(0.0, curve) == 0.05
    assert apply_curve(1.0, curve) == 0.75
    assert apply_curve(0.5, curve) == 0.4
    assert apply_curve(None, curve) is None
    assert apply_curve(0.5, ()) == 0.5


def test_ece_is_zero_for_a_perfectly_calibrated_bucket() -> None:
    assert expected_calibration_error([0.5, 0.5], [1.0, 0.0]) == 0.0
    assert expected_calibration_error([], []) is None
    assert expected_calibration_error([None], [1.0]) is None
