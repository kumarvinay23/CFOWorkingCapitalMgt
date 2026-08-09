"""Apply confidence-store DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

CONFIDENCE_STORE_SQL = (
    Path(__file__).resolve().parents[2] / "sql" / "confidence_store.sql"
)


def apply_confidence_store_schema(engine: Engine) -> None:
    """Execute ``sql/confidence_store.sql`` against the given database engine."""
    sql_script = CONFIDENCE_STORE_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()


def load_confidence_rows(
    engine: Engine,
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return confidence score rows, optionally filtered by ``run_id``."""
    query = """
        SELECT
            score_id,
            run_id,
            agent_id,
            snapshot_id,
            as_of,
            confidence,
            data_quality,
            evidence_strength,
            calibration_factor,
            features,
            subscores,
            weights,
            created_at
        FROM agent_confidence_score
    """
    params: dict[str, Any] = {}
    if run_id is not None:
        query += " WHERE run_id = :run_id"
        params["run_id"] = run_id
    query += " ORDER BY created_at, score_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
