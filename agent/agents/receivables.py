"""Receivables agent — deterministic AR triage with hybrid snapshot + tool drill-down."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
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
    RECEIVABLES_DAILY_OVERNIGHT_CRON,
    RECEIVABLES_HOURLY_BUSINESS_CRON,
)
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

RECEIVABLES_AGENT_ID = "receivables-agent"
RECEIVABLES_AGENT_VERSION = "1.0.0"

RECEIVABLES_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        description="Coarse open-AR window (outstanding > 0, top by balance).",
    ),
    AgentInputSpec(
        key="customer_master",
        source="customer_master",
        description="Customers with open AR in the coarse window.",
    ),
    AgentInputSpec(
        key="contract",
        source="contract",
        required=False,
        description="Active contracts as of the snapshot date.",
    ),
    AgentInputSpec(
        key="cash_balance",
        source="cash_balance",
        required=False,
        description="Latest balance per account on or before the snapshot date.",
    ),
)

RECEIVABLES_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="read_ar_ledger"),
    ToolBinding(tool_id="read_ar_payments"),
    ToolBinding(tool_id="read_ar_disputes"),
    ToolBinding(tool_id="read_contracts"),
    ToolBinding(tool_id="read_bank_balances"),
    ToolBinding(tool_id="get_credit_signal"),
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="write_opportunity"),
    ToolBinding(tool_id="queue_action_for_human"),
)

_RECEIVABLES_KPI_IDS: tuple[str, ...] = (
    "dso",
    "ageing_pct",
    "total_ar_outstanding_gbp",
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    RECEIVABLES_AGENT_ID: RECEIVABLES_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    RECEIVABLES_AGENT_ID: RECEIVABLES_TOOLS,
}

AgeingBucket = Literal["current", "1-30", "31-60", "61-90", "90+"]

ActionType = Literal[
    "dunning",
    "collections_escalation",
    "payment_plan",
    "dispute_resolution",
    "credit_review",
]

OpportunityCategory = Literal[
    "overdue_receivable",
    "public_sector_receivable",
    "credit_risk",
]

#: Default doer for collection actions (the approver is set by ApprovalPolicy).
_DEFAULT_OWNER_ROLE = "ar_lead"
#: Cumulative share of overdue balance the selected customer clusters must cover.
_TOP_N_COVERAGE_TARGET = 0.80
#: Hard cap on how many customer clusters become opportunities in one run.
_MAX_CLUSTERS = 10
#: Impact at/above which a cluster escalates rather than routine dunning.
_ESCALATION_THRESHOLD_GBP = 100_000.0
#: How strongly behavioural risk re-weights a cluster's ranking priority.
#: priority = outstanding * (1 + _BEHAVIOUR_RISK_WEIGHT * risk), risk ∈ [0, 1].
_BEHAVIOUR_RISK_WEIGHT = 0.5
#: avg_days_late at/above which behavioural lateness risk saturates to 1.0.
_DAYS_LATE_RISK_CAP = 60.0
#: Ranking uplift applied to clusters with an active (open) dispute.
_DISPUTE_RISK_WEIGHT = 0.5
#: Invoice-level status that signals a dispute even without a dispute-log row.
_DISPUTED_INVOICE_STATUS = "disputed"
#: How strongly deteriorating credit re-weights a cluster's ranking priority.
_CREDIT_RISK_WEIGHT = 0.4
#: Credit score (0-100) below which a customer is treated as high credit risk.
_CREDIT_SCORE_FLOOR = 50.0
#: Credit trend label that marks an actively deteriorating customer.
_CREDIT_TREND_DETERIORATING = "deteriorating"
#: Approval tier labels surfaced on queued review tasks.
_APPROVAL_TIER_AR_LEAD = "ar_lead"
_APPROVAL_TIER_CONTROLLER = "controller"
_APPROVAL_TIER_DUAL = "dual"
#: Time-to-realise horizons (days) per opportunity category.
_TIME_TO_REALISE_DAYS: dict[str, int] = {
    "overdue_receivable": 30,
    "public_sector_receivable": 90,
    "credit_risk": 45,
}
_DEFAULT_IMPACT_CURRENCY = "GBP"


class ReceivablesToolFailure(ToolExecutionError):
    """Tool failure annotated with the receivables tool that failed."""

    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(message)
        self.tool_id = tool_id


def _invoke_receivables_tool(
    runtime: Any,
    *,
    context: AgentContext,
    tool_id: str,
    input_payload: dict[str, Any],
) -> dict[str, Any]:
    """Invoke a registry tool and annotate failures with ``tool_id``."""
    try:
        result = runtime.invoke_tool(
            ToolInvocation(tool_id=tool_id, input=input_payload),
            run_id=context.run_id,
            agent_id=context.agent_id,
            as_of=context.as_of,
            snapshot_id=context.snapshot_id,
            allowed_tools=tuple(RECEIVABLES_TOOLS),
        )
        return result.output
    except ToolExecutionError as exc:
        raise ReceivablesToolFailure(tool_id, str(exc)) from exc


def _resolve_directory_owner(
    runtime: Any,
    *,
    role: str,
    segment: str | None,
):
    """Resolve a directory owner when the runtime engine is available."""
    engine = getattr(runtime, "engine", None)
    if engine is None:
        return None
    from cfo_agent.identity.resolver import resolve_owner

    return resolve_owner(engine, role=role, segment=segment)


def _resolve_owner_name(
    runtime: Any,
    *,
    role: str,
    segment: str | None,
) -> str | None:
    resolved = _resolve_directory_owner(runtime, role=role, segment=segment)
    return resolved.owner_name if resolved else None


def _resolve_owner_user_id(
    runtime: Any,
    *,
    role: str,
    segment: str | None,
) -> str | None:
    resolved = _resolve_directory_owner(runtime, role=role, segment=segment)
    return resolved.user_id if resolved else None


class ReceivablesGoal(BaseModel):
    """Typed goal for aged-receivables triage."""

    model_config = ConfigDict(frozen=True)

    segment: str | None = None
    ageing_bucket: AgeingBucket = "90+"
    min_outstanding_gbp: float = Field(default=10_000.0, ge=0)
    status: str | None = "open"


class ArFinding(BaseModel):
    """One aged-receivables finding returned by the agent."""

    model_config = ConfigDict(frozen=True)

    source_invoice_id: str
    customer_id: str
    customer_name: str | None = None
    segment: str | None = None
    outstanding_base_gbp: float
    ageing_bucket: str
    status: str | None = None
    provenance: str = "tool:read_ar_ledger"


def _coarse_segment_matches(
    invoices: list[dict[str, Any]],
    *,
    segment: str | None,
) -> int:
    if segment is None:
        return len(invoices)
    return sum(1 for row in invoices if row.get("segment") == segment)


def _build_tool_input(goal: ReceivablesGoal) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ageing_bucket": goal.ageing_bucket,
        "min_outstanding_gbp": goal.min_outstanding_gbp,
        "limit": 500,
    }
    if goal.segment is not None:
        payload["segment"] = goal.segment
    if goal.status is not None:
        payload["status"] = goal.status
    return payload


def _records_to_findings(records: list[dict[str, Any]]) -> list[ArFinding]:
    findings: list[ArFinding] = []
    for row in records:
        try:
            findings.append(ArFinding.model_validate(row))
        except Exception:
            raw_invoice_id = row.get("source_invoice_id")
            raw_customer_id = row.get("customer_id")

            invoice_id = str(raw_invoice_id) if raw_invoice_id is not None else ""
            customer_id = str(raw_customer_id) if raw_customer_id is not None else ""

            if not invoice_id or not customer_id:
                continue

            raw_base = row.get("outstanding_base_gbp")
            try:
                safe_base_gbp = float(raw_base) if raw_base is not None else 0.0
            except (ValueError, TypeError):
                continue

            findings.append(
                ArFinding(
                    source_invoice_id=invoice_id,
                    customer_id=customer_id,
                    customer_name=row.get("customer_name"),
                    segment=row.get("segment"),
                    outstanding_base_gbp=safe_base_gbp,
                    ageing_bucket=str(row.get("ageing_bucket") or ""),
                    status=row.get("status"),
                )
            )
    return findings


class CustomerCluster(BaseModel):
    """Overdue invoices for one customer, aggregated for ranking and action."""

    model_config = ConfigDict(frozen=True)

    customer_id: str
    customer_name: str | None = None
    segment: str | None = None
    findings: tuple[ArFinding, ...]
    outstanding_gbp: float
    invoice_count: int


class ClusterEnrichment(BaseModel):
    """Per-customer Reason-phase enrichment passed alongside a cluster."""

    model_config = ConfigDict(frozen=True)

    behaviour: dict[str, Any] | None = None
    dispute: dict[str, Any] | None = None
    credit: dict[str, Any] | None = None


def _cluster_findings_by_customer(findings: list[ArFinding]) -> list[CustomerCluster]:
    """Group findings by ``customer_id`` into aggregated clusters."""
    grouped: dict[str, list[ArFinding]] = {}
    for finding in findings:
        grouped.setdefault(finding.customer_id, []).append(finding)

    clusters: list[CustomerCluster] = []
    for customer_id, items in grouped.items():
        first = items[0]
        clusters.append(
            CustomerCluster(
                customer_id=customer_id,
                customer_name=first.customer_name,
                segment=first.segment,
                findings=tuple(items),
                outstanding_gbp=math.fsum(item.outstanding_base_gbp for item in items),
                invoice_count=len(items),
            )
        )
    return clusters


def _rank_and_select_clusters(
    clusters: list[CustomerCluster],
    *,
    priority_by_customer: dict[str, float] | None = None,
    coverage_target: float = _TOP_N_COVERAGE_TARGET,
    max_clusters: int = _MAX_CLUSTERS,
) -> list[CustomerCluster]:
    """Rank clusters and keep the vital few covering most of the balance.

    Ranking uses ``priority_by_customer`` when supplied (impact re-weighted by
    behavioural risk) and falls back to raw outstanding balance otherwise.
    Coverage is always measured against the outstanding balance so the selection
    still represents the majority of money at stake.
    """

    def priority(cluster: CustomerCluster) -> float:
        if priority_by_customer is not None:
            return priority_by_customer.get(cluster.customer_id, cluster.outstanding_gbp)
        return cluster.outstanding_gbp

    ranked = sorted(clusters, key=priority, reverse=True)
    if not ranked:
        return []

    total = math.fsum(cluster.outstanding_gbp for cluster in ranked)
    if total <= 0:
        return ranked[:max_clusters]

    selected: list[CustomerCluster] = []
    cumulative_parts: list[float] = []
    for cluster in ranked:
        selected.append(cluster)
        cumulative_parts.append(cluster.outstanding_gbp)
        cumulative = math.fsum(cumulative_parts)
        if len(selected) >= max_clusters:
            break
        if cumulative / total >= coverage_target:
            break
    return selected


def _behaviour_risk(behaviour: dict[str, Any] | None) -> float:
    """Map payment behaviour to a collection-risk score in ``[0, 1]``.

    Higher means the customer is paying later / less reliably than ideal, so the
    cluster deserves to rank above a same-size cluster with a clean history.
    Returns ``0.0`` (neutral) when no behavioural history is available.
    """
    if not isinstance(behaviour, dict):
        return 0.0
    signals: list[float] = []
    avg_days_late = behaviour.get("avg_days_late")
    if avg_days_late is not None and avg_days_late > 0:
        signals.append(min(1.0, float(avg_days_late) / _DAYS_LATE_RISK_CAP))
    on_time_rate = behaviour.get("on_time_rate")
    if on_time_rate is not None:
        signals.append(max(0.0, min(1.0, 1.0 - float(on_time_rate))))
    if not signals:
        return 0.0
    return round(sum(signals) / len(signals), 4)


def _credit_risk(credit_record: dict[str, Any] | None) -> float:
    """Map a credit signal to a risk score in ``[0, 1]``.

    Combines the trend label (``deteriorating`` → 1.0, ``watch`` → 0.5) with a
    low-score signal, taking the worse of the two. Returns ``0.0`` (neutral)
    when no credit signal is available.
    """
    if not isinstance(credit_record, dict):
        return 0.0
    trend = (credit_record.get("trend") or "").lower()
    trend_risk = {"deteriorating": 1.0, "watch": 0.5}.get(trend, 0.0)
    score = credit_record.get("score")
    score_risk = 0.0
    if score is not None:
        score_risk = max(0.0, min(1.0, (_CREDIT_SCORE_FLOOR - float(score)) / _CREDIT_SCORE_FLOOR))
    return round(max(trend_risk, score_risk), 4)


def _credit_is_deteriorating(credit_record: dict[str, Any] | None) -> bool:
    """True if the customer's credit warrants a ``credit_risk`` re-categorisation.

    Triggers on an explicit deteriorating trend or a credit score below the
    floor. The softer ``watch`` trend influences ranking but does not, on its
    own, re-categorise the opportunity.
    """
    if not isinstance(credit_record, dict):
        return False
    if credit_record.get("deteriorating"):
        return True
    trend = (credit_record.get("trend") or "").lower()
    if trend == _CREDIT_TREND_DETERIORATING:
        return True
    score = credit_record.get("score")
    return score is not None and float(score) < _CREDIT_SCORE_FLOOR


def _cluster_priority(
    cluster: CustomerCluster,
    behaviour: dict[str, Any] | None,
    *,
    dispute_active: bool = False,
    credit_record: dict[str, Any] | None = None,
) -> float:
    """Behaviour-, dispute- and credit-weighted ranking priority for a cluster."""
    risk = _behaviour_risk(behaviour)
    multiplier = 1.0 + _BEHAVIOUR_RISK_WEIGHT * risk
    if dispute_active:
        multiplier += _DISPUTE_RISK_WEIGHT
    multiplier += _CREDIT_RISK_WEIGHT * _credit_risk(credit_record)
    return cluster.outstanding_gbp * multiplier


def _cluster_has_active_dispute(
    cluster: CustomerCluster,
    dispute_record: dict[str, Any] | None,
) -> bool:
    """True if the customer has an open dispute case or a disputed invoice.

    Uses the authoritative ``dispute`` case log (open_dispute_count) and falls
    back to the invoice-level ``status == 'disputed'`` signal so routing works
    even when the dispute log is not populated.
    """
    if isinstance(dispute_record, dict) and dispute_record.get("open_dispute_count"):
        return True
    return any(
        (finding.status or "").lower() == _DISPUTED_INVOICE_STATUS
        for finding in cluster.findings
    )


def _is_public_sector(segment: str | None) -> bool:
    return bool(segment) and "public" in segment.lower()


def _resolve_category(
    cluster: CustomerCluster,
    *,
    credit_deteriorating: bool = False,
) -> OpportunityCategory:
    if _is_public_sector(cluster.segment):
        return "public_sector_receivable"
    if credit_deteriorating:
        return "credit_risk"
    return "overdue_receivable"


def _decide_action_type(
    cluster: CustomerCluster,
    *,
    category: OpportunityCategory,
    dispute_active: bool = False,
    credit_deteriorating: bool = False,
) -> ActionType:
    """Deterministic action chooser driven by disputes, credit and balance.

    Precedence: an active dispute blocks collection (resolve first); then
    deteriorating credit triggers a credit review (spec: parallel ``credit_risk``
    routing); then public-sector / large-balance collection rules apply.
    """
    if dispute_active:
        return "dispute_resolution"
    if category == "credit_risk" or credit_deteriorating:
        return "credit_review"
    if category == "public_sector_receivable":
        return "dunning"
    if cluster.outstanding_gbp >= _ESCALATION_THRESHOLD_GBP:
        return "collections_escalation"
    return "dunning"


def _estimate_collection_likelihood(
    cluster: CustomerCluster,
    *,
    contract_backed_ids: set[str],
    behaviour: dict[str, Any] | None = None,
    credit_record: dict[str, Any] | None = None,
) -> float:
    """Estimate collection likelihood from behaviour, contract backing and credit.

    Starts neutral at 0.5 and adjusts for observed on-time rate and lateness;
    contract backing adds a modest uplift, deteriorating credit a penalty. With
    no enrichment the result depends only on contract backing (Phase 16 compat).
    """
    likelihood = 0.5
    if cluster.customer_id in contract_backed_ids:
        likelihood += 0.10
    if isinstance(behaviour, dict):
        on_time_rate = behaviour.get("on_time_rate")
        if on_time_rate is not None:
            likelihood += 0.30 * (float(on_time_rate) - 0.5)
        avg_days_late = behaviour.get("avg_days_late")
        if avg_days_late is not None and avg_days_late > 0:
            likelihood -= min(1.0, float(avg_days_late) / 90.0) * 0.20
    likelihood -= 0.20 * _credit_risk(credit_record)
    return round(max(0.05, min(0.98, likelihood)), 4)


def _build_confidence_features(
    *,
    summary: dict[str, Any],
    findings: list[ArFinding],
    evidence_count: int,
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
    behaviour: dict[str, Any] | None = None,
    dispute_record: dict[str, Any] | None = None,
    credit_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    finding_count = len(findings)
    with_name = sum(1 for finding in findings if finding.customer_name)
    features: dict[str, Any] = {
        "finding_count": finding_count,
        "drill_down_count": summary.get("drill_down_count", 0),
        "coarse_segment_matches": summary.get("coarse_segment_matches", 0),
        "coarse_invoice_count": summary.get("coarse_invoice_count", 0),
        "evidence_count": evidence_count,
        "findings_with_customer_name_pct": (
            with_name / finding_count if finding_count else 0.0
        ),
        "snapshot_lag_hours": float(summary.get("snapshot_lag_hours", 0.0)),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": 0.95,
        "as_of": as_of.isoformat(),
    }
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
        if historical_pattern_meta.get("prior_run_count") is not None:
            features["prior_run_count"] = historical_pattern_meta["prior_run_count"]
    _merge_kpi_features(features, summary.get("kpis"))
    _merge_context_features(features, summary.get("context"))
    _merge_behaviour_features(features, behaviour)
    _merge_dispute_features(features, dispute_record)
    _merge_credit_features(features, credit_record)
    return features


def _merge_kpi_features(features: dict[str, Any], kpis: Any) -> None:
    if not isinstance(kpis, dict):
        return
    for kpi_id, feature_key in (
        ("dso", "dso_days"),
        ("ageing_pct", "ageing_pct"),
        ("total_ar_outstanding_gbp", "total_ar_outstanding_gbp"),
    ):
        if kpi_id in kpis:
            features[feature_key] = kpis[kpi_id]


def _merge_context_features(features: dict[str, Any], context_signals: Any) -> None:
    if not isinstance(context_signals, dict):
        return
    for key in ("contract_coverage_pct", "liquidity_cover_ratio"):
        if context_signals.get(key) is not None:
            features[key] = context_signals[key]


def _merge_behaviour_features(features: dict[str, Any], behaviour: Any) -> None:
    """Record per-customer payment-behaviour signals for calibration/observability."""
    if not isinstance(behaviour, dict):
        return
    if behaviour.get("on_time_rate") is not None:
        features["customer_on_time_rate"] = behaviour["on_time_rate"]
    if behaviour.get("avg_days_late") is not None:
        features["customer_avg_days_late"] = behaviour["avg_days_late"]
    if behaviour.get("payments_count"):
        features["customer_payments_count"] = behaviour["payments_count"]


def _merge_dispute_features(features: dict[str, Any], dispute_record: Any) -> None:
    """Record per-customer open-dispute signals for calibration/observability."""
    if not isinstance(dispute_record, dict):
        return
    open_count = dispute_record.get("open_dispute_count")
    if open_count is not None:
        features["open_dispute_count"] = open_count


def _merge_credit_features(features: dict[str, Any], credit_record: Any) -> None:
    """Record per-customer credit-signal values for calibration/observability."""
    if not isinstance(credit_record, dict):
        return
    if credit_record.get("score") is not None:
        features["customer_credit_score"] = credit_record["score"]
    if credit_record.get("deteriorating") is not None:
        features["customer_credit_deteriorating"] = bool(
            credit_record["deteriorating"]
        )


def _score_run(
    runtime: Any,
    *,
    context: AgentContext,
    goal: ReceivablesGoal,
    summary: dict[str, Any],
    findings: list[ArFinding],
    evidence_ids: list[str],
    confidence_policy: ConfidencePolicy,
    behaviour: dict[str, Any] | None = None,
    dispute_record: dict[str, Any] | None = None,
    credit_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke the confidence engine and persist feature values for the run."""
    from cfo_agent.memory.record import lookup_historical_pattern_support

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    return _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_confidence_features(
                summary=summary,
                findings=findings,
                evidence_count=len(evidence_ids),
                as_of=context.as_of,
                historical_pattern_support=pattern_support,
                historical_pattern_meta=pattern_meta,
                behaviour=behaviour,
                dispute_record=dispute_record,
                credit_record=credit_record,
            ),
            "weights": {
                "factor_weights": confidence_policy.factor_weights.as_dict(),
                "rollup_weights": confidence_policy.rollup_weights.as_dict(),
            },
        },
    )


