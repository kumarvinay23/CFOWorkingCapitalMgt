"""read_ar_ledger — filtered AR ledger query."""

from __future__ import annotations

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    apply_read_data_access,
    as_of_date,
    bind_entity_segment_filter,
    build_metadata,
    clamp_limit,
    entity_segment_filter_clause,
    resolve_as_of,
    resolve_entity_segment_scope,
    serialize_row,
)
from cfo_agent.tools.handlers._schema import resolve_ar_ledger_layout

_TOOL_ID = "read_ar_ledger"


def _ageing_bucket_expr() -> str:
    # as_of_date is bound as a Postgres DATE so (date - date) yields integer days.
    return """
        CASE
            WHEN i.due_date IS NULL OR i.due_date >= :as_of_date THEN 'current'
            WHEN (:as_of_date - i.due_date) <= 30 THEN '1-30'
            WHEN (:as_of_date - i.due_date) <= 60 THEN '31-60'
            WHEN (:as_of_date - i.due_date) <= 90 THEN '61-90'
            ELSE '90+'
        END
    """


def _build_query(
    layout,
    *,
    filter_customer_id: bool,
    entity_segment_clause: str | None,
    filter_ageing_bucket: bool,
    filter_min_outstanding: bool,
    filter_status: bool,
) -> text:
    ageing_case = _ageing_bucket_expr()
    filters = [
        "i.created_at <= :as_of",
        f"i.{layout.outstanding} > 0",
    ]
    if filter_customer_id:
        filters.append(f"c.{layout.customer_pk} = :customer_id")
    if entity_segment_clause:
        filters.append(entity_segment_clause)
    if filter_min_outstanding:
        filters.append(f"i.{layout.outstanding} >= :min_outstanding_gbp")
    if filter_ageing_bucket:
        filters.append(f"({ageing_case}) = :ageing_bucket")
    if filter_status:
        filters.append("i.status = :status")

    where_clause = " AND ".join(filters)
    return text(
        f"""
        SELECT
            i.{layout.invoice_pk} AS source_invoice_id,
            i.invoice_number,
            c.{layout.customer_pk} AS customer_id,
            c.{layout.customer_name} AS customer_name,
            c.segment,
            i.issue_date,
            i.due_date,
            i.{layout.outstanding} AS outstanding_base_gbp,
            {ageing_case} AS ageing_bucket,
            i.status
        FROM invoice_ar i
        {layout.format_join()}
        WHERE {where_clause}
        ORDER BY i.{layout.outstanding} DESC
        LIMIT :limit
        """
    )


def make_read_ar_ledger_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""
    layout = resolve_ar_ledger_layout(engine)

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        customer_id = input_payload.get("customer_id")
        entity_mode, entity_segments = resolve_entity_segment_scope(input_payload)
        ageing_bucket = input_payload.get("ageing_bucket")
        min_outstanding_gbp = input_payload.get("min_outstanding_gbp")
        status = input_payload.get("status")

        entity_segment_clause = entity_segment_filter_clause(
            "c.segment",
            mode=entity_mode,
        ) or None

        query = _build_query(
            layout,
            filter_customer_id=customer_id is not None,
            entity_segment_clause=entity_segment_clause,
            filter_ageing_bucket=ageing_bucket is not None,
            filter_min_outstanding=min_outstanding_gbp is not None,
            filter_status=status is not None,
        )
        if entity_mode == "many":
            query = bind_entity_segment_filter(query, mode="many")
        params: dict = {
            "as_of": as_of,
            "as_of_date": as_of_date(as_of),
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if customer_id is not None:
            params["customer_id"] = customer_id
        if entity_mode == "one":
            params["entity_segment"] = entity_segments[0]
        elif entity_mode == "many":
            params["entity_segments"] = entity_segments
        if ageing_bucket is not None:
            params["ageing_bucket"] = ageing_bucket
        if min_outstanding_gbp is not None:
            params["min_outstanding_gbp"] = min_outstanding_gbp
        if status is not None:
            params["status"] = status

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
