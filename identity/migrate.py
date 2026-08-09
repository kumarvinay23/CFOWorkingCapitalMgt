"""Apply identity-directory DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

IDENTITY_DIRECTORY_SQL = (
    Path(__file__).resolve().parents[2] / "sql" / "identity_directory.sql"
)


def apply_identity_directory_schema(engine: Engine) -> None:
    """Execute ``sql/identity_directory.sql`` against the given database engine."""
    sql_script = IDENTITY_DIRECTORY_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()


def load_identity_directory_rows(
    engine: Engine,
    *,
    role: str | None = None,
    active: bool | None = True,
) -> list[dict[str, Any]]:
    """Return directory rows, optionally filtered by ``role``."""
    query = """
        SELECT
            user_id,
            display_name,
            role,
            segment_scope,
            can_view_sensitive,
            active,
            agent_id,
            granted_permissions,
            created_at
        FROM identity_directory
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if role is not None:
        clauses.append("role = :role")
        params["role"] = role
    if active is not None:
        clauses.append("active = :active")
        params["active"] = active
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY role, display_name, user_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
