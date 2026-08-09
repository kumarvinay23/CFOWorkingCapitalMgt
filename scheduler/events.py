"""Domain event inbox for event-driven agent dispatch (Phase 22 / 27)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
)
from cfo_agent.scheduler.constants import (
    CASH_FORECAST_EVENT_MATERIALITY_GBP,
    CFO_NARRATIVE_EVENT_MATERIALITY_GBP,
)

_PAYABLES_AGENT_ID = PAYABLES_AGENT_ID
_RECEIVABLES_AGENT_ID = RECEIVABLES_AGENT_ID
_BILLING_LEAKAGE_AGENT_ID = BILLING_LEAKAGE_AGENT_ID
_CASH_FORECAST_AGENT_ID = CASH_FORECAST_AGENT_ID
_CONTRACT_TERMS_AGENT_ID = CONTRACT_TERMS_AGENT_ID
_CFO_NARRATIVE_AGENT_ID = CFO_NARRATIVE_AGENT_ID

SUPPORTED_RECEIVABLES_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "invoice.status_changed",
        "payment.received",
        "dispute.created",
    }
)

SUPPORTED_PAYABLES_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "ap.bill.approved",
        "supplier.terms_changed",
    }
)

SUPPORTED_CASH_FORECAST_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "bank.balance.updated",
        "invoice.issued",
        "payment.received",
        "tax.calendar.updated",
    }
)

SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "contract.updated",
        "rate_card.updated",
        "invoice.billing_updated",
    }
)

SUPPORTED_CONTRACT_TERMS_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "contract.updated",
        "contract.document_ingested",
        "erp.terms_changed",
    }
)

SUPPORTED_CFO_NARRATIVE_EVENT_TYPES: frozenset[str] = frozenset(
    {"opportunity.approved", "opportunity.completed"}
)

SUPPORTED_EVENT_TYPES_BY_AGENT: dict[str, frozenset[str]] = {
    _RECEIVABLES_AGENT_ID: SUPPORTED_RECEIVABLES_EVENT_TYPES,
    _PAYABLES_AGENT_ID: SUPPORTED_PAYABLES_EVENT_TYPES,
    _CASH_FORECAST_AGENT_ID: SUPPORTED_CASH_FORECAST_EVENT_TYPES,
    _BILLING_LEAKAGE_AGENT_ID: SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES,
    _CONTRACT_TERMS_AGENT_ID: SUPPORTED_CONTRACT_TERMS_EVENT_TYPES,
    _CFO_NARRATIVE_AGENT_ID: SUPPORTED_CFO_NARRATIVE_EVENT_TYPES,
}

_INSERT_EVENT = text(
    """
    INSERT INTO agent_event_inbox (
        event_id,
        agent_id,
        event_type,
        payload,
        status
    ) VALUES (
        :event_id,
        :agent_id,
        :event_type,
        CAST(:payload AS JSONB),
        'pending'
    )
    RETURNING event_id, received_at
    """
)

_SELECT_PENDING = text(
    """
    SELECT event_id, agent_id, event_type, payload, received_at
    FROM agent_event_inbox
    WHERE agent_id = :agent_id
      AND status = 'pending'
    ORDER BY received_at ASC, event_id
    LIMIT :limit
    FOR UPDATE SKIP LOCKED
    """
)

_MARK_PROCESSED = text(
    """
    UPDATE agent_event_inbox
    SET status = :status,
        run_id = :run_id,
        processed_at = :processed_at
    WHERE event_id = :event_id
    """
)

_CASH_FORECAST_MATERIALITY_EVENT_TYPES = frozenset(
    {
        "invoice.issued",
        "payment.received",
    }
)


def event_payload_amount_gbp(payload: dict[str, Any]) -> float | None:
    """Extract a monetary amount from a domain-event payload."""
    for key in (
        "amount_gbp",
        "amount",
        "invoice_amount_gbp",
        "payment_amount_gbp",
        "outstanding_gbp",
        "estimated_cash_impact_gbp",
        "realised_impact_gbp",
        "forecast_impact_gbp",
    ):
        raw = payload.get(key)
        if raw is None:
            continue
        return float(raw)
    return None


def cash_forecast_event_meets_materiality(
    event_type: str,
    payload: dict[str, Any],
    *,
    default_threshold_gbp: float = CASH_FORECAST_EVENT_MATERIALITY_GBP,
) -> bool:
    """Return whether an event should trigger a cash-forecast refresh."""
    if event_type not in _CASH_FORECAST_MATERIALITY_EVENT_TYPES:
        return True
    threshold = float(payload.get("materiality_threshold_gbp") or default_threshold_gbp)
    amount = event_payload_amount_gbp(payload)
    if amount is None:
        return True
    return amount >= threshold


def cfo_narrative_event_meets_materiality(
    event_type: str,
    payload: dict[str, Any],
    *,
    default_threshold_gbp: float = CFO_NARRATIVE_EVENT_MATERIALITY_GBP,
) -> bool:
    """Gate opportunity approvals/completions below the board-pack materiality threshold."""
    if event_type not in SUPPORTED_CFO_NARRATIVE_EVENT_TYPES:
        return True
    threshold = float(
        payload.get("materiality_threshold_gbp") or default_threshold_gbp
    )
    amount = event_payload_amount_gbp(payload)
    return amount is None or abs(amount) >= threshold


def ingest_event(
    engine: Engine,
    *,
    agent_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Enqueue a domain event for scheduler dispatch."""
    allowed = SUPPORTED_EVENT_TYPES_BY_AGENT.get(agent_id)
    if allowed is None or event_type not in allowed:
        raise ValueError(f"Unsupported event_type {event_type!r} for agent {agent_id!r}")

    effective_id = event_id or str(uuid.uuid4())
    with engine.begin() as conn:
        row = (
            conn.execute(
                _INSERT_EVENT,
                {
                    "event_id": effective_id,
                    "agent_id": agent_id,
                    "event_type": event_type,
                    "payload": json.dumps(payload or {}),
                },
            )
            .mappings()
            .one()
        )
    return {
        "event_id": str(row["event_id"]),
        "received_at": row["received_at"],
    }


def fetch_pending_events(
    engine: Engine,
    *,
    agent_id: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Return pending inbox rows for ``agent_id``."""
    with engine.begin() as conn:
        rows = conn.execute(
            _SELECT_PENDING,
            {"agent_id": agent_id, "limit": limit},
        ).mappings()
        return [dict(row) for row in rows]


def mark_event_processed(
    engine: Engine,
    *,
    event_id: str,
    run_id: str,
    status: str = "processed",
) -> None:
    with engine.begin() as conn:
        conn.execute(
            _MARK_PROCESSED,
            {
                "event_id": event_id,
                "run_id": run_id,
                "status": status,
                "processed_at": datetime.now(UTC),
            },
        )
