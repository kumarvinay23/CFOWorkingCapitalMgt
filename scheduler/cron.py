"""Cron trigger evaluation for agent scheduling (Phase 22 / 32)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from cfo_agent.agent.contract import CronTrigger, Trigger
from cfo_agent.scheduler.constants import (
    CASH_FORECAST_DAILY_CRON,
    PAYABLES_DAILY_OVERNIGHT_CRON,
    PAYABLES_POST_PAYMENT_RUN_CRON,
    RECEIVABLES_DAILY_OVERNIGHT_CRON,
    RECEIVABLES_HOURLY_BUSINESS_CRON,
)

__all__ = [
    "CASH_FORECAST_DAILY_CRON",
    "PAYABLES_DAILY_OVERNIGHT_CRON",
    "PAYABLES_POST_PAYMENT_RUN_CRON",
    "RECEIVABLES_DAILY_OVERNIGHT_CRON",
    "RECEIVABLES_HOURLY_BUSINESS_CRON",
    "cron_is_due",
    "due_cron_triggers",
    "local_wall_clock",
]


def _ensure_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def local_wall_clock(moment: datetime, timezone: str) -> datetime:
    """Return naive local wall-clock time in ``timezone`` for cron matching."""
    instant = _ensure_utc(moment)
    return instant.astimezone(ZoneInfo(timezone)).replace(
        second=0,
        microsecond=0,
        tzinfo=None,
    )


def cron_is_due(
    expression: str,
    moment: datetime,
    *,
    timezone: str | None = None,
) -> bool:
    """Return True when ``moment`` (minute resolution) matches ``expression``.

    When ``timezone`` is set, the cron expression is evaluated against local
    wall-clock time in that IANA zone (e.g. ``Europe/London`` for 06:00 local).
    Otherwise evaluation uses UTC.
    """
    if timezone:
        tick = local_wall_clock(moment, timezone)
    else:
        tick = _ensure_utc(moment).replace(second=0, microsecond=0, tzinfo=None)

    base = tick - timedelta(seconds=1)
    iterator = croniter(expression, base)
    next_fire = iterator.get_next(datetime)
    if getattr(next_fire, "tzinfo", None) is not None:
        next_fire = next_fire.replace(tzinfo=None)
    return next_fire == tick


def due_cron_triggers(
    triggers: tuple[Trigger, ...] | list[Trigger],
    *,
    moment: datetime,
) -> list[CronTrigger]:
    """Return cron triggers that are due at ``moment``."""
    due: list[CronTrigger] = []
    for trigger in triggers:
        if not isinstance(trigger, CronTrigger):
            continue
        if cron_is_due(trigger.expression, moment, timezone=trigger.timezone):
            due.append(trigger)
    return due
