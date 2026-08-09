"""Deterministic confidence scoring from run features."""

from __future__ import annotations

from typing import Any

FACTOR_NAMES: tuple[str, ...] = (
    "data_completeness",
    "data_freshness",
    "evidence_strength",
    "reconciliation_quality",
    "historical_pattern_support",
    "rule_model_certainty",
)

DEFAULT_FACTOR_WEIGHTS: dict[str, float] = {
    "data_completeness": 0.25,
    "data_freshness": 0.20,
    "evidence_strength": 0.20,
    "reconciliation_quality": 0.15,
    "historical_pattern_support": 0.10,
    "rule_model_certainty": 0.10,
}

DEFAULT_ROLLUP_WEIGHTS: dict[str, float] = {
    "data_quality": 0.45,
    "evidence_strength": 0.35,
    "calibration": 0.20,
}

STALE_SNAPSHOT_THRESHOLD_HOURS = 24.0
STALE_DATA_FRESHNESS_CAP = 0.5

_ROLLUP_FACTOR_GROUPS: dict[str, tuple[str, ...]] = {
    "data_quality": ("data_completeness", "data_freshness"),
    "evidence_strength": ("evidence_strength", "reconciliation_quality"),
    "calibration": ("historical_pattern_support", "rule_model_certainty"),
}


def _clamp(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, value))


def _resolve_weights(
    *,
    factor_weights: dict[str, float] | None,
    rollup_weights: dict[str, float] | None,
) -> tuple[dict[str, float], dict[str, float]]:
    factors = dict(DEFAULT_FACTOR_WEIGHTS)
    if factor_weights:
        factors.update(factor_weights)
    rollups = dict(DEFAULT_ROLLUP_WEIGHTS)
    if rollup_weights:
        rollups.update(rollup_weights)
    return factors, rollups


def compute_subscores(features: dict[str, Any]) -> dict[str, float]:
    """Map raw run features to six normalised sub-scores in ``[0, 1]``."""
    finding_count = int(features.get("finding_count", 0))
    if finding_count == 0:
        return {name: 0.5 for name in FACTOR_NAMES}

    name_pct = float(features.get("findings_with_customer_name_pct", 0))
    lag_hours = float(features.get("snapshot_lag_hours", 0))
    drill_down_count = int(features.get("drill_down_count", 0))
    evidence_count = int(features.get("evidence_count", 0))
    coarse_segment_matches = int(features.get("coarse_segment_matches", 0))
    coarse_invoice_count = int(features.get("coarse_invoice_count", 0))

    data_completeness = _clamp(0.70 + 0.30 * name_pct)
    data_freshness = _clamp(1.0 - lag_hours / 168.0)
    if lag_hours > STALE_SNAPSHOT_THRESHOLD_HOURS:
        data_freshness = min(data_freshness, STALE_DATA_FRESHNESS_CAP)

    evidence_strength = 0.75 if drill_down_count > 0 else 0.50
    if evidence_count >= finding_count + 1:
        evidence_strength += 0.25
    evidence_strength = _clamp(evidence_strength)

    if coarse_segment_matches >= finding_count:
        alignment = min(1.0, drill_down_count / max(coarse_invoice_count, 1))
        reconciliation_quality = _clamp(0.85 + 0.15 * alignment)
    else:
        reconciliation_quality = 0.60

    contract_coverage_pct = features.get("contract_coverage_pct")
    if contract_coverage_pct is not None:
        reconciliation_quality = _clamp(
            reconciliation_quality + 0.10 * (float(contract_coverage_pct) - 0.5)
        )

    historical_pattern_support = _clamp(
        float(features.get("historical_pattern_support", 0.5))
    )
    rule_model_certainty = _clamp(
        float(features.get("rule_model_certainty", 0.95))
    )

    return {
        "data_completeness": round(data_completeness, 4),
        "data_freshness": round(data_freshness, 4),
        "evidence_strength": round(evidence_strength, 4),
        "reconciliation_quality": round(reconciliation_quality, 4),
        "historical_pattern_support": round(historical_pattern_support, 4),
        "rule_model_certainty": round(rule_model_certainty, 4),
    }


def _weighted_group_score(
    subscores: dict[str, float],
    *,
    group: str,
    factor_weights: dict[str, float],
) -> float:
    keys = _ROLLUP_FACTOR_GROUPS[group]
    numerator = sum(factor_weights[key] * subscores[key] for key in keys)
    denominator = sum(factor_weights[key] for key in keys)
    if denominator <= 0:
        return 0.5
    return numerator / denominator


def compute_confidence(
    features: dict[str, Any],
    *,
    factor_weights: dict[str, float] | None = None,
    rollup_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Return sub-scores, roll-ups, weights, and final clamped confidence."""
    factors, rollups = _resolve_weights(
        factor_weights=factor_weights,
        rollup_weights=rollup_weights,
    )
    subscores = compute_subscores(features)

    data_quality = _weighted_group_score(
        subscores,
        group="data_quality",
        factor_weights=factors,
    )
    evidence_strength = _weighted_group_score(
        subscores,
        group="evidence_strength",
        factor_weights=factors,
    )
    calibration = _weighted_group_score(
        subscores,
        group="calibration",
        factor_weights=factors,
    )

    raw_confidence = (
        rollups["data_quality"] * data_quality
        + rollups["evidence_strength"] * evidence_strength
        + rollups["calibration"] * calibration
    )
    confidence = _clamp(raw_confidence)

    return {
        "confidence": round(confidence, 4),
        "data_quality": round(data_quality, 4),
        "evidence_strength": round(evidence_strength, 4),
        "calibration_factor": round(calibration, 4),
        "subscores": subscores,
        "weights": {
            "factor_weights": factors,
            "rollup_weights": rollups,
        },
    }
