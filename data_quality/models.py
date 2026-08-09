"""Immutable Phase 36g contracts for Data Quality facts and coverage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DatasetName = Literal[
    "accounts_receivable",
    "accounts_payable",
    "contracts",
    "cash_forecast",
]
DimensionName = Literal[
    "completeness",
    "consistency",
    "freshness",
    "reconciliation",
    "master_data",
]
Severity = Literal["warning", "critical"]
DqStatus = Literal["passed", "passed_with_warnings", "failed"]
AssessmentState = Literal[
    "assessed",
    "degraded",
    "missing_required",
    "not_assessed",
]
ScanMode = Literal["aggregate_sql", "streaming_upload", "row_fallback"]


@dataclass(frozen=True)
class QualityIssue:
    dataset: str
    code: str
    message: str
    dimension: DimensionName
    severity: Severity = "warning"
    count: int = 1
    impact: str = ""
    disables: tuple[str, ...] = ()


@dataclass
class DatasetAssessment:
    dataset: str
    rows: int
    issues: list[QualityIssue] = field(default_factory=list)
    score: float = 1.0
    dimension_scores: dict[str, float] = field(default_factory=dict)


class DatasetQualityFacts(BaseModel):
    """Complete or explicitly degraded source facts consumed by the scorer."""

    model_config = ConfigDict(frozen=True)

    dataset: DatasetName
    row_count: int = Field(ge=0)
    columns_present: frozenset[str] = Field(default_factory=frozenset)
    captured_at: datetime | None = None
    scan_mode: ScanMode = "row_fallback"
    scan_complete: bool = False
    issue_counts: dict[str, int] = Field(default_factory=dict)
    sample_refs: dict[str, list[str]] = Field(default_factory=dict)
    reconciliation: dict[str, bool | Decimal | int | float | None] = Field(
        default_factory=dict
    )
    source_coverage: dict[str, str | int | bool | None] = Field(
        default_factory=dict
    )

    @field_validator("issue_counts")
    @classmethod
    def _non_negative_issue_counts(cls, value: dict[str, int]) -> dict[str, int]:
        if any(count < 0 for count in value.values()):
            raise ValueError("Data Quality issue counts cannot be negative")
        return dict(value)

    @field_validator("sample_refs")
    @classmethod
    def _bound_sample_references(
        cls,
        value: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        return {
            str(code): [str(ref) for ref in refs[:100]]
            for code, refs in value.items()
        }


class DatasetCoverage(BaseModel):
    """Auditable statement of what was and was not assessed."""

    model_config = ConfigDict(frozen=True)

    dataset: DatasetName
    state: AssessmentState
    source_present: bool
    row_count: int = Field(ge=0)
    columns_present: list[str] = Field(default_factory=list)
    scan_mode: ScanMode = "row_fallback"
    scan_complete: bool = False
    captured_at: datetime | None = None
    missing_required_columns: list[str] = Field(default_factory=list)
    unsupported_columns: list[str] = Field(default_factory=list)


class DimensionScoreBreakdown(BaseModel):
    model_config = ConfigDict(frozen=True)

    score: float = Field(ge=0.0, le=1.0)
    weight: float = Field(ge=0.0, le=1.0)
    weighted_contribution: float = Field(ge=0.0, le=1.0)


class ScoreBreakdown(BaseModel):
    model_config = ConfigDict(frozen=True)

    dimensions: dict[str, DimensionScoreBreakdown]
    overall_score: float = Field(ge=0.0, le=1.0)


def facts_from_assessment(
    assessment: DatasetAssessment,
    *,
    columns_present: set[str],
    captured_at: datetime | None,
    scan_mode: ScanMode = "row_fallback",
    scan_complete: bool = False,
) -> DatasetQualityFacts:
    """Build the Phase 36g facts envelope around the legacy row evaluator."""

    return DatasetQualityFacts(
        dataset=assessment.dataset,
        row_count=assessment.rows,
        columns_present=frozenset(columns_present),
        captured_at=captured_at,
        scan_mode=scan_mode,
        scan_complete=scan_complete,
        issue_counts={issue.code: issue.count for issue in assessment.issues},
    )


def model_dump_json_safe(model: BaseModel) -> dict[str, Any]:
    """Return JSON-safe output for inclusion in signed agent-run payloads."""

    return model.model_dump(mode="json")
