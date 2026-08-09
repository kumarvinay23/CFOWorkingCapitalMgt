"""read_payroll_calendar — scheduled payroll outflows for cash forecasting."""

from __future__ import annotations

from sqlalchemy import Engine, text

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

_TOOL_ID = "read_payroll_calendar"
_TABLE = "payroll_calendar"
_ALIAS = "p"


def _build_query(
    *,
    temporal_filter: str,
    filter_currency: bool,
    filter_run_type: bool,
) -> text:
    filters = [
        temporal_filter,
        f"{_ALIAS}.pay_date >= :date_start",
        f"{_ALIAS}.pay_date <= :date_end",
    ]
    if filter_currency:
        filters.append(f"{_ALIAS}.currency = :currency")
    if filter_run_type:
        filters.append(f"{_ALIAS}.run_type = :run_type")

    where_clause = " AND ".join(filters)
    return text(
        f"""
        SELECT
            {_ALIAS}.payroll_id::text AS payroll_id,
            {_ALIAS}.run_type,
            {_ALIAS}.pay_date,
            {_ALIAS}.amount,
            {_ALIAS}.currency,
            {_ALIAS}.notes
        FROM {_TABLE} {_ALIAS}
        WHERE {where_clause}
        ORDER BY {_ALIAS}.pay_date ASC, {_ALIAS}.amount DESC
        LIMIT :limit
        """
    )


def make_read_payroll_calendar_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        date_start, date_end = resolve_horizon_dates(input_payload, as_of)
        currency = input_payload.get("currency")
        run_type = input_payload.get("run_type")

        query = _build_query(
            temporal_filter=calendar_created_at_filter(engine, _TABLE, _ALIAS),
            filter_currency=currency is not None,
            filter_run_type=run_type is not None,
        )
        params: dict = {
            "as_of": as_of,
            "date_start": date_start,
            "date_end": date_end,
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if currency is not None:
            params["currency"] = str(currency)
        if run_type is not None:
            params["run_type"] = str(run_type)

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]

        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
