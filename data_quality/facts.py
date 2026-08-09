"""Facts-provider contract and conversion into deterministic assessments."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from cfo_agent.data_quality.models import (
    DatasetAssessment,
    DatasetName,
    DatasetQualityFacts,
    DimensionName,
    QualityIssue,
)
from cfo_agent.data_quality.scoring import (
    DIMENSION_WEIGHTS,
    blend_dimension_scores,
    score_dimensions,
)

# Kept local to avoid importing the agent composition root from this low-level package.
RECEIVABLES_AGENT_ID = "receivables-agent"
PAYABLES_AGENT_ID = "payables-agent"


class DataQualityFactsProvider(Protocol):
    """Composition-root boundary for complete database/upload quality scans."""

    def collect_ar_ap(
        self,
        *,
        as_of: datetime,
    ) -> dict[DatasetName, DatasetQualityFacts]:
        """Return complete AR/AP facts without materialising source ledgers."""


_AR_META: dict[str, tuple[DimensionName, str, str]] = {
    "missing_due_dates": (
        "completeness",
        "{count} AR invoices missing due dates",
        "Cash timing and ageing confidence reduced for affected invoices",
    ),
    "missing_customer_ids": (
        "master_data",
        "{count} AR invoices missing or unmatched customer IDs",
        "Customer-level receivables actions may be incomplete",
    ),
    "negative_balances": (
        "consistency",
        "{count} AR invoices with negative outstanding balances",
        "Balance-dependent metrics may be distorted",
    ),
    "invoice_date_after_due_date": (
        "consistency",
        "{count} AR invoices with issue date after due date",
        "Ageing and DSO calculations may be unreliable for affected rows",
    ),
    "duplicate_invoice_ids": (
        "consistency",
        "{count} duplicate AR invoice ID occurrences",
        "Duplicate invoices can inflate outstanding AR",
    ),
    "outstanding_gt_invoice": (
        "reconciliation",
        "{count} AR invoices where outstanding exceeds invoice total",
        "AR reconciliation risk for affected invoices",
    ),
    "missing_terms": (
        "completeness",
        "{count} AR invoices missing payment terms",
        "Terms-based overdue analysis less reliable",
    ),
}

_AP_META: dict[str, tuple[DimensionName, str, str]] = {
    "missing_supplier_ids": (
        "master_data",
        "{count} AP bills missing or unmatched supplier IDs",
        "Supplier-level payables actions may be incomplete",
    ),
    "payment_before_invoice_date": (
        "consistency",
        "{count} payments dated before the related bill issue date",
        "Payment timing analytics may be unreliable",
    ),
    "inconsistent_payment_days": (
        "consistency",
        "{count} AP bills where due date is inconsistent with payment terms",
        "DPO and early-pay detection may be distorted",
    ),
    "missing_terms": (
        "completeness",
        "{count} AP bills missing payment terms",
        "Terms-based payables recommendations less reliable",
    ),
    "duplicate_bill_ids": (
        "consistency",
        "{count} duplicate AP bill ID occurrences",
        "Duplicate bills can inflate outstanding AP",
    ),
}


def _issue_from_fact(
    *,
    facts: DatasetQualityFacts,
    code: str,
    count: int,
    meta: Mapping[str, tuple[DimensionName, str, str]],
) -> QualityIssue | None:
    definition = meta.get(code)
    if definition is None or count <= 0:
        return None
    dimension, template, impact = definition
    rate = count / max(facts.row_count, 1)
    severity = "warning"
    disables: tuple[str, ...] = ()
    if code == "missing_customer_ids":
        severity = "critical" if rate > 0.25 else "warning"
        disables = (RECEIVABLES_AGENT_ID,) if rate > 0.5 else ()
    elif code == "missing_supplier_ids":
        severity = "critical" if rate > 0.25 else "warning"
        disables = (PAYABLES_AGENT_ID,) if rate > 0.5 else ()
    return QualityIssue(
        dataset=facts.dataset,
        code=code,
        message=template.format(count=count),
        dimension=dimension,
        severity=severity,
        count=count,
        impact=impact,
        disables=disables,
    )


def assessment_from_facts(facts: DatasetQualityFacts) -> DatasetAssessment:
    """Convert complete aggregate facts into the legacy assessment interface."""

    if facts.dataset == "accounts_receivable" and facts.row_count == 0:
        issue = QualityIssue(
            dataset=facts.dataset,
            code="empty_dataset",
            message="Accounts receivable snapshot is empty",
            dimension="completeness",
            severity="critical",
            impact="Receivables analysis cannot run without open invoices",
            disables=(RECEIVABLES_AGENT_ID,),
        )
        return DatasetAssessment(
            dataset=facts.dataset,
            rows=0,
            issues=[issue],
            score=0.0,
            dimension_scores=dict.fromkeys(DIMENSION_WEIGHTS, 0.0),
        )

    meta = _AR_META if facts.dataset == "accounts_receivable" else _AP_META
    issues = [
        issue
        for code, count in facts.issue_counts.items()
        if (
            issue := _issue_from_fact(
                facts=facts,
                code=code,
                count=count,
                meta=meta,
            )
        )
        is not None
    ]
    dimension_scores = score_dimensions(
        issues,
        rows=max(facts.row_count, 1),
    )
    return DatasetAssessment(
        dataset=facts.dataset,
        rows=facts.row_count,
        issues=issues,
        score=blend_dimension_scores(dimension_scores),
        dimension_scores=dimension_scores,
    )
