"""get_kpi — compute working-capital KPIs from ledger tables."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine

from cfo_agent.kpi.compute import compute_kpi
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import build_metadata, resolve_as_of

_TOOL_ID = "get_kpi"

_FILTERS_SUPPORTED_BY_KPI: dict[str, bool] = {
    "dso": True,
    "dpo": False,
    "ageing_pct": True,
    "total_ar_outstanding_gbp": True,
    "total_ap_outstanding_gbp": False,
}


def make_get_kpi_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine with runtime parameter guards."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        kpi_id = input_payload["kpi_id"]
        as_of = resolve_as_of(input_payload, ctx)

        raw_segment = input_payload.get("segment")
        raw_customer_id = input_payload.get("customer_id")
        ageing_bucket = input_payload.get("ageing_bucket")

        supports_dimensions = _FILTERS_SUPPORTED_BY_KPI.get(kpi_id, False)
        segment = raw_segment if supports_dimensions else None
        customer_id = raw_customer_id if supports_dimensions else None

        result = compute_kpi(
            engine,
            kpi_id=kpi_id,
            as_of=as_of,
            segment=segment,
            customer_id=customer_id,
            ageing_bucket=ageing_bucket,
        )

        computed_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        metadata: dict[str, Any] = {
            **build_metadata(_TOOL_ID, as_of, 1),
            "computed_at": computed_at,
            **result.details,
        }

        if segment is not None:
            metadata["segment"] = segment
        if customer_id is not None:
            metadata["customer_id"] = customer_id

        if (raw_segment or raw_customer_id) and not supports_dimensions:
            metadata["runtime_warning"] = (
                f"Filters [segment, customer_id] were ignored because {kpi_id} "
                "only supports global organizational aggregation."
            )

        return {
            "kpi_id": result.kpi_id,
            "value": result.value,
            "unit": result.unit,
            "metadata": metadata,
        }

    return handler
