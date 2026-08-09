"""Apply action-queue DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

ACTION_QUEUE_SQL = Path(__file__).resolve().parents[2] / "sql" / "action_queue.sql"


def apply_action_queue_schema(engine: Engine) -> None:
    """Execute ``sql/action_queue.sql`` against the given database engine."""
    sql_script = ACTION_QUEUE_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()


def load_action_queue_rows(
    engine: Engine,
    *,
    run_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return queued actions, optionally filtered by ``run_id`` or ``status``."""
    query = """
        SELECT
            queue_id,
            run_id,
            agent_id,
            snapshot_id,
            as_of,
            action_type,
            payload,
            owner,
            due_by,
            opportunity_id,
            status,
            created_at
        FROM agent_action_queue
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if run_id is not None:
        clauses.append("run_id = :run_id")
        params["run_id"] = run_id
    if status is not None:
        clauses.append("status = :status")
        params["status"] = status
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at, queue_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
