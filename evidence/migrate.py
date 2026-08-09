"""Apply evidence-store DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

EVIDENCE_STORE_SQL = Path(__file__).resolve().parents[2] / "sql" / "evidence_store.sql"


def apply_evidence_store_schema(engine: Engine) -> None:
    """Execute ``sql/evidence_store.sql`` against the given database engine."""
    sql_script = EVIDENCE_STORE_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()


def load_evidence_rows(
    engine: Engine,
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return evidence rows, optionally filtered by ``run_id``."""
    query = """
        SELECT
            evidence_id,
            run_id,
            agent_id,
            snapshot_id,
            as_of,
            kind,
            payload,
            provenance,
            source_tool_id,
            parent_evidence_id,
            created_at
        FROM agent_evidence
    """
    params: dict[str, Any] = {}
    if run_id is not None:
        query += " WHERE run_id = :run_id"
        params["run_id"] = run_id
    query += " ORDER BY created_at, evidence_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
