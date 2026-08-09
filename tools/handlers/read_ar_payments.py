"""read_ar_payments — per-customer AR payment-behaviour aggregates.

Summarises historical ``payment_ar`` rows into behavioural signals the
receivables agent uses for ranking, collection-likelihood and confidence:

- ``avg_days_late`` — mean ``payment_date - due_date`` across matched invoices
  (negative means the customer typically pays early)
- ``on_time_rate`` — share of matched payments made on or before the due date
- ``payments_count`` / ``total_paid_gbp`` / ``last_payment_date``

Due dates come from ``invoice_ar`` matched on ``invoice_number`` (de-duplicated
to avoid fan-out). The tool degrades to an empty result set when the underlying
tables are unavailable, so callers can treat behaviour as optional enrichment.
"""

from __future__ import annotations

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    CustomerFilterMode,
    as_of_date,
    bind_customer_filter,
    build_metadata,
    customer_filter_clause,
    enrichment_limit,
    resolve_as_of,
    resolve_customer_scope,
)

_TOOL_ID = "read_ar_payments"


def _build_query(*, mode: CustomerFilterMode) -> text:
    customer_filter = customer_filter_clause("p.customer_id", mode=mode)
    query = text(
        f"""
        SELECT
            p.customer_id AS customer_id,
            COUNT(*) AS payments_count,
            COALESCE(SUM(p.amount), 0) AS total_paid_gbp,
            MAX(p.payment_date) AS last_payment_date,
            AVG(
                CASE WHEN i.due_date IS NOT NULL
                     THEN (p.payment_date - i.due_date) END
            ) AS avg_days_late,
            SUM(CASE WHEN i.due_date IS NOT NULL THEN 1 ELSE 0 END)
                AS matched_invoice_count,
            SUM(
                CASE WHEN i.due_date IS NOT NULL AND p.payment_date <= i.due_date
                     THEN 1 ELSE 0 END
            ) AS on_time_count
        FROM payment_ar p
        LEFT JOIN (
            SELECT invoice_number, MIN(due_date) AS due_date
            FROM invoice_ar
            WHERE invoice_number IS NOT NULL
              -- Temporal isolation: only invoices known at the run's as-of time,
              -- so back-dated runs cannot pull due dates created in the future.
              AND created_at <= :as_of
            GROUP BY invoice_number
        ) i ON i.invoice_number = p.invoice_number
        WHERE p.payment_date <= :as_of_date
        {customer_filter}
        GROUP BY p.customer_id
        ORDER BY total_paid_gbp DESC
        LIMIT :limit
        """
    )
    return bind_customer_filter(query, mode=mode)


def _shape_record(row: dict) -> dict:
    matched = int(row.get("matched_invoice_count") or 0)
    on_time = int(row.get("on_time_count") or 0)
    avg_days_late = row.get("avg_days_late")
    last_payment = row.get("last_payment_date")
    return {
        "customer_id": str(row["customer_id"]),
        "payments_count": int(row.get("payments_count") or 0),
        "total_paid_gbp": float(row.get("total_paid_gbp") or 0.0),
        "last_payment_date": (
            last_payment.isoformat() if last_payment is not None else None
        ),
        "avg_days_late": (
            round(float(avg_days_late), 2) if avg_days_late is not None else None
        ),
        "on_time_rate": (round(on_time / matched, 4) if matched > 0 else None),
        "matched_invoice_count": matched,
    }


def _required_tables_present(engine: Engine) -> bool:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not {"payment_ar", "invoice_ar"} <= tables:
        return False
    payment_cols = {col["name"] for col in inspector.get_columns("payment_ar")}
    return {"customer_id", "invoice_number", "payment_date", "amount"} <= payment_cols


def make_read_ar_payments_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine.

    Table presence is latched: we keep re-checking the catalog while the tables
    are missing (so a cold-start where this handler is registered before
    migrations finish self-heals), then stop checking once they appear — avoiding
    a catalog round-trip on every call in the steady state.
    """
    state = {"ready": False}

    def _tables_ready() -> bool:
        if state["ready"]:
            return True
        state["ready"] = _required_tables_present(engine)
        return state["ready"]

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        if not _tables_ready():
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        mode, customer_ids = resolve_customer_scope(input_payload)
        query = _build_query(mode=mode)
        params: dict = {
            "as_of": as_of,
            "as_of_date": as_of_date(as_of),
            "limit": enrichment_limit(
                input_payload.get("limit"),
                customer_count=len(customer_ids),
            ),
        }
        if mode == "one":
            params["customer_id"] = customer_ids[0]
        elif mode == "many":
            params["customer_ids"] = customer_ids

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [_shape_record(dict(row)) for row in rows]
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
