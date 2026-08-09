"""Contract terms agent — extract, normalise and validate commercial terms.

Phase 34a delivers the deterministic skeleton: declared inputs, tool bindings,
goal model, triggers and the Observe pass over a hydrated snapshot. Term
extraction (Phase 34c/34d) and ERP mismatch detection (Phase 34e) build on this
foundation. The agent is read-only and never mutates ERP master data.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

import config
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
    CONTRACT_TERMS_CRON_TIMEZONE,
    CONTRACT_TERMS_DAILY_CRON,
)
from cfo_agent.scheduler.events import SUPPORTED_CONTRACT_TERMS_EVENT_TYPES
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

logger = logging.getLogger(__name__)

CONTRACT_TERMS_AGENT_ID = "contract-terms-agent"
CONTRACT_TERMS_AGENT_VERSION = "1.1.0"
# Spec / product alias used in the §5.2 product sample projection (Phase 34k).
CONTRACT_TERMS_PRODUCT_AGENT_NAME = "contract_terms_agent"

CONTRACT_TERMS_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="contract",
        source="contract",
        description="Contract metadata: payment terms, uplift and renewal fields.",
    ),
    AgentInputSpec(
        key="contract_document",
        source="contract_document",
        required=False,
        description="Extracted contract text used for clause-level term parsing.",
    ),
    AgentInputSpec(
        key="clause_library",
        source="clause_library",
        required=False,
        description="Reference clause patterns and synonyms for free-text extraction.",
    ),
    AgentInputSpec(
        key="customer_master",
        source="customer_master",
        required=False,
        description="Customer master for attribution and owner resolution.",
    ),
    AgentInputSpec(
        key="supplier_master",
        source="supplier_master",
        required=False,
        description="Supplier master for supplier-side contract terms.",
    ),
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        required=False,
        description="Coarse invoice ledger window for mismatch corroboration.",
    ),
    AgentInputSpec(
        key="contract_pricing_rule",
        source="contract_pricing_rule",
        required=False,
        description="Billing rate cards for CPI/uplift cross-checks.",
    ),
)

CONTRACT_TERMS_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="read_contracts"),
    ToolBinding(tool_id="read_contract_documents"),
    ToolBinding(tool_id="extract_contract_terms"),
    ToolBinding(tool_id="read_invoices"),
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="write_opportunity"),
    ToolBinding(tool_id="queue_action_for_human"),
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    CONTRACT_TERMS_AGENT_ID: CONTRACT_TERMS_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    CONTRACT_TERMS_AGENT_ID: CONTRACT_TERMS_TOOLS,
}

OpportunityCategory = Literal["contract_term_mismatch"]
ActionType = Literal["route_term_mismatch"]

_DEFAULT_OWNER_ROLE = "contract_owner"
_DEFAULT_SEGMENT = "Commercial"
_DEFAULT_IMPACT_CURRENCY = "GBP"
_DQ_PENALTY = 0.05
_DETECTION_PHASE = "34l_contract_terms"

_STRUCTURED_METHOD = "structured"
_LLM_METHOD = "llm"
# Term families an injected LLM extractor may fill when deterministic parsing
# leaves them unresolved (Phase 34h). Deterministic values always take precedence.
_LLM_TERM_FAMILIES: tuple[str, ...] = (
    "payment_terms_days",
    "billing_frequency",
    "cpi_uplift_clause",
    "cpi_cap_percentage",
    "pass_through_charges_allowed",
    "minimum_commitment_value",
    "auto_renew",
    "renewal_date",
    "termination_date",
    "early_payment_discount_pct",
)
# LLM-sourced terms are less certain than deterministic clause matches: discount
# run-level confidence in proportion to the share of terms sourced from the LLM.
_LLM_CONFIDENCE_DISCOUNT = 0.15
_UNRESOLVED_INDEX_VALUES = frozenset({"", "none", "na", "n/a"})
_DOCUMENT_DRILL_LIMIT = 500
_EVIDENCE_CONTRACT_LIMIT = 25
_BASE_RULE_CERTAINTY = 0.95

_OPPORTUNITY_CATEGORY = "contract_term_mismatch"
_ACTION_TYPE = "route_term_mismatch"
_MISMATCH_TIME_TO_REALISE_DAYS = 14
_REVIEW_DUE_DAYS = 7
_DAYS_PER_YEAR = 365
_SEVERITY_HIGH_DAYS = 30
_SEVERITY_MEDIUM_DAYS = 7
_CREDIT_CONTROL_FIELDS = frozenset(
    {"payment_terms_days", "early_payment_discount_pct", "discount_window_days"}
)
_SCOPE_CREDIT_CONTROL = "function:credit_control"
_SCOPE_COMMERCIAL_FINANCE = "function:commercial_finance"
_SCOPE_LEGAL = "function:legal"
_SCOPE_FINANCE = "function:finance"
_DEFAULT_MIN_CONFIDENCE_AUTO = 0.85
_CPI_CAP_TOLERANCE_PCT = 0.05
_EARLY_PAY_PCT_TOLERANCE = 0.05
_MIN_COMMITMENT_TOLERANCE_GBP = 1.0
_INVOICE_TERMS_TOLERANCE_DAYS = 2
_INVOICE_CORROBORATION_LIMIT = 50
_MAX_OBSERVED_TERMS_DAYS = 366
_ERP_SOURCE_CONTRACT = "contract"
_ERP_SOURCE_CUSTOMER_MASTER = "customer_master"
_ERP_SOURCE_SUPPLIER_MASTER = "supplier_master"

_APPROVAL_TIER_OWNER = "contract_owner"
_APPROVAL_TIER_CONTROLLER = "controller"
_APPROVAL_TIER_DUAL = "dual"
_IDENTITY_ROLES = (_DEFAULT_OWNER_ROLE, "controller", "cfo")


class ContractTermsGoal(BaseModel):
    model_config = ConfigDict(frozen=True)

    segment: str = Field(default=_DEFAULT_SEGMENT)
    currency: str = Field(default=_DEFAULT_IMPACT_CURRENCY)
    entities: list[str] = Field(default_factory=list)
    min_impact_gbp: float = Field(default=0.0, ge=0.0)
    period_start: str | None = None
    period_end: str | None = None
    parent_run_id: str | None = None


class ContractTermsOutput(BaseModel):
    """Typed envelope emitted by the contract terms agent.

    Declared as a model (rather than a hand-written JSON Schema) so the output
    contract stays in lockstep with the fields the agent actually populates as
    extraction (34c/34d) and mismatch detection (34e) land.

    Phase 34k adds the additive product projection (``agent_name`` + ``contracts``)
    without replacing the baseline §5.1 fields consumed by the orchestrator.
    """

    model_config = ConfigDict(frozen=True)

    summary: dict[str, Any]
    extracted_terms_by_contract: dict[str, Any] = Field(default_factory=dict)
    opportunities: list[dict[str, Any]] = Field(default_factory=list)
    opportunity_count: int = Field(default=0, ge=0)
    data_quality_issues: list[str] = Field(default_factory=list)
    agent_name: str = Field(default=CONTRACT_TERMS_PRODUCT_AGENT_NAME)
    contracts: list[dict[str, Any]] = Field(default_factory=list)


def _coerce_row_list(value: Any) -> list[dict[str, Any]]:
    """Return only dict rows from a hydrator snapshot list."""
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _scoped_contracts(
    rows: Any,
    *,
    entities: list[str],
) -> list[dict[str, Any]]:
    """Return contract rows in scope, optionally filtered by party entity.

    Contract terms support both customer and supplier contracts, so no party
    type is excluded here; scoping is limited to the requested entities.
    """
    contracts = _coerce_row_list(rows)
    scoped_entities = {entity.strip() for entity in entities if entity and entity.strip()}
    if not scoped_entities:
        return contracts
    return [
        row
        for row in contracts
        if str(row.get("party_id") or "") in scoped_entities
    ]


def _observe_snapshot(
    context: AgentContext,
    *,
    goal: ContractTermsGoal,
) -> dict[str, Any]:
    contracts = _scoped_contracts(context.data.get("contract"), entities=goal.entities)
    document_rows = _coerce_row_list(context.data.get("contract_document"))
    clause_rows = _coerce_row_list(context.data.get("clause_library"))
    customer_rows = _coerce_row_list(context.data.get("customer_master"))
    supplier_rows = _coerce_row_list(context.data.get("supplier_master"))
    invoice_rows = _coerce_row_list(context.data.get("invoice_ar"))
    pricing_rows = _coerce_row_list(context.data.get("contract_pricing_rule"))

    documents_by_contract = {
        contract_id
        for row in document_rows
        if (contract_id := str(row.get("contract_id") or "").strip())
    }

    return {
        "segment": goal.segment,
        "currency": goal.currency,
        "contract_count": len(contracts),
        "document_count": len(document_rows),
        "documented_contract_count": len(documents_by_contract),
        "clause_library_count": len(clause_rows),
        "customer_count": len(customer_rows),
        "supplier_count": len(supplier_rows),
        "invoice_count": len(invoice_rows),
        "pricing_rule_count": len(pricing_rows),
        "detection_phase": _DETECTION_PHASE,
        "pipeline_ready": True,
    }


def _parse_int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_iso_date(value: Any) -> date | None:
    """Best-effort parse of a leading ``YYYY-MM-DD`` date; ``None`` if not ISO."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class TermMismatch:
    """A single extracted-vs-ERP disagreement with its cited source clause."""

    field: str
    contract_value: Any
    erp_value: Any
    source_ref: str | None
    risk: str
    risk_severity: str
    estimated_impact_gbp: float


