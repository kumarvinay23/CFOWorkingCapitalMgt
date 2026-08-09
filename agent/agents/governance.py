"""Governance & Audit Agent — policy checks and auditable decisions.

Phase 38a: typed goal/output, product action matrix, single-action evaluator
with in-memory AUD-* ids, and batch opportunity review that preserves legacy
orchestrator counters (``passed``, ``actions_requiring_approval``, …).
Phase 38b: identity-directory actor resolution, permission and human segment
scope checks on single-action requests.
Phase 38c: persist policy decisions to the immutable governance audit store
when a runtime engine is bound.
Phase 38d: queue human approval tasks for ``approval_required`` decisions.
Phase 38e: expanded redaction, sensitive-access audit events, viewer-aware load.
Phase 38f: runtime gate for receivables/payables/export/ERP specialists.
Phase 38g: compliance report builder + API/CLI.
Phase 38h: dashboard/run-console audit panel, decision badges, orchestrator E2E.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

import config
from cfo_agent.agent.contract import (
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    ManualTrigger,
    ToolBinding,
    Trigger,
)
from cfo_agent.agent.registry import GOVERNANCE_AUDIT_AGENT_ID
from cfo_agent.governance.audit_store import (
    AuditPersistContext,
    persist_policy_decision,
)
from cfo_agent.governance.models import (
    AGENT_NAME,
    ActionRequest,
    GovernanceBatchOutput,
    PolicyDecision,
)
from cfo_agent.governance.permissions import ResolvedActor, resolve_actor
from cfo_agent.governance.policy import (
    ACTION_REVIEW_OPPORTUNITY,
    derive_action_from_opportunity,
    evaluate_policy,
    evaluate_segment_block,
)
from cfo_agent.governance.queue import queue_approval_tasks
from cfo_agent.workflow.status_map import is_awaiting_approval

GOVERNANCE_AUDIT_AGENT_VERSION = "2.3.0"
_DETECTION_PHASE = "38h_governance"


class GovernanceGoal(BaseModel):
    """Supports single-action gate and orchestrator batch opportunity review."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    # Single-action fields (product worked example).
    action_requested: str | None = None
    actor: str | None = None
    customer: str | None = None
    channel: str | None = None
    supplier: str | None = None
    opportunity_id: str | None = None
    amount_gbp: float | None = None
    segment: str | None = None

    # Batch / orchestrator fields.
    opportunities: list[dict[str, Any]] = Field(default_factory=list)
    materiality_threshold: float = Field(default=25_000.0, ge=0.0)
    approval_policy: str = "human_approval_required"
    analysis_scope: dict[str, Any] | None = None
    erp_writeback_enabled: bool | None = None
    high_risk_gbp: float | None = Field(default=None, ge=0.0)
    # Empty opportunities[] is valid — orchestrator may call with an empty pool.
    # When false, single-action mode skips identity permission checks (tests / dry-run).
    enforce_permissions: bool | None = None
    persist_audit: bool | None = None
    # When true, enqueue human approval tasks for approval_required decisions.
    # Defaults: on for single-action, off for batch (orchestrator classification).
    queue_approvals: bool | None = None


