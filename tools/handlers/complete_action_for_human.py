"""complete_action_for_human — close human review tasks and sync opportunity state."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

import config
from cfo_agent.action_queue.resolve import assert_queue_is_open, resolve_human_action
from cfo_agent.agent.registry import CFO_NARRATIVE_AGENT_ID
from cfo_agent.governance.queue import (
    GOVERNANCE_ACTION_TYPE,
    emit_governance_allowed_on_approval,
)
from cfo_agent.identity.rbac import assert_approver_authorized
from cfo_agent.memory.record import record_episodic_human_resolution
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import serialize_row

_TOOL_ID = "complete_action_for_human"

_SELECT_FOR_UPDATE = text(
    """
    SELECT
        queue_id,
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        action_type,
        payload,
        owner,
        opportunity_id,
        status
    FROM agent_action_queue
    WHERE queue_id = :queue_id
    FOR UPDATE
    """
)

_UPDATE_QUEUE = text(
    """
    UPDATE agent_action_queue
    SET
        status = :status,
        payload = COALESCE(payload, '{}'::jsonb) || :resolution_patch
    WHERE queue_id = :queue_id
    RETURNING queue_id, status
    """
).bindparams(bindparam("resolution_patch", type_=JSONB))

_UPDATE_OPPORTUNITY = text(
    """
    UPDATE agent_opportunity
    SET
        status = CAST(:status AS opportunity_status),
        workflow_stage = CASE CAST(:status AS opportunity_status)::text
            WHEN 'approved' THEN 5
            WHEN 'rejected' THEN 5
            WHEN 'voided' THEN 5
            ELSE workflow_stage
        END,
        approved_at = CASE
            WHEN CAST(:status AS opportunity_status)::text = 'approved'
            THEN now()
            ELSE approved_at
        END,
        rejected_at = CASE
            WHEN CAST(:status AS opportunity_status)::text = 'rejected'
            THEN now()
            ELSE rejected_at
        END,
        last_transition_at = now(),
        last_transition_by = :actor_id
    WHERE opportunity_id = :opportunity_id
      AND status IN (
          'pending_approval'::opportunity_status,
          'under_review'::opportunity_status
      )
    RETURNING opportunity_id, status, estimated_cash_impact_gbp, segment
    """
)

_INSERT_CFO_NARRATIVE_EVENT = text(
    """
    INSERT INTO agent_event_inbox (
        event_id, agent_id, event_type, payload, status
    ) VALUES (
        :event_id, :agent_id, 'opportunity.approved', :payload, 'pending'
    )
    RETURNING event_id
    """
).bindparams(bindparam("payload", type_=JSONB))

_APPROVE_BOARD_PACK_SECTION = text(
    """
    UPDATE board_pack_section
    SET status = 'approved',
        section = jsonb_set(section, '{status}', '"approved"'::jsonb, true),
        updated_at = now()
    WHERE board_pack_section_id = :board_pack_section_id
      AND status = 'pending_cfo_approval'
    RETURNING board_pack_section_id, status
    """
)


def _build_resolution_patch(
    *,
    resolution: str,
    resolution_note: str | None,
    resolved_by: str | None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {
        "resolution": resolution,
        "resolved_at": datetime.now(UTC).isoformat(),
    }
    if resolution_note is not None:
        patch["resolution_note"] = resolution_note
    if resolved_by is not None:
        patch["resolved_by"] = resolved_by
    return patch


def _approve_linked_board_pack(
    conn: Connection,
    *,
    action_type: str,
    resolution: str,
    payload: dict[str, Any],
) -> tuple[str | None, str | None]:
    raw_id = payload.get("board_pack_section_id")
    if action_type != "review_board_pack_section" or resolution != "approve" or not raw_id:
        return None, None
    row = (
        conn.execute(
            _APPROVE_BOARD_PACK_SECTION,
            {"board_pack_section_id": str(raw_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ValueError(
            "Action execution aborted: linked board-pack section "
            f"{raw_id!r} is missing or no longer pending CFO approval."
        )
    return str(row["board_pack_section_id"]), str(row["status"])


def _resolve_linked_opportunity(
    conn: Connection,
    *,
    raw_opportunity_id: Any,
    resolution: str,
    opportunity_status: str,
    actor_id: str,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    if raw_opportunity_id is None:
        return None, None, None
    opportunity_id = str(raw_opportunity_id)
    row = (
        conn.execute(
            _UPDATE_OPPORTUNITY,
            {
                "opportunity_id": raw_opportunity_id,
                "status": opportunity_status,
                "actor_id": actor_id,
            },
        )
        .mappings()
        .first()
    )
    if row is not None:
        event_payload = None
        if resolution == "approve":
            raw_impact = row.get("estimated_cash_impact_gbp")
            event_payload = {
                "opportunity_id": opportunity_id,
                "estimated_cash_impact_gbp": (
                    float(raw_impact) if raw_impact is not None else None
                ),
                "segment": row.get("segment"),
            }
        return opportunity_id, str(row["status"]), event_payload
    if resolution in ("approve", "reject"):
        raise ValueError(
            "Action execution aborted: linked opportunity "
            f"{opportunity_id} is no longer awaiting approval "
            "(expected pending_approval or under_review) "
            "and cannot be verified."
        )
    return opportunity_id, "stale_or_processed", None


def _enqueue_opportunity_approved(
    conn: Connection,
    *,
    event_payload: dict[str, Any] | None,
    source_agent_id: str,
    source_run_id: str,
    approved_by: str,
) -> str | None:
    if event_payload is None:
        return None
    payload = {
        **event_payload,
        "source_agent_id": source_agent_id,
        "source_run_id": source_run_id,
        "approved_by": approved_by,
        "approved_at": datetime.now(UTC).isoformat(),
    }
    event_id = str(uuid.uuid4())
    persisted_id = conn.execute(
        _INSERT_CFO_NARRATIVE_EVENT,
        {
            "event_id": event_id,
            "agent_id": CFO_NARRATIVE_AGENT_ID,
            "payload": payload,
        },
    ).scalar_one()
    return str(persisted_id)


def make_complete_action_for_human_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        queue_id = input_payload["queue_id"]
        resolution = input_payload["resolution"]
        resolution_note = input_payload.get("resolution_note")
        resolved_by = input_payload.get("resolved_by") or ctx.principal_id or ctx.agent_id

        queue_status, opportunity_status = resolve_human_action(resolution)
        resolution_patch = _build_resolution_patch(
            resolution=resolution,
            resolution_note=resolution_note,
            resolved_by=resolved_by,
        )

        episodic_memory_updated = False
        linked_opportunity_id: str | None = None
        opportunity_result_status: str | None = None
        board_pack_section_id: str | None = None
        board_pack_section_status: str | None = None
        narrative_event_id: str | None = None
        governance_allowed_audit_event_id: str | None = None
        queue_action_type = ""
        queue_payload_dict: dict[str, Any] = {}
        queue_run_id = ""
        queue_snapshot_id = ""

        with engine.begin() as conn:
            row = (
                conn.execute(_SELECT_FOR_UPDATE, {"queue_id": queue_id})
                .mappings()
                .first()
            )
            if row is None:
                raise ValueError(f"queue_id {queue_id!r} not found")

            current_status = str(row["status"])
            assert_queue_is_open(current_status, queue_id=str(queue_id))
            assert_approver_authorized(
                engine,
                user_id=str(resolved_by),
                queue_owner=str(row["owner"]),
            )

            queue_row = (
                conn.execute(
                    _UPDATE_QUEUE,
                    {
                        "queue_id": queue_id,
                        "status": queue_status,
                        "resolution_patch": resolution_patch,
                    },
                )
                .mappings()
                .one()
            )

            queue_payload = row.get("payload")
            payload_dict = dict(queue_payload) if isinstance(queue_payload, dict) else {}
            queue_action_type = str(row["action_type"])
            queue_payload_dict = {**payload_dict, **resolution_patch}
            queue_run_id = str(row["run_id"])
            queue_snapshot_id = str(row["snapshot_id"])

            # Phase 39f: workflow dual-approval queue items must not flip the
            # Kanban card — the board ``approve`` transition owns that move
            # after both Controller and CFO have approved.
            if payload_dict.get("workflow_approval"):
                linked_opportunity_id = (
                    str(row["opportunity_id"]) if row.get("opportunity_id") else None
                )
                opportunity_result_status = None
                narrative_event_id = None
            else:
                (
                    linked_opportunity_id,
                    opportunity_result_status,
                    opportunity_event_payload,
                ) = (
                    _resolve_linked_opportunity(
                        conn,
                        raw_opportunity_id=row.get("opportunity_id"),
                        resolution=resolution,
                        opportunity_status=opportunity_status,
                        actor_id=str(resolved_by),
                    )
                )
                narrative_event_id = _enqueue_opportunity_approved(
                    conn,
                    event_payload=opportunity_event_payload,
                    source_agent_id=str(row["agent_id"]),
                    source_run_id=str(row["run_id"]),
                    approved_by=str(resolved_by),
                )

            board_pack_section_id, board_pack_section_status = (
                _approve_linked_board_pack(
                    conn,
                    action_type=str(row["action_type"]),
                    resolution=resolution,
                    payload=payload_dict,
                )
            )
            episodic_memory_updated = record_episodic_human_resolution(
                conn,
                agent_id=str(row["agent_id"]),
                run_id=str(row["run_id"]),
                resolution=resolution,
                queue_payload=payload_dict,
            )
        if (
            queue_action_type == GOVERNANCE_ACTION_TYPE
            and resolution == "approve"
        ):
            governance_allowed_audit_event_id = emit_governance_allowed_on_approval(
                engine,
                queue_payload=queue_payload_dict,
                resolved_by=str(resolved_by),
                run_id=queue_run_id,
                snapshot_id=queue_snapshot_id,
                hash_chain=bool(config.GOVERNANCE_AUDIT_HASH_CHAIN),
            )

        serialized = serialize_row(dict(queue_row))
        output: ToolOutput = {
            "queue_id": str(serialized["queue_id"]),
            "queue_status": serialized["status"],
            "episodic_memory_updated": episodic_memory_updated,
        }
        if linked_opportunity_id is not None:
            output["opportunity_id"] = linked_opportunity_id
            output["opportunity_status"] = opportunity_result_status
        if board_pack_section_id is not None:
            output["board_pack_section_id"] = board_pack_section_id
            output["board_pack_section_status"] = board_pack_section_status
        if narrative_event_id is not None:
            output["narrative_event_id"] = narrative_event_id
        if governance_allowed_audit_event_id is not None:
            output["governance_allowed_audit_event_id"] = (
                governance_allowed_audit_event_id
            )
        return output

    return handler
