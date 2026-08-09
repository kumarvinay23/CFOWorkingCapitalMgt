"""Persist CFO board-pack section snapshots."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, text

logger = logging.getLogger(__name__)

__all__ = ["persist_board_pack_section"]

_UPSERT = text(
    """
    INSERT INTO board_pack_section (
        board_pack_section_id, section_id, run_id, agent_id, snapshot_id, as_of, month,
        audience, tone, status, segment, section, section_order, parent_run_id
    ) VALUES (
        :board_pack_section_id, :section_id, :run_id, :agent_id, :snapshot_id, :as_of, :month,
        :audience, :tone, :status, :segment, CAST(:section AS JSONB),
        CAST(:section_order AS JSONB), :parent_run_id
    )
    ON CONFLICT (run_id, section_id) DO UPDATE SET
        agent_id = EXCLUDED.agent_id,
        snapshot_id = EXCLUDED.snapshot_id,
        as_of = EXCLUDED.as_of,
        audience = CASE
            WHEN board_pack_section.status IN ('approved', 'published')
                 AND EXCLUDED.status = 'pending_cfo_approval'
            THEN board_pack_section.audience ELSE EXCLUDED.audience END,
        tone = CASE
            WHEN board_pack_section.status IN ('approved', 'published')
                 AND EXCLUDED.status = 'pending_cfo_approval'
            THEN board_pack_section.tone ELSE EXCLUDED.tone END,
        status = CASE
            WHEN board_pack_section.status IN ('approved', 'published')
                 AND EXCLUDED.status = 'pending_cfo_approval'
            THEN board_pack_section.status ELSE EXCLUDED.status END,
        segment = EXCLUDED.segment,
        section = CASE
            WHEN board_pack_section.status IN ('approved', 'published')
                 AND EXCLUDED.status = 'pending_cfo_approval'
            THEN board_pack_section.section ELSE EXCLUDED.section END,
        section_order = CASE
            WHEN board_pack_section.status IN ('approved', 'published')
                 AND EXCLUDED.status = 'pending_cfo_approval'
            THEN board_pack_section.section_order ELSE EXCLUDED.section_order END,
        parent_run_id = EXCLUDED.parent_run_id,
        updated_at = now()
    RETURNING board_pack_section_id
    """
)


def persist_board_pack_section(
    engine: Engine,
    *,
    run_id: str,
    agent_id: str,
    snapshot_id: str,
    as_of: datetime,
    section: dict[str, Any],
    segment: str | None = None,
    parent_run_id: str | None = None,
) -> str | None:
    """Upsert one section; persistence failure never fails narrative generation."""
    section_id = str(section.get("section_id") or "").strip()
    month = str(section.get("month") or "").strip()
    if not section_id or not month:
        logger.warning("board-pack persistence skipped: missing section_id/month")
        return None
    params = {
        "section_id": section_id,
        "board_pack_section_id": f"BPS-{uuid.uuid4().hex}",
        "run_id": run_id,
        "agent_id": agent_id,
        "snapshot_id": snapshot_id,
        "as_of": as_of,
        "month": month,
        "audience": str(section.get("audience") or "board"),
        "tone": str(section.get("tone") or "executive_concise"),
        "status": str(section.get("status") or "pending_cfo_approval"),
        "segment": segment,
        "section": json.dumps(section, default=str),
        "section_order": json.dumps(section.get("section_order") or []),
        "parent_run_id": parent_run_id,
    }
    try:
        with engine.begin() as conn:
            persisted_id = conn.execute(_UPSERT, params).scalar_one()
    except Exception as exc:  # noqa: BLE001 - persistence is best-effort
        logger.warning("persist_board_pack_section failed: %s", exc)
        return None
    return str(persisted_id)
