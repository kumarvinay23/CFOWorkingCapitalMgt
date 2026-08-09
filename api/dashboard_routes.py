"""Dashboard API — agent workspace cards for the CFO UI."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

import config
from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    CFO_NARRATIVE_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    DATA_QUALITY_AGENT_ID,
    IMPLEMENTED_SPECIALIST_IDS,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
    SCENARIO_SIMULATION_AGENT_ID,
    WORKING_CAPITAL_ORCHESTRATOR_ID,
)
from cfo_agent.api.executive import build_executive_dashboard
from cfo_agent.board_pack import load_board_pack_section
from cfo_agent.governance.policy import (
    ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS,
    ACTION_DELAY_SUPPLIER_PAYMENT,
    ACTION_EXPORT_BOARD_PACK,
    ACTION_ISSUE_INVOICE,
    ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
)
from cfo_agent.orchestration.migrate import load_child_agent_runs, load_latest_agent_runs
from cfo_agent.orchestration.consolidate import (
    cash_impact_gbp,
    consolidate_opportunities,
    latest_child_run_per_agent,
    liquidity_shortfall_narrative_clause,
    opportunity_label,
)
from cfo_agent.orchestration.consolidate import _run_sort_key
from cfo_agent.workflow.status_map import is_awaiting_approval

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])


def _opportunity_needs_approval(status: Any) -> bool:
    """True for legacy pending_approval and Phase 39a under_review."""
    try:
        return is_awaiting_approval(str(status) if status is not None else None)
    except ValueError:
        return False

# Reuse one connection pool across workspace refreshes (avoid per-request engines).
_SHARED_ENGINE: Engine | None = None

# Map specialist cards → policy action codes for decision badges (Phase 38h).
_AGENT_GOVERNANCE_ACTIONS: dict[str, frozenset[str]] = {
    RECEIVABLES_AGENT_ID: frozenset(
        {ACTION_SEND_CUSTOMER_PAYMENT_REMINDER, ACTION_ISSUE_INVOICE}
    ),
    PAYABLES_AGENT_ID: frozenset(
        {ACTION_DELAY_SUPPLIER_PAYMENT, ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS}
    ),
    CFO_NARRATIVE_AGENT_ID: frozenset({ACTION_EXPORT_BOARD_PACK}),
}

_AGENT_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "agent_id": RECEIVABLES_AGENT_ID,
        "title": "Receivables Agent",
        "description": "Detects overdue invoices, dispute risk, and collection opportunities.",
        "inputs": ("AR ledger", "Customer master", "CRM activity"),
        "stub_finding": "£2.4m overdue across 38 invoices in 90+ day bucket with 12 high-value accounts showing deteriorating payment behaviour.",
        "stub_action": "Launch coordinated collections sprint on top 12 accounts with combined £1.1m exposure within 30 days.",
        "stub_confidence": 0.92,
        "stub_approval": True,
    },
    {
        "agent_id": PAYABLES_AGENT_ID,
        "title": "Payables Agent",
        "description": (
            "Identifies early supplier payment leakage, unfavourable payment terms, "
            "and discount capture opportunities."
        ),
        "inputs": (
            "AP ledger",
            "AP payments",
            "Supplier master",
            "Contract terms",
            "Bank balances",
            "Payment-run calendar",
        ),
        "stub_finding": "£680k in early payments detected where standard terms would preserve 18 days of float on 9 suppliers.",
        "stub_action": "Reset payment-run rules to contracted terms for IT services.",
        "stub_confidence": 0.88,
        "stub_approval": True,
    },
    {
        "agent_id": BILLING_LEAKAGE_AGENT_ID,
        "title": "Billing Leakage Agent",
        "description": "Compares contract terms and pricing to invoiced revenue to find underbilling.",
        "inputs": ("Contract register", "Invoice history", "Usage records"),
        "stub_finding": "£420k annualised underbilling identified across 6 enterprise contracts with missed CPI uplifts and unbilled milestones.",
        "stub_action": "Issue true-up invoices for missed milestones and apply CPI uplift schedule to 6 contracts before next billing cycle.",
        "stub_confidence": 0.85,
        "stub_approval": True,
    },
    {
        "agent_id": CONTRACT_TERMS_AGENT_ID,
        "title": "Contract Terms Agent",
        "description": (
            "Extracts commercial terms from contracts and flags mismatches "
            "against ERP master data with source-clause references."
        ),
        "inputs": ("Contract register", "Contract documents", "ERP terms", "Clause library"),
        "stub_finding": "Payment-term mismatch on CONT-4491: contract says net 30 but ERP is set to net 45, collecting 15 days slower than agreed (~£12.3k working-capital impact).",
        "stub_action": "Route payment-term mismatch to the contract owner and credit control to align ERP with the signed clause.",
        "stub_confidence": 0.84,
        "stub_approval": True,
    },
    {
        "agent_id": CASH_FORECAST_AGENT_ID,
        "title": "Cash Forecast Agent",
        "description": "Forecasts 13-week cash position and flags liquidity pressure points.",
        "inputs": (
            "Cash balances",
            "AR/AP schedules",
            "Payroll calendar",
            "Tax calendar",
            "Payment-run calendar",
            "Treasury overrides",
        ),
        "stub_finding": "Week 7 forecast shows £2.1m shortfall against payroll and tax obligations unless receivables acceleration completes.",
        "stub_action": "Activate receivables sprint and defer discretionary AP by 5 days to maintain minimum cash buffer of £1.5m.",
        "stub_confidence": 0.79,
        "stub_approval": False,
    },
    {
        "agent_id": SCENARIO_SIMULATION_AGENT_ID,
        "title": "Scenario Simulation Agent",
        "description": (
            "Lets users test working-capital levers and compare conservative, "
            "management and stretch cash-release scenarios."
        ),
        "inputs": (
            "DSO/DPO metrics",
            "AR/AP balances",
            "Opportunity pool",
            "Lever vector",
        ),
        "stub_finding": (
            "Management Case models £4.9m cash release over 45 days "
            "(DSO −3d £1.2m, overdue recovery £1.1m, DPO +4d £0.9m, "
            "leakage £0.95m, unbilled £0.75m); range £3.6m–£6.1m."
        ),
        "stub_action": (
            "Review lever assumptions against historically achievable caps, "
            "then prioritise the highest-contribution levers in the next sprint."
        ),
        "stub_confidence": 0.82,
        "stub_approval": False,
    },
    {
        "agent_id": CFO_NARRATIVE_AGENT_ID,
        "title": "CFO Narrative Agent",
        "description": "Drafts board-ready commentary synthesising all agent outputs.",
        "inputs": ("All agent outputs", "Executive KPIs", "Narrative templates"),
        "stub_finding": "Combined working-capital programme identifies £3.2m near-term cash release with receivables acceleration as the highest-confidence lever.",
        "stub_action": "Publish board-pack summary highlighting £1.1m 30-day receivables opportunity and phased payables optimisation.",
        "stub_confidence": 0.9,
        "stub_approval": False,
    },
)


class DataQualityWarningOut(BaseModel):
    dataset: str = ""
    issue: str
    impact: str = ""
    code: str | None = None
    severity: str | None = None
    count: int | None = None


class DataQualityRemediationOut(BaseModel):
    dataset: str
    code: str
    issue: str
    severity: str = "warning"
    count: int = 1
    impact: str = ""
    suggested_action: str = ""


class DataQualitySummaryOut(BaseModel):
    overall_score: float | None = None
    status: str | None = None
    recommendation: str | None = None
    dataset_scores: dict[str, float] = Field(default_factory=dict)
    warnings: list[DataQualityWarningOut] = Field(default_factory=list)
    remediation_queue: list[DataQualityRemediationOut] = Field(default_factory=list)
    disabled_use_cases: list[str] = Field(default_factory=list)


class GovernanceDecisionOut(BaseModel):
    policy_check_id: str | None = None
    action_requested: str
    status: str
    required_approver_role: str | None = None
    required_approver_roles: list[str] = Field(default_factory=list)
    reason: str | None = None
    audit_event_id: str | None = None
    actor: str | None = None
    opportunity_id: str | None = None


class GovernanceSummaryOut(BaseModel):
    passed: bool | None = None
    actions_requiring_approval: int = 0
    high_risk_items: int = 0
    audit_logged: bool | None = None
    violations: list[str] = Field(default_factory=list)
    decisions: list[GovernanceDecisionOut] = Field(default_factory=list)


class AgentWorkspaceCardOut(BaseModel):
    agent_id: str
    title: str
    description: str
    inputs: list[str]
    key_finding: str
    confidence: float = Field(ge=0.0, le=1.0)
    approval_needed: bool
    approval_label: str | None = None
    approval_status: str | None = None
    export_allowed: bool = False
    board_pack_section_id: str | None = None
    recommended_action: str
    status: str  # live | stub | managed
    run_id: str | None = None
    data_source: str = "demo"  # live | demo | stub
    forecast_degraded: bool = False
    data_quality_warnings: list[str] = Field(default_factory=list)
    use_case_disabled: bool = False
    # Phase 38h — policy decision badge fields from parent governance.decisions[].
    governance_status: str | None = None
    governance_policy_check_id: str | None = None
    governance_approver: str | None = None
    governance_audit_event_id: str | None = None


class AgentWorkspaceOut(BaseModel):
    last_sync_at: datetime | None = None
    parent_run_id: str | None = None
    agent_live: bool = True
    forecast_degraded: bool = False
    data_quality: DataQualitySummaryOut | None = None
    governance: GovernanceSummaryOut | None = None
    cards: list[AgentWorkspaceCardOut]


_DATASET_AGENTS: dict[str, tuple[str, ...]] = {
    "accounts_receivable": (RECEIVABLES_AGENT_ID,),
    "accounts_payable": (PAYABLES_AGENT_ID,),
    "contracts": (CONTRACT_TERMS_AGENT_ID, BILLING_LEAKAGE_AGENT_ID),
    "cash_forecast": (CASH_FORECAST_AGENT_ID,),
}

_AGENT_DATASETS: dict[str, set[str]] = {}
for _dataset, _agents in _DATASET_AGENTS.items():
    for _agent in _agents:
        _AGENT_DATASETS.setdefault(_agent, set()).add(_dataset)


def _parse_data_quality_warning(item: Any) -> DataQualityWarningOut | None:
    """Coerce orchestrator warning payloads without failing the workspace API."""
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        return DataQualityWarningOut(dataset="", issue=text, impact="")
    if not isinstance(item, dict):
        return None
    issue = str(item.get("issue") or item.get("message") or "").strip()
    if not issue:
        return None
    payload = {
        "dataset": str(item.get("dataset") or ""),
        "issue": issue,
        "impact": str(item.get("impact") or ""),
        "code": item.get("code"),
        "severity": item.get("severity"),
        "count": item.get("count"),
    }
    try:
        return DataQualityWarningOut.model_validate(payload)
    except Exception:
        return DataQualityWarningOut.model_construct(**payload)


def _parse_data_quality_remediation(item: Any) -> DataQualityRemediationOut | None:
    if not isinstance(item, dict):
        return None
    issue = str(item.get("issue") or item.get("message") or "").strip()
    code = str(item.get("code") or "").strip()
    dataset = str(item.get("dataset") or "").strip()
    if not issue or not code or not dataset:
        return None
    payload = {
        "dataset": dataset,
        "code": code,
        "issue": issue,
        "severity": str(item.get("severity") or "warning"),
        "count": int(item.get("count") or 1),
        "impact": str(item.get("impact") or ""),
        "suggested_action": str(item.get("suggested_action") or ""),
    }
    try:
        return DataQualityRemediationOut.model_validate(payload)
    except Exception:
        return DataQualityRemediationOut.model_construct(**payload)


def _parent_data_quality(parent: dict[str, Any] | None) -> dict[str, Any] | None:
    if not parent:
        return None
    output = parent.get("output")
    if not isinstance(output, dict):
        return None
    dq = output.get("data_quality")
    if isinstance(dq, dict) and dq:
        return dq
    score = output.get("data_quality_score")
    if score is None:
        return None
    warnings_raw = output.get("warnings") or []
    warnings: list[dict[str, Any]] = []
    for item in warnings_raw:
        parsed = _parse_data_quality_warning(item)
        if parsed is not None:
            warnings.append(parsed.model_dump())
    return {
        "overall_score": float(score),
        "status": "passed" if float(score) >= 0.65 else "failed",
        "warnings": warnings,
        "remediation_queue": [],
        "disabled_use_cases": [],
        "dataset_scores": {},
        "recommendation": None,
    }


def _data_quality_summary_out(dq: dict[str, Any] | None) -> DataQualitySummaryOut | None:
    if not dq:
        return None
    warnings = [
        parsed
        for item in (dq.get("warnings") or [])
        if (parsed := _parse_data_quality_warning(item)) is not None
    ]
    remediation = [
        parsed
        for item in (dq.get("remediation_queue") or [])
        if (parsed := _parse_data_quality_remediation(item)) is not None
    ]
    dataset_scores = dq.get("dataset_scores") if isinstance(dq.get("dataset_scores"), dict) else {}
    return DataQualitySummaryOut(
        overall_score=float(dq["overall_score"]) if dq.get("overall_score") is not None else None,
        status=str(dq.get("status") or "") or None,
        recommendation=str(dq.get("recommendation") or "") or None,
        dataset_scores={str(k): float(v) for k, v in dataset_scores.items()},
        warnings=warnings,
        remediation_queue=remediation,
        disabled_use_cases=[
            str(item) for item in (dq.get("disabled_use_cases") or []) if item
        ],
    )


def _parent_governance(parent: dict[str, Any] | None) -> dict[str, Any] | None:
    if not parent:
        return None
    output = parent.get("output")
    if not isinstance(output, dict):
        return None
    gov = output.get("governance")
    return gov if isinstance(gov, dict) and gov else None


def _parse_governance_decision(item: Any) -> GovernanceDecisionOut | None:
    if not isinstance(item, dict):
        return None
    action = str(item.get("action_requested") or "").strip()
    status_value = str(item.get("status") or "").strip()
    if not action or not status_value:
        return None
    roles = item.get("required_approver_roles") or []
    if not isinstance(roles, list):
        roles = []
    return GovernanceDecisionOut(
        policy_check_id=str(item["policy_check_id"]) if item.get("policy_check_id") else None,
        action_requested=action,
        status=status_value,
        required_approver_role=(
            str(item["required_approver_role"])
            if item.get("required_approver_role")
            else None
        ),
        required_approver_roles=[str(r) for r in roles if r],
        reason=str(item["reason"]) if item.get("reason") else None,
        audit_event_id=str(item["audit_event_id"]) if item.get("audit_event_id") else None,
        actor=str(item["actor"]) if item.get("actor") else None,
        opportunity_id=(
            str(item["opportunity_id"]) if item.get("opportunity_id") else None
        ),
    )


def _governance_summary_out(gov: dict[str, Any] | None) -> GovernanceSummaryOut | None:
    if not gov:
        return None
    decisions = [
        parsed
        for item in (gov.get("decisions") or [])
        if (parsed := _parse_governance_decision(item)) is not None
    ]
    violations_raw = gov.get("violations") or []
    violations = [str(v) for v in violations_raw if v]
    return GovernanceSummaryOut(
        passed=bool(gov["passed"]) if "passed" in gov else None,
        actions_requiring_approval=int(gov.get("actions_requiring_approval") or 0),
        high_risk_items=int(gov.get("high_risk_items") or 0),
        audit_logged=bool(gov["audit_logged"]) if "audit_logged" in gov else None,
        violations=violations,
        decisions=decisions,
    )


def _apply_governance_to_card(
    card: AgentWorkspaceCardOut,
    *,
    agent_id: str,
    governance: dict[str, Any] | None,
) -> AgentWorkspaceCardOut:
    """Attach the most relevant policy decision badge for a specialist card."""
    if not governance:
        return card
    actions = _AGENT_GOVERNANCE_ACTIONS.get(agent_id)
    if not actions:
        return card
    matched: GovernanceDecisionOut | None = None
    for item in governance.get("decisions") or []:
        parsed = _parse_governance_decision(item)
        if parsed is None:
            continue
        if parsed.action_requested in actions and parsed.status in {
            "approval_required",
            "blocked",
        }:
            matched = parsed
            break
    if matched is None:
        return card

    approver = matched.required_approver_role
    if not approver and matched.required_approver_roles:
        approver = matched.required_approver_roles[0]
    label = None
    if matched.status == "blocked":
        label = "Governance blocked"
    elif approver:
        label = f"Needs {approver}"
    else:
        label = "Governance approval"

    updates: dict[str, Any] = {
        "governance_status": matched.status,
        "governance_policy_check_id": matched.policy_check_id,
        "governance_approver": approver,
        "governance_audit_event_id": matched.audit_event_id,
    }
    if matched.status == "approval_required":
        updates["approval_needed"] = True
        updates["approval_label"] = label
        updates["approval_status"] = "approval_required"
    elif matched.status == "blocked":
        updates["approval_needed"] = True
        updates["approval_label"] = label
        updates["approval_status"] = "blocked"
    return card.model_copy(update=updates)


def _warnings_for_agent(agent_id: str, dq: dict[str, Any]) -> list[DataQualityWarningOut]:
    datasets = _AGENT_DATASETS.get(agent_id, set())
    if not datasets:
        return []
    matched: list[DataQualityWarningOut] = []
    for item in dq.get("warnings") or []:
        warning = _parse_data_quality_warning(item)
        if warning is None:
            continue
        if warning.dataset in datasets:
            matched.append(warning)
    return matched


def _apply_data_quality_to_card(
    card: AgentWorkspaceCardOut,
    *,
    agent_id: str,
    dq: dict[str, Any] | None,
) -> AgentWorkspaceCardOut:
    if not dq or agent_id == DATA_QUALITY_AGENT_ID:
        return card
    warnings = _warnings_for_agent(agent_id, dq)
    disabled = agent_id in set(dq.get("disabled_use_cases") or [])
    if not warnings and not disabled:
        return card
    return card.model_copy(
        update={
            "data_quality_warnings": [
                f"{w.issue}" + (f" — {w.impact}" if w.impact else "")
                for w in warnings
            ],
            "use_case_disabled": disabled,
        }
    )


def _engine() -> Engine:
    """Return the process-wide SQLAlchemy engine (lazy, shared connection pool)."""
    global _SHARED_ENGINE
    if _SHARED_ENGINE is None:
        _SHARED_ENGINE = create_engine(config.DATABASE_URL, future=True)
    return _SHARED_ENGINE


@router.get("/agent-workspace", response_model=AgentWorkspaceOut)
def agent_workspace(
    parent_run_id: str | None = Query(
        default=None,
        description="Optional orchestrator run id; defaults to latest parent run, "
        "then falls back to the latest run per agent.",
    ),
) -> AgentWorkspaceOut:
    """Return agent reasoning cards for the dashboard, enriched from stored agent runs."""
    try:
        child_by_agent, parent, last_sync = _load_workspace_runs(parent_run_id=parent_run_id)
        narrative_child = child_by_agent.get(CFO_NARRATIVE_AGENT_ID)
        if narrative_child is not None:
            child_by_agent[CFO_NARRATIVE_AGENT_ID] = (
                _refresh_narrative_persisted_state(narrative_child)
            )
        parent_dq = _parent_data_quality(parent)
        parent_gov = _parent_governance(parent)

        cards = []
        for catalog_item in _AGENT_CATALOG:
            agent_id = str(catalog_item["agent_id"])
            if agent_id == CFO_NARRATIVE_AGENT_ID:
                card = _build_narrative_card(
                    catalog_item,
                    child_by_agent.get(agent_id),
                    child_by_agent=child_by_agent,
                    parent=parent,
                )
            else:
                card = _build_card(catalog_item, child_by_agent.get(agent_id))
            card = _apply_data_quality_to_card(card, agent_id=agent_id, dq=parent_dq)
            card = _apply_governance_to_card(
                card, agent_id=agent_id, governance=parent_gov
            )
            cards.append(card)
        return AgentWorkspaceOut(
            last_sync_at=last_sync,
            parent_run_id=str(parent["run_id"]) if parent else None,
            agent_live=True,
            forecast_degraded=any(card.forecast_degraded for card in cards),
            data_quality=_data_quality_summary_out(parent_dq),
            governance=_governance_summary_out(parent_gov),
            cards=cards,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc.__class__.__name__}",
        ) from exc


@router.get("/executive")
def executive_dashboard(
    parent_run_id: str | None = Query(
        default=None,
        description="Optional orchestrator run id used for agent priority context.",
    ),
) -> dict[str, Any]:
    """CFO Executive Dashboard — cash opportunity, KPIs, charts, priority queue."""
    try:
        workspace = agent_workspace(parent_run_id=parent_run_id)
        return build_executive_dashboard(
            _engine(),
            workspace=workspace.model_dump(mode="json"),
        )
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc.__class__.__name__}",
        ) from exc
    except Exception as exc:
        logger = logging.getLogger(__name__)
        logger.exception("Executive dashboard assembly failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Executive dashboard unavailable: {exc.__class__.__name__}",
        ) from exc


def _catalog_agent_ids() -> list[str]:
    return [str(item["agent_id"]) for item in _AGENT_CATALOG]


def _load_workspace_runs(
    *,
    parent_run_id: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, datetime | None]:
    """Resolve child runs for dashboard cards from orchestrator or standalone history."""
    engine = _engine()
    catalog_ids = _catalog_agent_ids()
    fallback_by_agent = _latest_usable_run_per_agent(
        load_latest_agent_runs(engine, agent_ids=catalog_ids)
    )

    parent: dict[str, Any] | None = None
    if parent_run_id:
        parent = _load_parent_run_by_id(parent_run_id)
    else:
        parent = _latest_parent_run()

    child_by_agent: dict[str, dict[str, Any]] = {}
    last_sync: datetime | None = None

    if parent:
        last_sync = parent.get("finished_at") or parent.get("started_at")
        for row in latest_child_run_per_agent(
            load_child_agent_runs(engine, parent_run_id=str(parent["run_id"]))
        ):
            agent_id = str(row.get("agent_id") or "")
            if not agent_id:
                continue
            child_by_agent[agent_id] = _prefer_usable_run(row, fallback_by_agent.get(agent_id))

        # Specialists not dispatched under this parent may still have standalone runs.
        for agent_id in catalog_ids:
            if agent_id in child_by_agent:
                continue
            fallback = fallback_by_agent.get(agent_id)
            if fallback is not None:
                child_by_agent[agent_id] = fallback

        return child_by_agent, parent, last_sync

    child_by_agent = {
        agent_id: row for agent_id, row in fallback_by_agent.items() if agent_id
    }
    if child_by_agent:
        sync_candidates = [
            row.get("finished_at") or row.get("started_at") for row in child_by_agent.values()
        ]
        last_sync = max((ts for ts in sync_candidates if ts is not None), default=None)
    return child_by_agent, None, last_sync


def _latest_usable_run_per_agent(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Pick the newest non-diagnostic run for each agent."""
    chosen: dict[str, dict[str, Any]] = {}
    for row in runs:
        agent_id = str(row.get("agent_id") or "")
        if not agent_id or agent_id in chosen:
            continue
        if not _output_is_diagnostic(row.get("output")):
            chosen[agent_id] = row
    return chosen


