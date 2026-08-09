"""Data Quality Agent — pre-analysis gate for completeness, consistency, freshness,
reconciliation, and master-data match (design phases 36a–36h).
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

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
    CASH_FORECAST_AGENT_ID,
    DATA_QUALITY_AGENT_ID,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
)
from cfo_agent.data_quality.models import (
    DatasetAssessment,
    DatasetCoverage,
    DatasetName,
    DatasetQualityFacts,
    DimensionName,
    DqStatus,
    QualityIssue,
    ScanMode,
    facts_from_assessment,
    model_dump_json_safe,
)
from cfo_agent.data_quality.facts import assessment_from_facts
from cfo_agent.data_quality.scoring import (
    DIMENSION_WEIGHTS as _DIMENSION_WEIGHTS,
    aggregate_dimension_scores,
    blend_dimension_scores,
    build_score_breakdown,
    dimension_score_from_issues as _dimension_score_from_issues,
    score_dimensions,
)

# Product block line (§8 design). Callers may override via pass_threshold.
_DEFAULT_PASS_THRESHOLD = 0.65
_SNAPSHOT_LAG_HOURS = 24.0
_FRESHNESS_STALE_DAYS = 7
_CASH_MINIMUM_BALANCE_GBP = 0.0
_PAYMENT_DAYS_TOLERANCE = 2

DATA_QUALITY_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        description="AR invoices for completeness / consistency checks.",
    ),
    AgentInputSpec(
        key="customer_master",
        source="customer_master",
        required=False,
        description="Customer master for match-rate and AR terms.",
    ),
    AgentInputSpec(
        key="bill_ap",
        source="bill_ap",
        required=False,
        description="AP bills for payables quality checks.",
    ),
    AgentInputSpec(
        key="supplier_master",
        source="supplier_master",
        required=False,
        description="Supplier master for AP match-rate and terms.",
    ),
    AgentInputSpec(
        key="payment_ap",
        source="payment_ap",
        required=False,
        description="AP payments for payment-before-invoice checks.",
    ),
    AgentInputSpec(
        key="contract",
        source="contract",
        required=False,
        description="Contracts for CPI / term / party checks.",
    ),
    AgentInputSpec(
        key="cash_balance",
        source="cash_balance",
        required=False,
        description="Bank balances for forecast opening-cash checks.",
    ),
    AgentInputSpec(
        key="data_quality_facts",
        source="data_quality_facts",
        required=False,
        description="Complete aggregate quality facts for database-backed AR/AP scans.",
    ),
)


class DataQualityGoal(BaseModel):
    model_config = ConfigDict(frozen=True)

    pass_threshold: float = Field(default=_DEFAULT_PASS_THRESHOLD, ge=0.0, le=1.0)
    analysis_scope: dict[str, Any] | None = None
    # Optional injected week grid for forecast recon checks (tests / future feeds).
    cash_forecast_weeks: list[dict[str, Any]] | None = None
    cash_minimum_balance_gbp: float = Field(default=_CASH_MINIMUM_BALANCE_GBP)


def _coerce_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _as_of_calendar_date(as_of: datetime) -> date:
    """Calendar date of ``as_of`` in UTC (evaluation timezone)."""
    if as_of.tzinfo is None:
        return as_of.replace(tzinfo=UTC).date()
    return as_of.astimezone(UTC).date()


def _parse_date(value: Any) -> date | None:
    """Parse a snapshot date/datetime as a UTC calendar date."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _as_of_calendar_date(value)
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        try:
            if "T" in text:
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed.astimezone(UTC).date()
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _field_present_in_rows(rows: list[dict[str, Any]], *keys: str) -> bool:
    """True if any row exposes one of the keys (even when null)."""
    for row in rows:
        for key in keys:
            if key in row:
                return True
    return False


