"""Apply agent-run DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

AGENT_RUN_SQL = Path(__file__).resolve().parents[2] / "sql" / "agent_run.sql"


def apply_agent_run_schema(engine: Engine) -> None:
    """Execute ``sql/agent_run.sql`` and Phase 22 SLA columns against the engine."""
    sql_script = AGENT_RUN_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()
    from cfo_agent.orchestration.migrate import apply_orchestration_schema
    from cfo_agent.forecast_variance.migrate import apply_forecast_variance_schema
    from cfo_agent.scheduler.migrate import apply_agent_schedule_schema
    from cfo_agent.scenario_store.migrate import apply_scenario_store_schema
    from cfo_agent.board_pack.migrate import apply_board_pack_store_schema
    from cfo_agent.governance.migrate import apply_governance_audit_schema

    apply_agent_schedule_schema(engine)
    apply_orchestration_schema(engine)
    apply_forecast_variance_schema(engine)
    apply_scenario_store_schema(engine)
    apply_board_pack_store_schema(engine)
    apply_governance_audit_schema(engine)


def load_agent_run_rows(
    engine: Engine,
    *,
    run_id: str | None = None,
    agent_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return persisted agent runs, optionally filtered."""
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
            audit_hash,
            signature,
            created_at,
            trigger_kind,
            trigger_source,
            duration_ms,
            sla_target_seconds,
            sla_breached,
            parent_run_id,
            tenant_id,
            requested_by
        FROM agent_run
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if run_id is not None:
        clauses.append("run_id = :run_id")
        params["run_id"] = run_id
    if agent_id is not None:
        clauses.append("agent_id = :agent_id")
        params["agent_id"] = agent_id
    if status is not None:
        clauses.append("status = :status")
        params["status"] = status
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY started_at DESC, run_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