def _refresh_narrative_persisted_state(
    child: dict[str, Any],
) -> dict[str, Any]:
    """Overlay mutable persisted approval state onto immutable agent-run output."""
    output = child.get("output") if isinstance(child.get("output"), dict) else {}
    summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
    persisted_id = summary.get("persisted_board_pack_section_id")
    if not persisted_id:
        return child
    record = load_board_pack_section(_engine(), str(persisted_id))
    if record is None:
        return child

    persisted_section = (
        record.get("section") if isinstance(record.get("section"), dict) else {}
    )
    refreshed_summary = {
        **summary,
        "status": str(record["status"]),
        "persisted_board_pack_section_id": str(record["board_pack_section_id"]),
    }
    refreshed_section = {
        **persisted_section,
        "status": str(record["status"]),
    }
    return {
        **child,
        "output": {
            **output,
            "summary": refreshed_summary,
            "board_pack_section": refreshed_section,
        },
    }


def _prefer_usable_run(
    primary: dict[str, Any],
    fallback: dict[str, Any] | None,
) -> dict[str, Any]:
    """Use the best stored run for a dashboard card (orchestrated or standalone)."""
    if fallback is None:
        return primary

    primary_diagnostic = _output_is_diagnostic(primary.get("output"))
    fallback_diagnostic = _output_is_diagnostic(fallback.get("output"))

    if primary_diagnostic and not fallback_diagnostic:
        return fallback
    if fallback_diagnostic and not primary_diagnostic:
        return primary
    if primary_diagnostic and fallback_diagnostic:
        return primary

    if _run_sort_key(fallback) > _run_sort_key(primary):
        return fallback
    return primary


