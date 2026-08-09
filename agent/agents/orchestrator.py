"""Working Capital Orchestrator — coordinates specialist agents (spec §11.1)."""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any, Final, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cfo_agent.agent.contract import (
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    JsonSchema,
    ManualTrigger,
    ToolBinding,
    Trigger,
)
from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    DATA_QUALITY_AGENT_ID,
    GOVERNANCE_AUDIT_AGENT_ID,
    IMPLEMENTED_SPECIALIST_IDS,
    ORCHESTRATOR_MANAGED_AGENTS,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    WORKING_CAPITAL_ORCHESTRATOR_ID,
    get_agent,
    is_agent_implemented,
    resolve_spec_agent_id,
)
from cfo_agent.orchestration.consolidate import (
    consolidate_opportunities,
    extract_opportunity_pool_from_child_runs,
)
from cfo_agent.workflow.emit import emit_batch

logger = logging.getLogger(__name__)

_DEFAULT_DQ_THRESHOLD: Final[float] = 0.65


class AnalysisScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    entities: list[str] = Field(default_factory=list)
    period_start: str | None = None
    period_end: str | None = None
    currency: str = "GBP"
    segment: str = "Enterprise"


class OrchestratorGoal(BaseModel):
    """Typed goal aligned with spec §11.1 sample input."""

    model_config = ConfigDict(frozen=True)

    run_id: str | None = None
    tenant_id: str = "tenant_001"
    requested_by: str = "cfo_user_001"
    analysis_scope: AnalysisScope = Field(default_factory=AnalysisScope)
    agents_requested: list[str] = Field(default_factory=list)
    materiality_threshold: float = Field(default=25_000.0, ge=0.0)
    approval_policy: str = "human_approval_required"
    data_quality_threshold: float = Field(default=_DEFAULT_DQ_THRESHOLD, ge=0.0, le=1.0)
    # Phase 39c — land consolidated opportunities on the Action Workflow board.
    emit_to_workflow_board: bool = True
    queue_workflow_reviews: bool = False
    # Optional cross-agent snapshots for CFO narrative synthesis. A cash-forecast
    # child output takes precedence when one is run in this orchestration.
    forecast_snapshot: dict[str, Any] | None = None
    scenario: dict[str, Any] | None = None

    @field_validator("data_quality_threshold")
    @classmethod
    def _normalize_dq_threshold(cls, value: float) -> float:
        return round(max(0.0, min(1.0, value)), 4)

    @field_validator("materiality_threshold")
    @classmethod
    def _normalize_materiality_threshold(cls, value: float) -> float:
        return round(max(0.0, value), 2)


