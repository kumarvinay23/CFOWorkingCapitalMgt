"""Deterministic forecast error metrics for confidence calibration (Phase 30e)."""

from __future__ import annotations

import math
from typing import Any

__all__ = [
    "COLD_START_FORECAST_ERROR_SCORE",
    "compute_variance_metrics",
    "historical_forecast_error_score",
    "summarize_forecast_variance",
]

COLD_START_FORECAST_ERROR_SCORE = 0.5


def compute_variance_metrics(*, projected: float, actual: float) -> dict[str, float]:
    """Return signed error and symmetric absolute percentage error for one week."""
    error_gbp = round(actual - projected, 2)
    denominator = max((abs(projected) + abs(actual)) / 2.0, 1.0)
    error_pct = round(abs(error_gbp) / denominator, 6)
    return {"error_gbp": error_gbp, "error_pct": error_pct}


def historical_forecast_error_score(variance_rows: list[dict[str, Any]]) -> float:
    """Map variance history to an exponential calibration score in ``(0, 1]``."""
    if not variance_rows:
        return COLD_START_FORECAST_ERROR_SCORE
    mape = sum(float(row["error_pct"]) for row in variance_rows) / len(variance_rows)
    return round(math.exp(-mape), 4)


def summarize_forecast_variance(variance_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate MAPE and bias for audit metadata."""
    if not variance_rows:
        return {
            "prior_variance_count": 0,
            "mape": None,
            "bias_gbp": None,
        }
    errors = [float(row["error_gbp"]) for row in variance_rows]
    pcts = [float(row["error_pct"]) for row in variance_rows]
    return {
        "prior_variance_count": len(variance_rows),
        "mape": round(sum(pcts) / len(pcts), 6),
        "bias_gbp": round(sum(errors) / len(errors), 2),
    }