def _output_is_diagnostic(output: Any) -> bool:
    if not isinstance(output, dict):
        return True
    if output.get("skipped"):
        return False
    if output.get("dashboard_summary") or output.get("board_pack_narrative"):
        return False
    summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
    if summary.get("diagnostic"):
        return True
    opportunities = output.get("opportunities") or []
    if not opportunities or not isinstance(opportunities[0], dict):
        return False
    top = opportunities[0]
    if str(top.get("status") or "") == "error":
        return True
    return str(top.get("category") or "") == "diagnostic"


def _load_parent_run_by_id(run_id: str) -> dict[str, Any] | None:
    query = text(
        """
        SELECT run_id, started_at, finished_at, output
        FROM agent_run
        WHERE run_id = :run_id AND agent_id = :agent_id
        LIMIT 1
        """
    )
    with _engine().connect() as conn:
        row = conn.execute(
            query,
            {"run_id": run_id, "agent_id": WORKING_CAPITAL_ORCHESTRATOR_ID},
        ).mappings().first()
        return dict(row) if row else None


def _latest_parent_run() -> dict[str, Any] | None:
    query = text(
        """
        SELECT run_id, started_at, finished_at, output
        FROM agent_run
        WHERE agent_id = :agent_id AND parent_run_id IS NULL
        ORDER BY started_at DESC NULLS LAST, run_id DESC
        LIMIT 1
        """
    )
    with _engine().connect() as conn:
        row = conn.execute(query, {"agent_id": WORKING_CAPITAL_ORCHESTRATOR_ID}).mappings().first()
        return dict(row) if row else None


