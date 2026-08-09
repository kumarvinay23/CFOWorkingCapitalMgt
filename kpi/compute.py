"""Working-capital KPI computation from canonical ledger tables."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, inspect, text

from cfo_agent.tools.handlers._common import as_of_date
from cfo_agent.tools.handlers._schema import resolve_ar_ledger_layout

SUPPORTED_KPI_IDS: frozenset[str] = frozenset(
    {
        "dso",  # Registry id; computes value-weighted average age of open AR
        "dpo",  # Value-weighted average age of open AP (payables mirror of dso)
        "ageing_pct",
        "total_ar_outstanding_gbp",
        "total_ap_outstanding_gbp",
    }
)

_AGEING_BUCKETS: frozenset[str] = frozenset(
    {"current", "1-30", "31-60", "61-90", "90+"}
)


def _ageing_bucket_expr() -> str:
    return """
        CASE
            WHEN i.due_date IS NULL OR i.due_date >= :as_of_date THEN 'current'
            WHEN (:as_of_date - i.due_date) <= 30 THEN '1-30'
            WHEN (:as_of_date - i.due_date) <= 60 THEN '31-60'
            WHEN (:as_of_date - i.due_date) <= 90 THEN '61-90'
            ELSE '90+'
        END
    """


@dataclass(frozen=True)
class KpiResult:
    kpi_id: str
    value: float
    unit: str
    details: dict[str, Any]


@dataclass(frozen=True)
class ApTableLayout:
    outstanding: str
    has_created_at: bool
    has_issue_date: bool = False


# Key by the engine object (not str(engine.url)): distinct engines can share a
# URL (e.g. ``sqlite:///:memory:`` or reconfigured test handles) yet reference
# structurally different schemas. A WeakKeyDictionary avoids pinning engines alive.
_ap_layout_cache: "WeakKeyDictionary[Engine, ApTableLayout]" = WeakKeyDictionary()


def _load_ap_layout(engine: Engine) -> ApTableLayout:
    inspector = inspect(engine)
    if not inspector.has_table("bill_ap"):
        raise ValueError("bill_ap table is not available for AP KPI computation")

    columns = {column["name"] for column in inspector.get_columns("bill_ap")}
    if "outstanding_amount" in columns:
        outstanding = "outstanding_amount"
    elif "outstanding" in columns:
        outstanding = "outstanding"
    else:
        raise ValueError("bill_ap table has no recognized outstanding column layout")

    return ApTableLayout(
        outstanding=outstanding,
        has_created_at="created_at" in columns,
        has_issue_date="issue_date" in columns,
    )


def _resolve_ap_layout(engine: Engine) -> ApTableLayout:
    """Return cached AP layout metadata for ``engine``."""
    cached = _ap_layout_cache.get(engine)
    if cached is not None:
        return cached
    layout = _load_ap_layout(engine)
    _ap_layout_cache[engine] = layout
    return layout


def _build_ar_filters(
    *,
    layout: Any,
    segment: str | None,
    customer_id: str | None,
) -> tuple[list[str], dict[str, Any]]:
    filters = [
        "i.created_at <= :as_of",
        f"i.{layout.outstanding} > 0",
    ]
    params: dict[str, Any] = {}
    if segment is not None:
        filters.append("c.segment = :segment")
        params["segment"] = segment
    if customer_id is not None:
        filters.append(f"c.{layout.customer_pk} = :customer_id")
        params["customer_id"] = customer_id
    return filters, params


def _compute_average_days_outstanding(
    engine: Engine,
    *,
    as_of: datetime,
    segment: str | None,
    customer_id: str | None,
) -> KpiResult:
    """Compute value-weighted average age of open invoices (open-item methodology).

    The registry id remains ``dso`` for compatibility, but this is **not**
    classic Days Sales Outstanding (AR / credit sales × period days).
    """
    layout = resolve_ar_ledger_layout(engine)
    filters, params = _build_ar_filters(
        layout=layout,
        segment=segment,
        customer_id=customer_id,
    )
    where_clause = " AND ".join(filters)
    query = text(
        f"""
        SELECT
            COALESCE(
                SUM((:as_of_date - i.issue_date) * i.{layout.outstanding})
                / NULLIF(SUM(i.{layout.outstanding}), 0),
                0
            ) AS value,
            COALESCE(SUM(i.{layout.outstanding}), 0) AS total_outstanding_gbp,
            COUNT(*) AS invoice_count
        FROM invoice_ar i
        {layout.format_join()}
        WHERE {where_clause}
        """
    )
    bind = {
        "as_of": as_of,
        "as_of_date": as_of_date(as_of),
        **params,
    }
    with engine.connect() as conn:
        row = conn.execute(query, bind).mappings().one()
    return KpiResult(
        kpi_id="dso",
        value=round(float(row["value"]), 4),
        unit="days",
        details={
            "metric_label": "average_days_outstanding",
            "methodology": "value_weighted_average_age_of_open_invoices",
            "total_outstanding_gbp": float(row["total_outstanding_gbp"]),
            "invoice_count": int(row["invoice_count"]),
        },
    )


def _compute_ageing_pct(
    engine: Engine,
    *,
    as_of: datetime,
    ageing_bucket: str,
    segment: str | None,
    customer_id: str | None,
) -> KpiResult:
    if ageing_bucket not in _AGEING_BUCKETS:
        raise ValueError(f"Unsupported ageing_bucket: {ageing_bucket}")

    layout = resolve_ar_ledger_layout(engine)
    filters, params = _build_ar_filters(
        layout=layout,
        segment=segment,
        customer_id=customer_id,
    )
    where_clause = " AND ".join(filters)
    query = text(
        f"""
        WITH classified_ledger AS (
            SELECT
                i.{layout.outstanding} AS invoice_amt,
                ({_ageing_bucket_expr()}) AS bucket_name
            FROM invoice_ar i
            {layout.format_join()}
            WHERE {where_clause}
        )
        SELECT
            COALESCE(
                SUM(CASE WHEN bucket_name = :ageing_bucket THEN invoice_amt ELSE 0 END)
                / NULLIF(SUM(invoice_amt), 0),
                0
            ) AS value,
            COALESCE(SUM(invoice_amt), 0) AS total_outstanding_gbp,
            COALESCE(
                SUM(CASE WHEN bucket_name = :ageing_bucket THEN invoice_amt ELSE 0 END),
                0
            ) AS bucket_outstanding_gbp
        FROM classified_ledger
        """
    )
    bind = {
        "as_of": as_of,
        "as_of_date": as_of_date(as_of),
        "ageing_bucket": ageing_bucket,
        **params,
    }
    with engine.connect() as conn:
        row = conn.execute(query, bind).mappings().one()
    return KpiResult(
        kpi_id="ageing_pct",
        value=round(float(row["value"]), 6),
        unit="ratio",
        details={
            "ageing_bucket": ageing_bucket,
            "bucket_outstanding_gbp": float(row["bucket_outstanding_gbp"]),
            "total_outstanding_gbp": float(row["total_outstanding_gbp"]),
        },
    )


def _compute_total_ar_outstanding_gbp(
    engine: Engine,
    *,
    as_of: datetime,
    segment: str | None,
    customer_id: str | None,
) -> KpiResult:
    layout = resolve_ar_ledger_layout(engine)
    filters, params = _build_ar_filters(
        layout=layout,
        segment=segment,
        customer_id=customer_id,
    )
    where_clause = " AND ".join(filters)
    query = text(
        f"""
        SELECT
            COALESCE(SUM(i.{layout.outstanding}), 0) AS value,
            COUNT(*) AS invoice_count
        FROM invoice_ar i
        {layout.format_join()}
        WHERE {where_clause}
        """
    )
    bind = {
        "as_of": as_of,
        "as_of_date": as_of_date(as_of),
        **params,
    }
    with engine.connect() as conn:
        row = conn.execute(query, bind).mappings().one()
    return KpiResult(
        kpi_id="total_ar_outstanding_gbp",
        value=round(float(row["value"]), 2),
        unit="gbp",
        details={"invoice_count": int(row["invoice_count"])},
    )


def _compute_total_ap_outstanding_gbp(engine: Engine, *, as_of: datetime) -> KpiResult:
    ap_layout = _resolve_ap_layout(engine)

    if ap_layout.has_created_at:
        time_filter = "b.created_at <= :as_of"
        bind: dict[str, Any] = {"as_of": as_of}
    else:
        time_filter = "b.issue_date <= :as_of_date"
        bind = {"as_of_date": as_of_date(as_of)}

    query = text(
        f"""
        SELECT
            COALESCE(SUM(b.{ap_layout.outstanding}), 0) AS value,
            COUNT(*) AS bill_count
        FROM bill_ap b
        WHERE {time_filter}
          AND b.{ap_layout.outstanding} > 0
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, bind).mappings().one()
    return KpiResult(
        kpi_id="total_ap_outstanding_gbp",
        value=round(float(row["value"]), 2),
        unit="gbp",
        details={"bill_count": int(row["bill_count"])},
    )


