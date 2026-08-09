"""Shared helpers for read-tool handlers."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import bindparam, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput

CustomerFilterMode = Literal["none", "one", "many"]
SupplierFilterMode = Literal["none", "one", "many"]
EntitySegmentFilterMode = Literal["none", "one", "many"]


def resolve_as_of(input_payload: ToolInput, ctx: ExecutionContext) -> datetime:
    """Return the effective as-of timestamp for a tool call."""
    raw = input_payload.get("as_of")
    if raw is None:
        return ctx.as_of
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            raise ValueError("as_of must be timezone-aware when provided as datetime")
        return raw
    if isinstance(raw, str):
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("as_of must be timezone-aware (e.g. UTC)")
        return parsed
    raise ValueError("as_of must be an ISO-8601 string or datetime")


def as_of_date(as_of: datetime) -> date:
    return as_of.date()


def clamp_limit(raw: Any, *, default: int = 500, maximum: int = 5000) -> int:
    if raw is None:
        return default
    return max(1, min(int(raw), maximum))


def serialize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        if (
            value.hour == 0
            and value.minute == 0
            and value.second == 0
            and value.microsecond == 0
        ):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {key: serialize_value(val) for key, val in row.items()}


def build_metadata(tool_id: str, as_of: datetime, record_count: int) -> dict[str, Any]:
    return {
        "tool_id": tool_id,
        "as_of": as_of.isoformat(),
        "record_count": record_count,
    }


def resolve_supplier_scope(input_payload: ToolInput) -> tuple[SupplierFilterMode, list[str]]:
    """Resolve ``supplier_id`` / ``supplier_ids`` into a filter mode and ID list."""
    raw_ids = input_payload.get("supplier_ids")
    if raw_ids is not None:
        if not isinstance(raw_ids, list):
            raise ValueError("supplier_ids must be an array of strings")
        ids = [str(supplier_id) for supplier_id in raw_ids if supplier_id]
        if ids:
            return "many", ids
    supplier_id = input_payload.get("supplier_id")
    if supplier_id is not None:
        return "one", [str(supplier_id)]
    return "none", []


def supplier_filter_clause(column: str, *, mode: SupplierFilterMode) -> str:
    """Return an AND-clause restricting rows to the requested supplier scope."""
    if mode == "one":
        return f"AND {column} = :supplier_id"
    if mode == "many":
        return f"AND {column} IN :supplier_ids"
    return ""


def bind_supplier_filter(query: text, *, mode: SupplierFilterMode) -> text:
    """Bind expanding parameters when filtering by ``supplier_ids``."""
    if mode == "many":
        return query.bindparams(bindparam("supplier_ids", expanding=True))
    return query


def resolve_customer_scope(input_payload: ToolInput) -> tuple[CustomerFilterMode, list[str]]:
    """Resolve ``customer_id`` / ``customer_ids`` into a filter mode and ID list."""
    raw_ids = input_payload.get("customer_ids")
    if raw_ids is not None:
        if not isinstance(raw_ids, list):
            raise ValueError("customer_ids must be an array of strings")
        ids = [str(customer_id) for customer_id in raw_ids if customer_id]
        if ids:
            return "many", ids
    customer_id = input_payload.get("customer_id")
    if customer_id is not None:
        return "one", [str(customer_id)]
    return "none", []


def customer_filter_clause(column: str, *, mode: CustomerFilterMode) -> str:
    """Return an AND-clause restricting rows to the requested customer scope."""
    if mode == "one":
        return f"AND {column} = :customer_id"
    if mode == "many":
        return f"AND {column} IN :customer_ids"
    return ""


def bind_customer_filter(query: text, *, mode: CustomerFilterMode) -> text:
    """Bind expanding parameters when filtering by ``customer_ids``."""
    if mode == "many":
        return query.bindparams(bindparam("customer_ids", expanding=True))
    return query


def resolve_entity_segment_scope(
    input_payload: ToolInput,
) -> tuple[EntitySegmentFilterMode, list[str]]:
    """Resolve ``entities`` / ``segment`` into a segment-column filter scope."""
    raw_entities = input_payload.get("entities")
    if raw_entities is not None:
        if not isinstance(raw_entities, list):
            raise ValueError("entities must be an array of strings")
        segments = [str(item) for item in raw_entities if item]
        if segments:
            return ("one", segments) if len(segments) == 1 else ("many", segments)
    segment = input_payload.get("segment")
    if segment is not None:
        return "one", [str(segment)]
    return "none", []


def entity_segment_filter_clause(
    column: str,
    *,
    mode: EntitySegmentFilterMode,
) -> str:
    """Return a WHERE predicate restricting rows to the requested segment scope."""
    if mode == "one":
        return f"{column} = :entity_segment"
    if mode == "many":
        return f"{column} IN :entity_segments"
    return ""


def bind_entity_segment_filter(query: text, *, mode: EntitySegmentFilterMode) -> text:
    """Bind expanding parameters when filtering by multiple entity segments."""
    if mode == "many":
        return query.bindparams(bindparam("entity_segments", expanding=True))
    return query


def enrichment_limit(raw_limit: Any, *, customer_count: int) -> int:
    """Size a read-tool limit so a targeted customer set is not truncated."""
    if customer_count <= 0:
        return clamp_limit(raw_limit)
    return max(customer_count, clamp_limit(raw_limit, default=customer_count))


def resolve_calendar_date(
    input_payload: ToolInput,
    key: str,
    *,
    default: date | None = None,
) -> date | None:
    """Parse an optional ISO date field from a tool input payload."""
    raw = input_payload.get(key)
    if raw is None:
        return default
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str):
        return date.fromisoformat(raw)
    raise ValueError(f"{key} must be an ISO date string")


def resolve_horizon_dates(
    input_payload: ToolInput,
    as_of: datetime,
    *,
    default_horizon_days: int = 91,
) -> tuple[date, date]:
    """Return inclusive ``date_start`` / ``date_end`` for calendar reads."""
    as_of_day = as_of_date(as_of)
    start = resolve_calendar_date(input_payload, "date_start", default=as_of_day)
    end = resolve_calendar_date(
        input_payload,
        "date_end",
        default=as_of_day + timedelta(days=default_horizon_days),
    )
    if start is None or end is None:
        raise ValueError("date_start and date_end must resolve to calendar dates")
    if start > end:
        raise ValueError("date_start must be on or before date_end")
    return start, end


def calendar_created_at_filter(engine, table: str, alias: str) -> str:
    """Temporal isolation for insert-only calendar feeds."""
    from sqlalchemy import inspect

    if not inspect(engine).has_table(table):
        return "TRUE"
    columns = {column["name"] for column in inspect(engine).get_columns(table)}
    if "created_at" in columns:
        return f"{alias}.created_at <= :as_of"
    return "TRUE"


def apply_read_data_access(records, ctx: ExecutionContext, **kwargs):
    """Delegate to Phase 23 identity RBAC helpers."""
    from cfo_agent.identity.rbac import apply_read_data_access as _apply

    return _apply(records, ctx, **kwargs)


def ageing_bucket_expr(*, ledger_alias: str, as_of_param: str = ":as_of_date") -> str:
    """CASE expression projecting ledger ageing bucket labels."""
    alias = ledger_alias
    return f"""
        CASE
            WHEN {alias}.due_date IS NULL OR {alias}.due_date >= {as_of_param} THEN 'current'
            WHEN ({as_of_param} - {alias}.due_date) <= 30 THEN '1-30'
            WHEN ({as_of_param} - {alias}.due_date) <= 60 THEN '31-60'
            WHEN ({as_of_param} - {alias}.due_date) <= 90 THEN '61-90'
            ELSE '90+'
        END
    """


def ageing_bucket_filter_clause(
    *,
    ledger_alias: str,
    bucket: str,
    as_of_day: date,
) -> tuple[str, dict[str, date]]:
    """Return a sargable due_date predicate and any extra bound date params."""
    from datetime import timedelta

    alias = ledger_alias
    if bucket == "current":
        return f"({alias}.due_date IS NULL OR {alias}.due_date >= :as_of_date)", {}
    if bucket == "1-30":
        return (
            f"({alias}.due_date >= :ageing_lower AND {alias}.due_date < :as_of_date)",
            {"ageing_lower": as_of_day - timedelta(days=30)},
        )
    if bucket == "31-60":
        return (
            f"({alias}.due_date >= :ageing_lower AND {alias}.due_date < :ageing_upper)",
            {
                "ageing_lower": as_of_day - timedelta(days=60),
                "ageing_upper": as_of_day - timedelta(days=30),
            },
        )
    if bucket == "61-90":
        return (
            f"({alias}.due_date >= :ageing_lower AND {alias}.due_date < :ageing_upper)",
            {
                "ageing_lower": as_of_day - timedelta(days=90),
                "ageing_upper": as_of_day - timedelta(days=60),
            },
        )
    if bucket == "90+":
        return (
            f"({alias}.due_date < :ageing_upper)",
            {"ageing_upper": as_of_day - timedelta(days=90)},
        )
    raise ValueError(f"Unsupported ageing_bucket: {bucket}")
