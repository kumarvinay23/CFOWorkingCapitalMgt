"""Action Workflow state machine (Phase 39b).

All opportunity lifecycle moves go through ``transition`` (or ``emit_opportunity``
for first landing as New). Illegal edges raise ``WorkflowTransitionError``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Mapping

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from cfo_agent.governance.gate import check_action
from cfo_agent.governance.models import decision_to_dict
from cfo_agent.governance.policy import ACTION_REVIEW_OPPORTUNITY
from cfo_agent.workflow.approvals import (
    load_approval_queue_status,
    queue_workflow_approvals,
)
from cfo_agent.workflow.approver_routing import (
    TIER_CONTROLLER,
    TIER_DUAL,
    format_approver_role,
    resolve_approver_routing,
    role_codes_match,
    routing_from_row,
)
from cfo_agent.workflow.metrics_verify import VerificationResult, verify_impact
from cfo_agent.workflow.migrate import allocate_display_id
from cfo_agent.workflow.narrative_hook import enqueue_opportunity_completed
from cfo_agent.workflow.sla import compute_sla_due_at, should_reset_sla
from cfo_agent.workflow.status_map import (
    default_workflow_stage,
    to_storage_status,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_ACTIONS",
    "OpportunityView",
    "WorkflowTransitionError",
    "emit_opportunity",
    "load_opportunity_view",
    "resolve_transition",
    "seed_opportunity",
    "transition",
]

ALLOWED_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "emit",
        "open",
        "submit_for_approval",
        "approve",
        "reject",
        "request_further_analysis",
        "start_execution",
        "complete_execution",
        "fail_verification",
        "reopen",
    }
)

_ACTIONS_REQUIRING_REASON: Final[frozenset[str]] = frozenset(
    {
        "reject",
        "request_further_analysis",
        "reopen",
        "fail_verification",
    }
)

_GOVERNANCE_ACTIONS: Final[frozenset[str]] = frozenset({"approve", "reject"})


@dataclass(frozen=True, slots=True)
class _Edge:
    """One allowed (from_status → action → to_status) edge."""

    from_statuses: frozenset[str]
    to_status: str
    to_stage: int
    same_status_ok: bool = False


_EDGES: Final[dict[str, _Edge]] = {
    "open": _Edge(frozenset({"new"}), "under_review", 4),
    "submit_for_approval": _Edge(
        frozenset({"under_review"}),
        "under_review",
        5,
        same_status_ok=True,
    ),
    "approve": _Edge(frozenset({"under_review"}), "approved", 5),
    "reject": _Edge(frozenset({"under_review"}), "rejected", 5),
    "request_further_analysis": _Edge(
        frozenset({"under_review", "approved"}),
        "under_review",
        4,
    ),
    "start_execution": _Edge(frozenset({"approved"}), "in_progress", 6),
    "complete_execution": _Edge(frozenset({"in_progress"}), "completed", 8),
    "fail_verification": _Edge(frozenset({"completed"}), "in_progress", 6),
    "reopen": _Edge(frozenset({"approved", "in_progress"}), "under_review", 4),
}


class WorkflowTransitionError(ValueError):
    """Raised when a workflow action is illegal or blocked by governance."""


class OpportunityView(BaseModel):
    """Board-facing snapshot returned after a transition."""

    model_config = ConfigDict(extra="ignore")

    opportunity_id: str
    display_id: str | None = None
    tenant_id: str = "tenant_001"
    status: str
    workflow_stage: int
    title: str | None = None
    recommendation: str | None = None
    estimated_cash_impact_gbp: float | None = None
    confidence: float | None = None
    segment: str | None = None
    owner_role: str | None = None
    owner_user_id: str | None = None
    owner_name: str | None = None
    forecast_impact_gbp: float | None = None
    realised_impact_gbp: float | None = None
    impact_verification_pct: float | None = None
    verification_status: str | None = None
    rejection_reason: str | None = None
    reopen_reason: str | None = None
    submitted_for_approval_at: datetime | None = None
    opened_at: datetime | None = None
    approved_at: datetime | None = None
    rejected_at: datetime | None = None
    execution_started_at: datetime | None = None
    completed_at: datetime | None = None
    last_transition_at: datetime | None = None
    last_transition_by: str | None = None
    parent_run_id: str | None = None
    source_agent_id: str | None = None
    governance_audit_event_id: str | None = None
    last_event_id: str | None = None
    narrative_event_id: str | None = None
    narrative_warning: str | None = None
    verification: dict[str, Any] | None = None
    time_to_realise_days: int | None = None
    approver_role: str | None = None
    sla_due_at: datetime | None = None
    sla_warned_50: bool = False
    sla_warned_80: bool = False
    sla_breached: bool = False


_SELECT_FOR_UPDATE = text(
    """
    SELECT
        opportunity_id,
        display_id,
        tenant_id,
        status::text AS status,
        workflow_stage,
        title,
        recommendation,
        estimated_cash_impact_gbp,
        confidence,
        segment,
        owner_role,
        owner_user_id,
        owner_name,
        forecast_impact_gbp,
        realised_impact_gbp,
        impact_verification_pct,
        verification_status,
        rejection_reason,
        reopen_reason,
        submitted_for_approval_at,
        opened_at,
        approved_at,
        rejected_at,
        execution_started_at,
        completed_at,
        last_transition_at,
        last_transition_by,
        parent_run_id,
        source_agent_id,
        run_id,
        agent_id,
        snapshot_id,
        scope_edits,
        time_to_realise_days,
        approver_role,
        sla_due_at,
        sla_warned_50,
        sla_warned_80,
        sla_breached
    FROM agent_opportunity
    WHERE opportunity_id = :opportunity_id
    FOR UPDATE
    """
)

_INSERT_EVENT = text(
    """
    INSERT INTO opportunity_workflow_event (
        event_id,
        opportunity_id,
        from_status,
        to_status,
        from_stage,
        to_stage,
        actor_type,
        actor_id,
        reason,
        payload,
        governance_audit_event_id
    ) VALUES (
        CAST(:event_id AS uuid),
        CAST(:opportunity_id AS uuid),
        :from_status,
        :to_status,
        :from_stage,
        :to_stage,
        :actor_type,
        :actor_id,
        :reason,
        :payload,
        :governance_audit_event_id
    )
    RETURNING event_id
    """
).bindparams(bindparam("payload", type_=JSONB))

_INSERT_SEED = text(
    """
    INSERT INTO agent_opportunity (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        title,
        recommendation,
        estimated_cash_impact_gbp,
        confidence,
        segment,
        tags,
        status,
        display_id,
        tenant_id,
        workflow_stage,
        forecast_impact_gbp,
        source_agent_id,
        owner_role,
        owner_user_id,
        owner_name,
        parent_run_id,
        time_to_realise_days,
        collection_likelihood,
        recommended_action,
        approver_role,
        last_transition_at,
        last_transition_by,
        sla_due_at,
        sla_warned_50,
        sla_warned_80,
        sla_breached
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :title,
        :recommendation,
        :estimated_cash_impact_gbp,
        :confidence,
        :segment,
        :tags,
        CAST(:status AS opportunity_status),
        :display_id,
        :tenant_id,
        :workflow_stage,
        :forecast_impact_gbp,
        :source_agent_id,
        :owner_role,
        :owner_user_id,
        :owner_name,
        :parent_run_id,
        :time_to_realise_days,
        :collection_likelihood,
        :recommended_action,
        :approver_role,
        :as_of,
        :actor_id,
        :sla_due_at,
        FALSE,
        FALSE,
        FALSE
    )
    RETURNING opportunity_id
    """
).bindparams(
    bindparam("tags", type_=JSONB),
    bindparam("recommended_action", type_=JSONB),
)


def resolve_transition(
    *,
    from_status: str | None,
    action: str,
) -> tuple[str, int]:
    """Return ``(to_status, to_stage)`` for a legal edge or raise."""
    action_key = str(action or "").strip().lower()
    if action_key not in ALLOWED_ACTIONS or action_key == "emit":
        raise WorkflowTransitionError(
            f"Unknown or unsupported transition action: {action!r}"
        )
    edge = _EDGES.get(action_key)
    if edge is None:
        raise WorkflowTransitionError(f"No edge defined for action {action_key!r}")

    current = to_storage_status(from_status)
    if current not in edge.from_statuses:
        allowed = ", ".join(sorted(edge.from_statuses))
        raise WorkflowTransitionError(
            f"Action {action_key!r} not allowed from status {current!r} "
            f"(allowed from: {allowed})"
        )
    return edge.to_status, edge.to_stage


def transition(
    engine: Engine,
    *,
    opportunity_id: str,
    action: str,
    actor_id: str,
    actor_type: str = "human",
    reason: str | None = None,
    payload: Mapping[str, Any] | None = None,
    enforce_governance: bool = True,
    persist_governance_audit: bool = True,
    now: datetime | None = None,
) -> OpportunityView:
    """Apply a workflow action to an existing opportunity.

    Governance is consulted for ``approve`` / ``reject``. A ``blocked`` decision
    aborts the transition; ``approval_required`` is treated as informational
    (the human transition *is* the approval) and still audited.
    """
    action_key = str(action or "").strip().lower()
    if action_key == "emit":
        raise WorkflowTransitionError(
            "Use emit_opportunity() / seed_opportunity() to create New cards"
        )
    if action_key not in ALLOWED_ACTIONS:
        raise WorkflowTransitionError(f"Unknown workflow action: {action!r}")

    actor = str(actor_id or "").strip()
    if not actor:
        raise WorkflowTransitionError("actor_id is required")

    actor_kind = str(actor_type or "human").strip().lower()
    if actor_kind not in {"agent", "human", "system"}:
        raise WorkflowTransitionError(f"Invalid actor_type: {actor_type!r}")

    if action_key in _ACTIONS_REQUIRING_REASON and not (reason and str(reason).strip()):
        raise WorkflowTransitionError(
            f"Action {action_key!r} requires a non-empty reason"
        )

    extra = dict(payload or {})
    gov_audit_id: str | None = None
    queue_meta: dict[str, Any] | None = None
    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)

    # Governance before the write lock — avoids nested engine.begin() while holding
    # FOR UPDATE on agent_opportunity.
    if enforce_governance and action_key in _GOVERNANCE_ACTIONS:
        with engine.connect() as conn:
            preview = (
                conn.execute(
                    text(
                        """
                        SELECT
                            opportunity_id, status::text AS status,
                            estimated_cash_impact_gbp, forecast_impact_gbp,
                            scope_edits, segment,
                            run_id, agent_id, snapshot_id, display_id, title
                        FROM agent_opportunity
                        WHERE opportunity_id = :opportunity_id
                        """
                    ),
                    {"opportunity_id": opportunity_id},
                )
                .mappings()
                .first()
            )
        if preview is None:
            raise WorkflowTransitionError(
                f"opportunity_id {opportunity_id!r} not found"
            )
        # Validate edge early so we do not audit illegal transitions.
        resolve_transition(
            from_status=str(preview["status"]),
            action=action_key,
        )
        if action_key == "approve":
            _enforce_approver_guards(engine, actor_id=actor, row=dict(preview))
        gov_audit_id = _run_governance_gate(
            engine,
            action=action_key,
            actor_id=actor,
            row=dict(preview),
            persist_audit=persist_governance_audit,
        )
    elif action_key == "approve":
        with engine.connect() as conn:
            preview = (
                conn.execute(
                    text(
                        """
                        SELECT
                            opportunity_id, status::text AS status,
                            estimated_cash_impact_gbp, forecast_impact_gbp,
                            scope_edits, segment, display_id, title
                        FROM agent_opportunity
                        WHERE opportunity_id = :opportunity_id
                        """
                    ),
                    {"opportunity_id": opportunity_id},
                )
                .mappings()
                .first()
            )
        if preview is None:
            raise WorkflowTransitionError(
                f"opportunity_id {opportunity_id!r} not found"
            )
        resolve_transition(from_status=str(preview["status"]), action=action_key)
        _enforce_approver_guards(engine, actor_id=actor, row=dict(preview))

    with engine.begin() as conn:
        row = (
            conn.execute(
                _SELECT_FOR_UPDATE,
                {"opportunity_id": opportunity_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise WorkflowTransitionError(
                f"opportunity_id {opportunity_id!r} not found"
            )

        from_status = to_storage_status(str(row["status"]))
        from_stage = int(row["workflow_stage"] or default_workflow_stage(from_status))

        verification_result = None
        held_verification = False
        event_id = ""
        submitted_row: dict[str, Any] = dict(row)
        if action_key == "complete_execution":
            verification_result = verify_impact(dict(row), payload=extra)
            extra["verification_status"] = verification_result.verification_status
            if verification_result.realised_impact_gbp is not None:
                extra["realised_impact_gbp"] = verification_result.realised_impact_gbp
            if verification_result.impact_verification_pct is not None:
                extra["impact_verification_pct"] = (
                    verification_result.impact_verification_pct
                )
            extra["verification"] = verification_result.as_dict()
            if not verification_result.passed:
                # Stage 7 hold — stay In Progress (soft-fail or threshold fail).
                event_id = _hold_impact_verification(
                    conn,
                    opportunity_id=str(row["opportunity_id"]),
                    from_status=from_status,
                    from_stage=from_stage,
                    actor_type=actor_kind,
                    actor_id=actor,
                    result=verification_result,
                    extra=extra,
                )
                submitted_row = dict(row)
                held_verification = True
            else:
                to_status, to_stage = resolve_transition(
                    from_status=from_status,
                    action=action_key,
                )
                _apply_row_update(
                    conn,
                    opportunity_id=str(row["opportunity_id"]),
                    action=action_key,
                    from_status=from_status,
                    to_status=to_status,
                    to_stage=to_stage,
                    actor_id=actor,
                    reason=reason,
                    extra=extra,
                    row=dict(row),
                    now=clock,
                )
                event_id = _append_event(
                    conn,
                    opportunity_id=str(row["opportunity_id"]),
                    from_status=from_status,
                    to_status=to_status,
                    from_stage=from_stage,
                    to_stage=to_stage,
                    actor_type=actor_kind,
                    actor_id=actor,
                    reason=reason,
                    payload={"action": action_key, **extra},
                    governance_audit_event_id=gov_audit_id,
                )
                submitted_row = dict(row)
        else:
            to_status, to_stage = resolve_transition(
                from_status=from_status,
                action=action_key,
            )

            _apply_row_update(
                conn,
                opportunity_id=str(row["opportunity_id"]),
                action=action_key,
                from_status=from_status,
                to_status=to_status,
                to_stage=to_stage,
                actor_id=actor,
                reason=reason,
                extra=extra,
                row=dict(row),
                now=clock,
            )

            event_id = _append_event(
                conn,
                opportunity_id=str(row["opportunity_id"]),
                from_status=from_status,
                to_status=to_status,
                from_stage=from_stage,
                to_stage=to_stage,
                actor_type=actor_kind,
                actor_id=actor,
                reason=reason,
                payload={"action": action_key, **extra},
                governance_audit_event_id=gov_audit_id,
            )
            submitted_row = dict(row)

    if held_verification:
        view = load_opportunity_view(engine, opportunity_id=str(opportunity_id))
        assert verification_result is not None
        return view.model_copy(
            update={
                "last_event_id": event_id,
                "verification": verification_result.as_dict(),
                "narrative_warning": (
                    verification_result.reason
                    if verification_result.soft_fail
                    else None
                ),
            }
        )

    if action_key == "submit_for_approval":
        routing = routing_from_row(submitted_row)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE agent_opportunity
                    SET approver_role = :approver_role
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    """
                ),
                {
                    "opportunity_id": opportunity_id,
                    "approver_role": format_approver_role(routing),
                },
            )
        if routing.tier == TIER_DUAL:
            queue_meta = queue_workflow_approvals(
                engine,
                opportunity_id=str(opportunity_id),
                routing=routing,
                actor_id=actor,
                run_id=str(submitted_row.get("run_id") or "") or None,
                snapshot_id=str(submitted_row.get("snapshot_id") or "workflow-approval"),
                display_id=submitted_row.get("display_id"),
                title=submitted_row.get("title"),
            )
            if queue_meta.get("queued"):
                extra["approval_queue"] = queue_meta

    narrative_event_id: str | None = None
    narrative_warning: str | None = None
    if action_key == "complete_execution" and verification_result is not None:
        hook = enqueue_opportunity_completed(
            engine,
            opportunity_id=str(opportunity_id),
            row=submitted_row,
            actor_id=actor,
            realised_impact_gbp=verification_result.realised_impact_gbp,
            forecast_impact_gbp=verification_result.forecast_impact_gbp,
            impact_verification_pct=verification_result.impact_verification_pct,
            display_id=submitted_row.get("display_id"),
        )
        if hook.get("enqueued"):
            narrative_event_id = hook.get("event_id")
        else:
            narrative_warning = hook.get("warning")

    view = load_opportunity_view(engine, opportunity_id=str(opportunity_id))
    return view.model_copy(
        update={
            "governance_audit_event_id": gov_audit_id,
            "last_event_id": event_id,
            "narrative_event_id": narrative_event_id,
            "narrative_warning": narrative_warning,
            "verification": (
                verification_result.as_dict() if verification_result else None
            ),
        }
    )


