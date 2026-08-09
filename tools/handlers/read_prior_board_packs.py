"""read_prior_board_packs — approved prior sections for structural grounding."""

from __future__ import annotations

import re

from sqlalchemy import Engine, inspect

from cfo_agent.board_pack.migrate import load_prior_board_pack_sections
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    build_metadata,
    clamp_limit,
    resolve_as_of,
    serialize_row,
)

_TOOL_ID = "read_prior_board_packs"
_TABLE = "board_pack_section"
_MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def make_read_prior_board_packs_handler(engine: Engine):
    """Return a handler that exposes approved/published sections only."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        before_month = str(input_payload.get("before_month") or "").strip()
        if _MONTH_PATTERN.fullmatch(before_month) is None:
            raise ValueError("before_month must use YYYY-MM")
        if not inspect(engine).has_table(_TABLE):
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        segment_scope = ctx.segment_scope
        requested_segment = input_payload.get("segment")
        segment = segment_scope[0] if segment_scope else requested_segment
        audience = input_payload.get("audience")
        records = load_prior_board_pack_sections(
            engine,
            before_month=before_month,
            audience=str(audience) if audience is not None else None,
            segment=str(segment) if segment is not None else None,
            limit=clamp_limit(input_payload.get("limit"), default=5, maximum=50),
        )
        serialized = [serialize_row(record) for record in records]
        return {
            "records": serialized,
            "metadata": {
                **build_metadata(_TOOL_ID, as_of, len(serialized)),
                "before_month": before_month,
                "approved_only": True,
            },
        }

    return handler
