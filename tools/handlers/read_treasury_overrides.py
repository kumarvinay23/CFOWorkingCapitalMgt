"""read_treasury_overrides — one-off treasury inflows/outflows for cash forecasting."""

from __future__ import annotations

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    apply_read_data_access,
    build_metadata,
    calendar_created_at_filter,
    clamp_limit,
    resolve_as_of,
    resolve_horizon_dates,
    serialize_row,
)

_TOOL_ID = "read_treasury_overrides"
_TABLE = "treasury_override"
_ALIAS = "o"


def _append_segment_filter(
    filters: list[str],
    params: dict[str, object],
    *,
    segments: tuple[str, ...],
    param_prefix: str,
) -> None:
    if len(segments) == 1:
        filters.append(f"{_ALIAS}.segment = :{param_prefix}")
        params[param_prefix] = segments[0]
        return
    keys = [f"{param_prefix}_{index}" for index in range(len(segments))]
    placeholders = ", ".join(f":{key}" for key in keys)
    filters.append(f"{_ALIAS}.segment IN ({placeholders})")
    for key, segment in zip(keys, segments, strict=True):
        params[key] = segment


def _build_query(*, filters: list[str]) -> text:
    where_clause = " AND ".join(filters)
    return text(
        f"""
        SELECT
            {_ALIAS}.override_id,
            {_ALIAS}.override_type,
            {_ALIAS}.flow_direction,
            {_ALIAS}.event_date,
            {_ALIAS}.amount,
            {_ALIAS}.currency,
            {_ALIAS}.segment,
            {_ALIAS}.driver_tag,
            {_ALIAS}.notes
        FROM {_TABLE} {_ALIAS}
        WHERE {where_clause}
        ORDER BY {_ALIAS}.event_date ASC, {_ALIAS}.amount DESC
        LIMIT :limit
        """
    )


def make_read_treasury_overrides_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        if not inspect(engine).has_table(_TABLE):
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        date_start, date_end = resolve_horizon_dates(input_payload, as_of)
        currency = input_payload.get("currency")
        override_type = input_payload.get("override_type")
        flow_direction = input_payload.get("flow_direction")
        segment = input_payload.get("segment")
        segment_scope = ctx.segment_scope
        raw_entities = input_payload.get("entities")
        entity_segments: tuple[str, ...] = ()
        if isinstance(raw_entities, list):
            entity_segments = tuple(str(item) for item in raw_entities if item)

        filters = [
            calendar_created_at_filter(engine, _TABLE, _ALIAS),
            f"{_ALIAS}.event_date >= :date_start",
            f"{_ALIAS}.event_date <= :date_end",
        ]
        params: dict[str, object] = {
            "as_of": as_of,
            "date_start": date_start,
            "date_end": date_end,
            "limit": clamp_limit(input_payload.get("limit")),
        }

        if currency is not None:
            filters.append(f"{_ALIAS}.currency = :currency")
            params["currency"] = str(currency)
        if override_type is not None:
            filters.append(f"{_ALIAS}.override_type = :override_type")
            params["override_type"] = str(override_type)
        if flow_direction is not None:
            filters.append(f"{_ALIAS}.flow_direction = :flow_direction")
            params["flow_direction"] = str(flow_direction)

        if entity_segments:
            _append_segment_filter(
                filters,
                params,
                segments=entity_segments,
                param_prefix="entity_segment",
            )
        elif segment_scope:
            _append_segment_filter(
                filters,
                params,
                segments=segment_scope,
                param_prefix="context_segment",
            )
        elif segment is not None:
            filters.append(
                f"({_ALIAS}.segment IS NULL OR {_ALIAS}.segment = :segment)"
            )
            params["segment"] = str(segment)

        query = _build_query(filters=filters)

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]

        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