@dataclass(frozen=True)
class ErpPaymentTermsResolution:
    """Resolved ERP payment terms with provenance for mismatch comparison."""

    days: int | None
    source: str  # contract | customer_master | supplier_master | none


@dataclass(frozen=True)
class InvoiceCorroboration:
    """Observed AR payment-window behaviour for a party."""

    observed_terms_days: int | None
    invoice_count: int
    invoices_read_via_tool: int


def _index_by_id(
    rows: list[dict[str, Any]], *id_keys: str
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        for key in id_keys:
            value = row.get(key)
            if value is not None and str(value).strip():
                indexed[str(value)] = row
                break
    return indexed


def _master_terms_days(row: dict[str, Any] | None) -> int | None:
    if row is None:
        return None
    for key in ("payment_terms_days", "credit_terms_days"):
        if key not in row:
            continue
        parsed = _parse_int(row.get(key))
        if parsed is not None:
            return parsed
    return None


def _resolve_erp_payment_terms(
    contract: dict[str, Any],
    *,
    customers_by_id: dict[str, dict[str, Any]],
    suppliers_by_id: dict[str, dict[str, Any]],
) -> ErpPaymentTermsResolution:
    """Prefer contract ERP terms; fall back to customer/supplier master."""
    if "payment_terms_days" in contract:
        days = _parse_int(contract.get("payment_terms_days"))
        if days is not None:
            return ErpPaymentTermsResolution(days=days, source=_ERP_SOURCE_CONTRACT)

    party_id = str(contract.get("party_id") or "").strip()
    party_type = str(contract.get("party_type") or "customer").strip().lower()
    if not party_id:
        return ErpPaymentTermsResolution(days=None, source="none")

    if party_type == "supplier":
        master_days = _master_terms_days(suppliers_by_id.get(party_id))
        if master_days is not None:
            return ErpPaymentTermsResolution(
                days=master_days, source=_ERP_SOURCE_SUPPLIER_MASTER
            )
    else:
        master_days = _master_terms_days(customers_by_id.get(party_id))
        if master_days is not None:
            return ErpPaymentTermsResolution(
                days=master_days, source=_ERP_SOURCE_CUSTOMER_MASTER
            )

    return ErpPaymentTermsResolution(days=None, source="none")


def _enrich_contract_erp_terms(
    contract: dict[str, Any],
    resolution: ErpPaymentTermsResolution,
) -> dict[str, Any]:
    """Return a contract copy with resolved ``payment_terms_days`` when available."""
    enriched = dict(contract)
    if resolution.days is None:
        return enriched
    # Only inject when contract column was missing/null so detectors can compare.
    if "payment_terms_days" not in contract or _parse_int(
        contract.get("payment_terms_days")
    ) is None:
        enriched["payment_terms_days"] = resolution.days
        enriched["_erp_payment_terms_source"] = resolution.source
    return enriched


def _median_int(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return int(round((ordered[mid - 1] + ordered[mid]) / 2.0))


def _observed_terms_from_invoices(
    invoices: list[dict[str, Any]],
    *,
    party_id: str,
) -> tuple[int | None, int]:
    """Derive median (due − issue) days for a customer from snapshot invoices."""
    if not party_id:
        return None, 0
    windows: list[int] = []
    matched = 0
    for row in invoices:
        if str(row.get("customer_id") or "") != party_id:
            continue
        matched += 1
        issue = _parse_iso_date(row.get("issue_date"))
        due = _parse_iso_date(row.get("due_date"))
        if issue is None or due is None:
            continue
        delta = (due - issue).days
        if 0 <= delta <= _MAX_OBSERVED_TERMS_DAYS:
            windows.append(delta)
    return _median_int(windows), matched


def _corroborate_payment_mismatch(
    mismatch: TermMismatch,
    *,
    erp_source: str,
    invoice: InvoiceCorroboration,
) -> TermMismatch:
    """Enrich payment-term risk text with master/invoice corroboration notes."""
    if mismatch.field != "payment_terms_days":
        return mismatch
    notes: list[str] = []
    if erp_source in {_ERP_SOURCE_CUSTOMER_MASTER, _ERP_SOURCE_SUPPLIER_MASTER}:
        notes.append(f"ERP terms resolved from {erp_source}")
    observed = invoice.observed_terms_days
    if observed is not None and mismatch.erp_value is not None:
        erp_days = _parse_int(mismatch.erp_value)
        if (
            erp_days is not None
            and abs(observed - erp_days) <= _INVOICE_TERMS_TOLERANCE_DAYS
        ):
            notes.append(
                f"open invoices imply ~{observed}d terms "
                f"(n={invoice.invoice_count}), corroborating ERP"
            )
        elif erp_days is not None:
            notes.append(
                f"open invoices imply ~{observed}d terms "
                f"(n={invoice.invoice_count}) vs ERP {erp_days}d"
            )
    if not notes:
        return mismatch
    return TermMismatch(
        field=mismatch.field,
        contract_value=mismatch.contract_value,
        erp_value=mismatch.erp_value,
        source_ref=mismatch.source_ref,
        risk=f"{mismatch.risk}; " + "; ".join(notes),
        risk_severity=mismatch.risk_severity,
        estimated_impact_gbp=mismatch.estimated_impact_gbp,
    )


def _master_coverage_dq(
    contracts: list[dict[str, Any]],
    *,
    customers_by_id: dict[str, dict[str, Any]],
    suppliers_by_id: dict[str, dict[str, Any]],
    customer_rows: list[dict[str, Any]],
    supplier_rows: list[dict[str, Any]],
) -> list[str]:
    """DQ notes when masters are empty or parties are unmatched."""
    issues: list[str] = []
    has_customer_party = any(
        str(c.get("party_type") or "customer").lower() != "supplier" for c in contracts
    )
    has_supplier_party = any(
        str(c.get("party_type") or "").lower() == "supplier" for c in contracts
    )
    if has_customer_party and not customer_rows:
        issues.append("contract_terms_master_missing:customer_master")
    if has_supplier_party and not supplier_rows:
        issues.append("contract_terms_master_missing:supplier_master")

    for contract in contracts:
        party_id = str(contract.get("party_id") or "").strip()
        if not party_id:
            continue
        party_type = str(contract.get("party_type") or "customer").strip().lower()
        if party_type == "supplier":
            if supplier_rows and party_id not in suppliers_by_id:
                issues.append(f"contract_terms_party_unmatched:supplier={party_id}")
        elif customer_rows and party_id not in customers_by_id:
            issues.append(f"contract_terms_party_unmatched:customer={party_id}")
    # Stable unique order
    return list(dict.fromkeys(issues))


def _severity_for_day_delta(day_delta: int) -> str:
    magnitude = abs(day_delta)
    if magnitude >= _SEVERITY_HIGH_DAYS:
        return "high"
    if magnitude >= _SEVERITY_MEDIUM_DAYS:
        return "medium"
    return "low"


def _record_value(record: dict[str, Any], field: str) -> Any:
    return record["extracted_terms"].get(field)


def _record_source_ref(record: dict[str, Any], field: str) -> str | None:
    provenance = record["term_provenance"].get(field) or {}
    return provenance.get("source_ref")


def _payment_terms_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted = _parse_int(_record_value(record, "payment_terms_days"))
    source_ref = _record_source_ref(record, "payment_terms_days")
    if extracted is None or not source_ref:
        return None
    if "payment_terms_days" not in contract:
        return None  # ERP value unknown -> guardrail: do not infer a mismatch
    erp = _parse_int(contract.get("payment_terms_days"))
    if erp is None or erp == extracted:
        return None

    day_delta = erp - extracted
    annual_value = _safe_annual_value(contract)
    impact = round(annual_value * max(0, day_delta) / _DAYS_PER_YEAR, 2)
    if day_delta > 0:
        risk = f"ERP terms may delay collections by {day_delta} days vs contract"
    else:
        risk = f"ERP terms collect {abs(day_delta)} days faster than contract"
    return TermMismatch(
        field="payment_terms_days",
        contract_value=extracted,
        erp_value=erp,
        source_ref=source_ref,
        risk=risk,
        risk_severity=_severity_for_day_delta(day_delta),
        estimated_impact_gbp=impact,
    )


def _cpi_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    if _record_value(record, "cpi_uplift_clause") is not True:
        return None
    source_ref = _record_source_ref(record, "cpi_uplift_clause")
    if not source_ref or "uplift_index" not in contract:
        return None
    erp_index = str(contract.get("uplift_index") or "").strip().lower()
    if erp_index and erp_index not in _UNRESOLVED_INDEX_VALUES:
        return None  # ERP has an uplift index configured -> consistent
    return TermMismatch(
        field="cpi_uplift_clause",
        contract_value=True,
        erp_value=False,
        source_ref=source_ref,
        risk="Contract includes a CPI/RPI uplift clause not configured in ERP",
        risk_severity="medium",
        estimated_impact_gbp=0.0,
    )


def _erp_rate_as_percent(value: Any) -> float | None:
    """Normalise ERP uplift rates stored as fractions (0.034) or percents (3.4)."""
    rate = _parse_float(value)
    if rate is None:
        return None
    if abs(rate) <= 1.0:
        return round(rate * 100.0, 6)
    return rate


def _cpi_cap_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    """Flag when contractual CPI cap % disagrees with ERP ``uplift_rate`` (design T3)."""
    extracted = _parse_float(_record_value(record, "cpi_cap_percentage"))
    source_ref = _record_source_ref(record, "cpi_cap_percentage")
    if extracted is None or not source_ref:
        return None
    if "uplift_rate" not in contract:
        return None
    erp_pct = _erp_rate_as_percent(contract.get("uplift_rate"))
    if erp_pct is None:
        return None
    if abs(extracted - erp_pct) <= _CPI_CAP_TOLERANCE_PCT:
        return None

    annual_value = _safe_annual_value(contract)
    if erp_pct > extracted + _CPI_CAP_TOLERANCE_PCT:
        risk = (
            f"ERP uplift rate {erp_pct:g}% exceeds contractual CPI cap of "
            f"{extracted:g}%"
        )
        impact = round(annual_value * (erp_pct - extracted) / 100.0, 2)
        severity = "high" if (erp_pct - extracted) >= 2.0 else "medium"
    else:
        risk = (
            f"Contractual CPI cap is {extracted:g}% but ERP uplift rate is "
            f"{erp_pct:g}%"
        )
        impact = 0.0
        severity = "medium"
    return TermMismatch(
        field="cpi_cap_percentage",
        contract_value=extracted,
        erp_value=erp_pct,
        source_ref=source_ref,
        risk=risk,
        risk_severity=severity,
        estimated_impact_gbp=impact,
    )


def _early_payment_discount_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted = _parse_float(_record_value(record, "early_payment_discount_pct"))
    source_ref = _record_source_ref(record, "early_payment_discount_pct")
    if extracted is None or not source_ref:
        return None
    if "early_payment_discount_pct" not in contract:
        return None
    erp = _parse_float(contract.get("early_payment_discount_pct"))
    if erp is None:
        return None
    if abs(extracted - erp) <= _EARLY_PAY_PCT_TOLERANCE:
        return None
    window = _parse_int(_record_value(record, "discount_window_days"))
    window_clause = f" within {window} days" if window is not None else ""
    return TermMismatch(
        field="early_payment_discount_pct",
        contract_value=extracted,
        erp_value=erp,
        source_ref=source_ref,
        risk=(
            f"Contract early-payment discount {extracted:g}%{window_clause} "
            f"differs from ERP {erp:g}%"
        ),
        risk_severity="medium",
        estimated_impact_gbp=0.0,
    )


def _discount_window_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted = _parse_int(_record_value(record, "discount_window_days"))
    source_ref = _record_source_ref(record, "discount_window_days")
    if extracted is None or not source_ref:
        return None
    if "discount_window_days" not in contract:
        return None
    erp = _parse_int(contract.get("discount_window_days"))
    if erp is None or erp == extracted:
        return None
    return TermMismatch(
        field="discount_window_days",
        contract_value=extracted,
        erp_value=erp,
        source_ref=source_ref,
        risk=(
            f"Contract early-payment window {extracted} days differs from "
            f"ERP {erp} days"
        ),
        risk_severity="low",
        estimated_impact_gbp=0.0,
    )


def _pass_through_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted = _record_value(record, "pass_through_charges_allowed")
    source_ref = _record_source_ref(record, "pass_through_charges_allowed")
    if extracted is not True or not source_ref:
        return None
    if "pass_through_charges_allowed" not in contract:
        return None
    erp = contract.get("pass_through_charges_allowed")
    if erp is None:
        return None
    erp_bool = bool(erp) and str(erp).strip().lower() not in {
        "0",
        "false",
        "no",
        "n",
        "none",
    }
    if erp_bool:
        return None
    return TermMismatch(
        field="pass_through_charges_allowed",
        contract_value=True,
        erp_value=False,
        source_ref=source_ref,
        risk="Contract allows pass-through charges but ERP does not",
        risk_severity="low",
        estimated_impact_gbp=0.0,
    )


def _minimum_commitment_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted_value = _parse_float(_record_value(record, "minimum_commitment_value_gbp"))
    source_ref = (
        _record_source_ref(record, "minimum_commitment_value_gbp")
        or _record_source_ref(record, "minimum_commitment")
    )
    if extracted_value is not None and source_ref:
        if "minimum_commitment_value_gbp" not in contract:
            return None
        erp_value = _parse_float(contract.get("minimum_commitment_value_gbp"))
        if erp_value is None:
            return None
        if abs(extracted_value - erp_value) <= _MIN_COMMITMENT_TOLERANCE_GBP:
            return None
        return TermMismatch(
            field="minimum_commitment_value_gbp",
            contract_value=extracted_value,
            erp_value=erp_value,
            source_ref=source_ref,
            risk=(
                f"Contract minimum commitment £{extracted_value:,.0f} differs from "
                f"ERP £{erp_value:,.0f}"
            ),
            risk_severity="medium",
            estimated_impact_gbp=round(abs(extracted_value - erp_value), 2),
        )

    if _record_value(record, "minimum_commitment") is not True:
        return None
    source_ref = _record_source_ref(record, "minimum_commitment")
    if not source_ref or "minimum_commitment" not in contract:
        return None
    erp = contract.get("minimum_commitment")
    if erp is None:
        return None
    erp_bool = bool(erp) and str(erp).strip().lower() not in {
        "0",
        "false",
        "no",
        "n",
        "none",
    }
    if erp_bool:
        return None
    return TermMismatch(
        field="minimum_commitment",
        contract_value=True,
        erp_value=False,
        source_ref=source_ref,
        risk="Contract includes a minimum-commitment clause not flagged in ERP",
        risk_severity="medium",
        estimated_impact_gbp=0.0,
    )


def _billing_frequency_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    extracted = _record_value(record, "billing_frequency")
    source_ref = _record_source_ref(record, "billing_frequency")
    if not extracted or not source_ref or "billing_frequency" not in contract:
        return None
    erp = contract.get("billing_frequency")
    if erp is None or str(erp).strip().lower() == str(extracted).strip().lower():
        return None
    return TermMismatch(
        field="billing_frequency",
        contract_value=extracted,
        erp_value=erp,
        source_ref=source_ref,
        risk=f"Contract billing frequency '{extracted}' differs from ERP '{erp}'",
        risk_severity="low",
        estimated_impact_gbp=0.0,
    )


def _renewal_mismatch(
    contract: dict[str, Any], record: dict[str, Any]
) -> TermMismatch | None:
    field = "renewal_date" if _record_value(record, "renewal_date") else "termination_date"
    extracted = _record_value(record, field)
    source_ref = _record_source_ref(record, field)
    if not extracted or not source_ref or "term_end" not in contract:
        return None
    erp = contract.get("term_end")
    if erp is None:
        return None
    erp_str = str(erp)[:10]
    extracted_str = str(extracted)[:10]
    # Prefer calendar-date equality so differing string formats (e.g. an ERP
    # date object vs the parser's ISO string) don't produce a false mismatch.
    erp_date = _parse_iso_date(erp)
    extracted_date = _parse_iso_date(extracted)
    if erp_date is not None and extracted_date is not None:
        if erp_date == extracted_date:
            return None
    elif erp_str == extracted_str:
        return None
    label = field.replace("_", " ")
    return TermMismatch(
        field=field,
        contract_value=extracted_str,
        erp_value=erp_str,
        source_ref=source_ref,
        risk=f"Contract {label} {extracted_str} differs from ERP term end {erp_str}",
        risk_severity="low",
        estimated_impact_gbp=0.0,
    )


_MISMATCH_DETECTORS = (
    _payment_terms_mismatch,
    _cpi_mismatch,
    _cpi_cap_mismatch,
    _billing_frequency_mismatch,
    _renewal_mismatch,
    _early_payment_discount_mismatch,
    _discount_window_mismatch,
    _pass_through_mismatch,
    _minimum_commitment_mismatch,
)


def _detect_mismatches(
    contract: dict[str, Any], record: dict[str, Any]
) -> list[TermMismatch]:
    """Compare a contract's extracted terms against its ERP/master values.

    Guardrail: only resolved terms (with a ``source_ref``) are compared and a
    missing ERP value never produces a mismatch.
    """
    mismatches: list[TermMismatch] = []
    for detector in _MISMATCH_DETECTORS:
        mismatch = detector(contract, record)
        if mismatch is not None:
            mismatches.append(mismatch)
    return mismatches


def _scope_for_field(field: str) -> list[str]:
    if field in _CREDIT_CONTROL_FIELDS:
        return [_SCOPE_CREDIT_CONTROL]
    return [_SCOPE_COMMERCIAL_FINANCE]


def _resolve_mismatch_scope(field: str, *, requires_review: bool) -> list[str]:
    """Field function scope, plus legal/finance when low-confidence review is required.

    Phase 34l: confidence below ``min_confidence_auto`` (or ``requires_review``)
    appends ``function:legal`` and ``function:finance`` without removing the
    field-specific credit_control / commercial_finance tag.
    """
    scope = _scope_for_field(field)
    if not requires_review:
        return scope
    for tag in (_SCOPE_LEGAL, _SCOPE_FINANCE):
        if tag not in scope:
            scope.append(tag)
    return scope


def _review_routing_assumptions(
    *,
    confidence: float,
    requires_review: bool,
    min_confidence_auto: float,
    scope: list[str],
) -> dict[str, Any]:
    """Document why legal/finance scopes were (or were not) added."""
    added = [tag for tag in (_SCOPE_LEGAL, _SCOPE_FINANCE) if tag in scope]
    return {
        "review_routing": {
            "requires_review": requires_review,
            "confidence": confidence,
            "min_confidence_auto": min_confidence_auto,
            "added_scopes": added,
            "reason": (
                "confidence below auto-approval threshold; "
                "route to legal and finance for review"
                if requires_review
                else "confidence meets auto-approval threshold; "
                "field function scope only"
            ),
        }
    }


def _resolve_directory_owners(runtime: Any, *, segment: str | None) -> dict[str, Any]:
    """Pre-resolve approval-role principals once per run."""
    engine = getattr(runtime, "engine", None)
    if engine is None:
        return dict.fromkeys(_IDENTITY_ROLES)
    try:
        from cfo_agent.identity.resolver import resolve_owner

        return {
            role: resolve_owner(engine, role=role, segment=segment)
            for role in _IDENTITY_ROLES
        }
    except Exception as exc:  # noqa: BLE001 - identity directory is optional
        logger.debug("owner resolution skipped: %s", exc)
        return dict.fromkeys(_IDENTITY_ROLES)


def _resolve_approval_routing(
    impact_gbp: float, *, approval_policy: ApprovalPolicy
) -> tuple[str, tuple[str, ...]]:
    thresholds = approval_policy.tier_routing_thresholds
    dual_threshold = float(thresholds.get("cfo", 500_000))
    controller_threshold = float(thresholds.get("controller", 100_000))
    if impact_gbp >= dual_threshold:
        return _APPROVAL_TIER_DUAL, ("cfo", "controller")
    if impact_gbp >= controller_threshold:
        return _APPROVAL_TIER_CONTROLLER, ("controller",)
    return _APPROVAL_TIER_OWNER, (_DEFAULT_OWNER_ROLE,)


def _mismatch_narrative(mismatch: TermMismatch) -> tuple[str, str, str]:
    """Return (title, recommendation, action summary) for a mismatch."""
    if mismatch.field == "payment_terms_days":
        title = (
            f"Payment-term mismatch — contract {mismatch.contract_value}d "
            f"vs ERP {mismatch.erp_value}d"
        )
        recommendation = (
            f"Contract clause states net {mismatch.contract_value}; ERP configured "
            f"at net {mismatch.erp_value}. Align ERP or confirm exception."
        )
        summary = "Route payment-term mismatch to contract owner and credit control."
        return title, recommendation, summary
    if mismatch.field == "early_payment_discount_pct":
        title = (
            f"Early-payment discount mismatch — contract {mismatch.contract_value}% "
            f"vs ERP {mismatch.erp_value}%"
        )
        recommendation = (
            f"Contract clause states a {mismatch.contract_value}% early-payment "
            f"discount; ERP holds {mismatch.erp_value}%. Align ERP or confirm exception."
        )
        summary = (
            "Route early-payment discount mismatch to contract owner and credit control."
        )
        return title, recommendation, summary
    if mismatch.field == "cpi_cap_percentage":
        title = (
            f"CPI cap mismatch — contract {mismatch.contract_value}% "
            f"vs ERP uplift {mismatch.erp_value}%"
        )
        recommendation = (
            f"Contract CPI cap is {mismatch.contract_value}%; ERP uplift rate is "
            f"{mismatch.erp_value}%. Align rate card / ERP or confirm exception."
        )
        summary = "Route CPI uplift mismatch to contract owner and commercial finance."
        return title, recommendation, summary
    label = mismatch.field.replace("_", " ")
    title = f"Contract term mismatch — {label}"
    recommendation = (
        f"Contract clause '{mismatch.field}'={mismatch.contract_value} disagrees "
        f"with ERP value {mismatch.erp_value}. Review and align."
    )
    summary = f"Route {label} mismatch to contract owner."
    return title, recommendation, summary


def _product_mismatch_view(mismatch: TermMismatch) -> dict[str, Any]:
    """Project a detector mismatch into the product sample shape (Phase 34k)."""
    source_ref = mismatch.source_ref
    if not source_ref:
        raise ValueError(
            f"product-view mismatch for field={mismatch.field!r} missing source_clause_ref"
        )
    return {
        "field": mismatch.field,
        "contract_value": mismatch.contract_value,
        "erp_value": mismatch.erp_value,
        "risk": mismatch.risk,
        "estimated_impact_gbp": mismatch.estimated_impact_gbp,
        "source_clause_ref": source_ref,
        "risk_severity": mismatch.risk_severity,
    }


def _product_recommended_action(mismatches: list[TermMismatch]) -> str | None:
    """Return the product-sample string action (narrative summary), if any."""
    if not mismatches:
        return None
    summaries = [_mismatch_narrative(m)[2] for m in mismatches]
    # De-dupe while preserving order when several fields share a template.
    return "; ".join(dict.fromkeys(summaries))


def _build_product_contracts(
    *,
    records_by_id: dict[str, Any],
    mismatches_by_contract: dict[str, list[TermMismatch]],
    confidence: float,
) -> list[dict[str, Any]]:
    """Build ``output.contracts[]`` mirroring the product sample excerpt."""
    contracts: list[dict[str, Any]] = []
    for cid, record in records_by_id.items():
        term_mismatches = mismatches_by_contract.get(cid, [])
        contracts.append(
            {
                "contract_id": cid,
                "extracted_terms": dict(record.get("extracted_terms") or {}),
                "mismatches": [_product_mismatch_view(m) for m in term_mismatches],
                "confidence_score": confidence,
                "recommended_action": _product_recommended_action(term_mismatches),
            }
        )
    return contracts


def _build_mismatch_opportunity_payload(
    mismatch: TermMismatch,
    *,
    contract: dict[str, Any],
    goal: ContractTermsGoal,
    confidence: float,
    requires_review: bool,
    owner_identity: Any | None,
    min_confidence_auto: float = _DEFAULT_MIN_CONFIDENCE_AUTO,
) -> dict[str, Any]:
    title, recommendation, action_summary = _mismatch_narrative(mismatch)
    scope = _resolve_mismatch_scope(mismatch.field, requires_review=requires_review)
    assumptions = _review_routing_assumptions(
        confidence=confidence,
        requires_review=requires_review,
        min_confidence_auto=min_confidence_auto,
        scope=scope,
    )
    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": mismatch.estimated_impact_gbp,
        "confidence": confidence,
        "segment": goal.segment,
        "category": _OPPORTUNITY_CATEGORY,
        "impact_currency": goal.currency,
        "time_to_realise_days": _MISMATCH_TIME_TO_REALISE_DAYS,
        "customer_id": str(contract.get("party_id") or "") or None,
        "tags": [_OPPORTUNITY_CATEGORY, mismatch.field],
        "assumptions": assumptions,
        "recommended_action": {
            "action_type": _ACTION_TYPE,
            "summary": action_summary,
            "owner_role": _DEFAULT_OWNER_ROLE,
            "scope": scope,
            "requires_review": requires_review,
            "owner_name": owner_identity.owner_name if owner_identity else None,
            "owner_user_id": owner_identity.user_id if owner_identity else None,
        },
    }


class ContractTermsToolFailure(Exception):
    """Raised when a bound tool invocation fails during the extraction pipeline."""

    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(f"{tool_id} failed: {message}")
        self.tool_id = tool_id


def _invoke_tool(
    runtime: Any,
    agent: "ContractTermsAgent",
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
        raise ContractTermsToolFailure(tool_id, str(exc)) from exc


def _read_invoices_for_party(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    party_id: str,
) -> int:
    """Invoke ``read_invoices`` for corroboration; return record count (0 on failure)."""
    if not party_id:
        return 0
    try:
        output = _invoke_tool(
            runtime,
            agent,
            context,
            tool_id="read_invoices",
            input_payload={
                "customer_id": party_id,
                "limit": _INVOICE_CORROBORATION_LIMIT,
            },
        )
    except Exception as exc:  # noqa: BLE001 - corroboration is best-effort
        logger.debug("read_invoices corroboration skipped for %s: %s", party_id, exc)
        return 0
    records = output.get("records") or output.get("invoices") or []
    return len(records) if isinstance(records, list) else 0


def _contract_id(row: dict[str, Any]) -> str:
    return str(row.get("contract_id") or "").strip()


def _drill_documents(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    contract_ids: list[str],
    fallback_rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Return the latest document per contract, preferring the tool over hydrator rows.

    Falls back to the hydrated ``contract_document`` snapshot rows if the tool
    call fails, so extraction still runs off the coarse snapshot.
    """
    records: list[dict[str, Any]] = []
    if contract_ids:
        try:
            output = _invoke_tool(
                runtime,
                agent,
                context,
                tool_id="read_contract_documents",
                input_payload={
                    "contract_ids": contract_ids,
                    "as_of": context.as_of.isoformat(),
                    "limit": _DOCUMENT_DRILL_LIMIT,
                },
            )
            records = _coerce_row_list(output.get("records"))
        except ContractTermsToolFailure as exc:
            logger.warning("read_contract_documents drill failed: %s", exc)
            records = fallback_rows
    if not records:
        records = fallback_rows

    documents: dict[str, dict[str, Any]] = {}
    for row in records:
        cid = _contract_id(row)
        text = str(row.get("extracted_text") or "").strip()
        if cid and text and cid not in documents:
            documents[cid] = row
    return documents


@runtime_checkable
class ContractTermsLLMExtractor(Protocol):
    """Provider that fills unresolved contract terms from free-text documents.

    Phase 34h boundary: implementations wrap a concrete LLM behind this
    deterministic-shaped interface. The agent only calls it for the term
    families deterministic parsing could not resolve and always tags results
    with ``extraction_method="llm"`` plus a source reference for auditability.
    """

    def extract(
        self,
        *,
        text: str,
        document_id: str,
        missing_families: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Return ``{term_name: {"value": ..., "source_ref": ...}}`` for filled terms."""
        ...


def _invoke_llm_extractor(
    agent: "ContractTermsAgent",
    *,
    text: str,
    document_id: str,
    missing: list[str],
) -> dict[str, Any]:
    """Call the bound extractor, returning ``{}`` on any error or malformed result."""
    try:
        raw = agent.llm_extractor.extract(  # type: ignore[union-attr]
            text=text, document_id=document_id, missing_families=list(missing)
        )
    except Exception as exc:  # noqa: BLE001 - LLM is a best-effort augmentation
        logger.warning("LLM contract-terms extraction failed for %s: %s", document_id, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def _normalise_llm_term(
    candidate: Any, *, document_id: str
) -> dict[str, Any] | None:
    """Coerce one extractor candidate into a provenance-tagged term, or ``None``."""
    if not isinstance(candidate, dict):
        return None
    value = candidate.get("value")
    if value is None:
        return None
    source_ref = candidate.get("source_ref")
    if not source_ref and document_id:
        source_ref = f"doc:{document_id}#llm"
    return {
        "value": value,
        "source_ref": source_ref,
        "extraction_method": _LLM_METHOD,
    }


def _clone_term_map(
    terms: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Deep-isolate a term map so LLM / merge paths never mutate caller state."""
    return {field: dict(term) for field, term in terms.items() if isinstance(term, dict)}


def _safe_annual_value(contract: dict[str, Any]) -> float:
    """Coerce ``annual_value`` for impact math; invalid/missing → 0.0."""
    return _parse_float(contract.get("annual_value")) or 0.0


def _augment_with_llm(
    agent: "ContractTermsAgent",
    *,
    document: dict[str, Any] | None,
    terms: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Fill deterministically-unresolved term families via an injected LLM extractor.

    No-op unless LLM extraction is enabled *and* an extractor is bound. Deterministic
    terms always win; the extractor is only consulted for missing families. Any
    extractor error degrades gracefully to the deterministic result.

    Always returns an isolated map (cloned inner dicts) so callers cannot mutate
    upstream extraction state through the returned reference.
    """
    if not agent.llm_active or document is None:
        return _clone_term_map(terms)
    missing = [family for family in _LLM_TERM_FAMILIES if family not in terms]
    if not missing:
        return _clone_term_map(terms)
    text = str(document.get("extracted_text") or "")
    if not text.strip():
        return _clone_term_map(terms)

    document_id = str(document.get("document_id") or "")
    raw = _invoke_llm_extractor(agent, text=text, document_id=document_id, missing=missing)

    augmented = _clone_term_map(terms)
    for family in missing:
        term = _normalise_llm_term(raw.get(family), document_id=document_id)
        if term is not None:
            augmented[family] = term
    return augmented


def _structured_terms(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract terms directly available from structured contract metadata."""
    cid = _contract_id(contract)
    terms: dict[str, dict[str, Any]] = {}
    index = str(contract.get("uplift_index") or "").strip()
    if index and index.lower() not in _UNRESOLVED_INDEX_VALUES:
        ref = f"contract:{cid}#field:uplift_index"
        terms["uplift_index"] = {
            "value": index,
            "source_ref": ref,
            "extraction_method": _STRUCTURED_METHOD,
        }
        terms["cpi_uplift_clause"] = {
            "value": True,
            "source_ref": ref,
            "extraction_method": _STRUCTURED_METHOD,
        }
    return terms


def _merge_terms(
    structured: dict[str, dict[str, Any]],
    clause: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge term maps; free-text clause matches win over structured metadata.

    Clause matches carry a document character span (stronger provenance for
    later mismatch citation), so they take precedence when both are present.
    Returned map is isolated from both inputs.
    """
    merged = _clone_term_map(structured)
    for field, term in clause.items():
        if isinstance(term, dict):
            merged[field] = dict(term)
    return merged


def _build_contract_record(
    contract: dict[str, Any],
    terms: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    resolved = sum(1 for term in terms.values() if term.get("source_ref"))
    total = len(terms)
    return {
        "contract_id": _contract_id(contract),
        "party_id": str(contract.get("party_id") or ""),
        "extracted_terms": {field: term["value"] for field, term in terms.items()},
        "term_provenance": {
            field: {
                "source_ref": term.get("source_ref"),
                "extraction_method": term.get("extraction_method"),
            }
            for field, term in terms.items()
        },
        "term_count": total,
        "source_ref_coverage": round(resolved / total, 4) if total else 0.0,
    }


def _extract_terms_for_contract(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    contract: dict[str, Any],
    document: dict[str, Any] | None,
    clause_rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    structured = _structured_terms(contract)
    clause_terms: dict[str, dict[str, Any]] = {}
    if document is not None:
        output = _invoke_tool(
            runtime,
            agent,
            context,
            tool_id="extract_contract_terms",
            input_payload={
                "text": str(document.get("extracted_text") or ""),
                "document_id": str(document.get("document_id") or ""),
                "contract_id": _contract_id(contract),
                "clause_library": clause_rows,
            },
        )
        clause_terms = {
            field: term
            for field, term in (output.get("extracted_terms") or {}).items()
            if isinstance(term, dict)
        }
    merged = _merge_terms(structured, clause_terms)
    return _augment_with_llm(agent, document=document, terms=merged)


def _emit_extraction_evidence(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    record: dict[str, Any],
) -> str | None:
    try:
        output = _invoke_tool(
            runtime,
            agent,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "query_result",
                "source_tool_id": "extract_contract_terms",
                "payload": {
                    "contract_id": record["contract_id"],
                    "extracted_terms": record["extracted_terms"],
                    "term_provenance": record["term_provenance"],
                },
            },
        )
        return output.get("evidence_id")
    except ContractTermsToolFailure as exc:
        logger.warning("emit_evidence failed for %s: %s", record["contract_id"], exc)
        return None


def _write_mismatch_opportunity(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    opportunity_payload: dict[str, Any],
    evidence_ids: list[str],
    approval_policy: ApprovalPolicy,
) -> dict[str, Any]:
    return _invoke_tool(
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


def _queue_mismatch_review(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    goal: "ContractTermsGoal",
    mismatch: TermMismatch,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any] | None:
    if opportunity_output["status"] != "pending_approval":
        return None

    # Anchor the review deadline to UTC so downstream schedulers in other
    # timezones parse a consistent, offset-qualified ISO string.
    due_by = (context.as_of + timedelta(days=_REVIEW_DUE_DAYS)).astimezone(UTC)
    impact = float(opportunity_payload["estimated_cash_impact_gbp"])
    tier, owners = _resolve_approval_routing(impact, approval_policy=approval_policy)
    recommended_action = opportunity_payload["recommended_action"]
    base_payload: dict[str, Any] = {
        "title": opportunity_payload["title"],
        "recommendation": opportunity_payload["recommendation"],
        "estimated_cash_impact_gbp": impact,
        "confidence": opportunity_payload["confidence"],
        "customer_id": opportunity_payload.get("customer_id"),
        "category": _OPPORTUNITY_CATEGORY,
        "action_type": recommended_action["action_type"],
        "owner_role": recommended_action["owner_role"],
        "scope": recommended_action["scope"],
        "field": mismatch.field,
        "segment": goal.segment,
        "approval_tier": tier,
        "approval_owners": list(owners),
        "assumptions": opportunity_payload.get("assumptions") or {},
    }

    queue_reviews: list[dict[str, Any]] = []
    for owner in owners:
        approver = identity_cache.get(owner)
        queue_output = _invoke_tool(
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
        "approval_tier": tier,
        "approval_owners": list(owners),
        "queue_reviews": queue_reviews,
    }


def _process_mismatch(
    runtime: Any,
    agent: "ContractTermsAgent",
    context: AgentContext,
    *,
    goal: "ContractTermsGoal",
    mismatch: TermMismatch,
    contract: dict[str, Any],
    confidence: float,
    evidence_ids: list[str],
    approval_policy: ApprovalPolicy,
    identity_cache: dict[str, Any],
) -> dict[str, Any]:
    requires_review = confidence < approval_policy.min_confidence_auto
    payload = _build_mismatch_opportunity_payload(
        mismatch,
        contract=contract,
        goal=goal,
        confidence=confidence,
        requires_review=requires_review,
        owner_identity=identity_cache.get(_DEFAULT_OWNER_ROLE),
        min_confidence_auto=approval_policy.min_confidence_auto,
    )
    opportunity_output = _write_mismatch_opportunity(
        runtime,
        agent,
        context,
        opportunity_payload=payload,
        evidence_ids=evidence_ids,
        approval_policy=approval_policy,
    )
    queue_output = _queue_mismatch_review(
        runtime,
        agent,
        context,
        goal=goal,
        mismatch=mismatch,
        opportunity_payload=payload,
        opportunity_output=opportunity_output,
        approval_policy=approval_policy,
        identity_cache=identity_cache,
    )
    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "category": _OPPORTUNITY_CATEGORY,
        "contract_id": _contract_id(contract),
        "customer_id": payload.get("customer_id"),
        "field": mismatch.field,
        "contract_value": mismatch.contract_value,
        "erp_value": mismatch.erp_value,
        "source_ref": mismatch.source_ref,
        "risk": mismatch.risk,
        "risk_severity": mismatch.risk_severity,
        "impact_amount": mismatch.estimated_impact_gbp,
        "estimated_cash_impact_gbp": mismatch.estimated_impact_gbp,
        "estimated_impact_gbp": mismatch.estimated_impact_gbp,
        "impact_currency": goal.currency,
        "confidence": confidence,
        "requires_review": requires_review,
        "title": payload["title"],
        "recommendation": payload["recommendation"],
        "recommended_action": payload["recommended_action"],
        "assumptions": payload.get("assumptions") or {},
        "evidence_ids": evidence_ids,
    }
    if queue_output is not None:
        record["queue"] = queue_output
    return record


def _extraction_totals(records: list[dict[str, Any]]) -> dict[str, int]:
    """Aggregate per-term counts across contract records.

    Values are integer counts; callers divide with ``/`` (true division) to
    derive coverage/ratio floats, so no precision is lost.
    """
    total_terms = 0
    resolved_terms = 0
    structured_terms = 0
    clause_terms = 0
    llm_terms = 0
    for record in records:
        for provenance in record["term_provenance"].values():
            total_terms += 1
            if provenance.get("source_ref"):
                resolved_terms += 1
            method = provenance.get("extraction_method")
            if method == _STRUCTURED_METHOD:
                structured_terms += 1
            elif method == _LLM_METHOD:
                llm_terms += 1
            else:
                clause_terms += 1
    return {
        "total_terms": total_terms,
        "resolved_terms": resolved_terms,
        "structured_terms": structured_terms,
        "clause_terms": clause_terms,
        "llm_terms": llm_terms,
    }


def _lookup_pattern_support(runtime: Any, context: AgentContext, goal: dict[str, Any]) -> float:
    try:
        from cfo_agent.memory.record import lookup_historical_pattern_support

        support, _meta = lookup_historical_pattern_support(
            runtime.engine,
            agent_id=context.agent_id,
            goal=goal,
        )
        return float(support)
    except Exception as exc:  # noqa: BLE001 - memory is best-effort calibration input
        logger.debug("historical pattern lookup skipped: %s", exc)
        return 0.5


def _build_extraction_features(
    *,
    records: list[dict[str, Any]],
    documents_parsed: int,
    evidence_count: int,
    snapshot_lag_hours: float,
    dq_issue_count: int,
    historical_pattern_support: float,
    as_of: datetime,
) -> dict[str, Any]:
    totals = _extraction_totals(records)
    total = totals["total_terms"]
    coverage = totals["resolved_terms"] / total if total else 0.0
    structured_ratio = totals["structured_terms"] / total if total else 0.0
    clause_ratio = totals["clause_terms"] / total if total else 0.0
    llm_ratio = totals["llm_terms"] / total if total else 0.0
    return {
        "finding_count": len(records),
        # `findings_with_customer_name_pct` is the shared scorer's fixed input for
        # the data_completeness sub-score. For this agent, completeness is driven
        # by source-ref coverage; audit tooling should read `source_ref_coverage`
        # (below), not this scorer-internal key.
        "findings_with_customer_name_pct": round(coverage, 4),
        "snapshot_lag_hours": snapshot_lag_hours,
        "drill_down_count": documents_parsed,
        "evidence_count": evidence_count,
        "coarse_segment_matches": 0,
        "coarse_invoice_count": 0,
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": max(
            0.5, _BASE_RULE_CERTAINTY - dq_issue_count * _DQ_PENALTY
        ),
        # Descriptive spec features (§8) persisted for audit; scorer ignores unknown keys.
        "structured_extraction_ratio": round(structured_ratio, 4),
        "clause_match_confidence": round(clause_ratio, 4),
        "source_ref_coverage": round(coverage, 4),
        "llm_extraction_ratio": round(llm_ratio, 4),
        "erp_field_coverage": 0.0,
        "as_of": as_of.isoformat(),
    }


class ContractTermsAgent:
    """Deterministic contract terms extraction and validation agent."""

    def __init__(
        self,
        runtime: Any | None = None,
        *,
        llm_extractor: ContractTermsLLMExtractor | None = None,
        llm_enabled: bool | None = None,
    ) -> None:
        self._runtime = runtime
        self._llm_extractor = llm_extractor
        # ``llm_enabled=None`` defers to the process-wide config flag so the agent
        # stays deterministic by default; tests can force the behaviour explicitly.
        self._llm_enabled = (
            config.CONTRACT_TERMS_LLM_EXTRACTION_ENABLED
            if llm_enabled is None
            else bool(llm_enabled)
        )

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def llm_extractor(self) -> ContractTermsLLMExtractor | None:
        return self._llm_extractor

    @property
    def llm_active(self) -> bool:
        """True only when LLM augmentation is enabled and an extractor is bound."""
        return self._llm_enabled and self._llm_extractor is not None

    @property
    def id(self) -> str:
        return CONTRACT_TERMS_AGENT_ID

    @property
    def version(self) -> str:
        return CONTRACT_TERMS_AGENT_VERSION

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return CONTRACT_TERMS_INPUTS

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return CONTRACT_TERMS_TOOLS

    @property
    def goal_schema(self) -> dict[str, Any]:
        return ContractTermsGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return ContractTermsOutput.model_json_schema()

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [
            ManualTrigger(),
            CronTrigger(
                expression=CONTRACT_TERMS_DAILY_CRON,
                timezone=CONTRACT_TERMS_CRON_TIMEZONE,
            ),
            *[
                EventTrigger(event_type=event_type)
                for event_type in sorted(SUPPORTED_CONTRACT_TERMS_EVENT_TYPES)
            ],
        ]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            default_route=_DEFAULT_OWNER_ROLE,
            min_confidence_auto=0.85,
            currency="GBP",
            min_impact_threshold=0,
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
        spec = ContractTermsGoal.model_validate(goal)

        snapshot_lag_hours = compute_snapshot_lag_hours(
            context.as_of,
            context.snapshot_captured_at,
        )
        summary = _observe_snapshot(context, goal=spec)
        summary["snapshot_lag_hours"] = snapshot_lag_hours

        try:
            output = self._extract(
                spec=spec,
                context=context,
                goal=goal,
                summary=summary,
            )
        except ContractTermsToolFailure as exc:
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

        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=AgentRunStatus.COMPLETED,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            goal=goal,
            output=output.model_dump(),
        )

    def _extract(
        self,
        *,
        spec: ContractTermsGoal,
        context: AgentContext,
        goal: dict[str, Any],
        summary: dict[str, Any],
    ) -> ContractTermsOutput:
        contracts = _scoped_contracts(context.data.get("contract"), entities=spec.entities)
        clause_rows = _coerce_row_list(context.data.get("clause_library"))
        fallback_docs = _coerce_row_list(context.data.get("contract_document"))

        # Without a bound runtime the agent degrades to an observe-only pass:
        # it reports the snapshot surface but performs no tool-driven extraction.
        if self._runtime is None:
            summary["extraction_engaged"] = False
            return ContractTermsOutput(
                summary=summary,
                agent_name=CONTRACT_TERMS_PRODUCT_AGENT_NAME,
            )

        scoped_contract_ids = [
            cid for c in contracts if (cid := _contract_id(c))
        ]
        documents = _drill_documents(
            self._runtime,
            self,
            context,
            contract_ids=scoped_contract_ids,
            fallback_rows=fallback_docs,
        )

        records: dict[str, Any] = {}
        record_list: list[dict[str, Any]] = []
        contract_by_id: dict[str, dict[str, Any]] = {}
        evidence_ids: list[str] = []
        dq_issues: list[str] = []

        customer_rows = _coerce_row_list(context.data.get("customer_master"))
        supplier_rows = _coerce_row_list(context.data.get("supplier_master"))
        invoice_rows = _coerce_row_list(context.data.get("invoice_ar"))
        customers_by_id = _index_by_id(customer_rows, "customer_id")
        suppliers_by_id = _index_by_id(supplier_rows, "supplier_id")
        dq_issues.extend(
            _master_coverage_dq(
                contracts,
                customers_by_id=customers_by_id,
                suppliers_by_id=suppliers_by_id,
                customer_rows=customer_rows,
                supplier_rows=supplier_rows,
            )
        )

        for contract in contracts:
            cid = _contract_id(contract)
            if not cid:
                continue
            document = documents.get(cid)
            terms = _extract_terms_for_contract(
                self._runtime,
                self,
                context,
                contract=contract,
                document=document,
                clause_rows=clause_rows,
            )
            if not terms:
                dq_issues.append(f"contract_terms_source_missing:contract={cid}")
                continue
            record = _build_contract_record(contract, terms)
            record["evidence_ids"] = []
            records[cid] = record
            record_list.append(record)
            contract_by_id[cid] = contract
            if len(record_list) <= _EVIDENCE_CONTRACT_LIMIT:
                evidence_id = _emit_extraction_evidence(
                    self._runtime, self, context, record=record
                )
                if evidence_id:
                    evidence_ids.append(evidence_id)
                    record["evidence_ids"] = [evidence_id]

        confidence = self._score_extraction(
            context=context,
            goal=goal,
            summary=summary,
            records=record_list,
            documents_parsed=len(documents),
            evidence_ids=evidence_ids,
            dq_issues=dq_issues,
        )

        opportunities, mismatch_count, material_count, mismatches_by_contract = (
            self._detect_and_route_mismatches(
                spec=spec,
                context=context,
                records_by_id=records,
                contract_by_id=contract_by_id,
                confidence=confidence,
                customers_by_id=customers_by_id,
                suppliers_by_id=suppliers_by_id,
                invoice_rows=invoice_rows,
            )
        )

        self._finalise_summary(
            summary,
            records=record_list,
            documents_parsed=len(documents),
            confidence=confidence,
            dq_issues=dq_issues,
            mismatch_count=mismatch_count,
            material_mismatch_count=material_count,
            opportunity_count=len(opportunities),
        )

        return ContractTermsOutput(
            summary=summary,
            extracted_terms_by_contract=records,
            opportunities=opportunities,
            opportunity_count=len(opportunities),
            data_quality_issues=dq_issues,
            agent_name=CONTRACT_TERMS_PRODUCT_AGENT_NAME,
            contracts=_build_product_contracts(
                records_by_id=records,
                mismatches_by_contract=mismatches_by_contract,
                confidence=confidence,
            ),
        )

    def _detect_and_route_mismatches(
        self,
        *,
        spec: ContractTermsGoal,
        context: AgentContext,
        records_by_id: dict[str, Any],
        contract_by_id: dict[str, dict[str, Any]],
        confidence: float,
        customers_by_id: dict[str, dict[str, Any]] | None = None,
        suppliers_by_id: dict[str, dict[str, Any]] | None = None,
        invoice_rows: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], int, int, dict[str, list[TermMismatch]]]:
        approval_policy = self.approval_policy
        identity_cache = _resolve_directory_owners(self._runtime, segment=spec.segment)
        opportunities: list[dict[str, Any]] = []
        mismatch_count = 0
        material_count = 0
        customers = customers_by_id or {}
        suppliers = suppliers_by_id or {}
        invoices = invoice_rows or []
        invoice_tool_cache: dict[str, int] = {}
        mismatches_by_contract: dict[str, list[TermMismatch]] = {}

        for cid, record in records_by_id.items():
            contract = contract_by_id.get(cid, {})
            erp_resolution = _resolve_erp_payment_terms(
                contract,
                customers_by_id=customers,
                suppliers_by_id=suppliers,
            )
            enriched = _enrich_contract_erp_terms(contract, erp_resolution)
            party_id = str(contract.get("party_id") or "").strip()
            party_type = str(contract.get("party_type") or "customer").strip().lower()
            tool_count = 0
            observed_days: int | None = None
            matched_invoices = 0
            # Invoice corroboration is AR-only (invoice_ar / read_invoices). Supplier
            # contracts use master payment-terms fallback; do not match party_id
            # against customer_id on the AR ledger.
            if party_id and party_type != "supplier":
                if party_id not in invoice_tool_cache:
                    invoice_tool_cache[party_id] = _read_invoices_for_party(
                        self._runtime,
                        self,
                        context,
                        party_id=party_id,
                    )
                tool_count = invoice_tool_cache[party_id]
                observed_days, matched_invoices = _observed_terms_from_invoices(
                    invoices, party_id=party_id
                )
            invoice_corroboration = InvoiceCorroboration(
                observed_terms_days=observed_days,
                invoice_count=matched_invoices,
                invoices_read_via_tool=tool_count,
            )
            record["erp_payment_terms_source"] = erp_resolution.source
            record["invoice_corroboration"] = {
                "observed_terms_days": observed_days,
                "invoice_count": matched_invoices,
                "invoices_read_via_tool": tool_count,
            }

            detected = _detect_mismatches(enriched, record)
            corroborated = [
                _corroborate_payment_mismatch(
                    mismatch,
                    erp_source=erp_resolution.source,
                    invoice=invoice_corroboration,
                )
                for mismatch in detected
            ]
            mismatches_by_contract[cid] = corroborated
            mismatch_count += len(corroborated)
            for mismatch in corroborated:
                impact = mismatch.estimated_impact_gbp
                if impact > 0:
                    material_count += 1
                    # Monetary mismatches below the goal's materiality gate are
                    # counted but not raised as opportunities. Non-monetary
                    # (governance) mismatches always surface, routed on severity.
                    if impact < spec.min_impact_gbp:
                        continue
                opportunities.append(
                    _process_mismatch(
                        self._runtime,
                        self,
                        context,
                        goal=spec,
                        mismatch=mismatch,
                        contract=enriched,
                        confidence=confidence,
                        evidence_ids=record.get("evidence_ids", []),
                        approval_policy=approval_policy,
                        identity_cache=identity_cache,
                    )
                )
        return opportunities, mismatch_count, material_count, mismatches_by_contract

    def _score_extraction(
        self,
        *,
        context: AgentContext,
        goal: dict[str, Any],
        summary: dict[str, Any],
        records: list[dict[str, Any]],
        documents_parsed: int,
        evidence_ids: list[str],
        dq_issues: list[str],
    ) -> float:
        if not records:
            return 0.0
        features = _build_extraction_features(
            records=records,
            documents_parsed=documents_parsed,
            evidence_count=len(evidence_ids),
            snapshot_lag_hours=float(summary.get("snapshot_lag_hours", 0.0)),
            dq_issue_count=len(dq_issues),
            historical_pattern_support=_lookup_pattern_support(
                self._runtime, context, goal
            ),
            as_of=context.as_of,
        )
        output = _invoke_tool(
            self._runtime,
            self,
            context,
            tool_id="score_confidence",
            input_payload={"features": features},
        )
        confidence = float(output.get("confidence", 0.0))
        # Run-level downgrade (§8): unresolved sources cost a fixed penalty.
        if dq_issues:
            confidence = max(0.0, confidence - _DQ_PENALTY)
        # Phase 34h: blend confidence down for LLM-sourced terms (lower certainty
        # than deterministic clause matches), scaled by their share of all terms.
        totals = _extraction_totals(records)
        total_terms = totals["total_terms"]
        if total_terms and totals["llm_terms"]:
            llm_ratio = totals["llm_terms"] / total_terms
            confidence = max(0.0, confidence - _LLM_CONFIDENCE_DISCOUNT * llm_ratio)
        return round(confidence, 4)

    @staticmethod
    def _finalise_summary(
        summary: dict[str, Any],
        *,
        records: list[dict[str, Any]],
        documents_parsed: int,
        confidence: float,
        dq_issues: list[str],
        mismatch_count: int,
        material_mismatch_count: int,
        opportunity_count: int,
    ) -> None:
        totals = _extraction_totals(records)
        total_terms = totals["total_terms"]
        resolved = totals["resolved_terms"]
        summary["extraction_engaged"] = True
        summary["documents_parsed"] = documents_parsed
        summary["contracts_with_terms"] = len(records)
        summary["terms_extracted"] = total_terms
        summary["source_ref_coverage_pct"] = (
            round(resolved / total_terms, 4) if total_terms else 0.0
        )
        summary["llm_terms_extracted"] = totals["llm_terms"]
        summary["llm_extraction_engaged"] = totals["llm_terms"] > 0
        summary["mismatch_count"] = mismatch_count
        summary["material_mismatch_count"] = material_mismatch_count
        summary["opportunity_count"] = opportunity_count
        summary["avg_confidence"] = confidence
        summary["confidence_score"] = confidence
        summary["data_quality_issues"] = dq_issues
        master_fallback = 0
        invoices_read = 0
        invoice_corroborated = 0
        parties_with_invoice_tool: set[str] = set()
        for record in records:
            source = record.get("erp_payment_terms_source")
            if source in {_ERP_SOURCE_CUSTOMER_MASTER, _ERP_SOURCE_SUPPLIER_MASTER}:
                master_fallback += 1
            corr = record.get("invoice_corroboration") or {}
            party_id = str(record.get("party_id") or "")
            tool_reads = int(corr.get("invoices_read_via_tool") or 0)
            if party_id and party_id not in parties_with_invoice_tool and tool_reads:
                parties_with_invoice_tool.add(party_id)
                invoices_read += tool_reads
            if corr.get("observed_terms_days") is not None:
                invoice_corroborated += 1
        summary["erp_terms_from_master_count"] = master_fallback
        summary["invoices_read_via_tool"] = invoices_read
        summary["invoice_corroboration_count"] = invoice_corroborated
