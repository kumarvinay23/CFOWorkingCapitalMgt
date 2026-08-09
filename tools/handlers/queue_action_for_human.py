"""queue_action_for_human — queue a human review action for an agent run."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import serialize_row

_TOOL_ID = "queue_action_for_human"

_INSERT = text(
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


def _parse_due_by(raw: str | datetime | None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _resolve_queue_status(owner: str | None) -> str:
    return "assigned" if owner else "queued"


def make_queue_action_for_human_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        action_type = input_payload["action_type"]
        payload = input_payload["payload"]
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")

        owner = input_payload.get("owner")
        due_by = _parse_due_by(input_payload.get("due_by"))
        opportunity_id = input_payload.get("opportunity_id")
        status = _resolve_queue_status(owner)

        with engine.begin() as conn:
            row = (
                conn.execute(
                    _INSERT,
                    {
                        "run_id": ctx.run_id,
                        "agent_id": ctx.agent_id,
                        "snapshot_id": ctx.snapshot_id,
                        "as_of": ctx.as_of,
                        "action_type": action_type,
                        "payload": json.dumps(payload),
                        "owner": owner,
                        "due_by": due_by,
                        "opportunity_id": opportunity_id,
                        "status": status,
                    },
                )
                .mappings()
                .one()
            )

        serialized = serialize_row(dict(row))
        return {
            "queue_id": str(serialized["queue_id"]),
            "status": serialized["status"],
        }

    return handler
