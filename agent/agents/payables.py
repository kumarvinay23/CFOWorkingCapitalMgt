"""Payables agent — early payment and term renegotiation (design v2 §7, Phase 28)."""

from __future__ import annotations

import logging
import math
import re
import statistics
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cfo_agent.agent.contract import (
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    ConfidencePolicy,
    CronTrigger,
    EventTrigger,
    ManualTrigger,
    ToolBinding,
    Trigger,
)
from cfo_agent.agent.snapshot_freshness import (
    compute_snapshot_lag_hours,
    is_snapshot_stale,
)
from cfo_agent.scheduler.constants import (
    PAYABLES_DAILY_OVERNIGHT_CRON,
    PAYABLES_POST_PAYMENT_RUN_CRON,
)
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

logger = logging.getLogger(__name__)

PAYABLES_AGENT_ID = "payables-agent"
PAYABLES_AGENT_VERSION = "1.0.0"

PAYABLES_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="bill_ap",
        source="bill_ap",
        description="Open AP bills in the coarse snapshot window.",
    ),
    AgentInputSpec(
        key="supplier_master",
        source="supplier_master",
        description="Suppliers referenced by AP bills and payments.",
    ),
    AgentInputSpec(
        key="payment_ap",
        source="payment_ap",
        description="Settlement history for early-payment detection.",
    ),
    AgentInputSpec(
        key="contract",
        source="contract",
        required=False,
        description="Active supplier contracts as of the snapshot date.",
    ),
    AgentInputSpec(
        key="cash_balance",
        source="cash_balance",
        required=False,
        description="Latest treasury balance per account for liquidity context.",
    ),
    AgentInputSpec(
        key="payment_run_calendar",
        source="payment_run_calendar",
        required=False,
        description="Scheduled and completed AP payment runs.",
    ),
)

PAYABLES_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="read_ap_ledger"),
    ToolBinding(tool_id="read_ap_payments"),
    ToolBinding(tool_id="read_contracts"),
    ToolBinding(tool_id="read_bank_balances"),
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="write_opportunity"),
    ToolBinding(tool_id="queue_action_for_human"),
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    PAYABLES_AGENT_ID: PAYABLES_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    PAYABLES_AGENT_ID: PAYABLES_TOOLS,
}

OpportunityCategory = Literal["early_supplier_payment", "ap_term_renegotiation"]
ActionType = Literal["ap_payment_run_rule_change", "ap_term_renegotiation"]
SupplierRisk = Literal["low", "medium", "high"]

_DEFAULT_OWNER_ROLE = "ap_lead"
_DEFAULT_SEGMENT = "Procurement"
_DEFAULT_LOOKBACK_DAYS = 90
_DEFAULT_MIN_DAYS_EARLY = 1
_DEFAULT_MIN_CATEGORY_EARLY_DAYS = 20
_DEFAULT_MIN_TERMS_GAP_DAYS = 15
_DEFAULT_MIN_RENEGOTIATION_PEER_COUNT = 3
_TOP_N_COVERAGE_TARGET = 0.80
_MAX_CLUSTERS = 10
_TIME_TO_REALISE_DAYS = 15
_DEFAULT_IMPACT_CURRENCY = "GBP"
_DQ_PENALTY = 0.15
_FORECAST_PRESSURE_THRESHOLD = 0.5
_FORECAST_CONFIDENCE_BOOST = 0.10
_FORECAST_TIME_REDUCTION_DAYS = 5
_FORECAST_RANKING_BOOST = 0.15

_REGULATORY_CATEGORIES = frozenset({"payroll", "tax", "regulatory"})
_DEFAULT_CRITICAL_SUPPLIER_CATEGORIES = ("logistics", "utilities", "facilities")

_APPROVAL_TIER_AP_LEAD = "ap_lead"
_APPROVAL_TIER_CONTROLLER = "controller"
_APPROVAL_TIER_DUAL = "dual"

_PAYABLES_KPI_IDS: tuple[str, ...] = ("total_ap_outstanding_gbp",)


class PayablesToolFailure(ToolExecutionError):
    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(message)
        self.tool_id = tool_id


class PayablesGoal(BaseModel):
    model_config = ConfigDict(frozen=True)

    segment: str = _DEFAULT_SEGMENT
    lookback_days: int = Field(default=_DEFAULT_LOOKBACK_DAYS, ge=1, le=365)
    min_days_early: int = Field(default=_DEFAULT_MIN_DAYS_EARLY, ge=1)
    min_payment_impact_gbp: float = Field(default=0.0, ge=0.0)
    min_category_early_days: int = Field(default=_DEFAULT_MIN_CATEGORY_EARLY_DAYS, ge=1)
    min_terms_gap_days: int = Field(default=_DEFAULT_MIN_TERMS_GAP_DAYS, ge=1)
    min_renegotiation_impact_gbp: float = Field(default=0.0, ge=0.0)
    min_renegotiation_peer_count: int = Field(
        default=_DEFAULT_MIN_RENEGOTIATION_PEER_COUNT,
        ge=2,
    )
    critical_supplier_categories: tuple[str, ...] = Field(
        default=_DEFAULT_CRITICAL_SUPPLIER_CATEGORIES
    )
    supplier_id: str | None = None
    early_only: bool = True
    parent_run_id: str | None = None
    sibling_forecast: dict[str, Any] | None = None


class ApPaymentFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    payment_id: str
    bill_id: str
    supplier_id: str
    supplier_name: str | None = None
    category: str | None = None
    payment_terms_days: int | None = None
    payment_date: str | None = None
    amount_gbp: float
    contractual_due_date: str | None = None
    early_payment_days: int
    is_early: bool
    provenance: str = "tool:read_ap_payments"


