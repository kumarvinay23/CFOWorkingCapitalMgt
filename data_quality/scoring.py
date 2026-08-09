"""Deterministic Data Quality scoring with auditable contributions."""

from __future__ import annotations

from collections.abc import Sequence

from cfo_agent.data_quality.models import (
    DatasetAssessment,
    DimensionScoreBreakdown,
    QualityIssue,
    ScoreBreakdown,
)

DIMENSION_WEIGHTS: dict[str, float] = {
    "completeness": 0.30,
    "consistency": 0.25,
    "freshness": 0.20,
    "reconciliation": 0.15,
    "master_data": 0.10,
}

SEVERITY_WEIGHTS: dict[str, float] = {
    "warning": 1.0,
    "critical": 1.5,
}

# A single optional-field issue must not zero a complete dimension.
ISSUE_PENALTY_CAPS: dict[str, float] = {
    "warning": 0.50,
    "critical": 0.75,
}


def dimension_score_from_issues(
    issues: Sequence[QualityIssue],
    *,
    rows: int,
    dimension: str,
) -> float:
    relevant = [issue for issue in issues if issue.dimension == dimension]
    if not relevant:
        return 1.0
    denom = max(rows, 1)
    penalty = 0.0
    for issue in relevant:
        weight = SEVERITY_WEIGHTS.get(issue.severity, 1.0)
        cap = ISSUE_PENALTY_CAPS.get(issue.severity, 0.50)
        rate = issue.count / denom
        penalty += min(weight * rate, cap)
    return round(max(0.0, 1.0 - min(1.0, penalty)), 4)


def score_dimensions(
    issues: Sequence[QualityIssue],
    *,
    rows: int,
    freshness_override: float | None = None,
) -> dict[str, float]:
    scores = {
        name: dimension_score_from_issues(
            issues,
            rows=rows,
            dimension=name,
        )
        for name in DIMENSION_WEIGHTS
    }
    if freshness_override is not None:
        scores["freshness"] = round(
            min(scores["freshness"], freshness_override),
            4,
        )
    return scores


def blend_dimension_scores(dimension_scores: dict[str, float]) -> float:
    total = sum(
        weight * float(dimension_scores.get(name, 1.0))
        for name, weight in DIMENSION_WEIGHTS.items()
    )
    return round(total, 4)


def aggregate_dimension_scores(
    assessments: Sequence[DatasetAssessment],
) -> dict[str, float]:
    if not assessments:
        return {name: 1.0 for name in DIMENSION_WEIGHTS}
    totals: dict[str, float] = {name: 0.0 for name in DIMENSION_WEIGHTS}
    for assessment in assessments:
        for name in DIMENSION_WEIGHTS:
            totals[name] += float(assessment.dimension_scores.get(name, 1.0))
    count = float(len(assessments))
    return {
        name: round(totals[name] / count, 4)
        for name in DIMENSION_WEIGHTS
    }


def build_score_breakdown(
    dimension_scores: dict[str, float],
) -> ScoreBreakdown:
    """Build contributions whose rounded sum exactly reproduces the score."""

    dimensions: dict[str, DimensionScoreBreakdown] = {}
    for name, weight in DIMENSION_WEIGHTS.items():
        score = round(float(dimension_scores.get(name, 1.0)), 4)
        dimensions[name] = DimensionScoreBreakdown(
            score=score,
            weight=weight,
            weighted_contribution=round(score * weight, 8),
        )
    overall = blend_dimension_scores(dimension_scores)
    return ScoreBreakdown(dimensions=dimensions, overall_score=overall)
