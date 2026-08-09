"""Record completed agent runs into episodic memory aggregates."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from cfo_agent.agent.contract import AgentRun, AgentRunStatus, GoalPayload
from cfo_agent.memory.calibration import compute_historical_pattern_support
from cfo_agent.memory.fingerprint import build_goal_fingerprint, memory_segment_key

logger = logging.getLogger(__name__)

_LOOKUP = text(
    """
    SELECT
        run_count,
        completed_count,
        needs_approval_count,
        failed_count,
        last_confidence
    FROM agent_episodic_memory
    WHERE agent_id = :agent_id
      AND goal_fingerprint = :goal_fingerprint
      AND segment = :segment
      AND ageing_bucket = :ageing_bucket
    """
)

_LOOKUP_FOR_SHARE = text(
    """
    SELECT
        run_count,
        completed_count,
        needs_approval_count,
        failed_count,
        last_confidence
    FROM agent_episodic_memory
    WHERE agent_id = :agent_id
      AND goal_fingerprint = :goal_fingerprint
      AND segment = :segment
      AND ageing_bucket = :ageing_bucket
    FOR SHARE
    """
)

_RESOLUTION_ADJUST = text(
    """
    UPDATE agent_episodic_memory
    SET
        needs_approval_count = GREATEST(0, needs_approval_count - 1),
        completed_count = completed_count + :completed_delta,
        failed_count = failed_count + :failed_delta,
        updated_at = now()
    WHERE agent_id = :agent_id
      AND goal_fingerprint = :goal_fingerprint
      AND segment = :segment
      AND ageing_bucket = :ageing_bucket
    """
)

_LOAD_RUN_GOAL = text(
    """
    SELECT goal
    FROM agent_run
    WHERE run_id = :run_id
      AND agent_id = :agent_id
    """
)

_UPSERT = text(
    """
    INSERT INTO agent_episodic_memory (
        agent_id,
        goal_fingerprint,
        segment,
        ageing_bucket,
        run_count,
        completed_count,
        needs_approval_count,
        failed_count,
        confidence_sum,
        last_run_id,
        last_confidence
    ) VALUES (
        :agent_id,
        :goal_fingerprint,
        :segment,
        :ageing_bucket,
        1,
        :completed_count,
        :needs_approval_count,
        :failed_count,
        :confidence_sum,
        :last_run_id,
        :last_confidence
    )
    ON CONFLICT (agent_id, goal_fingerprint, segment, ageing_bucket) DO UPDATE SET
        run_count = agent_episodic_memory.run_count + 1,
        completed_count = agent_episodic_memory.completed_count + EXCLUDED.completed_count,
        needs_approval_count = agent_episodic_memory.needs_approval_count
            + EXCLUDED.needs_approval_count,
        failed_count = agent_episodic_memory.failed_count + EXCLUDED.failed_count,
        confidence_sum = agent_episodic_memory.confidence_sum + EXCLUDED.confidence_sum,
        last_run_id = EXCLUDED.last_run_id,
        last_confidence = EXCLUDED.last_confidence,
        updated_at = now()
    """
)


def _extract_confidence(run: AgentRun) -> float | None:
    output = run.output or {}
    summary = output.get("summary")
    if isinstance(summary, dict) and summary.get("confidence") is not None:
        return float(summary["confidence"])
    return None


def _status_counters(status: AgentRunStatus) -> tuple[int, int, int]:
    if status == AgentRunStatus.COMPLETED:
        return 1, 0, 0
    if status == AgentRunStatus.NEEDS_APPROVAL:
        return 0, 1, 0
    return 0, 0, 1


def _normalize_payload_dimensions(goal: GoalPayload) -> tuple[str, str]:
    """Extract lookup keys safely, blocking implicit ``'None'`` string conversion."""
    segment = memory_segment_key(goal.get("segment"))
    raw_bucket = goal.get("ageing_bucket")
    ageing_bucket = str(raw_bucket) if raw_bucket is not None else "90+"
    return segment, ageing_bucket


def lookup_historical_pattern_support(
    engine: Engine,
    *,
    agent_id: str,
    goal: GoalPayload,
    lock_row: bool = False,
) -> tuple[float, dict[str, Any]]:
    """Resolve calibration support from prior episodic aggregates for ``goal``.

    Set ``lock_row=True`` inside worker workflows to block race conditions on hot
    profiles. The lock is held for the duration of the lookup transaction.
    """
    fingerprint = build_goal_fingerprint(goal)
    segment, ageing_bucket = _normalize_payload_dimensions(goal)
    query = _LOOKUP_FOR_SHARE if lock_row else _LOOKUP
    params = {
        "agent_id": agent_id,
        "goal_fingerprint": fingerprint,
        "segment": segment,
        "ageing_bucket": ageing_bucket,
    }

    with engine.connect() as conn:
        if lock_row:
            with conn.begin():
                row = conn.execute(query, params).mappings().first()
        else:
            row = conn.execute(query, params).mappings().first()
        return compute_historical_pattern_support(dict(row) if row else None)


def record_episodic_episode(
    engine: Engine,
    *,
    agent_id: str,
    goal: GoalPayload,
    run: AgentRun,
) -> None:
    """Upsert episodic aggregates for a completed agent invocation."""
    fingerprint = build_goal_fingerprint(goal)
    segment, ageing_bucket = _normalize_payload_dimensions(goal)
    completed_count, needs_approval_count, failed_count = _status_counters(run.status)
    confidence = _extract_confidence(run)
    confidence_sum = confidence if confidence is not None else 0.0

    params = {
        "agent_id": agent_id,
        "goal_fingerprint": fingerprint,
        "segment": segment,
        "ageing_bucket": ageing_bucket,
        "completed_count": completed_count,
        "needs_approval_count": needs_approval_count,
        "failed_count": failed_count,
        "confidence_sum": confidence_sum,
        "last_run_id": run.run_id,
        "last_confidence": confidence,
    }

    try:
        with engine.begin() as conn:
            conn.execute(_UPSERT, params)
    except Exception as exc:
        logger.error(
            "Failed to record episodic memory for run %s: %s",
            run.run_id,
            exc,
            exc_info=exc,
        )


def _goal_from_run_or_payload(
    *,
    run_goal: GoalPayload | None,
    queue_payload: dict[str, Any],
) -> GoalPayload:
    if run_goal:
        return run_goal
    goal: GoalPayload = {}
    if queue_payload.get("segment") is not None:
        goal["segment"] = queue_payload["segment"]
    if queue_payload.get("ageing_bucket") is not None:
        goal["ageing_bucket"] = queue_payload["ageing_bucket"]
    if queue_payload.get("status") is not None:
        goal["status"] = queue_payload["status"]
    return goal


def record_episodic_human_resolution(
    conn: Connection,
    *,
    agent_id: str,
    run_id: str,
    resolution: str,
    queue_payload: dict[str, Any] | None = None,
) -> bool:
    """Shift episodic counters after human review closes a ``needs_approval`` run."""
    run_row = (
        conn.execute(_LOAD_RUN_GOAL, {"run_id": run_id, "agent_id": agent_id})
        .mappings()
        .first()
    )
    run_goal = dict(run_row["goal"]) if run_row and run_row.get("goal") else None
    goal = _goal_from_run_or_payload(
        run_goal=run_goal,
        queue_payload=queue_payload or {},
    )
    fingerprint = build_goal_fingerprint(goal)
    segment, ageing_bucket = _normalize_payload_dimensions(goal)
    completed_delta = 1 if resolution == "approve" else 0
    failed_delta = 1 if resolution == "reject" else 0

    if completed_delta == 0 and failed_delta == 0:
        return False

    result = conn.execute(
        _RESOLUTION_ADJUST,
        {
            "agent_id": agent_id,
            "goal_fingerprint": fingerprint,
            "segment": segment,
            "ageing_bucket": ageing_bucket,
            "completed_delta": completed_delta,
            "failed_delta": failed_delta,
        },
    )
    return result.rowcount > 0
