"""Retrieval for Ask the Agent — evidence graph, KPIs, canonical entities."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from cfo_agent.kpi.compute import SUPPORTED_KPI_IDS, compute_kpi

logger = logging.getLogger(__name__)
_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError, ValueError)


def retrieve_context(
    engine: Engine,
    *,
    question: str,
    tenant_id: str = "tenant_001",
    limit: int = 8,
) -> dict[str, Any]:
    """Pull grounded records for the reasoner."""
    as_of = datetime.now(UTC)
    return {
        "as_of": as_of.isoformat(),
        "question": question,
        "opportunities": _retrieve_opportunities(engine, tenant_id=tenant_id, limit=limit),
        "evidence": _retrieve_evidence(engine, limit=limit),
        "agent_runs": _retrieve_agent_runs(engine, limit=6),
        "kpis": _retrieve_kpis(engine, as_of=as_of),
        "customers": _retrieve_overdue_customers(engine, as_of=as_of, limit=limit),
        "suppliers": _retrieve_early_pay_signals(engine, tenant_id=tenant_id, limit=limit),
        "board": _retrieve_board_pack(engine),
    }


def _retrieve_opportunities(
    engine: Engine,
    *,
    tenant_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                        SELECT
                            opportunity_id::text AS opportunity_id,
                            display_id,
                            title,
                            category,
                            segment,
                            estimated_cash_impact_gbp,
                            confidence,
                            time_to_realise_days,
                            status::text AS status,
                            recommendation,
                            recommended_action,
                            source_agent_id,
                            customer_id
                        FROM agent_opportunity
                        WHERE COALESCE(tenant_id, 'tenant_001') = :tenant_id
                          AND status::text IN (
                            'new','under_review','approved','in_progress','completed'
                          )
                          AND COALESCE(source_agent_id, '') NOT ILIKE '%cash-forecast%'
                          AND COALESCE(title, '') NOT ILIKE '%shortfall%'
                        ORDER BY
                            ABS(COALESCE(estimated_cash_impact_gbp, 0)) DESC,
                            COALESCE(confidence, 0) DESC
                        LIMIT :limit
                        """
                    ),
                    {"tenant_id": tenant_id, "limit": limit},
                )
                .mappings()
                .all()
            )
    except _DB_ERRORS:
        logger.debug("Opportunity retrieve failed", exc_info=True)
        return []
    out = []
    for row in rows:
        item = dict(row)
        for key in ("estimated_cash_impact_gbp", "confidence"):
            if item.get(key) is not None:
                item[key] = float(item[key])
        if item.get("time_to_realise_days") is not None:
            item["time_to_realise_days"] = int(item["time_to_realise_days"])
        out.append(item)
    return out


def _retrieve_evidence(engine: Engine, *, limit: int) -> list[dict[str, Any]]:
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                        SELECT
                            evidence_id::text AS evidence_id,
                            kind,
                            run_id,
                            agent_id,
                            payload,
                            created_at
                        FROM agent_evidence
                        ORDER BY created_at DESC NULLS LAST
                        LIMIT :limit
                        """
                    ),
                    {"limit": limit},
                )
                .mappings()
                .all()
            )
    except _DB_ERRORS:
        logger.debug("Evidence retrieve failed", exc_info=True)
        return []
    out = []
    for row in rows:
        item = {
            "evidence_id": row["evidence_id"],
            "kind": row.get("kind"),
            "run_id": row.get("run_id"),
            "agent_id": row.get("agent_id"),
            "payload": row.get("payload") if isinstance(row.get("payload"), dict) else {},
            "created_at": row["created_at"].isoformat()
            if hasattr(row.get("created_at"), "isoformat")
            else row.get("created_at"),
        }
        out.append(item)
    return out


def _retrieve_agent_runs(engine: Engine, *, limit: int) -> list[dict[str, Any]]:
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                        SELECT
                            run_id,
                            agent_id,
                            status,
                            started_at,
                            finished_at
                        FROM agent_run
                        ORDER BY COALESCE(finished_at, started_at) DESC NULLS LAST
                        LIMIT :limit
                        """
                    ),
                    {"limit": limit},
                )
                .mappings()
                .all()
            )
    except _DB_ERRORS:
        logger.debug("AgentRun retrieve failed", exc_info=True)
        return []
    return [
        {
            "run_id": r.get("run_id"),
            "agent_id": r.get("agent_id"),
            "status": r.get("status"),
            "started_at": r["started_at"].isoformat()
            if hasattr(r.get("started_at"), "isoformat")
            else r.get("started_at"),
            "finished_at": r["finished_at"].isoformat()
            if hasattr(r.get("finished_at"), "isoformat")
            else r.get("finished_at"),
        }
        for r in rows
    ]


