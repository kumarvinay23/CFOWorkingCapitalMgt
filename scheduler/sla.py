"""SLA targets for scheduled and event-driven agent runs (Phase 22 / 27)."""

from __future__ import annotations

from datetime import UTC, datetime

from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    PAYABLES_AGENT_ID,
)
from cfo_agent.scheduler.constants import (
    BILLING_LEAKAGE_DAILY_CRON,
    CASH_FORECAST_DAILY_CRON,
    CFO_NARRATIVE_MONTHLY_CRON,
    CONTRACT_TERMS_DAILY_CRON,
    PAYABLES_DAILY_OVERNIGHT_CRON,
    PAYABLES_POST_PAYMENT_RUN_CRON,
    RECEIVABLES_DAILY_OVERNIGHT_CRON,
)
from cfo_agent.scheduler.events import (
    SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES,
    SUPPORTED_CASH_FORECAST_EVENT_TYPES,
    SUPPORTED_CFO_NARRATIVE_EVENT_TYPES,
    SUPPORTED_CONTRACT_TERMS_EVENT_TYPES,
)

__all__ = [
    "BILLING_LEAKAGE_DAILY_SLA_SECONDS",
    "BILLING_LEAKAGE_EVENT_SLA_SECONDS",
    "CASH_FORECAST_DAILY_SLA_SECONDS",
    "CASH_FORECAST_EVENT_SLA_SECONDS",
    "CONTRACT_TERMS_DAILY_SLA_SECONDS",
    "CONTRACT_TERMS_EVENT_SLA_SECONDS",
    "CFO_NARRATIVE_DRAFT_SLA_SECONDS",
    "DAILY_FULL_PASS_SLA_SECONDS",
    "EVENT_RUN_SLA_SECONDS",
    "PAYABLES_DAILY_FULL_PASS_SLA_SECONDS",
    "RunDispatchMetadata",
    "compute_run_duration_ms",
    "evaluate_sla",
    "sla_target_seconds",
]

DAILY_FULL_PASS_SLA_SECONDS = 30 * 60
PAYABLES_DAILY_FULL_PASS_SLA_SECONDS = 20 * 60
CASH_FORECAST_DAILY_SLA_SECONDS = 600
CASH_FORECAST_EVENT_SLA_SECONDS = 15 * 60
EVENT_RUN_SLA_SECONDS = 5 * 60
BILLING_LEAKAGE_DAILY_SLA_SECONDS = 45 * 60
BILLING_LEAKAGE_EVENT_SLA_SECONDS = 10 * 60
CONTRACT_TERMS_DAILY_SLA_SECONDS = 45 * 60
CONTRACT_TERMS_EVENT_SLA_SECONDS = 10 * 60
CFO_NARRATIVE_DRAFT_SLA_SECONDS = 5 * 60

_CASH_FORECAST_EVENT_TYPES = frozenset(SUPPORTED_CASH_FORECAST_EVENT_TYPES)
_BILLING_LEAKAGE_EVENT_TYPES = frozenset(SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES)
_CONTRACT_TERMS_EVENT_TYPES = frozenset(SUPPORTED_CONTRACT_TERMS_EVENT_TYPES)
_CFO_NARRATIVE_EVENT_TYPES = frozenset(SUPPORTED_CFO_NARRATIVE_EVENT_TYPES)