class WorkingCapitalOrchestratorAgent:
    """Coordinates DQ → specialists → consolidate → governance → narrative."""

    def __init__(self) -> None:
        self._runtime: Any | None = None

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def id(self) -> str:
        return WORKING_CAPITAL_ORCHESTRATOR_ID

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return ()

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return ()

    @property
    def goal_schema(self) -> JsonSchema:
        return OrchestratorGoal.model_json_schema()

    @property
    def output_schema(self) -> JsonSchema:
        return {
            "type": "object",
            "required": [
                "run_id",
                "status",
                "total_cash_opportunity",
                "currency",
                "confidence_score",
                "opportunities_created",
                "actions_requiring_approval",
                "high_risk_items",
                "data_quality_score",
                "summary",
            ],
        }

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [ManualTrigger()]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            currency="GBP",
            min_impact_threshold=25_000,
        )

    def _require_runtime(self) -> Any:
        if self._runtime is None:
            raise RuntimeError("Orchestrator runtime is not bound")
        return self._runtime

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        if self._runtime is None:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error="Orchestrator runtime is not bound",
            )

        try:
            return self._run_orchestration(goal, context, started_at=started_at)
        except Exception as exc:
            logger.exception(
                "Critical fault in orchestrator run cycle for parent %s",
                context.run_id,
            )
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error=f"Orchestration fatal pipeline crash: {exc!s}",
            )

    def _run_orchestration(
        self,
        goal: dict[str, Any],
        context: AgentContext,
        *,
        started_at: datetime,
    ) -> AgentRun:
        spec = OrchestratorGoal.model_validate(goal)
        warnings: list[str] = []
        child_runs_in_memory: list[dict[str, Any]] = []
        runtime = self._require_runtime()

        dq_run = runtime.run_child(
            get_agent(DATA_QUALITY_AGENT_ID),
            {
                "pass_threshold": spec.data_quality_threshold,
                "analysis_scope": spec.analysis_scope.model_dump(),
            },
            parent_run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            as_of=context.as_of,
            tenant_id=spec.tenant_id,
            requested_by=spec.requested_by,
        )
        dq_output = dq_run.output or {}
        data_quality_score = float(
            dq_output.get("overall_score")
            or dq_output.get("data_quality_score")
            or 0.0
        )
        dq_passed = bool(dq_output.get("passed"))
        dq_warning_messages = [
            str(item.get("issue") or item)
            for item in (dq_output.get("warnings") or [])
            if item
        ]
        warnings.extend(dq_warning_messages)

        if not dq_passed:
            warnings.append(
                "Data quality below threshold; specialist agents were not run."
            )
            if dq_output.get("recommendation"):
                warnings.append(str(dq_output["recommendation"]))
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.COMPLETED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                output=self._build_output(
                    spec=spec,
                    context=context,
                    status="completed_with_warnings",
                    data_quality_score=data_quality_score,
                    opportunities=[],
                    governance={
                        "passed": False,
                        "violations": dq_output.get("exceptions", []),
                    },
                    narrative={},
                    warnings=warnings,
                    child_summaries=[],
                    data_quality=dq_output,
                ),
            )

        specialists, specialist_warnings = self._specialists_to_run(spec.agents_requested)
        warnings.extend(specialist_warnings)
        disabled = {
            str(item)
            for item in (dq_output.get("disabled_use_cases") or [])
            if item
        }
        if disabled:
            before = list(specialists)
            specialists = [agent_id for agent_id in specialists if agent_id not in disabled]
            for agent_id in before:
                if agent_id in disabled:
                    warnings.append(f"Use case disabled by data quality: {agent_id}")
        if (
            dq_output.get("recommendation")
            and dq_output.get("status") == "passed_with_warnings"
        ):
            warnings.append(str(dq_output["recommendation"]))

        sibling_forecast_for_payables: dict[str, Any] | None = None
        parallel_specialists = list(specialists)
        if (
            CASH_FORECAST_AGENT_ID in parallel_specialists
            and PAYABLES_AGENT_ID in parallel_specialists
        ):
            try:
                cash_forecast_summary = self._run_specialist(
                    CASH_FORECAST_AGENT_ID,
                    spec,
                    context,
                )
                child_runs_in_memory.append(cash_forecast_summary)
                cash_forecast_output = cash_forecast_summary.get("output") or {}
                inline_forecast = cash_forecast_output.get("forecast")
                if isinstance(inline_forecast, dict):
                    sibling_forecast_for_payables = inline_forecast
                else:
                    warnings.append(
                        "Cash forecast pre-run completed without forecast envelope; "
                        "payables urgency weighting skipped."
                    )
            except Exception as exc:
                logger.exception(
                    "Cash forecast pre-run failed for parent %s",
                    context.run_id,
                )
                warnings.append(f"Cash forecast pre-run failed: {exc!s}")
                warnings.append(
                    "Payables running without sibling forecast after cash forecast "
                    "pre-run failure."
                )
                child_runs_in_memory.append(
                    _failed_child_summary(CASH_FORECAST_AGENT_ID, error=str(exc))
                )
            parallel_specialists = [
                agent_id
                for agent_id in parallel_specialists
                if agent_id != CASH_FORECAST_AGENT_ID
            ]

        if parallel_specialists:
            with ThreadPoolExecutor(max_workers=len(parallel_specialists)) as pool:
                futures = {
                    pool.submit(
                        self._run_specialist,
                        agent_id,
                        spec,
                        context,
                        sibling_forecast_for_payables
                        if agent_id == PAYABLES_AGENT_ID
                        else None,
                    ): agent_id
                    for agent_id in parallel_specialists
                }
                for future in as_completed(futures):
                    target_agent_id = futures[future]
                    try:
                        child_runs_in_memory.append(future.result())
                    except Exception as exc:
                        logger.exception(
                            "Specialist worker %s failed for parent run %s",
                            target_agent_id,
                            context.run_id,
                        )
                        warnings.append(
                            f"Specialist worker {target_agent_id} failed: {exc!s}"
                        )
                        child_runs_in_memory.append(
                            _failed_child_summary(target_agent_id, error=str(exc))
                        )

        if CASH_FORECAST_AGENT_ID in specialists:
            opportunity_pool = extract_opportunity_pool_from_child_runs(
                child_runs_in_memory,
            )
            if opportunity_pool:
                try:
                    overlay_summary = self._run_specialist(
                        CASH_FORECAST_AGENT_ID,
                        spec,
                        context,
                        opportunity_pool=opportunity_pool,
                    )
                    child_runs_in_memory = [
                        run
                        for run in child_runs_in_memory
                        if str(run.get("agent_id")) != CASH_FORECAST_AGENT_ID
                    ]
                    child_runs_in_memory.append(overlay_summary)
                except Exception as exc:
                    logger.exception(
                        "Cash forecast opportunity-pool overlay failed for parent %s",
                        context.run_id,
                    )
                    warnings.append(f"Cash forecast opportunity-pool overlay failed: {exc!s}")

        opportunities = consolidate_opportunities(
            child_runs_in_memory,
            materiality_threshold=spec.materiality_threshold,
        )

        # Phase 39c — stages 1–3 complete → board cards as New.
        if spec.emit_to_workflow_board and opportunities:
            engine = getattr(runtime, "engine", None)
            emit_result = emit_batch(
                engine,
                opportunities,
                parent_run_id=context.run_id,
                tenant_id=spec.tenant_id,
                snapshot_id=context.snapshot_id,
                actor_id=self.id,
                queue_workflow_reviews=spec.queue_workflow_reviews,
            )
            opportunities = emit_result.opportunities
            if emit_result.errors:
                warnings.extend(emit_result.errors)
            if emit_result.emitted:
                logger.info(
                    "Emitted %s workflow board cards for parent %s",
                    emit_result.emitted,
                    context.run_id,
                )

        governance_output: dict[str, Any]
        try:
            governance_run = runtime.run_child(
                get_agent(GOVERNANCE_AUDIT_AGENT_ID),
                {
                    "opportunities": opportunities,
                    "materiality_threshold": spec.materiality_threshold,
                    "approval_policy": spec.approval_policy,
                    "analysis_scope": spec.analysis_scope.model_dump(),
                    "queue_approvals": spec.queue_workflow_reviews,
                },
                parent_run_id=context.run_id,
                snapshot_id=context.snapshot_id,
                as_of=context.as_of,
                tenant_id=spec.tenant_id,
                requested_by=spec.requested_by,
            )
            governance_output = governance_run.output or {}
            if not governance_output.get("passed", True):
                warnings.append("Governance policy violations detected.")
        except Exception as exc:
            logger.exception(
                "Governance policy evaluation failed for parent %s",
                context.run_id,
            )
            warnings.append(f"Governance analysis service unavailable: {exc!s}")
            governance_output = {
                "passed": False,
                "actions_requiring_approval": 0,
                "high_risk_items": 1,
                "audit_logged": False,
                "decisions": [],
                "violations": [f"Governance analysis service unavailable: {exc!s}"],
            }

        narrative_output: dict[str, Any] = {}
        if self._should_run_narrative(spec.agents_requested):
            try:
                forecast_snapshot = _forecast_snapshot_for_narrative(
                    child_runs_in_memory,
                    fallback=spec.forecast_snapshot,
                )

                total = sum(
                    float(item.get("estimated_cash_impact_gbp") or 0.0)
                    for item in opportunities
                )
                confidence = _average_confidence(opportunities)
                narrative_run = runtime.run_child(
                    get_agent(CFO_NARRATIVE_AGENT_ID),
                    {
                        "opportunities": opportunities,
                        "total_cash_opportunity": total,
                        "currency": spec.analysis_scope.currency,
                        "confidence_score": confidence,
                        "data_quality_score": data_quality_score,
                        "data_quality": dq_output,
                        "data_quality_warnings": dq_output.get("warnings") or [],
                        "forecast_snapshot": forecast_snapshot,
                        "scenario": spec.scenario,
                    },
                    parent_run_id=context.run_id,
                    snapshot_id=context.snapshot_id,
                    as_of=context.as_of,
                    tenant_id=spec.tenant_id,
                    requested_by=spec.requested_by,
                )
                narrative_output = narrative_run.output or {}
            except Exception as exc:
                logger.exception(
                    "Narrative compilation failed for parent %s",
                    context.run_id,
                )
                warnings.append(f"Narrative engine analysis layer skipped: {exc!s}")

        status = "completed_with_warnings" if warnings else "completed"
        actions_requiring_approval = int(
            governance_output.get("actions_requiring_approval") or 0
        )
        run_status = (
            AgentRunStatus.NEEDS_APPROVAL
            if actions_requiring_approval > 0
            else AgentRunStatus.COMPLETED
        )

        child_summaries = _presentation_child_summaries(child_runs_in_memory)

        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=run_status,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            goal=goal,
            output=self._build_output(
                spec=spec,
                context=context,
                status=status,
                data_quality_score=data_quality_score,
                opportunities=opportunities,
                governance=governance_output,
                narrative=narrative_output,
                warnings=warnings,
                child_summaries=child_summaries,
                data_quality=dq_output,
            ),
        )

    def _run_specialist(
        self,
        agent_id: str,
        spec: OrchestratorGoal,
        context: AgentContext,
        sibling_forecast: dict[str, Any] | None = None,
        opportunity_pool: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        runtime = self._require_runtime()
        child_goal = self._child_goal_for(agent_id, spec)
        child_goal["parent_run_id"] = context.run_id
        if agent_id == PAYABLES_AGENT_ID and sibling_forecast is not None:
            child_goal["sibling_forecast"] = sibling_forecast
        if agent_id == CASH_FORECAST_AGENT_ID and opportunity_pool:
            child_goal["opportunity_pool"] = opportunity_pool
        child_run = runtime.run_child(
            get_agent(agent_id),
            child_goal,
            parent_run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            as_of=context.as_of,
            tenant_id=spec.tenant_id,
            requested_by=spec.requested_by,
        )
        return {
            "agent_id": child_run.agent_id,
            "run_id": child_run.run_id,
            "status": child_run.status.value,
            "output": child_run.output,
            "started_at": child_run.started_at,
            "finished_at": child_run.finished_at,
        }

    @staticmethod
    def _specialists_to_run(agents_requested: list[str]) -> tuple[list[str], list[str]]:
        warnings: list[str] = []
        if not agents_requested:
            return list(IMPLEMENTED_SPECIALIST_IDS), warnings

        ordered: list[str] = []
        seen: set[str] = set()
        for raw in agents_requested:
            if not isinstance(raw, str) or not raw.strip():
                warnings.append(f"ignored invalid agents_requested entry: {raw!r}")
                continue

            agent_id = resolve_spec_agent_id(raw)
            if agent_id in ORCHESTRATOR_MANAGED_AGENTS:
                continue
            if agent_id in seen:
                continue
            if not is_agent_implemented(agent_id):
                warnings.append(f"unknown or unregistered specialist agent: {raw!r}")
                continue

            seen.add(agent_id)
            ordered.append(agent_id)
        return ordered, warnings

    @staticmethod
    def _should_run_narrative(agents_requested: list[str]) -> bool:
        requested = {resolve_spec_agent_id(name) for name in agents_requested if isinstance(name, str)}
        return not requested or CFO_NARRATIVE_AGENT_ID in requested

    @staticmethod
    def _child_goal_for(agent_id: str, spec: OrchestratorGoal) -> dict[str, Any]:
        scope = spec.analysis_scope
        base_goal = {
            "segment": _resolved_scope_segment(scope),
            "currency": scope.currency,
            "entities": list(scope.entities),
            "period_start": scope.period_start,
            "period_end": scope.period_end,
        }
        if agent_id == RECEIVABLES_AGENT_ID:
            base_goal.update(
                {
                    "ageing_bucket": "90+",
                    "min_outstanding_gbp": spec.materiality_threshold,
                    "status": "open",
                }
            )
            return base_goal
        if agent_id == PAYABLES_AGENT_ID:
            base_goal.update(
                {
                    "lookback_days": 90,
                    "min_days_early": 1,
                    "min_payment_impact_gbp": spec.materiality_threshold,
                }
            )
            return base_goal
        if agent_id == CASH_FORECAST_AGENT_ID:
            base_goal.update(
                {
                    "forecast_horizon_weeks": 13,
                    "minimum_cash_buffer_gbp": 5_000_000,
                    "min_shortfall_gbp": spec.materiality_threshold,
                    "ar_collection_rate": 0.85,
                }
            )
            return base_goal
        if agent_id == BILLING_LEAKAGE_AGENT_ID:
            return {
                "segment": _resolved_scope_segment(scope),
                "currency": scope.currency,
                "period_start": scope.period_start,
                "period_end": scope.period_end,
                "min_impact_gbp": spec.materiality_threshold,
            }
        if agent_id == CONTRACT_TERMS_AGENT_ID:
            # ``analysis_scope.entities`` are business-unit codes, whereas the
            # contract-terms scoper filters on party_id; leave entities out so the
            # agent evaluates the full contract population (mirrors billing leakage).
            return {
                "segment": _resolved_scope_segment(scope),
                "currency": scope.currency,
                "min_impact_gbp": spec.materiality_threshold,
            }
        return {"analysis_scope": scope.model_dump()}

    @staticmethod
    def _build_output(
        *,
        spec: OrchestratorGoal,
        context: AgentContext,
        status: str,
        data_quality_score: float,
        opportunities: list[dict[str, Any]],
        governance: dict[str, Any],
        narrative: dict[str, Any],
        warnings: list[str],
        child_summaries: list[dict[str, Any]],
        data_quality: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        total = sum(float(item.get("estimated_cash_impact_gbp") or 0.0) for item in opportunities)
        confidence = _average_confidence(opportunities)
        summary = narrative.get("dashboard_summary") or narrative.get("board_pack_narrative")
        if not summary:
            summary = (
                f"Identified {spec.analysis_scope.currency} {total:,.0f} of cash opportunity "
                f"across {len(opportunities)} consolidated actions."
            )

        payload: dict[str, Any] = {
            "run_id": spec.run_id or context.run_id,
            "status": status,
            "total_cash_opportunity": round(total, 2),
            "currency": spec.analysis_scope.currency,
            "confidence_score": confidence,
            "opportunities_created": len(opportunities),
            "workflow_board_emitted": sum(
                1 for item in opportunities if item.get("display_id")
            ),
            "actions_requiring_approval": int(governance.get("actions_requiring_approval") or 0),
            "high_risk_items": int(governance.get("high_risk_items") or 0),
            "data_quality_score": data_quality_score,
            "summary": summary,
            "opportunities": opportunities,
            "child_runs": child_summaries,
            "warnings": warnings,
            "governance": governance,
            "narrative": narrative,
        }
        if data_quality is not None:
            payload["data_quality"] = {
                "overall_score": data_quality.get("overall_score", data_quality_score),
                "status": data_quality.get("status"),
                "dataset_scores": data_quality.get("dataset_scores") or {},
                "warnings": data_quality.get("warnings") or [],
                "recommendation": data_quality.get("recommendation"),
                "remediation_queue": data_quality.get("remediation_queue") or [],
                "disabled_use_cases": data_quality.get("disabled_use_cases") or [],
            }
        return payload


def _resolved_scope_segment(scope: AnalysisScope) -> str:
    if scope.segment:
        return scope.segment
    if scope.entities:
        return scope.entities[0]
    return "Enterprise"


def _forecast_snapshot_for_narrative(
    child_runs: list[dict[str, Any]],
    *,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Prefer the current cash-forecast child snapshot over an injected fallback."""
    for child in child_runs:
        if str(child.get("agent_id") or "") != CASH_FORECAST_AGENT_ID:
            continue
        child_output = child.get("output")
        if not isinstance(child_output, dict):
            continue
        candidate = child_output.get("forecast_snapshot")
        if isinstance(candidate, dict):
            return candidate
    return fallback


def _presentation_child_summaries(
    child_runs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for run in child_runs:
        output = run.get("output")
        summaries.append(
            {
                "agent_id": run.get("agent_id"),
                "run_id": run.get("run_id"),
                "status": run.get("status"),
                "skipped": bool(output.get("skipped")) if isinstance(output, dict) else False,
            }
        )
    return summaries


def _failed_child_summary(agent_id: str, *, error: str) -> dict[str, Any]:
    """Synthetic child summary with timestamps for consolidate sort safety."""
    now_ts = datetime.now(UTC)
    return {
        "agent_id": agent_id,
        "run_id": f"failed-{uuid.uuid4().hex[:8]}",
        "status": AgentRunStatus.FAILED.value,
        "started_at": now_ts,
        "finished_at": now_ts,
        "output": {"opportunities": [], "error": error},
    }


def _average_confidence(opportunities: list[dict[str, Any]]) -> float:
    if not opportunities:
        return 0.0
    values = [float(item.get("confidence") or 0.0) for item in opportunities]
    return round(sum(values) / len(values), 4)


def new_orchestrator_run_id() -> str:
    return f"RUN-{datetime.now(UTC).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
