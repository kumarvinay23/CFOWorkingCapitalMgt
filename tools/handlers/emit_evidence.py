"""emit_evidence — persist evidence nodes for an agent run."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import serialize_row

_TOOL_ID = "emit_evidence"

_INSERT = text(
    """
    INSERT INTO agent_evidence (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        kind,
        payload,
        provenance,
        source_tool_id,
        parent_evidence_id
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :kind,
        CAST(:payload AS JSONB),
        :provenance,
        :source_tool_id,
        :parent_evidence_id
    )
    RETURNING evidence_id, kind, created_at
    """
)


def _resolve_provenance(
    *,
    kind: str,
    source_tool_id: str | None,
    agent_id: str,
) -> str:
    if source_tool_id:
        return f"tool:{source_tool_id}"
    if kind == "inference":
        return f"agent:{agent_id}"
    if kind == "citation":
        return "citation"
    return "snapshot"


def make_emit_evidence_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        kind = input_payload["kind"]
        payload = input_payload["payload"]
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")

        parent_evidence_id = input_payload.get("parent_evidence_id")
        source_tool_id = input_payload.get("source_tool_id")
        provenance = _resolve_provenance(
            kind=kind,
            source_tool_id=source_tool_id,
            agent_id=ctx.agent_id,
        )

        with engine.begin() as conn:
            row = (
                conn.execute(
                    _INSERT,
                    {
                        "run_id": ctx.run_id,
                        "agent_id": ctx.agent_id,
                        "snapshot_id": ctx.snapshot_id,
                        "as_of": ctx.as_of,
                        "kind": kind,
                        "payload": json.dumps(payload),
                        "provenance": provenance,
                        "source_tool_id": source_tool_id,
                        "parent_evidence_id": parent_evidence_id,
                    },
                )
                .mappings()
                .one()
            )

        serialized = serialize_row(dict(row))
        return {
            "evidence_id": str(serialized["evidence_id"]),
            "run_id": ctx.run_id,
            "kind": serialized["kind"],
            "provenance": provenance,
            "created_at": serialized["created_at"],
        }

    return handler
