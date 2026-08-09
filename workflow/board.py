"""Action Workflow board queries and detail mutations (Phase 39d/39f)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from cfo_agent.governance.redaction import redact_for_viewer
from cfo_agent.workflow.approvals import load_approval_queue_status
from cfo_agent.workflow.approver_routing import (
    format_approver_role,
    routing_from_row,
)
from cfo_agent.workflow.status_map import UI_STATUSES, to_storage_status

__all__ = [
    "BOARD_COLUMNS",
    "attach_execution_evidence",
    "load_board",
    "load_opportunity_detail",
    "load_opportunity_events",
    "load_sla_breaches",
    "patch_opportunity",
    "serialize_opportunity_row",
]

BOARD_COLUMNS: tuple[str, ...] = (
    "new",
    "under_review",
    "approved",
    "in_progress",
    "completed",
    "rejected",
)

_CARD_SELECT = """
    SELECT
        opportunity_id,
        display_id,
        tenant_id,
        status::text AS status,
        workflow_stage,
        title,
        recommendation,
        estimated_cash_impact_gbp,
        confidence,
        segment,
        owner_role,
        owner_user_id,
        owner_name,
        approver_role,
        forecast_impact_gbp,
        realised_impact_gbp,
        impact_verification_pct,
        verification_status,
        time_to_realise_days,
        rejection_reason,
        reopen_reason,
        notes,
        scope_edits,
        submitted_for_approval_at,
        opened_at,
        approved_at,
        rejected_at,
        execution_started_at,
        completed_at,
        sla_due_at,
        sla_warned_50,
        sla_warned_80,
        sla_breached,
        parent_run_id,
        source_agent_id,
        last_transition_at,
        last_transition_by,
        created_at
    FROM agent_opportunity
