"""read_ap_payments — AP settlement rows with early-payment timing.

Joins ``payment_ap`` to ``bill_ap`` and ``supplier_master`` to compute
contractual due dates and calendar ``early_payment_days`` for the payables
agent (design v2 §6.1).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    SupplierFilterMode,
    apply_read_data_access,
    as_of_date,
    bind_supplier_filter,
    build_metadata,
    enrichment_limit,
    resolve_as_of,
    resolve_supplier_scope,
    serialize_value,
    supplier_filter_clause,
)
from cfo_agent.tools.handlers._schema import ApLedgerLayout, resolve_ap_ledger_layout

_TOOL_ID: Final[str] = "read_ap_payments"
_PAYMENT_ALIAS: Final[str] = "p"
_BILL_ALIAS: Final[str] = "b"
_SUPPLIER_ALIAS: Final[str] = "s"


@dataclass(frozen=True)
class ApPaymentLayout:
    payment_id_expr: str
    payment_has_created_at: bool


def _resolve_ap_payment_layout(engine: Engine) -> ApPaymentLayout:
    inspector = inspect(engine)
    payment_cols = {column["name"] for column in inspector.get_columns("payment_ap")}
    if "bank_reference" in payment_cols and "payment_id" in payment_cols:
        payment_id_expr = (
            "COALESCE(NULLIF(TRIM(p.bank_reference), ''), p.payment_id::text)"
        )
    elif "bank_reference" in payment_cols:
        payment_id_expr = "p.bank_reference"
    elif "payment_id" in payment_cols:
        payment_id_expr = "p.payment_id::text"
    else:
        payment_id_expr = "p.payment_id::text"
    return ApPaymentLayout(
        payment_id_expr=payment_id_expr,
        payment_has_created_at="created_at" in payment_cols,
    )


def _contractual_due_expr(
    *,
    bill_alias: str,
    supplier_alias: str,
    terms_column: str | None,
) -> str:
    if terms_column:
        return f"""
            COALESCE(
                {bill_alias}.due_date,
                CASE
                    WHEN {bill_alias}.issue_date IS NOT NULL
                         AND {supplier_alias}.{terms_column} IS NOT NULL
                    THEN {bill_alias}.issue_date + {supplier_alias}.{terms_column}
                    ELSE NULL
                END
            )
        """
    return f"{bill_alias}.due_date"


def _early_payment_filter_sql(
    *,
    payment_alias: str,
    bill_alias: str,
    supplier_alias: str,
    terms_column: str | None,
    min_days_param: str | None = None,
) -> str:
    """Return a sargable predicate comparing payment_date to bill due boundaries."""
    p = payment_alias
    b = bill_alias
    s = supplier_alias
    if min_days_param is not None:
        due_date_cmp = f"{p}.payment_date <= ({b}.due_date - {min_days_param})"
        terms_cmp = (
            f"{p}.payment_date <= ({b}.issue_date + {s}.{terms_column} - {min_days_param})"
            if terms_column
            else None
        )
    else:
        due_date_cmp = f"{p}.payment_date < {b}.due_date"
        terms_cmp = (
            f"{p}.payment_date < ({b}.issue_date + {s}.{terms_column})"
            if terms_column
            else None
        )

    if terms_column:
        return f"""(
            ({b}.due_date IS NOT NULL AND {due_date_cmp})
            OR (
                {b}.due_date IS NULL
                AND {b}.issue_date IS NOT NULL
                AND {s}.{terms_column} IS NOT NULL
                AND {terms_cmp}
            )
        )"""
    return f"({b}.due_date IS NOT NULL AND {due_date_cmp})"


def _build_query(
    *,
    layout: ApLedgerLayout,
    payment_layout: ApPaymentLayout,
    supplier_mode: SupplierFilterMode,
    filter_bill_id: bool,
    filter_min_days_early: bool,
    filter_early_only: bool,
    filter_lookback: bool,
) -> text:
    p = _PAYMENT_ALIAS
    b = _BILL_ALIAS
    s = _SUPPLIER_ALIAS

    supplier_filter = supplier_filter_clause(f"{p}.supplier_id", mode=supplier_mode)
    contractual_due = _contractual_due_expr(
        bill_alias=b,
        supplier_alias=s,
        terms_column=layout.payment_terms_column,
    )

    bill_time_filter = f"{b}.issue_date <= :as_of_date"
    payment_time_filter = "TRUE"

    filters = [
        f"{p}.payment_date <= :as_of_date",
        bill_time_filter,
        payment_time_filter,
    ]
    if filter_bill_id:
        filters.append(f"{p}.bill_id = :bill_id")
    if filter_lookback:
        filters.append(f"{p}.payment_date >= :lookback_start")
    if filter_min_days_early:
        filters.append(
            _early_payment_filter_sql(
                payment_alias=p,
                bill_alias=b,
                supplier_alias=s,
                terms_column=layout.payment_terms_column,
                min_days_param=":min_days_early",
            )
        )
    elif filter_early_only:
        filters.append(
            _early_payment_filter_sql(
                payment_alias=p,
                bill_alias=b,
                supplier_alias=s,
                terms_column=layout.payment_terms_column,
            )
        )

    category_select = (
        f"{s}.{layout.category_column} AS category"
        if layout.category_column
        else "NULL AS category"
    )
    terms_select = (
        f"{s}.{layout.payment_terms_column} AS payment_terms_days"
        if layout.payment_terms_column
        else "NULL AS payment_terms_days"
    )

    join_clause = layout.format_join(bill_alias=b, supplier_alias=s)
    where_clause = " AND ".join(filters)

    query = text(
        f"""
        SELECT
            {payment_layout.payment_id_expr} AS payment_id,
            {p}.bill_id,
            {p}.supplier_id,
            {s}.{layout.supplier_name} AS supplier_name,
            {category_select},
            {terms_select},
            {p}.payment_date,
            {p}.amount AS amount_gbp,
            {b}.issue_date,
            {b}.due_date AS bill_due_date,
            {contractual_due} AS contractual_due_date,
            GREATEST(0, ({contractual_due} - {p}.payment_date)) AS early_payment_days
        FROM payment_ap {p}
        JOIN bill_ap {b} ON {b}.{layout.bill_pk} = {p}.bill_id
        {join_clause}
        WHERE {where_clause}
        {supplier_filter}
        ORDER BY {p}.payment_date ASC, {p}.amount DESC
        LIMIT :limit
        """
    )
    return bind_supplier_filter(query, mode=supplier_mode)


def _shape_record(row: dict[str, Any]) -> dict[str, Any]:
    payment_date = row.get("payment_date")
    contractual_due = row.get("contractual_due_date")
    early_days = row.get("early_payment_days")
    return {
        "payment_id": str(row.get("payment_id") or ""),
        "bill_id": str(row.get("bill_id") or ""),
        "supplier_id": str(row.get("supplier_id") or ""),
        "supplier_name": row.get("supplier_name"),
        "category": row.get("category"),
        "payment_terms_days": (
            int(row["payment_terms_days"])
            if row.get("payment_terms_days") is not None
            else None
        ),
        "payment_date": serialize_value(payment_date),
        "amount_gbp": float(row.get("amount_gbp") or 0.0),
        "issue_date": serialize_value(row.get("issue_date")),
        "bill_due_date": serialize_value(row.get("bill_due_date")),
        "contractual_due_date": serialize_value(contractual_due),
        "early_payment_days": int(early_days or 0),
        "is_early": int(early_days or 0) > 0,
    }


def _required_tables_present(engine: Engine) -> bool:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not {"payment_ap", "bill_ap", "supplier_master"} <= tables:
        return False
    payment_cols = {col["name"] for col in inspector.get_columns("payment_ap")}
    required = {"supplier_id", "bill_id", "payment_date", "amount"}
    return required <= payment_cols


def make_read_ap_payments_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def _tables_ready() -> bool:
        try:
            resolve_ap_ledger_layout(engine)
        except Exception:
            return False
        return _required_tables_present(engine)

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        if not _tables_ready():
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        layout = resolve_ap_ledger_layout(engine)
        payment_layout = _resolve_ap_payment_layout(engine)
        supplier_mode, supplier_ids = resolve_supplier_scope(input_payload)
        lookback_days = input_payload.get("lookback_days")
        min_days_early = input_payload.get("min_days_early")
        early_only = input_payload.get("early_only", True)
        bill_id = input_payload.get("bill_id")

        query = _build_query(
            layout=layout,
            payment_layout=payment_layout,
            supplier_mode=supplier_mode,
            filter_bill_id=bill_id is not None,
            filter_min_days_early=min_days_early is not None,
            filter_early_only=bool(early_only) and min_days_early is None,
            filter_lookback=lookback_days is not None,
        )

        as_of_day = as_of_date(as_of)
        params: dict[str, Any] = {
            "as_of_date": as_of_day,
            "limit": enrichment_limit(
                input_payload.get("limit"),
                customer_count=len(supplier_ids),
            ),
        }
        if supplier_mode == "one":
            params["supplier_id"] = supplier_ids[0]
        elif supplier_mode == "many":
            params["supplier_ids"] = supplier_ids
        if bill_id is not None:
            params["bill_id"] = bill_id
        if min_days_early is not None:
            params["min_days_early"] = int(min_days_early)
        if lookback_days is not None:
            params["lookback_start"] = as_of_day - timedelta(days=int(lookback_days))

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [_shape_record(dict(row)) for row in rows]
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