def _build_narrative_card(
    catalog: dict[str, Any],
    child: dict[str, Any] | None,
    *,
    child_by_agent: dict[str, dict[str, Any]],
    parent: dict[str, Any] | None,
) -> AgentWorkspaceCardOut:
    """Build the CFO narrative card, synthesising from specialists when orchestration is empty."""
    synthesized = _synthesize_narrative(child_by_agent, parent, catalog)
    if child is None or not isinstance(child.get("output"), dict):
        if synthesized:
            return AgentWorkspaceCardOut(
                agent_id=str(catalog["agent_id"]),
                title=str(catalog["title"]),
                description=str(catalog["description"]),
                inputs=list(catalog["inputs"]),
                key_finding=synthesized["key_finding"],
                confidence=synthesized["confidence"],
                approval_needed=False,
                recommended_action=synthesized["recommended_action"],
                status="managed",
                run_id=synthesized.get("run_id"),
                data_source="live",
            )
        return _build_card(catalog, child)

    output = child["output"]
    section = (
        output.get("board_pack_section")
        if isinstance(output.get("board_pack_section"), dict)
        else {}
    )
    narrative = str(
        output.get("dashboard_summary")
        or output.get("board_pack_narrative")
        or section.get("executive_summary")
        or ""
    )
    if not section.get("section_id") and _narrative_should_resynthesize(narrative) and synthesized:
        return AgentWorkspaceCardOut(
            agent_id=str(catalog["agent_id"]),
            title=str(catalog["title"]),
            description=str(catalog["description"]),
            inputs=list(catalog["inputs"]),
            key_finding=synthesized["key_finding"],
            confidence=synthesized["confidence"],
            approval_needed=False,
            recommended_action=synthesized["recommended_action"],
            status="managed",
            run_id=str(child.get("run_id") or "") or synthesized.get("run_id"),
            data_source="live",
        )

    return _build_card(catalog, child)


