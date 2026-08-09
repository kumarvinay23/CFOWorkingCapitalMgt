"""Governance API — audit viewer, policy check, and compliance reports."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import SQLAlchemyError

import config
from cfo_agent.governance.gate import check_action
from cfo_agent.governance.migrate import apply_governance_audit_schema
from cfo_agent.governance.models import decision_to_dict
from cfo_agent.governance.redaction import load_audit_event_for_viewer
from cfo_agent.governance.report import (
    ComplianceReport,
    build_compliance_report,
    compliance_report_to_csv,
)
from cfo_agent.governance.audit_trail import build_audit_trail

router = APIRouter(prefix="/api/v1/governance", tags=["governance"])
logger = logging.getLogger(__name__)

_SHARED_ENGINE: Engine | None = None
_SCHEMA_APPLIED = False


class GovernanceAuditEventResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    audit_event_id: str
    status: str
    action_requested: str
    actor: str
    can_view_sensitive: bool = False
    viewer_redactions: list[str] = Field(default_factory=list)
    request_snapshot: dict[str, Any] = Field(default_factory=dict)
    response_snapshot: dict[str, Any] = Field(default_factory=dict)


class GovernanceCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_requested: str
    actor: str
    customer: str | None = None
    channel: str | None = None
    supplier: str | None = None
    opportunity_id: str | None = None
    amount_gbp: float | None = None
    segment: str | None = None
    erp_writeback_enabled: bool | None = None
    enforce_permissions: bool = False
    persist_audit: bool = True
    queue_approvals: bool = False


def _get_engine() -> Engine:
    global _SHARED_ENGINE, _SCHEMA_APPLIED
    if _SHARED_ENGINE is None:
        _SHARED_ENGINE = create_engine(config.DATABASE_URL, future=True)
    if not _SCHEMA_APPLIED:
        apply_governance_audit_schema(_SHARED_ENGINE)
        _SCHEMA_APPLIED = True
    return _SHARED_ENGINE


@router.get("/audit")
def list_governance_audit_trail(
    tenant_id: Annotated[str, Query()] = "tenant_001",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Audit Trail dashboard payload: counters, decision log, governance posture."""
    try:
        engine = _get_engine()
        return build_audit_trail(engine, tenant_id=tenant_id, limit=limit)
    except SQLAlchemyError as exc:
        logger.exception("Audit trail list failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Governance audit trail unavailable: {exc!s}",
        ) from exc


@router.get(
    "/audit/{audit_event_id}",
    response_model=GovernanceAuditEventResponse,
)
def get_governance_audit_event(
    audit_event_id: str,
    can_view_sensitive: Annotated[
        bool,
        Query(description="When false, additional PII fields are redacted."),
    ] = False,
) -> dict[str, Any]:
    """Return one governance audit event with viewer-aware redaction."""
    try:
        engine = _get_engine()
        row = load_audit_event_for_viewer(
            engine,
            audit_event_id,
            can_view_sensitive=can_view_sensitive,
        )
    except SQLAlchemyError as exc:
        logger.exception("Failed to load governance audit event %s", audit_event_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Governance audit store unavailable: {exc!s}",
        ) from exc

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"audit_event_id {audit_event_id!r} not found",
        )
    return row


@router.post("/check")
def governance_check(body: GovernanceCheckRequest) -> dict[str, Any]:
    """Evaluate a single action against the governance policy matrix."""
    try:
        engine = _get_engine()
        decision = check_action(
            engine,
            action_requested=body.action_requested,
            actor=body.actor,
            customer=body.customer,
            channel=body.channel,
            supplier=body.supplier,
            opportunity_id=body.opportunity_id,
            amount_gbp=body.amount_gbp,
            segment=body.segment,
            erp_writeback_enabled=body.erp_writeback_enabled,
            enforce_permissions=body.enforce_permissions,
            persist_audit=body.persist_audit,
            queue_approvals=body.queue_approvals,
        )
    except (SQLAlchemyError, RuntimeError) as exc:
        logger.exception("Governance check failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Governance check unavailable: {exc!s}",
        ) from exc
    return decision_to_dict(decision)


@router.get("/reports/compliance", response_model=None)
def get_compliance_report(
    period_start: Annotated[str, Query(description="Inclusive start date (YYYY-MM-DD).")],
    period_end: Annotated[str, Query(description="Inclusive end date (YYYY-MM-DD).")],
    tenant_id: Annotated[str | None, Query()] = None,
    export_format: Annotated[
        Literal["json", "csv"],
        Query(alias="format"),
    ] = "json",
) -> Any:
    """Build a period compliance report over immutable audit events."""
    try:
        engine = _get_engine()
        report = build_compliance_report(
            engine,
            period_start=period_start,
            period_end=period_end,
            tenant_id=tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except (SQLAlchemyError, RuntimeError) as exc:
        logger.exception("Compliance report failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Governance compliance report unavailable: {exc!s}",
        ) from exc

    if export_format == "csv":
        return Response(
            content=compliance_report_to_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{report.report_id}.csv"'
                )
            },
        )
    return report
