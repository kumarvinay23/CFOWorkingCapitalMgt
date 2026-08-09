"""Apply tool-registry DDL and seed data to PostgreSQL."""

from __future__ import annotations

from pathlib import Path

import psycopg
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from cfo_agent.tools.expected import ACTIVE_TOOL_IDS

TOOL_REGISTRY_SQL = Path(__file__).resolve().parents[2] / "sql" / "tool_registry.sql"


def _psycopg_conninfo(database_url: str) -> str:
    url = make_url(database_url)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def apply_tool_registry_schema(database_url: str) -> None:
    """Execute ``sql/tool_registry.sql`` against the given database URL."""
    sql = TOOL_REGISTRY_SQL.read_text(encoding="utf-8")
    with psycopg.connect(_psycopg_conninfo(database_url)) as conn:
        conn.execute(sql)
        conn.commit()
    engine = create_engine(database_url, future=True)
    apply_active_tool_status(engine)


def apply_active_tool_status(engine: Engine) -> None:
    """Promote implemented tools from ``stub`` to ``active`` (idempotent)."""
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE tool_registry
                SET status = 'active', updated_at = now()
                WHERE tool_id = ANY(:tool_ids)
                  AND status <> 'active'
                """
            ),
            {"tool_ids": sorted(ACTIVE_TOOL_IDS)},
        )


def apply_active_tool_status_from_url(database_url: str) -> None:
    """Apply :func:`apply_active_tool_status` using a database URL."""
    engine = create_engine(database_url, future=True)
    apply_active_tool_status(engine)


def load_tool_registry_rows(database_url: str) -> list[dict]:
    """Return all seeded tool rows (for tests and diagnostics)."""
    engine = create_engine(database_url, future=True)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT tool_id, version, name, kind, permission, status,
                       input_schema, output_schema
                FROM tool_registry
                ORDER BY tool_id
                """
            )
        ).mappings()
        return [dict(row) for row in rows]