def _narrative_should_resynthesize(narrative: str) -> bool:
    return _narrative_is_empty(narrative) or "Top opportunity" in narrative


def _narrative_is_empty(narrative: str) -> bool:
    lowered = narrative.lower()
    return (
        not narrative.strip()
        or "gbp 0" in lowered
        or "0 of cash release" in lowered
    )


def _synthesize_narrative(
    child_by_agent: dict[str, dict[str, Any]],
    parent: dict[str, Any] | None,
    catalog: dict[str, Any],
) -> dict[str, Any] | None:
    """Derive board-ready narrative text from parent output or live specialist runs."""
    parent_output = parent.get("output") if isinstance(parent, dict) else None
    if isinstance(parent_output, dict):
        total = float(parent_output.get("total_cash_opportunity") or 0.0)
        summary = str(parent_output.get("summary") or "")
        if total > 0 and summary and not _narrative_should_resynthesize(summary):
            return {
                "key_finding": summary,
                "confidence": float(catalog["stub_confidence"]),
                "recommended_action": _top_recommended_action(child_by_agent, catalog),
                "run_id": str(parent.get("run_id") or "") or None,
            }

    merged = consolidate_opportunities(list(child_by_agent.values()), materiality_threshold=0.0)
    if not merged:
        return None

    total = sum(cash_impact_gbp(item) for item in merged)
    if total <= 0:
        return None

    top = merged[0]
    top_impact = cash_impact_gbp(top)
    top_line = ""
    if top_impact > 0:
        title = opportunity_label(top)
        top_line = (
            f" Highest-confidence near-term opportunity is GBP {top_impact:,.0f} — {title}."
        )

    narrative = (
        f"Identified GBP {total:,.0f} of cash release across receivables, payables "
        f"timing, treasury liquidity, billing leakage and unbilled revenue.{top_line}"
        f"{liquidity_shortfall_narrative_clause(merged)}"
    )
    confidence = float(top.get("confidence") or catalog["stub_confidence"])
    return {
        "key_finding": narrative,
        "confidence": confidence,
        "recommended_action": _recommended_action_text(top, catalog),
        "run_id": None,
    }


