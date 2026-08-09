"""Emit consolidated orchestrator opportunities onto the Action Workflow board (Phase 39c)."""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Sequence

from sqlalchemy import Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.orchestration.consolidate import cash_impact_gbp, opportunity_label
from cfo_agent.workflow.machine import emit_opportunity

logger = logging.getLogger(__name__)

__all__ = [
    "WORKFLOW_REVIEW_ACTION_TYPE",
    "EmitBatchResult",
    "emit_batch",
    "extract_owner_fields",
]

WORKFLOW_REVIEW_ACTION_TYPE = "workflow_review"
_DEFAULT_REVIEW_DUE_DAYS = 1
_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError)

_INSERT_QUEUE = text(
    """
    INSERT INTO agent_action_queue (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        action_type,
        payload,
        owner,
        due_by,
        opportunity_id,
        status
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :action_type,
        :payload,
        :owner,
        :due_by,
        CAST(:opportunity_id AS uuid),
        :status
    )
    RETURNING queue_id
    """
).bindparams(bindparam("payload", type_=JSONB))


@dataclass
class EmitBatchResult:
    """Outcome of emitting consolidated opportunities to the board."""

    opportunities: list[dict[str, Any]]
    emitted: int = 0
    queued: int = 0
    errors: list[str] = field(default_factory=list)


def extract_owner_fields(opportunity: Mapping[str, Any]) -> dict[str, str | None]:
    """Pull owner role / user / name from opportunity or recommended_action."""
    recommended = (
        opportunity.get("recommended_action")
        if isinstance(opportunity.get("recommended_action"), dict)
        else {}
    )
    return {
        "owner_role": _optional_str(
            opportunity.get("owner_role") or recommended.get("owner_role")
        ),
        "owner_user_id": _optional_str(
            opportunity.get("owner_user_id") or recommended.get("owner_user_id")
        ),
        "owner_name": _optional_str(
            opportunity.get("owner_name") or recommended.get("owner_name")
        ),
    }


def emit_batch(
    engine: Engine | None,
    opportunities: Sequence[Mapping[str, Any]],
    *,
    parent_run_id: str,
    tenant_id: str = "tenant_001",
    snapshot_id: str | None = None,
    actor_id: str = "working-capital-orchestrator",
    queue_workflow_reviews: bool = False,
) -> EmitBatchResult:
    """Persist consolidated opportunities as Kanban ``new`` cards (stage 3).

    Soft-fails when ``engine`` is missing or individual emits fail so the
    orchestrator can continue. Returns enriched opportunity dicts with
    ``board_opportunity_id``, ``display_id``, and ``workflow_status``.
    """
    # Deep-copy so nested structures (e.g. recommended_action) cannot mutate
    # upstream consolidator / specialist payloads.
    enriched: list[dict[str, Any]] = [copy.deepcopy(dict(item)) for item in opportunities]
    result = EmitBatchResult(opportunities=enriched)
    if engine is None:
        result.errors.append("Workflow board emit skipped: no database engine bound")
        return result
    if not enriched:
        return result

    snap = snapshot_id or "orchestrator-emit"
    for item in enriched:
        try:
            view = _emit_one(
                engine,
                item,
                parent_run_id=parent_run_id,
                tenant_id=tenant_id,
                snapshot_id=snap,
                actor_id=actor_id,
            )
        except Exception as exc:
            logger.exception(
                "Failed to emit workflow board card for parent %s",
                parent_run_id,
            )
            result.errors.append(f"Emit failed for {opportunity_label(item)!r}: {exc!s}")
            continue

        item["board_opportunity_id"] = view.opportunity_id
        item["display_id"] = view.display_id
        item["workflow_status"] = view.status
        item["workflow_stage"] = view.workflow_stage
        item.setdefault("opportunity_id", view.opportunity_id)
        result.emitted += 1

        if queue_workflow_reviews:
            try:
                queue_id = _queue_workflow_review(
                    engine,
                    opportunity=item,
                    board_opportunity_id=view.opportunity_id,
                    parent_run_id=parent_run_id,
                    snapshot_id=snap,
                    source_agent_id=str(item.get("source_agent_id") or actor_id),
                )
            except Exception as exc:
                logger.exception(
                    "Failed to queue workflow_review for %s",
                    view.opportunity_id,
                )
                result.errors.append(
                    f"Queue failed for {view.display_id or view.opportunity_id}: {exc!s}"
                )
                continue
            if queue_id:
                item["workflow_queue_id"] = queue_id
                result.queued += 1

    return result