class GovernanceAuditAgent:
    """Enforces policy guardrails before narrative, publish, and side effects."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        """Attach runtime so permission / audit / queue persistence can use the DB."""
        self._runtime = runtime

    @property
    def id(self) -> str:
        return GOVERNANCE_AUDIT_AGENT_ID

    @property
    def version(self) -> str:
        return GOVERNANCE_AUDIT_AGENT_VERSION

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return ()

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return ()

    @property
    def goal_schema(self) -> dict[str, Any]:
        """Return the dictionary representation of the JSON schema."""
        return GovernanceGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        """Return the dictionary representation of the JSON schema."""
        return GovernanceBatchOutput.model_json_schema()

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [ManualTrigger()]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy()

    def _engine(self) -> Any | None:
        runtime = self._runtime
        if runtime is None:
            return None
        return getattr(runtime, "engine", None)

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = GovernanceGoal.model_validate(goal)
        erp_enabled = (
            config.ERP_WRITEBACK_ENABLED
            if spec.erp_writeback_enabled is None
            else bool(spec.erp_writeback_enabled)
        )
        high_risk = (
            float(config.GOVERNANCE_HIGH_RISK_GBP)
            if spec.high_risk_gbp is None
            else float(spec.high_risk_gbp)
        )
        persist_ctx = AuditPersistContext(
            run_id=context.run_id,
            snapshot_id=context.snapshot_id,
        )
        should_persist = (
            True if spec.persist_audit is None else bool(spec.persist_audit)
        )

        if spec.action_requested:
            enforce = (
                True
                if spec.enforce_permissions is None
                else bool(spec.enforce_permissions)
            )
            should_queue = (
                True if spec.queue_approvals is None else bool(spec.queue_approvals)
            )
            output = self._run_single_action(
                spec,
                context=context,
                erp_writeback_enabled=erp_enabled,
                enforce_permissions=enforce,
                persist_context=persist_ctx,
                persist_audit=should_persist,
                queue_approvals=should_queue,
            )
        else:
            should_queue = (
                False if spec.queue_approvals is None else bool(spec.queue_approvals)
            )
            output = self._run_batch(
                spec,
                context=context,
                erp_writeback_enabled=erp_enabled,
                high_risk_gbp=high_risk,
                default_actor=context.agent_id,
                persist_context=persist_ctx,
                persist_audit=should_persist,
                queue_approvals=should_queue,
            )

        finished_at = datetime.now(UTC)
        payload = output.model_dump(mode="json")
        payload["detection_phase"] = _DETECTION_PHASE
        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=AgentRunStatus.COMPLETED,
            started_at=started_at,
            finished_at=finished_at,
            goal=goal,
            output=payload,
        )

    def _maybe_persist(
        self,
        *,
        decision: PolicyDecision,
        request: ActionRequest,
        actor_context: ResolvedActor | None,
        persist_context: AuditPersistContext,
        persist_audit: bool,
    ) -> PolicyDecision:
        engine = self._engine()
        if not persist_audit or engine is None:
            return decision
        return persist_policy_decision(
            engine,
            decision=decision,
            request=request,
            actor_context=actor_context,
            persist_context=persist_context,
            hash_chain=bool(config.GOVERNANCE_AUDIT_HASH_CHAIN),
        )

    def _maybe_queue(
        self,
        *,
        decision: PolicyDecision,
        request: ActionRequest,
        context: AgentContext,
        queue_approvals: bool,
    ) -> PolicyDecision:
        engine = self._engine()
        if not queue_approvals or engine is None:
            return decision
        return queue_approval_tasks(
            engine,
            decision=decision,
            request=request,
            run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            as_of=context.as_of,
            agent_id=self.id,
            due_days=int(config.GOVERNANCE_APPROVAL_DUE_DAYS),
        )

    def _run_single_action(
        self,
        spec: GovernanceGoal,
        *,
        context: AgentContext,
        erp_writeback_enabled: bool,
        enforce_permissions: bool,
        persist_context: AuditPersistContext,
        persist_audit: bool,
        queue_approvals: bool,
    ) -> GovernanceBatchOutput:
        actor = (spec.actor or "unknown-actor").strip() or "unknown-actor"
        request = ActionRequest(
            action_requested=str(spec.action_requested),
            actor=actor,
            customer=spec.customer,
            channel=spec.channel,
            supplier=spec.supplier,
            opportunity_id=spec.opportunity_id,
            amount_gbp=spec.amount_gbp,
            segment=spec.segment,
        )
        actor_context = resolve_actor(actor, engine=self._engine())
        decision = evaluate_policy(
            request,
            erp_writeback_enabled=erp_writeback_enabled,
            approval_policy=spec.approval_policy,
            actor_context=actor_context if enforce_permissions else None,
            enforce_permissions=enforce_permissions,
        )
        decision = self._maybe_persist(
            decision=decision,
            request=request,
            actor_context=actor_context,
            persist_context=persist_context,
            persist_audit=persist_audit,
        )
        decision = self._maybe_queue(
            decision=decision,
            request=request,
            context=context,
            queue_approvals=queue_approvals,
        )
        return _output_from_decisions(
            [decision],
            violations=[],
            high_risk_items=0,
            primary=decision,
        )

    def _run_batch(
        self,
        spec: GovernanceGoal,
        *,
        context: AgentContext,
        erp_writeback_enabled: bool,
        high_risk_gbp: float,
        default_actor: str,
        persist_context: AuditPersistContext,
        persist_audit: bool,
        queue_approvals: bool,
    ) -> GovernanceBatchOutput:
        entities: set[str] = set()
        if spec.analysis_scope and isinstance(spec.analysis_scope.get("entities"), list):
            entities = {
                str(item).strip()
                for item in spec.analysis_scope["entities"]
                if item is not None and str(item).strip()
            }

        violations: list[str] = []
        decisions: list[PolicyDecision] = []
        high_risk_items = 0
        actor = default_actor or GOVERNANCE_AUDIT_AGENT_ID

        for opportunity in spec.opportunities:
            impact = float(opportunity.get("estimated_cash_impact_gbp") or 0.0)
            if impact >= high_risk_gbp:
                high_risk_items += 1

            opportunity_id = _opportunity_id(opportunity)
            # Normalize so blank / whitespace segments cannot bypass the entity gate.
            segment = _optional_str(opportunity.get("segment"))
            if entities and (segment is None or segment not in entities):
                display_segment = segment if segment is not None else "MISSING"
                reason = (
                    f"opportunity segment {display_segment!r} outside "
                    "authorised entities"
                )
                violations.append(reason)
                blocked = evaluate_segment_block(
                    actor=actor,
                    opportunity_id=opportunity_id,
                    segment=display_segment,
                )
                request = ActionRequest(
                    action_requested=ACTION_REVIEW_OPPORTUNITY,
                    actor=actor,
                    opportunity_id=opportunity_id,
                    segment=display_segment,
                )
                blocked = self._maybe_persist(
                    decision=blocked,
                    request=request,
                    actor_context=None,
                    persist_context=persist_context,
                    persist_audit=persist_audit,
                )
                decisions.append(blocked)
                continue

            action_code = derive_action_from_opportunity(opportunity)
            # Pending reviews without a matrix side-effect still need approval.
            status = str(
                opportunity.get("status")
                or opportunity.get("opportunity_status")
                or ""
            ).strip()
            try:
                awaiting = is_awaiting_approval(status)
            except ValueError:
                awaiting = status == "pending_approval"
            if awaiting and action_code == ACTION_REVIEW_OPPORTUNITY:
                request_action = ACTION_REVIEW_OPPORTUNITY
            else:
                request_action = action_code

            request = ActionRequest(
                action_requested=request_action,
                actor=str(opportunity.get("actor") or actor),
                opportunity_id=opportunity_id,
                amount_gbp=impact,
                segment=segment,
                customer=_optional_str(opportunity.get("customer")),
                supplier=_optional_str(opportunity.get("supplier")),
                channel=_optional_str(opportunity.get("channel")),
            )
            decision = evaluate_policy(
                request,
                erp_writeback_enabled=erp_writeback_enabled,
                approval_policy=spec.approval_policy,
                enforce_permissions=False,
            )
            decision = self._maybe_persist(
                decision=decision,
                request=request,
                actor_context=None,
                persist_context=persist_context,
                persist_audit=persist_audit,
            )
            decision = self._maybe_queue(
                decision=decision,
                request=request,
                context=context,
                queue_approvals=queue_approvals,
            )
            decisions.append(decision)

        return _output_from_decisions(
            decisions,
            violations=violations,
            high_risk_items=high_risk_items,
        )


def _output_from_decisions(
    decisions: list[PolicyDecision],
    *,
    violations: list[str],
    high_risk_items: int,
    primary: PolicyDecision | None = None,
) -> GovernanceBatchOutput:
    blocked = any(item.status == "blocked" for item in decisions)
    approval_count = sum(
        1 for item in decisions if item.status == "approval_required"
    )
    # Preserve legacy stub semantics: segment violations fail the batch even
    # when they are also represented as blocked decisions.
    passed = (not violations) and (not blocked)
    audit_logged = bool(decisions) and all(
        bool(item.audit_event_id) for item in decisions
    )
    if not decisions:
        audit_logged = True

    kwargs: dict[str, Any] = {
        "agent_name": AGENT_NAME,
        "passed": passed,
        "violations": list(violations),
        "actions_requiring_approval": approval_count,
        "high_risk_items": high_risk_items,
        "audit_logged": audit_logged,
        "decisions": decisions,
    }
    if primary is not None:
        kwargs.update(
            {
                "policy_check_id": primary.policy_check_id,
                "action_requested": primary.action_requested,
                "status": primary.status,
                "required_approver_role": primary.required_approver_role,
                "required_approver_roles": list(primary.required_approver_roles),
                "reason": primary.reason,
                "audit_event_id": primary.audit_event_id,
                "actor": primary.actor,
                "queue_id": primary.queue_id,
                "redactions_applied": list(primary.redactions_applied),
            }
        )
    return GovernanceBatchOutput.model_validate(kwargs)


def _opportunity_id(opportunity: dict[str, Any]) -> str | None:
    for key in ("opportunity_id", "id"):
        value = opportunity.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