def _recommended_action_text(opportunity: dict[str, Any], catalog: dict[str, Any]) -> str:
    recommended = (
        opportunity.get("recommended_action")
        if isinstance(opportunity.get("recommended_action"), dict)
        else {}
    )
    return str(
        recommended.get("summary")
        or recommended.get("action_type")
        or catalog["stub_action"]
    )


def _top_recommended_action(
    child_by_agent: dict[str, dict[str, Any]],
    catalog: dict[str, Any],
) -> str:
    merged = consolidate_opportunities(list(child_by_agent.values()), materiality_threshold=0.0)
    if merged:
        return _recommended_action_text(merged[0], catalog)
    return str(catalog["stub_action"])


def _stored_specialist_run_is_live(
    agent_id: str,
    child: dict[str, Any] | None,
    output: dict[str, Any],
) -> bool:
    """True when a persisted run from an implemented specialist should badge as live."""
    # Scenario simulation is user-driven (not in IMPLEMENTED_SPECIALIST_IDS) but
    # still live when a completed scenario snapshot is on file.
    liveable = agent_id in IMPLEMENTED_SPECIALIST_IDS or agent_id == SCENARIO_SIMULATION_AGENT_ID
    if not liveable:
        return False
    if child is None or not child.get("run_id"):
        return False
    if output.get("skipped"):
        return False
    summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
    return not summary.get("diagnostic")


def _build_card(catalog: dict[str, Any], child: dict[str, Any] | None) -> AgentWorkspaceCardOut:
    agent_id = str(catalog["agent_id"])
    liveable = agent_id in IMPLEMENTED_SPECIALIST_IDS or agent_id == SCENARIO_SIMULATION_AGENT_ID
    status_label = "live" if liveable else "stub"
    if agent_id == CFO_NARRATIVE_AGENT_ID:
        status_label = "managed"

    if child is None or not isinstance(child.get("output"), dict):
        return AgentWorkspaceCardOut(
            agent_id=agent_id,
            title=str(catalog["title"]),
            description=str(catalog["description"]),
            inputs=list(catalog["inputs"]),
            key_finding=str(catalog["stub_finding"]),
            confidence=float(catalog["stub_confidence"]),
            approval_needed=bool(catalog["stub_approval"]),
            recommended_action=str(catalog["stub_action"]),
            status=status_label,
            data_source="pending" if liveable else "demo",
        )

    output = child["output"]
    if output.get("skipped"):
        return AgentWorkspaceCardOut(
            agent_id=agent_id,
            title=str(catalog["title"]),
            description=str(catalog["description"]),
            inputs=list(catalog["inputs"]),
            key_finding=f"{catalog['title']} is not yet implemented. Showing design-time preview data.",
            confidence=float(catalog["stub_confidence"]),
            approval_needed=False,
            recommended_action=str(catalog["stub_action"]),
            status="stub",
            run_id=str(child.get("run_id") or "") or None,
            data_source="stub",
        )

    live = _extract_live_card_fields(agent_id, output, catalog)
    used_demo_fallback = live.get("used_demo_fallback", False)
    if _stored_specialist_run_is_live(agent_id, child, output):
        used_demo_fallback = False
    return AgentWorkspaceCardOut(
        agent_id=agent_id,
        title=str(catalog["title"]),
        description=str(catalog["description"]),
        inputs=list(catalog["inputs"]),
        key_finding=live["key_finding"],
        confidence=live["confidence"],
        approval_needed=live["approval_needed"],
        approval_label=live.get("approval_label"),
        approval_status=live.get("approval_status"),
        export_allowed=bool(live.get("export_allowed", False)),
        board_pack_section_id=live.get("board_pack_section_id"),
        recommended_action=live["recommended_action"],
        status=status_label,
        run_id=str(child.get("run_id") or "") or None,
        data_source="demo" if used_demo_fallback else "live",
        forecast_degraded=bool(live.get("forecast_degraded", False)),
    )


