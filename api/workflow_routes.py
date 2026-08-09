"""Action Workflow board API (Phase 39d)."""

from __future__ import annotations

import logging
from threading import Lock
from typing import Annotated, Any, Generator

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import SQLAlchemyError

import config
from cfo_agent.action_queue.migrate import apply_action_queue_schema
from cfo_agent.evidence.migrate import apply_evidence_store_schema
from cfo_agent.governance.migrate import apply_governance_audit_schema
from cfo_agent.opportunity.migrate import apply_opportunity_store_schema
from cfo_agent.workflow.board import (
    attach_execution_evidence,
    load_board,
    load_opportunity_detail,
    load_opportunity_events,
    load_sla_breaches,
    patch_opportunity,
)
from cfo_agent.workflow.machine import WorkflowTransitionError, transition

router = APIRouter(prefix="/api/v1/workflow", tags=["workflow"])
logger = logging.getLogger(__name__)

_SHARED_ENGINE: Engine | None = None
_SCHEMA_APPLIED = False
_INIT_LOCK = Lock()


class TransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str
    actor_id: str
    actor_type: str = "human"
    reason: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    enforce_governance: bool = True


class OpportunityPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str | None = None
    notes: list[Any] | None = None
    scope_edits: dict[str, Any] | None = None


def get_db_engine() -> Generator[Engine, None, None]:
    """Thread-safe shared engine with one-time schema apply."""
    global _SHARED_ENGINE, _SCHEMA_APPLIED
    if _SHARED_ENGINE is None or not _SCHEMA_APPLIED:
        with _INIT_LOCK:
            if _SHARED_ENGINE is None:
                _SHARED_ENGINE = create_engine(config.DATABASE_URL, future=True)
            if not _SCHEMA_APPLIED:
                apply_evidence_store_schema(_SHARED_ENGINE)
                apply_opportunity_store_schema(_SHARED_ENGINE)
                apply_governance_audit_schema(_SHARED_ENGINE)
                try:
                    apply_action_queue_schema(_SHARED_ENGINE)
                except Exception:
                    logger.warning("Action queue schema apply skipped", exc_info=True)
                _SCHEMA_APPLIED = True
    yield _SHARED_ENGINE


EngineDep = Annotated[Engine, Depends(get_db_engine)]


class EvidenceAttachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    upload_ref: str | None = None
    note: str | None = None


