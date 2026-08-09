"""get_credit_signal — latest external credit signal per customer.

Exposes the most recent credit observation for each customer from the
``credit_signal`` feed so the receivables agent can flag deteriorating credit
(spec: rank/route by *credit signal*, surface ``credit_risk`` opportunities).

The physical table ships in two layouts; this handler reads whichever is live:

- generic feed model — ``signal_type`` / ``signal_score`` / ``signal_source`` /
  ``signal_date`` (current deployment)
- canonical model — ``score_band`` / ``score`` / ``trend`` / ``observed_at``

Both are normalised to the registry output (``score_band``, ``score``, ``trend``,
``observed_at``) plus a derived ``deteriorating`` flag. With ``customer_id`` it
returns that customer's latest signal; without it, the latest signal for every
customer (so the agent can scan for credit risk). Temporal isolation matches the
other reads (only signals known at the run's as-of time). Degrades to an empty
result set when the table is unavailable, so credit data is optional enrichment.

**Layout note — ``signal_source`` vs ``trend``:** on the generic feed model the
``signal_source`` column name suggests a data-provider origin (e.g. Experian),
but the ingest mapping stores the *trend direction* there (``stable`` /
``watch`` / ``deteriorating``). We surface it as ``trend`` in the output shape.
When only the generic layout is present, text-based deteriorating detection
therefore depends on those trend labels being present in ``signal_source``; if the
column ever holds a provider name instead, ``deteriorating`` falls back to the
numeric ``_SCORE_FLOOR`` check only.
"""

from __future__ import annotations

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    CustomerFilterMode,
    apply_read_data_access,
    as_of_date,
    bind_customer_filter,
    build_metadata,
    customer_filter_clause,
    enrichment_limit,
    resolve_as_of,
    resolve_customer_scope,
)

_TOOL_ID = "get_credit_signal"

#: Trend label (any layout) that marks an actively deteriorating customer.
_DETERIORATING = "deteriorating"
#: Credit score (0-100) below which a customer is treated as high credit risk
#: even if the trend label is not explicitly "deteriorating".
_SCORE_FLOOR = 50.0

#: Candidate physical column names, newest layout first.
_DATE_CANDIDATES = ("signal_date", "observed_at")
_BAND_CANDIDATES = ("signal_type", "score_band")
_SCORE_CANDIDATES = ("signal_score", "score")
# Generic layout stores trend direction in ``signal_source`` (see module docstring).
_TREND_CANDIDATES = ("signal_source", "trend")


def _pick(columns: set[str], candidates: tuple[str, ...]) -> str | None:
    for name in candidates:
        if name in columns:
            return name
    return None


def _resolve_layout(engine: Engine) -> dict[str, str] | None:
    """Return resolved column names, or None if the table can't be queried."""
    inspector = inspect(engine)
    if "credit_signal" not in set(inspector.get_table_names()):
        return None
    columns = {col["name"] for col in inspector.get_columns("credit_signal")}
    date_col = _pick(columns, _DATE_CANDIDATES)
    band_col = _pick(columns, _BAND_CANDIDATES)
    if "customer_id" not in columns or date_col is None or band_col is None:
        return None
    return {
        "date": date_col,
        "band": band_col,
        "score": _pick(columns, _SCORE_CANDIDATES) or "NULL",
        "trend": _pick(columns, _TREND_CANDIDATES) or "NULL",
        "has_created_at": "created_at" in columns,
    }


def _build_query(layout: dict[str, str], *, mode: CustomerFilterMode) -> text:
    date_col = layout["date"]
    created_filter = "AND created_at <= :as_of" if layout["has_created_at"] else ""
    window_order = f"{date_col} DESC"
    if layout["has_created_at"]:
        window_order += ", created_at DESC"
    customer_filter = customer_filter_clause("customer_id", mode=mode)
    query = text(
        f"""
        WITH ranked_signals AS (
            SELECT
                customer_id,
                {date_col} AS observed_at,
                {layout["band"]} AS score_band,
                {layout["score"]} AS score,
                {layout["trend"]} AS trend,
                ROW_NUMBER() OVER (
                    PARTITION BY customer_id
                    ORDER BY {window_order}
                ) AS rn
            FROM credit_signal
            WHERE {date_col} <= :as_of_date
            {created_filter}
            {customer_filter}
        )
        SELECT customer_id, observed_at, score_band, score, trend
        FROM ranked_signals
        WHERE rn = 1
        ORDER BY observed_at DESC, customer_id ASC
        LIMIT :limit
        """
    )
    return bind_customer_filter(query, mode=mode)


def _shape_record(row: dict) -> dict:
    observed = row.get("observed_at")
    score = row.get("score")
    trend = row.get("trend")
    trend_label = str(trend).lower() if trend is not None else None
    score_value = float(score) if score is not None else None
    deteriorating = trend_label == _DETERIORATING or (
        score_value is not None and score_value < _SCORE_FLOOR
    )
    return {
        "customer_id": str(row["customer_id"]),
        "observed_at": observed.isoformat() if observed is not None else None,
        "score_band": str(row["score_band"]) if row.get("score_band") is not None else None,
        "score": score_value,
        "trend": str(trend) if trend is not None else None,
        "deteriorating": deteriorating,
    }


def make_get_credit_signal_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine.

    The resolved table layout is latched once available, mirroring the other AR
    reads: re-checked while the table/columns are missing (cold-start self-heal),
    then cached so the steady state avoids a catalog round-trip per call.
    """
    state: dict[str, dict[str, str] | None] = {"layout": None}

    def _layout() -> dict[str, str] | None:
        if state["layout"] is None:
            state["layout"] = _resolve_layout(engine)
        return state["layout"]

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        layout = _layout()
        if layout is None:
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        mode, customer_ids = resolve_customer_scope(input_payload)
        query = _build_query(layout, mode=mode)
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
        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