def _emit_one(
    engine: Engine,
    opportunity: Mapping[str, Any],
    *,
    parent_run_id: str,
    tenant_id: str,
    snapshot_id: str,
    actor_id: str,
):
    owners = extract_owner_fields(opportunity)
    title = opportunity_label(dict(opportunity))
    recommendation = str(
        opportunity.get("recommendation")
        or (
            (opportunity.get("recommended_action") or {}).get("summary")
            if isinstance(opportunity.get("recommended_action"), dict)
            else None
        )
        or title
    )
    impact = cash_impact_gbp(dict(opportunity))
    confidence = opportunity.get("confidence")
    try:
        confidence_f = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence_f = None

    time_to_realise = opportunity.get("time_to_realise_days")
    try:
        time_to_realise_i = int(time_to_realise) if time_to_realise is not None else None
    except (TypeError, ValueError):
        time_to_realise_i = None

    collection = opportunity.get("collection_likelihood")
    try:
        collection_f = float(collection) if collection is not None else None
    except (TypeError, ValueError):
        collection_f = None

    recommended = (
        copy.deepcopy(opportunity["recommended_action"])
        if isinstance(opportunity.get("recommended_action"), dict)
        else None
    )
    source_agent = str(opportunity.get("source_agent_id") or actor_id)
    segment = _optional_str(opportunity.get("segment"))

    # First-class columns on emit_opportunity (Phase 39c seed) + mirrored in
    # workflow-event payload for audit/replay.
    payload: dict[str, Any] = {
        "source_opportunity_id": opportunity.get("opportunity_id") or opportunity.get("id"),
        "category": opportunity.get("category"),
        "priority_score": opportunity.get("priority_score"),
        "time_to_realise_days": time_to_realise_i,
        "collection_likelihood": collection_f,
        "recommended_action": recommended,
    }

    return emit_opportunity(
        engine,
        title=title,
        recommendation=recommendation,
        actor_id=actor_id,
        actor_type="system",
        run_id=parent_run_id,
        agent_id=source_agent,
        snapshot_id=snapshot_id,
        tenant_id=tenant_id,
        estimated_cash_impact_gbp=impact if impact else None,
        confidence=confidence_f,
        segment=segment,
        owner_role=owners["owner_role"],
        owner_user_id=owners["owner_user_id"],
        owner_name=owners["owner_name"],
        parent_run_id=parent_run_id,
        time_to_realise_days=time_to_realise_i,
        collection_likelihood=collection_f,
        recommended_action=recommended,
        payload=payload,
    )


def _queue_workflow_review(
    engine: Engine,
    *,
    opportunity: Mapping[str, Any],
    board_opportunity_id: str,
    parent_run_id: str,
    snapshot_id: str,
    source_agent_id: str,
) -> str | None:
    owners = extract_owner_fields(opportunity)
    owner = owners["owner_role"] or owners["owner_user_id"]
    due_by = datetime.now(UTC) + timedelta(days=_DEFAULT_REVIEW_DUE_DAYS)
    payload = {
        "display_id": opportunity.get("display_id"),
        "title": opportunity_label(dict(opportunity)),
        "workflow_action": "open",
        "owner_role": owners["owner_role"],
        "owner_name": owners["owner_name"],
    }
    try:
        with engine.begin() as conn:
            queue_id = conn.execute(
                _INSERT_QUEUE,
                {
                    "run_id": parent_run_id,
                    "agent_id": source_agent_id,
                    "snapshot_id": snapshot_id,
                    "as_of": datetime.now(UTC),
                    "action_type": WORKFLOW_REVIEW_ACTION_TYPE,
                    "payload": payload,
                    "owner": owner,
                    "due_by": due_by,
                    "opportunity_id": board_opportunity_id,
                    "status": "assigned" if owner else "queued",
                },
            ).scalar_one()
        return str(queue_id)
    except _DB_ERRORS:
        logger.exception("workflow_review queue insert failed")
        raise


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None
