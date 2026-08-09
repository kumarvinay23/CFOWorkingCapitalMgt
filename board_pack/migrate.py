"""Apply board-pack DDL and load approved prior sections."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

__all__ = [
    "apply_board_pack_store_schema",
    "load_board_pack_section",
    "load_latest_board_pack_section",
    "load_prior_board_pack_sections",
    "update_board_pack_draft",
    "publish_board_pack_section",
]

_SCHEMA_FILE = "board_pack_store.sql"


def _locate_sql_file(filename: str) -> Path:
    start = Path(__file__).resolve().parent
    for directory in (start, *start.parents):
        candidate = directory / "sql" / filename
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Could not locate sql/{filename} while searching from {start}"
    )


def apply_board_pack_store_schema(engine: Engine) -> None:
    """Create the board-pack section store inside an explicit transaction."""
    sql_script = _locate_sql_file(_SCHEMA_FILE).read_text(encoding="utf-8")
    with engine.begin() as conn:
        conn.exec_driver_sql(sql_script)


def _normalise_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    payload["section"] = _normalise_json(payload.get("section"))
    payload["section_order"] = _normalise_json(payload.get("section_order"))
    return payload


def load_board_pack_section(
    engine: Engine,
    board_pack_section_id: str,
) -> dict[str, Any] | None:
    """Load one persisted board-pack revision by immutable identifier."""
    query = text(
        """
        SELECT
            board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
            audience, tone, status, segment, section, section_order,
            parent_run_id, created_at, updated_at
        FROM board_pack_section
        WHERE board_pack_section_id = :board_pack_section_id
        LIMIT 1
        """
    )
    with engine.connect() as conn:
        row = conn.execute(
            query,
            {"board_pack_section_id": board_pack_section_id},
        ).mappings().first()
    return _row_to_dict(dict(row)) if row else None


def load_prior_board_pack_sections(
    engine: Engine,
    *,
    before_month: str,
    audience: str | None = None,
    segment: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return approved/published sections before ``before_month``, newest first."""
    query = text(
        """
        SELECT
            board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
            audience, tone, status, segment, section, section_order,
            parent_run_id, created_at, updated_at
        FROM board_pack_section
        WHERE month < :before_month
          AND status IN ('approved', 'published')
          AND (:filter_audience IS FALSE OR audience = :audience)
          AND (:filter_segment IS FALSE OR segment = :segment)
        ORDER BY month DESC, updated_at DESC, board_pack_section_id DESC
        LIMIT :limit
        """
    )
    params = {
        "before_month": before_month,
        "filter_audience": audience is not None,
        "audience": audience,
        "filter_segment": segment is not None,
        "segment": segment,
        "limit": max(1, min(int(limit), 50)),
    }
    with engine.connect() as conn:
        rows = conn.execute(query, params).mappings()
        return [_row_to_dict(dict(row)) for row in rows]


def load_latest_board_pack_section(
    engine: Engine,
    *,
    month: str | None = None,
) -> dict[str, Any] | None:
    """Load the newest board-pack revision (optionally filtered by YYYY-MM)."""
    query = text(
        """
        SELECT
            board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
            audience, tone, status, segment, section, section_order,
            parent_run_id, created_at, updated_at
        FROM board_pack_section
        WHERE (:filter_month IS FALSE OR month = :month)
        ORDER BY created_at DESC, updated_at DESC, board_pack_section_id DESC
        LIMIT 1
        """
    )
    with engine.connect() as conn:
        row = (
            conn.execute(
                query,
                {
                    "filter_month": month is not None,
                    "month": month,
                },
            )
            .mappings()
            .first()
        )
    return _row_to_dict(dict(row)) if row else None


def update_board_pack_draft(
    engine: Engine,
    board_pack_section_id: str,
    *,
    section: dict[str, Any],
) -> dict[str, Any] | None:
    """Overwrite section JSON for a pending draft only (approved packs are immutable)."""
    query = text(
        """
        UPDATE board_pack_section
        SET section = CAST(:section AS JSONB),
            section_order = CAST(:section_order AS JSONB),
            updated_at = now()
        WHERE board_pack_section_id = :board_pack_section_id
          AND status = 'pending_cfo_approval'
        RETURNING
            board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
            audience, tone, status, segment, section, section_order,
            parent_run_id, created_at, updated_at
        """
    )
    params = {
        "board_pack_section_id": board_pack_section_id,
        "section": json.dumps(section, default=str),
        "section_order": json.dumps(section.get("section_order") or []),
    }
    with engine.begin() as conn:
        row = conn.execute(query, params).mappings().first()
    return _row_to_dict(dict(row)) if row else None


def publish_board_pack_section(
    engine: Engine,
    board_pack_section_id: str,
) -> dict[str, Any] | None:
    """Stamp a pending draft as published (immutable thereafter)."""
    query = text(
        """
        UPDATE board_pack_section
        SET status = 'published',
            section = jsonb_set(
                COALESCE(section, '{}'::jsonb),
                '{status}',
                '"published"'::jsonb,
                true
            ),
            updated_at = now()
        WHERE board_pack_section_id = :board_pack_section_id
          AND status IN ('pending_cfo_approval', 'approved')
        RETURNING
            board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
            audience, tone, status, segment, section, section_order,
            parent_run_id, created_at, updated_at
        """
    )
    with engine.begin() as conn:
        row = (
            conn.execute(
                query,
                {"board_pack_section_id": board_pack_section_id},
            )
            .mappings()
            .first()
        )
    return _row_to_dict(dict(row)) if row else None
