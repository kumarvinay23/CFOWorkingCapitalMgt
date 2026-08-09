"""Stage-8 narrative / board-pack close-the-loop hook (Phase 39g).

Enqueues ``opportunity.completed`` for the CFO Narrative Agent after impact
verification passes. Soft-fails when the event inbox is unavailable so the
Kanban card can still complete (Completed + warning) rather than blocking.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Mapping

from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.agent.registry import CFO_NARRATIVE_AGENT_ID
from cfo_agent.scheduler.events import ingest_event

logger = logging.getLogger(__name__)

__all__ = [
    "OPPORTUNITY_COMPLETED_EVENT",
    "enqueue_opportunity_completed",
]

OPPORTUNITY_COMPLETED_EVENT = "opportunity.completed"

_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError, ValueError)


def enqueue_opportunity_completed(
    engine: Engine,
    *,
    opportunity_id: str,
    row: Mapping[str, Any],
    actor_id: str,
    realised_impact_gbp: float | None = None,
    forecast_impact_gbp: float | None = None,
    impact_verification_pct: float | None = None,
    display_id: str | None = None,
) -> dict[str, Any]:
    """Enqueue a narrative refresh event for a newly completed opportunity.

    Returns ``{"enqueued": True, "event_id": ...}`` on success, or
    ``{"enqueued": False, "warning": ...}`` on soft-fail.
    """
    # Explicit None checks preserve verified zero impact (0.0 is falsy in `or`).
    amount = realised_impact_gbp
    if amount is None:
        for field in (
            "realised_impact_gbp",
            "estimated_cash_impact_gbp",
            "forecast_impact_gbp",
        ):
            parsed = _float(row.get(field))
            if parsed is not None:
                amount = parsed
                break
        if amount is None:
            amount = 0.0

    payload = {
        "opportunity_id": str(opportunity_id),
        "display_id": display_id or row.get("display_id"),
        "title": row.get("title"),
        "segment": row.get("segment"),
        "estimated_cash_impact_gbp": _float(row.get("estimated_cash_impact_gbp")),
        "realised_impact_gbp": realised_impact_gbp
        if realised_impact_gbp is not None
        else _float(row.get("realised_impact_gbp")),
        "forecast_impact_gbp": forecast_impact_gbp
        if forecast_impact_gbp is not None
        else _float(row.get("forecast_impact_gbp")),
        "impact_verification_pct": impact_verification_pct,
        "amount_gbp": amount,
        "source_agent_id": row.get("source_agent_id") or row.get("agent_id"),
        "source_run_id": row.get("run_id") or row.get("parent_run_id"),
        "completed_by": actor_id,
        "completed_at": datetime.now(UTC).isoformat(),
        "workflow_stage": 8,
    }

    try:
        result = ingest_event(
            engine,
            agent_id=CFO_NARRATIVE_AGENT_ID,
            event_type=OPPORTUNITY_COMPLETED_EVENT,
            payload=payload,
        )
    except _DB_ERRORS as exc:
        logger.warning(
            "Narrative enqueue soft-failed for %s: %s",
            opportunity_id,
            exc,
        )
        return {
            "enqueued": False,
            "event_id": None,
            "warning": f"narrative_unavailable:{exc.__class__.__name__}",
        }
    except Exception as exc:  # pragma: no cover — unexpected soft-fail
        logger.exception("Narrative enqueue failed for %s", opportunity_id)
        return {
            "enqueued": False,
            "event_id": None,
            "warning": f"narrative_error:{exc.__class__.__name__}",
        }

    return {
        "enqueued": True,
        "event_id": result.get("event_id"),
        "warning": None,
    }


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