def _ensure_utc(dt: datetime) -> datetime:
    """Interpret naive datetimes as UTC for consistent elapsed-time math."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class RunDispatchMetadata:
    """Trigger and SLA metadata persisted alongside an agent run audit row."""

    __slots__ = (
        "trigger_kind",
        "trigger_source",
        "duration_ms",
        "sla_target_seconds",
        "sla_breached",
    )

    def __init__(
        self,
        *,
        trigger_kind: str,
        trigger_source: str,
        duration_ms: int,
        sla_target_seconds: int | None,
        sla_breached: bool,
    ) -> None:
        self.trigger_kind = trigger_kind
        self.trigger_source = trigger_source
        self.duration_ms = duration_ms
        self.sla_target_seconds = sla_target_seconds
        self.sla_breached = sla_breached


# Per-agent event SLA budgets: agent_id -> (recognised event types, budget seconds).
_EVENT_SLA_BY_AGENT: dict[str, tuple[frozenset[str], int]] = {
    CASH_FORECAST_AGENT_ID: (
        _CASH_FORECAST_EVENT_TYPES,
        CASH_FORECAST_EVENT_SLA_SECONDS,
    ),
    BILLING_LEAKAGE_AGENT_ID: (
        _BILLING_LEAKAGE_EVENT_TYPES,
        BILLING_LEAKAGE_EVENT_SLA_SECONDS,
    ),
    CONTRACT_TERMS_AGENT_ID: (
        _CONTRACT_TERMS_EVENT_TYPES,
        CONTRACT_TERMS_EVENT_SLA_SECONDS,
    ),
    CFO_NARRATIVE_AGENT_ID: (
        _CFO_NARRATIVE_EVENT_TYPES,
        CFO_NARRATIVE_DRAFT_SLA_SECONDS,
    ),
}

# Per-agent daily-cron SLA budgets: (agent_id, cron expression) -> budget seconds.
_CRON_SLA_BY_AGENT: dict[tuple[str, str], int] = {
    (CASH_FORECAST_AGENT_ID, CASH_FORECAST_DAILY_CRON): CASH_FORECAST_DAILY_SLA_SECONDS,
    (BILLING_LEAKAGE_AGENT_ID, BILLING_LEAKAGE_DAILY_CRON): (
        BILLING_LEAKAGE_DAILY_SLA_SECONDS
    ),
    (CONTRACT_TERMS_AGENT_ID, CONTRACT_TERMS_DAILY_CRON): (
        CONTRACT_TERMS_DAILY_SLA_SECONDS
    ),
    (CFO_NARRATIVE_AGENT_ID, CFO_NARRATIVE_MONTHLY_CRON): (
        CFO_NARRATIVE_DRAFT_SLA_SECONDS
    ),
}

_FULL_PASS_CRONS = frozenset(
    {RECEIVABLES_DAILY_OVERNIGHT_CRON, PAYABLES_DAILY_OVERNIGHT_CRON}
)


def _event_sla_target(agent_id: str | None, trigger_source: str) -> int:
    mapping = _EVENT_SLA_BY_AGENT.get(agent_id or "")
    if mapping is not None and trigger_source in mapping[0]:
        return mapping[1]
    return EVENT_RUN_SLA_SECONDS


def _cron_sla_target(agent_id: str | None, trigger_source: str) -> int:
    specific = _CRON_SLA_BY_AGENT.get((agent_id or "", trigger_source))
    if specific is not None:
        return specific
    if trigger_source in _FULL_PASS_CRONS:
        if agent_id == PAYABLES_AGENT_ID:
            return PAYABLES_DAILY_FULL_PASS_SLA_SECONDS
        return DAILY_FULL_PASS_SLA_SECONDS
    return EVENT_RUN_SLA_SECONDS


def sla_target_seconds(
    *,
    trigger_kind: str,
    trigger_source: str,
    agent_id: str | None = None,
) -> int | None:
    """Return the SLA budget in seconds for a dispatch, if applicable."""
    kind = trigger_kind.strip().lower()
    if kind == "event":
        return _event_sla_target(agent_id, trigger_source)
    if kind == "cron":
        return _cron_sla_target(agent_id, trigger_source)
    if (
        kind == "manual"
        and agent_id == CFO_NARRATIVE_AGENT_ID
        and trigger_source == "regenerate"
    ):
        return CFO_NARRATIVE_DRAFT_SLA_SECONDS
    return None


def compute_run_duration_ms(
    *,
    started_at: datetime,
    finished_at: datetime | None,
) -> int:
    """Return elapsed milliseconds between run timestamps."""
    if finished_at is None:
        return 0
    start = _ensure_utc(started_at)
    finish = _ensure_utc(finished_at)
    elapsed = (finish - start).total_seconds()
    return max(0, int(elapsed * 1000))


def evaluate_sla(
    *,
    trigger_kind: str,
    trigger_source: str,
    duration_ms: int,
    agent_id: str | None = None,
) -> RunDispatchMetadata:
    target = sla_target_seconds(
        trigger_kind=trigger_kind,
        trigger_source=trigger_source,
        agent_id=agent_id,
    )
    breached = target is not None and (duration_ms / 1000.0) > target
    return RunDispatchMetadata(
        trigger_kind=trigger_kind,
        trigger_source=trigger_source,
        duration_ms=duration_ms,
        sla_target_seconds=target,
        sla_breached=breached,
    )
