"""Cash Opportunities Hub HTTP API."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.exc import SQLAlchemyError

from cfo_agent.api.cash_opportunities import (
    get_cash_opportunity_detail,
    list_cash_opportunities,
)
from cfo_agent.api.workflow_routes import EngineDep

router = APIRouter(prefix="/api/v1/opportunities", tags=["opportunities"])
logger = logging.getLogger(__name__)


@router.get("")
def list_opportunities(
    engine: EngineDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    category: Annotated[str | None, Query()] = None,
    owner: Annotated[str | None, Query()] = None,
    segment: Annotated[str | None, Query()] = None,
    impact_band: Annotated[str | None, Query()] = None,
    priority_band: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    tenant_id: Annotated[str, Query()] = "tenant_001",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Flat ranked inventory for the Cash Opportunities Hub."""
    try:
        return list_cash_opportunities(
            engine,
            status=status_filter,
            category=category,
            owner=owner,
            segment=segment,
            impact_band=impact_band,
            priority_band=priority_band,
            q=q,
            tenant_id=tenant_id,
            limit=limit,
            offset=offset,
        )
    except SQLAlchemyError as exc:
        logger.exception("Opportunities list failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Opportunity store unavailable",
        ) from exc


@router.get("/{opportunity_id}")
def get_opportunity(
    opportunity_id: str,
    engine: EngineDep,
    can_view_sensitive: Annotated[bool, Query()] = True,
) -> dict:
    """Detail panel payload: reasoning, evidence, confidence, history, notes."""
    try:
        detail = get_cash_opportunity_detail(
            engine,
            opportunity_id,
            can_view_sensitive=can_view_sensitive,
        )
    except SQLAlchemyError as exc:
        logger.exception("Opportunity detail failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Opportunity store unavailable",
        ) from exc
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Opportunity not found",
        )
    return detail
