"""Persist signed agent-run audit events."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import Engine, text

import config
from cfo_agent.agent.contract import AgentContext, AgentRun
from cfo_agent.run_store.signing import seal_agent_run, signing_key_from_env
from cfo_agent.scheduler.sla import RunDispatchMetadata

logger = logging.getLogger(__name__)

_INSERT = text(
    """
    INSERT INTO agent_run (
        run_id,
        agent_id,
        agent_version,
        snapshot_id,
        as_of,
        status,
        goal,
        output,
        error,
        started_at,
        finished_at,
        audit_hash,
        signature,
        trigger_kind,
        trigger_source,
        duration_ms,
        sla_target_seconds,
        sla_breached,
        parent_run_id,
        tenant_id,
        requested_by
    ) VALUES (
        :run_id,
        :agent_id,
        :agent_version,
        :snapshot_id,
        :as_of,
        :status,
        CAST(:goal AS JSONB),
        CAST(:output AS JSONB),
        :error,
        :started_at,
        :finished_at,
        :audit_hash,
        :signature,
        :trigger_kind,
        :trigger_source,
        :duration_ms,
        :sla_target_seconds,
        :sla_breached,
        :parent_run_id,
        :tenant_id,
        :requested_by
    )
    ON CONFLICT (run_id) DO UPDATE SET
        agent_id = EXCLUDED.agent_id,
        agent_version = EXCLUDED.agent_version,
        snapshot_id = EXCLUDED.snapshot_id,
        as_of = EXCLUDED.as_of,
        status = EXCLUDED.status,
        goal = EXCLUDED.goal,
        output = EXCLUDED.output,
        error = EXCLUDED.error,
        started_at = EXCLUDED.started_at,
        finished_at = EXCLUDED.finished_at,
        audit_hash = EXCLUDED.audit_hash,
        signature = EXCLUDED.signature,
        trigger_kind = EXCLUDED.trigger_kind,
        trigger_source = EXCLUDED.trigger_source,
        duration_ms = EXCLUDED.duration_ms,
        sla_target_seconds = EXCLUDED.sla_target_seconds,
        sla_breached = EXCLUDED.sla_breached,
        parent_run_id = EXCLUDED.parent_run_id,
        tenant_id = EXCLUDED.tenant_id,
        requested_by = EXCLUDED.requested_by
    """
)


def persist_agent_run(
    engine: Engine,
    run: AgentRun,
    *,
    context: AgentContext,
    signing_key: str | None = None,
    dispatch: RunDispatchMetadata | None = None,
    parent_run_id: str | None = None,
    tenant_id: str | None = None,
    requested_by: str | None = None,
) -> None:
    """Write a signed audit row for ``run``; logs and swallows DB errors."""
    effective_key = signing_key_from_env(
        signing_key or config.AGENT_RUN_SIGNING_KEY or None,
        allow_dev_fallback=config.ALLOW_DEV_AGENT_RUN_SIGNING,
    )
    audit_hash, signature = seal_agent_run(run, context=context, signing_key=effective_key)

    params: dict[str, Any] = {
        "run_id": run.run_id,
        "agent_id": run.agent_id,
        "agent_version": run.agent_version,
        "snapshot_id": context.snapshot_id,
        "as_of": context.as_of,
        "status": run.status.value,
        "goal": json.dumps(run.goal),
        "output": json.dumps(run.output) if run.output is not None else None,
        "error": run.error,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "audit_hash": audit_hash,
        "signature": signature,
        "trigger_kind": dispatch.trigger_kind if dispatch else None,
        "trigger_source": dispatch.trigger_source if dispatch else None,
        "duration_ms": dispatch.duration_ms if dispatch else None,
        "sla_target_seconds": dispatch.sla_target_seconds if dispatch else None,
        "sla_breached": dispatch.sla_breached if dispatch else None,
        "parent_run_id": parent_run_id,
        "tenant_id": tenant_id,
        "requested_by": requested_by,
    }

    try:
        with engine.begin() as conn:
            conn.execute(_INSERT, params)
    except Exception as exc:
        logger.error(
            "Failed to persist agent run audit for run %s: %s",
            run.run_id,
            exc,
            exc_info=exc,
        )
