"""Scheduler dispatch — cron ticks and event-driven agent runs (Phase 22)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine

from cfo_agent.agent.registry import CASH_FORECAST_AGENT_ID, CFO_NARRATIVE_AGENT_ID
from cfo_agent.agent.contract import Agent, AgentRun, GoalPayload
from cfo_agent.agent.runtime import AgentRuntime
from cfo_agent.scheduler.cron import due_cron_triggers
from cfo_agent.scheduler.events import (
    cash_forecast_event_meets_materiality,
    cfo_narrative_event_meets_materiality,
    fetch_pending_events,
    mark_event_processed,
)
from cfo_agent.scheduler.sla import RunDispatchMetadata, evaluate_sla

__all__ = [
    "AgentScheduler",
    "SchedulerDispatchResult",
    "build_event_goal",
]


@dataclass(frozen=True)
class SchedulerDispatchResult:
    """Outcome of one scheduler-initiated agent invocation."""

    run_id: str
    trigger_kind: str
    trigger_source: str
    status: str
    duration_ms: int
    sla_target_seconds: int | None
    sla_breached: bool
    event_id: str | None = None


def build_event_goal(
    base_goal: GoalPayload,
    *,
    event_type: str,
    payload: dict[str, Any],
) -> GoalPayload:
    """Augment a goal with event metadata for auditability."""
    enriched = dict(base_goal)
    enriched["trigger_event"] = event_type
    if payload:
        enriched["event_payload"] = payload
    return enriched


class AgentScheduler:
    """Evaluate declared triggers and dispatch agent runs through ``AgentRuntime``."""

    def __init__(self, runtime: AgentRuntime) -> None:
        self._runtime = runtime

    @property
    def engine(self) -> Engine:
        return self._runtime.engine

    def dispatch_cron(
        self,
        agent: Agent,
        *,
        goal: GoalPayload,
        cron_expression: str,
        as_of: datetime | None = None,
        run_id: str | None = None,
    ) -> SchedulerDispatchResult:
        effective_as_of = as_of or datetime.now(UTC)
        effective_run_id = run_id or f"run-cron-{uuid.uuid4().hex[:12]}"
        run = self._runtime.run(
            agent,
            goal,
            as_of=effective_as_of,
            run_id=effective_run_id,
            trigger_kind="cron",
            trigger_source=cron_expression,
        )
        return self._result_from_run(
            run,
            trigger_kind="cron",
            trigger_source=cron_expression,
            agent_id=agent.id,
        )

    def dispatch_event(
        self,
        agent: Agent,
        *,
        base_goal: GoalPayload,
        event_id: str,
        event_type: str,
        payload: dict[str, Any],
        as_of: datetime | None = None,
        run_id: str | None = None,
    ) -> SchedulerDispatchResult:
        effective_as_of = as_of or datetime.now(UTC)
        effective_run_id = run_id or f"run-event-{uuid.uuid4().hex[:12]}"
        goal = build_event_goal(
            base_goal,
            event_type=event_type,
            payload=payload,
        )
        try:
            run = self._runtime.run(
                agent,
                goal,
                as_of=effective_as_of,
                run_id=effective_run_id,
                trigger_kind="event",
                trigger_source=event_type,
            )
            mark_event_processed(
                self.engine,
                event_id=event_id,
                run_id=run.run_id,
                status="processed",
            )
        except Exception:
            mark_event_processed(
                self.engine,
                event_id=event_id,
                run_id=effective_run_id,
                status="failed",
            )
            raise

        return self._result_from_run(
            run,
            trigger_kind="event",
            trigger_source=event_type,
            event_id=event_id,
            agent_id=agent.id,
        )

    def tick(
        self,
        agent: Agent,
        *,
        goal: GoalPayload,
        moment: datetime | None = None,
    ) -> list[SchedulerDispatchResult]:
        """Run all cron triggers due at ``moment`` and drain pending inbox events."""
        effective_moment = moment or datetime.now(UTC)
        results: list[SchedulerDispatchResult] = []

        for cron_trigger in due_cron_triggers(agent.triggers, moment=effective_moment):
            results.append(
                self.dispatch_cron(
                    agent,
                    goal=goal,
                    cron_expression=cron_trigger.expression,
                    as_of=effective_moment,
                )
            )

        for event in fetch_pending_events(
            self.engine,
            agent_id=agent.id,
            limit=10,
        ):
            payload = event.get("payload") or {}
            if not isinstance(payload, dict):
                payload = {}
            event_type = str(event["event_type"])
            if (
                agent.id == CASH_FORECAST_AGENT_ID
                and not cash_forecast_event_meets_materiality(event_type, payload)
            ):
                mark_event_processed(
                    self.engine,
                    event_id=str(event["event_id"]),
                    run_id="",
                    status="skipped",
                )
                continue
            if (
                agent.id == CFO_NARRATIVE_AGENT_ID
                and not cfo_narrative_event_meets_materiality(event_type, payload)
            ):
                mark_event_processed(
                    self.engine,
                    event_id=str(event["event_id"]),
                    run_id="",
                    status="skipped",
                )
                continue
            results.append(
                self.dispatch_event(
                    agent,
                    base_goal=goal,
                    event_id=str(event["event_id"]),
                    event_type=event_type,
                    payload=payload,
                    as_of=effective_moment,
                )
            )

        return results

    @staticmethod
    def _result_from_run(
        run: AgentRun,
        *,
        trigger_kind: str,
        trigger_source: str,
        event_id: str | None = None,
        agent_id: str | None = None,
    ) -> SchedulerDispatchResult:
        dispatch = evaluate_sla(
            trigger_kind=trigger_kind,
            trigger_source=trigger_source,
            duration_ms=_duration_ms_from_run(run),
            agent_id=agent_id,
        )
        return SchedulerDispatchResult(
            run_id=run.run_id,
            trigger_kind=dispatch.trigger_kind,
            trigger_source=dispatch.trigger_source,
            status=run.status.value,
            duration_ms=dispatch.duration_ms,
            sla_target_seconds=dispatch.sla_target_seconds,
            sla_breached=dispatch.sla_breached,
            event_id=event_id,
        )


def _duration_ms_from_run(run: AgentRun) -> int:
    if run.finished_at is None:
        return 0
    elapsed = (run.finished_at - run.started_at).total_seconds()
    return max(0, int(elapsed * 1000))
