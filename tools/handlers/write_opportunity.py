"""write_opportunity — persist recommendations linked to evidence subgraphs."""

from __future__ import annotations

import json

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import serialize_row
from cfo_agent.workflow.migrate import allocate_display_id
from cfo_agent.workflow.status_map import (
    default_workflow_stage,
    to_legacy_status,
    to_storage_status,
)

_TOOL_ID = "write_opportunity"

_DEFAULT_MIN_CONFIDENCE_AUTO = 0.85
_DEFAULT_MIN_CASH_IMPACT_GBP = 25_000.0

_INSERT_OPPORTUNITY = text(
    """
    INSERT INTO agent_opportunity (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        title,
        recommendation,
        estimated_cash_impact_gbp,
        confidence,
        segment,
        tags,
        status,
        category,
        customer_id,
        impact_currency,
        time_to_realise_days,
        collection_likelihood,
        recommended_action,
        display_id,
        tenant_id,
        workflow_stage,
        forecast_impact_gbp,
        source_agent_id,
        owner_role,
        owner_user_id,
        owner_name,
        parent_run_id
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :title,
        :recommendation,
        :estimated_cash_impact_gbp,
        :confidence,
        :segment,
        CAST(:tags AS JSONB),
        CAST(:status AS opportunity_status),
        :category,
        :customer_id,
        COALESCE(:impact_currency, 'GBP'),
        :time_to_realise_days,
        :collection_likelihood,
        CAST(:recommended_action AS JSONB),
        :display_id,
        :tenant_id,
        :workflow_stage,
        :forecast_impact_gbp,
        :source_agent_id,
        :owner_role,
        :owner_user_id,
        :owner_name,
        :parent_run_id
    )
    RETURNING opportunity_id, status, display_id, created_at
    """
)

_INSERT_EVIDENCE_LINK = text(
    """
    INSERT INTO agent_opportunity_evidence (
        opportunity_id,
        evidence_id,
        run_id
    ) VALUES (
        :opportunity_id,
        :evidence_id,
        :run_id
    )
    """
)


def resolve_opportunity_status(
    *,
    confidence: float | None,
    estimated_cash_impact_gbp: float | None,
    min_confidence_auto: float = _DEFAULT_MIN_CONFIDENCE_AUTO,
    min_cash_impact_gbp: float | None = _DEFAULT_MIN_CASH_IMPACT_GBP,
    action_type: str | None = None,
) -> str:
    """Map confidence and cash impact to an opportunity lifecycle status."""
    if action_type == "credit_review":
        return "pending_approval"
    if confidence is None or confidence < min_confidence_auto:
        return "pending_approval"
    if (
        min_cash_impact_gbp is not None
        and estimated_cash_impact_gbp is not None
        and estimated_cash_impact_gbp > min_cash_impact_gbp
    ):
        return "pending_approval"
    return "approved"