def _compute_average_days_payable(engine: Engine, *, as_of: datetime) -> KpiResult:
    """Value-weighted average age of open AP bills (payables mirror of ``dso``).

    Not classic Days Payable Outstanding (AP / COGS × period days) — the metrics
    service has no COGS feed. This is the open-item average age, which the scenario
    engine pairs with the AP balance to derive an average daily AP run-off.
    """
    ap_layout = _resolve_ap_layout(engine)
    if not ap_layout.has_issue_date:
        raise ValueError("bill_ap has no issue_date column for DPO computation")

    if ap_layout.has_created_at:
        time_filter = "b.created_at <= :as_of"
    else:
        time_filter = "b.issue_date <= :as_of_date"

    query = text(
        f"""
        SELECT
            COALESCE(
                SUM((:as_of_date - b.issue_date) * b.{ap_layout.outstanding})
                / NULLIF(SUM(b.{ap_layout.outstanding}), 0),
                0
            ) AS value,
            COALESCE(SUM(b.{ap_layout.outstanding}), 0) AS total_outstanding_gbp,
            COUNT(*) AS bill_count
        FROM bill_ap b
        WHERE {time_filter}
          AND b.{ap_layout.outstanding} > 0
        """
    )
    bind: dict[str, Any] = {"as_of_date": as_of_date(as_of)}
    if ap_layout.has_created_at:
        bind["as_of"] = as_of
    with engine.connect() as conn:
        row = conn.execute(query, bind).mappings().one()
    return KpiResult(
        kpi_id="dpo",
        value=round(float(row["value"]), 4),
        unit="days",
        details={
            "metric_label": "average_days_payable",
            "methodology": "value_weighted_average_age_of_open_bills",
            "total_outstanding_gbp": float(row["total_outstanding_gbp"]),
            "bill_count": int(row["bill_count"]),
        },
    )


def compute_kpi(
    engine: Engine,
    *,
    kpi_id: str,
    as_of: datetime,
    segment: str | None = None,
    customer_id: str | None = None,
    ageing_bucket: str | None = None,
) -> KpiResult:
    """Compute a single KPI value at ``as_of``."""
    if kpi_id not in SUPPORTED_KPI_IDS:
        raise ValueError(f"Unsupported kpi_id: {kpi_id}")

    if kpi_id == "dso":
        return _compute_average_days_outstanding(
            engine,
            as_of=as_of,
            segment=segment,
            customer_id=customer_id,
        )
    if kpi_id == "ageing_pct":
        bucket = ageing_bucket or "90+"
        return _compute_ageing_pct(
            engine,
            as_of=as_of,
            ageing_bucket=bucket,
            segment=segment,
            customer_id=customer_id,
        )
    if kpi_id == "total_ar_outstanding_gbp":
        return _compute_total_ar_outstanding_gbp(
            engine,
            as_of=as_of,
            segment=segment,
            customer_id=customer_id,
        )
    if kpi_id == "dpo":
        return _compute_average_days_payable(engine, as_of=as_of)
    return _compute_total_ap_outstanding_gbp(engine, as_of=as_of)
