"""Billing leakage agent — contract vs billing reconciliation."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Sequence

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
from cfo_agent.agent.snapshot_freshness import compute_snapshot_lag_hours
from cfo_agent.scheduler.constants import (
    BILLING_LEAKAGE_CRON_TIMEZONE,
    BILLING_LEAKAGE_DAILY_CRON,
)
from cfo_agent.scheduler.events import SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

logger = logging.getLogger(__name__)

BILLING_LEAKAGE_AGENT_ID = "billing-leakage-agent"
BILLING_LEAKAGE_AGENT_VERSION = "1.1.0"

BILLING_LEAKAGE_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="contract",
        source="contract",
        description="Customer contracts with CPI uplift and annual value metadata.",
    ),
    AgentInputSpec(
        key="contract_pricing_rule",
        source="contract_pricing_rule",
        description="Billing rate cards linked to contracts.",
    ),
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        description="Coarse invoice ledger window for billed revenue comparison.",
    ),
    AgentInputSpec(
        key="invoice_ar_line",
        source="invoice_ar_line",
        required=False,
        description="Invoice line items for rate-card variance detection.",
    ),
    AgentInputSpec(
        key="unbilled_milestone",
        source="unbilled_milestone",
        required=False,
        description="Completed milestones not yet invoiced.",
    ),
    AgentInputSpec(
        key="customer_master",
        source="customer_master",
        required=False,
        description="Customer master for opportunity attribution.",
    ),
)

BILLING_LEAKAGE_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="read_contracts"),
    ToolBinding(tool_id="read_invoices"),
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="write_opportunity"),
    ToolBinding(tool_id="queue_action_for_human"),
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    BILLING_LEAKAGE_AGENT_ID: BILLING_LEAKAGE_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    BILLING_LEAKAGE_AGENT_ID: BILLING_LEAKAGE_TOOLS,
}

OpportunityCategory = Literal["billing_leakage", "unbilled_revenue", "missed_uplift"]
ActionType = Literal["billing_rule_correction", "milestone_true_up", "rate_card_correction"]

_DEFAULT_OWNER_ROLE = "commercial_finance"
_DEFAULT_SEGMENT = "Commercial"
_DEFAULT_IMPACT_CURRENCY = "GBP"
_TIME_TO_REALISE_DAYS = 10
_TIME_TO_REALISE_MILESTONE_DAYS = 10
_TIME_TO_REALISE_RATE_CARD_DAYS = 14
_RATE_UNIT_TOLERANCE_GBP = 0.01
_DQ_PENALTY = 0.05
_COMPLETED_NOT_INVOICED = "completed_not_invoiced"

_APPROVAL_TIER_COMMERCIAL = "commercial_finance"
_APPROVAL_TIER_CONTROLLER = "controller"
_APPROVAL_TIER_DUAL = "dual"
_IDENTITY_ROLES = (_DEFAULT_OWNER_ROLE, "controller", "cfo")


class BillingLeakageToolFailure(ToolExecutionError):
    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(message)
        self.tool_id = tool_id


class BillingLeakageGoal(BaseModel):
    model_config = ConfigDict(frozen=True)

    segment: str = Field(default=_DEFAULT_SEGMENT)
    currency: str = Field(default=_DEFAULT_IMPACT_CURRENCY)
    entities: list[str] = Field(default_factory=list)
    min_impact_gbp: float = Field(default=0.0, ge=0.0)
    period_start: str | None = None
    period_end: str | None = None
    parent_run_id: str | None = None


@dataclass(frozen=True)
class MissedUpliftCluster:
    uplift_index: str
    uplift_rate: float
    last_uplift_due_date: str
    contracts: tuple[dict[str, Any], ...]
    total_annual_value_gbp: float
    total_leakage_gbp: float
    rate_card_ids: tuple[str, ...]
    sample_contract_id: str
    sample_party_id: str


@dataclass(frozen=True)
class UnbilledMilestoneCluster:
    customer_id: str
    contract_id: str
    milestones: tuple[dict[str, Any], ...]
    total_unbilled_gbp: float
    currency: str
    earliest_completion_date: str
    latest_completion_date: str


@dataclass(frozen=True)
class RateCardVarianceLine:
    line_id: str
    invoice_id: str
    customer_id: str
    contract_id: str
    role_or_sku: str
    billed_rate: float
    quantity: float
    card_rate: float
    variance_gbp: float
    rate_card_id: str


@dataclass(frozen=True)
class RateCardVarianceCluster:
    rate_card_id: str
    role_or_sku: str
    lines: tuple[RateCardVarianceLine, ...]
    total_variance_gbp: float
    sample_customer_id: str
    sample_contract_id: str
    sample_invoice_id: str


@dataclass(frozen=True)
class ContractsIndex:
    by_id: dict[str, dict[str, Any]]
    by_party: dict[str, list[dict[str, Any]]]
    rate_card_by_contract_id: dict[str, str]
    rate_card_by_party_id: dict[str, str]


def _coerce_row_list(value: Any) -> list[dict[str, Any]]:
    """Return only dict rows from a hydrator snapshot list."""
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _preferred_rate_card_id(contract: dict[str, Any]) -> str | None:
    card_ids = _rate_card_ids_for_contract(contract)
    if not card_ids:
        return None
    return sorted(card_ids)[0]


def _customer_contracts(
    rows: Any,
    *,
    entities: list[str],
) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []

    scoped_entities = {entity.strip() for entity in entities if entity and entity.strip()}
    contracts: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue

        party_type = row.get("party_type")
        if not party_type or str(party_type).lower() != "customer":
            continue

        party_id = str(row.get("party_id") or "")
        if scoped_entities and party_id not in scoped_entities:
            continue

        contracts.append(row)
    return contracts


def _parse_contract_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip()
    if not text:
        return None
    try:
        if "T" in text or text.endswith("Z") or "+" in text[10:]:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _contract_pricing_missing(contract: dict[str, Any]) -> bool:
    try:
        annual_value = float(contract.get("annual_value") or 0.0)
    except (TypeError, ValueError):
        annual_value = 0.0
    if annual_value <= 0:
        return True

    uplift_index = contract.get("uplift_index")
    if not uplift_index or str(uplift_index).lower() == "none":
        return True

    try:
        uplift_rate = float(contract.get("uplift_rate") or 0.0)
    except (TypeError, ValueError):
        uplift_rate = 0.0
    if uplift_rate <= 0:
        return True

    return False


def _annualised_uplift_leakage_gbp(contract: dict[str, Any]) -> float:
    annual_value = _line_numeric(contract.get("annual_value"))
    uplift_rate = _line_numeric(contract.get("uplift_rate"))
    if annual_value <= 0 or uplift_rate <= 0:
        return 0.0
    return round(annual_value * uplift_rate, 2)


def _rate_card_ids_for_contract(contract: dict[str, Any]) -> set[str]:
    card_ids: set[str] = set()
    rate_card_id = contract.get("rate_card_id")
    if rate_card_id:
        card_ids.add(str(rate_card_id))
    for rule in contract.get("pricing_rules") or []:
        if isinstance(rule, dict) and rule.get("rate_card_id"):
            card_ids.add(str(rule["rate_card_id"]))
    return card_ids


def _is_missed_uplift_candidate(contract: dict[str, Any], *, as_of: datetime) -> bool:
    if contract.get("uplift_applied") is not False:
        return False

    uplift_index = contract.get("uplift_index")
    if not uplift_index or str(uplift_index).lower() == "none":
        return False

    due_date = _parse_contract_date(contract.get("last_uplift_due_date"))
    if due_date is None or due_date > as_of.date():
        return False

    return not _contract_pricing_missing(contract)


def _detect_missed_uplift_clusters(
    contracts: list[dict[str, Any]],
    *,
    as_of: datetime,
    entities: list[str],
) -> tuple[list[MissedUpliftCluster], list[dict[str, Any]]]:
    scoped = _customer_contracts(contracts, entities=entities)
    dq_issues: list[dict[str, Any]] = []
    groups: dict[tuple[str, float, str], list[dict[str, Any]]] = defaultdict(list)

    for contract in scoped:
        uplift_index = contract.get("uplift_index")
        has_uplift = bool(uplift_index) and str(uplift_index).lower() != "none"
        if not has_uplift:
            continue

        if contract.get("uplift_applied") is True:
            continue

        due_date = _parse_contract_date(contract.get("last_uplift_due_date"))
        if due_date is None or due_date > as_of.date():
            continue

        if contract.get("uplift_applied") is None:
            dq_issues.append(
                {
                    "issue_type": "uplift_applied_unknown",
                    "contract_id": contract.get("contract_id"),
                    "party_id": contract.get("party_id"),
                }
            )
            continue

        if contract.get("uplift_applied") is not False:
            continue

        if _contract_pricing_missing(contract):
            dq_issues.append(
                {
                    "issue_type": "contract_pricing_missing",
                    "contract_id": contract.get("contract_id"),
                    "party_id": contract.get("party_id"),
                }
            )
            continue

        uplift_rate = round(_line_numeric(contract.get("uplift_rate")), 6)
        if uplift_rate <= 0:
            continue
        groups[(str(uplift_index), uplift_rate, due_date.isoformat())].append(contract)

    clusters: list[MissedUpliftCluster] = []
    for (uplift_index, uplift_rate, due_date), group_contracts in sorted(groups.items()):
        total_annual = round(
            sum(_line_numeric(contract.get("annual_value")) for contract in group_contracts),
            2,
        )
        total_leakage = round(
            sum(_annualised_uplift_leakage_gbp(contract) for contract in group_contracts),
            2,
        )
        rate_card_ids = tuple(
            sorted(
                {
                    card_id
                    for contract in group_contracts
                    for card_id in _rate_card_ids_for_contract(contract)
                }
            )
        )
        sample = group_contracts[0]
        clusters.append(
            MissedUpliftCluster(
                uplift_index=uplift_index,
                uplift_rate=uplift_rate,
                last_uplift_due_date=due_date,
                contracts=tuple(group_contracts),
                total_annual_value_gbp=total_annual,
                total_leakage_gbp=total_leakage,
                rate_card_ids=rate_card_ids,
                sample_contract_id=str(sample.get("contract_id") or ""),
                sample_party_id=str(sample.get("party_id") or ""),
            )
        )
    return clusters, dq_issues


def _scoped_milestone_rows(
    rows: Any,
    *,
    entities: list[str],
) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []

    scoped_entities = {entity.strip() for entity in entities if entity and entity.strip()}
    milestones: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "").lower() != _COMPLETED_NOT_INVOICED:
            continue

        customer_id = str(row.get("customer_id") or "").strip()
        if scoped_entities and customer_id not in scoped_entities:
            continue

        milestones.append(row)
    return milestones


def _milestone_amount_gbp(row: dict[str, Any]) -> float | None:
    try:
        amount = float(row.get("amount") or 0.0)
    except (TypeError, ValueError):
        return None
    if amount <= 0:
        return None
    return round(amount, 2)


def _milestone_completion_dates(
    milestones: list[dict[str, Any]],
) -> tuple[str, str]:
    dates = [
        parsed
        for milestone in milestones
        if (parsed := _parse_contract_date(milestone.get("completion_date"))) is not None
    ]
    if not dates:
        return ("", "")
    earliest = min(dates).isoformat()
    latest = max(dates).isoformat()
    return earliest, latest


def _detect_unbilled_milestone_clusters(
    rows: list[dict[str, Any]],
    *,
    as_of: datetime,
    entities: list[str],
) -> tuple[list[UnbilledMilestoneCluster], list[dict[str, Any]]]:
    scoped = _scoped_milestone_rows(rows, entities=entities)
    dq_issues: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for milestone in scoped:
        completion_date = _parse_contract_date(milestone.get("completion_date"))
        if completion_date is None or completion_date > as_of.date():
            continue

        customer_id = str(milestone.get("customer_id") or "").strip()
        if not customer_id:
            dq_issues.append(
                {
                    "issue_type": "milestone_customer_missing",
                    "milestone_id": milestone.get("milestone_id"),
                }
            )
            continue

        if _milestone_amount_gbp(milestone) is None:
            dq_issues.append(
                {
                    "issue_type": "milestone_amount_missing",
                    "milestone_id": milestone.get("milestone_id"),
                    "customer_id": customer_id,
                    "contract_id": milestone.get("contract_id"),
                }
            )
            continue

        contract_id = str(milestone.get("contract_id") or "")
        groups[(customer_id, contract_id)].append(milestone)

    clusters: list[UnbilledMilestoneCluster] = []
    for (customer_id, contract_id), group_milestones in sorted(groups.items()):
        total_unbilled = round(
            sum(_milestone_amount_gbp(milestone) or 0.0 for milestone in group_milestones),
            2,
        )
        currency = str(group_milestones[0].get("currency") or _DEFAULT_IMPACT_CURRENCY)
        earliest, latest = _milestone_completion_dates(group_milestones)
        clusters.append(
            UnbilledMilestoneCluster(
                customer_id=customer_id,
                contract_id=contract_id,
                milestones=tuple(group_milestones),
                total_unbilled_gbp=total_unbilled,
                currency=currency,
                earliest_completion_date=earliest,
                latest_completion_date=latest,
            )
        )
    return clusters, dq_issues


def _contracts_index(
    contracts: list[dict[str, Any]],
) -> ContractsIndex:
    by_id: dict[str, dict[str, Any]] = {}
    by_party: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rate_card_by_contract_id: dict[str, str] = {}
    rate_card_by_party_id: dict[str, str] = {}

    for contract in contracts:
        contract_id = str(contract.get("contract_id") or "")
        if contract_id:
            by_id[contract_id] = contract
            preferred = _preferred_rate_card_id(contract)
            if preferred is not None:
                rate_card_by_contract_id[contract_id] = preferred

        party_id = str(contract.get("party_id") or "")
        if party_id:
            by_party[party_id].append(contract)
            if party_id not in rate_card_by_party_id:
                preferred = _preferred_rate_card_id(contract)
                if preferred is not None:
                    rate_card_by_party_id[party_id] = preferred

    return ContractsIndex(
        by_id=by_id,
        by_party=dict(by_party),
        rate_card_by_contract_id=rate_card_by_contract_id,
        rate_card_by_party_id=rate_card_by_party_id,
    )


def _build_pricing_rate_index(
    pricing_rules: list[dict[str, Any]],
    *,
    as_of: datetime,
) -> dict[tuple[str, str], float]:
    as_of_date = as_of.date()
    best: dict[tuple[str, str], tuple[date, float]] = {}
    for rule in pricing_rules:
        if not isinstance(rule, dict):
            continue
        rate_card_id = str(rule.get("rate_card_id") or "")
        role_or_sku = str(rule.get("role_or_sku") or "")
        if not rate_card_id or not role_or_sku:
            continue
        try:
            rate = float(rule.get("rate") or 0.0)
        except (TypeError, ValueError):
            continue
        if rate <= 0:
            continue
        effective_from = _parse_contract_date(rule.get("effective_from")) or date.min
        effective_to = _parse_contract_date(rule.get("effective_to"))
        if effective_from > as_of_date:
            continue
        if effective_to is not None and effective_to < as_of_date:
            continue
        key = (rate_card_id, role_or_sku)
        existing = best.get(key)
        if existing is None or effective_from >= existing[0]:
            best[key] = (effective_from, rate)
    return {key: value[1] for key, value in best.items()}


def _line_numeric(value: Any, *, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _merge_invoice_lines(*sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for source in sources:
        for row in source:
            if not isinstance(row, dict):
                continue
            line_id = str(row.get("line_id") or "")
            if not line_id:
                continue
            merged[line_id] = row
    return list(merged.values())


def _invoice_lines_from_drill(invoice_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for invoice in invoice_records:
        if not isinstance(invoice, dict):
            continue
        invoice_id = str(invoice.get("invoice_id") or "")
        customer_id = str(invoice.get("customer_id") or "")
        for line in invoice.get("lines") or []:
            if not isinstance(line, dict):
                continue
            enriched = dict(line)
            enriched.setdefault("invoice_id", invoice_id)
            enriched.setdefault("customer_id", customer_id)
            lines.append(enriched)
    return lines


def _scoped_invoice_lines(
    rows: list[dict[str, Any]],
    *,
    entities: list[str],
) -> list[dict[str, Any]]:
    scoped_entities = {entity.strip() for entity in entities if entity and entity.strip()}
    scoped: list[dict[str, Any]] = []
    for row in rows:
        customer_id = str(row.get("customer_id") or "").strip()
        if scoped_entities and customer_id not in scoped_entities:
            continue
        scoped.append(row)
    return scoped


def _resolve_line_rate_card_id(
    line: dict[str, Any],
    *,
    contracts_index: ContractsIndex,
) -> str | None:
    line_rate_card = line.get("rate_card_id")
    if line_rate_card:
        return str(line_rate_card)

    contract_id = str(line.get("contract_id") or "")
    if contract_id:
        preferred = contracts_index.rate_card_by_contract_id.get(contract_id)
        if preferred:
            return preferred

    customer_id = str(line.get("customer_id") or "")
    return contracts_index.rate_card_by_party_id.get(customer_id)


def _line_underbilling_gbp(
    *,
    billed_rate: float,
    card_rate: float,
    quantity: float,
) -> float:
    if billed_rate + _RATE_UNIT_TOLERANCE_GBP >= card_rate:
        return 0.0
    return round((card_rate - billed_rate) * quantity, 2)


def _detect_rate_card_variance_clusters(
    lines: list[dict[str, Any]],
    *,
    contracts: list[dict[str, Any]],
    pricing_rules: list[dict[str, Any]],
    as_of: datetime,
    entities: list[str],
) -> tuple[list[RateCardVarianceCluster], list[dict[str, Any]]]:
    scoped_lines = _scoped_invoice_lines(lines, entities=entities)
    contracts_index = _contracts_index(contracts)
    rate_index = _build_pricing_rate_index(pricing_rules, as_of=as_of)
    dq_issues: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[RateCardVarianceLine]] = defaultdict(list)

    for line in scoped_lines:
        role_or_sku = str(line.get("role_or_sku") or "").strip()
        if not role_or_sku:
            dq_issues.append(
                {
                    "issue_type": "invoice_line_role_missing",
                    "line_id": line.get("line_id"),
                    "invoice_id": line.get("invoice_id"),
                }
            )
            continue

        quantity = _line_numeric(line.get("quantity"), default=1.0)
        if quantity <= 0:
            dq_issues.append(
                {
                    "issue_type": "invoice_line_quantity_missing",
                    "line_id": line.get("line_id"),
                    "invoice_id": line.get("invoice_id"),
                }
            )
            continue

        billed_rate = _line_numeric(line.get("billed_rate"))
        if billed_rate <= 0:
            dq_issues.append(
                {
                    "issue_type": "invoice_line_rate_missing",
                    "line_id": line.get("line_id"),
                    "invoice_id": line.get("invoice_id"),
                }
            )
            continue

        rate_card_id = _resolve_line_rate_card_id(
            line,
            contracts_index=contracts_index,
        )
        if not rate_card_id:
            dq_issues.append(
                {
                    "issue_type": "contract_pricing_missing",
                    "line_id": line.get("line_id"),
                    "invoice_id": line.get("invoice_id"),
                    "customer_id": line.get("customer_id"),
                }
            )
            continue

        card_rate = rate_index.get((rate_card_id, role_or_sku))
        if card_rate is None:
            dq_issues.append(
                {
                    "issue_type": "contract_pricing_missing",
                    "line_id": line.get("line_id"),
                    "invoice_id": line.get("invoice_id"),
                    "rate_card_id": rate_card_id,
                    "role_or_sku": role_or_sku,
                }
            )
            continue

        variance_gbp = _line_underbilling_gbp(
            billed_rate=billed_rate,
            card_rate=card_rate,
            quantity=quantity,
        )
        if variance_gbp <= 0:
            continue

        customer_id = str(line.get("customer_id") or "")
        contract_id = str(line.get("contract_id") or "")
        variance_line = RateCardVarianceLine(
            line_id=str(line.get("line_id") or ""),
            invoice_id=str(line.get("invoice_id") or ""),
            customer_id=customer_id,
            contract_id=contract_id,
            role_or_sku=role_or_sku,
            billed_rate=round(billed_rate, 2),
            quantity=round(quantity, 4),
            card_rate=round(card_rate, 2),
            variance_gbp=variance_gbp,
            rate_card_id=rate_card_id,
        )
        groups[(rate_card_id, role_or_sku)].append(variance_line)

    clusters: list[RateCardVarianceCluster] = []
    for (rate_card_id, role_or_sku), group_lines in sorted(groups.items()):
        total_variance = round(sum(line.variance_gbp for line in group_lines), 2)
        sample = group_lines[0]
        clusters.append(
            RateCardVarianceCluster(
                rate_card_id=rate_card_id,
                role_or_sku=role_or_sku,
                lines=tuple(group_lines),
                total_variance_gbp=total_variance,
                sample_customer_id=sample.customer_id,
                sample_contract_id=sample.contract_id,
                sample_invoice_id=sample.invoice_id,
            )
        )
    return clusters, dq_issues


def _observe_snapshot(
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
) -> dict[str, Any]:
    contracts = _customer_contracts(
        context.data.get("contract"),
        entities=goal.entities,
    )
    milestone_rows = _coerce_row_list(context.data.get("unbilled_milestone"))
    pricing_rows = _coerce_row_list(context.data.get("contract_pricing_rule"))
    invoice_rows = _coerce_row_list(context.data.get("invoice_ar"))
    invoice_line_rows = _coerce_row_list(context.data.get("invoice_ar_line"))
    customer_rows = _coerce_row_list(context.data.get("customer_master"))

    uplift_due = [
        contract
        for contract in contracts
        if contract.get("uplift_index")
        and str(contract.get("uplift_index")).lower() != "none"
        and contract.get("uplift_applied") is False
    ]
    unbilled = [
        row
        for row in milestone_rows
        if isinstance(row, dict)
        and str(row.get("status") or "").lower() == "completed_not_invoiced"
    ]

    return {
        "segment": goal.segment,
        "currency": goal.currency,
        "customer_contract_count": len(contracts),
        "pricing_rule_count": len(pricing_rows),
        "invoice_count": len(invoice_rows),
        "invoice_line_count": len(invoice_line_rows),
        "customer_count": len(customer_rows),
        "uplift_pending_contract_count": len(uplift_due),
        "unbilled_milestone_count": len(unbilled),
        "detection_phase": "33g_billing_leakage",
        "pipeline_ready": True,
    }


def _invoke_billing_tool(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    tool_id: str,
    input_payload: dict[str, Any],
) -> dict[str, Any]:
    try:
        result = runtime.invoke_tool_for_agent(
            agent,
            context,
            ToolInvocation(tool_id=tool_id, input=input_payload),
        )
        return result.output
    except ToolExecutionError as exc:
        raise BillingLeakageToolFailure(tool_id, str(exc)) from exc


def _resolve_directory_owners(
    runtime: Any,
    *,
    segment: str | None,
) -> dict[str, Any]:
    """Pre-resolve approval roles once per run to avoid repeated directory lookups."""
    engine = getattr(runtime, "engine", None)
    if engine is None:
        return {role: None for role in _IDENTITY_ROLES}

    from cfo_agent.identity.resolver import resolve_owner

    return {
        role: resolve_owner(engine, role=role, segment=segment)
        for role in _IDENTITY_ROLES
    }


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
) -> tuple[str, tuple[str, ...]]:
    dual_threshold = _tier_routing_threshold(approval_policy, "cfo", 500_000)
    controller_threshold = _tier_routing_threshold(
        approval_policy,
        "controller",
        100_000,
    )
    if impact_gbp >= dual_threshold:
        return _APPROVAL_TIER_DUAL, ("cfo", "controller")
    if impact_gbp >= controller_threshold:
        return _APPROVAL_TIER_CONTROLLER, ("controller",)
    return _APPROVAL_TIER_COMMERCIAL, (_DEFAULT_OWNER_ROLE,)


def _drill_contracts(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
) -> tuple[list[dict[str, Any]], str | None]:
    contract_input: dict[str, Any] = {
        "party_type": "customer",
        "include_pricing_rules": True,
        "active_as_of": context.as_of.isoformat(),
        "limit": 500,
    }
    if goal.entities:
        contract_input["party_ids"] = goal.entities

    try:
        output = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="read_contracts",
            input_payload=contract_input,
        )
        records = output.get("records", [])
        if isinstance(records, list):
            return records, None
        return [], "read_contracts returned non-list records"
    except BillingLeakageToolFailure as exc:
        logger.warning("read_contracts drill-down failed: %s", exc)
        return [], str(exc)


def _drill_invoices(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
) -> tuple[list[dict[str, Any]], str | None]:
    try:
        output = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="read_invoices",
            input_payload={"limit": 500, "include_lines": True},
        )
        records = output.get("records", [])
        if isinstance(records, list):
            return records, None
        return [], "read_invoices returned non-list records"
    except BillingLeakageToolFailure as exc:
        logger.warning("read_invoices drill-down failed: %s", exc)
        return [], str(exc)


def _sample_invoice_for_cluster(
    cluster: MissedUpliftCluster,
    invoice_records: list[dict[str, Any]],
) -> dict[str, Any] | None:
    party_ids = {str(contract.get("party_id") or "") for contract in cluster.contracts}
    for invoice in invoice_records:
        customer_id = str(invoice.get("customer_id") or "")
        if customer_id in party_ids:
            return invoice
    return invoice_records[0] if invoice_records else None


def _emit_missed_uplift_evidence(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: MissedUpliftCluster,
    invoice_records: list[dict[str, Any]],
) -> list[str]:
    query_output = _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "read_contracts",
            "payload": {
                "goal": goal.model_dump(),
                "summary": summary,
                "cluster": {
                    "uplift_index": cluster.uplift_index,
                    "uplift_rate": cluster.uplift_rate,
                    "last_uplift_due_date": cluster.last_uplift_due_date,
                    "contract_count": len(cluster.contracts),
                    "total_leakage_gbp": cluster.total_leakage_gbp,
                },
            },
        },
    )
    evidence_ids = [query_output["evidence_id"]]
    parent_id = evidence_ids[0]

    for contract in cluster.contracts[:5]:
        contract_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_contracts",
                "parent_evidence_id": parent_id,
                "payload": contract,
            },
        )
        evidence_ids.append(contract_evidence["evidence_id"])

    for rate_card_id in cluster.rate_card_ids[:3]:
        rate_card_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_contracts",
                "parent_evidence_id": parent_id,
                "payload": {"rate_card_id": rate_card_id, "entity_type": "rate_card"},
            },
        )
        evidence_ids.append(rate_card_evidence["evidence_id"])

    sample_invoice = _sample_invoice_for_cluster(cluster, invoice_records)
    if sample_invoice is not None:
        invoice_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_invoices",
                "parent_evidence_id": parent_id,
                "payload": sample_invoice,
            },
        )
        evidence_ids.append(invoice_evidence["evidence_id"])

    return evidence_ids


def _build_confidence_features(
    *,
    summary: dict[str, Any],
    cluster: MissedUpliftCluster,
    evidence_count: int,
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    contract_count = len(cluster.contracts)
    priced = sum(
        1
        for contract in cluster.contracts
        if float(contract.get("annual_value") or 0.0) > 0
        and float(contract.get("uplift_rate") or 0.0) > 0
    )
    with_rate_card = sum(
        1 for contract in cluster.contracts if _rate_card_ids_for_contract(contract)
    )
    dq_count = len(summary.get("data_quality_issues") or [])
    features: dict[str, Any] = {
        "contract_count": contract_count,
        "contract_pricing_coverage": priced / contract_count if contract_count else 0.0,
        "rate_card_completeness": with_rate_card / contract_count if contract_count else 0.0,
        "evidence_count": evidence_count,
        "snapshot_lag_hours": float(summary.get("snapshot_lag_hours", 0.0)),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": max(0.5, 0.85 - dq_count * _DQ_PENALTY),
        "as_of": as_of.isoformat(),
        "uplift_index": cluster.uplift_index,
        "uplift_rate": cluster.uplift_rate,
    }
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
        if historical_pattern_meta.get("prior_run_count") is not None:
            features["prior_run_count"] = historical_pattern_meta["prior_run_count"]
    return features


def _score_missed_uplift_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: MissedUpliftCluster,
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    return _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_confidence_features(
                summary=summary,
                cluster=cluster,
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


def _build_missed_uplift_opportunity_payload(
    cluster: MissedUpliftCluster,
    *,
    goal: BillingLeakageGoal,
    confidence: float,
    owner_identity: Any | None,
) -> dict[str, Any]:
    contract_count = len(cluster.contracts)
    uplift_pct = cluster.uplift_rate * 100
    title = "Contract pricing mismatch — CPI uplift not applied"
    recommendation = (
        f"{contract_count} customer contract(s) have {cluster.uplift_index} uplift "
        f"of {uplift_pct:.1f}% due {cluster.last_uplift_due_date} that has not been "
        f"applied to billing. Annualised underbilling is estimated at "
        f"£{cluster.total_leakage_gbp:,.0f}."
    )
    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": cluster.total_leakage_gbp,
        "confidence": confidence,
        "segment": goal.segment,
        "category": "missed_uplift",
        "impact_currency": goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_DAYS,
        "customer_id": cluster.sample_party_id or None,
        "tags": ["missed_uplift", cluster.uplift_index],
        "recommended_action": {
            "action_type": "billing_rule_correction",
            "summary": (
                f"Apply {cluster.uplift_index} uplift of {uplift_pct:.1f}% across "
                f"{contract_count} contract(s)"
            ),
            "owner_role": _DEFAULT_OWNER_ROLE,
            "owner_name": owner_identity.owner_name if owner_identity else None,
            "owner_user_id": owner_identity.user_id if owner_identity else None,
        },
    }


def _write_cluster_opportunity(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    opportunity_payload: dict[str, Any],
    evidence_ids: list[str],
    approval_policy: ApprovalPolicy,
) -> dict[str, Any]:
    return _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="write_opportunity",
        input_payload={
            "opportunity": opportunity_payload,
            "evidence_ids": evidence_ids,
            "min_confidence_auto": approval_policy.min_confidence_auto,
            "min_cash_impact_gbp": approval_policy.min_impact_threshold,
        },
    )


def _queue_opportunity_review(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    customer_id: str | None,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
    identity_cache: dict[str, Any],
    queue_context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if opportunity_output["status"] != "pending_approval":
        return None

    due_by = context.as_of + timedelta(days=7)
    impact_gbp = float(opportunity_payload["estimated_cash_impact_gbp"])
    approval_tier, owners = _resolve_approval_routing(
        impact_gbp,
        approval_policy=approval_policy,
    )
    recommended_action = opportunity_payload["recommended_action"]

    base_payload: dict[str, Any] = {
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "estimated_cash_impact_gbp": impact_gbp,
        "confidence": opportunity_payload["confidence"],
        "customer_id": customer_id,
        "category": opportunity_payload["category"],
        "action_type": recommended_action["action_type"],
        "owner_role": recommended_action["owner_role"],
        "segment": goal.segment,
        "approval_tier": approval_tier,
        "approval_owners": list(owners),
    }
    if queue_context:
        base_payload.update(queue_context)

    queue_reviews: list[dict[str, Any]] = []
    for owner in owners:
        approver = identity_cache.get(owner)
        queue_output = _invoke_billing_tool(
            runtime,
            agent,
            context,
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


def _queue_cluster_review(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    cluster: MissedUpliftCluster,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any] | None:
    return _queue_opportunity_review(
        runtime,
        agent,
        context,
        goal=goal,
        customer_id=cluster.sample_party_id,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
        queue_context={
            "contract_count": len(cluster.contracts),
            "uplift_index": cluster.uplift_index,
            "last_uplift_due_date": cluster.last_uplift_due_date,
        },
    )


def _process_missed_uplift_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: MissedUpliftCluster,
    invoice_records: list[dict[str, Any]],
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any]:
    evidence_ids = _emit_missed_uplift_evidence(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        invoice_records=invoice_records,
    )
    confidence_output = _score_missed_uplift_cluster(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        evidence_ids=evidence_ids,
        confidence_policy=confidence_policy,
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = round(max(0.0, confidence - _DQ_PENALTY), 4)

    opportunity_payload = _build_missed_uplift_opportunity_payload(
        cluster,
        goal=goal,
        confidence=confidence,
        owner_identity=identity_cache.get(_DEFAULT_OWNER_ROLE),
    )
    opportunity_output = _write_cluster_opportunity(
        runtime,
        agent,
        context,
        opportunity_payload=opportunity_payload,
        evidence_ids=evidence_ids,
        approval_policy=approval_policy,
    )
    queue_output = _queue_cluster_review(
        runtime,
        agent,
        context,
        goal=goal,
        cluster=cluster,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
    )

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "category": "missed_uplift",
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "impact_amount": opportunity_payload["estimated_cash_impact_gbp"],
        "estimated_cash_impact_gbp": opportunity_payload["estimated_cash_impact_gbp"],
        "impact_currency": goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_DAYS,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "contract_count": len(cluster.contracts),
        "uplift_index": cluster.uplift_index,
        "last_uplift_due_date": cluster.last_uplift_due_date,
        "evidence_ids": evidence_ids,
        "recommended_action": opportunity_payload["recommended_action"],
    }
    if queue_output is not None:
        record["queue"] = queue_output
    return record


def _emit_unbilled_milestone_evidence(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: UnbilledMilestoneCluster,
    invoice_records: list[dict[str, Any]],
) -> list[str]:
    query_output = _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "unbilled_milestone",
            "payload": {
                "goal": goal.model_dump(),
                "summary": summary,
                "cluster": {
                    "customer_id": cluster.customer_id,
                    "contract_id": cluster.contract_id,
                    "milestone_count": len(cluster.milestones),
                    "total_unbilled_gbp": cluster.total_unbilled_gbp,
                },
            },
        },
    )
    evidence_ids = [query_output["evidence_id"]]
    parent_id = evidence_ids[0]

    for milestone in cluster.milestones[:5]:
        milestone_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "unbilled_milestone",
                "parent_evidence_id": parent_id,
                "payload": milestone,
            },
        )
        evidence_ids.append(milestone_evidence["evidence_id"])

    if cluster.contract_id:
        contract_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_contracts",
                "parent_evidence_id": parent_id,
                "payload": {
                    "contract_id": cluster.contract_id,
                    "party_id": cluster.customer_id,
                    "entity_type": "contract",
                },
            },
        )
        evidence_ids.append(contract_evidence["evidence_id"])

    for invoice in invoice_records:
        if str(invoice.get("customer_id") or "") == cluster.customer_id:
            invoice_evidence = _invoke_billing_tool(
                runtime,
                agent,
                context,
                tool_id="emit_evidence",
                input_payload={
                    "kind": "record",
                    "source_tool_id": "read_invoices",
                    "parent_evidence_id": parent_id,
                    "payload": invoice,
                },
            )
            evidence_ids.append(invoice_evidence["evidence_id"])
            break

    return evidence_ids


def _build_unbilled_confidence_features(
    *,
    summary: dict[str, Any],
    cluster: UnbilledMilestoneCluster,
    evidence_count: int,
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    milestone_count = len(cluster.milestones)
    with_amount = sum(
        1 for milestone in cluster.milestones if _milestone_amount_gbp(milestone) is not None
    )
    dq_count = len(summary.get("data_quality_issues") or [])
    features: dict[str, Any] = {
        "milestone_count": milestone_count,
        "milestone_amount_coverage": with_amount / milestone_count if milestone_count else 0.0,
        "contract_backed": bool(cluster.contract_id),
        "evidence_count": evidence_count,
        "snapshot_lag_hours": float(summary.get("snapshot_lag_hours", 0.0)),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": max(0.5, 0.85 - dq_count * _DQ_PENALTY),
        "as_of": as_of.isoformat(),
        "total_unbilled_gbp": cluster.total_unbilled_gbp,
    }
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
        if historical_pattern_meta.get("prior_run_count") is not None:
            features["prior_run_count"] = historical_pattern_meta["prior_run_count"]
    return features


def _score_unbilled_milestone_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: UnbilledMilestoneCluster,
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    return _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_unbilled_confidence_features(
                summary=summary,
                cluster=cluster,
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


def _build_unbilled_milestone_opportunity_payload(
    cluster: UnbilledMilestoneCluster,
    *,
    goal: BillingLeakageGoal,
    confidence: float,
    owner_identity: Any | None,
) -> dict[str, Any]:
    milestone_count = len(cluster.milestones)
    contract_ref = cluster.contract_id or "unlinked contract"
    title = "Completed milestones not invoiced"
    recommendation = (
        f"{milestone_count} completed milestone(s) for customer {cluster.customer_id} "
        f"on {contract_ref} totalling £{cluster.total_unbilled_gbp:,.0f} have not been "
        f"invoiced. Raise milestone true-up billing to recover unbilled revenue."
    )
    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": cluster.total_unbilled_gbp,
        "confidence": confidence,
        "segment": goal.segment,
        "category": "unbilled_revenue",
        "impact_currency": cluster.currency or goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_MILESTONE_DAYS,
        "customer_id": cluster.customer_id,
        "tags": ["unbilled_revenue", "milestone_true_up"],
        "recommended_action": {
            "action_type": "milestone_true_up",
            "summary": (
                f"Invoice {milestone_count} completed milestone(s) "
                f"totalling £{cluster.total_unbilled_gbp:,.0f}"
            ),
            "owner_role": _DEFAULT_OWNER_ROLE,
            "owner_name": owner_identity.owner_name if owner_identity else None,
            "owner_user_id": owner_identity.user_id if owner_identity else None,
        },
    }


def _process_unbilled_milestone_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: UnbilledMilestoneCluster,
    invoice_records: list[dict[str, Any]],
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any]:
    evidence_ids = _emit_unbilled_milestone_evidence(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        invoice_records=invoice_records,
    )
    confidence_output = _score_unbilled_milestone_cluster(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        evidence_ids=evidence_ids,
        confidence_policy=confidence_policy,
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = round(max(0.0, confidence - _DQ_PENALTY), 4)

    opportunity_payload = _build_unbilled_milestone_opportunity_payload(
        cluster,
        goal=goal,
        confidence=confidence,
        owner_identity=identity_cache.get(_DEFAULT_OWNER_ROLE),
    )
    opportunity_output = _write_cluster_opportunity(
        runtime,
        agent,
        context,
        opportunity_payload=opportunity_payload,
        evidence_ids=evidence_ids,
        approval_policy=approval_policy,
    )
    queue_output = _queue_opportunity_review(
        runtime,
        agent,
        context,
        goal=goal,
        customer_id=cluster.customer_id,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
        queue_context={
            "contract_id": cluster.contract_id or None,
            "milestone_count": len(cluster.milestones),
            "earliest_completion_date": cluster.earliest_completion_date,
            "latest_completion_date": cluster.latest_completion_date,
        },
    )

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "category": "unbilled_revenue",
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "impact_amount": opportunity_payload["estimated_cash_impact_gbp"],
        "estimated_cash_impact_gbp": opportunity_payload["estimated_cash_impact_gbp"],
        "impact_currency": cluster.currency or goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_MILESTONE_DAYS,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "customer_id": cluster.customer_id,
        "contract_id": cluster.contract_id or None,
        "milestone_count": len(cluster.milestones),
        "earliest_completion_date": cluster.earliest_completion_date,
        "latest_completion_date": cluster.latest_completion_date,
        "evidence_ids": evidence_ids,
        "recommended_action": opportunity_payload["recommended_action"],
    }
    if queue_output is not None:
        record["queue"] = queue_output
    return record


def _emit_rate_card_variance_evidence(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: RateCardVarianceCluster,
    invoice_records: list[dict[str, Any]],
) -> list[str]:
    query_output = _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "read_invoices",
            "payload": {
                "goal": goal.model_dump(),
                "summary": summary,
                "cluster": {
                    "rate_card_id": cluster.rate_card_id,
                    "role_or_sku": cluster.role_or_sku,
                    "line_count": len(cluster.lines),
                    "total_variance_gbp": cluster.total_variance_gbp,
                },
            },
        },
    )
    evidence_ids = [query_output["evidence_id"]]
    parent_id = evidence_ids[0]

    rate_card_evidence = _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "record",
            "source_tool_id": "read_contracts",
            "parent_evidence_id": parent_id,
            "payload": {
                "rate_card_id": cluster.rate_card_id,
                "role_or_sku": cluster.role_or_sku,
                "entity_type": "rate_card",
            },
        },
    )
    evidence_ids.append(rate_card_evidence["evidence_id"])

    for line in cluster.lines[:5]:
        line_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_invoices",
                "parent_evidence_id": parent_id,
                "payload": {
                    "line_id": line.line_id,
                    "invoice_id": line.invoice_id,
                    "billed_rate": line.billed_rate,
                    "card_rate": line.card_rate,
                    "quantity": line.quantity,
                    "variance_gbp": line.variance_gbp,
                    "entity_type": "invoice_line",
                },
            },
        )
        evidence_ids.append(line_evidence["evidence_id"])

    sample_invoice = next(
        (
            invoice
            for invoice in invoice_records
            if str(invoice.get("invoice_id") or "") == cluster.sample_invoice_id
        ),
        None,
    )
    if sample_invoice is not None:
        invoice_evidence = _invoke_billing_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_invoices",
                "parent_evidence_id": parent_id,
                "payload": sample_invoice,
            },
        )
        evidence_ids.append(invoice_evidence["evidence_id"])

    return evidence_ids


def _build_rate_card_variance_confidence_features(
    *,
    summary: dict[str, Any],
    cluster: RateCardVarianceCluster,
    evidence_count: int,
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    line_count = len(cluster.lines)
    avg_gap_pct = 0.0
    if line_count:
        gaps = [
            (line.card_rate - line.billed_rate) / line.card_rate
            for line in cluster.lines
            if line.card_rate > 0
        ]
        avg_gap_pct = sum(gaps) / len(gaps) if gaps else 0.0
    dq_count = len(summary.get("data_quality_issues") or [])
    features: dict[str, Any] = {
        "line_count": line_count,
        "rate_card_completeness": 1.0,
        "contract_pricing_coverage": 1.0,
        "average_rate_gap_pct": round(avg_gap_pct, 4),
        "evidence_count": evidence_count,
        "snapshot_lag_hours": float(summary.get("snapshot_lag_hours", 0.0)),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": max(0.5, 0.9 - dq_count * _DQ_PENALTY),
        "as_of": as_of.isoformat(),
        "rate_card_id": cluster.rate_card_id,
        "role_or_sku": cluster.role_or_sku,
    }
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
        if historical_pattern_meta.get("prior_run_count") is not None:
            features["prior_run_count"] = historical_pattern_meta["prior_run_count"]
    return features


def _score_rate_card_variance_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: RateCardVarianceCluster,
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    return _invoke_billing_tool(
        runtime,
        agent,
        context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_rate_card_variance_confidence_features(
                summary=summary,
                cluster=cluster,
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


def _build_rate_card_variance_opportunity_payload(
    cluster: RateCardVarianceCluster,
    *,
    goal: BillingLeakageGoal,
    confidence: float,
    owner_identity: Any | None,
) -> dict[str, Any]:
    line_count = len(cluster.lines)
    avg_billed = round(
        sum(line.billed_rate for line in cluster.lines) / line_count,
        2,
    ) if line_count else 0.0
    card_rate = cluster.lines[0].card_rate if cluster.lines else 0.0
    title = "Rate card underbilling — billed below contract rate"
    recommendation = (
        f"{line_count} invoice line(s) billed below the {cluster.rate_card_id} rate "
        f"for {cluster.role_or_sku}. Average billed rate £{avg_billed:,.2f} vs "
        f"contract rate £{card_rate:,.2f}. Estimated underbilling is "
        f"£{cluster.total_variance_gbp:,.0f}."
    )
    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": cluster.total_variance_gbp,
        "confidence": confidence,
        "segment": goal.segment,
        "category": "billing_leakage",
        "impact_currency": goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_RATE_CARD_DAYS,
        "customer_id": cluster.sample_customer_id or None,
        "tags": ["billing_leakage", "rate_card_variance", cluster.rate_card_id],
        "recommended_action": {
            "action_type": "rate_card_correction",
            "summary": (
                f"Correct billed rates to {cluster.rate_card_id} card rate "
                f"for {cluster.role_or_sku} across {line_count} line(s)"
            ),
            "owner_role": _DEFAULT_OWNER_ROLE,
            "owner_name": owner_identity.owner_name if owner_identity else None,
            "owner_user_id": owner_identity.user_id if owner_identity else None,
        },
    }


def _queue_rate_card_variance_review(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    cluster: RateCardVarianceCluster,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any] | None:
    return _queue_opportunity_review(
        runtime,
        agent,
        context,
        goal=goal,
        customer_id=cluster.sample_customer_id,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
        queue_context={
            "rate_card_id": cluster.rate_card_id,
            "role_or_sku": cluster.role_or_sku,
            "line_count": len(cluster.lines),
            "sample_invoice_id": cluster.sample_invoice_id,
        },
    )


def _process_rate_card_variance_cluster(
    runtime: Any,
    agent: BillingLeakageAgent,
    context: AgentContext,
    *,
    goal: BillingLeakageGoal,
    summary: dict[str, Any],
    cluster: RateCardVarianceCluster,
    invoice_records: list[dict[str, Any]],
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any]:
    evidence_ids = _emit_rate_card_variance_evidence(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        invoice_records=invoice_records,
    )
    confidence_output = _score_rate_card_variance_cluster(
        runtime,
        agent,
        context,
        goal=goal,
        summary=summary,
        cluster=cluster,
        evidence_ids=evidence_ids,
        confidence_policy=confidence_policy,
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = round(max(0.0, confidence - _DQ_PENALTY), 4)

    opportunity_payload = _build_rate_card_variance_opportunity_payload(
        cluster,
        goal=goal,
        confidence=confidence,
        owner_identity=identity_cache.get(_DEFAULT_OWNER_ROLE),
    )
    opportunity_output = _write_cluster_opportunity(
        runtime,
        agent,
        context,
        opportunity_payload=opportunity_payload,
        evidence_ids=evidence_ids,
        approval_policy=approval_policy,
    )
    queue_output = _queue_rate_card_variance_review(
        runtime,
        agent,
        context,
        goal=goal,
        cluster=cluster,
        opportunity_payload=opportunity_payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
    )

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "category": "billing_leakage",
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "impact_amount": opportunity_payload["estimated_cash_impact_gbp"],
        "estimated_cash_impact_gbp": opportunity_payload["estimated_cash_impact_gbp"],
        "impact_currency": goal.currency,
        "time_to_realise_days": _TIME_TO_REALISE_RATE_CARD_DAYS,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "rate_card_id": cluster.rate_card_id,
        "role_or_sku": cluster.role_or_sku,
        "line_count": len(cluster.lines),
        "evidence_ids": evidence_ids,
        "recommended_action": opportunity_payload["recommended_action"],
    }
    if queue_output is not None:
        record["queue"] = queue_output
    return record


def _run_status(opportunities: list[dict[str, Any]]) -> AgentRunStatus:
    if any(opportunity.get("status") == "pending_approval" for opportunity in opportunities):
        return AgentRunStatus.NEEDS_APPROVAL
    return AgentRunStatus.COMPLETED


class BillingLeakageAgent:
    """Deterministic billing leakage agent."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def id(self) -> str:
        return BILLING_LEAKAGE_AGENT_ID

    @property
    def version(self) -> str:
        return BILLING_LEAKAGE_AGENT_VERSION

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return BILLING_LEAKAGE_INPUTS

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return BILLING_LEAKAGE_TOOLS

    @property
    def goal_schema(self) -> dict[str, Any]:
        return BillingLeakageGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["summary", "opportunities"],
            "properties": {
                "summary": {"type": "object"},
                "opportunities": {"type": "array"},
                "opportunity_count": {"type": "integer"},
                "data_quality_issues": {"type": "array"},
            },
        }

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [
            ManualTrigger(),
            CronTrigger(
                expression=BILLING_LEAKAGE_DAILY_CRON,
                timezone=BILLING_LEAKAGE_CRON_TIMEZONE,
            ),
            *[
                EventTrigger(event_type=event_type)
                for event_type in sorted(SUPPORTED_BILLING_LEAKAGE_EVENT_TYPES)
            ],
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
        spec = BillingLeakageGoal.model_validate(goal)

        if self._runtime is None:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error="BillingLeakageAgent requires a bound AgentRuntime for hydration and tools",
            )

        snapshot_lag_hours = compute_snapshot_lag_hours(
            context.as_of,
            context.snapshot_captured_at,
        )

        try:
            return self._run_pipeline(
                spec=spec,
                context=context,
                goal=goal,
                started_at=started_at,
                snapshot_lag_hours=snapshot_lag_hours,
            )
        except BillingLeakageToolFailure as exc:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error=str(exc),
            )

    def _run_pipeline(
        self,
        *,
        spec: BillingLeakageGoal,
        context: AgentContext,
        goal: dict[str, Any],
        started_at: datetime,
        snapshot_lag_hours: float,
    ) -> AgentRun:
        summary = _observe_snapshot(context, goal=spec)
        summary["snapshot_lag_hours"] = snapshot_lag_hours

        contract_records, contract_error = _drill_contracts(
            self._runtime,
            self,
            context,
            goal=spec,
        )
        invoice_records, invoice_error = _drill_invoices(self._runtime, self, context)

        summary["drilled_contract_count"] = len(contract_records)
        summary["drilled_invoice_count"] = len(invoice_records)
        summary["detection_phase"] = "33g_billing_leakage"
        if contract_error:
            summary["contract_drill_error"] = contract_error
        if invoice_error:
            summary["invoice_drill_error"] = invoice_error

        detection_contracts = contract_records or _customer_contracts(
            context.data.get("contract"),
            entities=spec.entities,
        )
        milestone_rows = _coerce_row_list(context.data.get("unbilled_milestone"))
        pricing_rows = _coerce_row_list(context.data.get("contract_pricing_rule"))
        hydrator_lines = _coerce_row_list(context.data.get("invoice_ar_line"))
        invoice_lines = _merge_invoice_lines(
            hydrator_lines,
            _invoice_lines_from_drill(invoice_records),
        )
        summary["invoice_line_count"] = len(invoice_lines)

        uplift_clusters, uplift_dq_issues = _detect_missed_uplift_clusters(
            detection_contracts,
            as_of=context.as_of,
            entities=spec.entities,
        )
        milestone_clusters, milestone_dq_issues = _detect_unbilled_milestone_clusters(
            milestone_rows,
            as_of=context.as_of,
            entities=spec.entities,
        )
        variance_clusters, variance_dq_issues = _detect_rate_card_variance_clusters(
            invoice_lines,
            contracts=detection_contracts,
            pricing_rules=pricing_rows,
            as_of=context.as_of,
            entities=spec.entities,
        )
        dq_issues = [*uplift_dq_issues, *milestone_dq_issues, *variance_dq_issues]

        summary["missed_uplift_cluster_count"] = len(uplift_clusters)
        summary["missed_uplift_contract_count"] = sum(
            len(cluster.contracts) for cluster in uplift_clusters
        )
        summary["unbilled_milestone_cluster_count"] = len(milestone_clusters)
        summary["unbilled_milestone_opportunity_count"] = sum(
            1
            for cluster in milestone_clusters
            if cluster.total_unbilled_gbp >= spec.min_impact_gbp
        )
        summary["rate_card_variance_cluster_count"] = len(variance_clusters)
        summary["rate_card_variance_line_count"] = sum(
            len(cluster.lines) for cluster in variance_clusters
        )
        summary["rate_card_variance_opportunity_count"] = sum(
            1
            for cluster in variance_clusters
            if cluster.total_variance_gbp >= spec.min_impact_gbp
        )

        identity_cache = _resolve_directory_owners(self._runtime, segment=spec.segment)

        run_summary = {**summary, "data_quality_issues": dq_issues}
        opportunities: list[dict[str, Any]] = []
        for cluster in uplift_clusters:
            if cluster.total_leakage_gbp < spec.min_impact_gbp:
                continue
            opportunities.append(
                _process_missed_uplift_cluster(
                    self._runtime,
                    self,
                    context,
                    goal=spec,
                    summary=run_summary,
                    cluster=cluster,
                    invoice_records=invoice_records,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                    identity_cache=identity_cache,
                )
            )
        for cluster in milestone_clusters:
            if cluster.total_unbilled_gbp < spec.min_impact_gbp:
                continue
            opportunities.append(
                _process_unbilled_milestone_cluster(
                    self._runtime,
                    self,
                    context,
                    goal=spec,
                    summary=run_summary,
                    cluster=cluster,
                    invoice_records=invoice_records,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                    identity_cache=identity_cache,
                )
            )
        for cluster in variance_clusters:
            if cluster.total_variance_gbp < spec.min_impact_gbp:
                continue
            opportunities.append(
                _process_rate_card_variance_cluster(
                    self._runtime,
                    self,
                    context,
                    goal=spec,
                    summary=run_summary,
                    cluster=cluster,
                    invoice_records=invoice_records,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                    identity_cache=identity_cache,
                )
            )

        output: dict[str, Any] = {
            "summary": summary,
            "opportunities": opportunities,
            "opportunity_count": len(opportunities),
            "data_quality_issues": dq_issues,
        }

        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=_run_status(opportunities),
            started_at=started_at,
            finished_at=datetime.now(UTC),
            goal=goal,
            output=output,
        )
