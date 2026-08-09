"""Apply scheduler DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine

AGENT_SCHEDULE_SQL = (
    Path(__file__).resolve().parents[2] / "sql" / "agent_schedule.sql"
)


def apply_agent_schedule_schema(engine: Engine) -> None:
    """Execute ``sql/agent_schedule.sql`` against the given database engine."""
    sql_script = AGENT_SCHEDULE_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()
