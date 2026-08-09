"""Orchestrator Run Console API routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

import config
from cfo_agent.agent.factory import build_agent_runtime
from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
    DATA_QUALITY_AGENT_ID,
    GOVERNANCE_AUDIT_AGENT_ID,
    IMPLEMENTED_SPECIALIST_IDS,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
    WORKING_CAPITAL_ORCHESTRATOR_ID,
)
from cfo_agent.api.schemas_orchestrator import (
    AgentRosterEntryOut,
    OrchestratorRunDetailOut,
    OrchestratorRunListOut,
    OrchestratorRunRequest,
    OrchestratorRunSummaryOut,
    OrchestratorTimelineOut,
    TimelineRowOut,
)
from cfo_agent.opportunity.migrate import load_opportunity_rows
from cfo_agent.orchestration.status import load_orchestrator_timeline, timeline_to_dict

router = APIRouter(prefix="/api/v1/orchestrator", tags=["orchestrator"])

_SHARED_ENGINE: Engine | None = None

_AGENT_LABELS: dict[str, str] = {
    WORKING_CAPITAL_ORCHESTRATOR_ID: "Working Capital Orchestrator",
    DATA_QUALITY_AGENT_ID: "Data Quality Agent",
    RECEIVABLES_AGENT_ID: "Receivables Agent",
    PAYABLES_AGENT_ID: "Payables Agent",
    BILLING_LEAKAGE_AGENT_ID: "Billing Leakage Agent",
    CASH_FORECAST_AGENT_ID: "Cash Forecast Agent",
    GOVERNANCE_AUDIT_AGENT_ID: "Governance & Audit Agent",
    CFO_NARRATIVE_AGENT_ID: "CFO Narrative Agent",
}

_MANAGED = {
    WORKING_CAPITAL_ORCHESTRATOR_ID,
    DATA_QUALITY_AGENT_ID,
    GOVERNANCE_AUDIT_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
}


def _engine() -> Engine:
    """Return the process-wide SQLAlchemy engine (lazy, shared connection pool)."""
    global _SHARED_ENGINE
    if _SHARED_ENGINE is None:
        _SHARED_ENGINE = create_engine(config.DATABASE_URL, future=True)
    return _SHARED_ENGINE


def _roster_status(agent_id: str) -> str:
    if agent_id in _MANAGED:
        return "managed"
    if agent_id in IMPLEMENTED_SPECIALIST_IDS:
        return "live"
    return "stub"


@router.get("/agents", response_model=list[AgentRosterEntryOut])
def list_agents() -> list[AgentRosterEntryOut]:
    """Return orchestrator roster with live/stub/managed status."""
    return [
        AgentRosterEntryOut(
            agent_id=agent_id,
            label=_AGENT_LABELS.get(agent_id, agent_id),
            status=_roster_status(agent_id),
        )
        for agent_id in _AGENT_LABELS
    ]


@router.get("/runs", response_model=OrchestratorRunListOut)
def list_runs(limit: int = Query(default=20, ge=1, le=100)) -> OrchestratorRunListOut:
    """List recent parent orchestrator runs."""
    query = text(
        """
        SELECT
            run_id,
            status,
            started_at,
            finished_at,
            tenant_id,
            requested_by,
            output
        FROM agent_run
        WHERE agent_id = :agent_id
          AND parent_run_id IS NULL
        ORDER BY started_at DESC NULLS LAST, run_id DESC
        LIMIT :limit
        """
    )
    try:
        with _engine().connect() as conn:
            rows = conn.execute(
                query,
                {"agent_id": WORKING_CAPITAL_ORCHESTRATOR_ID, "limit": limit},
            ).mappings()
            summaries = [_summary_from_row(dict(row)) for row in rows]
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc.__class__.__name__}",
        ) from exc
    return OrchestratorRunListOut(runs=summaries)


@router.post("/runs", response_model=OrchestratorRunDetailOut, status_code=status.HTTP_201_CREATED)
def create_run(payload: OrchestratorRunRequest) -> OrchestratorRunDetailOut:
    """Trigger a Working Capital Orchestrator run."""
    if not config.AGENT_RUN_SIGNING_KEY and not config.ALLOW_DEV_AGENT_RUN_SIGNING:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Agent run signing is not configured. Set AGENT_RUN_SIGNING_KEY or "
                "ALLOW_DEV_AGENT_RUN_SIGNING=true for local development."
            ),
        )

    goal = payload.model_dump(exclude={"snapshot_id", "as_of"}, exclude_none=True)
    try:
        runtime = build_agent_runtime(_engine())
        run = runtime.run_orchestrator(
            goal,
            as_of=payload.as_of,
            snapshot_id=payload.snapshot_id,
            run_id=payload.run_id,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error during orchestrator run: {exc.__class__.__name__}",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc

    return _detail_from_run_row(
        {
            "run_id": run.run_id,
            "agent_id": run.agent_id,
            "status": run.status.value,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "goal": run.goal,
            "output": run.output or {},
            "error": run.error,
            "tenant_id": payload.tenant_id,
            "requested_by": payload.requested_by,
        }
    )


@router.get("/runs/{run_id}", response_model=OrchestratorRunDetailOut)
def get_run(run_id: str) -> OrchestratorRunDetailOut:
    """Return a parent orchestrator run with consolidated output."""
    row = _load_parent_run(run_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return _detail_from_run_row(row)


@router.get("/runs/{run_id}/timeline", response_model=OrchestratorTimelineOut)
def get_run_timeline(run_id: str) -> OrchestratorTimelineOut:
    """Return parent/child timeline with parallel specialist detection."""
    try:
        timeline = load_orchestrator_timeline(_engine(), parent_run_id=run_id)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc.__class__.__name__}",
        ) from exc

    if not timeline.found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")

    payload = timeline_to_dict(timeline)
    return OrchestratorTimelineOut(
        parent_run_id=payload["parent_run_id"],
        found=payload["found"],
        parent_status=payload["parent_status"],
        output_summary=payload["output_summary"],
        parallel_pair_count=payload["parallel_pair_count"],
        parallel_specialist_groups=payload["parallel_specialist_groups"],
        rows=[TimelineRowOut(**row) for row in payload["rows"]],
    )


@router.get("/runs/{run_id}/opportunities")
def get_run_opportunities(run_id: str) -> dict[str, Any]:
    """Return opportunities linked to child specialist runs under a parent run."""
    try:
        engine = _engine()
        child_rows = load_orchestrator_timeline(engine, parent_run_id=run_id)
        if not child_rows.found:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")

        parent = _load_parent_run(run_id)
        consolidated: list[dict[str, Any]] = []
        if parent and isinstance(parent.get("output"), dict):
            consolidated = parent["output"].get("opportunities") or []

        child_run_ids = [
            row.run_id for row in child_rows.rows if row.phase == "specialists" and row.run_id
        ]
        persisted: list[dict[str, Any]] = []
        for child_run_id in child_run_ids:
            persisted.extend(load_opportunity_rows(engine, run_id=child_run_id))

        return {
            "parent_run_id": run_id,
            "consolidated": consolidated,
            "persisted": persisted,
        }
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc.__class__.__name__}",
        ) from exc


def _load_parent_run(run_id: str) -> dict[str, Any] | None:
    query = text(
        """
        SELECT
            run_id,
            agent_id,
            status,
            goal,
            output,
            error,
            started_at,
            finished_at,
            tenant_id,
            requested_by
        FROM agent_run
        WHERE run_id = :run_id
          AND agent_id = :agent_id
        """
    )
    with _engine().connect() as conn:
        row = conn.execute(
            query,
            {"run_id": run_id, "agent_id": WORKING_CAPITAL_ORCHESTRATOR_ID},
        ).mappings().first()
        return dict(row) if row else None


def _summary_from_row(row: dict[str, Any]) -> OrchestratorRunSummaryOut:
    output = row.get("output") or {}
    if not isinstance(output, dict):
        output = {}
    return OrchestratorRunSummaryOut(
        run_id=str(row.get("run_id") or ""),
        status=str(row.get("status") or ""),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        tenant_id=row.get("tenant_id"),
        requested_by=row.get("requested_by"),
        output_status=output.get("status"),
        data_quality_score=output.get("data_quality_score"),
        opportunities_created=output.get("opportunities_created"),
        total_cash_opportunity=output.get("total_cash_opportunity"),
        currency=output.get("currency"),
    )


def _detail_from_run_row(row: dict[str, Any]) -> OrchestratorRunDetailOut:
    goal = row.get("goal") or {}
    output = row.get("output") or {}
    if not isinstance(goal, dict):
        goal = {}
    if not isinstance(output, dict):
        output = {}
    return OrchestratorRunDetailOut(
        run_id=str(row.get("run_id") or ""),
        agent_id=str(row.get("agent_id") or WORKING_CAPITAL_ORCHESTRATOR_ID),
        status=str(row.get("status") or ""),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        goal=goal,
        output=output,
        error=row.get("error"),
        tenant_id=row.get("tenant_id"),
        requested_by=row.get("requested_by"),
    )
