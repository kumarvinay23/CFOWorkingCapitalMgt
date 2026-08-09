"""Action Workflow typed contracts (Phase 39a)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cfo_agent.workflow.status_map import UiStatus

ActorType = Literal["agent", "human", "system"]


class OpportunityWorkflowFields(BaseModel):
    """Workflow columns on ``agent_opportunity`` (Phase 39a+)."""

    model_config = ConfigDict(extra="ignore")

    display_id: str | None = None
    tenant_id: str = "tenant_001"
    workflow_stage: int = 3
    status: UiStatus | str = "new"
    owner_role: str | None = None
    owner_user_id: str | None = None
    owner_name: str | None = None
    approver_role: str | None = None
    opened_at: datetime | None = None
    submitted_for_approval_at: datetime | None = None
    approved_at: datetime | None = None
    rejected_at: datetime | None = None
    execution_started_at: datetime | None = None
    completed_at: datetime | None = None
    rejection_reason: str | None = None
    reopen_reason: str | None = None
    notes: list[Any] = Field(default_factory=list)
    scope_edits: dict[str, Any] = Field(default_factory=dict)
    forecast_impact_gbp: float | None = None
    realised_impact_gbp: float | None = None
    impact_verification_pct: float | None = None
    verification_status: str | None = None
    sla_due_at: datetime | None = None
    sla_warned_50: bool = False
    sla_warned_80: bool = False
    sla_breached: bool = False
    parent_run_id: str | None = None
    source_agent_id: str | None = None
    last_transition_at: datetime | None = None
    last_transition_by: str | None = None


class WorkflowEventRecord(BaseModel):
    """Immutable row shape for ``opportunity_workflow_event``."""

    model_config = ConfigDict(extra="ignore")

    event_id: str | None = None
    opportunity_id: str
    from_status: str | None = None
    to_status: str
    from_stage: int | None = None
    to_stage: int | None = None
    actor_type: ActorType
    actor_id: str
    reason: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    governance_audit_event_id: str | None = None
    created_at: datetime | None = None
