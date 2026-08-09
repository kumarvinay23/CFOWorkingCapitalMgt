"""read_ap_ledger — filtered AP ledger query."""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    ageing_bucket_expr,
    ageing_bucket_filter_clause,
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
from cfo_agent.tools.handlers._schema import ApLedgerLayout, resolve_ap_ledger_layout

_TOOL_ID: Final[str] = "read_ap_ledger"
_BILL_ALIAS: Final[str] = "b"
_SUPPLIER_ALIAS: Final[str] = "s"


def _build_query(
    layout: ApLedgerLayout,
    *,
    ageing_filter_sql: str,
    filter_supplier_id: bool,
    filter_category: bool,
    entity_segment_clause: str | None,
    filter_ageing_bucket: bool,
    filter_min_outstanding: bool,
    filter_status: bool,
) -> text:
    b = _BILL_ALIAS
    s = _SUPPLIER_ALIAS

    time_filter = f"{b}.issue_date <= :as_of_date"

    filters = [
        time_filter,
        f"{b}.{layout.outstanding} > 0",
    ]
    if filter_supplier_id:
        filters.append(f"{s}.{layout.supplier_pk} = :supplier_id")
    if filter_category and layout.category_column:
        filters.append(f"{s}.{layout.category_column} = :category")
    if entity_segment_clause and layout.segment_column:
        filters.append(entity_segment_clause)
    if filter_min_outstanding:
        filters.append(f"{b}.{layout.outstanding} >= :min_outstanding_gbp")
    if filter_ageing_bucket:
        filters.append(f"({ageing_filter_sql})")
    if filter_status:
        filters.append(f"{b}.status = :status")

    terms_select = (
        f"{s}.{layout.payment_terms_column} AS payment_terms_days"
        if layout.payment_terms_column
        else "NULL AS payment_terms_days"
    )
    category_select = (
        f"{s}.{layout.category_column} AS category"
        if layout.category_column
        else "NULL AS category"
    )
    segment_select = (
        f"{s}.{layout.segment_column} AS segment"
        if layout.segment_column
        else "NULL AS segment"
    )

    join_clause = layout.format_join(
        bill_alias=b,
        supplier_alias=s,
    )
    where_clause = " AND ".join(filters)
    bucket_expr = ageing_bucket_expr(ledger_alias=b)

    return text(
        f"""
        SELECT
            {b}.{layout.bill_pk} AS bill_id,
            {b}.bill_number,
            {s}.{layout.supplier_pk} AS supplier_id,
            {s}.{layout.supplier_name} AS supplier_name,
            {category_select},
            {segment_select},
            {terms_select},
            {b}.issue_date,
            {b}.due_date,
            {b}.{layout.outstanding} AS outstanding_base_gbp,
            {bucket_expr} AS ageing_bucket,
            {b}.status
        FROM bill_ap {b}
        {join_clause}
        WHERE {where_clause}
        ORDER BY {b}.{layout.outstanding} DESC
        LIMIT :limit
        """
    )


def _compile_ageing_filter(
    *,
    ageing_bucket: str,
    as_of_day,
) -> tuple[str, dict[str, Any]]:
    clause, extra = ageing_bucket_filter_clause(
        ledger_alias=_BILL_ALIAS,
        bucket=ageing_bucket,
        as_of_day=as_of_day,
    )
    return clause, extra


def make_read_ap_ledger_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""
    layout = resolve_ap_ledger_layout(engine)

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        as_of_day = as_of_date(as_of)

        supplier_id = input_payload.get("supplier_id")
        category = input_payload.get("category")
        entity_mode, entity_segments = resolve_entity_segment_scope(input_payload)
        ageing_bucket = input_payload.get("ageing_bucket")
        min_outstanding_gbp = input_payload.get("min_outstanding_gbp")
        status = input_payload.get("status")

        params: dict[str, Any] = {
            "as_of_date": as_of_day,
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if layout.has_created_at:
            params["as_of"] = as_of

        if supplier_id is not None:
            params["supplier_id"] = supplier_id
        if category is not None and layout.category_column is not None:
            params["category"] = category
        if min_outstanding_gbp is not None:
            params["min_outstanding_gbp"] = min_outstanding_gbp
        if status is not None:
            params["status"] = status

        ageing_filter_sql = "TRUE"
        if ageing_bucket is not None:
            ageing_filter_sql, ageing_params = _compile_ageing_filter(
                ageing_bucket=str(ageing_bucket),
                as_of_day=as_of_day,
            )
            params.update(ageing_params)

        entity_segment_clause = None
        if layout.segment_column:
            entity_segment_clause = entity_segment_filter_clause(
                f"{_SUPPLIER_ALIAS}.{layout.segment_column}",
                mode=entity_mode,
            ) or None

        query = _build_query(
            layout,
            ageing_filter_sql=ageing_filter_sql,
            filter_supplier_id=supplier_id is not None,
            filter_category=category is not None and layout.category_column is not None,
            entity_segment_clause=entity_segment_clause,
            filter_ageing_bucket=ageing_bucket is not None,
            filter_min_outstanding=min_outstanding_gbp is not None,
            filter_status=status is not None,
        )
        if entity_mode == "many":
            query = bind_entity_segment_filter(query, mode="many")
        if entity_mode == "one":
            params["entity_segment"] = entity_segments[0]
        elif entity_mode == "many":
            params["entity_segments"] = entity_segments

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
