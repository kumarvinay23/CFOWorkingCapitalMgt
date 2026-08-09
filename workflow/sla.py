"""Opportunity SLA timers & breach polling (Phase 39h).

Business-day calendar is weekdays-only (no UK bank holidays in v1).
In Progress uses calendar days from ``time_to_realise_days`` with 50%/80% warns.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Mapping

from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.workflow.approver_routing import (
    TIER_CONTROLLER,
    TIER_DUAL,
    TIER_OWNER,
    routing_from_row,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_IN_PROGRESS_DAYS",
    "SLA_BREACH_EVENT",
    "SLA_WARN_50_EVENT",
    "SLA_WARN_80_EVENT",
    "SlaPollResult",
    "add_business_days",
    "compute_sla_due_at",
    "poll_workflow_sla",
    "progress_fraction",
    "should_reset_sla",
    "sla_business_days_for_status",
]

SLA_WARN_50_EVENT = "sla_warning_50"
SLA_WARN_80_EVENT = "sla_warning_80"
SLA_BREACH_EVENT = "sla_breach"

# Fallback when In Progress has no time_to_realise_days.
DEFAULT_IN_PROGRESS_DAYS: Final[int] = 5

_OPEN_STATUSES: Final[tuple[str, ...]] = (
    "new",
    "under_review",
    "approved",
    "in_progress",
)

_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError)

_INSERT_EVENT = text(
    """
    INSERT INTO opportunity_workflow_event (
        event_id,
        opportunity_id,
        from_status,
        to_status,
        from_stage,
        to_stage,
        actor_type,
        actor_id,
        reason,
        payload,
        governance_audit_event_id
    ) VALUES (
        CAST(:event_id AS uuid),
        CAST(:opportunity_id AS uuid),
        :from_status,
        :to_status,
        :from_stage,
        :to_stage,
        :actor_type,
        :actor_id,
        :reason,
        :payload,
        NULL
    )
    """
).bindparams(bindparam("payload", type_=JSONB))


@dataclass(frozen=True)
class SlaPollResult:
    """Summary of one SLA poll pass."""

    scanned: int = 0
    warned_50: int = 0
    warned_80: int = 0
    breached: int = 0
    event_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "warned_50": self.warned_50,
            "warned_80": self.warned_80,
            "breached": self.breached,
            "event_ids": list(self.event_ids),
        }


def add_business_days(start: datetime, days: int) -> datetime:
    """Advance ``start`` by ``days`` weekdays (Mon–Fri). ``days <= 0`` → start."""
    if days <= 0:
        return start
    moment = start
    remaining = int(days)
    while remaining > 0:
        moment = moment + timedelta(days=1)
        if moment.weekday() < 5:  # Mon=0 … Fri=4
            remaining -= 1
    return moment


def sla_business_days_for_status(
    status: str,
    *,
    tier: str = TIER_OWNER,
) -> int | None:
    """Return BD count for a status segment, or None when calendar/clear."""
    key = str(status or "").strip().lower()
    if key == "new":
        return 1
    if key == "under_review":
        if tier == TIER_DUAL:
            return 3
        if tier == TIER_CONTROLLER:
            return 2
        return 1  # owner-tier under review
    if key == "approved":
        return 1
    if key == "in_progress":
        return None  # calendar days via time_to_realise_days
    return None  # completed / rejected / unknown → clear


def compute_sla_due_at(
    *,
    status: str,
    tier: str = TIER_OWNER,
    time_to_realise_days: int | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Compute ``sla_due_at`` for the active segment, or None to clear."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    key = str(status or "").strip().lower()
    if key not in _OPEN_STATUSES:
        return None

    if key == "in_progress":
        days = (
            int(time_to_realise_days)
            if time_to_realise_days is not None and int(time_to_realise_days) > 0
            else DEFAULT_IN_PROGRESS_DAYS
        )
        return moment + timedelta(days=days)

    bd = sla_business_days_for_status(key, tier=tier)
    if bd is None:
        return None
    return add_business_days(moment, bd)


def should_reset_sla(*, action: str, from_status: str, to_status: str) -> bool:
    """Whether a transition starts a new SLA segment (or clears a terminal one)."""
    action_key = str(action or "").strip().lower()
    # Same-status submit keeps the Under Review clock running.
    if action_key == "submit_for_approval":
        return False
    if from_status != to_status:
        return True
    # Same status but stage-only moves that re-enter a review clock.
    if action_key in {"request_further_analysis", "reopen"}:
        return True
    return False


def progress_fraction(
    *,
    started_at: datetime | None,
    due_at: datetime | None,
    now: datetime | None = None,
) -> float | None:
    """Elapsed fraction of the SLA window in ``[0, +inf)``, or None if unknown."""
    if started_at is None or due_at is None:
        return None
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    start = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
    due = due_at if due_at.tzinfo else due_at.replace(tzinfo=UTC)
    total = (due - start).total_seconds()
    if total <= 0:
        return 1.0 if moment >= due else 0.0
    return (moment - start).total_seconds() / total


def poll_workflow_sla(
    engine: Engine,
    *,
    now: datetime | None = None,
    tenant_id: str | None = None,
    limit: int = 500,
) -> SlaPollResult:
    """Scan open opportunities: In Progress 50%/80% warns, then breach marks.

    Breach notifies via ``opportunity_workflow_event`` (does not auto-approve).
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    params: dict[str, Any] = {"limit": max(1, int(limit)), "now": moment}
    tenant_clause = ""
    if tenant_id:
        tenant_clause = "AND tenant_id = :tenant_id"
        params["tenant_id"] = tenant_id

    with engine.begin() as conn:
        rows = (
            conn.execute(
                text(
                    f"""
                    SELECT
                        opportunity_id,
                        display_id,
                        tenant_id,
                        status::text AS status,
                        workflow_stage,
                        title,
                        owner_user_id,
                        owner_role,
                        owner_name,
                        approver_role,
                        estimated_cash_impact_gbp,
                        forecast_impact_gbp,
                        scope_edits,
                        time_to_realise_days,
                        last_transition_at,
                        sla_due_at,
                        sla_warned_50,
                        sla_warned_80,
                        sla_breached
                    FROM agent_opportunity
                    WHERE status::text IN (
                        'new', 'under_review', 'approved', 'in_progress'
                    )
                      AND sla_due_at IS NOT NULL
                      {tenant_clause}
                    ORDER BY sla_due_at ASC NULLS LAST
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )

        warned_50 = 0
        warned_80 = 0
        breached = 0
        event_ids: list[str] = []

        for row in rows:
            oid = str(row["opportunity_id"])
            status = str(row["status"])
            due_at = row["sla_due_at"]
            started = row["last_transition_at"] or due_at
            already_breached = bool(row["sla_breached"])

            # In Progress progressive warnings before / alongside breach.
            if status == "in_progress" and not already_breached:
                frac = progress_fraction(
                    started_at=started, due_at=due_at, now=moment
                )
                if frac is not None:
                    # Sequential backfill: jumping past 80% still audits 50% then 80%.
                    if frac >= 0.8:
                        if not bool(row["sla_warned_50"]):
                            eid_50 = _mark_warning(
                                conn,
                                row=row,
                                kind=SLA_WARN_50_EVENT,
                                now=moment,
                                progress=frac,
                            )
                            event_ids.append(eid_50)
                            warned_50 += 1
                        if not bool(row["sla_warned_80"]):
                            eid_80 = _mark_warning(
                                conn,
                                row=row,
                                kind=SLA_WARN_80_EVENT,
                                now=moment,
                                progress=frac,
                            )
                            event_ids.append(eid_80)
                            warned_80 += 1
                    elif frac >= 0.5 and not bool(row["sla_warned_50"]):
                        eid_50 = _mark_warning(
                            conn,
                            row=row,
                            kind=SLA_WARN_50_EVENT,
                            now=moment,
                            progress=frac,
                        )
                        event_ids.append(eid_50)
                        warned_50 += 1

            if already_breached:
                continue

            due = due_at if due_at.tzinfo else due_at.replace(tzinfo=UTC)
            if moment < due:
                continue

            eid = _mark_breach(conn, row=row, now=moment)
            event_ids.append(eid)
            breached += 1

    return SlaPollResult(
        scanned=len(rows),
        warned_50=warned_50,
        warned_80=warned_80,
        breached=breached,
        event_ids=tuple(event_ids),
    )


def _mark_warning(
    conn: Connection,
    *,
    row: Mapping[str, Any],
    kind: str,
    now: datetime,
    progress: float,
) -> str:
    oid = str(row["opportunity_id"])
    flag_col = "sla_warned_50" if kind == SLA_WARN_50_EVENT else "sla_warned_80"
    conn.execute(
        text(
            f"""
            UPDATE agent_opportunity
            SET {flag_col} = TRUE
            WHERE opportunity_id = CAST(:opportunity_id AS uuid)
            """
        ),
        {"opportunity_id": oid},
    )
    routing = routing_from_row(row)
    reason = (
        f"SLA {kind}: In Progress at {progress:.0%} of realisation window"
    )
    return _append_sla_event(
        conn,
        opportunity_id=oid,
        status=str(row["status"]),
        stage=int(row["workflow_stage"] or 6),
        kind=kind,
        reason=reason,
        payload={
            "action": kind,
            "sla_due_at": _iso(row.get("sla_due_at")),
            "progress_fraction": progress,
            "notify": ["owner", "next_tier"],
            "approver_tier": routing.tier,
            "owner_user_id": row.get("owner_user_id"),
            "owner_role": row.get("owner_role"),
            "display_id": row.get("display_id"),
            "polled_at": now.isoformat(),
        },
    )


def _mark_breach(
    conn: Connection,
    *,
    row: Mapping[str, Any],
    now: datetime,
) -> str:
    oid = str(row["opportunity_id"])
    conn.execute(
        text(
            """
            UPDATE agent_opportunity
            SET sla_breached = TRUE
            WHERE opportunity_id = CAST(:opportunity_id AS uuid)
            """
        ),
        {"opportunity_id": oid},
    )
    routing = routing_from_row(row)
    status = str(row["status"])
    notify = (
        ["owner", "next_tier"]
        if status in {"new", "approved", "in_progress"}
        else ["next_tier"]
    )
    reason = f"SLA breach on status {status!r} (due {row.get('sla_due_at')})"
    return _append_sla_event(
        conn,
        opportunity_id=oid,
        status=status,
        stage=int(row["workflow_stage"] or 3),
        kind=SLA_BREACH_EVENT,
        reason=reason,
        payload={
            "action": SLA_BREACH_EVENT,
            "sla_due_at": _iso(row.get("sla_due_at")),
            "notify": notify,
            "approver_tier": routing.tier,
            "approver_role": row.get("approver_role"),
            "owner_user_id": row.get("owner_user_id"),
            "owner_role": row.get("owner_role"),
            "display_id": row.get("display_id"),
            "polled_at": now.isoformat(),
        },
    )


def _append_sla_event(
    conn: Connection,
    *,
    opportunity_id: str,
    status: str,
    stage: int,
    kind: str,
    reason: str,
    payload: dict[str, Any],
) -> str:
    event_id = str(uuid.uuid4())
    try:
        conn.execute(
            _INSERT_EVENT,
            {
                "event_id": event_id,
                "opportunity_id": opportunity_id,
                "from_status": status,
                "to_status": status,
                "from_stage": stage,
                "to_stage": stage,
                "actor_type": "system",
                "actor_id": "workflow-sla",
                "reason": reason,
                "payload": payload,
            },
        )
    except _DB_ERRORS:
        logger.exception("Failed to append SLA event %s for %s", kind, opportunity_id)
        raise
    return event_id


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    return str(value)
