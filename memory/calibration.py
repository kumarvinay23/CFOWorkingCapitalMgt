"""Derive historical pattern support from episodic memory aggregates."""

from __future__ import annotations

from typing import Any

COLD_START_SCORE = 0.5


def _clamp(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, value))


def compute_historical_pattern_support(
    row: dict[str, Any] | None,
    *,
    alpha: float = 1.0,
    beta: float = 2.0,
) -> tuple[float, dict[str, Any]]:
    """Map episodic aggregates to a statistically smoothed calibration sub-score in ``[0, 1]``.

    Uses Laplace smoothing to prevent low-volume execution paths from producing
    skewed, overly optimistic, or volatile scores.
    """
    if row is None:
        return COLD_START_SCORE, {"source": "cold_start", "prior_run_count": 0}

    completed = max(0, int(row.get("completed_count", 0)))
    needs_approval = max(0, int(row.get("needs_approval_count", 0)))
    failed = max(0, int(row.get("failed_count", 0)))

    terminal_run_count = completed + needs_approval + failed

    if terminal_run_count <= 0:
        return COLD_START_SCORE, {"source": "cold_start", "prior_run_count": 0}

    weighted_successes = completed + (0.75 * needs_approval)
    raw_success_rate = weighted_successes / terminal_run_count
    smoothed_success_rate = (weighted_successes + alpha) / (terminal_run_count + beta)
    score = _clamp(0.35 + (0.65 * smoothed_success_rate))

    meta: dict[str, Any] = {
        "source": "episodic_memory",
        "prior_run_count": terminal_run_count,
        "prior_completed_count": completed,
        "prior_needs_approval_count": needs_approval,
        "prior_failed_count": failed,
        "raw_success_rate": round(raw_success_rate, 6),
        "smoothed_success_rate": round(smoothed_success_rate, 6),
    }
    if row.get("last_confidence") is not None:
        meta["last_confidence"] = float(row["last_confidence"])
    return round(score, 4), meta
