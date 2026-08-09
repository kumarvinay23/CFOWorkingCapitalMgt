"""Stage-7 impact verification adapter (Phase 39g).

Stub Metrics Service: compares realised vs forecast cash impact against a
configurable threshold. Soft-fails when metrics are marked unavailable so the
card can remain In Progress without crashing the workflow transition.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import config

__all__ = [
    "VerificationResult",
    "default_impact_threshold_pct",
    "verify_impact",
]

_DEFAULT_THRESHOLD_PCT = 0.50


def default_impact_threshold_pct() -> float:
    try:
        return float(
            getattr(config, "WORKFLOW_IMPACT_THRESHOLD_PCT", _DEFAULT_THRESHOLD_PCT)
        )
    except (TypeError, ValueError):
        return _DEFAULT_THRESHOLD_PCT


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of stage-7 realised-vs-forecast verification."""

    passed: bool
    soft_fail: bool
    realised_impact_gbp: float | None
    forecast_impact_gbp: float | None
    impact_verification_pct: float | None
    verification_status: str
    reason: str | None
    threshold_pct: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "soft_fail": self.soft_fail,
            "realised_impact_gbp": self.realised_impact_gbp,
            "forecast_impact_gbp": self.forecast_impact_gbp,
            "impact_verification_pct": self.impact_verification_pct,
            "verification_status": self.verification_status,
            "reason": self.reason,
            "threshold_pct": self.threshold_pct,
        }


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def verify_impact(
    row: Mapping[str, Any],
    *,
    payload: Mapping[str, Any] | None = None,
    threshold_pct: float | None = None,
) -> VerificationResult:
    """Verify realised impact against forecast (stub Metrics Service).

    Payload knobs:
    - ``metrics_unavailable`` / ``metrics_error`` → soft-fail (hold In Progress)
    - ``realised_impact_gbp`` → explicit realised amount
    - ``force_verification_status`` → override (tests / manual)
    - ``skip_metrics`` → treat as passed using forecast (= 100%)
    """
    extra = dict(payload or {})
    threshold = (
        float(threshold_pct)
        if threshold_pct is not None
        else default_impact_threshold_pct()
    )
    threshold = max(0.0, min(1.0, threshold))

    forecast = _float(row.get("forecast_impact_gbp"))
    if forecast is None:
        forecast = _float(row.get("estimated_cash_impact_gbp"))

    if extra.get("metrics_unavailable") or extra.get("metrics_error"):
        reason = str(
            extra.get("metrics_error")
            or extra.get("reason")
            or "Metrics Service unavailable"
        )
        return VerificationResult(
            passed=False,
            soft_fail=True,
            realised_impact_gbp=_float(extra.get("realised_impact_gbp")),
            forecast_impact_gbp=forecast,
            impact_verification_pct=None,
            verification_status="pending",
            reason=reason,
            threshold_pct=threshold,
        )

    force = extra.get("force_verification_status")
    if force in {"failed", "pending"} and not extra.get("skip_metrics"):
        realised = _float(extra.get("realised_impact_gbp"))
        pct = None
        if realised is not None and forecast not in (None, 0.0):
            pct = abs(realised) / abs(forecast)
        return VerificationResult(
            passed=False,
            soft_fail=force == "pending",
            realised_impact_gbp=realised,
            forecast_impact_gbp=forecast,
            impact_verification_pct=pct,
            verification_status=str(force),
            reason=str(extra.get("reason") or f"Verification forced to {force}"),
            threshold_pct=threshold,
        )

    # Default stub: realised defaults to forecast when omitted (None only — keep 0.0).
    realised = _float(extra.get("realised_impact_gbp"))
    if realised is None:
        realised = forecast

    if forecast is None or forecast == 0.0:
        # No positive forecast to ratio against. Pass only when realised is
        # missing/zero; fail when realised is strictly negative (adverse yield).
        realised_val = 0.0 if realised is None else realised
        if realised_val < 0.0:
            return VerificationResult(
                passed=False,
                soft_fail=False,
                realised_impact_gbp=realised,
                forecast_impact_gbp=forecast,
                impact_verification_pct=0.0,
                verification_status="failed",
                reason=(
                    f"Realised impact £{realised_val:,.0f} is negative against "
                    "a zero/missing forecast"
                ),
                threshold_pct=threshold,
            )
        return VerificationResult(
            passed=True,
            soft_fail=False,
            realised_impact_gbp=realised,
            forecast_impact_gbp=forecast,
            impact_verification_pct=None if realised is None else 0.0,
            verification_status="passed",
            reason=None,
            threshold_pct=threshold,
        )

    realised_val = realised if realised is not None else 0.0
    pct = abs(realised_val) / abs(forecast)

    if pct + 1e-12 < threshold:
        return VerificationResult(
            passed=False,
            soft_fail=False,
            realised_impact_gbp=realised,
            forecast_impact_gbp=forecast,
            impact_verification_pct=pct,
            verification_status="failed",
            reason=(
                f"Realised impact {pct:.1%} below threshold {threshold:.0%} "
                f"of forecast £{abs(forecast):,.0f}"
            ),
            threshold_pct=threshold,
        )

    return VerificationResult(
        passed=True,
        soft_fail=False,
        realised_impact_gbp=realised,
        forecast_impact_gbp=forecast,
        impact_verification_pct=pct,
        verification_status="passed",
        reason=None,
        threshold_pct=threshold,
    )