_ACTION_VERB: dict[str, str] = {
    "dunning": "Issue dunning reminders to",
    "collections_escalation": "Escalate collections for",
    "payment_plan": "Propose a payment plan to",
    "dispute_resolution": "Resolve open disputes with",
    "credit_review": "Trigger a credit review for",
}


def _dispute_recommendation_suffix(dispute_record: dict[str, Any] | None) -> str:
    """Recommendation text appended for dispute-resolution opportunities."""
    open_count = (dispute_record or {}).get("open_dispute_count")
    if not open_count:
        return " Invoice flagged as disputed; resolve before collecting."
    reasons = (dispute_record or {}).get("reasons") or []
    reason_suffix = f" ({', '.join(reasons)})." if reasons else "."
    return (
        f" {open_count} open dispute(s) must be resolved before"
        f" collection{reason_suffix}"
    )


def _credit_recommendation_suffix(credit_record: dict[str, Any] | None) -> str:
    """Recommendation text appended for credit-review opportunities."""
    band = (credit_record or {}).get("score_band")
    score = (credit_record or {}).get("score")
    trend = (credit_record or {}).get("trend")
    detail = ", ".join(
        part
        for part in (
            f"band {band}" if band else "",
            f"score {score:.0f}" if isinstance(score, (int, float)) else "",
            f"trend {trend}" if trend else "",
        )
        if part
    )
    if detail:
        return f" Credit deteriorating ({detail}); review exposure before extending terms."
    return " Credit deteriorating; review exposure before extending terms."