"""

_UPDATE_PATCH = text(
    """
    UPDATE agent_opportunity
    SET
        notes = COALESCE(:notes, notes),
        scope_edits = COALESCE(:scope_edits, scope_edits),
        approver_role = COALESCE(:approver_role, approver_role),
        last_transition_at = now(),
        last_transition_by = COALESCE(:actor_id, last_transition_by)
    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
      AND status = 'under_review'::opportunity_status
    RETURNING opportunity_id
    """
).bindparams(
    bindparam("notes", type_=JSONB),
    bindparam("scope_edits", type_=JSONB),
)

_INSERT_EVIDENCE = text(
    """
    INSERT INTO agent_evidence (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        kind,
        payload,
        provenance,
        source_tool_id,
        parent_evidence_id
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        CAST(:kind AS evidence_kind),
        CAST(:payload AS JSONB),
        :provenance,
        :source_tool_id,
        NULL
    )
    RETURNING evidence_id
    """
)

_INSERT_EVIDENCE_LINK = text(
    """
    INSERT INTO agent_opportunity_evidence (
        opportunity_id,
        evidence_id,
        run_id
    ) VALUES (
        CAST(:opportunity_id AS uuid),
        CAST(:evidence_id AS uuid),
        :run_id
    )
    ON CONFLICT (opportunity_id, evidence_id) DO NOTHING
    """
)

_ATTACHABLE_STATUSES = frozenset({"under_review", "approved", "in_progress"})


def load_board(
    engine: Engine,
    *,
    tenant_id: str = "tenant_001",
    owner_role: str | None = None,
    owner_user_id: str | None = None,
    segment: str | None = None,
    parent_run_id: str | None = None,
    status: str | None = None,
    limit: int = 200,
    can_view_sensitive: bool = False,
) -> dict[str, Any]:
    """Return six Kanban columns with cards (product UI status model).

    ``limit`` is applied **per column** so high-priority Under Review cards
    cannot crowd out Approved / In Progress / Completed columns.
    """
    per_column = max(1, min(int(limit), 500))
    where = ["tenant_id = :tenant_id"]
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "limit": per_column,
    }

    if owner_role:
        where.append("owner_role = :owner_role")
        params["owner_role"] = owner_role
    if owner_user_id:
        where.append("owner_user_id = :owner_user_id")
        params["owner_user_id"] = owner_user_id
    if segment:
        where.append("segment = :segment")
        params["segment"] = segment
    if parent_run_id:
        where.append("parent_run_id = :parent_run_id")
        params["parent_run_id"] = parent_run_id
    if status:
        storage = to_storage_status(status)
        where.append("status = CAST(:status AS opportunity_status)")
        params["status"] = storage
    else:
        where.append(
            "status IN ("
            "'new'::opportunity_status,"
            "'under_review'::opportunity_status,"
            "'approved'::opportunity_status,"
            "'in_progress'::opportunity_status,"
            "'completed'::opportunity_status,"
            "'rejected'::opportunity_status"
            ")"
        )

    where_sql = " AND ".join(where)
    count_sql = text(
        f"""
        SELECT status::text AS status, COUNT(*)::int AS n
        FROM agent_opportunity
        WHERE {where_sql}
        GROUP BY status::text
        """
    )
    # Drop limit from count params (unused).
    count_params = {k: v for k, v in params.items() if k != "limit"}

    cards_sql = text(
        f"""
        SELECT * FROM (
            SELECT
                opportunity_id,
                display_id,
                tenant_id,
                status::text AS status,
                workflow_stage,
                title,
                recommendation,
                estimated_cash_impact_gbp,
                confidence,
                segment,
                owner_role,
                owner_user_id,
                owner_name,
                approver_role,
                forecast_impact_gbp,
                realised_impact_gbp,
                impact_verification_pct,
                verification_status,
                time_to_realise_days,
                rejection_reason,
                reopen_reason,
                notes,
                scope_edits,
                submitted_for_approval_at,
                opened_at,
                approved_at,
                rejected_at,
                execution_started_at,
                completed_at,
                sla_due_at,
                sla_warned_50,
                sla_warned_80,
                sla_breached,
                parent_run_id,
                source_agent_id,
                last_transition_at,
                last_transition_by,
                created_at,
                ABS(COALESCE(estimated_cash_impact_gbp, forecast_impact_gbp, 0))
                    * COALESCE(confidence, 0) AS priority_score_proxy,
                ROW_NUMBER() OVER (
                    PARTITION BY status
                    ORDER BY
                        ABS(COALESCE(estimated_cash_impact_gbp, forecast_impact_gbp, 0))
                            * COALESCE(confidence, 0) DESC,
                        created_at DESC,
                        opportunity_id
                ) AS column_rank
            FROM agent_opportunity
            WHERE {where_sql}
        ) ranked
        WHERE column_rank <= :limit
        ORDER BY status, priority_score_proxy DESC, created_at DESC, opportunity_id
        """
    )

    with engine.connect() as conn:
        totals = {key: 0 for key in BOARD_COLUMNS}
        for row in conn.execute(count_sql, count_params).mappings():
            key = to_storage_status(str(row["status"]))
            if key in totals:
                totals[key] = int(row["n"] or 0)
        rows = [dict(row) for row in conn.execute(cards_sql, params).mappings()]

    columns: dict[str, list[dict[str, Any]]] = {key: [] for key in BOARD_COLUMNS}
    for row in rows:
        card = serialize_opportunity_row(row, can_view_sensitive=can_view_sensitive)
        key = to_storage_status(str(row.get("status")))
        if key in columns:
            columns[key].append(card)

    loaded = sum(len(columns[key]) for key in BOARD_COLUMNS)
    return {
        "tenant_id": tenant_id,
        "columns": [
            {
                "status": key,
                "label": _column_label(key),
                "cards": columns[key],
                "total": totals[key],
                "truncated": totals[key] > len(columns[key]),
            }
            for key in BOARD_COLUMNS
        ],
        "totals": totals,
        "card_count": loaded,
        "total_count": sum(totals.values()),
        "limit_per_column": per_column,
    }


def load_opportunity_detail(
    engine: Engine,
    *,
    opportunity_id: str,
    can_view_sensitive: bool = False,
) -> dict[str, Any] | None:
    """Return one opportunity with evidence ids for the detail panel."""
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    f"""
                    {_CARD_SELECT}
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    """
                ),
                {"opportunity_id": opportunity_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        evidence = conn.execute(
            text(
                """
                SELECT evidence_id::text AS evidence_id
                FROM agent_opportunity_evidence
                WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                ORDER BY created_at, evidence_id
                """
            ),
            {"opportunity_id": opportunity_id},
        ).mappings()
        evidence_ids = [str(item["evidence_id"]) for item in evidence]

    detail = serialize_opportunity_row(dict(row), can_view_sensitive=can_view_sensitive)
    detail["evidence_ids"] = evidence_ids
    routing = routing_from_row(dict(row))
    detail["approver_routing"] = routing.as_dict()
    if not detail.get("approver_role"):
        detail["approver_role"] = format_approver_role(routing)
    detail["approval_queue"] = load_approval_queue_status(
        engine, opportunity_id=opportunity_id
    )
    return detail


def attach_execution_evidence(
    engine: Engine,
    *,
    opportunity_id: str,
    actor_id: str | None = None,
    evidence_ids: Sequence[str] | None = None,
    upload_ref: str | None = None,
    note: str | None = None,
) -> dict[str, Any] | None:
    """Link existing evidence and/or create an upload-ref evidence stub.

    Allowed while Under Review, Approved, or In Progress (stages 4–6).
    """
    ids = [str(item).strip() for item in (evidence_ids or []) if str(item).strip()]
    ref = (upload_ref or "").strip() or None
    if not ids and not ref:
        raise ValueError("Provide evidence_ids and/or upload_ref")

    with engine.begin() as conn:
        current = (
            conn.execute(
                text(
                    """
                    SELECT
                        opportunity_id,
                        status::text AS status,
                        run_id,
                        agent_id,
                        snapshot_id,
                        notes,
                        scope_edits
                    FROM agent_opportunity
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    FOR UPDATE
                    """
                ),
                {"opportunity_id": opportunity_id},
            )
            .mappings()
            .first()
        )
        if current is None:
            return None
        status = to_storage_status(str(current["status"]))
        if status not in _ATTACHABLE_STATUSES:
            raise ValueError(
                "Execution evidence can only be attached while status is "
                "under_review, approved, or in_progress"
            )

        run_id = str(current["run_id"])
        linked: list[str] = []

        if ref:
            evidence_id = conn.execute(
                _INSERT_EVIDENCE,
                {
                    "run_id": run_id,
                    "agent_id": str(current["agent_id"] or "workflow"),
                    "snapshot_id": str(current["snapshot_id"] or "workflow-evidence"),
                    "as_of": datetime.now(UTC),
                    "kind": "citation",
                    "payload": json.dumps(
                        {
                            "upload_ref": ref,
                            "note": note,
                            "attached_by": actor_id,
                            "kind": "execution_evidence",
                        },
                        default=str,
                    ),
                    "provenance": "workflow:execution_evidence",
                    "source_tool_id": "workflow.attach_evidence",
                },
            ).scalar_one()
            ids.append(str(evidence_id))

        for evidence_id in ids:
            # Validate evidence exists for this run, or any run matching id.
            row = conn.execute(
                text(
                    """
                    SELECT evidence_id::text AS evidence_id, run_id
                    FROM agent_evidence
                    WHERE evidence_id = CAST(:evidence_id AS uuid)
                    ORDER BY CASE WHEN run_id = :run_id THEN 0 ELSE 1 END, created_at
                    LIMIT 1
                    """
                ),
                {"evidence_id": evidence_id, "run_id": run_id},
            ).mappings().first()
            if row is None:
                raise ValueError(f"evidence_id {evidence_id!r} not found")
            link_run = str(row["run_id"])
            conn.execute(
                _INSERT_EVIDENCE_LINK,
                {
                    "opportunity_id": opportunity_id,
                    "evidence_id": str(row["evidence_id"]),
                    "run_id": link_run,
                },
            )
            linked.append(str(row["evidence_id"]))

        # Mirror upload refs into scope_edits.execution_evidence for drawer UX.
        scope = current.get("scope_edits")
        if not isinstance(scope, dict):
            scope = {}
        else:
            scope = dict(scope)
        exec_ev = scope.get("execution_evidence")
        if not isinstance(exec_ev, list):
            exec_ev = []
        else:
            exec_ev = list(exec_ev)
        if ref:
            exec_ev.append(
                {
                    "upload_ref": ref,
                    "note": note,
                    "actor_id": actor_id,
                    "at": datetime.now(UTC).isoformat(),
                    "evidence_ids": linked,
                }
            )
            scope["execution_evidence"] = exec_ev
            conn.execute(
                text(
                    """
                    UPDATE agent_opportunity
                    SET scope_edits = CAST(:scope_edits AS JSONB),
                        last_transition_at = now(),
                        last_transition_by = COALESCE(:actor_id, last_transition_by)
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    """
                ),
                {
                    "opportunity_id": opportunity_id,
                    "scope_edits": json.dumps(scope, default=str),
                    "actor_id": actor_id,
                },
            )
        elif actor_id:
            conn.execute(
                text(
                    """
                    UPDATE agent_opportunity
                    SET last_transition_at = now(),
                        last_transition_by = :actor_id
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    """
                ),
                {"opportunity_id": opportunity_id, "actor_id": actor_id},
            )

    return load_opportunity_detail(
        engine,
        opportunity_id=opportunity_id,
        can_view_sensitive=True,
    )


def load_opportunity_events(
    engine: Engine,
    *,
    opportunity_id: str,
    limit: int = 100,
    conn: Connection | None = None,
) -> list[dict[str, Any]]:
    """Return workflow transition history for one opportunity.

    Pass an open ``conn`` to reuse an existing connection (avoids a second
    pool checkout when the caller already holds one).
    """
    params = {
        "opportunity_id": opportunity_id,
        "limit": max(1, min(int(limit), 500)),
    }
    sql = text(
        """
        SELECT
            event_id::text AS event_id,
            opportunity_id::text AS opportunity_id,
            from_status,
            to_status,
            from_stage,
            to_stage,
            actor_type,
            actor_id,
            reason,
            payload,
            governance_audit_event_id,
            created_at
        FROM opportunity_workflow_event
        WHERE opportunity_id = CAST(:opportunity_id AS uuid)
        ORDER BY created_at ASC, event_id ASC
        LIMIT :limit
        """
    )

    def _fetch(active: Connection) -> list[dict[str, Any]]:
        rows = active.execute(sql, params).mappings()
        return [_serialize_event(dict(row)) for row in rows]

    if conn is not None:
        return _fetch(conn)
    with engine.connect() as owned:
        return _fetch(owned)


def load_sla_breaches(
    engine: Engine,
    *,
    tenant_id: str = "tenant_001",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return open opportunities that are SLA-breached or past due."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                {_CARD_SELECT}
                WHERE tenant_id = :tenant_id
                  AND status IN (
                      'new'::opportunity_status,
                      'under_review'::opportunity_status,
                      'approved'::opportunity_status,
                      'in_progress'::opportunity_status
                  )
                  AND (
                      sla_breached IS TRUE
                      OR (sla_due_at IS NOT NULL AND sla_due_at < now())
                  )
                ORDER BY sla_due_at NULLS LAST, created_at
                LIMIT :limit
                """
            ),
            {
                "tenant_id": tenant_id,
                "limit": max(1, min(int(limit), 500)),
            },
        ).mappings()
        return [
            serialize_opportunity_row(dict(row), can_view_sensitive=False)
            for row in rows
        ]