class CategoryCluster(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    category_scope: str
    findings: tuple[ApPaymentFinding, ...]
    supplier_ids: tuple[str, ...]
    primary_supplier_id: str
    primary_supplier_name: str | None = None
    total_payment_amount_gbp: float
    total_cash_preservation_gbp: float
    cumulative_early_payment_days: int
    max_early_payment_days: int
    payment_count: int
    supplier_count: int
    has_contract: bool


class SupplierTermProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_id: str
    supplier_name: str | None = None
    category: str
    payment_terms_days: int
    outstanding_gbp: float


class TermRenegotiationCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_id: str
    supplier_name: str | None = None
    category: str
    payment_terms_days: int
    outstanding_gbp: float
    category_benchmark_terms_days: int
    terms_gap_days: int
    renegotiation_impact_gbp: float


class TermRenegotiationCluster(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    category_scope: str
    candidates: tuple[TermRenegotiationCandidate, ...]
    primary_supplier_id: str
    primary_supplier_name: str | None = None
    category_benchmark_terms_days: int
    total_outstanding_gbp: float
    total_renegotiation_impact_gbp: float
    max_terms_gap_days: int
    supplier_count: int
    has_contract: bool


def _invoke_payables_tool(
    runtime: Any,
    *,
    context: AgentContext,
    tool_id: str,
    input_payload: dict[str, Any],
) -> dict[str, Any]:
    try:
        result = runtime.invoke_tool(
            ToolInvocation(tool_id=tool_id, input=input_payload),
            run_id=context.run_id,
            agent_id=context.agent_id,
            as_of=context.as_of,
            snapshot_id=context.snapshot_id,
            allowed_tools=tuple(PAYABLES_TOOLS),
        )
        return result.output
    except ToolExecutionError as exc:
        raise PayablesToolFailure(tool_id, str(exc)) from exc


def _resolve_directory_owner(runtime: Any, *, role: str, segment: str | None):
    engine = getattr(runtime, "engine", None)
    if engine is None:
        return None
    from cfo_agent.identity.resolver import resolve_owner

    return resolve_owner(engine, role=role, segment=segment)


def _resolve_owner_name(runtime: Any, *, role: str, segment: str | None) -> str | None:
    resolved = _resolve_directory_owner(runtime, role=role, segment=segment)
    return resolved.owner_name if resolved else None


def _resolve_owner_user_id(runtime: Any, *, role: str, segment: str | None) -> str | None:
    resolved = _resolve_directory_owner(runtime, role=role, segment=segment)
    return resolved.user_id if resolved else None


def cash_preservation_gbp(*, payment_amount_gbp: float, early_payment_days: int) -> float:
    return round(payment_amount_gbp * early_payment_days / 365.0, 2)


def renegotiation_impact_gbp(*, outstanding_gbp: float, terms_gap_days: int) -> float:
    return round(outstanding_gbp * terms_gap_days / 365.0, 2)


def _median_payment_terms(terms: list[int]) -> int:
    if not terms:
        return 0
    return int(round(statistics.median(terms)))


def _load_payables_kpis(
    runtime: Any,
    *,
    context: AgentContext,
    summary: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Load configured KPIs; skip unavailable IDs instead of failing the run."""
    kpis: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for kpi_id in _PAYABLES_KPI_IDS:
        try:
            kpis[kpi_id] = _invoke_payables_tool(
                runtime,
                context=context,
                tool_id="get_kpi",
                input_payload={"kpi_id": kpi_id},
            )
        except PayablesToolFailure as exc:
            logger.warning("Payables KPI %s unavailable: %s", kpi_id, exc)
            failures.append(kpi_id)
    if failures:
        summary["kpi_load_failures"] = failures
    return kpis


def _merge_context_features(features: dict[str, Any], context_signals: Any) -> None:
    if not isinstance(context_signals, dict):
        return
    for key in ("liquidity_cover_ratio", "total_available_liquidity_gbp", "bank_account_count"):
        if context_signals.get(key) is not None:
            features[key] = context_signals[key]


def _collect_liquidity_context(
    runtime: Any,
    *,
    context: AgentContext,
    total_ap_outstanding_gbp: float,
) -> dict[str, Any]:
    try:
        bank_output = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="read_bank_balances",
            input_payload={"limit": 500},
        )
    except PayablesToolFailure as exc:
        logger.warning("Bank balances unavailable for payables context: %s", exc)
        return {"bank_balances_available": False}

    bank_records = bank_output.get("records", [])
    total_available_liquidity_gbp = sum(
        float(record.get("available_balance") or 0.0) for record in bank_records
    )
    liquidity_cover_ratio = (
        round(total_available_liquidity_gbp / total_ap_outstanding_gbp, 4)
        if total_ap_outstanding_gbp > 0
        else None
    )
    return {
        "bank_balances_available": True,
        "bank_account_count": len(bank_records),
        "total_available_liquidity_gbp": round(total_available_liquidity_gbp, 2),
        "liquidity_cover_ratio": liquidity_cover_ratio,
    }


def _load_payment_run_calendar(
    runtime: Any,
    *,
    as_of: datetime,
    segment: str,
) -> dict[str, Any]:
    from sqlalchemy import inspect, text

    engine = getattr(runtime, "engine", None)
    if engine is None or not inspect(engine).has_table("payment_run_calendar"):
        return {"calendar_available": False, "runs": [], "run_count": 0}

    window_start = (as_of - timedelta(days=30)).date()
    window_end = (as_of + timedelta(days=91)).date()
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT run_id, segment, run_date, status, notes
                FROM payment_run_calendar
                WHERE (segment IS NULL OR segment = :segment)
                  AND run_date BETWEEN :window_start AND :window_end
                ORDER BY run_date
                LIMIT 20
                """
            ),
            {
                "segment": segment,
                "window_start": window_start,
                "window_end": window_end,
            },
        ).mappings()
        runs = []
        for row in rows:
            item = dict(row)
            run_date = item.get("run_date")
            if run_date is not None:
                item["run_date"] = str(run_date)
            runs.append(item)

    completed_count = sum(
        1 for row in runs if str(row.get("status") or "").lower() == "completed"
    )
    return {
        "calendar_available": True,
        "runs": runs,
        "run_count": len(runs),
        "recent_completed_count": completed_count,
    }


def _load_sibling_forecast(
    runtime: Any,
    *,
    parent_run_id: str | None,
    sibling_forecast: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Load cash-forecast ``output.forecast`` from goal injection or parent child runs."""
    if isinstance(sibling_forecast, dict) and sibling_forecast:
        return sibling_forecast

    if not parent_run_id:
        return None

    engine = getattr(runtime, "engine", None)
    if engine is None:
        return None

    from cfo_agent.agent.registry import CASH_FORECAST_AGENT_ID
    from cfo_agent.orchestration.consolidate import latest_child_run_per_agent
    from cfo_agent.orchestration.migrate import load_child_agent_runs

    child_runs = load_child_agent_runs(engine, parent_run_id=parent_run_id)
    latest_by_agent = {
        str(run.get("agent_id") or ""): run
        for run in latest_child_run_per_agent(child_runs)
    }
    cash_forecast_run = latest_by_agent.get(CASH_FORECAST_AGENT_ID)
    if not cash_forecast_run:
        return None

    output = cash_forecast_run.get("output")
    if not isinstance(output, dict):
        return None

    forecast = output.get("forecast")
    return forecast if isinstance(forecast, dict) else None


def _forecast_urgency_active(forecast: dict[str, Any] | None) -> bool:
    if not forecast:
        return False
    score = float(forecast.get("liquidity_pressure_score") or 0.0)
    return score > _FORECAST_PRESSURE_THRESHOLD


def _pressure_week_indices(forecast: dict[str, Any]) -> set[int]:
    indices: set[int] = set()
    for value in forecast.get("pressure_weeks") or []:
        try:
            indices.add(int(value))
        except (TypeError, ValueError):
            continue
    return indices


def _pressure_week_date_ranges(
    forecast: dict[str, Any],
    *,
    as_of: datetime,
) -> list[tuple[date, date]]:
    from cfo_agent.agent.agents.cash_forecast import week_1_start

    anchor = week_1_start(as_of)
    ranges: list[tuple[date, date]] = []
    for week_index in sorted(_pressure_week_indices(forecast)):
        start = anchor + timedelta(days=(week_index - 1) * 7)
        ranges.append((start, start + timedelta(days=6)))
    return ranges


def _payment_runs_overlap_pressure(
    payment_run_calendar: dict[str, Any],
    forecast: dict[str, Any],
    *,
    as_of: datetime,
) -> bool:
    """Return True when a scheduled payment run falls inside a treasury pressure week."""
    if not _forecast_urgency_active(forecast):
        return False

    ranges = _pressure_week_date_ranges(forecast, as_of=as_of)
    if not ranges:
        return False

    for run in payment_run_calendar.get("runs") or []:
        run_date = _parse_calendar_date(run.get("run_date"))
        if run_date is None:
            continue
        if any(start <= run_date <= end for start, end in ranges):
            return True
    return False


def _parse_calendar_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _forecast_ranking_weight(
    cluster: CategoryCluster,
    *,
    forecast: dict[str, Any] | None,
    payment_run_calendar: dict[str, Any] | None,
    as_of: datetime | None,
) -> float:
    base = cluster.total_cash_preservation_gbp
    if (
        forecast is None
        or payment_run_calendar is None
        or as_of is None
        or not _payment_runs_overlap_pressure(payment_run_calendar, forecast, as_of=as_of)
    ):
        return base

    score = float(forecast.get("liquidity_pressure_score") or 0.0)
    urgency_scale = min(1.0, max(0.0, (score - _FORECAST_PRESSURE_THRESHOLD) / 0.5) + 0.5)
    return base * (1.0 + _FORECAST_RANKING_BOOST * urgency_scale)


def _time_to_realise_days_with_forecast(
    *,
    base_days: int,
    forecast: dict[str, Any] | None,
    as_of: datetime,
    in_pressure_window: bool,
) -> int:
    if not forecast or not _forecast_urgency_active(forecast) or not in_pressure_window:
        return base_days

    first_index = forecast.get("first_pressure_week_index")
    if first_index is None:
        return max(1, base_days - _FORECAST_TIME_REDUCTION_DAYS)

    from cfo_agent.agent.agents.cash_forecast import week_1_start

    pressure_start = week_1_start(as_of) + timedelta(days=(int(first_index) - 1) * 7)
    days_to_pressure = max(0, (pressure_start - as_of.date()).days)
    aligned = min(base_days, max(1, days_to_pressure))
    return max(1, aligned - _FORECAST_TIME_REDUCTION_DAYS)


def _apply_forecast_confidence_boost(
    confidence: float,
    forecast: dict[str, Any],
) -> float:
    score = float(forecast.get("liquidity_pressure_score") or 0.0)
    urgency_scale = min(1.0, max(0.0, (score - _FORECAST_PRESSURE_THRESHOLD) / 0.5) + 0.5)
    boosted = confidence + _FORECAST_CONFIDENCE_BOOST * urgency_scale
    return round(min(1.0, boosted), 4)


def _category_slug(category: str | None) -> str:
    if not category:
        return ""
    return re.sub(r"[^a-z0-9]+", "_", category.strip().lower()).strip("_")


def _category_scope_tag(category: str | None) -> str | None:
    slug = _category_slug(category)
    return f"category:{slug}" if slug else None


def _is_regulatory_category(category: str | None) -> bool:
    slug = _category_slug(category)
    return slug in _REGULATORY_CATEGORIES


def _critical_category_slugs(goal: PayablesGoal) -> frozenset[str]:
    return frozenset(
        slug
        for slug in (_category_slug(category) for category in goal.critical_supplier_categories)
        if slug
    )


def _is_critical_category(category: str | None, *, goal: PayablesGoal) -> bool:
    slug = _category_slug(category)
    return slug in _critical_category_slugs(goal)


def _derive_supplier_risk(
    *,
    category: str,
    cumulative_early_days: int,
    impact_gbp: float,
    payment_amount_gbp: float,
    goal: PayablesGoal,
    forecast: dict[str, Any] | None = None,
) -> SupplierRisk:
    if _is_critical_category(category, goal=goal):
        risk: SupplierRisk = "high"
    elif (
        payment_amount_gbp >= 250_000
        or impact_gbp >= 25_000
        or cumulative_early_days >= 30
    ):
        risk = "medium"
    else:
        risk = "low"

    if forecast and _forecast_urgency_active(forecast):
        max_shortfall = float(forecast.get("max_shortfall_gbp") or 0.0)
        if max_shortfall >= 100_000:
            if risk == "low":
                return "medium"
            if risk == "medium":
                return "high"
    return risk


def _category_display_name(category: str) -> str:
    return category.replace("_", " ").strip()


def _records_to_findings(records: list[dict[str, Any]]) -> list[ApPaymentFinding]:
    findings: list[ApPaymentFinding] = []
    for row in records:
        try:
            findings.append(ApPaymentFinding.model_validate(row))
        except Exception:
            payment_id = str(row.get("payment_id") or "")
            supplier_id = str(row.get("supplier_id") or "")
            if not payment_id or not supplier_id:
                continue
            try:
                amount = float(row.get("amount_gbp") or 0.0)
            except (TypeError, ValueError):
                continue
            early_days = int(row.get("early_payment_days") or 0)
            findings.append(
                ApPaymentFinding(
                    payment_id=payment_id,
                    bill_id=str(row.get("bill_id") or ""),
                    supplier_id=supplier_id,
                    supplier_name=row.get("supplier_name"),
                    category=row.get("category"),
                    payment_terms_days=(
                        int(row["payment_terms_days"])
                        if row.get("payment_terms_days") is not None
                        else None
                    ),
                    payment_date=row.get("payment_date"),
                    amount_gbp=amount,
                    contractual_due_date=row.get("contractual_due_date"),
                    early_payment_days=early_days,
                    is_early=bool(row.get("is_early")),
                )
            )
    return findings


def _load_supplier_contracts(
    runtime: Any,
    *,
    context: AgentContext,
    supplier_ids: set[str],
) -> dict[str, list[dict[str, Any]]]:
    contracts_by_supplier: dict[str, list[dict[str, Any]]] = {
        supplier_id: [] for supplier_id in supplier_ids
    }
    if not supplier_ids:
        return contracts_by_supplier

    try:
        output = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="read_contracts",
            input_payload={
                "party_type": "supplier",
                "party_ids": sorted(supplier_ids),
                "active_as_of": context.as_of.isoformat(),
                "limit": max(50, len(supplier_ids) * 10),
            },
        )
    except PayablesToolFailure as exc:
        logger.warning("Failed to batch-load supplier contracts: %s", exc)
        return contracts_by_supplier

    for row in output.get("records", []):
        supplier_id = str(row.get("party_id") or "")
        if supplier_id in contracts_by_supplier:
            contracts_by_supplier[supplier_id].append(row)
    return contracts_by_supplier


def _terms_known(
    *,
    finding: ApPaymentFinding,
    contracts: list[dict[str, Any]],
) -> tuple[bool, int | None, bool]:
    terms_days = finding.payment_terms_days
    has_contract = bool(contracts)
    if terms_days is not None:
        return True, terms_days, has_contract
    if has_contract:
        return True, None, has_contract
    return False, None, False


def _discount_captured(*, early_pay_discount: float, finding: ApPaymentFinding) -> bool:
    if early_pay_discount <= 0:
        return False
    return finding.is_early and finding.early_payment_days > 0


def _reason_findings(
    findings: list[ApPaymentFinding],
    *,
    contracts_by_supplier: dict[str, list[dict[str, Any]]],
    goal: PayablesGoal,
    summary: dict[str, Any],
) -> list[ApPaymentFinding]:
    accepted: list[ApPaymentFinding] = []
    suppliers_with_terms = set()
    suppliers_seen = set()
    dq_issues: list[str] = summary.setdefault("data_quality_issues", [])

    for finding in findings:
        if _is_regulatory_category(finding.category):
            continue
        suppliers_seen.add(finding.supplier_id)
        contracts = contracts_by_supplier.get(finding.supplier_id, [])
        terms_known, _, has_contract = _terms_known(
            finding=finding,
            contracts=contracts,
        )
        if not terms_known:
            issue = f"missing_contract_terms:supplier={finding.supplier_id}"
            if issue not in dq_issues:
                dq_issues.append(issue)
            continue

        suppliers_with_terms.add(finding.supplier_id)
        if not finding.is_early or finding.early_payment_days < goal.min_days_early:
            continue

        early_pay_discount = float(summary.get("early_pay_discount_by_supplier", {}).get(
            finding.supplier_id, 0.0
        ))
        if _discount_captured(early_pay_discount=early_pay_discount, finding=finding):
            continue

        preservation = cash_preservation_gbp(
            payment_amount_gbp=finding.amount_gbp,
            early_payment_days=finding.early_payment_days,
        )
        if preservation < goal.min_payment_impact_gbp:
            continue
        accepted.append(finding)

    summary["terms_coverage_pct"] = round(
        len(suppliers_with_terms) / len(suppliers_seen) if suppliers_seen else 1.0,
        4,
    )
    return accepted


def _cluster_by_category(
    findings: list[ApPaymentFinding],
    *,
    goal: PayablesGoal,
    contracts_by_supplier: dict[str, list[dict[str, Any]]],
) -> list[CategoryCluster]:
    grouped: dict[str, list[ApPaymentFinding]] = {}
    for finding in findings:
        category = (finding.category or "").strip()
        if not category or _is_regulatory_category(category):
            continue
        grouped.setdefault(category, []).append(finding)

    clusters: list[CategoryCluster] = []
    for category, items in grouped.items():
        cumulative_early_days = sum(item.early_payment_days for item in items)
        if cumulative_early_days < goal.min_category_early_days:
            continue

        total_amount = math.fsum(item.amount_gbp for item in items)
        total_preservation = math.fsum(
            cash_preservation_gbp(
                payment_amount_gbp=item.amount_gbp,
                early_payment_days=item.early_payment_days,
            )
            for item in items
        )
        if total_preservation < goal.min_payment_impact_gbp:
            continue

        primary = max(
            items,
            key=lambda item: cash_preservation_gbp(
                payment_amount_gbp=item.amount_gbp,
                early_payment_days=item.early_payment_days,
            ),
        )
        supplier_ids = tuple(sorted({item.supplier_id for item in items}))
        has_contract = any(
            contracts_by_supplier.get(supplier_id) for supplier_id in supplier_ids
        )
        scope = _category_scope_tag(category)
        if scope is None:
            continue

        clusters.append(
            CategoryCluster(
                category=category,
                category_scope=scope,
                findings=tuple(items),
                supplier_ids=supplier_ids,
                primary_supplier_id=primary.supplier_id,
                primary_supplier_name=primary.supplier_name,
                total_payment_amount_gbp=round(total_amount, 2),
                total_cash_preservation_gbp=round(total_preservation, 2),
                cumulative_early_payment_days=cumulative_early_days,
                max_early_payment_days=max(item.early_payment_days for item in items),
                payment_count=len(items),
                supplier_count=len(supplier_ids),
                has_contract=has_contract,
            )
        )
    return clusters


def _rank_and_select_clusters(
    clusters: list[CategoryCluster],
    *,
    forecast: dict[str, Any] | None = None,
    payment_run_calendar: dict[str, Any] | None = None,
    as_of: datetime | None = None,
    coverage_target: float = _TOP_N_COVERAGE_TARGET,
    max_clusters: int = _MAX_CLUSTERS,
) -> list[CategoryCluster]:
    if not clusters:
        return []

    ranked = sorted(
        clusters,
        key=lambda cluster: (
            _forecast_ranking_weight(
                cluster,
                forecast=forecast,
                payment_run_calendar=payment_run_calendar,
                as_of=as_of,
            ),
            cluster.max_early_payment_days,
        ),
        reverse=True,
    )
    total = math.fsum(cluster.total_cash_preservation_gbp for cluster in ranked)
    if total <= 0:
        return ranked[:max_clusters]

    selected: list[CategoryCluster] = []
    covered = 0.0
    for cluster in ranked:
        selected.append(cluster)
        covered += cluster.total_cash_preservation_gbp
        if len(selected) >= max_clusters:
            break
        if covered / total >= coverage_target:
            break
    return selected


def _ledger_records_to_supplier_profiles(
    records: list[dict[str, Any]],
) -> dict[str, SupplierTermProfile]:
    aggregated: dict[str, dict[str, Any]] = {}
    for row in records:
        supplier_id = str(row.get("supplier_id") or "").strip()
        category = str(row.get("category") or "").strip()
        if not supplier_id or not category or _is_regulatory_category(category):
            continue
        if row.get("payment_terms_days") is None:
            continue
        try:
            terms_days = int(row["payment_terms_days"])
            outstanding = float(
                row.get("outstanding_base_gbp") or row.get("outstanding_gbp") or 0.0
            )
        except (TypeError, ValueError):
            continue

        existing = aggregated.get(supplier_id)
        if existing is None:
            aggregated[supplier_id] = {
                "supplier_id": supplier_id,
                "supplier_name": row.get("supplier_name"),
                "category": category,
                "payment_terms_days": terms_days,
                "outstanding_gbp": outstanding,
            }
            continue

        existing["outstanding_gbp"] = float(existing["outstanding_gbp"]) + outstanding
        if not existing.get("supplier_name") and row.get("supplier_name"):
            existing["supplier_name"] = row.get("supplier_name")

    return {
        supplier_id: SupplierTermProfile.model_validate(payload)
        for supplier_id, payload in aggregated.items()
    }


def _detect_term_renegotiation_candidates(
    profiles: dict[str, SupplierTermProfile],
    *,
    goal: PayablesGoal,
    summary: dict[str, Any],
) -> list[TermRenegotiationCandidate]:
    active_profiles = [
        profile for profile in profiles.values() if profile.outstanding_gbp > 0
    ]
    by_category: dict[str, list[SupplierTermProfile]] = {}
    for profile in active_profiles:
        by_category.setdefault(profile.category, []).append(profile)

    candidates: list[TermRenegotiationCandidate] = []
    benchmarked_categories = 0
    for category, category_profiles in by_category.items():
        if len(category_profiles) < goal.min_renegotiation_peer_count:
            continue
        benchmarked_categories += 1
        benchmark_terms = _median_payment_terms(
            [profile.payment_terms_days for profile in category_profiles]
        )
        for profile in category_profiles:
            terms_gap = benchmark_terms - profile.payment_terms_days
            if terms_gap < goal.min_terms_gap_days:
                continue
            impact = renegotiation_impact_gbp(
                outstanding_gbp=profile.outstanding_gbp,
                terms_gap_days=terms_gap,
            )
            if impact < goal.min_renegotiation_impact_gbp:
                continue
            candidates.append(
                TermRenegotiationCandidate(
                    supplier_id=profile.supplier_id,
                    supplier_name=profile.supplier_name,
                    category=profile.category,
                    payment_terms_days=profile.payment_terms_days,
                    outstanding_gbp=round(profile.outstanding_gbp, 2),
                    category_benchmark_terms_days=benchmark_terms,
                    terms_gap_days=terms_gap,
                    renegotiation_impact_gbp=impact,
                )
            )

    summary["renegotiation_benchmarked_category_count"] = benchmarked_categories
    summary["renegotiation_candidate_count"] = len(candidates)
    return candidates


def _cluster_renegotiation_by_category(
    candidates: list[TermRenegotiationCandidate],
    *,
    contracts_by_supplier: dict[str, list[dict[str, Any]]],
) -> list[TermRenegotiationCluster]:
    grouped: dict[str, list[TermRenegotiationCandidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.category, []).append(candidate)

    clusters: list[TermRenegotiationCluster] = []
    for category, items in grouped.items():
        scope = _category_scope_tag(category)
        if scope is None:
            continue

        primary = max(items, key=lambda item: item.renegotiation_impact_gbp)
        supplier_ids = tuple(sorted({item.supplier_id for item in items}))
        total_outstanding = round(math.fsum(item.outstanding_gbp for item in items), 2)
        total_impact = round(
            math.fsum(item.renegotiation_impact_gbp for item in items),
            2,
        )
        has_contract = any(
            contracts_by_supplier.get(supplier_id) for supplier_id in supplier_ids
        )
        clusters.append(
            TermRenegotiationCluster(
                category=category,
                category_scope=scope,
                candidates=tuple(items),
                primary_supplier_id=primary.supplier_id,
                primary_supplier_name=primary.supplier_name,
                category_benchmark_terms_days=primary.category_benchmark_terms_days,
                total_outstanding_gbp=total_outstanding,
                total_renegotiation_impact_gbp=total_impact,
                max_terms_gap_days=max(item.terms_gap_days for item in items),
                supplier_count=len(supplier_ids),
                has_contract=has_contract,
            )
        )
    return clusters


def _rank_and_select_renegotiation_clusters(
    clusters: list[TermRenegotiationCluster],
    *,
    coverage_target: float = _TOP_N_COVERAGE_TARGET,
    max_clusters: int = _MAX_CLUSTERS,
) -> list[TermRenegotiationCluster]:
    if not clusters:
        return []

    ranked = sorted(
        clusters,
        key=lambda cluster: (
            cluster.total_renegotiation_impact_gbp,
            cluster.max_terms_gap_days,
        ),
        reverse=True,
    )
    total = math.fsum(cluster.total_renegotiation_impact_gbp for cluster in ranked)
    if total <= 0:
        return ranked[:max_clusters]

    selected: list[TermRenegotiationCluster] = []
    covered = 0.0
    for cluster in ranked:
        selected.append(cluster)
        covered += cluster.total_renegotiation_impact_gbp
        if len(selected) >= max_clusters:
            break
        if covered / total >= coverage_target:
            break
    return selected


def _derive_renegotiation_supplier_risk(
    *,
    category: str,
    max_terms_gap_days: int,
    impact_gbp: float,
    outstanding_gbp: float,
    goal: PayablesGoal,
) -> SupplierRisk:
    if _is_critical_category(category, goal=goal):
        return "high"
    if (
        outstanding_gbp >= 250_000
        or impact_gbp >= 25_000
        or max_terms_gap_days >= 20
    ):
        return "medium"
    return "low"


def _tier_routing_threshold(
    approval_policy: ApprovalPolicy,
    role: str,
    default: float,
) -> float:
    return float(approval_policy.tier_routing_thresholds.get(role, default))


def _resolve_approval_routing(
    impact_gbp: float,
    *,
    approval_policy: ApprovalPolicy,
    supplier_risk: SupplierRisk = "medium",
) -> tuple[str, tuple[str, ...]]:
    dual_threshold = _tier_routing_threshold(approval_policy, "cfo", 500_000)
    controller_threshold = _tier_routing_threshold(
        approval_policy,
        "controller",
        100_000,
    )
    if supplier_risk == "high":
        return _APPROVAL_TIER_DUAL, ("cfo", "controller")
    if impact_gbp >= dual_threshold:
        return _APPROVAL_TIER_DUAL, ("cfo", "controller")
    if impact_gbp >= controller_threshold:
        return _APPROVAL_TIER_CONTROLLER, ("controller",)
    return _APPROVAL_TIER_AP_LEAD, ("ap_lead",)


def _build_confidence_features(
    *,
    summary: dict[str, Any],
    findings: list[ApPaymentFinding],
    evidence_count: int,
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    finding_count = len(findings)
    with_name = sum(1 for finding in findings if finding.supplier_name)
    terms_coverage = float(summary.get("terms_coverage_pct", 1.0))
    dq_count = len(summary.get("data_quality_issues") or [])
    features: dict[str, Any] = {
        "finding_count": finding_count,
        "drill_down_count": summary.get("payment_count", 0),
        "coarse_segment_matches": finding_count,
        "coarse_invoice_count": summary.get("payment_count", 0),
        "evidence_count": evidence_count,
        "findings_with_customer_name_pct": (
            with_name / finding_count if finding_count else 0.0
        ),
        "snapshot_lag_hours": float(summary.get("snapshot_lag_hours", 0.0)),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": max(0.5, terms_coverage - dq_count * _DQ_PENALTY),
        "ap_ledger_completeness": float(summary.get("ap_ledger_completeness", 1.0)),
        "contract_terms_coverage": terms_coverage,
        "repeat_early_payment_rate": float(
            summary.get("repeat_early_payment_rate", 0.0)
        ),
        "as_of": as_of.isoformat(),
    }
    sibling_forecast = summary.get("sibling_forecast")
    if isinstance(sibling_forecast, dict) and _forecast_urgency_active(sibling_forecast):
        pressure_score = float(sibling_forecast.get("liquidity_pressure_score") or 0.0)
        features["liquidity_pressure_score"] = pressure_score
        features["forecast_max_shortfall_gbp"] = float(
            sibling_forecast.get("max_shortfall_gbp") or 0.0
        )
        features["forecast_pressure_week_count"] = len(
            sibling_forecast.get("pressure_weeks") or []
        )
        features["treasury_urgency_active"] = True
        if summary.get("forecast_payment_run_overlap"):
                urgency_scale = min(
                    1.0,
                    max(0.0, (pressure_score - _FORECAST_PRESSURE_THRESHOLD) / 0.5) + 0.5,
                )
                features["treasury_urgency_multiplier"] = round(
                    1.0 + _FORECAST_CONFIDENCE_BOOST * urgency_scale,
                    4,
                )
                features["rule_model_certainty"] = min(
                    1.0,
                    float(features["rule_model_certainty"]) + 0.05,
                )
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
        if historical_pattern_meta.get("prior_run_count") is not None:
            features["prior_run_count"] = historical_pattern_meta["prior_run_count"]
    _merge_context_features(features, summary.get("context"))
    return features


def _build_opportunity_payload(
    cluster: CategoryCluster,
    *,
    goal: PayablesGoal,
    confidence: float,
    owner_role: str,
    owner_name: str | None,
    owner_user_id: str | None,
    contract_id: str | None,
    supplier_risk: SupplierRisk,
    time_to_realise_days: int = _TIME_TO_REALISE_DAYS,
) -> dict[str, Any]:
    impact = cluster.total_cash_preservation_gbp
    days = cluster.max_early_payment_days
    title = f"Suppliers paid {days} days earlier than contracted terms"
    scope = [cluster.category_scope]
    category_label = _category_display_name(cluster.category)
    recommendation = (
        f"Reset payment-run rules to contracted terms for {category_label} "
        f"({cluster.supplier_count} supplier(s), {cluster.payment_count} early payment(s), "
        f"GBP {impact:,.0f} cash preservation opportunity)."
    )
    if contract_id:
        recommendation += f" Contract reference {contract_id}."

    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": impact,
        "confidence": confidence,
        "segment": goal.segment,
        "tags": [
            "payables",
            "early_supplier_payment",
            cluster.category_scope.removeprefix("category:"),
        ],
        "category": "early_supplier_payment",
        "customer_id": cluster.primary_supplier_id,
        "impact_currency": _DEFAULT_IMPACT_CURRENCY,
        "time_to_realise_days": time_to_realise_days,
        "supplier_risk": supplier_risk,
        "recommended_action": {
            "action_type": "ap_payment_run_rule_change",
            "owner_role": owner_role,
            "owner_name": owner_name,
            "owner_user_id": owner_user_id,
            "summary": (
                f"Reset payment-run rules to contracted terms for {category_label}."
            ),
            "scope": scope,
        },
    }


def _build_renegotiation_opportunity_payload(
    cluster: TermRenegotiationCluster,
    *,
    goal: PayablesGoal,
    confidence: float,
    owner_role: str,
    owner_name: str | None,
    owner_user_id: str | None,
    contract_id: str | None,
    supplier_risk: SupplierRisk,
) -> dict[str, Any]:
    impact = cluster.total_renegotiation_impact_gbp
    gap = cluster.max_terms_gap_days
    benchmark = cluster.category_benchmark_terms_days
    title = (
        f"Payment terms up to {gap} days shorter than "
        f"{_category_display_name(cluster.category)} category benchmark"
    )
    scope = [cluster.category_scope]
    category_label = _category_display_name(cluster.category)
    recommendation = (
        f"Renegotiate payment terms with {cluster.supplier_count} supplier(s) in "
        f"{category_label} to align with the category median of {benchmark} days "
        f"(GBP {impact:,.0f} working-capital uplift opportunity across "
        f"GBP {cluster.total_outstanding_gbp:,.0f} open AP)."
    )
    if contract_id:
        recommendation += f" Contract reference {contract_id}."

    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": impact,
        "confidence": confidence,
        "segment": goal.segment,
        "tags": [
            "payables",
            "ap_term_renegotiation",
            cluster.category_scope.removeprefix("category:"),
        ],
        "category": "ap_term_renegotiation",
        "customer_id": cluster.primary_supplier_id,
        "impact_currency": _DEFAULT_IMPACT_CURRENCY,
        "time_to_realise_days": _TIME_TO_REALISE_DAYS,
        "supplier_risk": supplier_risk,
        "recommended_action": {
            "action_type": "ap_term_renegotiation",
            "owner_role": owner_role,
            "owner_name": owner_name,
            "owner_user_id": owner_user_id,
            "summary": f"Renegotiate supplier payment terms for {category_label}.",
            "scope": scope,
        },
    }


def _emit_payment_evidence(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    findings: list[ApPaymentFinding],
    summary: dict[str, Any],
    kpi_outputs: dict[str, dict[str, Any]],
) -> tuple[list[str], dict[str, str]]:
    summary_evidence = _invoke_payables_tool(
        runtime,
        context=context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "read_ap_payments",
            "payload": {
                "goal": goal.model_dump(),
                "summary": summary,
            },
        },
    )
    evidence_ids = [summary_evidence["evidence_id"]]
    parent_id = evidence_ids[0]

    for kpi_id, kpi_output in kpi_outputs.items():
        kpi_evidence = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "kpi",
                "source_tool_id": "get_kpi",
                "parent_evidence_id": parent_id,
                "payload": {
                    "kpi_id": kpi_id,
                    "value": kpi_output["value"],
                    "unit": kpi_output.get("unit"),
                    "metadata": kpi_output.get("metadata", {}),
                },
            },
        )
        evidence_ids.append(kpi_evidence["evidence_id"])

    record_id_by_payment: dict[str, str] = {}
    for finding in findings:
        record_evidence = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_ap_payments",
                "parent_evidence_id": parent_id,
                "payload": finding.model_dump(),
            },
        )
        record_id = record_evidence["evidence_id"]
        evidence_ids.append(record_id)
        record_id_by_payment[finding.payment_id] = record_id

    return evidence_ids, record_id_by_payment


def _emit_renegotiation_evidence(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    candidates: list[TermRenegotiationCandidate],
    summary: dict[str, Any],
    parent_evidence_id: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    summary_evidence = _invoke_payables_tool(
        runtime,
        context=context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "read_ap_ledger",
            "parent_evidence_id": parent_evidence_id,
            "payload": {
                "goal": goal.model_dump(),
                "summary": {
                    "renegotiation_candidate_count": summary.get(
                        "renegotiation_candidate_count", 0
                    ),
                    "renegotiation_benchmarked_category_count": summary.get(
                        "renegotiation_benchmarked_category_count", 0
                    ),
                },
            },
        },
    )
    evidence_ids = [summary_evidence["evidence_id"]]
    parent_id = summary_evidence["evidence_id"]
    record_id_by_supplier: dict[str, str] = {}
    for candidate in candidates:
        record_evidence = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_ap_ledger",
                "parent_evidence_id": parent_id,
                "payload": candidate.model_dump(),
            },
        )
        record_id = record_evidence["evidence_id"]
        evidence_ids.append(record_id)
        record_id_by_supplier[candidate.supplier_id] = record_id
    return evidence_ids, record_id_by_supplier


def _score_cluster(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    summary: dict[str, Any],
    cluster: CategoryCluster,
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    return _invoke_payables_tool(
        runtime,
        context=context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_confidence_features(
                summary=summary,
                findings=list(cluster.findings),
                evidence_count=len(evidence_ids),
                as_of=context.as_of,
                historical_pattern_support=pattern_support,
                historical_pattern_meta=pattern_meta,
            ),
            "weights": {
                "factor_weights": confidence_policy.factor_weights.as_dict(),
                "rollup_weights": confidence_policy.rollup_weights.as_dict(),
            },
        },
    )


def _score_renegotiation_cluster(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    summary: dict[str, Any],
    cluster: TermRenegotiationCluster,
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    renegotiation_summary = {
        **summary,
        "payment_count": cluster.supplier_count,
        "repeat_early_payment_rate": 0.0,
    }
    return _invoke_payables_tool(
        runtime,
        context=context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_confidence_features(
                summary=renegotiation_summary,
                findings=[],
                evidence_count=len(evidence_ids),
                as_of=context.as_of,
                historical_pattern_support=pattern_support,
                historical_pattern_meta=pattern_meta,
            ),
            "weights": {
                "factor_weights": confidence_policy.factor_weights.as_dict(),
                "rollup_weights": confidence_policy.rollup_weights.as_dict(),
            },
        },
    )


def _write_cluster_opportunity(
    runtime: Any,
    *,
    context: AgentContext,
    opportunity_payload: dict[str, Any],
    evidence_ids: list[str],
    approval_policy: ApprovalPolicy,
    force_status: str | None = None,
) -> dict[str, Any]:
    input_payload: dict[str, Any] = {
        "opportunity": opportunity_payload,
        "evidence_ids": evidence_ids,
        "min_confidence_auto": approval_policy.min_confidence_auto,
        "min_cash_impact_gbp": approval_policy.min_impact_threshold,
    }
    if force_status is not None:
        input_payload["force_status"] = force_status
    return _invoke_payables_tool(
        runtime,
        context=context,
        tool_id="write_opportunity",
        input_payload=input_payload,
    )


def _queue_cluster_review(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
    primary_supplier_id: str | None = None,
    category_scope: str | None = None,
    payment_count: int | None = None,
    cumulative_early_payment_days: int | None = None,
    cluster: CategoryCluster | None = None,
) -> dict[str, Any] | None:
    if cluster is not None:
        primary_supplier_id = cluster.primary_supplier_id
        category_scope = cluster.category_scope
        payment_count = cluster.payment_count
        cumulative_early_payment_days = cluster.cumulative_early_payment_days
    if (
        primary_supplier_id is None
        or category_scope is None
        or payment_count is None
        or cumulative_early_payment_days is None
    ):
        raise ValueError("queue review requires cluster metadata")

    if opportunity_output["status"] != "pending_approval":
        return None

    due_by = context.as_of + timedelta(days=7)
    impact_gbp = float(opportunity_payload["estimated_cash_impact_gbp"])
    approval_tier, owners = _resolve_approval_routing(
        impact_gbp,
        approval_policy=approval_policy,
        supplier_risk=str(opportunity_payload.get("supplier_risk") or "medium"),
    )
    recommended_action = opportunity_payload["recommended_action"]

    base_payload: dict[str, Any] = {
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "estimated_cash_impact_gbp": impact_gbp,
        "confidence": opportunity_payload["confidence"],
        "supplier_id": primary_supplier_id,
        "payment_count": payment_count,
        "category_scope": category_scope,
        "cumulative_early_payment_days": cumulative_early_payment_days,
        "category": opportunity_payload["category"],
        "action_type": recommended_action["action_type"],
        "owner_role": recommended_action["owner_role"],
        "segment": goal.segment,
        "approval_tier": approval_tier,
        "approval_owners": list(owners),
    }

    queue_reviews: list[dict[str, Any]] = []
    for owner in owners:
        approver = _resolve_directory_owner(runtime, role=owner, segment=goal.segment)
        queue_output = _invoke_payables_tool(
            runtime,
            context=context,
            tool_id="queue_action_for_human",
            input_payload={
                "action_type": "review_opportunity",
                "opportunity_id": opportunity_output["opportunity_id"],
                "due_by": due_by.isoformat(),
                "owner": owner,
                "payload": {
                    **base_payload,
                    "approval_owner": owner,
                    "approval_owner_name": (
                        approver.owner_name if approver is not None else None
                    ),
                    "approval_owner_user_id": (
                        approver.user_id if approver is not None else None
                    ),
                },
            },
        )
        queue_reviews.append(
            {
                "queue_id": queue_output["queue_id"],
                "owner": owner,
                "owner_name": approver.owner_name if approver is not None else None,
                "status": queue_output["status"],
            }
        )

    primary = queue_reviews[0]
    return {
        "queue_id": primary["queue_id"],
        "status": primary["status"],
        "approval_tier": approval_tier,
        "approval_owners": list(owners),
        "queue_reviews": queue_reviews,
    }


def _process_cluster(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    cluster: CategoryCluster,
    summary: dict[str, Any],
    evidence_ids: list[str],
    record_id_by_payment: dict[str, str],
    contracts_by_supplier: dict[str, list[dict[str, Any]]],
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    linked_ids = [
        record_id_by_payment[finding.payment_id]
        for finding in cluster.findings
        if finding.payment_id in record_id_by_payment
    ]
    cluster_evidence_ids = list(dict.fromkeys([*evidence_ids, *linked_ids]))
    contracts = contracts_by_supplier.get(cluster.primary_supplier_id, [])
    contract_id = str(contracts[0]["contract_id"]) if contracts else None
    sibling_forecast = summary.get("sibling_forecast")
    in_pressure_window = bool(summary.get("forecast_payment_run_overlap"))

    supplier_risk = _derive_supplier_risk(
        category=cluster.category,
        cumulative_early_days=cluster.cumulative_early_payment_days,
        impact_gbp=cluster.total_cash_preservation_gbp,
        payment_amount_gbp=cluster.total_payment_amount_gbp,
        goal=goal,
        forecast=sibling_forecast if isinstance(sibling_forecast, dict) else None,
    )
    time_to_realise_days = _time_to_realise_days_with_forecast(
        base_days=_TIME_TO_REALISE_DAYS,
        forecast=sibling_forecast if isinstance(sibling_forecast, dict) else None,
        as_of=context.as_of,
        in_pressure_window=in_pressure_window,
    )

    confidence_output = _score_cluster(
        runtime,
        context=context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        evidence_ids=cluster_evidence_ids,
        confidence_policy=confidence_policy,
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = round(max(0.0, confidence - _DQ_PENALTY), 4)
    if (
        isinstance(sibling_forecast, dict)
        and in_pressure_window
        and _forecast_urgency_active(sibling_forecast)
    ):
        confidence = _apply_forecast_confidence_boost(confidence, sibling_forecast)

    opportunity_payload = _build_opportunity_payload(
        cluster,
        goal=goal,
        confidence=confidence,
        owner_role=_DEFAULT_OWNER_ROLE,
        owner_name=_resolve_owner_name(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=goal.segment,
        ),
        owner_user_id=_resolve_owner_user_id(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=goal.segment,
        ),
        contract_id=contract_id,
        supplier_risk=supplier_risk,
        time_to_realise_days=time_to_realise_days,
    )

    # Phase 38f: delay-payment style actions cannot auto-approve.
    from cfo_agent.governance.gate import (
        as_decision_dict,
        check_action,
        decision_blocks_auto_execute,
        map_payables_action_type,
    )

    action_type = str(
        (opportunity_payload.get("recommended_action") or {}).get("action_type") or ""
    )
    policy_action = map_payables_action_type(action_type)
    governance_decision = None
    force_status: str | None = None
    if policy_action is not None:
        engine = getattr(runtime, "engine", None)
        governance_decision = check_action(
            engine,
            action_requested=policy_action,
            actor=context.agent_id or PAYABLES_AGENT_ID,
            supplier=cluster.primary_supplier_id,
            amount_gbp=float(opportunity_payload["estimated_cash_impact_gbp"]),
            segment=goal.segment,
            run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            persist_audit=engine is not None,
            queue_approvals=False,
            enforce_permissions=False,
        )
        if decision_blocks_auto_execute(governance_decision):
            force_status = "pending_approval"

    opportunity_output = _write_cluster_opportunity(
        runtime,
        context=context,
        opportunity_payload=opportunity_payload,
        evidence_ids=cluster_evidence_ids,
        approval_policy=approval_policy,
        force_status=force_status,
    )
    queue_info = _queue_cluster_review(
        runtime,
        context=context,
        goal=goal,
        cluster=cluster,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
    )

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "supplier_id": cluster.primary_supplier_id,
        "customer_id": cluster.primary_supplier_id,
        "category": "early_supplier_payment",
        "category_scope": cluster.category_scope,
        "cumulative_early_payment_days": cluster.cumulative_early_payment_days,
        "supplier_count": cluster.supplier_count,
        "title": opportunity_payload["title"],
        "payment_amount_gbp": cluster.total_payment_amount_gbp,
        "early_payment_days": cluster.max_early_payment_days,
        "impact_amount": cluster.total_cash_preservation_gbp,
        "estimated_cash_impact_gbp": cluster.total_cash_preservation_gbp,
        "impact_currency": _DEFAULT_IMPACT_CURRENCY,
        "time_to_realise_days": time_to_realise_days,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "supplier_risk": supplier_risk,
        "recommended_action": opportunity_payload["recommended_action"],
        "evidence_ids": cluster_evidence_ids,
    }
    if governance_decision is not None:
        record["governance"] = as_decision_dict(governance_decision)
    if queue_info:
        record.update(queue_info)
        record["queue_status"] = queue_info["status"]
    return record


def _process_renegotiation_cluster(
    runtime: Any,
    *,
    context: AgentContext,
    goal: PayablesGoal,
    cluster: TermRenegotiationCluster,
    summary: dict[str, Any],
    evidence_ids: list[str],
    record_id_by_supplier: dict[str, str],
    contracts_by_supplier: dict[str, list[dict[str, Any]]],
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    linked_ids = [
        record_id_by_supplier[candidate.supplier_id]
        for candidate in cluster.candidates
        if candidate.supplier_id in record_id_by_supplier
    ]
    cluster_evidence_ids = list(dict.fromkeys([*evidence_ids, *linked_ids]))
    contracts = contracts_by_supplier.get(cluster.primary_supplier_id, [])
    contract_id = str(contracts[0]["contract_id"]) if contracts else None

    supplier_risk = _derive_renegotiation_supplier_risk(
        category=cluster.category,
        max_terms_gap_days=cluster.max_terms_gap_days,
        impact_gbp=cluster.total_renegotiation_impact_gbp,
        outstanding_gbp=cluster.total_outstanding_gbp,
        goal=goal,
    )

    confidence_output = _score_renegotiation_cluster(
        runtime,
        context=context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        evidence_ids=cluster_evidence_ids,
        confidence_policy=confidence_policy,
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = max(0.0, confidence - _DQ_PENALTY)

    opportunity_payload = _build_renegotiation_opportunity_payload(
        cluster,
        goal=goal,
        confidence=confidence,
        owner_role=_DEFAULT_OWNER_ROLE,
        owner_name=_resolve_owner_name(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=goal.segment,
        ),
        owner_user_id=_resolve_owner_user_id(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=goal.segment,
        ),
        contract_id=contract_id,
        supplier_risk=supplier_risk,
    )

    # Phase 38f: supplier terms changes cannot auto-approve.
    from cfo_agent.governance.gate import (
        as_decision_dict,
        check_action,
        decision_blocks_auto_execute,
        map_payables_action_type,
    )

    action_type = str(
        (opportunity_payload.get("recommended_action") or {}).get("action_type") or ""
    )
    policy_action = map_payables_action_type(action_type)
    governance_decision = None
    force_status: str | None = None
    if policy_action is not None:
        engine = getattr(runtime, "engine", None)
        governance_decision = check_action(
            engine,
            action_requested=policy_action,
            actor=context.agent_id or PAYABLES_AGENT_ID,
            supplier=cluster.primary_supplier_id,
            amount_gbp=float(opportunity_payload["estimated_cash_impact_gbp"]),
            segment=goal.segment,
            run_id=context.run_id,
            snapshot_id=context.snapshot_id,
            persist_audit=engine is not None,
            queue_approvals=False,
            enforce_permissions=False,
        )
        if decision_blocks_auto_execute(governance_decision):
            force_status = "pending_approval"

    opportunity_output = _write_cluster_opportunity(
        runtime,
        context=context,
        opportunity_payload=opportunity_payload,
        evidence_ids=cluster_evidence_ids,
        approval_policy=approval_policy,
        force_status=force_status,
    )
    queue_info = _queue_cluster_review(
        runtime,
        context=context,
        goal=goal,
        primary_supplier_id=cluster.primary_supplier_id,
        category_scope=cluster.category_scope,
        payment_count=cluster.supplier_count,
        cumulative_early_payment_days=cluster.max_terms_gap_days,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
    )

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "supplier_id": cluster.primary_supplier_id,
        "customer_id": cluster.primary_supplier_id,
        "category": "ap_term_renegotiation",
        "category_scope": cluster.category_scope,
        "terms_gap_days": cluster.max_terms_gap_days,
        "category_benchmark_terms_days": cluster.category_benchmark_terms_days,
        "supplier_count": cluster.supplier_count,
        "title": opportunity_payload["title"],
        "outstanding_gbp": cluster.total_outstanding_gbp,
        "impact_amount": cluster.total_renegotiation_impact_gbp,
        "estimated_cash_impact_gbp": cluster.total_renegotiation_impact_gbp,
        "impact_currency": _DEFAULT_IMPACT_CURRENCY,
        "time_to_realise_days": _TIME_TO_REALISE_DAYS,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "supplier_risk": supplier_risk,
        "recommended_action": opportunity_payload["recommended_action"],
        "evidence_ids": cluster_evidence_ids,
    }
    if governance_decision is not None:
        record["governance"] = as_decision_dict(governance_decision)
    if queue_info:
        record.update(queue_info)
        record["queue_status"] = queue_info["status"]
    return record


class PayablesAgent:
    """Deterministic payables agent for early payment and term renegotiation."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def id(self) -> str:
        return PAYABLES_AGENT_ID

    @property
    def version(self) -> str:
        return PAYABLES_AGENT_VERSION

    @property
    def inputs(self) -> list[AgentInputSpec]:
        return list(PAYABLES_INPUTS)

    @property
    def tools(self) -> list[ToolBinding]:
        return list(PAYABLES_TOOLS)

    @property
    def goal_schema(self) -> dict[str, Any]:
        return PayablesGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["summary", "opportunities"],
            "properties": {
                "summary": {"type": "object"},
                "findings": {"type": "array"},
                "renegotiation_candidates": {"type": "array"},
                "opportunities": {"type": "array"},
                "opportunity_count": {"type": "integer"},
            },
        }

    @property
    def triggers(self) -> list[Trigger]:
        return [
            ManualTrigger(),
            CronTrigger(expression=PAYABLES_POST_PAYMENT_RUN_CRON),
            CronTrigger(expression=PAYABLES_DAILY_OVERNIGHT_CRON),
            EventTrigger(event_type="ap.bill.approved"),
            EventTrigger(event_type="supplier.terms_changed"),
        ]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            min_confidence_auto=0.85,
            currency="GBP",
            min_impact_threshold=25_000,
            tier_routing_thresholds={
                "controller": 100_000,
                "cfo": 500_000,
            },
        )

    @property
    def confidence_policy(self) -> ConfidencePolicy:
        return ConfidencePolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = PayablesGoal.model_validate(goal)

        if self._runtime is None:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error="PayablesAgent requires a bound AgentRuntime for tool drill-down",
            )

        snapshot_lag_hours = compute_snapshot_lag_hours(
            context.as_of,
            context.snapshot_captured_at,
        )
        data_stale = is_snapshot_stale(snapshot_lag_hours)

        try:
            return self._run_pipeline(
                spec=spec,
                context=context,
                goal=goal,
                started_at=started_at,
                snapshot_lag_hours=snapshot_lag_hours,
                data_stale=data_stale,
            )
        except ToolExecutionError as exc:
            finished_at = datetime.now(UTC)
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=finished_at,
                goal=goal,
                error=str(exc),
            )

    def _run_pipeline(
        self,
        *,
        spec: PayablesGoal,
        context: AgentContext,
        goal: dict[str, Any],
        started_at: datetime,
        snapshot_lag_hours: float,
        data_stale: bool,
    ) -> AgentRun:
        payment_input: dict[str, Any] = {
            "lookback_days": spec.lookback_days,
            "min_days_early": spec.min_days_early,
            "early_only": spec.early_only,
            "limit": 500,
        }
        if spec.supplier_id is not None:
            payment_input["supplier_id"] = spec.supplier_id

        payments_output = _invoke_payables_tool(
            self._runtime,
            context=context,
            tool_id="read_ap_payments",
            input_payload=payment_input,
        )
        payment_records = payments_output.get("records", [])
        raw_findings = _records_to_findings(payment_records)

        ledger_input: dict[str, Any] = {"limit": 500}
        if spec.supplier_id is not None:
            ledger_input["supplier_id"] = spec.supplier_id
        ledger_output = _invoke_payables_tool(
            self._runtime,
            context=context,
            tool_id="read_ap_ledger",
            input_payload=ledger_input,
        )
        ledger_records = ledger_output.get("records", [])

        supplier_ids = {finding.supplier_id for finding in raw_findings}
        supplier_ids.update(
            str(row.get("supplier_id"))
            for row in ledger_records
            if row.get("supplier_id")
        )
        contracts_by_supplier = _load_supplier_contracts(
            self._runtime,
            context=context,
            supplier_ids=supplier_ids,
        )

        summary: dict[str, Any] = {
            "payment_count": len(payment_records),
            "ledger_count": len(ledger_records),
            "early_payment_count": sum(1 for row in payment_records if row.get("is_early")),
            "snapshot_lag_hours": round(snapshot_lag_hours, 4),
            "data_stale": data_stale,
            "data_quality_issues": [],
            "early_pay_discount_by_supplier": {},
        }

        resolved_bill_ids = sum(
            1 for row in payment_records if row.get("bill_id")
        )
        summary["ap_ledger_completeness"] = round(
            resolved_bill_ids / len(payment_records) if payment_records else 1.0,
            4,
        )
        early_count = summary["early_payment_count"]
        summary["repeat_early_payment_rate"] = round(
            early_count / len(payment_records) if payment_records else 0.0,
            4,
        )

        kpis = _load_payables_kpis(
            self._runtime,
            context=context,
            summary=summary,
        )
        summary["kpis"] = {
            kpi_id: output.get("value")
            for kpi_id, output in kpis.items()
            if output.get("value") is not None
        }

        total_ap_outstanding = float(summary["kpis"].get("total_ap_outstanding_gbp") or 0.0)
        summary["context"] = _collect_liquidity_context(
            self._runtime,
            context=context,
            total_ap_outstanding_gbp=total_ap_outstanding,
        )
        summary["payment_run_calendar"] = _load_payment_run_calendar(
            self._runtime,
            as_of=context.as_of,
            segment=spec.segment,
        )

        sibling_forecast = _load_sibling_forecast(
            self._runtime,
            parent_run_id=spec.parent_run_id,
            sibling_forecast=spec.sibling_forecast,
        )
        if sibling_forecast:
            summary["sibling_forecast"] = sibling_forecast
            summary["forecast_urgency_active"] = _forecast_urgency_active(sibling_forecast)
            summary["forecast_payment_run_overlap"] = _payment_runs_overlap_pressure(
                summary["payment_run_calendar"],
                sibling_forecast,
                as_of=context.as_of,
            )

        accepted_findings = _reason_findings(
            raw_findings,
            contracts_by_supplier=contracts_by_supplier,
            goal=spec,
            summary=summary,
        )
        summary["accepted_payment_count"] = len(accepted_findings)
        summary["total_payment_amount_gbp"] = round(
            math.fsum(f.amount_gbp for f in accepted_findings),
            2,
        )
        summary["total_cash_preservation_gbp"] = round(
            math.fsum(
                cash_preservation_gbp(
                    payment_amount_gbp=f.amount_gbp,
                    early_payment_days=f.early_payment_days,
                )
                for f in accepted_findings
            ),
            2,
        )
        if accepted_findings:
            summary["avg_early_payment_days"] = round(
                math.fsum(f.early_payment_days for f in accepted_findings)
                / len(accepted_findings),
                2,
            )

        clusters = _cluster_by_category(
            accepted_findings,
            goal=spec,
            contracts_by_supplier=contracts_by_supplier,
        )
        selected_clusters = _rank_and_select_clusters(
            clusters,
            forecast=sibling_forecast,
            payment_run_calendar=summary.get("payment_run_calendar"),
            as_of=context.as_of,
        )
        summary["category_count"] = len(clusters)
        summary["selected_category_count"] = len(selected_clusters)
        summary["supplier_count"] = len({f.supplier_id for f in accepted_findings})
        summary["selected_supplier_count"] = math.fsum(
            cluster.supplier_count for cluster in selected_clusters
        )

        evidence_ids, record_id_by_payment = _emit_payment_evidence(
            self._runtime,
            context=context,
            goal=spec,
            findings=accepted_findings,
            summary=summary,
            kpi_outputs=kpis,
        )
        summary["evidence_count"] = len(evidence_ids)

        opportunities: list[dict[str, Any]] = []
        for cluster in selected_clusters:
            opportunities.append(
                _process_cluster(
                    self._runtime,
                    context=context,
                    goal=spec,
                    cluster=cluster,
                    summary=summary,
                    evidence_ids=evidence_ids,
                    record_id_by_payment=record_id_by_payment,
                    contracts_by_supplier=contracts_by_supplier,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                )
            )

        supplier_profiles = _ledger_records_to_supplier_profiles(ledger_records)
        renegotiation_candidates = _detect_term_renegotiation_candidates(
            supplier_profiles,
            goal=spec,
            summary=summary,
        )
        renegotiation_clusters = _cluster_renegotiation_by_category(
            renegotiation_candidates,
            contracts_by_supplier=contracts_by_supplier,
        )
        selected_renegotiation_clusters = _rank_and_select_renegotiation_clusters(
            renegotiation_clusters
        )
        summary["renegotiation_category_count"] = len(renegotiation_clusters)
        summary["selected_renegotiation_category_count"] = len(
            selected_renegotiation_clusters
        )

        renegotiation_evidence_ids: list[str] = []
        record_id_by_supplier: dict[str, str] = {}
        if renegotiation_candidates:
            parent_evidence_id = evidence_ids[0] if evidence_ids else None
            renegotiation_evidence_ids, record_id_by_supplier = (
                _emit_renegotiation_evidence(
                    self._runtime,
                    context=context,
                    goal=spec,
                    candidates=renegotiation_candidates,
                    summary=summary,
                    parent_evidence_id=parent_evidence_id,
                )
            )
            evidence_ids = list(dict.fromkeys([*evidence_ids, *renegotiation_evidence_ids]))
            summary["evidence_count"] = len(evidence_ids)

        for cluster in selected_renegotiation_clusters:
            opportunities.append(
                _process_renegotiation_cluster(
                    self._runtime,
                    context=context,
                    goal=spec,
                    cluster=cluster,
                    summary=summary,
                    evidence_ids=renegotiation_evidence_ids or evidence_ids,
                    record_id_by_supplier=record_id_by_supplier,
                    contracts_by_supplier=contracts_by_supplier,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                )
            )

        summary["opportunity_count"] = len(opportunities)
        output: dict[str, Any] = {
            "summary": summary,
            "findings": [finding.model_dump() for finding in accepted_findings],
            "renegotiation_candidates": [
                candidate.model_dump() for candidate in renegotiation_candidates
            ],
            "evidence_ids": evidence_ids,
            "opportunities": opportunities,
            "opportunity_count": len(opportunities),
        }

        run_status = AgentRunStatus.COMPLETED
        if opportunities:
            primary = opportunities[0]
            summary["confidence"] = primary["confidence"]
            output["confidence_score_id"] = primary["confidence_score_id"]
            output["opportunity_id"] = primary["opportunity_id"]
            output["opportunity_status"] = primary["status"]
            if "queue_id" in primary:
                output["queue_id"] = primary["queue_id"]
                output["queue_status"] = primary["queue_status"]
            if any(opp["status"] == "pending_approval" for opp in opportunities):
                run_status = AgentRunStatus.NEEDS_APPROVAL

        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=run_status,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            goal=goal,
            output=output,
        )