def _build_cluster_opportunity_payload(
    cluster: CustomerCluster,
    *,
    goal: ReceivablesGoal,
    summary: dict[str, Any],
    confidence: float,
    collection_likelihood: float,
    category: OpportunityCategory,
    action_type: ActionType,
    time_to_realise_days: int,
    owner_role: str,
    owner_name: str | None = None,
    owner_user_id: str | None = None,
    currency: str,
    dispute_record: dict[str, Any] | None = None,
    credit_record: dict[str, Any] | None = None,
    data_stale: bool = False,
) -> dict[str, Any]:
    """Build the structured Opportunity payload for one customer cluster."""
    name = cluster.customer_name or cluster.customer_id
    impact = round(cluster.outstanding_gbp, 2)
    title = (
        f"Overdue AR — {name} "
        f"({cluster.invoice_count} invoice(s), {currency} {impact:,.0f})"
    )
    recommendation = (
        f"{_ACTION_VERB[action_type]} {name}: {cluster.invoice_count} open "
        f"invoice(s) totalling {currency} {impact:,.0f} in the "
        f"{goal.ageing_bucket} ageing bucket."
    )
    tags = ["receivables", goal.ageing_bucket, category, action_type]
    if cluster.segment:
        tags.append(cluster.segment.lower())
    if cluster.customer_id in set(
        (summary.get("context") or {}).get("contract_backed_customer_ids", [])
    ):
        tags.append("contract-backed")

    if action_type == "dispute_resolution":
        tags.append("disputed")
        recommendation += _dispute_recommendation_suffix(dispute_record)

    if category == "credit_risk":
        tags.append("credit-risk")
    if action_type == "credit_review":
        recommendation += _credit_recommendation_suffix(credit_record)

    if data_stale:
        tags.append("data-stale")
        recommendation += (
            " Snapshot data is stale (>24h); treat confidence and impact as provisional."
        )

    context_signals = summary.get("context")
    if isinstance(context_signals, dict):
        cover_ratio = context_signals.get("liquidity_cover_ratio")
        if cover_ratio is not None:
            recommendation += (
                f" Group liquidity covers total exposure {cover_ratio:.1f}x."
            )

    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": impact,
        "confidence": confidence,
        "segment": cluster.segment or goal.segment,
        "tags": tags,
        "category": category,
        "customer_id": cluster.customer_id,
        "impact_currency": currency,
        "time_to_realise_days": time_to_realise_days,
        "collection_likelihood": collection_likelihood,
        "recommended_action": {
            "action_type": action_type,
            "owner_role": owner_role,
            "owner_name": owner_name,
            "owner_user_id": owner_user_id,
            "summary": recommendation,
        },
    }


