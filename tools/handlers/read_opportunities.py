"""read_opportunities — load opportunity-store rows for narrative synthesis.

Default filter is **approved** opportunities. Optionally includes material
``pending_approval`` / ``under_review`` rows (impact ≥ ``min_cash_impact_gbp``)
so board packs can surface near-term decisions still awaiting sign-off.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Engine, inspect

from cfo_agent.opportunity.migrate import load_opportunity_rows
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import build_metadata, clamp_limit, resolve_as_of
from cfo_agent.workflow.status_map import is_awaiting_approval

_TOOL_ID = "read_opportunities"
_TABLE = "agent_opportunity"

_STATUS_APPROVED = "approved"
_STATUS_PENDING = "pending_approval"
_DEFAULT_MIN_IMPACT_GBP = 25_000.0


def _serialize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _serialize_value(item) for key, item in value.items()}
    return value


def _cash_impact(row: dict[str, Any]) -> float:
    raw = row.get("estimated_cash_impact_gbp")
    try:
        if raw is None or isinstance(raw, bool):
            return 0.0
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _is_pending_material(status: str) -> bool:
    try:
        return is_awaiting_approval(status) or status == _STATUS_PENDING
    except ValueError:
        return status == _STATUS_PENDING


def filter_opportunities_for_narrative(
    rows: list[dict[str, Any]],
    *,
    statuses: list[str] | None = None,
    include_pending_material: bool = True,
    min_cash_impact_gbp: float = _DEFAULT_MIN_IMPACT_GBP,
    agent_id: str | None = None,
    segment: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Apply narrative selection rules (approved + optional material pending).

    Pure function — unit-tested without a database.
    """
    allowed = {str(s).strip().lower() for s in (statuses or [_STATUS_APPROVED]) if s}
    if not allowed:
        allowed = {_STATUS_APPROVED}

    filtered: list[dict[str, Any]] = []
    for row in rows:
        if agent_id and str(row.get("agent_id") or "") != agent_id:
            continue
        if segment and str(row.get("segment") or "") != segment:
            continue
        status = str(row.get("status") or "").strip().lower()
        impact = _cash_impact(row)
        if status in allowed:
            filtered.append(row)
            continue
        if (
            include_pending_material
            and _is_pending_material(status)
            and impact >= min_cash_impact_gbp
        ):
            filtered.append(row)

    # Highest impact first for stable board-pack ordering.
    filtered.sort(key=lambda r: (-_cash_impact(r), str(r.get("opportunity_id") or "")))
    return filtered[: max(0, limit)]


def make_read_opportunities_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        if not inspect(engine).has_table(_TABLE):
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        run_id = input_payload.get("run_id")
        raw_statuses = input_payload.get("statuses")
        statuses: list[str] | None = None
        if isinstance(raw_statuses, list):
            statuses = [str(item) for item in raw_statuses]

        include_pending = input_payload.get("include_pending_material")
        if include_pending is None:
            include_pending = True

        min_impact = input_payload.get("min_cash_impact_gbp")
        if min_impact is None:
            min_impact = _DEFAULT_MIN_IMPACT_GBP

        agent_id = input_payload.get("agent_id")
        segment = input_payload.get("segment")
        limit = clamp_limit(input_payload.get("limit"), default=100, maximum=500)

        rows = load_opportunity_rows(
            engine,
            run_id=str(run_id) if run_id is not None else None,
        )
        selected = filter_opportunities_for_narrative(
            rows,
            statuses=statuses,
            include_pending_material=bool(include_pending),
            min_cash_impact_gbp=float(min_impact),
            agent_id=str(agent_id) if agent_id is not None else None,
            segment=str(segment) if segment is not None else None,
            limit=limit,
        )
        records = [_serialize_value(dict(row)) for row in selected]
        return {
            "records": records,
            "metadata": {
                **build_metadata(_TOOL_ID, as_of, len(records)),
                "statuses": sorted(statuses or [_STATUS_APPROVED]),
                "include_pending_material": bool(include_pending),
                "min_cash_impact_gbp": float(min_impact),
            },
        }

    return handler
