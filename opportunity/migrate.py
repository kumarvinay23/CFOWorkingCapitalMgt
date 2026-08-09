"""Apply opportunity-store DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

OPPORTUNITY_STORE_SQL = (
    Path(__file__).resolve().parents[2] / "sql" / "opportunity_store.sql"
)


def apply_opportunity_store_schema(engine: Engine) -> None:
    """Execute opportunity store DDL and Phase 39a workflow extensions."""
    sql_script = OPPORTUNITY_STORE_SQL.read_text(encoding="utf-8")
    with engine.connect() as conn:
        conn.exec_driver_sql(sql_script)
        conn.commit()
    # Phase 39a — workflow columns, enum labels, transition audit.
    from cfo_agent.workflow.migrate import apply_opportunity_workflow_schema

    apply_opportunity_workflow_schema(engine)


def load_opportunity_rows(
    engine: Engine,
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return opportunity rows, optionally filtered by ``run_id``."""
    query = """
        SELECT
            o.opportunity_id,
            o.run_id,
            o.agent_id,
            o.snapshot_id,
            o.as_of,
            o.title,
            o.recommendation,
            o.estimated_cash_impact_gbp,
            o.confidence,
            o.segment,
            o.tags,
            o.status,
            o.category,
            o.customer_id,
            o.impact_currency,
            o.time_to_realise_days,
            o.collection_likelihood,
            o.recommended_action,
            o.created_at,
            o.display_id,
            o.tenant_id,
            o.workflow_stage,
            o.owner_role,
            o.owner_user_id,
            o.owner_name,
            o.approver_role,
            o.forecast_impact_gbp,
            o.realised_impact_gbp,
            o.parent_run_id,
            o.source_agent_id,
            o.sla_due_at,
            o.sla_breached,
            COALESCE(
                (
                    SELECT json_agg(e.evidence_id ORDER BY e.created_at)
                    FROM agent_opportunity_evidence e
                    WHERE e.opportunity_id = o.opportunity_id
                ),
                '[]'::json
            ) AS evidence_ids
        FROM agent_opportunity o
    """
    params: dict[str, Any] = {}
    if run_id is not None:
        query += " WHERE o.run_id = :run_id"
        params["run_id"] = run_id
    query += " ORDER BY o.created_at, o.opportunity_id"

    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
