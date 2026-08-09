"""Agent scheduler — cron ticks, event inbox, and SLA tracking (Phase 22)."""

from cfo_agent.scheduler.constants import (
    BILLING_LEAKAGE_CRON_TIMEZONE,
    BILLING_LEAKAGE_DAILY_CRON,
    CASH_FORECAST_CRON_TIMEZONE,
    CASH_FORECAST_DAILY_CRON,
    CFO_NARRATIVE_CRON_TIMEZONE,
    CFO_NARRATIVE_MONTHLY_CRON,
    CONTRACT_TERMS_CRON_TIMEZONE,
    CONTRACT_TERMS_DAILY_CRON,
    PAYABLES_DAILY_OVERNIGHT_CRON,
    PAYABLES_POST_PAYMENT_RUN_CRON,
    RECEIVABLES_DAILY_OVERNIGHT_CRON,
    RECEIVABLES_HOURLY_BUSINESS_CRON,
)
from cfo_agent.scheduler.cron import cron_is_due, due_cron_triggers, local_wall_clock
from cfo_agent.scheduler.events import (
    SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES,
    SUPPORTED_CASH_FORECAST_EVENT_TYPES,
    SUPPORTED_CONTRACT_TERMS_EVENT_TYPES,
    SUPPORTED_CFO_NARRATIVE_EVENT_TYPES,
    SUPPORTED_PAYABLES_EVENT_TYPES,
    SUPPORTED_RECEIVABLES_EVENT_TYPES,
    fetch_pending_events,
    ingest_event,
    mark_event_processed,
)
from cfo_agent.scheduler.migrate import apply_agent_schedule_schema
from cfo_agent.scheduler.sla import (
    BILLING_LEAKAGE_DAILY_SLA_SECONDS,
    BILLING_LEAKAGE_EVENT_SLA_SECONDS,
    CASH_FORECAST_DAILY_SLA_SECONDS,
    CASH_FORECAST_EVENT_SLA_SECONDS,
    CFO_NARRATIVE_DRAFT_SLA_SECONDS,
    CONTRACT_TERMS_DAILY_SLA_SECONDS,
    CONTRACT_TERMS_EVENT_SLA_SECONDS,
    DAILY_FULL_PASS_SLA_SECONDS,
    EVENT_RUN_SLA_SECONDS,
    PAYABLES_DAILY_FULL_PASS_SLA_SECONDS,
    RunDispatchMetadata,
    compute_run_duration_ms,
    evaluate_sla,
    sla_target_seconds,
)

__all__ = [
    "AgentScheduler",
    "BILLING_LEAKAGE_CRON_TIMEZONE",
    "BILLING_LEAKAGE_DAILY_CRON",
    "BILLING_LEAKAGE_DAILY_SLA_SECONDS",
    "BILLING_LEAKAGE_EVENT_SLA_SECONDS",
    "CASH_FORECAST_CRON_TIMEZONE",
    "CASH_FORECAST_DAILY_CRON",
    "CASH_FORECAST_DAILY_SLA_SECONDS",
    "CASH_FORECAST_EVENT_SLA_SECONDS",
    "CFO_NARRATIVE_CRON_TIMEZONE",
    "CFO_NARRATIVE_DRAFT_SLA_SECONDS",
    "CFO_NARRATIVE_MONTHLY_CRON",
    "CONTRACT_TERMS_CRON_TIMEZONE",
    "CONTRACT_TERMS_DAILY_CRON",
    "CONTRACT_TERMS_DAILY_SLA_SECONDS",
    "CONTRACT_TERMS_EVENT_SLA_SECONDS",
    "DAILY_FULL_PASS_SLA_SECONDS",
    "EVENT_RUN_SLA_SECONDS",
    "PAYABLES_DAILY_FULL_PASS_SLA_SECONDS",
    "PAYABLES_DAILY_OVERNIGHT_CRON",
    "PAYABLES_POST_PAYMENT_RUN_CRON",
    "RECEIVABLES_DAILY_OVERNIGHT_CRON",
    "RECEIVABLES_HOURLY_BUSINESS_CRON",
    "RunDispatchMetadata",
    "SchedulerDispatchResult",
    "SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES",
    "SUPPORTED_CASH_FORECAST_EVENT_TYPES",
    "SUPPORTED_CONTRACT_TERMS_EVENT_TYPES",
    "SUPPORTED_CFO_NARRATIVE_EVENT_TYPES",
    "SUPPORTED_PAYABLES_EVENT_TYPES",
    "SUPPORTED_RECEIVABLES_EVENT_TYPES",
    "apply_agent_schedule_schema",
    "compute_run_duration_ms",
    "cron_is_due",
    "due_cron_triggers",
    "local_wall_clock",
    "evaluate_sla",
    "fetch_pending_events",
    "ingest_event",
    "mark_event_processed",
    "sla_target_seconds",
]


def __getattr__(name: str):
    if name == "AgentScheduler":
        from cfo_agent.scheduler.dispatch import AgentScheduler

        return AgentScheduler
    if name == "SchedulerDispatchResult":
        from cfo_agent.scheduler.dispatch import SchedulerDispatchResult

        return SchedulerDispatchResult
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
