"""Universal agent contract — the boundary between runtime and any framework / LLM.

Every agent implements the same ``Agent`` protocol regardless of whether it is
backed by LangGraph, a hand-rolled planner, or a deterministic rules engine.
The runtime reads the declared metadata (inputs, tools, schemas, triggers,
approval policy) and calls ``run(goal, context)`` as a pure function over a
data snapshot.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Protocol, Union, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: JSON Schema document (draft 2020-12 or compatible subset).
JsonSchema = dict[str, Any]

#: Typed goal payload passed into ``Agent.run``. Validated against ``goalSchema``.
GoalPayload = dict[str, Any]


class AgentInputSpec(BaseModel):
    """A declared data dependency an agent needs before it can run."""

    model_config = ConfigDict(frozen=True)

    key: str = Field(..., description="Logical name, e.g. 'invoice_ar'.")
    source: str = Field(
        ...,
        description="Where the snapshot is resolved from, e.g. a table or view.",
    )
    required: bool = True
    description: str | None = None


class ToolBinding(BaseModel):
    """A capability from the tool registry that this agent may invoke."""

    model_config = ConfigDict(frozen=True)

    tool_id: str = Field(..., description="Registry id, e.g. 'query-overdue-invoices'.")
    version: str | None = Field(
        default=None,
        description="Pinned tool version; ``None`` accepts the registry default.",
    )


class CronTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["cron"] = "cron"
    expression: str = Field(..., description="Cron schedule, e.g. '0 6 * * 1'.")
    timezone: str | None = Field(
        default=None,
        description=(
            "IANA timezone for wall-clock evaluation, e.g. 'Europe/London'. "
            "When omitted, the schedule is evaluated in UTC."
        ),
    )


class EventTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["event"] = "event"
    event_type: str = Field(..., description="Domain event name, e.g. 'invoice.overdue'.")


class ManualTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["manual"] = "manual"


Trigger = Annotated[
    Union[CronTrigger, EventTrigger, ManualTrigger],
    Field(discriminator="kind"),
]


class ApprovalPolicy(BaseModel):
    """Universal routing and thresholds for human approval of agent output.

    Domain-specific role names, tier bands, and currency are expressed via
    ``currency`` and ``tier_routing_thresholds`` rather than hard-coded fields.
    """

    model_config = ConfigDict(frozen=True)

    default_route: str = Field(
        default="auto",
        description="Default role or system routing target.",
    )
    min_confidence_auto: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="Confidence at or above which output may auto-approve.",
    )
    currency: str = Field(
        default="USD",
        description="ISO currency code for evaluation thresholds.",
    )
    min_impact_threshold: float | None = Field(
        default=None,
        description=(
            "Route to human review when estimated financial impact exceeds this value."
        ),
    )
    tier_routing_thresholds: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Impact floor per approver role, e.g. "
            "{'controller': 100000.0, 'cfo': 500000.0}."
        ),
    )


class ConfidenceFactorWeights(BaseModel):
    """Per-factor weights for the six-component confidence model."""

    model_config = ConfigDict(frozen=True)

    data_completeness: float = Field(default=0.25, ge=0.0, le=1.0)
    data_freshness: float = Field(default=0.20, ge=0.0, le=1.0)
    evidence_strength: float = Field(default=0.20, ge=0.0, le=1.0)
    reconciliation_quality: float = Field(default=0.15, ge=0.0, le=1.0)
    historical_pattern_support: float = Field(default=0.10, ge=0.0, le=1.0)
    rule_model_certainty: float = Field(default=0.10, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_weights_sum(self) -> ConfidenceFactorWeights:
        total = (
            self.data_completeness
            + self.data_freshness
            + self.evidence_strength
            + self.reconciliation_quality
            + self.historical_pattern_support
            + self.rule_model_certainty
        )
        if not math.isclose(total, 1.0, rel_tol=1e-5):
            raise ValueError(
                f"Confidence factor weights must sum to exactly 1.0 (found: {total})"
            )
        return self

    def as_dict(self) -> dict[str, float]:
        return self.model_dump()


class ConfidenceRollupWeights(BaseModel):
    """Roll-up weights applied to the three aggregate scores."""

    model_config = ConfigDict(frozen=True)

    data_quality: float = Field(default=0.45, ge=0.0, le=1.0)
    evidence_strength: float = Field(default=0.35, ge=0.0, le=1.0)
    calibration: float = Field(default=0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_rollup_sum(self) -> ConfidenceRollupWeights:
        total = self.data_quality + self.evidence_strength + self.calibration
        if not math.isclose(total, 1.0, rel_tol=1e-5):
            raise ValueError(
                f"Confidence rollup weights must sum to exactly 1.0 (found: {total})"
            )
        return self

    def as_dict(self) -> dict[str, float]:
        return self.model_dump()


class ConfidencePolicy(BaseModel):
    """Agent-specific confidence scoring weights visible in the audit trail."""

    model_config = ConfigDict(frozen=True)

    factor_weights: ConfidenceFactorWeights = Field(
        default_factory=ConfidenceFactorWeights
    )
    rollup_weights: ConfidenceRollupWeights = Field(
        default_factory=ConfidenceRollupWeights
    )


class AgentContext(BaseModel):
    """Immutable snapshot handed to ``Agent.run``.

    ``data`` maps each ``AgentInputSpec.key`` to the resolved rows or records
    available at ``as_of``. The runtime is responsible for hydration; agents
    treat this as read-only input.

    ``run_id`` is generated by the orchestrator before hydration so tool
    invocations during ``run`` share the same audit trail as the parent request.
    """

    model_config = ConfigDict(frozen=True)

    run_id: str
    agent_id: str
    snapshot_id: str
    as_of: datetime
    snapshot_captured_at: datetime | None = Field(
        default=None,
        description=(
            "When the hydrated snapshot was captured; used for staleness checks."
        ),
    )
    data: Mapping[str, Any] = Field(default_factory=dict)

    @field_validator("as_of")
    @classmethod
    def ensure_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError(
                "AgentContext.as_of must be timezone-aware (e.g., UTC)."
            )
        return value


class AgentRunStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    NEEDS_APPROVAL = "needs_approval"


class AgentRun(BaseModel):
    """Result of a single agent invocation."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    agent_id: str
    agent_version: str
    status: AgentRunStatus
    started_at: datetime
    finished_at: datetime | None = None
    goal: GoalPayload = Field(default_factory=dict)
    output: dict[str, Any] | None = None
    error: str | None = None


@runtime_checkable
class Agent(Protocol):
    """Contract every agent must satisfy."""

    @property
    def id(self) -> str:
        """Stable agent identifier, e.g. ``'receivables-agent'``."""
        ...

    @property
    def version(self) -> str:
        """Semver of prompts, tools, and scoring weights."""
        ...

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        """Declared data dependencies."""
        ...

    @property
    def tools(self) -> Sequence[ToolBinding]:
        """Capabilities bound from the tool registry."""
        ...

    @property
    def goal_schema(self) -> JsonSchema:
        """JSON Schema for the typed goal payload."""
        ...

    @property
    def output_schema(self) -> JsonSchema:
        """JSON Schema for emitted output."""
        ...

    @property
    def triggers(self) -> Sequence[Trigger]:
        """Cron, event, or manual invocation triggers."""
        ...

    @property
    def approval_policy(self) -> ApprovalPolicy:
        """Routing and confidence thresholds for output approval."""
        ...

    def run(self, goal: GoalPayload, context: AgentContext) -> AgentRun:
        """Execute against a snapshot; return an auditable run record."""
        ...
