"""Agent runtime — snapshot hydration, execution context, and hybrid tool wiring."""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine

from cfo_agent.agent.agents.billing_leakage import BillingLeakageAgent
from cfo_agent.agent.agents.cash_forecast import CashForecastAgent
from cfo_agent.agent.agents.cfo_narrative import CfoNarrativeAgent
from cfo_agent.agent.agents.contract_terms import ContractTermsAgent
from cfo_agent.agent.agents.payables import PayablesAgent
from cfo_agent.agent.agents.receivables import (
    RECEIVABLES_AGENT_ID,
    RECEIVABLES_INPUTS,
    RECEIVABLES_TOOLS,
    ReceivablesAgent,
)
from cfo_agent.agent.agents.scenario_simulation import ScenarioSimulationAgent
from cfo_agent.agent.contract import (
    Agent,
    AgentContext,
    AgentInputSpec,
    AgentRun,
    GoalPayload,
    ToolBinding,
)
from cfo_agent.board_pack.polish import CfoNarrativePolisher
from cfo_agent.agent.hydrator import SnapshotHydrator
from cfo_agent.run_store.persist import persist_agent_run
from cfo_agent.tools.agent_roles import granted_roles_for
from cfo_agent.tools.contract import ExecutionContext, ToolInvocation, ToolResult
from cfo_agent.tools.executor import ToolExecutor


def ensure_utc(as_of: datetime) -> datetime:
    """Return a timezone-aware UTC datetime for handler and DB comparisons."""
    return as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=UTC)


def build_execution_context(
    *,
    run_id: str,
    agent_id: str,
    as_of: datetime,
    snapshot_id: str,
    engine: Engine | None = None,
    principal_id: str | None = None,
) -> ExecutionContext:
    """Build tool-layer context for an agent run with secure identity resolution."""
    localized_as_of = ensure_utc(as_of)

    if engine is not None:
        from cfo_agent.identity.resolver import resolve_execution_context_fields, resolve_principal

        resolved = resolve_execution_context_fields(engine, agent_id=agent_id)
        if resolved is not None:
            if principal_id is not None:
                user = resolve_principal(engine, user_id=principal_id)
                if user is None:
                    raise ValueError(
                        "Principal identity context could not be validated for user "
                        f"reference: {principal_id}"
                    )
                return ExecutionContext(
                    run_id=run_id,
                    agent_id=agent_id,
                    granted_roles=user.granted_roles or granted_roles_for(agent_id),
                    principal_id=principal_id,
                    segment_scope=user.segment_scope,
                    can_view_sensitive=user.can_view_sensitive,
                    as_of=localized_as_of,
                    snapshot_id=snapshot_id,
                )
            return ExecutionContext(
                run_id=run_id,
                agent_id=agent_id,
                granted_roles=resolved.granted_roles,
                principal_id=resolved.principal_id,
                segment_scope=resolved.segment_scope,
                can_view_sensitive=resolved.can_view_sensitive,
                as_of=localized_as_of,
                snapshot_id=snapshot_id,
            )

    return ExecutionContext(
        run_id=run_id,
        agent_id=agent_id,
        granted_roles=granted_roles_for(agent_id),
        principal_id=principal_id,
        as_of=localized_as_of,
        snapshot_id=snapshot_id,
    )


def execution_context_from_agent(context: AgentContext) -> ExecutionContext:
    """Derive tool execution context from a hydrated agent snapshot."""
    return build_execution_context(
        run_id=context.run_id,
        agent_id=context.agent_id,
        as_of=context.as_of,
        snapshot_id=context.snapshot_id,
    )


def prepare_tool_input(
    payload: dict[str, Any],
    *,
    as_of: datetime,
) -> dict[str, Any]:
    """Normalize tool input with deep-copy isolation for JSON Schema validation."""
    prepared = copy.deepcopy(payload)
    raw_as_of = prepared.get("as_of")
    if isinstance(raw_as_of, datetime):
        prepared["as_of"] = ensure_utc(raw_as_of).isoformat()
    return prepared


@dataclass(frozen=True)
class HybridRunResult:
    """Outcome of a coarse snapshot + tool drill-down demonstration run."""

    run_id: str
    agent_id: str
    snapshot_id: str
    as_of: datetime
    snapshot_counts: dict[str, int]
    tool_result: ToolResult
    drill_down_narrower: bool


