"""Workflow dual-approval queue helpers (Phase 39f).

Reuses the Phase 38d ``agent_action_queue`` pattern: one row per required
approver role, shared ``approval_group_id``. Soft-fails when the queue table
is unavailable.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.agent.registry import GOVERNANCE_AUDIT_AGENT_ID
from cfo_agent.governance.queue import (
    DEFAULT_APPROVAL_DUE_DAYS,
    GOVERNANCE_ACTION_TYPE,
)
from cfo_agent.governance.redaction import redact_for_audit
from cfo_agent.workflow.approver_routing import ApproverRouting

logger = logging.getLogger(__name__)

__all__ = [
    "WORKFLOW_APPROVAL_POLICY_ID",
    "assert_dual_approval_ready",
    "load_approval_queue_status",
    "queue_workflow_approvals",
]

WORKFLOW_APPROVAL_POLICY_ID = "POL-WF-APR-001"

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
        :payload,
        :owner,
        :due_by,
        CAST(:opportunity_id AS uuid),
        :status
    )
    RETURNING queue_id
    """
).bindparams(bindparam("payload", type_=JSONB))

_SELECT_OPEN = text(
    """
    SELECT
        queue_id::text AS queue_id,
        owner,
        status::text AS status,
        payload
    FROM agent_action_queue
    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
      AND action_type = :action_type
      AND COALESCE(payload->>'workflow_approval', 'false') = 'true'
    ORDER BY created_at ASC, queue_id ASC
    """
)


def queue_workflow_approvals(
    engine: Engine,
    *,
    opportunity_id: str,
    routing: ApproverRouting,
    actor_id: str,
    run_id: str | None = None,
    snapshot_id: str = "workflow-approval",
    display_id: str | None = None,
    title: str | None = None,
    due_days: int = DEFAULT_APPROVAL_DUE_DAYS,
) -> dict[str, Any]:
    """Enqueue one approval task per required role code (dual → two rows).

    Owner-tier routing (no role codes) is a no-op. Soft-fails to
    ``{"queued": False, ...}`` when the queue store is unavailable.
    """
    role_codes = list(routing.role_codes)
    if not role_codes:
        return {
            "queued": False,
            "reason": "owner_tier_no_queue",
            "approval_group_id": None,
            "queue_ids": [],
        }

    as_of = datetime.now(UTC)
    due_by = as_of + timedelta(days=max(1, int(due_days)))
    approval_group_id = str(uuid.uuid4())
    resolved_run = run_id or f"workflow-approval-{uuid.uuid4().hex[:12]}"
    queue_ids: list[str] = []

    try:
        with engine.begin() as conn:
            # Close any prior open workflow-approval tasks for this card.
            conn.execute(
                text(
                    """
                    UPDATE agent_action_queue
                    SET status = 'cancelled'::action_queue_status,
                        payload = COALESCE(payload, '{}'::jsonb)
                            || '{"resolution":"superseded"}'::jsonb
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                      AND action_type = :action_type
                      AND status IN (
                          'queued'::action_queue_status,
                          'assigned'::action_queue_status
                      )
                      AND COALESCE(payload->>'workflow_approval', 'false') = 'true'
                    """
                ),
                {
                    "opportunity_id": opportunity_id,
                    "action_type": GOVERNANCE_ACTION_TYPE,
                },
            )
            for role_code in role_codes:
                raw_payload = {
                    "governance": True,
                    "workflow_approval": True,
                    "action_requested": "review_opportunity",
                    "policy_check_id": WORKFLOW_APPROVAL_POLICY_ID,
                    "approval_group_id": approval_group_id,
                    "required_approver_roles": list(routing.approver_roles),
                    "required_approver_role_codes": role_codes,
                    "approver_role_code": role_code,
                    "approver_tier": routing.tier,
                    "amount_gbp": routing.amount_gbp,
                    "actor": actor_id,
                    "opportunity_id": opportunity_id,
                    "display_id": display_id,
                    "title": title,
                    "reason": (
                        f"Workflow {routing.tier} approval required for "
                        f"£{routing.amount_gbp:,.0f} impact"
                    ),
                }
                payload = redact_for_audit(raw_payload).payload
                if not isinstance(payload, dict):
                    payload = dict(raw_payload)
                queue_id = conn.execute(
                    _INSERT_QUEUE,
                    {
                        "run_id": resolved_run,
                        "agent_id": GOVERNANCE_AUDIT_AGENT_ID,
                        "snapshot_id": snapshot_id,
                        "as_of": as_of,
                        "action_type": GOVERNANCE_ACTION_TYPE,
                        "payload": payload,
                        "owner": role_code,
                        "due_by": due_by,
                        "opportunity_id": opportunity_id,
                        "status": "assigned",
                    },
                ).scalar_one()
                queue_ids.append(str(queue_id))
    except _DB_ERRORS as exc:
        logger.warning(
            "Workflow approval queue unavailable for %s: %s",
            opportunity_id,
            exc,
        )
        return {
            "queued": False,
            "reason": f"queue_unavailable:{exc.__class__.__name__}",
            "approval_group_id": None,
            "queue_ids": [],
        }

    return {
        "queued": True,
        "reason": "ok",
        "approval_group_id": approval_group_id,
        "queue_ids": queue_ids,
        "role_codes": role_codes,
    }


