"""read_forecast_variance — prior cash-forecast projection vs actual balance deltas."""

from __future__ import annotations

from sqlalchemy import Engine, inspect

from cfo_agent.forecast_variance.migrate import load_forecast_variance_rows
from cfo_agent.forecast_variance.record import serialize_variance_row
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import build_metadata, clamp_limit, resolve_as_of

_TOOL_ID = "read_forecast_variance"
_TABLE = "forecast_variance"


def make_read_forecast_variance_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        if not inspect(engine).has_table(_TABLE):
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        segment = input_payload.get("segment")
        currency = input_payload.get("currency")
        segment_scope = ctx.segment_scope
        effective_segment = segment_scope[0] if segment_scope else segment

        records = load_forecast_variance_rows(
            engine,
            segment=str(effective_segment) if effective_segment is not None else None,
            currency=str(currency) if currency is not None else None,
            limit=clamp_limit(input_payload.get("limit"), default=50, maximum=500),
        )
        serialized = [serialize_variance_row(row) for row in records]
        return {
            "records": serialized,
            "metadata": build_metadata(_TOOL_ID, as_of, len(serialized)),
        }

    return handler
