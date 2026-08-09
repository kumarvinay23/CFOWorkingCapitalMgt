"""Apply episodic-memory DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

EPISODIC_MEMORY_SQL = (
    Path(__file__).resolve().parents[2] / "sql" / "episodic_memory.sql"
)


def apply_episodic_memory_schema(engine: Engine) -> None:
    """Execute ``sql/episodic_memory.sql`` atomically against the database engine."""
    sql_script = EPISODIC_MEMORY_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        with conn.begin():
            conn.exec_driver_sql(sql_script)


def load_episodic_memory_rows(
    engine: Engine,
    *,
    agent_id: str | None = None,
    goal_fingerprint: str | None = None,
) -> list[dict[str, Any]]:
    """Return episodic memory rows utilizing explicit static binding fragments."""
    query_str = """
        SELECT
            memory_id,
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
            last_confidence,
            created_at,
            updated_at
        FROM agent_episodic_memory
        WHERE (:filter_agent IS FALSE OR agent_id = :agent_id)
          AND (:filter_goal IS FALSE OR goal_fingerprint = :goal_fingerprint)
        ORDER BY updated_at DESC, memory_id
    """
    params = {
        "filter_agent": agent_id is not None,
        "agent_id": agent_id,
        "filter_goal": goal_fingerprint is not None,
        "goal_fingerprint": goal_fingerprint,
    }

    with engine.connect() as conn:
        rows = conn.execute(text(query_str), params).mappings()
        return [dict(row) for row in rows]


def lookup_episodic_memory(
    engine: Engine,
    *,
    agent_id: str,
    goal_fingerprint: str,
    segment: str,
    ageing_bucket: str,
) -> dict[str, Any] | None:
    """Return one episodic aggregate row for the goal pattern key, if present."""
    query = text(
        """
        SELECT
            memory_id,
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
            last_confidence,
            created_at,
            updated_at
        FROM agent_episodic_memory
        WHERE agent_id = :agent_id
          AND goal_fingerprint = :goal_fingerprint
          AND segment = :segment
          AND ageing_bucket = :ageing_bucket
        """
    )
    with engine.connect() as conn:
        row = (
            conn.execute(
                query,
                {
                    "agent_id": agent_id,
                    "goal_fingerprint": goal_fingerprint,
                    "segment": segment,
                    "ageing_bucket": ageing_bucket,
                },
            )
            .mappings()
            .first()
        )
        return dict(row) if row is not None else None
