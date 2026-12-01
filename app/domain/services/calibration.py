"""Calibrate heuristic fit scores against observed relevance.

The fit score orders postings but it is not a probability.  Isotonic
regression (pool adjacent violators) learns a monotone map from fit to the
observed rate of a relevant outcome, so ``0.6`` can honestly mean "about six
in ten postings at this score were saved or answered" without changing the
ordering.  Pooling guarantees the map is non-decreasing, which matters: a
calibration curve must never invert two postings the matcher ranked.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

Point = tuple[float, float]


def fit_isotonic(points: Iterable[tuple[float, float]]) -> tuple[Point, ...]:
    """A non-decreasing step/segment curve from ``(score, outcome)`` pairs.

    ``outcome`` is 1.0 for a relevant posting and 0.0 otherwise; callers that
    have counts may repeat values or pass fractional outcomes.  Identical
    scores are aggregated first.  Returns ``(score, calibrated_rate)``
    breakpoints, empty when there is no evidence.
    """
    grouped: dict[float, list[float]] = {}
    for score, outcome in points:
        grouped.setdefault(float(score), []).append(float(outcome))
    if not grouped:
        return ()
    # Each block: [score at its left edge, sum of outcomes, count].
    blocks: list[list[float]] = [
        [score, sum(values), float(len(values))]
        for score, values in sorted(grouped.items())
    ]
    stack: list[list[float]] = []
    for block in blocks:
        stack.append(block)
        while len(stack) >= 2:
            right = stack[-1]
            left = stack[-2]
            if right[1] / right[2] >= left[1] / left[2]:
                break
            stack.pop()
            stack.pop()
            stack.append([left[0], left[1] + right[1], left[2] + right[2]])
    return tuple(
        (round(block[0], 6), round(block[1] / block[2], 6)) for block in stack
    )


def apply_curve(score: float | None, curve: Sequence[Point]) -> float | None:
    """Map one fit score through a calibration curve.

    Scores outside the learned range clamp to the nearest end instead of being
    extrapolated: a linear extrapolation beyond the evidence can leave ``[0, 1]``.
    """
    if score is None or not curve:
        return score
    value = float(score)
    if value <= curve[0][0]:
        return curve[0][1]
    if value >= curve[-1][0]:
        return curve[-1][1]
    for (left_x, left_y), (right_x, right_y) in zip(curve, curve[1:], strict=False):
        if left_x <= value <= right_x:
            if right_x <= left_x:
                return right_y
            share = (value - left_x) / (right_x - left_x)
            return round(left_y + share * (right_y - left_y), 6)
    return curve[-1][1]


def expected_calibration_error(
    scores: Sequence[float | None],
    outcomes: Sequence[float],
    *,
    bins: int = 10,
) -> float | None:
    """Weighted gap between predicted and observed rates, in ``[0, 1]``."""
    pairs = [
        (float(score), float(outcome))
        for score, outcome in zip(scores, outcomes, strict=False)
        if score is not None
    ]
    if not pairs:
        return None
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(max(1, bins))]
    for score, outcome in pairs:
        index = min(bins - 1, max(0, int(score * bins)))
        buckets[index].append((score, outcome))
    total = len(pairs)
    error = 0.0
    for bucket in buckets:
        if not bucket:
            continue
        confidence = sum(score for score, _outcome in bucket) / len(bucket)
        observed = sum(outcome for _score, outcome in bucket) / len(bucket)
        error += (len(bucket) / total) * abs(confidence - observed)
    return round(error, 6)


__all__ = ["apply_curve", "expected_calibration_error", "fit_isotonic"]
