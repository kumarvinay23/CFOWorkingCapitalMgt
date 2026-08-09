"""Request/response schemas for orchestrator Run Console API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AnalysisScopeIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    entities: list[str] = Field(default_factory=list)
    period_start: str | None = None
    period_end: str | None = None
    currency: str = "GBP"


class OrchestratorRunRequest(BaseModel):
    """Payload for ``POST /api/v1/orchestrator/runs``."""

    run_id: str | None = None
    tenant_id: str = "tenant_001"
    requested_by: str = "cfo_user_001"
    analysis_scope: AnalysisScopeIn = Field(default_factory=AnalysisScopeIn)
    agents_requested: list[str] = Field(default_factory=list)
    materiality_threshold: float = Field(default=25_000.0, ge=0.0)
    approval_policy: str = "human_approval_required"
    data_quality_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    snapshot_id: str | None = None
    as_of: datetime | None = None


class AgentRosterEntryOut(BaseModel):
    agent_id: str
    label: str
    status: str  # live | stub | managed


class OrchestratorRunSummaryOut(BaseModel):
    run_id: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    tenant_id: str | None = None
    requested_by: str | None = None
    output_status: str | None = None
    data_quality_score: float | None = None
    opportunities_created: int | None = None
    total_cash_opportunity: float | None = None
    currency: str | None = None


class OrchestratorRunListOut(BaseModel):
    runs: list[OrchestratorRunSummaryOut]


class TimelineRowOut(BaseModel):
    phase: str
    agent_id: str
    run_id: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: float | None = None
    skipped: bool | None = None
    parallel: bool = False
    notes: str = ""


class OrchestratorTimelineOut(BaseModel):
    parent_run_id: str
    found: bool
    parent_status: str | None = None
    output_summary: dict[str, Any] = Field(default_factory=dict)
    parallel_pair_count: int = 0
    parallel_specialist_groups: list[list[str]] = Field(default_factory=list)
    rows: list[TimelineRowOut] = Field(default_factory=list)


class OrchestratorRunDetailOut(BaseModel):
    run_id: str
    agent_id: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    goal: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    tenant_id: str | None = None
    requested_by: str | None = None
