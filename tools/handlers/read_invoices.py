"""read_invoices — billing invoice query with optional rate-card linkage."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import Engine, bindparam, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    apply_read_data_access,
    build_metadata,
    clamp_limit,
    resolve_as_of,
    serialize_row,
)
from cfo_agent.tools.handlers._schema import ArLedgerLayout, resolve_ar_ledger_layout

_TOOL_ID = "read_invoices"


@dataclass(frozen=True)
class InvoiceReadLayout:
    ar: ArLedgerLayout
    billed_amount_column: str
    has_created_at: bool
    invoice_rate_card_id: bool
    invoice_rate_card_applied: bool
    has_rate_card_table: bool
    contract_has_rate_card_id: bool
    has_invoice_line_table: bool


def resolve_invoice_read_layout(engine: Engine) -> InvoiceReadLayout:
    inspector = inspect(engine)
    invoice_cols = {column["name"] for column in inspector.get_columns("invoice_ar")}
    contract_cols = (
        {column["name"] for column in inspector.get_columns("contract")}
        if inspector.has_table("contract")
        else set()
    )

    billed_amount_column = _first_column(
        invoice_cols,
        ("amount_base", "total_amount", "outstanding_amount", "outstanding_base"),
        error_msg="invoice_ar table has no recognized billed amount column layout",
    )

    return InvoiceReadLayout(
        ar=resolve_ar_ledger_layout(engine),
        billed_amount_column=billed_amount_column,
        has_created_at="created_at" in invoice_cols,
        invoice_rate_card_id="rate_card_id" in invoice_cols,
        invoice_rate_card_applied="rate_card_applied" in invoice_cols,
        has_rate_card_table=inspector.has_table("rate_card"),
        contract_has_rate_card_id="rate_card_id" in contract_cols,
        has_invoice_line_table=inspector.has_table("invoice_ar_line"),
    )


def _first_column(
    columns: set[str],
    candidates: tuple[str, ...],
    *,
    error_msg: str,
) -> str:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    raise ValueError(error_msg)


def _rate_card_id_expr(layout: InvoiceReadLayout) -> str:
    parts: list[str] = []
    if layout.invoice_rate_card_id:
        parts.append("i.rate_card_id")
    if layout.has_rate_card_table:
        parts.append("rc.rate_card_id")
    if layout.contract_has_rate_card_id:
        parts.append("ct.rate_card_id")
    if not parts:
        return "NULL::varchar"
    if len(parts) == 1:
        return parts[0]
    return f"COALESCE({', '.join(parts)})"


def _rate_card_applied_expr(layout: InvoiceReadLayout, rate_card_id_expr: str) -> str:
    if layout.invoice_rate_card_applied:
        return "i.rate_card_applied"
    if rate_card_id_expr == "NULL::varchar":
        return "NULL::boolean"
    return f"({rate_card_id_expr}) IS NOT NULL"


def _contract_join(layout: InvoiceReadLayout) -> str:
    if not layout.contract_has_rate_card_id and not layout.has_rate_card_table:
        return ""
    return (
        f"LEFT JOIN contract ct ON ct.party_type = 'customer' "
        f"AND ct.party_id = c.{layout.ar.customer_pk} "
        f"AND (ct.term_end IS NULL OR ct.term_end >= :as_of_date)"
    )


def _rate_card_join(layout: InvoiceReadLayout) -> str:
    if not layout.has_rate_card_table:
        return ""
    return """
        LEFT JOIN LATERAL (
            SELECT service_code AS rate_card_id
            FROM rate_card
            WHERE contract_id = ct.contract_id
            ORDER BY service_code
            LIMIT 1
        ) rc ON TRUE
    """


def _build_query(
    layout: InvoiceReadLayout,
    *,
    filter_invoice_id: bool,
    filter_customer_id: bool,
    filter_status: bool,
    filter_rate_card_id: bool,
) -> text:
    ar = layout.ar
    rate_card_id_expr = _rate_card_id_expr(layout)
    rate_card_applied_expr = _rate_card_applied_expr(layout, rate_card_id_expr)

    filters = []
    if layout.has_created_at:
        filters.append("i.created_at <= :as_of")
    if filter_invoice_id:
        filters.append(f"i.{ar.invoice_pk} = :invoice_id")
    if filter_customer_id:
        filters.append(f"c.{ar.customer_pk} = :customer_id")
    if filter_status:
        filters.append("i.status = :status")

    where_clause = " AND ".join(filters) if filters else "TRUE"
    contract_join = _contract_join(layout)
    rate_card_join = _rate_card_join(layout)
    rate_card_filter = (
        f"WHERE ({rate_card_id_expr}) = :rate_card_id" if filter_rate_card_id else ""
    )

    return text(
        f"""
        WITH invoice_rows AS (
            SELECT
                i.{ar.invoice_pk} AS invoice_id,
                c.{ar.customer_pk} AS customer_id,
                i.status,
                {rate_card_id_expr} AS rate_card_id,
                i.{layout.billed_amount_column} AS billed_amount_gbp,
                {rate_card_applied_expr} AS rate_card_applied
            FROM invoice_ar i
            {ar.format_join()}
            {contract_join}
            {rate_card_join}
            WHERE {where_clause}
        )
        SELECT
            invoice_id,
            customer_id,
            status,
            rate_card_id,
            billed_amount_gbp,
            rate_card_applied
        FROM invoice_rows
        {rate_card_filter}
        ORDER BY billed_amount_gbp DESC NULLS LAST, invoice_id
        LIMIT :limit
        """
    )


def _lines_query(layout: InvoiceReadLayout) -> text:
    ar = layout.ar
    return text(
        f"""
        SELECT
            l.line_id,
            l.invoice_id,
            COALESCE(l.customer_id, c.{ar.customer_pk}) AS customer_id,
            l.contract_id,
            l.role_or_sku,
            l.quantity,
            l.billed_rate,
            l.line_amount AS line_amount_gbp,
            l.rate_card_id,
            l.currency
        FROM invoice_ar_line l
        JOIN invoice_ar i ON i.{ar.invoice_pk} = l.invoice_id
        {ar.format_join(customer_alias="c", invoice_alias="i")}
        WHERE l.invoice_id IN :invoice_ids
        ORDER BY l.line_amount DESC NULLS LAST, l.line_id
        """
    ).bindparams(bindparam("invoice_ids", expanding=True))


def _attach_invoice_lines(
    conn,
    records: list[dict],
    *,
    layout: InvoiceReadLayout,
) -> None:
    if not layout.has_invoice_line_table or not records:
        return

    invoice_ids = [str(record["invoice_id"]) for record in records if record.get("invoice_id")]
    if not invoice_ids:
        return

    rows = conn.execute(_lines_query(layout), {"invoice_ids": invoice_ids}).mappings()
    lines_by_invoice: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        line = serialize_row(dict(row))
        lines_by_invoice[str(line["invoice_id"])].append(line)

    for record in records:
        invoice_id = str(record.get("invoice_id") or "")
        record["lines"] = lines_by_invoice.get(invoice_id, [])


def _normalize_invoice_record(record: dict) -> dict:
    """Drop null optional fields so tool output schema validation passes."""
    optional_nullable = ("customer_id", "status", "rate_card_id", "billed_amount_gbp", "rate_card_applied")
    normalized = dict(record)
    for key in optional_nullable:
        if normalized.get(key) is None:
            normalized.pop(key, None)
    return normalized


def make_read_invoices_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""
    layout = resolve_invoice_read_layout(engine)

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        invoice_id = input_payload.get("invoice_id")
        customer_id = input_payload.get("customer_id")
        status = input_payload.get("status")
        rate_card_id = input_payload.get("rate_card_id")
        include_lines = bool(input_payload.get("include_lines"))

        query = _build_query(
            layout,
            filter_invoice_id=invoice_id is not None,
            filter_customer_id=customer_id is not None,
            filter_status=status is not None,
            filter_rate_card_id=rate_card_id is not None,
        )
        params: dict = {
            "as_of": as_of,
            "as_of_date": as_of.date(),
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if invoice_id is not None:
            params["invoice_id"] = invoice_id
        if customer_id is not None:
            params["customer_id"] = customer_id
        if status is not None:
            params["status"] = status
        if rate_card_id is not None:
            params["rate_card_id"] = rate_card_id

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [_normalize_invoice_record(serialize_row(dict(row))) for row in rows]
            if include_lines:
                _attach_invoice_lines(conn, records, layout=layout)
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