def _build_kpi_input(*, kpi_id: str, goal: ReceivablesGoal) -> dict[str, Any]:
    payload: dict[str, Any] = {"kpi_id": kpi_id}
    if goal.segment is not None:
        payload["segment"] = goal.segment
    if kpi_id == "ageing_pct":
        payload["ageing_bucket"] = goal.ageing_bucket
    return payload


def _collect_kpis(
    runtime: Any,
    *,
    context: AgentContext,
    goal: ReceivablesGoal,
) -> dict[str, dict[str, Any]]:
    """Compute segment-aware KPIs for the Reason phase."""
    kpis: dict[str, dict[str, Any]] = {}
    for kpi_id in _RECEIVABLES_KPI_IDS:
        kpis[kpi_id] = _invoke_receivables_tool(
            runtime,
            context=context,
            tool_id="get_kpi",
            input_payload=_build_kpi_input(kpi_id=kpi_id, goal=goal),
        )
    return kpis


def _collect_context_signals(
    runtime: Any,
    *,
    context: AgentContext,
    findings: list[ArFinding],
    total_outstanding: float,
) -> dict[str, Any]:
    """Reason-phase enrichment: contract backing + treasury liquidity context.

    Drills into ``read_contracts`` and ``read_bank_balances`` so the agent can
    corroborate AR findings against active customer contracts and frame the
    collection ask against available liquidity.
    """
    customer_ids = {finding.customer_id for finding in findings if finding.customer_id}

    contracts_output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="read_contracts",
        input_payload={
            "party_type": "customer",
            "active_as_of": context.as_of.isoformat(),
            "limit": 500,
        },
    )
    contract_records = contracts_output.get("records", [])
    contracted_parties = {
        record.get("party_id")
        for record in contract_records
        if record.get("party_id")
    }
    backed_customer_ids = sorted(customer_ids & contracted_parties)
    distinct_customer_count = len(customer_ids)
    contract_backed_customer_count = len(backed_customer_ids)
    contract_coverage_pct = (
        contract_backed_customer_count / distinct_customer_count
        if distinct_customer_count
        else 0.0
    )

    bank_output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="read_bank_balances",
        input_payload={"limit": 500},
    )
    bank_records = bank_output.get("records", [])
    total_available_liquidity_gbp = sum(
        float(record.get("available_balance") or 0.0) for record in bank_records
    )
    liquidity_cover_ratio = (
        round(total_available_liquidity_gbp / total_outstanding, 4)
        if total_outstanding > 0
        else None
    )

    return {
        "distinct_customer_count": distinct_customer_count,
        "contract_backed_customer_count": contract_backed_customer_count,
        "contract_backed_customer_ids": backed_customer_ids,
        "contract_coverage_pct": round(contract_coverage_pct, 4),
        "bank_account_count": len(bank_records),
        "total_available_liquidity_gbp": round(total_available_liquidity_gbp, 2),
        "liquidity_cover_ratio": liquidity_cover_ratio,
    }