def patch_opportunity(
    engine: Engine,
    *,
    opportunity_id: str,
    actor_id: str | None = None,
    notes: Sequence[Any] | None = None,
    scope_edits: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Update notes / scope_edits while status is ``under_review``."""
    if notes is None and scope_edits is None:
        raise ValueError("Provide notes and/or scope_edits to patch")

    with engine.begin() as conn:
        current = (
            conn.execute(
                text(
                    """
                    SELECT
                        status::text AS status,
                        estimated_cash_impact_gbp,
                        forecast_impact_gbp,
                        scope_edits
                    FROM agent_opportunity
                    WHERE opportunity_id = CAST(:opportunity_id AS uuid)
                    FOR UPDATE
                    """
                ),
                {"opportunity_id": opportunity_id},
            )
            .mappings()
            .first()
        )
        if current is None:
            return None
        if to_storage_status(str(current["status"])) != "under_review":
            raise ValueError(
                "Notes and scope edits are only allowed while status is under_review"
            )

        merged_scope = None
        if scope_edits is not None:
            existing = current.get("scope_edits")
            if isinstance(existing, dict):
                merged_scope = {**existing, **dict(scope_edits)}
            else:
                merged_scope = dict(scope_edits)

        routing = routing_from_row(
            dict(current),
            scope_edits=merged_scope if merged_scope is not None else None,
        )
        updated = conn.execute(
            _UPDATE_PATCH,
            {
                "opportunity_id": opportunity_id,
                "notes": list(notes) if notes is not None else None,
                "scope_edits": merged_scope,
                "approver_role": format_approver_role(routing),
                "actor_id": actor_id,
            },
        ).first()
        if updated is None:
            raise ValueError(
                "Opportunity is no longer under_review and cannot be patched"
            )

    return load_opportunity_detail(
        engine,
        opportunity_id=opportunity_id,
        can_view_sensitive=True,
    )


def serialize_opportunity_row(
    row: Mapping[str, Any],
    *,
    can_view_sensitive: bool,
) -> dict[str, Any]:
    """Normalize a DB row into a board/detail JSON card."""
    status = to_storage_status(str(row.get("status") or "new"))
    notes = row.get("notes")
    if not isinstance(notes, list):
        notes = []
    scope = row.get("scope_edits")
    if not isinstance(scope, dict):
        scope = {}

    card: dict[str, Any] = {
        "opportunity_id": str(row["opportunity_id"]),
        "display_id": row.get("display_id"),
        "tenant_id": str(row.get("tenant_id") or "tenant_001"),
        "status": status,
        "workflow_stage": int(row.get("workflow_stage") or 3),
        "title": row.get("title"),
        "recommendation": row.get("recommendation"),
        "estimated_cash_impact_gbp": _float(row.get("estimated_cash_impact_gbp")),
        "confidence": _float(row.get("confidence")),
        "segment": row.get("segment"),
        "owner_role": row.get("owner_role"),
        "owner_user_id": row.get("owner_user_id"),
        "owner_name": row.get("owner_name"),
        "approver_role": row.get("approver_role"),
        "forecast_impact_gbp": _float(row.get("forecast_impact_gbp")),
        "realised_impact_gbp": _float(row.get("realised_impact_gbp")),
        "impact_verification_pct": _float(row.get("impact_verification_pct")),
        "verification_status": row.get("verification_status"),
        "time_to_realise_days": _int(row.get("time_to_realise_days")),
        "due_in_days": _int(row.get("time_to_realise_days")),
        "rejection_reason": row.get("rejection_reason"),
        "reopen_reason": row.get("reopen_reason"),
        "notes": notes,
        "scope_edits": scope,
        "submitted_for_approval_at": _iso(row.get("submitted_for_approval_at")),
        "opened_at": _iso(row.get("opened_at")),
        "approved_at": _iso(row.get("approved_at")),
        "rejected_at": _iso(row.get("rejected_at")),
        "execution_started_at": _iso(row.get("execution_started_at")),
        "completed_at": _iso(row.get("completed_at")),
        "sla_due_at": _iso(row.get("sla_due_at")),
        "sla_warned_50": bool(row.get("sla_warned_50")),
        "sla_warned_80": bool(row.get("sla_warned_80")),
        "sla_breached": bool(row.get("sla_breached")),
        "sla_state": _sla_state(row),
        "parent_run_id": row.get("parent_run_id"),
        "source_agent_id": row.get("source_agent_id"),
        "last_transition_at": _iso(row.get("last_transition_at")),
        "last_transition_by": row.get("last_transition_by"),
        "created_at": _iso(row.get("created_at")),
        "kanban_visible": status in UI_STATUSES,
    }

    if not can_view_sensitive:
        redacted = redact_for_viewer(card, can_view_sensitive=False)
        payload = redacted.payload
        if isinstance(payload, dict):
            card = payload
            card["viewer_redactions"] = list(redacted.paths)
    return card


def _serialize_event(row: Mapping[str, Any]) -> dict[str, Any]:
    payload = row.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "event_id": str(row["event_id"]),
        "opportunity_id": str(row["opportunity_id"]),
        "from_status": row.get("from_status"),
        "to_status": row.get("to_status"),
        "from_stage": _int(row.get("from_stage")),
        "to_stage": _int(row.get("to_stage")),
        "actor_type": row.get("actor_type"),
        "actor_id": row.get("actor_id"),
        "reason": row.get("reason"),
        "payload": payload,
        "governance_audit_event_id": row.get("governance_audit_event_id"),
        "created_at": _iso(row.get("created_at")),
    }


def _column_label(status: str) -> str:
    return {
        "new": "New",
        "under_review": "Under Review",
        "approved": "Approved",
        "in_progress": "In Progress",
        "completed": "Completed",
        "rejected": "Rejected",
    }.get(status, status.replace("_", " ").title())


def _sla_state(row: Mapping[str, Any]) -> str:
    """Board badge hint: ok | warning_50 | warning_80 | breached."""
    if bool(row.get("sla_breached")):
        return "breached"
    if bool(row.get("sla_warned_80")):
        return "warning_80"
    if bool(row.get("sla_warned_50")):
        return "warning_50"
    return "ok"


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
