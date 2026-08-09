"""read_ar_disputes — per-customer open AR dispute aggregates.

Surfaces *active* (status='open') disputes from the ``dispute`` case log, joined
to ``invoice_ar`` to attribute each dispute to a customer. The receivables agent
uses this to route disputed clusters to ``dispute_resolution`` rather than pure
collections (spec edge case: "Active dispute → route as dispute-resolution").

Per customer it returns:

- ``open_dispute_count`` — number of open dispute cases
- ``disputed_outstanding_gbp`` — open balance on the disputed invoices
- ``latest_opened_at`` — most recent dispute open date
- ``reasons`` — distinct dispute reasons

Temporal isolation mirrors the other AR reads: only disputes/invoices known at
the run's as-of time are considered. Degrades to an empty result set when the
``dispute`` table is unavailable, so dispute awareness is optional enrichment.
"""

from __future__ import annotations

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    CustomerFilterMode,
    apply_read_data_access,
    bind_customer_filter,
    build_metadata,
    customer_filter_clause,
    enrichment_limit,
    resolve_as_of,
    resolve_customer_scope,
)

_TOOL_ID = "read_ar_disputes"

_REQUIRED_DISPUTE_COLS = {"invoice_id", "status", "opened_at", "reason", "created_at"}
_REQUIRED_INVOICE_COLS = {"invoice_id", "customer_id", "outstanding_amount", "created_at"}


def _build_query(*, mode: CustomerFilterMode) -> text:
    customer_filter = customer_filter_clause("i.customer_id", mode=mode)
    query = text(
        f"""
        SELECT
            i.customer_id AS customer_id,
            COUNT(*) AS open_dispute_count,
            COALESCE(SUM(i.outstanding_amount), 0) AS disputed_outstanding_gbp,
            MAX(d.opened_at) AS latest_opened_at,
            ARRAY_AGG(DISTINCT d.reason) FILTER (WHERE d.reason IS NOT NULL) AS reasons
        FROM dispute d
        JOIN invoice_ar i ON i.invoice_id = d.invoice_id
        WHERE d.status = 'open'
          AND d.created_at <= :as_of
          AND i.created_at <= :as_of
        {customer_filter}
        GROUP BY i.customer_id
        ORDER BY disputed_outstanding_gbp DESC
        LIMIT :limit
        """
    )
    return bind_customer_filter(query, mode=mode)


def _shape_record(row: dict) -> dict:
    latest = row.get("latest_opened_at")
    reasons = row.get("reasons") or []
    return {
        "customer_id": str(row["customer_id"]),
        "open_dispute_count": int(row.get("open_dispute_count") or 0),
        "disputed_outstanding_gbp": float(row.get("disputed_outstanding_gbp") or 0.0),
        "latest_opened_at": latest.isoformat() if latest is not None else None,
        "reasons": [str(reason) for reason in reasons],
    }


def _required_tables_present(engine: Engine) -> bool:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not {"dispute", "invoice_ar"} <= tables:
        return False
    dispute_cols = {col["name"] for col in inspector.get_columns("dispute")}
    invoice_cols = {col["name"] for col in inspector.get_columns("invoice_ar")}
    return (
        _REQUIRED_DISPUTE_COLS <= dispute_cols
        and _REQUIRED_INVOICE_COLS <= invoice_cols
    )


def make_read_ar_disputes_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine.

    Table presence is latched: re-checked while missing (cold-start self-heal),
    then cached once present to avoid a catalog round-trip on every call.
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
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
