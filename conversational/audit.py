"""Ask-the-Agent conversational layer — schema + Q&A audit log."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

logger = logging.getLogger(__name__)

ASK_TRANSCRIPT_SQL = Path(__file__).resolve().parents[2] / "sql" / "ask_transcript.sql"


def apply_ask_transcript_schema(engine: Engine) -> None:
    """Idempotent DDL for ask Q&A audit trail."""
    sql_script = ASK_TRANSCRIPT_SQL.read_text(encoding="utf-8")
    with engine.begin() as conn:
        # Avoid %% placeholder issues: script has no bare percent binds.
        conn.exec_driver_sql(sql_script)


def log_ask_transcript(
    engine: Engine,
    *,
    question: str,
    answer: str,
    citations: list[str],
    confidence: float,
    retrieved: dict[str, Any],
    intent: str,
    refused_write: bool = False,
    queue_id: str | None = None,
    actor_id: str = "cfo_demo",
    tenant_id: str = "tenant_001",
) -> str:
    """Persist one Q&A pair with retrieved evidence for the audit trail."""
    ask_id = str(uuid.uuid4())
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO ask_transcript (
                        ask_id,
                        tenant_id,
                        actor_id,
                        question,
                        answer,
                        citations,
                        confidence,
                        intent,
                        refused_write,
                        queue_id,
                        retrieved_evidence
                    ) VALUES (
                        CAST(:ask_id AS uuid),
                        :tenant_id,
                        :actor_id,
                        :question,
                        :answer,
                        CAST(:citations AS jsonb),
                        :confidence,
                        :intent,
                        :refused_write,
                        CAST(:queue_id AS uuid),
                        CAST(:retrieved AS jsonb)
                    )
                    """
                ),
                {
                    "ask_id": ask_id,
                    "tenant_id": tenant_id,
                    "actor_id": actor_id,
                    "question": question,
                    "answer": answer,
                    "citations": json.dumps(citations),
                    "confidence": confidence,
                    "intent": intent,
                    "refused_write": refused_write,
                    "queue_id": queue_id,
                    "retrieved": json.dumps(retrieved, default=str),
                },
            )
    except Exception:
        logger.exception("Failed to persist ask transcript")
        return ask_id
    return ask_id