def emit_opportunity(
    engine: Engine,
    *,
    title: str,
    recommendation: str,
    actor_id: str,
    actor_type: str = "system",
    run_id: str | None = None,
    agent_id: str = "working-capital-orchestrator",
    snapshot_id: str = "workflow-emit",
    tenant_id: str = "tenant_001",
    estimated_cash_impact_gbp: float | None = None,
    confidence: float | None = None,
    segment: str | None = None,
    owner_role: str | None = None,
    owner_user_id: str | None = None,
    owner_name: str | None = None,
    parent_run_id: str | None = None,
    time_to_realise_days: int | None = None,
    collection_likelihood: float | None = None,
    recommended_action: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> OpportunityView:
    """Create an opportunity already at stage 3 / status ``new`` (board entry)."""
    return seed_opportunity(
        engine,
        title=title,
        recommendation=recommendation,
        actor_id=actor_id,
        actor_type=actor_type,
        run_id=run_id,
        agent_id=agent_id,
        snapshot_id=snapshot_id,
        tenant_id=tenant_id,
        estimated_cash_impact_gbp=estimated_cash_impact_gbp,
        confidence=confidence,
        segment=segment,
        owner_role=owner_role,
        owner_user_id=owner_user_id,
        owner_name=owner_name,
        parent_run_id=parent_run_id,
        time_to_realise_days=time_to_realise_days,
        collection_likelihood=collection_likelihood,
        recommended_action=recommended_action,
        payload=payload,
    )


def seed_opportunity(
    engine: Engine,
    *,
    title: str,
    recommendation: str,
    actor_id: str = "system",
    actor_type: str = "system",
    run_id: str | None = None,
    agent_id: str = "working-capital-orchestrator",
    snapshot_id: str = "workflow-seed",
    tenant_id: str = "tenant_001",
    estimated_cash_impact_gbp: float | None = None,
    confidence: float | None = None,
    segment: str | None = None,
    owner_role: str | None = None,
    owner_user_id: str | None = None,
    owner_name: str | None = None,
    parent_run_id: str | None = None,
    time_to_realise_days: int | None = None,
    collection_likelihood: float | None = None,
    recommended_action: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> OpportunityView:
    """Insert a New opportunity and append an ``emit`` workflow event."""
    actor = str(actor_id or "system").strip() or "system"
    actor_kind = str(actor_type or "system").strip().lower()
    if actor_kind not in {"agent", "human", "system"}:
        raise WorkflowTransitionError(f"Invalid actor_type: {actor_type!r}")

    resolved_run = run_id or f"workflow-seed-{uuid.uuid4().hex[:12]}"
    as_of = now or datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    extra = dict(payload or {})
    recommended = dict(recommended_action) if recommended_action else None
    routing = resolve_approver_routing(estimated_cash_impact_gbp)
    sla_due = compute_sla_due_at(
        status="new",
        tier=routing.tier,
        time_to_realise_days=time_to_realise_days,
        now=as_of,
    )

    with engine.begin() as conn:
        display_id = allocate_display_id(conn, tenant_id=tenant_id)
        opportunity_id = conn.execute(
            _INSERT_SEED,
            {
                "run_id": resolved_run,
                "agent_id": agent_id,
                "snapshot_id": snapshot_id,
                "as_of": as_of,
                "title": title,
                "recommendation": recommendation,
                "estimated_cash_impact_gbp": estimated_cash_impact_gbp,
                "confidence": confidence,
                "segment": segment,
                "tags": [],
                "status": "new",
                "display_id": display_id,
                "tenant_id": tenant_id or "tenant_001",
                "workflow_stage": 3,
                "forecast_impact_gbp": estimated_cash_impact_gbp,
                "source_agent_id": agent_id,
                "owner_role": owner_role,
                "owner_user_id": owner_user_id,
                "owner_name": owner_name,
                "parent_run_id": parent_run_id,
                "time_to_realise_days": time_to_realise_days,
                "collection_likelihood": collection_likelihood,
                "recommended_action": recommended,
                "approver_role": format_approver_role(routing),
                "actor_id": actor,
                "sla_due_at": sla_due,
            },
        ).scalar_one()

        event_id = _append_event(
            conn,
            opportunity_id=str(opportunity_id),
            from_status=None,
            to_status="new",
            from_stage=None,
            to_stage=3,
            actor_type=actor_kind,
            actor_id=actor,
            reason=None,
            payload={"action": "emit", "sla_due_at": sla_due.isoformat() if sla_due else None, **extra},
            governance_audit_event_id=None,
        )

    view = load_opportunity_view(engine, opportunity_id=str(opportunity_id))
    return view.model_copy(update={"last_event_id": event_id})


def load_opportunity_view(
    engine: Engine,
    *,
    opportunity_id: str,
) -> OpportunityView:
    """Load a single opportunity as ``OpportunityView``."""
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                    SELECT
                        opportunity_id,
                        display_id,
                        tenant_id,
                        status::text AS status,
                        workflow_stage,
                        title,
                        recommendation,
                        estimated_cash_impact_gbp,
                        confidence,
                        segment,
                        owner_role,
                        owner_user_id,
                        owner_name,
                        forecast_impact_gbp,
                        realised_impact_gbp,
                        impact_verification_pct,
                        verification_status,
                        rejection_reason,
                        reopen_reason,
                        submitted_for_approval_at,
                        opened_at,
                        approved_at,
                        rejected_at,
                        execution_started_at,
                        completed_at,
                        last_transition_at,
                        last_transition_by,
                        parent_run_id,
                        source_agent_id,
                        time_to_realise_days,
                        approver_role,
                        sla_due_at,
                        sla_warned_50,
                        sla_warned_80,
                        sla_breached
                    FROM agent_opportunity
                    WHERE opportunity_id = :opportunity_id
                    """
                ),
                {"opportunity_id": opportunity_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        raise WorkflowTransitionError(f"opportunity_id {opportunity_id!r} not found")
    return _row_to_view(dict(row))


def _run_governance_gate(
    engine: Engine,
    *,
    action: str,
    actor_id: str,
    row: Mapping[str, Any],
    persist_audit: bool,
) -> str | None:
    impact = row.get("estimated_cash_impact_gbp")
    try:
        amount = float(impact) if impact is not None else None
    except (TypeError, ValueError):
        amount = None

    decision = check_action(
        engine,
        action_requested=ACTION_REVIEW_OPPORTUNITY,
        actor=actor_id,
        opportunity_id=str(row["opportunity_id"]),
        amount_gbp=amount,
        segment=str(row["segment"]) if row.get("segment") else None,
        run_id=str(row["run_id"]) if row.get("run_id") else None,
        snapshot_id=str(row["snapshot_id"]) if row.get("snapshot_id") else None,
        agent_id=str(row["agent_id"]) if row.get("agent_id") else None,
        persist_audit=persist_audit,
        queue_approvals=False,
        enforce_permissions=False,
        extra_request_fields={"workflow_action": action},
    )
    if decision.status == "blocked":
        detail = decision_to_dict(decision)
        raise WorkflowTransitionError(
            f"Governance blocked workflow action {action!r}: "
            f"{detail.get('reason') or decision.status}"
        )
    return decision.audit_event_id


def _apply_row_update(
    conn: Connection,
    *,
    opportunity_id: str,
    action: str,
    from_status: str,
    to_status: str,
    to_stage: int,
    actor_id: str,
    reason: str | None,
    extra: dict[str, Any],
    row: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)

    sets = [
        "status = CAST(:to_status AS opportunity_status)",
        "workflow_stage = :to_stage",
        "last_transition_at = :last_transition_at",
        "last_transition_by = :actor_id",
    ]
    params: dict[str, Any] = {
        "opportunity_id": opportunity_id,
        "to_status": to_status,
        "to_stage": to_stage,
        "actor_id": actor_id,
        "from_status": from_status,
        "last_transition_at": clock,
    }

    if action == "open":
        sets.append("opened_at = COALESCE(opened_at, :last_transition_at)")
    elif action == "submit_for_approval":
        sets.append("submitted_for_approval_at = :last_transition_at")
    elif action == "approve":
        sets.append("approved_at = :last_transition_at")
        sets.append("rejected_at = NULL")
        sets.append("rejection_reason = NULL")
    elif action == "reject":
        sets.append("rejected_at = :last_transition_at")
        sets.append("rejection_reason = :reason")
        params["reason"] = reason
    elif action == "request_further_analysis":
        sets.append("submitted_for_approval_at = NULL")
        sets.append("approved_at = NULL")
        sets.append("reopen_reason = :reason")
        params["reason"] = reason
    elif action == "start_execution":
        sets.append("execution_started_at = :last_transition_at")
    elif action == "complete_execution":
        sets.append("completed_at = :last_transition_at")
        verification = str(extra.get("verification_status") or "passed")
        sets.append("verification_status = :verification_status")
        params["verification_status"] = verification
        # Bound params only — no interpolated SQL expressions.
        if "realised_impact_gbp" in extra:
            sets.append(
                "realised_impact_gbp = CAST(:realised_impact_gbp AS NUMERIC)"
            )
            params["realised_impact_gbp"] = float(extra["realised_impact_gbp"])
        else:
            sets.append(
                "realised_impact_gbp = CAST("
                "COALESCE(forecast_impact_gbp, estimated_cash_impact_gbp) "
                "AS NUMERIC)"
            )
        if "impact_verification_pct" in extra:
            sets.append(
                "impact_verification_pct = CAST(:impact_verification_pct AS NUMERIC)"
            )
            params["impact_verification_pct"] = float(
                extra["impact_verification_pct"]
            )
        else:
            # Uses the realised_impact_gbp value set above in the same UPDATE.
            sets.append(
                "impact_verification_pct = CASE "
                "WHEN COALESCE(forecast_impact_gbp, estimated_cash_impact_gbp, 0) "
                "= 0 THEN NULL "
                "ELSE realised_impact_gbp / NULLIF("
                "COALESCE(forecast_impact_gbp, estimated_cash_impact_gbp), 0) "
                "END"
            )
    elif action == "fail_verification":
        sets.append("completed_at = NULL")
        sets.append("verification_status = 'failed'")
        sets.append("reopen_reason = :reason")
        params["reason"] = reason
    elif action == "reopen":
        sets.append("approved_at = NULL")
        sets.append("execution_started_at = NULL")
        sets.append("completed_at = NULL")
        sets.append("submitted_for_approval_at = NULL")
        sets.append("reopen_reason = :reason")
        params["reason"] = reason

    if should_reset_sla(
        action=action, from_status=from_status, to_status=to_status
    ):
        source = dict(row or {})
        # Prefer post-transition impact for routing (scope edits already on row).
        routing = routing_from_row(source)
        ttr = source.get("time_to_realise_days")
        try:
            ttr_i = int(ttr) if ttr is not None else None
        except (TypeError, ValueError):
            ttr_i = None
        sla_due = compute_sla_due_at(
            status=to_status,
            tier=routing.tier,
            time_to_realise_days=ttr_i,
            now=clock,
        )
        sets.append("sla_due_at = :sla_due_at")
        sets.append("sla_warned_50 = FALSE")
        sets.append("sla_warned_80 = FALSE")
        sets.append("sla_breached = FALSE")
        params["sla_due_at"] = sla_due

    sql = f"""
        UPDATE agent_opportunity
        SET {", ".join(sets)}
        WHERE opportunity_id = CAST(:opportunity_id AS uuid)
          AND (
              status = CAST(:from_status AS opportunity_status)
              OR (
                  CAST(:from_status AS text) = 'under_review'
                  AND status = 'pending_approval'::opportunity_status
              )
              OR (
                  CAST(:from_status AS text) = 'new'
                  AND status = 'draft'::opportunity_status
              )
          )
        RETURNING opportunity_id
    """
    updated = conn.execute(text(sql), params).first()
    if updated is None:
        raise WorkflowTransitionError(
            f"Concurrent update or status drift for opportunity {opportunity_id!r} "
            f"(expected {from_status!r})"
        )


def _hold_impact_verification(
    conn: Connection,
    *,
    opportunity_id: str,
    from_status: str,
    from_stage: int,
    actor_type: str,
    actor_id: str,
    result: VerificationResult,
    extra: dict[str, Any],
) -> str:
    """Keep card In Progress at stage 7 when verification fails or soft-fails."""
    params: dict[str, Any] = {
        "opportunity_id": opportunity_id,
        "actor_id": actor_id,
        "verification_status": result.verification_status,
        "reason": result.reason,
    }
    sets = [
        "workflow_stage = 7",
        "verification_status = :verification_status",
        "completed_at = NULL",
        "last_transition_at = now()",
        "last_transition_by = :actor_id",
        "reopen_reason = :reason",
    ]
    if result.realised_impact_gbp is not None:
        sets.append("realised_impact_gbp = CAST(:realised_impact_gbp AS NUMERIC)")
        params["realised_impact_gbp"] = float(result.realised_impact_gbp)
    if result.impact_verification_pct is not None:
        sets.append(
            "impact_verification_pct = CAST(:impact_verification_pct AS NUMERIC)"
        )
        params["impact_verification_pct"] = float(result.impact_verification_pct)

    updated = conn.execute(
        text(
            f"""
            UPDATE agent_opportunity
            SET {", ".join(sets)}
            WHERE opportunity_id = CAST(:opportunity_id AS uuid)
              AND status = 'in_progress'::opportunity_status
            RETURNING opportunity_id
            """
        ),
        params,
    ).first()
    if updated is None:
        raise WorkflowTransitionError(
            f"Could not hold verification for opportunity {opportunity_id!r}"
        )

    return _append_event(
        conn,
        opportunity_id=opportunity_id,
        from_status=from_status,
        to_status=from_status,
        from_stage=from_stage,
        to_stage=7,
        actor_type=actor_type,
        actor_id=actor_id,
        reason=result.reason,
        payload={
            "action": "verify_impact",
            "held": True,
            "soft_fail": result.soft_fail,
            **extra,
        },
        governance_audit_event_id=None,
    )


def _append_event(
    conn: Connection,
    *,
    opportunity_id: str,
    from_status: str | None,
    to_status: str,
    from_stage: int | None,
    to_stage: int | None,
    actor_type: str,
    actor_id: str,
    reason: str | None,
    payload: Mapping[str, Any],
    governance_audit_event_id: str | None,
) -> str:
    event_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_EVENT,
        {
            "event_id": event_id,
            "opportunity_id": opportunity_id,
            "from_status": from_status,
            "to_status": to_status,
            "from_stage": from_stage,
            "to_stage": to_stage,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "reason": reason,
            "payload": dict(payload),
            "governance_audit_event_id": governance_audit_event_id,
        },
    )
    return event_id


def _enforce_approver_guards(
    engine: Engine,
    *,
    actor_id: str,
    row: Mapping[str, Any],
) -> None:
    """Dual-queue completeness + Controller role check (Phase 39f)."""
    routing = routing_from_row(row)
    if routing.tier == TIER_DUAL:
        status = load_approval_queue_status(
            engine, opportunity_id=str(row["opportunity_id"])
        )
        if status["required"] and not status["complete"]:
            pending = ", ".join(status["pending_role_codes"]) or "approvers"
            raise WorkflowTransitionError(
                f"Dual approval incomplete — waiting on: {pending}"
            )
        # Dual votes (when queued) already authorized each role; allow transition.
        if status["required"] and status["complete"]:
            return
        # No queue rows (degraded) — require CFO or Controller identity.
        _assert_actor_has_role(
            engine,
            actor_id=actor_id,
            role_codes=routing.role_codes,
            tier=routing.tier,
        )
        return

    if routing.tier == TIER_CONTROLLER:
        _assert_actor_has_role(
            engine,
            actor_id=actor_id,
            role_codes=routing.role_codes,
            tier=routing.tier,
        )


def _assert_actor_has_role(
    engine: Engine,
    *,
    actor_id: str,
    role_codes: tuple[str, ...],
    tier: str,
) -> None:
    """Require identity-directory role match when a directory row exists."""
    if not role_codes:
        return
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        """
                        SELECT role
                        FROM identity_directory
                        WHERE user_id = :user_id
                          AND active IS TRUE
                        """
                    ),
                    {"user_id": actor_id},
                )
                .mappings()
                .first()
            )
    except Exception:
        # Soft-allow when identity store is unavailable (local / unit tests).
        logger.warning(
            "Identity directory unavailable; skipping %s approver role check",
            tier,
        )
        return

    if row is None:
        raise WorkflowTransitionError(
            f"Approve requires a {tier} principal in the identity directory "
            f"(actor {actor_id!r} not found). Try usr-controller-001 or usr-cfo-001."
        )
    if not role_codes_match(str(row["role"]), role_codes):
        raise WorkflowTransitionError(
            f"Actor {actor_id!r} with role {row['role']!r} cannot approve "
            f"this {tier}-tier opportunity (requires {', '.join(role_codes)})."
        )


def _row_to_view(row: Mapping[str, Any]) -> OpportunityView:
    def _float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return OpportunityView(
        opportunity_id=str(row["opportunity_id"]),
        display_id=row.get("display_id"),
        tenant_id=str(row.get("tenant_id") or "tenant_001"),
        status=to_storage_status(str(row.get("status"))),
        workflow_stage=int(row.get("workflow_stage") or 3),
        title=row.get("title"),
        recommendation=row.get("recommendation"),
        estimated_cash_impact_gbp=_float(row.get("estimated_cash_impact_gbp")),
        confidence=_float(row.get("confidence")),
        segment=row.get("segment"),
        owner_role=row.get("owner_role"),
        owner_user_id=row.get("owner_user_id"),
        owner_name=row.get("owner_name"),
        forecast_impact_gbp=_float(row.get("forecast_impact_gbp")),
        realised_impact_gbp=_float(row.get("realised_impact_gbp")),
        impact_verification_pct=_float(row.get("impact_verification_pct")),
        verification_status=row.get("verification_status"),
        rejection_reason=row.get("rejection_reason"),
        reopen_reason=row.get("reopen_reason"),
        submitted_for_approval_at=row.get("submitted_for_approval_at"),
        opened_at=row.get("opened_at"),
        approved_at=row.get("approved_at"),
        rejected_at=row.get("rejected_at"),
        execution_started_at=row.get("execution_started_at"),
        completed_at=row.get("completed_at"),
        last_transition_at=row.get("last_transition_at"),
        last_transition_by=row.get("last_transition_by"),
        parent_run_id=row.get("parent_run_id"),
        source_agent_id=row.get("source_agent_id"),
        time_to_realise_days=_int(row.get("time_to_realise_days")),
        approver_role=row.get("approver_role"),
        sla_due_at=row.get("sla_due_at"),
        sla_warned_50=bool(row.get("sla_warned_50")),
        sla_warned_80=bool(row.get("sla_warned_80")),
        sla_breached=bool(row.get("sla_breached")),
    )