def _target_customer_ids(findings: list[ArFinding]) -> list[str]:
    """Distinct customer IDs from the active drill-down findings."""
    return sorted({finding.customer_id for finding in findings if finding.customer_id})


def _enrichment_tool_input(customer_ids: list[str]) -> dict[str, Any]:
    """Build a read-tool payload scoped to the run's finding population."""
    if not customer_ids:
        return {"limit": 1}
    return {
        "customer_ids": customer_ids,
        "limit": len(customer_ids),
    }


def _collect_payment_behaviour(
    runtime: Any,
    *,
    context: AgentContext,
    customer_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Reason-phase enrichment: prior AR payment behaviour keyed by customer.

    Returns a ``{customer_id: behaviour_record}`` map (avg days late, on-time
    rate, totals). Scoped to ``customer_ids`` from the drill-down findings so
    enrichment is not silently truncated by a global portfolio scan limit.
    """
    if not customer_ids:
        return {}
    output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="read_ar_payments",
        input_payload=_enrichment_tool_input(customer_ids),
    )
    records = output.get("records", [])
    return {
        str(record["customer_id"]): record
        for record in records
        if record.get("customer_id")
    }


def _collect_disputes(
    runtime: Any,
    *,
    context: AgentContext,
    customer_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Reason-phase enrichment: open AR disputes keyed by customer.

    Returns ``{customer_id: dispute_record}`` (open count, disputed balance,
    reasons). Scoped to ``customer_ids`` from the drill-down findings so open
    disputes are not missed outside a global scan limit.
    """
    if not customer_ids:
        return {}
    output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="read_ar_disputes",
        input_payload=_enrichment_tool_input(customer_ids),
    )
    records = output.get("records", [])
    return {
        str(record["customer_id"]): record
        for record in records
        if record.get("customer_id")
    }