def load_approval_queue_status(
    engine: Engine,
    *,
    opportunity_id: str,
) -> dict[str, Any]:
    """Return pending/completed workflow-approval queue rows for a card.

    On database failure returns ``unavailable=True`` so callers can distinguish
    operational errors from “no queue opened yet”.
    """
    empty: dict[str, Any] = {
        "required": False,
        "complete": True,
        "pending_role_codes": [],
        "approved_role_codes": [],
        "tasks": [],
        "approval_group_id": None,
        "unavailable": False,
        "error": None,
    }
    try:
        with engine.connect() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    _SELECT_OPEN,
                    {
                        "opportunity_id": opportunity_id,
                        "action_type": GOVERNANCE_ACTION_TYPE,
                    },
                ).mappings()
            ]
    except _DB_ERRORS as exc:
        logger.warning(
            "Workflow approval queue status unavailable for %s: %s",
            opportunity_id,
            exc,
        )
        return {
            **empty,
            "unavailable": True,
            "error": f"queue_unavailable:{exc.__class__.__name__}",
        }

    if not rows:
        return empty

    # Prefer the latest approval group (last row's group).
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        group_id = str(payload.get("approval_group_id") or "unknown")
        groups.setdefault(group_id, []).append({**row, "payload": payload})

    group_id = next(reversed(list(groups.keys())))
    tasks = groups[group_id]
    pending: list[str] = []
    approved: list[str] = []
    serialized: list[dict[str, Any]] = []
    for task in tasks:
        owner = str(task.get("owner") or "")
        status = str(task.get("status") or "")
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        resolution = str(payload.get("resolution") or "")
        serialized.append(
            {
                "queue_id": task.get("queue_id"),
                "owner": owner,
                "status": status,
                "resolution": resolution or None,
            }
        )
        if status in {"queued", "assigned", "processing"}:
            pending.append(owner)
        elif status == "completed" and resolution.lower() == "approve":
            approved.append(owner)

    return {
        "required": True,
        "complete": len(pending) == 0 and len(approved) == len(tasks) and len(tasks) > 0,
        "pending_role_codes": pending,
        "approved_role_codes": approved,
        "tasks": serialized,
        "approval_group_id": group_id if group_id != "unknown" else None,
        "unavailable": False,
        "error": None,
    }


def assert_dual_approval_ready(
    engine: Engine,
    *,
    opportunity_id: str,
    routing: ApproverRouting,
) -> None:
    """Raise ``ValueError`` when dual approval queue is incomplete or unavailable."""
    if not routing.requires_dual_approval:
        return
    status = load_approval_queue_status(engine, opportunity_id=opportunity_id)
    if status.get("unavailable"):
        raise ValueError(
            "Dual approval queue store unavailable "
            f"({status.get('error') or 'unknown error'}). Retry after the "
            "action queue is reachable."
        )
    if not status["required"]:
        raise ValueError(
            "Dual approval required (CFO+Controller). "
            "Submit for approval first to open the approval queue."
        )
    if not status["complete"]:
        pending = ", ".join(status["pending_role_codes"]) or "approvers"
        raise ValueError(
            f"Dual approval incomplete — waiting on: {pending}"
        )