def make_write_opportunity_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        opportunity = input_payload["opportunity"]
        if not isinstance(opportunity, dict):
            raise ValueError("opportunity must be a JSON object")

        title = opportunity["title"]
        recommendation = opportunity["recommendation"]
        estimated_cash_impact_gbp = opportunity.get("estimated_cash_impact_gbp")
        confidence = opportunity.get("confidence")
        segment = opportunity.get("segment")
        tags = opportunity.get("tags") or []
        if not isinstance(tags, list):
            raise ValueError("opportunity.tags must be an array")

        category = opportunity.get("category")
        customer_id = opportunity.get("customer_id")
        impact_currency = opportunity.get("impact_currency")
        time_to_realise_days = opportunity.get("time_to_realise_days")
        collection_likelihood = opportunity.get("collection_likelihood")
        recommended_action = opportunity.get("recommended_action")
        if recommended_action is not None and not isinstance(recommended_action, dict):
            raise ValueError("opportunity.recommended_action must be a JSON object")

        raw_evidence_ids = input_payload.get("evidence_ids") or []
        if not isinstance(raw_evidence_ids, list):
            raise ValueError("evidence_ids must be an array")

        min_confidence_auto = input_payload.get(
            "min_confidence_auto",
            _DEFAULT_MIN_CONFIDENCE_AUTO,
        )
        min_cash_impact_gbp = input_payload.get(
            "min_cash_impact_gbp",
            _DEFAULT_MIN_CASH_IMPACT_GBP,
        )
        force_status = input_payload.get("force_status")

        if force_status is not None:
            resolved_status = str(force_status)
        elif opportunity.get("category") == "diagnostic":
            resolved_status = str(opportunity.get("status") or "error")
        else:
            action_type = None
            if isinstance(recommended_action, dict):
                action_type = recommended_action.get("action_type")
            resolved_status = resolve_opportunity_status(
                confidence=confidence,
                estimated_cash_impact_gbp=estimated_cash_impact_gbp,
                min_confidence_auto=min_confidence_auto,
                min_cash_impact_gbp=min_cash_impact_gbp,
                action_type=action_type,
            )

        # Phase 39a: persist canonical UI statuses; return legacy aliases to callers.
        storage_status = to_storage_status(resolved_status)
        tenant_id = str(
            opportunity.get("tenant_id")
            or getattr(ctx, "tenant_id", None)
            or "tenant_001"
        )
        owner_role = None
        owner_user_id = None
        owner_name = None
        if isinstance(recommended_action, dict):
            owner_role = recommended_action.get("owner_role")
            owner_user_id = recommended_action.get("owner_user_id")
            owner_name = recommended_action.get("owner_name")
        owner_role = opportunity.get("owner_role") or owner_role
        owner_user_id = opportunity.get("owner_user_id") or owner_user_id
        owner_name = opportunity.get("owner_name") or owner_name
        parent_run_id = opportunity.get("parent_run_id") or getattr(
            ctx, "parent_run_id", None
        )
        workflow_stage = int(
            opportunity.get("workflow_stage")
            or default_workflow_stage(storage_status)
        )

        with engine.begin() as conn:
            display_id = allocate_display_id(conn, tenant_id=tenant_id)
            row = (
                conn.execute(
                    _INSERT_OPPORTUNITY,
                    {
                        "run_id": ctx.run_id,
                        "agent_id": ctx.agent_id,
                        "snapshot_id": ctx.snapshot_id,
                        "as_of": ctx.as_of,
                        "title": title,
                        "recommendation": recommendation,
                        "estimated_cash_impact_gbp": estimated_cash_impact_gbp,
                        "confidence": confidence,
                        "segment": segment,
                        "tags": json.dumps(tags),
                        "status": storage_status,
                        "category": category,
                        "customer_id": customer_id,
                        "impact_currency": impact_currency,
                        "time_to_realise_days": time_to_realise_days,
                        "collection_likelihood": collection_likelihood,
                        "recommended_action": (
                            json.dumps(recommended_action)
                            if recommended_action is not None
                            else None
                        ),
                        "display_id": display_id,
                        "tenant_id": tenant_id,
                        "workflow_stage": workflow_stage,
                        "forecast_impact_gbp": estimated_cash_impact_gbp,
                        "source_agent_id": ctx.agent_id,
                        "owner_role": owner_role,
                        "owner_user_id": owner_user_id,
                        "owner_name": owner_name,
                        "parent_run_id": parent_run_id,
                    },
                )
                .mappings()
                .one()
            )

            opportunity_id = row["opportunity_id"]
            if raw_evidence_ids:
                evidence_mappings = [
                    {
                        "opportunity_id": opportunity_id,
                        "evidence_id": evidence_id,
                        "run_id": ctx.run_id,
                    }
                    for evidence_id in raw_evidence_ids
                ]
                conn.execute(_INSERT_EVIDENCE_LINK, evidence_mappings)

        serialized = serialize_row(dict(row))
        return {
            "opportunity_id": str(serialized["opportunity_id"]),
            # Compatibility shim: specialists / tests still expect pending_approval.
            "status": to_legacy_status(str(serialized["status"])),
            "linked_evidence_count": len(raw_evidence_ids),
        }

    return handler
