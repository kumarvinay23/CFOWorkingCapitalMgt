"""Apply orchestration DDL and load child runs for consolidation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

ORCHESTRATION_SQL = Path(__file__).resolve().parents[2] / "sql" / "orchestration.sql"


def apply_orchestration_schema(engine: Engine) -> None:
    """Execute ``sql/orchestration.sql`` against the given database engine."""
    sql_script = ORCHESTRATION_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()


def load_child_agent_runs(
    engine: Engine,
    *,
    parent_run_id: str,
) -> list[dict[str, Any]]:
    """Return agent runs dispatched under an orchestrator parent run."""
    query = """
        SELECT
            run_id,
            agent_id,
            agent_version,
            snapshot_id,
            as_of,
            status,
            goal,
            output,
            error,
            started_at,
            finished_at,
            parent_run_id
        FROM agent_run
        WHERE parent_run_id = :parent_run_id
        ORDER BY started_at ASC, run_id
    """
    with engine.connect() as conn:
        rows = conn.execute(text(query), {"parent_run_id": parent_run_id}).mappings()
        return [dict(row) for row in rows]


def load_latest_agent_runs(
    engine: Engine,
    *,
    agent_ids: list[str],
    max_per_agent: int = 10,
) -> list[dict[str, Any]]:
    """Return recent runs per agent id, newest first within each agent."""
    if not agent_ids or max_per_agent < 1:
        return []
    query = """
        SELECT
            run_id,
            agent_id,
            agent_version,
            snapshot_id,
            as_of,
            status,
            goal,
            output,
            error,
            started_at,
            finished_at,
            parent_run_id
        FROM (
            SELECT
                run_id,
                agent_id,
                agent_version,
                snapshot_id,
                as_of,
                status,
                goal,
                output,
                error,
                started_at,
                finished_at,
                parent_run_id,
                ROW_NUMBER() OVER (
                    PARTITION BY agent_id
                    ORDER BY started_at DESC NULLS LAST, run_id DESC
                ) AS rn
            FROM agent_run
            WHERE agent_id = ANY(:agent_ids)
        ) ranked
        WHERE rn <= :max_per_agent
        ORDER BY agent_id, started_at DESC NULLS LAST, run_id DESC
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(query),
            {"agent_ids": agent_ids, "max_per_agent": max_per_agent},
        ).mappings()
        return [dict(row) for row in rows]
