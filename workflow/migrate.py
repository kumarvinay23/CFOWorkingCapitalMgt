"""Apply Action Workflow (Phase 39a) DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, text

from cfo_agent.workflow.status_map import format_display_id

__all__ = [
    "apply_opportunity_workflow_schema",
    "allocate_display_id",
]

_SCHEMA_FILE = "opportunity_workflow.sql"

# Enum ADD VALUE must commit before values are usable on older PostgreSQL.
_ENUM_ADD_VALUES = (
    "new",
    "under_review",
    "in_progress",
    "completed",
)


def _locate_sql_file(filename: str) -> Path:
    start = Path(__file__).resolve().parent
    for directory in (start, *start.parents):
        candidate = directory / "sql" / filename
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Could not locate sql/{filename} while searching from {start}"
    )


def _add_enum_values(engine: Engine) -> None:
    """Add workflow enum labels in their own committed transactions."""
    for label in _ENUM_ADD_VALUES:
        stmt = f"""
        DO $$ BEGIN
            ALTER TYPE opportunity_status ADD VALUE '{label}';
        EXCEPTION
            WHEN duplicate_object THEN NULL;
        END $$;
        """
        with engine.begin() as conn:
            conn.exec_driver_sql(stmt)


def _strip_enum_blocks(sql_script: str) -> str:
    """Remove leading enum ADD VALUE DO blocks (applied separately)."""
    remaining = sql_script
    marker = "-- ---------------------------------------------------------------------------\n-- 2. Per-tenant display-id allocator"
    idx = remaining.find(marker)
    if idx >= 0:
        return remaining[idx:]
    # Fallback: drop DO blocks that add opportunity_status values.
    lines: list[str] = []
    skipping = False
    for line in remaining.splitlines(keepends=True):
        if "ALTER TYPE opportunity_status ADD VALUE" in line:
            skipping = True
        if skipping:
            if line.strip() == "$$;" or line.strip().startswith("END $$"):
                skipping = False
            continue
        if line.startswith("-- 1. Extend opportunity_status"):
            continue
        lines.append(line)
    return "".join(lines)


def apply_opportunity_workflow_schema(engine: Engine) -> None:
    """Extend opportunity store with workflow columns, events, and status backfill."""
    sql_script = _locate_sql_file(_SCHEMA_FILE).read_text(encoding="utf-8")
    _add_enum_values(engine)
    body = _strip_enum_blocks(sql_script)
    with engine.begin() as conn:
        conn.exec_driver_sql(body)


def allocate_display_id(
    conn: Connection,
    *,
    tenant_id: str = "tenant_001",
) -> str:
    """Atomically allocate the next ``OPP-NNN`` display id for a tenant."""
    tenant = (tenant_id or "tenant_001").strip() or "tenant_001"
    row = (
        conn.execute(
            text(
                """
                INSERT INTO opportunity_display_id_seq (tenant_id, next_value)
                VALUES (:tenant_id, 2)
                ON CONFLICT (tenant_id) DO UPDATE
                SET
                    next_value = opportunity_display_id_seq.next_value + 1,
                    updated_at = now()
                RETURNING next_value - 1 AS allocated
                """
            ),
            {"tenant_id": tenant},
        )
        .mappings()
        .one()
    )
    return format_display_id(int(row["allocated"]))


def backfill_missing_display_ids(
    engine: Engine,
    *,
    tenant_id: str | None = None,
) -> int:
    """Assign display ids to rows that lack one. Returns count updated."""
    updated = 0
    with engine.begin() as conn:
        params: dict[str, Any] = {}
        where = "display_id IS NULL"
        if tenant_id is not None:
            where += " AND tenant_id = :tenant_id"
            params["tenant_id"] = tenant_id
        rows = conn.execute(
            text(
                f"""
                SELECT opportunity_id, tenant_id
                FROM agent_opportunity
                WHERE {where}
                ORDER BY created_at ASC, opportunity_id ASC
                """
            ),
            params,
        ).mappings()
        for row in rows:
            display_id = allocate_display_id(
                conn,
                tenant_id=str(row["tenant_id"] or "tenant_001"),
            )
            conn.execute(
                text(
                    """
                    UPDATE agent_opportunity
                    SET display_id = :display_id
                    WHERE opportunity_id = :opportunity_id
                      AND display_id IS NULL
                    """
                ),
                {
                    "display_id": display_id,
                    "opportunity_id": row["opportunity_id"],
                },
            )
            updated += 1
    return updated