@router.get("/board")
def get_workflow_board(
    engine: EngineDep,
    tenant_id: Annotated[str, Query()] = "tenant_001",
    owner_role: Annotated[str | None, Query()] = None,
    owner_user_id: Annotated[str | None, Query()] = None,
    segment: Annotated[str | None, Query()] = None,
    parent_run_id: Annotated[str | None, Query()] = None,
    status_filter: Annotated[
        str | None,
        Query(alias="status", description="Optional single-column filter"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    can_view_sensitive: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Return Kanban columns shaped for the Action Workflow UI.

    ``limit`` caps cards **per column** so one status cannot crowd out others.
    """
    try:
        return load_board(
            engine,
            tenant_id=tenant_id,
            owner_role=owner_role,
            owner_user_id=owner_user_id,
            segment=segment,
            parent_run_id=parent_run_id,
            status=status_filter,
            limit=limit,
            can_view_sensitive=can_view_sensitive,
        )
    except SQLAlchemyError as exc:
        logger.exception("Workflow board load failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow board unavailable: {exc!s}",
        ) from exc


@router.get("/opportunities/{opportunity_id}")
def get_workflow_opportunity(
    opportunity_id: str,
    engine: EngineDep,
    can_view_sensitive: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Return one opportunity detail panel payload."""
    try:
        detail = load_opportunity_detail(
            engine,
            opportunity_id=opportunity_id,
            can_view_sensitive=can_view_sensitive,
        )
    except SQLAlchemyError as exc:
        logger.exception("Workflow opportunity detail failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"opportunity_id {opportunity_id!r} not found",
        )
    return detail


@router.patch("/opportunities/{opportunity_id}")
def patch_workflow_opportunity(
    opportunity_id: str,
    body: OpportunityPatchRequest,
    engine: EngineDep,
) -> dict[str, Any]:
    """Edit notes / scope while the card is Under Review."""
    try:
        detail = patch_opportunity(
            engine,
            opportunity_id=opportunity_id,
            actor_id=body.actor_id,
            notes=body.notes,
            scope_edits=body.scope_edits,
        )
    except ValueError as exc:
        message = str(exc)
        code = (
            status.HTTP_409_CONFLICT
            if "under_review" in message
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=message) from exc
    except SQLAlchemyError as exc:
        logger.exception("Workflow opportunity patch failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"opportunity_id {opportunity_id!r} not found",
        )
    return detail


@router.post("/opportunities/{opportunity_id}/evidence")
def post_workflow_evidence(
    opportunity_id: str,
    body: EvidenceAttachRequest,
    engine: EngineDep,
) -> dict[str, Any]:
    """Attach execution evidence ids or an upload reference (stages 4–6)."""
    try:
        detail = attach_execution_evidence(
            engine,
            opportunity_id=opportunity_id,
            actor_id=body.actor_id,
            evidence_ids=body.evidence_ids,
            upload_ref=body.upload_ref,
            note=body.note,
        )
    except ValueError as exc:
        message = str(exc)
        code = (
            status.HTTP_409_CONFLICT
            if "under_review" in message or "in_progress" in message or "approved" in message
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=message) from exc
    except SQLAlchemyError as exc:
        logger.exception("Workflow evidence attach failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"opportunity_id {opportunity_id!r} not found",
        )
    return detail


@router.post("/opportunities/{opportunity_id}/transitions")
def post_workflow_transition(
    opportunity_id: str,
    body: TransitionRequest,
    engine: EngineDep,
) -> dict[str, Any]:
    """Apply one state-machine transition and return the updated card."""
    try:
        view = transition(
            engine,
            opportunity_id=opportunity_id,
            action=body.action,
            actor_id=body.actor_id,
            actor_type=body.actor_type,
            reason=body.reason,
            payload=body.payload,
            enforce_governance=body.enforce_governance,
        )
    except WorkflowTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        logger.exception("Workflow transition failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc

    detail = load_opportunity_detail(
        engine,
        opportunity_id=opportunity_id,
        can_view_sensitive=True,
    ) or view.model_dump(mode="json")
    detail["last_event_id"] = view.last_event_id
    detail["governance_audit_event_id"] = view.governance_audit_event_id
    if view.narrative_event_id:
        detail["narrative_event_id"] = view.narrative_event_id
    if view.narrative_warning:
        detail["narrative_warning"] = view.narrative_warning
    if view.verification:
        detail["verification"] = view.verification
    return detail


@router.get("/opportunities/{opportunity_id}/events")
def get_workflow_opportunity_events(
    opportunity_id: str,
    engine: EngineDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Return immutable workflow transition history."""
    try:
        detail = load_opportunity_detail(engine, opportunity_id=opportunity_id)
        if detail is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"opportunity_id {opportunity_id!r} not found",
            )
        events = load_opportunity_events(
            engine,
            opportunity_id=opportunity_id,
            limit=limit,
        )
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        logger.exception("Workflow events load failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc
    return {
        "opportunity_id": opportunity_id,
        "display_id": detail.get("display_id"),
        "events": events,
        "count": len(events),
    }


@router.get("/sla/breaches")
def get_workflow_sla_breaches(
    engine: EngineDep,
    tenant_id: Annotated[str, Query()] = "tenant_001",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Return open cards that are SLA-breached or past due."""
    try:
        cards = load_sla_breaches(
            engine,
            tenant_id=tenant_id,
            limit=limit,
        )
    except SQLAlchemyError as exc:
        logger.exception("Workflow SLA breach load failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Workflow store unavailable: {exc!s}",
        ) from exc
    return {"tenant_id": tenant_id, "cards": cards, "count": len(cards)}