def _collect_credit_signals(
    runtime: Any,
    *,
    context: AgentContext,
    customer_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Reason-phase enrichment: latest external credit signal keyed by customer.

    Returns ``{customer_id: credit_record}`` (score band, score, trend,
    deteriorating flag). Scoped to ``customer_ids`` from the drill-down findings
    so credit risk is evaluated for every customer in the run scope.
    """
    if not customer_ids:
        return {}
    output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="get_credit_signal",
        input_payload=_enrichment_tool_input(customer_ids),
    )
    records = output.get("records", [])
    return {
        str(record["customer_id"]): record
        for record in records
        if record.get("customer_id")
    }


def _emit_findings(
    runtime: Any,
    *,
    context: AgentContext,
    goal: ReceivablesGoal,
    findings: list[ArFinding],
    summary: dict[str, Any],
    kpis: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], dict[str, str]]:
    """Persist drill-down results as an evidence subgraph for the run.

    Returns ``(all_evidence_ids, shared_evidence_ids, record_id_by_invoice)``.
    ``shared_evidence_ids`` (query-result parent + KPI nodes) are linked to every
    customer cluster; ``record_id_by_invoice`` maps each invoice to its record node
    so a cluster only links the evidence it is actually built on.
    """
    query_output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="emit_evidence",
        input_payload={
            "kind": "query_result",
            "source_tool_id": "read_ar_ledger",
            "payload": {
                "goal": goal.model_dump(),
                "summary": summary,
            },
        },
    )
    evidence_ids = [query_output["evidence_id"]]
    parent_id = evidence_ids[0]

    for kpi_id, kpi_output in kpis.items():
        kpi_evidence = _invoke_receivables_tool(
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

    shared_evidence_ids = list(evidence_ids)
    record_id_by_invoice: dict[str, str] = {}

    for finding in findings:
        record_evidence = _invoke_receivables_tool(
            runtime,
            context=context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_ar_ledger",
                "parent_evidence_id": parent_id,
                "payload": finding.model_dump(),
            },
        )
        record_evidence_id = record_evidence["evidence_id"]
        evidence_ids.append(record_evidence_id)
        record_id_by_invoice[finding.source_invoice_id] = record_evidence_id

    return evidence_ids, shared_evidence_ids, record_id_by_invoice


def _write_cluster_opportunity(
    runtime: Any,
    *,
    context: AgentContext,
    opportunity_payload: dict[str, Any],
    evidence_ids: list[str],
    approval_policy: ApprovalPolicy,
    force_status: str | None = None,
) -> dict[str, Any]:
    """File one cluster recommendation linked to its evidence subset."""
    input_payload: dict[str, Any] = {
        "opportunity": opportunity_payload,
        "evidence_ids": evidence_ids,
        "min_confidence_auto": approval_policy.min_confidence_auto,
        "min_cash_impact_gbp": approval_policy.min_impact_threshold,
    }
    if force_status is not None:
        input_payload["force_status"] = force_status
    return _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="write_opportunity",
        input_payload=input_payload,
    )


def _tier_routing_threshold(
    approval_policy: ApprovalPolicy,
    role: str,
    default: float,
) -> float:
    """Read an impact floor from ``tier_routing_thresholds`` with a fallback."""
    return float(approval_policy.tier_routing_thresholds.get(role, default))


def _resolve_approval_routing(
    impact_gbp: float,
    *,
    approval_policy: ApprovalPolicy,
) -> tuple[str, tuple[str, ...]]:
    """Map cluster impact to an approval tier and one or more queue owners.

    Receivables interprets ``tier_routing_thresholds`` as impact floors:
    - below ``controller`` → AR Lead
    - ``controller`` ≤ impact < ``cfo`` → Controller
    - impact ≥ ``cfo`` → CFO + Controller (dual review tasks)
    """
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
    return _APPROVAL_TIER_AR_LEAD, ("ar_lead",)


def _queue_cluster_review(
    runtime: Any,
    *,
    context: AgentContext,
    goal: ReceivablesGoal,
    cluster: CustomerCluster,
    opportunity_payload: dict[str, Any],
    opportunity_output: dict[str, Any],
    approval_policy: ApprovalPolicy,
) -> dict[str, Any] | None:
    """Queue human review task(s) for a cluster opportunity that requires approval."""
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
        "customer_id": cluster.customer_id,
        "invoice_count": cluster.invoice_count,
        "category": opportunity_payload["category"],
        "action_type": recommended_action["action_type"],
        "owner_role": recommended_action["owner_role"],
        "segment": cluster.segment or goal.segment,
        "ageing_bucket": goal.ageing_bucket,
        "approval_tier": approval_tier,
        "approval_owners": list(owners),
    }

    queue_reviews: list[dict[str, Any]] = []
    for owner in owners:
        approver = _resolve_directory_owner(
            runtime,
            role=owner,
            segment=cluster.segment or goal.segment,
        )
        queue_output = _invoke_receivables_tool(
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
    goal: ReceivablesGoal,
    cluster: CustomerCluster,
    summary: dict[str, Any],
    shared_evidence_ids: list[str],
    record_id_by_invoice: dict[str, str],
    contract_backed_ids: set[str],
    enrichment: ClusterEnrichment,
    currency: str,
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    """Score, file and (if needed) queue one customer cluster as an Opportunity."""
    behaviour = enrichment.behaviour
    dispute_record = enrichment.dispute
    credit_record = enrichment.credit
    cluster_evidence_ids = list(shared_evidence_ids) + [
        record_id_by_invoice[finding.source_invoice_id]
        for finding in cluster.findings
        if finding.source_invoice_id in record_id_by_invoice
    ]

    confidence_output = _score_run(
        runtime,
        context=context,
        goal=goal,
        summary=summary,
        findings=list(cluster.findings),
        evidence_ids=cluster_evidence_ids,
        confidence_policy=confidence_policy,
        behaviour=behaviour,
        dispute_record=dispute_record,
        credit_record=credit_record,
    )
    confidence = confidence_output["confidence"]

    dispute_active = _cluster_has_active_dispute(cluster, dispute_record)
    credit_deteriorating = _credit_is_deteriorating(credit_record)
    category = _resolve_category(cluster, credit_deteriorating=credit_deteriorating)
    action_type = _decide_action_type(
        cluster,
        category=category,
        dispute_active=dispute_active,
        credit_deteriorating=credit_deteriorating,
    )
    time_to_realise_days = _TIME_TO_REALISE_DAYS[category]
    collection_likelihood = _estimate_collection_likelihood(
        cluster,
        contract_backed_ids=contract_backed_ids,
        behaviour=behaviour,
        credit_record=credit_record,
    )

    opportunity_payload = _build_cluster_opportunity_payload(
        cluster,
        goal=goal,
        summary=summary,
        confidence=confidence,
        collection_likelihood=collection_likelihood,
        category=category,
        action_type=action_type,
        time_to_realise_days=time_to_realise_days,
        owner_role=_DEFAULT_OWNER_ROLE,
        owner_name=_resolve_owner_name(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=cluster.segment or goal.segment,
        ),
        owner_user_id=_resolve_owner_user_id(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=cluster.segment or goal.segment,
        ),
        currency=currency,
        dispute_record=dispute_record,
        credit_record=credit_record,
        data_stale=bool(summary.get("data_stale")),
    )

    # Phase 38f: external AR actions (reminder / invoice) cannot auto-approve.
    from cfo_agent.governance.gate import (
        as_decision_dict,
        check_action,
        decision_blocks_auto_execute,
        map_receivables_action_type,
    )

    policy_action = map_receivables_action_type(action_type)
    governance_decision = None
    force_status: str | None = None
    if policy_action is not None:
        engine = getattr(runtime, "engine", None)
        governance_decision = check_action(
            engine,
            action_requested=policy_action,
            actor=context.agent_id or RECEIVABLES_AGENT_ID,
            customer=cluster.customer_id,
            channel="email",
            amount_gbp=float(opportunity_payload["estimated_cash_impact_gbp"]),
            segment=cluster.segment or goal.segment,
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

    record: dict[str, Any] = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "customer_id": cluster.customer_id,
        "category": category,
        "impact_amount": opportunity_payload["estimated_cash_impact_gbp"],
        "impact_currency": currency,
        "time_to_realise_days": time_to_realise_days,
        "confidence": confidence,
        "confidence_score_id": confidence_output["score_id"],
        "collection_likelihood": collection_likelihood,
        "recommended_action": opportunity_payload["recommended_action"],
        "evidence_ids": cluster_evidence_ids,
        "avg_days_late": (
            behaviour.get("avg_days_late") if isinstance(behaviour, dict) else None
        ),
        "on_time_rate": (
            behaviour.get("on_time_rate") if isinstance(behaviour, dict) else None
        ),
        "dispute_active": dispute_active,
        "open_dispute_count": (
            dispute_record.get("open_dispute_count")
            if isinstance(dispute_record, dict)
            else None
        ),
        "credit_deteriorating": credit_deteriorating,
        "credit_score": (
            credit_record.get("score") if isinstance(credit_record, dict) else None
        ),
        "credit_trend": (
            credit_record.get("trend") if isinstance(credit_record, dict) else None
        ),
        "data_stale": bool(summary.get("data_stale")),
        "snapshot_lag_hours": summary.get("snapshot_lag_hours"),
    }
    if governance_decision is not None:
        record["governance"] = as_decision_dict(governance_decision)

    if opportunity_output["status"] == "pending_approval":
        queue_output = _queue_cluster_review(
            runtime,
            context=context,
            goal=goal,
            cluster=cluster,
            opportunity_payload=opportunity_payload,
            opportunity_output=opportunity_output,
            approval_policy=approval_policy,
        )
        if queue_output is not None:
            record["queue_id"] = queue_output["queue_id"]
            record["queue_status"] = queue_output["status"]
            record["approval_tier"] = queue_output["approval_tier"]
            record["approval_owners"] = queue_output["approval_owners"]
            record["queue_reviews"] = queue_output["queue_reviews"]

    return record


def _finalize_diagnostic_run(
    runtime: Any,
    *,
    context: AgentContext,
    goal: dict[str, Any],
    spec: ReceivablesGoal,
    started_at: datetime,
    error: ToolExecutionError,
    snapshot_lag_hours: float,
    data_stale: bool,
    agent_id: str,
    agent_version: str,
) -> AgentRun:
    """Emit a diagnostic opportunity when the receivables pipeline cannot complete."""
    failed_tool_id = getattr(error, "tool_id", "receivables pipeline")
    recommendation = (
        f"Tool {failed_tool_id} failed after retries: {error}. "
        "Review snapshot freshness, data feeds, and tool availability before re-running."
    )
    if data_stale:
        recommendation += (
            f" Snapshot lag is {snapshot_lag_hours:.1f}h (>24h stale threshold)."
        )

    opportunity_output = _invoke_receivables_tool(
        runtime,
        context=context,
        tool_id="write_opportunity",
        input_payload={
            "opportunity": {
                "title": f"Receivables diagnostic — {failed_tool_id} failed",
                "recommendation": recommendation,
                "estimated_cash_impact_gbp": 0,
                "confidence": 0.0,
                "segment": spec.segment,
                "category": "diagnostic",
                "tags": ["diagnostic", "tool_failure", str(failed_tool_id)],
                "status": "error",
                "recommended_action": {
                    "action_type": "dunning",
                    "owner_role": _DEFAULT_OWNER_ROLE,
                    "owner_name": None,
                    "summary": "Investigate tool failure and re-run receivables triage.",
                },
            },
            "evidence_ids": [],
            "force_status": "error",
        },
    )

    diagnostic_record = {
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": "error",
        "category": "diagnostic",
        "customer_id": None,
        "impact_amount": 0,
        "impact_currency": _DEFAULT_IMPACT_CURRENCY,
        "failed_tool_id": failed_tool_id,
        "error_message": str(error),
        "data_stale": data_stale,
        "snapshot_lag_hours": snapshot_lag_hours,
    }
    summary = {
        "diagnostic": True,
        "failed_tool_id": failed_tool_id,
        "error_message": str(error),
        "snapshot_lag_hours": snapshot_lag_hours,
        "data_stale": data_stale,
        "opportunity_count": 1,
    }
    finished_at = datetime.now(UTC)
    return AgentRun(
        run_id=context.run_id,
        agent_id=agent_id,
        agent_version=agent_version,
        status=AgentRunStatus.COMPLETED,
        started_at=started_at,
        finished_at=finished_at,
        goal=goal,
        output={
            "summary": summary,
            "findings": [],
            "evidence_ids": [],
            "opportunities": [diagnostic_record],
            "opportunity_id": opportunity_output["opportunity_id"],
            "opportunity_status": "error",
        },
    )


class ReceivablesAgent:
    """Deterministic receivables agent using coarse snapshot triage + AR drill-down."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        """Attach the orchestrator so ``run`` can invoke registry tools."""
        self._runtime = runtime

    @property
    def id(self) -> str:
        return RECEIVABLES_AGENT_ID

    @property
    def version(self) -> str:
        return RECEIVABLES_AGENT_VERSION

    @property
    def inputs(self) -> list[AgentInputSpec]:
        return list(RECEIVABLES_INPUTS)

    @property
    def tools(self) -> list[ToolBinding]:
        return list(RECEIVABLES_TOOLS)

    @property
    def goal_schema(self) -> dict[str, Any]:
        return ReceivablesGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["summary", "findings"],
            "properties": {
                "summary": {
                    "type": "object",
                    "properties": {
                        "coarse_invoice_count": {"type": "integer"},
                        "coarse_segment_matches": {"type": "integer"},
                        "drill_down_count": {"type": "integer"},
                        "finding_count": {"type": "integer"},
                        "evidence_count": {"type": "integer"},
                        "total_outstanding_gbp": {"type": "number"},
                        "distinct_customer_count": {"type": "integer"},
                        "selected_customer_count": {"type": "integer"},
                        "opportunity_count": {"type": "integer"},
                        "payment_behaviour_customer_count": {"type": "integer"},
                        "open_dispute_customer_count": {"type": "integer"},
                        "credit_signal_customer_count": {"type": "integer"},
                        "deteriorating_credit_customer_count": {"type": "integer"},
                        "confidence": {"type": "number"},
                        "kpis": {
                            "type": "object",
                            "additionalProperties": {"type": "number"},
                        },
                    },
                },
                "findings": {
                    "type": "array",
                    "items": ArFinding.model_json_schema(),
                },
                "evidence_ids": {
                    "type": "array",
                    "items": {"type": "string", "format": "uuid"},
                },
                "opportunities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["opportunity_id", "status", "customer_id"],
                        "properties": {
                            "opportunity_id": {"type": "string", "format": "uuid"},
                            "status": {
                                "type": "string",
                                "enum": ["draft", "pending_approval", "approved"],
                            },
                            "customer_id": {"type": "string"},
                            "category": {
                                "type": "string",
                                "enum": [
                                    "overdue_receivable",
                                    "public_sector_receivable",
                                    "credit_risk",
                                ],
                            },
                            "impact_amount": {"type": "number"},
                            "impact_currency": {"type": "string"},
                            "time_to_realise_days": {"type": "integer"},
                            "confidence": {"type": "number"},
                            "confidence_score_id": {
                                "type": "string",
                                "format": "uuid",
                            },
                            "collection_likelihood": {"type": "number"},
                            "dispute_active": {"type": "boolean"},
                            "open_dispute_count": {"type": ["integer", "null"]},
                            "credit_deteriorating": {"type": "boolean"},
                            "credit_score": {"type": ["number", "null"]},
                            "credit_trend": {"type": ["string", "null"]},
                            "approval_tier": {"type": ["string", "null"]},
                            "approval_owners": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "queue_reviews": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["queue_id", "owner", "status"],
                                    "properties": {
                                        "queue_id": {"type": "string", "format": "uuid"},
                                        "owner": {"type": "string"},
                                        "status": {"type": "string"},
                                    },
                                },
                            },
                            "recommended_action": {
                                "type": "object",
                                "properties": {
                                    "action_type": {
                                        "type": "string",
                                        "enum": [
                                            "dunning",
                                            "collections_escalation",
                                            "payment_plan",
                                            "dispute_resolution",
                                            "credit_review",
                                        ],
                                    },
                                    "owner_role": {"type": "string"},
                                    "owner_name": {"type": ["string", "null"]},
                                },
                            },
                            "evidence_ids": {
                                "type": "array",
                                "items": {"type": "string", "format": "uuid"},
                            },
                            "queue_id": {"type": "string", "format": "uuid"},
                            "queue_status": {"type": "string"},
                        },
                    },
                },
                "opportunity_id": {"type": "string", "format": "uuid"},
                "opportunity_status": {
                    "type": "string",
                    "enum": ["draft", "pending_approval", "approved"],
                },
                "confidence_score_id": {"type": "string", "format": "uuid"},
                "queue_id": {"type": "string", "format": "uuid"},
                "queue_status": {
                    "type": "string",
                    "enum": ["queued", "assigned", "processing", "completed", "cancelled"],
                },
            },
        }

    @property
    def triggers(self) -> list[Trigger]:
        return [
            ManualTrigger(),
            CronTrigger(expression=RECEIVABLES_HOURLY_BUSINESS_CRON),
            CronTrigger(expression=RECEIVABLES_DAILY_OVERNIGHT_CRON),
            EventTrigger(event_type="invoice.status_changed"),
            EventTrigger(event_type="payment.received"),
            EventTrigger(event_type="dispute.created"),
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
        spec = ReceivablesGoal.model_validate(goal)

        if self._runtime is None:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error="ReceivablesAgent requires a bound AgentRuntime for tool drill-down",
            )

        snapshot_lag_hours = compute_snapshot_lag_hours(
            context.as_of,
            context.snapshot_captured_at,
        )
        data_stale = is_snapshot_stale(snapshot_lag_hours)

        try:
            return self._run_receivables_pipeline(
                spec=spec,
                context=context,
                goal=goal,
                started_at=started_at,
                snapshot_lag_hours=snapshot_lag_hours,
                data_stale=data_stale,
            )
        except ToolExecutionError as exc:
            return _finalize_diagnostic_run(
                self._runtime,
                context=context,
                goal=goal,
                spec=spec,
                started_at=started_at,
                error=exc,
                snapshot_lag_hours=snapshot_lag_hours,
                data_stale=data_stale,
                agent_id=self.id,
                agent_version=self.version,
            )

    def _run_receivables_pipeline(
        self,
        *,
        spec: ReceivablesGoal,
        context: AgentContext,
        goal: dict[str, Any],
        started_at: datetime,
        snapshot_lag_hours: float,
        data_stale: bool,
    ) -> AgentRun:
        coarse_invoices = list(context.data.get("invoice_ar", []))
        coarse_segment_matches = _coarse_segment_matches(
            coarse_invoices,
            segment=spec.segment,
        )

        drill_output = _invoke_receivables_tool(
            self._runtime,
            context=context,
            tool_id="read_ar_ledger",
            input_payload=_build_tool_input(spec),
        )
        drill_records = drill_output.get("records", [])
        findings = _records_to_findings(drill_records)
        total_outstanding = math.fsum(f.outstanding_base_gbp for f in findings)

        summary = {
            "coarse_invoice_count": len(coarse_invoices),
            "coarse_segment_matches": coarse_segment_matches,
            "drill_down_count": len(drill_records),
            "finding_count": len(findings),
            "total_outstanding_gbp": total_outstanding,
            "snapshot_lag_hours": round(snapshot_lag_hours, 4),
            "data_stale": data_stale,
        }
        kpi_outputs = _collect_kpis(
            self._runtime,
            context=context,
            goal=spec,
        )
        summary["kpis"] = {
            kpi_id: output["value"] for kpi_id, output in kpi_outputs.items()
        }
        context_signals = _collect_context_signals(
            self._runtime,
            context=context,
            findings=findings,
            total_outstanding=total_outstanding,
        )
        summary["context"] = context_signals

        target_customer_ids = _target_customer_ids(findings)

        behaviour_map = _collect_payment_behaviour(
            self._runtime,
            context=context,
            customer_ids=target_customer_ids,
        )
        summary["payment_behaviour_customer_count"] = len(behaviour_map)

        dispute_map = _collect_disputes(
            self._runtime,
            context=context,
            customer_ids=target_customer_ids,
        )
        summary["open_dispute_customer_count"] = len(dispute_map)

        credit_map = _collect_credit_signals(
            self._runtime,
            context=context,
            customer_ids=target_customer_ids,
        )
        summary["credit_signal_customer_count"] = len(credit_map)
        summary["deteriorating_credit_customer_count"] = sum(
            1 for record in credit_map.values() if _credit_is_deteriorating(record)
        )

        evidence_ids, shared_evidence_ids, record_id_by_invoice = _emit_findings(
            self._runtime,
            context=context,
            goal=spec,
            findings=findings,
            summary=summary,
            kpis=kpi_outputs,
        )
        summary["evidence_count"] = len(evidence_ids)

        clusters = _cluster_findings_by_customer(findings)
        priority_by_customer = {
            cluster.customer_id: _cluster_priority(
                cluster,
                behaviour_map.get(cluster.customer_id),
                dispute_active=_cluster_has_active_dispute(
                    cluster, dispute_map.get(cluster.customer_id)
                ),
                credit_record=credit_map.get(cluster.customer_id),
            )
            for cluster in clusters
        }
        selected_clusters = _rank_and_select_clusters(
            clusters, priority_by_customer=priority_by_customer
        )
        summary["distinct_customer_count"] = len(clusters)
        summary["selected_customer_count"] = len(selected_clusters)

        contract_backed_ids = set(
            context_signals.get("contract_backed_customer_ids", [])
        )
        currency = _DEFAULT_IMPACT_CURRENCY

        opportunities: list[dict[str, Any]] = []
        for cluster in selected_clusters:
            enrichment = ClusterEnrichment(
                behaviour=behaviour_map.get(cluster.customer_id),
                dispute=dispute_map.get(cluster.customer_id),
                credit=credit_map.get(cluster.customer_id),
            )
            opportunities.append(
                _process_cluster(
                    self._runtime,
                    context=context,
                    goal=spec,
                    cluster=cluster,
                    summary=summary,
                    shared_evidence_ids=shared_evidence_ids,
                    record_id_by_invoice=record_id_by_invoice,
                    contract_backed_ids=contract_backed_ids,
                    enrichment=enrichment,
                    currency=currency,
                    approval_policy=self.approval_policy,
                    confidence_policy=self.confidence_policy,
                )
            )

        summary["opportunity_count"] = len(opportunities)

        output: dict[str, Any] = {
            "summary": summary,
            "findings": [finding.model_dump() for finding in findings],
            "evidence_ids": evidence_ids,
            "opportunities": opportunities,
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

        finished_at = datetime.now(UTC)
        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=run_status,
            started_at=started_at,
            finished_at=finished_at,
            goal=goal,
            output=output,
        )