def _retrieve_kpis(engine: Engine, *, as_of: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for kpi_id in sorted(SUPPORTED_KPI_IDS):
        try:
            result = compute_kpi(engine, kpi_id=kpi_id, as_of=as_of)
            out[kpi_id] = {
                "kpi_id": result.kpi_id,
                "value": float(result.value),
                "unit": result.unit,
                "details": result.details,
                "citation": f"ev:kpi:{kpi_id}@{as_of.date().isoformat()}",
            }
        except Exception:
            logger.debug("KPI %s unavailable", kpi_id, exc_info=True)
    return out


def _retrieve_overdue_customers(
    engine: Engine,
    *,
    as_of: datetime,
    limit: int,
) -> list[dict[str, Any]]:
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                        SELECT
                            i.customer_id,
                            COALESCE(c.company_name, i.customer_id) AS customer_name,
                            COALESCE(c.segment, '—') AS segment,
                            SUM(COALESCE(i.outstanding_amount, 0)) AS overdue_gbp,
                            AVG(
                                GREATEST(
                                    (:as_of_date - COALESCE(i.due_date, i.issue_date))::numeric,
                                    0
                                )
                            ) AS avg_days_past_due
                        FROM invoice_ar i
                        LEFT JOIN customer_master c ON c.customer_id = i.customer_id
                        WHERE COALESCE(i.outstanding_amount, 0) > 0
                          AND i.due_date IS NOT NULL
                          AND i.due_date < :as_of_date
                        GROUP BY i.customer_id, c.company_name, c.segment
                        ORDER BY overdue_gbp DESC
                        LIMIT :limit
                        """
                    ),
                    {"as_of_date": as_of.date(), "limit": limit},
                )
                .mappings()
                .all()
            )
    except _DB_ERRORS:
        logger.debug("Overdue customer retrieve failed", exc_info=True)
        return []
    return [
        {
            "customer_id": r["customer_id"],
            "customer_name": r.get("customer_name"),
            "segment": r.get("segment"),
            "overdue_gbp": float(r["overdue_gbp"] or 0),
            "avg_days_past_due": float(r["avg_days_past_due"] or 0),
            "citation": f"ev:customer:{r['customer_id']}",
        }
        for r in rows
    ]


def _retrieve_early_pay_signals(
    engine: Engine,
    *,
    tenant_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    try:
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        """
                        SELECT
                            opportunity_id::text AS opportunity_id,
                            display_id,
                            title,
                            estimated_cash_impact_gbp,
                            time_to_realise_days,
                            segment,
                            recommendation
                        FROM agent_opportunity
                        WHERE COALESCE(tenant_id, 'tenant_001') = :tenant_id
                          AND (
                            LOWER(COALESCE(title, '')) LIKE '%early%'
                            OR LOWER(COALESCE(category, '')) LIKE '%payab%'
                            OR LOWER(COALESCE(source_agent_id, '')) LIKE '%payab%'
                          )
                        ORDER BY ABS(COALESCE(estimated_cash_impact_gbp, 0)) DESC
                        LIMIT :limit
                        """
                    ),
                    {"tenant_id": tenant_id, "limit": limit},
                )
                .mappings()
                .all()
            )
    except _DB_ERRORS:
        logger.debug("Early-pay retrieve failed", exc_info=True)
        return []
    return [
        {
            "opportunity_id": r["opportunity_id"],
            "display_id": r.get("display_id"),
            "title": r.get("title"),
            "impact_gbp": float(r["estimated_cash_impact_gbp"] or 0),
            "time_to_realise_days": int(r["time_to_realise_days"])
            if r.get("time_to_realise_days") is not None
            else None,
            "segment": r.get("segment"),
            "recommendation": r.get("recommendation"),
            "citation": f"ev:opportunity:{r.get('display_id') or r['opportunity_id'][:8]}",
        }
        for r in rows
    ]


def _retrieve_board_pack(engine: Engine) -> dict[str, Any] | None:
    try:
        from cfo_agent.board_pack.migrate import load_latest_board_pack_section

        pack = load_latest_board_pack_section(engine)
        if not pack:
            return None
        section = pack.get("section") if isinstance(pack.get("section"), dict) else {}
        return {
            "board_pack_section_id": pack.get("board_pack_section_id")
            or pack.get("section_id"),
            "month": pack.get("month"),
            "status": pack.get("status"),
            "executive_summary": section.get("executive_summary")
            or pack.get("executive_summary"),
            "citation": f"ev:board:{pack.get('month') or 'latest'}",
        }
    except Exception:
        logger.debug("Board pack retrieve failed", exc_info=True)
        return None