def _first_present(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def _blank(value: Any) -> bool:
    return value is None or value == ""


# ---------------------------------------------------------------------------
# AR checks
# ---------------------------------------------------------------------------


def check_accounts_receivable(
    invoice_rows: list[dict[str, Any]],
    customer_rows: list[dict[str, Any]],
) -> DatasetAssessment:
    dataset = "accounts_receivable"
    issues: list[QualityIssue] = []
    rows = len(invoice_rows)

    if rows == 0:
        issues.append(
            QualityIssue(
                dataset=dataset,
                code="empty_dataset",
                message="Accounts receivable snapshot is empty",
                dimension="completeness",
                severity="critical",
                impact="Receivables analysis cannot run without open invoices",
                disables=(RECEIVABLES_AGENT_ID,),
            )
        )
        assessment = DatasetAssessment(dataset=dataset, rows=0, issues=issues)
        assessment.dimension_scores = dict.fromkeys(_DIMENSION_WEIGHTS, 0.0)
        assessment.score = 0.0
        return assessment

    customer_ids = {
        str(row.get("customer_id"))
        for row in customer_rows
        if not _blank(row.get("customer_id"))
    }

    missing_due = 0
    missing_customer = 0
    negative_balances = 0
    date_order = 0
    outstanding_gt = 0
    missing_terms = 0
    id_keys: list[str] = []

    has_amount = _field_present_in_rows(
        invoice_rows,
        "total_amount",
        "amount_base_gbp",
        "amount_original",
        "amount_base",
    )
    has_terms = _field_present_in_rows(
        invoice_rows,
        "payment_terms_days",
        "credit_terms_days",
    ) or _field_present_in_rows(
        customer_rows,
        "payment_terms_days",
        "credit_terms_days",
    )
    customer_terms = {
        str(row.get("customer_id")): _first_present(
            row, "payment_terms_days", "credit_terms_days"
        )
        for row in customer_rows
        if not _blank(row.get("customer_id"))
    }

    for row in invoice_rows:
        inv_id = _first_present(
            row, "source_invoice_id", "invoice_id", "invoice_number"
        )
        if inv_id is not None:
            id_keys.append(str(inv_id))

        if _blank(row.get("due_date")):
            missing_due += 1

        cust = row.get("customer_id")
        if _blank(cust):
            missing_customer += 1
        elif customer_ids and str(cust) not in customer_ids:
            missing_customer += 1

        outstanding = _as_float(
            _first_present(row, "outstanding_base_gbp", "outstanding_amount", "outstanding")
        )
        if outstanding is not None and outstanding < 0:
            negative_balances += 1

        issue_d = _parse_date(row.get("issue_date"))
        due_d = _parse_date(row.get("due_date"))
        if issue_d is not None and due_d is not None and issue_d > due_d:
            date_order += 1

        if has_amount and outstanding is not None:
            total = _as_float(
                _first_present(
                    row,
                    "total_amount",
                    "amount_base_gbp",
                    "amount_original",
                    "amount_base",
                )
            )
            if total is not None and outstanding > total + 1e-6:
                outstanding_gt += 1

        if has_terms:
            terms = _first_present(row, "payment_terms_days", "credit_terms_days")
            if _blank(terms) and not _blank(cust):
                terms = customer_terms.get(str(cust))
            if _blank(terms):
                missing_terms += 1

    dup_count = sum(n - 1 for n in Counter(id_keys).values() if n > 1)

    def _add(code: str, count: int, message: str, dimension: DimensionName, **kwargs: Any) -> None:
        if count <= 0:
            return
        issues.append(
            QualityIssue(
                dataset=dataset,
                code=code,
                message=message,
                dimension=dimension,
                count=count,
                **kwargs,
            )
        )

    _add(
        "missing_due_dates",
        missing_due,
        f"{missing_due} AR invoices missing due dates",
        "completeness",
        impact="Cash timing and ageing confidence reduced for affected invoices",
    )
    _add(
        "missing_customer_ids",
        missing_customer,
        f"{missing_customer} AR invoices missing or unmatched customer IDs",
        "master_data",
        severity="critical" if missing_customer / rows > 0.25 else "warning",
        impact="Customer-level receivables actions may be incomplete",
        disables=(RECEIVABLES_AGENT_ID,) if missing_customer / rows > 0.5 else (),
    )
    _add(
        "negative_balances",
        negative_balances,
        f"{negative_balances} AR invoices with negative outstanding balances",
        "consistency",
        impact="Balance-dependent metrics may be distorted",
    )
    _add(
        "invoice_date_after_due_date",
        date_order,
        f"{date_order} AR invoices with issue date after due date",
        "consistency",
        impact="Ageing and DSO calculations may be unreliable for affected rows",
    )
    _add(
        "duplicate_invoice_ids",
        dup_count,
        f"{dup_count} duplicate AR invoice ID occurrences",
        "consistency",
        impact="Duplicate invoices can inflate outstanding AR",
    )
    _add(
        "outstanding_gt_invoice",
        outstanding_gt,
        f"{outstanding_gt} AR invoices where outstanding exceeds invoice total",
        "reconciliation",
        impact="AR reconciliation risk for affected invoices",
    )
    _add(
        "missing_terms",
        missing_terms,
        f"{missing_terms} AR invoices missing payment terms",
        "completeness",
        impact="Terms-based overdue analysis less reliable",
    )

    assessment = DatasetAssessment(dataset=dataset, rows=rows, issues=issues)
    assessment.dimension_scores = score_dimensions(issues, rows=rows)
    assessment.score = blend_dimension_scores(assessment.dimension_scores)
    return assessment


# ---------------------------------------------------------------------------
# AP checks
# ---------------------------------------------------------------------------


def check_accounts_payable(
    bill_rows: list[dict[str, Any]],
    payment_rows: list[dict[str, Any]],
    supplier_rows: list[dict[str, Any]],
    *,
    dataset_present: bool,
) -> DatasetAssessment | None:
    """Return None when AP was not hydrated or has no open bills."""
    dataset = "accounts_payable"
    if not dataset_present or not bill_rows:
        return None

    issues: list[QualityIssue] = []
    rows = len(bill_rows)

    supplier_ids = {
        str(row.get("supplier_id"))
        for row in supplier_rows
        if not _blank(row.get("supplier_id"))
    }

    missing_supplier = 0
    missing_terms = 0
    inconsistent_days = 0
    bill_ids: list[str] = []
    bill_by_id: dict[str, dict[str, Any]] = {}

    has_terms = _field_present_in_rows(bill_rows, "payment_terms_days")

    for row in bill_rows:
        bill_id = _first_present(row, "bill_id", "source_bill_id", "bill_number")
        if bill_id is not None:
            key = str(bill_id)
            bill_ids.append(key)
            bill_by_id[key] = row

        supplier = row.get("supplier_id")
        if _blank(supplier):
            missing_supplier += 1
        elif supplier_ids and str(supplier) not in supplier_ids:
            missing_supplier += 1

        terms = row.get("payment_terms_days") if has_terms else None
        if has_terms and _blank(terms):
            missing_terms += 1

        if has_terms and not _blank(terms):
            terms_days = _as_float(terms)
            issue_d = _parse_date(row.get("issue_date"))
            due_d = _parse_date(row.get("due_date"))
            if terms_days is not None and issue_d is not None and due_d is not None:
                actual = (due_d - issue_d).days
                if abs(actual - int(terms_days)) > _PAYMENT_DAYS_TOLERANCE:
                    inconsistent_days += 1

    dup_count = sum(n - 1 for n in Counter(bill_ids).values() if n > 1)

    payment_before = 0
    for pay in payment_rows:
        bill_id = pay.get("bill_id")
        if _blank(bill_id):
            continue
        bill = bill_by_id.get(str(bill_id))
        if bill is None:
            continue
        pay_d = _parse_date(pay.get("payment_date"))
        issue_d = _parse_date(bill.get("issue_date"))
        if pay_d is not None and issue_d is not None and pay_d < issue_d:
            payment_before += 1

    def _add(code: str, count: int, message: str, dimension: DimensionName, **kwargs: Any) -> None:
        if count <= 0:
            return
        issues.append(
            QualityIssue(
                dataset=dataset,
                code=code,
                message=message,
                dimension=dimension,
                count=count,
                **kwargs,
            )
        )

    _add(
        "missing_supplier_ids",
        missing_supplier,
        f"{missing_supplier} AP bills missing or unmatched supplier IDs",
        "master_data",
        severity="critical" if missing_supplier / rows > 0.25 else "warning",
        impact="Supplier-level payables actions may be incomplete",
        disables=(PAYABLES_AGENT_ID,) if missing_supplier / rows > 0.5 else (),
    )
    _add(
        "payment_before_invoice_date",
        payment_before,
        f"{payment_before} payments dated before the related bill issue date",
        "consistency",
        impact="Payment timing analytics may be unreliable",
    )
    _add(
        "inconsistent_payment_days",
        inconsistent_days,
        f"{inconsistent_days} AP bills where due date is inconsistent with payment terms",
        "consistency",
        impact="DPO and early-pay detection may be distorted",
    )
    _add(
        "missing_terms",
        missing_terms,
        f"{missing_terms} AP bills missing payment terms",
        "completeness",
        impact="Terms-based payables recommendations less reliable",
    )
    _add(
        "duplicate_bill_ids",
        dup_count,
        f"{dup_count} duplicate AP bill ID occurrences",
        "consistency",
        impact="Duplicate bills can inflate outstanding AP",
    )

    assessment = DatasetAssessment(dataset=dataset, rows=rows, issues=issues)
    assessment.dimension_scores = score_dimensions(issues, rows=rows)
    assessment.score = blend_dimension_scores(assessment.dimension_scores)
    return assessment


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


def check_contracts(
    contract_rows: list[dict[str, Any]],
    customer_rows: list[dict[str, Any]],
    *,
    dataset_present: bool,
) -> DatasetAssessment | None:
    dataset = "contracts"
    if not dataset_present or not contract_rows:
        return None

    issues: list[QualityIssue] = []
    rows = len(contract_rows)

    customer_ids = {
        str(row.get("customer_id"))
        for row in customer_rows
        if not _blank(row.get("customer_id"))
    }

    missing_end = 0
    missing_freq = 0
    missing_terms = 0
    missing_cpi = 0
    ambiguous_cpi = 0
    unmatched = 0

    has_end = _field_present_in_rows(contract_rows, "term_end", "end_date")
    has_freq = _field_present_in_rows(contract_rows, "billing_frequency")
    has_terms = _field_present_in_rows(contract_rows, "payment_terms_days")
    has_cpi = _field_present_in_rows(
        contract_rows, "uplift_index", "uplift_rate", "cpi_uplift_clause"
    )

    for row in contract_rows:
        if has_end and _blank(_first_present(row, "term_end", "end_date")):
            missing_end += 1
        if has_freq and _blank(row.get("billing_frequency")):
            missing_freq += 1
        if has_terms and _blank(row.get("payment_terms_days")):
            missing_terms += 1

        if has_cpi:
            uplift_index = row.get("uplift_index")
            uplift_rate = row.get("uplift_rate")
            cpi_clause = row.get("cpi_uplift_clause")
            cpi_missing = _blank(uplift_index) and _blank(uplift_rate) and _blank(cpi_clause)
            if cpi_missing:
                missing_cpi += 1
            elif not _blank(uplift_index) and _blank(uplift_rate):
                # Index present without a numeric rate → ambiguous CPI clause.
                ambiguous_cpi += 1

        party_type = str(row.get("party_type") or "customer").lower()
        party_id = row.get("party_id")
        if (
            party_type == "customer"
            and customer_ids
            and not _blank(party_id)
            and str(party_id) not in customer_ids
        ):
            unmatched += 1

    def _add(code: str, count: int, message: str, dimension: DimensionName, **kwargs: Any) -> None:
        if count <= 0:
            return
        issues.append(
            QualityIssue(
                dataset=dataset,
                code=code,
                message=message,
                dimension=dimension,
                count=count,
                **kwargs,
            )
        )

    _add(
        "missing_end_date",
        missing_end,
        f"{missing_end} contracts missing end date",
        "completeness",
        impact="Renewal / leakage windowing less reliable for affected contracts",
    )
    _add(
        "missing_billing_frequency",
        missing_freq,
        f"{missing_freq} contracts missing billing frequency",
        "completeness",
        impact="Billing cadence checks skipped for affected contracts",
    )
    _add(
        "missing_terms",
        missing_terms,
        f"{missing_terms} contracts missing payment terms",
        "completeness",
        impact="Terms mismatch detection degraded",
    )
    _add(
        "missing_cpi_fields",
        missing_cpi,
        f"{missing_cpi} contracts missing CPI uplift fields",
        "completeness",
        impact="Billing leakage confidence reduced for affected contracts",
    )
    _add(
        "ambiguous_cpi_clause",
        ambiguous_cpi,
        f"{ambiguous_cpi} contracts with ambiguous CPI uplift clauses",
        "consistency",
        impact="CPI leakage findings may require manual review",
    )
    _add(
        "unmatched_customer",
        unmatched,
        f"{unmatched} contracts with unmatched customer party IDs",
        "master_data",
        impact="Customer attribution for contract findings reduced",
    )

    assessment = DatasetAssessment(dataset=dataset, rows=rows, issues=issues)
    assessment.dimension_scores = score_dimensions(issues, rows=rows)
    assessment.score = blend_dimension_scores(assessment.dimension_scores)
    return assessment


# ---------------------------------------------------------------------------
# Forecast / cash
# ---------------------------------------------------------------------------


def check_cash_forecast(
    cash_rows: list[dict[str, Any]],
    week_rows: list[dict[str, Any]],
    *,
    as_of: datetime,
    minimum_balance: float,
    dataset_present: bool,
) -> DatasetAssessment | None:
    dataset = "cash_forecast"
    if not dataset_present and not cash_rows and not week_rows:
        return None
    if not cash_rows and not week_rows:
        return None

    issues: list[QualityIssue] = []
    rows = max(len(cash_rows), len(week_rows), 1)

    balances = []
    stale = 0
    as_of_d = _as_of_calendar_date(as_of)
    for row in cash_rows:
        bal = _as_float(
            _first_present(row, "available_balance", "current_balance", "balance")
        )
        if bal is not None:
            balances.append(bal)
        bal_date = _parse_date(row.get("balance_date"))
        if bal_date is not None and (as_of_d - bal_date).days > _FRESHNESS_STALE_DAYS:
            stale += 1

    if not balances:
        issues.append(
            QualityIssue(
                dataset=dataset,
                code="missing_opening_cash",
                message="Missing opening cash / bank balance",
                dimension="completeness",
                severity="critical",
                impact="Cash forecast use case disabled for this run",
                disables=(CASH_FORECAST_AGENT_ID,),
            )
        )
    else:
        if any(b < minimum_balance for b in balances):
            issues.append(
                QualityIssue(
                    dataset=dataset,
                    code="below_minimum_threshold",
                    message=(
                        f"One or more cash balances are below the minimum threshold "
                        f"({minimum_balance:g})"
                    ),
                    dimension="consistency",
                    impact="Liquidity alerts may fire on incomplete cash context",
                )
            )

    if stale:
        issues.append(
            QualityIssue(
                dataset=dataset,
                code="stale_bank_balance",
                message=f"{stale} bank balances older than {_FRESHNESS_STALE_DAYS} days",
                dimension="freshness",
                count=stale,
                impact="Forecast may be marked degraded due to stale balances",
            )
        )

    if week_rows:
        indices = []
        for week in week_rows:
            idx = week.get("week_index")
            if idx is not None:
                try:
                    indices.append(int(idx))
                except (TypeError, ValueError):
                    pass
        if indices:
            expected = set(range(min(indices), max(indices) + 1))
            missing = sorted(expected - set(indices))
            if missing:
                issues.append(
                    QualityIssue(
                        dataset=dataset,
                        code="missing_week",
                        message=f"Forecast week grid missing week_index values {missing}",
                        dimension="completeness",
                        count=len(missing),
                        impact="Weekly forecast continuity is broken",
                    )
                )

        # Closing reconciliation: opening + sum(net_flow) ≈ last projected balance.
        opening = _as_float(
            (week_rows[0] or {}).get("opening_balance_gbp")
        ) if week_rows else None
        if opening is None and balances:
            opening = sum(balances)
        net_flows = [
            _as_float(w.get("net_flow_gbp"))
            for w in week_rows
            if _as_float(w.get("net_flow_gbp")) is not None
        ]
        closings = [
            _as_float(w.get("projected_balance_gbp"))
            for w in week_rows
            if _as_float(w.get("projected_balance_gbp")) is not None
        ]
        if opening is not None and net_flows and closings:
            expected_close = opening + sum(net_flows)  # type: ignore[arg-type]
            actual_close = closings[-1]
            if actual_close is not None and abs(expected_close - actual_close) > 1.0:
                issues.append(
                    QualityIssue(
                        dataset=dataset,
                        code="non_reconciling_closing_cash",
                        message=(
                            "Forecast closing cash does not reconcile to "
                            "opening + net flows"
                        ),
                        dimension="reconciliation",
                        impact="Forecast envelope may be inconsistent",
                    )
                )

    assessment = DatasetAssessment(
        dataset=dataset,
        rows=len(cash_rows) or len(week_rows),
        issues=issues,
    )
    assessment.dimension_scores = score_dimensions(issues, rows=max(rows, 1))
    assessment.score = blend_dimension_scores(assessment.dimension_scores)
    return assessment


# ---------------------------------------------------------------------------
# Envelope builders
# ---------------------------------------------------------------------------


def _issue_counts(assessments: Sequence[DatasetAssessment]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for assessment in assessments:
        counts: dict[str, Any] = {"rows": assessment.rows}
        for issue in assessment.issues:
            counts[issue.code] = issue.count
        out[assessment.dataset] = counts
    return out


def _issue_sample_refs(
    issue: QualityIssue,
    facts_by_dataset: dict[str, DatasetQualityFacts] | None,
) -> list[str]:
    if not facts_by_dataset:
        return []
    facts = facts_by_dataset.get(issue.dataset)
    if facts is None:
        return []
    return list(facts.sample_refs.get(issue.code) or [])


def _structured_warnings(
    issues: Sequence[QualityIssue],
    *,
    facts_by_dataset: dict[str, DatasetQualityFacts] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "dataset": issue.dataset,
            "issue": issue.message,
            "impact": issue.impact,
            "code": issue.code,
            "severity": issue.severity,
            "count": issue.count,
            "sample_refs": _issue_sample_refs(issue, facts_by_dataset),
        }
        for issue in issues
    ]


def _recommendation(
    status: DqStatus,
    issues: Sequence[QualityIssue],
) -> str:
    if status == "failed":
        return (
            "Block automated recommendations until critical data issues in the "
            "remediation queue are resolved."
        )
    cpi = next((i for i in issues if i.code == "missing_cpi_fields"), None)
    if cpi:
        return (
            "Proceed but reduce confidence for contract leakage findings where "
            "CPI uplift metadata is missing."
        )
    if status == "passed_with_warnings":
        return "Proceed with caution; review data-quality warnings alongside agent outputs."
    return "Proceed; no material data-quality blockers detected."


def _remediation_queue(
    issues: Sequence[QualityIssue],
    *,
    facts_by_dataset: dict[str, DatasetQualityFacts] | None = None,
) -> list[dict[str, Any]]:
    ordered = sorted(
        issues,
        key=lambda i: (0 if i.severity == "critical" else 1, -i.count, i.dataset, i.code),
    )
    return [
        {
            "dataset": issue.dataset,
            "code": issue.code,
            "issue": issue.message,
            "severity": issue.severity,
            "count": issue.count,
            "impact": issue.impact,
            "sample_refs": _issue_sample_refs(issue, facts_by_dataset),
            "suggested_action": f"Remediate {issue.code} on {issue.dataset}",
        }
        for issue in ordered
    ]


def _disabled_use_cases(issues: Sequence[QualityIssue]) -> list[str]:
    disabled: list[str] = []
    seen: set[str] = set()
    for issue in issues:
        for agent_id in issue.disables:
            if agent_id not in seen:
                seen.add(agent_id)
                disabled.append(agent_id)
    return disabled


def _freshness_from_snapshot(context: AgentContext) -> tuple[float, list[QualityIssue]]:
    issues: list[QualityIssue] = []
    if context.snapshot_captured_at is None:
        return 1.0, issues
    lag_hours = (
        context.as_of - context.snapshot_captured_at
    ).total_seconds() / 3600.0
    if lag_hours <= _SNAPSHOT_LAG_HOURS:
        return 1.0, issues
    # Linear decay from 1.0 at 24h toward 0.0 at 120h.
    decay = max(0.0, 1.0 - (lag_hours - _SNAPSHOT_LAG_HOURS) / 96.0)
    issues.append(
        QualityIssue(
            dataset="cash_forecast",
            code="snapshot_lag",
            message=f"snapshot lag {lag_hours:.1f}h exceeds {_SNAPSHOT_LAG_HOURS:g}h threshold",
            dimension="freshness",
            impact="All specialist outputs should treat source data as potentially stale",
        )
    )
    return round(decay, 4), issues


_DATASET_NAMES: tuple[DatasetName, ...] = (
    "accounts_receivable",
    "accounts_payable",
    "contracts",
    "cash_forecast",
)


def _row_columns(rows: Sequence[dict[str, Any]]) -> set[str]:
    return {
        str(column)
        for row in rows
        for column in row
    }


def _explicit_facts(
    context: AgentContext,
    dataset: DatasetName,
) -> DatasetQualityFacts | None:
    raw = context.data.get("data_quality_facts")
    if not isinstance(raw, dict):
        return None
    candidate = raw.get(dataset)
    if candidate is None:
        return None
    if isinstance(candidate, DatasetQualityFacts):
        return candidate
    if isinstance(candidate, dict):
        return DatasetQualityFacts.model_validate(candidate)
    return None


def _coverage_metadata(
    context: AgentContext,
    dataset: DatasetName,
) -> dict[str, Any]:
    """Optional declaration used by complete uploads before facts providers land."""

    raw = context.data.get("data_quality_coverage")
    if not isinstance(raw, dict):
        return {}
    value = raw.get(dataset)
    return dict(value) if isinstance(value, dict) else {}


def _coverage_item(
    *,
    context: AgentContext,
    dataset: DatasetName,
    assessment: DatasetAssessment | None,
    rows: list[dict[str, Any]],
    source_present: bool,
) -> DatasetCoverage:
    if assessment is None:
        return DatasetCoverage(
            dataset=dataset,
            state="not_assessed",
            source_present=source_present,
            row_count=0,
            columns_present=[],
            scan_mode="row_fallback",
            scan_complete=False,
        )

    metadata = _coverage_metadata(context, dataset)
    facts = _explicit_facts(context, dataset)
    if facts is None:
        raw_scan_mode = metadata.get("scan_mode", "row_fallback")
        allowed_modes = {"aggregate_sql", "streaming_upload", "row_fallback"}
        scan_mode: ScanMode = (
            raw_scan_mode if raw_scan_mode in allowed_modes else "row_fallback"
        )
        facts = facts_from_assessment(
            assessment,
            columns_present=_row_columns(rows),
            captured_at=context.snapshot_captured_at,
            scan_mode=scan_mode,
            scan_complete=bool(metadata.get("scan_complete", False)),
        )

    state = "assessed" if facts.scan_complete else "degraded"
    if dataset == "accounts_receivable" and assessment.rows == 0:
        state = "missing_required"

    return DatasetCoverage(
        dataset=dataset,
        state=state,
        source_present=source_present,
        row_count=facts.row_count,
        columns_present=sorted(facts.columns_present),
        scan_mode=facts.scan_mode,
        scan_complete=facts.scan_complete,
        captured_at=facts.captured_at,
        missing_required_columns=list(
            metadata.get("missing_required_columns") or []
        ),
        unsupported_columns=list(metadata.get("unsupported_columns") or []),
    )


def _build_phase36g_coverage(
    *,
    context: AgentContext,
    assessments: Sequence[DatasetAssessment],
    rows_by_dataset: dict[DatasetName, list[dict[str, Any]]],
    source_present: dict[DatasetName, bool],
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    by_dataset = {assessment.dataset: assessment for assessment in assessments}
    coverage: dict[str, dict[str, Any]] = {}
    states: dict[str, str] = {}

    for dataset in _DATASET_NAMES:
        item = _coverage_item(
            context=context,
            dataset=dataset,
            assessment=by_dataset.get(dataset),
            rows=rows_by_dataset.get(dataset, []),
            source_present=source_present.get(dataset, False),
        )

        coverage[dataset] = model_dump_json_safe(item)
        states[dataset] = item.state

    return coverage, states


def evaluate_data_quality(
    context: AgentContext,
    goal: DataQualityGoal,
) -> dict[str, Any]:
    invoice_present = "invoice_ar" in context.data
    invoice_rows = _coerce_rows(context.data.get("invoice_ar"))
    customer_rows = _coerce_rows(context.data.get("customer_master"))
    bill_present = "bill_ap" in context.data
    bill_rows = _coerce_rows(context.data.get("bill_ap"))
    payment_rows = _coerce_rows(context.data.get("payment_ap"))
    supplier_rows = _coerce_rows(context.data.get("supplier_master"))
    contract_present = "contract" in context.data
    contract_rows = _coerce_rows(context.data.get("contract"))
    cash_rows = _coerce_rows(context.data.get("cash_balance"))
    week_rows = list(goal.cash_forecast_weeks or [])
    if not week_rows:
        week_rows = _coerce_rows(context.data.get("cash_forecast"))
    cash_present = (
        "cash_balance" in context.data
        or "cash_forecast" in context.data
        or bool(goal.cash_forecast_weeks)
    )
    ar_facts = _explicit_facts(context, "accounts_receivable")
    ap_facts = _explicit_facts(context, "accounts_payable")
    facts_by_dataset = {
        facts.dataset: facts
        for facts in (ar_facts, ap_facts)
        if facts is not None
    }

    assessments: list[DatasetAssessment] = []
    assessments.append(
        assessment_from_facts(ar_facts)
        if ar_facts is not None
        else check_accounts_receivable(invoice_rows, customer_rows)
    )

    ap = (
        assessment_from_facts(ap_facts)
        if ap_facts is not None
        else check_accounts_payable(
            bill_rows,
            payment_rows,
            supplier_rows,
            dataset_present=bill_present,
        )
    )
    if ap is not None:
        assessments.append(ap)

    contracts = check_contracts(
        contract_rows,
        customer_rows,
        dataset_present=contract_present,
    )
    if contracts is not None:
        assessments.append(contracts)

    forecast = check_cash_forecast(
        cash_rows,
        week_rows,
        as_of=context.as_of,
        minimum_balance=goal.cash_minimum_balance_gbp,
        dataset_present=cash_present,
    )
    if forecast is not None:
        assessments.append(forecast)

    all_issues = [issue for a in assessments for issue in a.issues]
    freshness_override, lag_issues = _freshness_from_snapshot(context)
    all_issues.extend(lag_issues)

    # Apply snapshot freshness to every assessment's freshness score.
    for assessment in assessments:
        if any(issue.code == "empty_dataset" for issue in assessment.issues):
            assessment.dimension_scores = dict.fromkeys(_DIMENSION_WEIGHTS, 0.0)
            assessment.score = 0.0
            continue
        assessment.dimension_scores = score_dimensions(
            assessment.issues,
            rows=max(assessment.rows, 1),
            freshness_override=freshness_override,
        )
        assessment.score = blend_dimension_scores(assessment.dimension_scores)

    dimension_scores = aggregate_dimension_scores(assessments)
    if lag_issues:
        dimension_scores["freshness"] = round(
            min(dimension_scores.get("freshness", 1.0), freshness_override),
            4,
        )

    overall_score = blend_dimension_scores(dimension_scores)
    dataset_scores = {a.dataset: a.score for a in assessments}
    coverage, assessment_states = _build_phase36g_coverage(
        context=context,
        assessments=assessments,
        rows_by_dataset={
            "accounts_receivable": invoice_rows,
            "accounts_payable": [*bill_rows, *payment_rows],
            "contracts": contract_rows,
            "cash_forecast": [*cash_rows, *week_rows],
        },
        source_present={
            "accounts_receivable": invoice_present,
            "accounts_payable": bill_present,
            "contracts": contract_present,
            "cash_forecast": cash_present,
        },
    )
    score_breakdown = model_dump_json_safe(
        build_score_breakdown(dimension_scores)
    )

    ar_empty = any(
        issue.code == "empty_dataset" and issue.dataset == "accounts_receivable"
        for issue in all_issues
    )
    if overall_score < goal.pass_threshold or ar_empty:
        status: DqStatus = "failed"
    elif all_issues:
        status = "passed_with_warnings"
    else:
        status = "passed"

    warnings = _structured_warnings(
        all_issues,
        facts_by_dataset=facts_by_dataset,
    )
    recommendation = _recommendation(status, all_issues)
    remediation = (
        _remediation_queue(
            all_issues,
            facts_by_dataset=facts_by_dataset,
        )
        if status == "failed"
        or any(i.severity == "critical" for i in all_issues)
        else []
    )
    disabled = _disabled_use_cases(all_issues)
    exceptions = [w["issue"] for w in warnings]

    return {
        "agent_name": "data_quality_agent",
        "overall_score": overall_score,
        "status": status,
        "dataset_scores": dataset_scores,
        "dimension_scores": dimension_scores,
        "score_breakdown": score_breakdown,
        "coverage": coverage,
        "assessment_states": assessment_states,
        "requested_threshold": goal.pass_threshold,
        "effective_threshold": goal.pass_threshold,
        "scoring_version": "dq-v2",
        "facts_version": "dq-facts-v2",
        "issue_counts": _issue_counts(assessments),
        "warnings": warnings,
        "recommendation": recommendation,
        "remediation_queue": remediation,
        "disabled_use_cases": disabled,
        # Backward-compatible keys for orchestrator / dashboard.
        "data_quality_score": overall_score,
        "passed": status != "failed",
        "exceptions": exceptions,
        "checks": {
            **dataset_scores,
            "invoice_ar": dataset_scores.get("accounts_receivable"),
            "customer_master": 1.0 if customer_rows else 0.0,
            "cash_balance": dataset_scores.get("cash_forecast", 1.0),
        },
        "detection_phase": "36h_data_quality",
        "evaluated_at": datetime.now(UTC).isoformat(),
    }


class DataQualityAgent:
    """Deterministic data-quality gate for orchestrated working-capital runs."""

    @property
    def id(self) -> str:
        return DATA_QUALITY_AGENT_ID

    @property
    def version(self) -> str:
        return "2.2.0"

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return DATA_QUALITY_INPUTS

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return ()

    @property
    def goal_schema(self) -> JsonSchema:
        return DataQualityGoal.model_json_schema()

    @property
    def output_schema(self) -> JsonSchema:
        return {
            "type": "object",
            "required": [
                "data_quality_score",
                "passed",
                "exceptions",
                "overall_score",
                "status",
                "dataset_scores",
                "warnings",
                "recommendation",
                "score_breakdown",
                "coverage",
                "assessment_states",
            ],
            "properties": {
                "agent_name": {"type": "string"},
                "overall_score": {"type": "number"},
                "status": {
                    "type": "string",
                    "enum": ["passed", "passed_with_warnings", "failed"],
                },
                "dataset_scores": {"type": "object"},
                "dimension_scores": {"type": "object"},
                "score_breakdown": {"type": "object"},
                "coverage": {"type": "object"},
                "assessment_states": {"type": "object"},
                "requested_threshold": {"type": "number"},
                "effective_threshold": {"type": "number"},
                "scoring_version": {"type": "string"},
                "facts_version": {"type": "string"},
                "issue_counts": {"type": "object"},
                "warnings": {"type": "array"},
                "recommendation": {"type": "string"},
                "remediation_queue": {"type": "array"},
                "disabled_use_cases": {"type": "array"},
                "data_quality_score": {"type": "number"},
                "passed": {"type": "boolean"},
                "exceptions": {"type": "array", "items": {"type": "string"}},
                "checks": {"type": "object"},
            },
        }

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [ManualTrigger()]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = DataQualityGoal.model_validate(goal)
        output = evaluate_data_quality(context, spec)
        finished_at = datetime.now(UTC)
        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=AgentRunStatus.COMPLETED,
            started_at=started_at,
            finished_at=finished_at,
            goal=goal,
            output=output,
        )