@dataclass
class AgentRuntime:
    """Wires snapshot hydration to the Phase 4 tool executor on one engine pool."""

    engine: Engine
    executor: ToolExecutor
    hydrator: SnapshotHydrator
    cfo_narrative_polisher: CfoNarrativePolisher | None = None
    cfo_narrative_llm_enabled: bool | None = None

    def hydrate_inputs(
        self,
        inputs: list[AgentInputSpec],
        *,
        run_id: str,
        agent_id: str,
        snapshot_id: str,
        as_of: datetime,
    ) -> AgentContext:
        """Hydrate declared inputs and attach snapshot capture metadata."""
        localized_as_of = ensure_utc(as_of)
        data = self.hydrator.hydrate(inputs, as_of=localized_as_of)
        snapshot_captured_at = self.hydrator.estimate_snapshot_captured_at(
            as_of=localized_as_of
        )
        return AgentContext(
            run_id=run_id,
            agent_id=agent_id,
            snapshot_id=snapshot_id,
            as_of=localized_as_of,
            snapshot_captured_at=snapshot_captured_at,
            data=data,
        )

    def invoke_tool(
        self,
        invocation: ToolInvocation,
        *,
        run_id: str,
        agent_id: str,
        as_of: datetime,
        snapshot_id: str,
        allowed_tools: tuple[ToolBinding, ...],
    ) -> ToolResult:
        ctx = build_execution_context(
            run_id=run_id,
            agent_id=agent_id,
            as_of=as_of,
            snapshot_id=snapshot_id,
            engine=self.engine,
        )
        prepared = prepare_tool_input(invocation.input, as_of=ctx.as_of)
        return self.executor.invoke(
            invocation.model_copy(update={"input": prepared}),
            ctx,
            allowed_tools,
        )

    def invoke_tool_for_agent(
        self,
        agent: Agent,
        context: AgentContext,
        invocation: ToolInvocation,
    ) -> ToolResult:
        """Invoke a tool using audit fields propagated from ``AgentContext``."""
        return self.invoke_tool(
            invocation,
            run_id=context.run_id,
            agent_id=context.agent_id,
            as_of=context.as_of,
            snapshot_id=context.snapshot_id,
            allowed_tools=tuple(agent.tools),
        )

    def _bind_agent_runtime(self, agent: Agent) -> None:
        bind = getattr(agent, "bind_runtime", None)
        if callable(bind):
            bind(self)
        bind_polisher = getattr(agent, "bind_narrative_polisher", None)
        if callable(bind_polisher):
            bind_polisher(
                self.cfo_narrative_polisher,
                llm_enabled=self.cfo_narrative_llm_enabled,
            )

    def run(
        self,
        agent: Agent,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
        parent_run_id: str | None = None,
        tenant_id: str | None = None,
        requested_by: str | None = None,
        trigger_kind: str = "manual",
        trigger_source: str = "manual",
        record_episode: bool = True,
    ) -> AgentRun:
        """Hydrate declared inputs and invoke the agent over the snapshot."""
        raw_as_of = as_of or datetime.now(UTC)
        effective_as_of = ensure_utc(raw_as_of)
        effective_snapshot_id = snapshot_id or f"snap-{uuid.uuid4().hex[:12]}"
        effective_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
        self._bind_agent_runtime(agent)
        context = self.hydrate_inputs(
            list(agent.inputs),
            run_id=effective_run_id,
            agent_id=agent.id,
            snapshot_id=effective_snapshot_id,
            as_of=effective_as_of,
        )
        run_result = agent.run(goal, context)

        from cfo_agent.scheduler.sla import compute_run_duration_ms, evaluate_sla

        dispatch = evaluate_sla(
            trigger_kind=trigger_kind,
            trigger_source=trigger_source,
            duration_ms=compute_run_duration_ms(
                started_at=run_result.started_at,
                finished_at=run_result.finished_at,
            ),
            agent_id=agent.id,
        )
        persist_agent_run(
            self.engine,
            run_result,
            context=context,
            dispatch=dispatch,
            parent_run_id=parent_run_id,
            tenant_id=tenant_id,
            requested_by=requested_by,
        )
        if record_episode:
            from cfo_agent.memory.record import record_episodic_episode

            record_episodic_episode(
                self.engine,
                agent_id=run_result.agent_id,
                goal=goal,
                run=run_result,
            )
        return run_result

    def run_child(
        self,
        agent: Agent,
        goal: GoalPayload,
        *,
        parent_run_id: str,
        snapshot_id: str,
        as_of: datetime,
        tenant_id: str | None = None,
        requested_by: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run a specialist agent under an orchestrator parent run."""
        effective_run_id = run_id or f"{parent_run_id}-{agent.id}-{uuid.uuid4().hex[:8]}"
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=effective_run_id,
            parent_run_id=parent_run_id,
            tenant_id=tenant_id,
            requested_by=requested_by,
            trigger_kind="orchestrated",
            trigger_source=parent_run_id,
            record_episode=False,
        )

    def run_orchestrator(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the Working Capital Orchestrator end-to-end (spec §11.1)."""
        from cfo_agent.agent.agents.orchestrator import new_orchestrator_run_id
        from cfo_agent.agent.registry import WORKING_CAPITAL_ORCHESTRATOR_ID, get_agent

        agent = get_agent(WORKING_CAPITAL_ORCHESTRATOR_ID)
        effective_run_id = run_id
        if effective_run_id is None and isinstance(goal, dict):
            effective_run_id = goal.get("run_id")
        effective_run_id = effective_run_id or new_orchestrator_run_id()
        tenant_id = goal.get("tenant_id") if isinstance(goal, dict) else None
        requested_by = goal.get("requested_by") if isinstance(goal, dict) else None
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=effective_run_id,
            tenant_id=tenant_id,
            requested_by=requested_by,
        )

    def run_receivables(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic receivables agent end-to-end."""
        agent = ReceivablesAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_payables(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic payables agent end-to-end."""
        agent = PayablesAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_cash_forecast(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic cash forecast agent end-to-end."""
        agent = CashForecastAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_billing_leakage(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic billing leakage agent end-to-end."""
        agent = BillingLeakageAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_contract_terms(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic contract terms agent end-to-end."""
        agent = ContractTermsAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_scenario_simulation(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Run the deterministic scenario simulation agent end-to-end."""
        agent = ScenarioSimulationAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
        )

    def run_cfo_narrative(
        self,
        goal: GoalPayload,
        *,
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentRun:
        """Regenerate a CFO narrative draft with manual-trigger SLA metadata."""
        agent = CfoNarrativeAgent()
        return self.run(
            agent,
            goal,
            as_of=as_of,
            snapshot_id=snapshot_id,
            run_id=run_id,
            trigger_kind="manual",
            trigger_source="regenerate",
        )

    def run_receivables_hybrid_demo(
        self,
        *,
        customer_id: str | None = None,
        ageing_bucket: str = "90+",
        as_of: datetime | None = None,
        snapshot_id: str | None = None,
        run_id: str | None = None,
    ) -> HybridRunResult:
        """Prove hybrid flow: coarse snapshot then narrower read_ar_ledger drill-down."""
        raw_as_of = as_of or datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)
        effective_as_of = ensure_utc(raw_as_of)
        effective_snapshot_id = snapshot_id or f"snap-{uuid.uuid4().hex[:12]}"
        effective_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"

        context = self.hydrate_inputs(
            list(RECEIVABLES_INPUTS),
            run_id=effective_run_id,
            agent_id=RECEIVABLES_AGENT_ID,
            snapshot_id=effective_snapshot_id,
            as_of=effective_as_of,
        )
        snapshot_counts = {
            key: len(rows) for key, rows in context.data.items() if isinstance(rows, list)
        }

        tool_input: dict[str, Any] = {"ageing_bucket": ageing_bucket, "limit": 500}
        if customer_id is not None:
            tool_input["customer_id"] = customer_id

        tool_result = self.invoke_tool(
            ToolInvocation(tool_id="read_ar_ledger", input=tool_input),
            run_id=context.run_id,
            agent_id=context.agent_id,
            as_of=context.as_of,
            snapshot_id=context.snapshot_id,
            allowed_tools=tuple(RECEIVABLES_TOOLS),
        )

        coarse_ar = len(context.data.get("invoice_ar", []))
        drill_ar = tool_result.output.get("metadata", {}).get("record_count", 0)
        drill_down_narrower = drill_ar <= coarse_ar

        return HybridRunResult(
            run_id=effective_run_id,
            agent_id=RECEIVABLES_AGENT_ID,
            snapshot_id=effective_snapshot_id,
            as_of=effective_as_of,
            snapshot_counts=snapshot_counts,
            tool_result=tool_result,
            drill_down_narrower=drill_down_narrower,
        )
