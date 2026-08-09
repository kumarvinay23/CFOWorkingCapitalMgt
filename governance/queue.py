"""Governance approval-queue linkage (Phase 38d).

Creates ``agent_action_queue`` rows for ``approval_required`` decisions and
emits a follow-up ``allowed`` audit event once all required roles approve.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.governance.audit_store import (
    AuditPersistContext,
    persist_policy_decision,
)
from cfo_agent.governance.models import (
    ROLE_LABEL_TO_CODE,
    ActionRequest,
    PolicyDecision,
)
from cfo_agent.governance.redaction import redact_for_audit
from cfo_agent.agent.registry import GOVERNANCE_AUDIT_AGENT_ID

logger = logging.getLogger(__name__)

__all__ = [
    "GOVERNANCE_ACTION_TYPE",
    "DEFAULT_APPROVAL_DUE_DAYS",
    "emit_governance_allowed_on_approval",
    "queue_approval_tasks",
    "role_codes_for_decision",
]

GOVERNANCE_ACTION_TYPE = "governance_policy_approval"
DEFAULT_APPROVAL_DUE_DAYS = 5

_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError)

_INSERT_QUEUE = text(
    """
    INSERT INTO agent_action_queue (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        action_type,
        payload,
        owner,
        due_by,
        opportunity_id,
        status
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :action_type,
        CAST(:payload AS JSONB),
        :owner,
        :due_by,
        :opportunity_id,
        :status
    )
    RETURNING queue_id, status, created_at
    """
)

_SELECT_GROUP = text(
    """
    SELECT queue_id, owner, status, payload
    FROM agent_action_queue
    WHERE action_type = :action_type
      AND payload->>'approval_group_id' = :approval_group_id
    ORDER BY created_at ASC, queue_id ASC
    """
)


def role_codes_for_decision(decision: PolicyDecision) -> list[str]:
    """Resolve identity role codes for queue owners from a policy decision."""
    codes = [str(code) for code in decision.required_approver_role_codes if code]
    if codes:
        return codes
    labels = list(decision.required_approver_roles)
    if decision.required_approver_role and decision.required_approver_role not in labels:
        labels.insert(0, decision.required_approver_role)
    return [
        ROLE_LABEL_TO_CODE[label]
        for label in labels
        if label in ROLE_LABEL_TO_CODE
    ]


def _parse_opportunity_uuid(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return str(uuid.UUID(str(raw)))
    except (TypeError, ValueError, AttributeError):
        return None


def queue_approval_tasks(
    engine: Engine,
    *,
    decision: PolicyDecision,
    request: ActionRequest | Mapping[str, Any],
    run_id: str,
    snapshot_id: str,
    as_of: datetime,
    agent_id: str = GOVERNANCE_AUDIT_AGENT_ID,
    due_days: int = DEFAULT_APPROVAL_DUE_DAYS,
) -> PolicyDecision:
    """Insert one queue task per required approver role; return updated decision.

    Dual-approval actions produce multiple rows sharing ``approval_group_id``.
    Soft-fails (returns the original decision) when the queue table is unavailable.
    """
    if decision.status != "approval_required":
        return decision

    role_codes = role_codes_for_decision(decision)
    if not role_codes:
        return decision

    req = (
        request
        if isinstance(request, ActionRequest)
        else ActionRequest.model_validate(dict(request))
    )
    as_of_utc = as_of if as_of.tzinfo else as_of.replace(tzinfo=UTC)
    due_by = as_of_utc.astimezone(UTC) + timedelta(days=max(1, int(due_days)))
    approval_group_id = str(uuid.uuid4())
    opportunity_uuid = _parse_opportunity_uuid(
        decision.opportunity_id or req.opportunity_id
    )
    queue_ids: list[str] = []

    try:
        with engine.begin() as conn:
            for role_code in role_codes:
                raw_payload = {
                    "governance": True,
                    "action_requested": decision.action_requested,
                    "policy_check_id": decision.policy_check_id,
                    "audit_event_id": decision.audit_event_id,
                    "approval_group_id": approval_group_id,
                    "required_approver_roles": list(decision.required_approver_roles),
                    "required_approver_role_codes": role_codes,
                    "approver_role_code": role_code,
                    "actor": decision.actor,
                    "reason": decision.reason,
                    "customer": req.customer,
                    "supplier": req.supplier,
                    "channel": req.channel,
                    "segment": req.segment,
                    "opportunity_id": decision.opportunity_id or req.opportunity_id,
                }
                extra = getattr(req, "model_extra", None) or {}
                if isinstance(extra, dict):
                    raw_payload.update(extra)
                payload = redact_for_audit(raw_payload).payload
                row = (
                    conn.execute(
                        _INSERT_QUEUE,
                        {
                            "run_id": run_id,
                            "agent_id": agent_id,
                            "snapshot_id": snapshot_id,
                            "as_of": as_of_utc,
                            "action_type": GOVERNANCE_ACTION_TYPE,
                            "payload": json.dumps(payload, default=str),
                            "owner": role_code,
                            "due_by": due_by,
                            "opportunity_id": opportunity_uuid,
                            "status": "assigned",
                        },
                    )
                    .mappings()
                    .one()
                )
                queue_ids.append(str(row["queue_id"]))
    except _DB_ERRORS as exc:
        logger.warning("Failed to queue governance approval task(s): %s", exc)
        return decision

    if not queue_ids:
        return decision

    return decision.model_copy(
        update={
            "queue_id": queue_ids[0],
        }
    )


def _payload_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _group_fully_approved(engine: Engine, approval_group_id: str) -> bool:
    with engine.connect() as conn:
        rows = (
            conn.execute(
                _SELECT_GROUP,
                {
                    "action_type": GOVERNANCE_ACTION_TYPE,
                    "approval_group_id": approval_group_id,
                },
            )
            .mappings()
            .all()
        )
    if not rows:
        return False
    for row in rows:
        if str(row["status"]) != "completed":
            return False
        payload = _payload_dict(row.get("payload"))
        if str(payload.get("resolution") or "").lower() != "approve":
            return False
    return True


def emit_governance_allowed_on_approval(
    engine: Engine,
    *,
    queue_payload: Mapping[str, Any],
    resolved_by: str,
    run_id: str | None = None,
    snapshot_id: str | None = None,
    hash_chain: bool = True,
) -> str | None:
    """Persist a follow-up ``allowed`` audit event when the approval group is done.

    Returns the new ``audit_event_id`` or ``None`` when the group is incomplete
    or persistence is unavailable.
    """
    payload = dict(queue_payload)
    if not payload.get("governance"):
        return None
    group_id = str(payload.get("approval_group_id") or "")
    if not group_id:
        return None
    if not _group_fully_approved(engine, group_id):
        return None

    action_requested = str(payload.get("action_requested") or "unknown")
    actor = str(payload.get("actor") or resolved_by)
    prior_audit = payload.get("audit_event_id")
    decision = PolicyDecision(
        policy_check_id=str(payload.get("policy_check_id") or "POL-GOV-ALLOW-001"),
        action_requested=action_requested,
        status="allowed",
        required_approver_role=None,
        required_approver_roles=[],
        required_approver_role_codes=[],
        reason=(
            "All required approvers completed governance approval; "
            f"action {action_requested!r} is now allowed."
        ),
        audit_event_id="",  # allocated on persist
        queue_id=None,
        actor=actor,
        opportunity_id=(
            str(payload["opportunity_id"])
            if payload.get("opportunity_id") is not None
            else None
        ),
    )
    # Allocate via persist path: PolicyDecision requires non-empty audit id —
    # use a placeholder that persist will keep or replace.
    from cfo_agent.governance.policy import allocate_audit_event_id

    decision = decision.model_copy(
        update={"audit_event_id": allocate_audit_event_id()}
    )
    request = ActionRequest(
        action_requested=action_requested,
        actor=actor,
        customer=payload.get("customer"),
        supplier=payload.get("supplier"),
        channel=payload.get("channel"),
        segment=payload.get("segment"),
        opportunity_id=decision.opportunity_id,
    )
    stored = persist_policy_decision(
        engine,
        decision=decision,
        request=request,
        persist_context=AuditPersistContext(
            run_id=run_id or str(payload.get("run_id") or ""),
            snapshot_id=snapshot_id,
            actor_type="human",
        ),
        hash_chain=hash_chain,
        extra_request_fields={
            "prior_audit_event_id": prior_audit,
            "approval_group_id": group_id,
            "resolved_by": resolved_by,
            "governance_transition": "approval_required_to_allowed",
        },
    )
    return stored.audit_event_id