def _scenario_simulation_card_fields(
    *,
    scenario: dict[str, Any],
    summary: dict[str, Any],
    assumptions: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Build dashboard card fields from a stored scenario-simulation run."""
    total = float(scenario.get("total_cash_impact") or 0.0)
    currency = str(scenario.get("currency") or "GBP")
    name = str(scenario.get("scenario_name") or "Scenario")
    horizon = scenario.get("time_horizon_days")
    band = scenario.get("confidence_range") if isinstance(scenario.get("confidence_range"), dict) else {}
    low = float(band.get("low") or 0.0)
    high = float(band.get("high") or 0.0)

    if total > 0:
        horizon_clause = f" over {horizon} days" if horizon else ""
        key_finding = (
            f"{name} models £{total:,.0f} cash release{horizon_clause} "
            f"(range £{low:,.0f}–£{high:,.0f}, {currency})."
        )
    else:
        key_finding = str(catalog["stub_finding"])

    risks = scenario.get("execution_risks") if isinstance(scenario.get("execution_risks"), list) else []
    if risks:
        recommended_action = str(risks[0])
    elif assumptions.get("stretch_dampened"):
        recommended_action = (
            "One or more levers exceed historically achievable caps — "
            "review assumptions before committing the stretch case."
        )
    else:
        recommended_action = str(catalog["stub_action"])

    confidence = float(
        assumptions.get("confidence")
        or summary.get("confidence")
        or catalog["stub_confidence"]
    )
    return {
        "key_finding": key_finding,
        "confidence": confidence,
        "approval_needed": False,
        "recommended_action": recommended_action,
        "used_demo_fallback": total <= 0 and key_finding == catalog["stub_finding"],
    }


def _cash_forecast_card_fields(
    *,
    forecast: dict[str, Any],
    summary: dict[str, Any],
    top: dict[str, Any] | None,
    catalog: dict[str, Any],
    forecast_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build dashboard card fields from a stored cash-forecast run envelope."""
    snapshot_summary = (
        forecast_snapshot.get("forecast_summary")
        if isinstance(forecast_snapshot, dict)
        else {}
    ) or {}
    snapshot_confidence = (
        forecast_snapshot.get("confidence") if isinstance(forecast_snapshot, dict) else None
    )
    confidence_range = (
        forecast_snapshot.get("confidence_range")
        if isinstance(forecast_snapshot, dict)
        else None
    )
    forecast_degraded = False
    if isinstance(forecast_snapshot, dict):
        forecast_degraded = forecast_snapshot.get("forecast_status") == "degraded"
    if not forecast_degraded:
        forecast_degraded = summary.get("forecast_status") == "degraded"
    degraded_fields = {"forecast_degraded": True} if forecast_degraded else {}
    if top:
        recommended = (
            top.get("recommended_action") if isinstance(top.get("recommended_action"), dict) else {}
        )
        action_text = (
            recommended.get("summary")
            or recommended.get("action_type")
            or catalog["stub_action"]
        )
        key_finding = str(top.get("title") or top.get("recommendation") or catalog["stub_finding"])
        confidence = float(
            top.get("confidence")
            or snapshot_confidence
            or summary.get("confidence")
            or catalog["stub_confidence"]
        )
        return {
            "key_finding": key_finding,
            "confidence": confidence,
            "confidence_range": confidence_range,
            "approval_needed": _opportunity_needs_approval(top.get("status")),
            "recommended_action": str(action_text),
            "used_demo_fallback": False,
            **degraded_fields,
        }

    opening = float(
        forecast.get("opening_balance_gbp") or summary.get("opening_balance_gbp") or 0.0
    )
    max_shortfall = float(forecast.get("max_shortfall_gbp") or 0.0)
    first_pressure = forecast.get("first_pressure_week_index")
    if first_pressure and max_shortfall > 0:
        key_finding = (
            f"Week {first_pressure} forecast shows £{max_shortfall:,.0f} shortfall "
            f"against minimum cash buffer."
        )
        recommended_action = str(catalog["stub_action"])
    else:
        key_finding = (
            f"13-week forecast from £{opening:,.0f} opening balance — "
            f"no liquidity pressure below buffer."
        )
        uplift = float(snapshot_summary.get("cash_uplift_from_actions") or 0.0)
        if uplift > 0:
            recommended_action = (
                f"Management actions could lift 4-week closing cash by £{uplift:,.0f}."
            )
        else:
            recommended_action = "Monitor weekly roll-forward; no mitigation required this horizon."

    confidence = float(
        snapshot_confidence
        or summary.get("confidence")
        or forecast.get("liquidity_pressure_score")
        or catalog["stub_confidence"]
    )
    return {
        "key_finding": key_finding,
        "confidence": confidence,
        "confidence_range": confidence_range,
        "approval_needed": False,
        "recommended_action": recommended_action,
        "used_demo_fallback": False,
        **degraded_fields,
    }


def _payables_card_fields(
    *,
    summary: dict[str, Any],
    top: dict[str, Any] | None,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Build dashboard card fields from a stored payables run envelope."""
    if top:
        recommended = (
            top.get("recommended_action") if isinstance(top.get("recommended_action"), dict) else {}
        )
        action_text = (
            recommended.get("summary")
            or recommended.get("action_type")
            or catalog["stub_action"]
        )
        key_finding = str(top.get("title") or top.get("recommendation") or catalog["stub_finding"])
        confidence = float(
            top.get("confidence") or summary.get("confidence") or catalog["stub_confidence"]
        )
        return {
            "key_finding": key_finding,
            "confidence": confidence,
            "approval_needed": _opportunity_needs_approval(top.get("status")),
            "recommended_action": str(action_text),
            "used_demo_fallback": False,
        }

    payment_count = summary.get("accepted_payment_count")
    if payment_count is None:
        payment_count = summary.get("payment_count")
    preservation = summary.get("total_cash_preservation_gbp")
    avg_early_days = summary.get("avg_early_payment_days")
    kpis = summary.get("kpis") if isinstance(summary.get("kpis"), dict) else {}
    ap_outstanding = kpis.get("total_ap_outstanding_gbp")

    if payment_count is not None or preservation is not None or ap_outstanding is not None:
        parts: list[str] = []
        if payment_count is not None:
            parts.append(f"Analysed {int(payment_count)} early supplier payment(s)")
        if preservation is not None and float(preservation) > 0:
            parts.append(f"£{float(preservation):,.0f} cash preservation opportunity")
        elif ap_outstanding is not None:
            parts.append(f"£{float(ap_outstanding):,.0f} open AP")
        if avg_early_days is not None:
            parts.append(f"avg {float(avg_early_days):.0f} days early")
        key_finding = ". ".join(parts) + "." if parts else str(catalog["stub_finding"])
        return {
            "key_finding": key_finding,
            "confidence": float(summary.get("confidence") or catalog["stub_confidence"]),
            "approval_needed": False,
            "recommended_action": str(catalog["stub_action"]),
            "used_demo_fallback": False,
        }

    return {
        "key_finding": str(catalog["stub_finding"]),
        "confidence": float(catalog["stub_confidence"]),
        "approval_needed": bool(catalog["stub_approval"]),
        "recommended_action": str(catalog["stub_action"]),
        "used_demo_fallback": False,
    }


def _live_narrative_text(
    output: dict[str, Any],
    section: dict[str, Any],
    *,
    has_live_draft: bool,
    fallback: str,
) -> str:
    narrative = str(
        output.get("dashboard_summary")
        or output.get("board_pack_narrative")
        or section.get("executive_summary")
        or ""
    )
    if has_live_draft and _narrative_is_empty(narrative):
        narrative = (
            "A board-pack draft was generated with incomplete commentary; "
            "review its missing sections and data-quality caveats."
        )
    elif not narrative:
        narrative = fallback
    return narrative


def _cfo_narrative_card_fields(
    output: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
    section = (
        output.get("board_pack_section")
        if isinstance(output.get("board_pack_section"), dict)
        else {}
    )
    has_live_draft = bool(section.get("section_id") or summary.get("section_id"))
    narrative = _live_narrative_text(
        output,
        section,
        has_live_draft=has_live_draft,
        fallback=str(catalog["stub_finding"]),
    )

    section_status = str(section.get("status") or summary.get("status") or "")
    awaiting_cfo = section_status == "pending_cfo_approval"
    persisted_id = summary.get("persisted_board_pack_section_id")
    confidence = float(
        section.get("confidence")
        or summary.get("confidence_score")
        or catalog["stub_confidence"]
    )
    if awaiting_cfo:
        action = "CFO review is required before this board-pack revision can be exported."
    elif section_status in {"approved", "published"}:
        action = "Board-pack commentary is approved and ready for export."
    else:
        action = str(catalog["stub_action"])
    return {
        "key_finding": narrative,
        "confidence": max(0.0, min(confidence, 1.0)),
        "approval_needed": awaiting_cfo,
        "approval_label": "Awaiting CFO" if awaiting_cfo else None,
        "approval_status": section_status or None,
        "export_allowed": (
            section_status in {"approved", "published"} and bool(persisted_id)
        ),
        "board_pack_section_id": str(persisted_id) if persisted_id else None,
        "recommended_action": action,
        "used_demo_fallback": not has_live_draft,
    }


def _extract_live_card_fields(
    agent_id: str,
    output: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    if agent_id == CFO_NARRATIVE_AGENT_ID:
        return _cfo_narrative_card_fields(output, catalog)

    if agent_id == SCENARIO_SIMULATION_AGENT_ID:
        scenario = output.get("scenario") if isinstance(output.get("scenario"), dict) else {}
        assumptions = (
            output.get("assumptions") if isinstance(output.get("assumptions"), dict) else {}
        )
        summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
        return _scenario_simulation_card_fields(
            scenario=scenario,
            summary=summary,
            assumptions=assumptions,
            catalog=catalog,
        )

    opportunities = output.get("opportunities") or []
    summary = output.get("summary") if isinstance(output.get("summary"), dict) else {}
    top = opportunities[0] if opportunities and isinstance(opportunities[0], dict) else None

    if agent_id == CASH_FORECAST_AGENT_ID:
        forecast = output.get("forecast") if isinstance(output.get("forecast"), dict) else {}
        forecast_snapshot = (
            output.get("forecast_snapshot")
            if isinstance(output.get("forecast_snapshot"), dict)
            else None
        )
        if forecast.get("horizon_weeks") is not None:
            return _cash_forecast_card_fields(
                forecast=forecast,
                forecast_snapshot=forecast_snapshot,
                summary=summary,
                top=top,
                catalog=catalog,
            )

    if agent_id == PAYABLES_AGENT_ID and summary:
        return _payables_card_fields(summary=summary, top=top, catalog=catalog)

    if summary.get("diagnostic") or (top and str(top.get("status") or "") == "error"):
        error_message = str(
            summary.get("error_message")
            or (top or {}).get("error_message")
            or "Receivables run completed in diagnostic mode."
        )
        failed_tool = summary.get("failed_tool_id") or (top or {}).get("failed_tool_id")
        finding = error_message
        if failed_tool:
            finding = f"{error_message} (failed tool: {failed_tool})"
        return {
            "key_finding": finding,
            "confidence": 0.0,
            "approval_needed": False,
            "recommended_action": "Resolve the tool/runtime error and re-run the receivables agent.",
            "used_demo_fallback": False,
        }

    if top:
        recommended = top.get("recommended_action") if isinstance(top.get("recommended_action"), dict) else {}
        action_text = (
            recommended.get("summary")
            or recommended.get("action_type")
            or catalog["stub_action"]
        )
        impact = float(top.get("estimated_cash_impact_gbp") or top.get("impact_amount") or 0.0)
        key_finding = top.get("title") or top.get("recommendation")
        if not key_finding and impact:
            if agent_id == BILLING_LEAKAGE_AGENT_ID:
                key_finding = (
                    f"Identified £{impact:,.0f} billing leakage opportunity "
                    f"from contract and milestone analysis."
                )
            elif agent_id == CONTRACT_TERMS_AGENT_ID:
                key_finding = (
                    f"Identified £{impact:,.0f} working-capital impact "
                    f"from contract term vs ERP mismatches."
                )
            else:
                key_finding = f"Identified £{impact:,.0f} cash opportunity from receivables analysis."
        used_demo = not key_finding
        if agent_id not in IMPLEMENTED_SPECIALIST_IDS:
            used_demo = used_demo or action_text == catalog["stub_action"]
        if not key_finding:
            key_finding = catalog["stub_finding"]
        confidence = float(top.get("confidence") or summary.get("confidence") or 0.0)
        if confidence == 0.0 and top.get("confidence") is None and summary.get("confidence") is None:
            confidence = float(catalog["stub_confidence"])
            if agent_id not in IMPLEMENTED_SPECIALIST_IDS:
                used_demo = True
        return {
            "key_finding": str(key_finding),
            "confidence": confidence,
            "approval_needed": _opportunity_needs_approval(top.get("status")),
            "recommended_action": str(action_text),
            "used_demo_fallback": used_demo,
        }

    if summary:
        selected = summary.get("selected_customer_count")
        kpis = summary.get("kpis") if isinstance(summary.get("kpis"), dict) else {}
        total = kpis.get("total_ar_outstanding_gbp")
        if selected is not None or total:
            finding = catalog["stub_finding"]
            if selected is not None:
                finding = f"Analysed {selected} customer cluster(s) in the receivables portfolio."
            if total:
                finding += f" Total open AR £{float(total):,.0f}."
            return {
                "key_finding": finding,
                "confidence": float(summary.get("confidence") or 0.0),
                "approval_needed": False,
                "recommended_action": str(catalog["stub_action"]),
                "used_demo_fallback": False,
            }

    return {
        "key_finding": str(catalog["stub_finding"]),
        "confidence": float(catalog["stub_confidence"]),
        "approval_needed": bool(catalog["stub_approval"]),
        "recommended_action": str(catalog["stub_action"]),
        "used_demo_fallback": True,
    }
