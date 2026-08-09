"""Scenario Simulation Agent — deterministic working-capital what-if calculator.

Phases 35a–35f delivered the engine (metrics, levers, scenario range, pool
reconciliation, execution risks). Phase 35g wires the interactive surface:
``AgentRuntime.run_scenario_simulation``, ``POST /api/v1/scenarios/simulate``,
dashboard catalog card, and ``scenario-simulate`` CLI.

Design: docs/scenario-simulation-agent-design-v1.md. The engine is a deterministic
calculator on top of the Metrics/KPI service and the persisted opportunity pool;
it never invokes other agents.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

import config

from cfo_agent.agent.contract import (
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    ConfidencePolicy,
    ManualTrigger,
    ToolBinding,
    Trigger,
)
from cfo_agent.agent.snapshot_freshness import compute_snapshot_lag_hours
from cfo_agent.opportunity import load_opportunity_rows
from cfo_agent.orchestration.consolidate import (
    cash_impact_gbp,
    dedupe_key,
    is_actionable_opportunity,
)
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

logger = logging.getLogger(__name__)

SCENARIO_SIMULATION_AGENT_ID = "scenario-simulation-agent"
SCENARIO_SIMULATION_AGENT_VERSION = "1.0.0"

_DETECTION_PHASE = "35g_scenario_simulation"
_DEFAULT_CURRENCY = "GBP"
_DEFAULT_SCENARIO_NAME = "Management Case"
_DEFAULT_TIME_HORIZON_DAYS = 90
_MAX_TIME_HORIZON_DAYS = 365

# Canonical lever names, in the order they surface in ``impact_breakdown``.
_LEVER_NAMES: tuple[str, ...] = (
    "dso_reduction",
    "overdue_ar_recovery",
    "dpo_optimisation",
    "billing_leakage_recovery",
    "unbilled_revenue",
    "early_payment_stop",
)

# Metrics/KPI service ids consumed by the deterministic engine (35b).
_KPI_DSO = "dso"
_KPI_DPO = "dpo"
_KPI_TOTAL_AR = "total_ar_outstanding_gbp"
_KPI_TOTAL_AP = "total_ap_outstanding_gbp"
_KPI_AGEING_PCT = "ageing_pct"
_AGEING_BUCKET_CURRENT = "current"

# Floor the denominator of daily run-off derivations so a corrupt / degenerate
# sub-day average age cannot explode ``balance / age`` into an absurd figure.
# A non-positive age is treated as "no basis" and yields 0.0 instead.
_MIN_AGE_DAYS_FOR_RATE = 1.0

# Opportunity-pool categories mapped to their lever (design §8/§10). Kept disjoint
# so pool-derived levers never double-count each other.
_POOL_LEAKAGE_CATEGORIES = frozenset({"billing_leakage", "missed_uplift"})
_POOL_UNBILLED_CATEGORIES = frozenset({"unbilled_revenue"})
_POOL_EARLY_PAY_CATEGORIES = frozenset({"early_supplier_payment"})
# Categories a pool-derived lever can actually model (leakage / unbilled / early-pay).
# Anything else (e.g. overdue-receivable pool) is metric-authoritative and surfaces
# as an unmapped residual in the reconciliation block — never added on top.
_POOL_MAPPED_CATEGORIES = (
    _POOL_LEAKAGE_CATEGORIES | _POOL_UNBILLED_CATEGORIES | _POOL_EARLY_PAY_CATEGORIES
)
# Tolerance (GBP) for the "pool lever must not exceed available pool" guardrail so
# rounding noise doesn't trip a spurious warning.
_POOL_OVERDRAW_EPSILON = 0.01

# --- Phase 35f: execution risks + achievability guardrail (§11/§12) ---
# Achievability caps keyed by lever field name (config-backed, tunable).
_ACHIEVABLE_CAPS: dict[str, float] = dict(config.SCENARIO_ACHIEVABLE_CAPS)
_STRETCH_DAMPENED_MULTIPLIER = float(config.SCENARIO_STRETCH_DAMPENED_MULTIPLIER)
_LOW_COLLECTION_LIKELIHOOD = float(config.SCENARIO_LOW_COLLECTION_LIKELIHOOD)
# Any positive disputed-AR pool amount surfaces the dispute-delay risk.
_DISPUTE_RISK_THRESHOLD_GBP = 0.0
_STALE_SNAPSHOT_HOURS = 24.0

# Pool signals for deterministic execution-risk detection (§11).
_DISPUTE_CATEGORIES = frozenset({"dispute_resolution", "disputed_receivable"})
_DISPUTE_TAGS = frozenset({"dispute", "disputed", "dispute_resolution", "in_dispute"})
_CRITICAL_SUPPLIER_TAGS = frozenset({"critical_supplier", "critical-supplier"})
_OVERDUE_POOL_CATEGORIES = frozenset(
    {"overdue_receivable", "public_sector_receivable"}
)

# Scenario realisation multipliers (design §9): conservative / management / stretch.
# Tunable constants mirroring the cash-forecast agent's `_SCENARIO_*` pattern. The
# base (management) case reports the levers as given; conservative haircuts and the
# stretch upside frame the monetary ``confidence_range``. The stretch multiplier is
# dampened by the achievability guardrail in Phase 35f.
_REALISATION_CONSERVATIVE = 0.75
_REALISATION_MANAGEMENT = 1.00
_REALISATION_STRETCH = 1.25

# Number of KPIs the metrics snapshot resolves (drives the data-completeness feature
# fed to ``score_confidence``): DSO, DPO, total AR, total AP, current ageing pct.
_METRICS_KPI_COUNT = 5

SCENARIO_SIMULATION_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        required=False,
        description="Coarse AR ledger window; metrics resolved via get_kpi at run time.",
    ),
    AgentInputSpec(
        key="bill_ap",
        source="bill_ap",
        required=False,
        description="Coarse AP ledger window; metrics resolved via get_kpi at run time.",
    ),
)

# No ``write_opportunity``: the agent reads the pool and writes a scenario snapshot,
# it does not create pool opportunities. No orchestrator/child tools: never calls agents.
SCENARIO_SIMULATION_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="queue_action_for_human"),
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    SCENARIO_SIMULATION_AGENT_ID: SCENARIO_SIMULATION_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    SCENARIO_SIMULATION_AGENT_ID: SCENARIO_SIMULATION_TOOLS,
}


class ScenarioLevers(BaseModel):
    """The what-if lever vector (§6 of the design)."""

    model_config = ConfigDict(frozen=True)

    dso_reduction_days: float = Field(default=0.0, ge=0.0)
    dpo_optimisation_days: float = Field(default=0.0, ge=0.0)
    overdue_ar_recovery_percentage: float = Field(default=0.0, ge=0.0, le=1.0)
    billing_leakage_recovery_percentage: float = Field(default=0.0, ge=0.0, le=1.0)
    unbilled_revenue_invoice_percentage: float = Field(default=0.0, ge=0.0, le=1.0)
    early_payment_stop_percentage: float = Field(default=0.0, ge=0.0, le=1.0)
    time_horizon_days: int = Field(
        default=_DEFAULT_TIME_HORIZON_DAYS, ge=1, le=_MAX_TIME_HORIZON_DAYS
    )

    @field_validator(
        "overdue_ar_recovery_percentage",
        "billing_leakage_recovery_percentage",
        "unbilled_revenue_invoice_percentage",
        "early_payment_stop_percentage",
        mode="before",
    )
    @classmethod
    def _normalise_percentage(cls, value: Any) -> Any:
        """Accept operator-style whole percents (e.g. ``50`` → ``0.5``).

        Front-ends often submit percentages as whole numbers. Values in ``(1, 100]``
        are treated as percentage points and scaled to the fractional domain; values
        ``<= 1`` are already fractions (``1.0`` == 100%); values ``> 100`` fall
        through to the ``ge``/``le`` bounds and are rejected.
        """
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 1.0 < value <= 100.0:
                return value / 100.0
        return value


class ScenarioSimulationGoal(BaseModel):
    """Validated goal for a single simulation request."""

    model_config = ConfigDict(frozen=True)

    scenario_name: str = Field(default=_DEFAULT_SCENARIO_NAME)
    segment: str | None = None
    currency: str = Field(default=_DEFAULT_CURRENCY)
    levers: ScenarioLevers = Field(default_factory=ScenarioLevers)
    # Optional injection; when absent the agent loads the latest opportunity pool
    # from the store (35e). Kept generic here so the skeleton stays dependency-light.
    opportunity_pool: list[dict[str, Any]] | None = None
    parent_run_id: str | None = None


class ScenarioSimulationOutput(BaseModel):
    """Typed envelope emitted by the scenario simulation agent.

    Declared as a model so the output contract stays in lockstep with the fields
    the agent populates as the lever engine (35c), scenario range (35d), pool
    reconciliation (35e), and guardrails (35f) land.
    """

    model_config = ConfigDict(frozen=True)

    summary: dict[str, Any]
    scenario: dict[str, Any] = Field(default_factory=dict)
    assumptions: dict[str, Any] = Field(default_factory=dict)
    reconciliation: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class MetricsSnapshot:
    """Baseline working-capital metrics resolved from the Metrics/KPI service.

    ``dso``/``dpo`` are open-item average ages (not credit-sales / COGS ratios),
    so the engine derives average daily AR/AP run-off as ``balance / age`` rather
    than from revenue or COGS feeds the metrics service does not expose (design §8).
    """

    as_of: str
    dso_days: float
    dpo_days: float
    total_ar_gbp: float
    total_ap_gbp: float
    current_ar_pct: float
    warnings: tuple[str, ...] = ()

    @property
    def current_ar_gbp(self) -> float:
        return round(self.total_ar_gbp * self.current_ar_pct, 2)

    @property
    def overdue_ar_gbp(self) -> float:
        return round(self.total_ar_gbp * max(0.0, 1.0 - self.current_ar_pct), 2)

    @property
    def daily_ar_gbp(self) -> float:
        if self.dso_days <= 0:
            return 0.0
        return round(self.total_ar_gbp / max(self.dso_days, _MIN_AGE_DAYS_FOR_RATE), 2)

    @property
    def daily_ap_gbp(self) -> float:
        if self.dpo_days <= 0:
            return 0.0
        return round(self.total_ap_gbp / max(self.dpo_days, _MIN_AGE_DAYS_FOR_RATE), 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "dso_days": self.dso_days,
            "dpo_days": self.dpo_days,
            "total_ar_gbp": self.total_ar_gbp,
            "total_ap_gbp": self.total_ap_gbp,
            "current_ar_pct": self.current_ar_pct,
            "current_ar_gbp": self.current_ar_gbp,
            "overdue_ar_gbp": self.overdue_ar_gbp,
            "daily_ar_gbp": self.daily_ar_gbp,
            "daily_ap_gbp": self.daily_ap_gbp,
        }


class ScenarioToolFailure(Exception):
    """Raised when a bound tool invocation fails during a simulation."""

    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(f"{tool_id} failed: {message}")
        self.tool_id = tool_id


def _invoke_tool(
    runtime: Any,
    agent: "ScenarioSimulationAgent",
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
        raise ScenarioToolFailure(tool_id, str(exc)) from exc


def _read_kpi(
    runtime: Any,
    agent: "ScenarioSimulationAgent",
    context: AgentContext,
    *,
    kpi_id: str,
    segment: str | None = None,
    ageing_bucket: str | None = None,
) -> float | None:
    """Return a single KPI value, or ``None`` when the metric is unavailable."""
    payload: dict[str, Any] = {"kpi_id": kpi_id, "as_of": context.as_of.isoformat()}
    if segment is not None:
        payload["segment"] = segment
    if ageing_bucket is not None:
        payload["ageing_bucket"] = ageing_bucket
    try:
        output = _invoke_tool(
            runtime, agent, context, tool_id="get_kpi", input_payload=payload
        )
    except ScenarioToolFailure as exc:
        logger.warning("get_kpi(%s) unavailable: %s", kpi_id, exc)
        return None
    value = output.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _hydrate_metrics(
    runtime: Any,
    agent: "ScenarioSimulationAgent",
    context: AgentContext,
    *,
    segment: str | None,
) -> MetricsSnapshot:
    """Resolve the baseline metrics snapshot via ``get_kpi`` (no agent calls)."""
    warnings: list[str] = []

    def read(kpi_id: str, **kwargs: Any) -> float | None:
        value = _read_kpi(runtime, agent, context, kpi_id=kpi_id, **kwargs)
        if value is None:
            warnings.append(f"metric_unavailable:{kpi_id}")
        return value

    dso = read(_KPI_DSO, segment=segment)
    dpo = read(_KPI_DPO)
    total_ar = read(_KPI_TOTAL_AR, segment=segment)
    total_ap = read(_KPI_TOTAL_AP)
    current_pct = read(
        _KPI_AGEING_PCT, segment=segment, ageing_bucket=_AGEING_BUCKET_CURRENT
    )

    return MetricsSnapshot(
        as_of=context.as_of.isoformat(),
        dso_days=dso or 0.0,
        dpo_days=dpo or 0.0,
        total_ar_gbp=total_ar or 0.0,
        total_ap_gbp=total_ap or 0.0,
        current_ar_pct=current_pct if current_pct is not None else 0.0,
        warnings=tuple(warnings),
    )


def _coerce_ttr(value: Any) -> float | None:
    """Parse ``time_to_realise_days``; ``None`` when absent/unparseable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pool_impact_by_category(
    pool: list[dict[str, Any]],
    categories: frozenset[str],
    *,
    horizon_days: int,
) -> float:
    """Sum normalized pool impact for the given categories within the horizon.

    Opportunities whose ``time_to_realise_days`` exceeds ``horizon_days`` are
    excluded (they cannot land inside the simulation window). Missing horizons
    are treated as in-window.
    """
    total = 0.0
    for opp in pool:
        if not isinstance(opp, dict):
            continue
        if str(opp.get("category") or "") not in categories:
            continue
        ttr = _coerce_ttr(opp.get("time_to_realise_days"))
        if ttr is not None and ttr > horizon_days:
            continue
        # Round each item before accumulating so summing large pools cannot
        # compound raw float precision drift into the aggregate.
        total += round(cash_impact_gbp(opp), 2)
    return round(total, 2)


def _daily_run_off(balance: float, age_days: float) -> float:
    """Average daily run-off = balance / age, floored to avoid explosion."""
    if age_days <= 0:
        return 0.0
    return balance / max(age_days, _MIN_AGE_DAYS_FOR_RATE)


def compute_impact_breakdown(
    metrics: MetricsSnapshot,
    levers: ScenarioLevers,
    pool: list[dict[str, Any]],
) -> dict[str, float]:
    """Deterministic §8 lever engine: per-lever cash contributions.

    No-double-count invariants (design §10):
    * ``dso_reduction`` acts on **current** AR (capped at the current balance);
      ``overdue_ar_recovery`` acts on the **overdue** balance — disjoint pools.
    * ``dpo_optimisation`` acts on standard-term AP (``AP − early-payment pool``);
      ``early_payment_stop`` acts on the early-payment pool — disjoint pools.
    * Leakage / unbilled / early-payment are mutually exclusive pool categories.
    """
    horizon = levers.time_horizon_days

    # AR levers (current vs overdue: disjoint balances).
    dso_reduction = min(
        metrics.daily_ar_gbp * levers.dso_reduction_days, metrics.current_ar_gbp
    )
    overdue_ar_recovery = (
        metrics.overdue_ar_gbp * levers.overdue_ar_recovery_percentage
    )

    # AP split: exclude early-payment pool from the DPO base to avoid overlap.
    pool_early_pay = _pool_impact_by_category(
        pool, _POOL_EARLY_PAY_CATEGORIES, horizon_days=horizon
    )
    ap_std = max(0.0, metrics.total_ap_gbp - pool_early_pay)
    daily_ap_std = _daily_run_off(ap_std, metrics.dpo_days)
    dpo_optimisation = min(daily_ap_std * levers.dpo_optimisation_days, ap_std)

    # Pool-derived recovery levers (category-scoped, horizon-filtered).
    pool_leakage = _pool_impact_by_category(
        pool, _POOL_LEAKAGE_CATEGORIES, horizon_days=horizon
    )
    pool_unbilled = _pool_impact_by_category(
        pool, _POOL_UNBILLED_CATEGORIES, horizon_days=horizon
    )
    billing_leakage_recovery = (
        pool_leakage * levers.billing_leakage_recovery_percentage
    )
    unbilled_revenue = pool_unbilled * levers.unbilled_revenue_invoice_percentage
    early_payment_stop = pool_early_pay * levers.early_payment_stop_percentage

    return {
        "dso_reduction": round(max(0.0, dso_reduction), 2),
        "overdue_ar_recovery": round(max(0.0, overdue_ar_recovery), 2),
        "dpo_optimisation": round(max(0.0, dpo_optimisation), 2),
        "billing_leakage_recovery": round(max(0.0, billing_leakage_recovery), 2),
        "unbilled_revenue": round(max(0.0, unbilled_revenue), 2),
        "early_payment_stop": round(max(0.0, early_payment_stop), 2),
    }


def _dedupe_pool(
    pool: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """De-duplicate opportunities by ``dedupe_key`` (first occurrence wins).

    This is the primitive that prevents counting the same opportunity twice when
    multiple specialist runs surface overlapping recommendations.
    """
    seen: set[tuple[str, ...]] = set()
    deduped: list[dict[str, Any]] = []
    dropped = 0
    for opp in pool:
        key = dedupe_key(opp)
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        deduped.append(opp)
    return deduped, dropped


def _load_pool_from_store(agent: "ScenarioSimulationAgent") -> list[dict[str, Any]] | None:
    """Load the persisted opportunity pool via the runtime engine (no agent calls).

    Returns ``None`` when no engine is reachable or the load fails, so the caller
    can degrade gracefully rather than crash a user-driven simulation.
    """
    runtime = agent._runtime
    engine = getattr(runtime, "engine", None) if runtime is not None else None
    if engine is None:
        return None
    try:
        return load_opportunity_rows(engine)
    except Exception as exc:  # noqa: BLE001 - degrade gracefully on any store error
        logger.warning("load_opportunity_rows failed: %s", exc)
        return None


def _scope_pool_to_segment(
    pool: list[dict[str, Any]],
    segment: str | None,
) -> tuple[list[dict[str, Any]], int]:
    """Scope the pool to ``segment`` so a global pool can't cancel segment ledgers.

    When a segment is requested the metrics snapshot is (partly) segment-scoped, so
    an unscoped pool would misalign the pool-derived levers + reconciliation (e.g. a
    large legacy ``early_supplier_payment`` from another segment zeroing out
    segment-specific AP). Opportunities tagged to a *different* segment are dropped;
    untagged (global) opportunities are kept as applicable to any segment.
    """
    if not segment:
        return pool, 0
    kept: list[dict[str, Any]] = []
    dropped = 0
    for opp in pool:
        opp_segment = str(opp.get("segment") or "").strip()
        if opp_segment in ("", segment):
            kept.append(opp)
        else:
            dropped += 1
    return kept, dropped


def _resolve_pool(
    agent: "ScenarioSimulationAgent",
    spec: "ScenarioSimulationGoal",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve the opportunity pool: injected wins, else load from the store.

    Rows are scoped to ``spec.segment`` (untagged/global rows kept), non-actionable
    rows (error/skipped/diagnostic) are dropped, and the remainder de-duplicated.
    Returns the reconciled pool plus provenance metadata; any drops are logged.
    """
    if spec.opportunity_pool is not None:
        raw = spec.opportunity_pool
        source = "injected"
    else:
        loaded = _load_pool_from_store(agent)
        raw = loaded if loaded is not None else []
        source = "store" if loaded is not None else "unavailable"

    dict_rows = [opp for opp in raw if isinstance(opp, dict)]
    segment_scoped, segment_dropped = _scope_pool_to_segment(dict_rows, spec.segment)
    actionable = [opp for opp in segment_scoped if is_actionable_opportunity(opp)]
    non_actionable_dropped = len(segment_scoped) - len(actionable)
    deduped, dropped = _dedupe_pool(actionable)
    meta = {
        "source": source,
        "scanned": len(raw),
        "considered": len(deduped),
        "duplicates_dropped": dropped,
        "non_actionable_dropped": non_actionable_dropped,
        "segment_filtered_dropped": segment_dropped,
    }
    if non_actionable_dropped or segment_dropped or dropped:
        logger.info(
            "scenario pool resolved (source=%s, segment=%s): scanned=%d "
            "considered=%d segment_filtered_dropped=%d non_actionable_dropped=%d "
            "duplicates_dropped=%d",
            source,
            spec.segment,
            len(raw),
            len(deduped),
            segment_dropped,
            non_actionable_dropped,
            dropped,
        )
    return deduped, meta


def _pool_by_category(pool: list[dict[str, Any]]) -> dict[str, float]:
    """Per-category cash totals over the (deduped) pool, item-rounded."""
    totals: dict[str, float] = {}
    for opp in pool:
        category = str(opp.get("category") or "uncategorised")
        totals[category] = round(
            totals.get(category, 0.0) + round(cash_impact_gbp(opp), 2), 2
        )
    return totals


def build_reconciliation(
    pool: list[dict[str, Any]],
    impact_breakdown: dict[str, float],
    levers: "ScenarioLevers",
    pool_meta: dict[str, Any],
) -> dict[str, Any]:
    """Reconcile the scenario against the opportunity pool (design §10).

    Proves the simulation is auditable: how much cash came from the metrics-driven
    levers vs the pool, which pool impact no lever addressed (``unmapped residual``),
    and how much AP overlap was netted out to avoid double-counting.
    """
    by_category = _pool_by_category(pool)
    pool_total = round(sum(by_category.values()), 2)

    modelled_from_pool = round(
        impact_breakdown["billing_leakage_recovery"]
        + impact_breakdown["unbilled_revenue"]
        + impact_breakdown["early_payment_stop"],
        2,
    )
    modelled_from_metrics = round(
        impact_breakdown["dso_reduction"]
        + impact_breakdown["overdue_ar_recovery"]
        + impact_breakdown["dpo_optimisation"],
        2,
    )
    unmapped_residual = round(
        sum(
            amount
            for category, amount in by_category.items()
            if category not in _POOL_MAPPED_CATEGORIES
        ),
        2,
    )
    # AP overlap removed from the DPO base (rule §10.3) so dpo_optimisation and
    # early_payment_stop never double-count the same payables.
    overlaps_netted = _pool_impact_by_category(
        pool, _POOL_EARLY_PAY_CATEGORIES, horizon_days=levers.time_horizon_days
    )

    return {
        "pool_source": pool_meta["source"],
        "pool_opportunities_scanned": pool_meta["scanned"],
        "pool_opportunities_considered": pool_meta["considered"],
        "duplicates_dropped": pool_meta["duplicates_dropped"],
        "non_actionable_dropped": pool_meta["non_actionable_dropped"],
        "segment_filtered_dropped": pool_meta.get("segment_filtered_dropped", 0),
        "pool_total_gbp": pool_total,
        "pool_by_category": by_category,
        "modelled_from_pool_gbp": modelled_from_pool,
        "modelled_from_metrics_gbp": modelled_from_metrics,
        "unmapped_pool_residual_gbp": unmapped_residual,
        "overlaps_netted_gbp": round(overlaps_netted, 2),
    }


def reconciliation_warnings(
    pool: list[dict[str, Any]],
    impact_breakdown: dict[str, float],
    levers: "ScenarioLevers",
) -> list[str]:
    """Guardrail (§10): a pool lever must not model more than its available pool."""
    warnings: list[str] = []
    checks = (
        ("billing_leakage_recovery", _POOL_LEAKAGE_CATEGORIES),
        ("unbilled_revenue", _POOL_UNBILLED_CATEGORIES),
        ("early_payment_stop", _POOL_EARLY_PAY_CATEGORIES),
    )
    for lever, categories in checks:
        available = _pool_impact_by_category(
            pool, categories, horizon_days=levers.time_horizon_days
        )
        if impact_breakdown[lever] > available + _POOL_OVERDRAW_EPSILON:
            warnings.append(f"pool_lever_exceeds_available:{lever}")
    return warnings


def evaluate_achievability(levers: "ScenarioLevers") -> list[dict[str, Any]]:
    """Return the levers that exceed their historically-achievable cap (§12).

    We *surface, never clamp*: the base/management case is still reported at the
    user's requested values, but each breach drives a warning, an execution risk,
    and a dampened stretch upside.
    """
    checks: tuple[tuple[str, float], ...] = (
        ("dso_reduction_days", levers.dso_reduction_days),
        ("dpo_optimisation_days", levers.dpo_optimisation_days),
        ("overdue_ar_recovery_percentage", levers.overdue_ar_recovery_percentage),
        (
            "billing_leakage_recovery_percentage",
            levers.billing_leakage_recovery_percentage,
        ),
        (
            "unbilled_revenue_invoice_percentage",
            levers.unbilled_revenue_invoice_percentage,
        ),
        ("early_payment_stop_percentage", levers.early_payment_stop_percentage),
    )
    breaches: list[dict[str, Any]] = []
    for name, value in checks:
        cap = _ACHIEVABLE_CAPS.get(name)
        if cap is not None and value > cap:
            breaches.append({"lever": name, "value": value, "cap": cap})
    return breaches


def _stretch_multiplier_for(breaches: list[dict[str, Any]]) -> float:
    """Dampen the stretch upside to the management case when any cap is breached."""
    return _STRETCH_DAMPENED_MULTIPLIER if breaches else _REALISATION_STRETCH


def _opp_tags(opp: dict[str, Any]) -> set[str]:
    """Normalise an opportunity's ``tags`` into a lower-cased set of strings."""
    raw = opp.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(tag).strip().lower() for tag in raw if str(tag).strip()}


def _is_disputed(opp: dict[str, Any]) -> bool:
    if str(opp.get("category") or "") in _DISPUTE_CATEGORIES:
        return True
    if _opp_tags(opp) & _DISPUTE_TAGS:
        return True
    recommended = opp.get("recommended_action")
    if isinstance(recommended, dict):
        if str(recommended.get("action_type") or "") in _DISPUTE_CATEGORIES:
            return True
    return bool(opp.get("disputed"))


def _is_critical_supplier(opp: dict[str, Any]) -> bool:
    if _opp_tags(opp) & _CRITICAL_SUPPLIER_TAGS:
        return True
    recommended = opp.get("recommended_action")
    if isinstance(recommended, dict) and bool(recommended.get("critical_supplier")):
        return True
    return bool(opp.get("critical_supplier"))


def _low_collection_amount(pool: list[dict[str, Any]]) -> float:
    """Sum overdue-pool impact whose collection likelihood is below the threshold."""
    total = 0.0
    for opp in pool:
        if str(opp.get("category") or "") not in _OVERDUE_POOL_CATEGORIES:
            continue
        likelihood = opp.get("collection_likelihood")
        if isinstance(likelihood, bool) or not isinstance(likelihood, (int, float)):
            continue
        if float(likelihood) < _LOW_COLLECTION_LIKELIHOOD:
            total += round(cash_impact_gbp(opp), 2)
    return round(total, 2)


def _format_cap(value: float) -> str:
    """Render a cap/lever value without a trailing ``.0`` for whole numbers."""
    return str(int(value)) if float(value).is_integer() else str(value)


def build_execution_risks(
    pool: list[dict[str, Any]],
    *,
    snapshot_lag_hours: float,
    breaches: list[dict[str, Any]],
) -> list[str]:
    """Deterministic execution-risk strings from pool/metric signals (§11).

    No free-text/LLM: each risk is derived from a concrete signal and carries the
    driving amount where the product spec shows one.
    """
    risks: list[str] = []

    disputed = round(
        sum(round(cash_impact_gbp(opp), 2) for opp in pool if _is_disputed(opp)), 2
    )
    if disputed > _DISPUTE_RISK_THRESHOLD_GBP:
        risks.append(
            f"Customer dispute resolution may delay £{disputed:,.0f} of AR recovery"
        )

    if any(_is_critical_supplier(opp) for opp in pool):
        risks.append("Critical supplier status may limit payment timing changes")

    for breach in breaches:
        risks.append(
            f"{breach['lever']} of {_format_cap(breach['value'])} exceeds "
            f"historically achievable {_format_cap(breach['cap'])}"
        )

    low_collection = _low_collection_amount(pool)
    if low_collection > 0:
        risks.append(
            f"Low historical collection likelihood on £{low_collection:,.0f} "
            "of overdue AR"
        )

    if snapshot_lag_hours >= _STALE_SNAPSHOT_HOURS:
        hours = int(round(snapshot_lag_hours))
        risks.append(
            f"Metrics snapshot is {hours}h old; results may be "
            "understated/overstated"
        )

    return risks


def compute_confidence_range(
    total_cash_impact: float,
    *,
    stretch_multiplier: float = _REALISATION_STRETCH,
) -> dict[str, float]:
    """Monetary scenario band (design §9): conservative / management / stretch.

    ``base`` equals ``total_cash_impact`` (management case, levers as given);
    ``low`` applies the conservative haircut and ``high`` the stretch upside.
    ``stretch_multiplier`` is exposed so the achievability guardrail (Phase 35f)
    can dampen the upside without touching the base/low bounds.
    """
    return {
        "low": round(total_cash_impact * _REALISATION_CONSERVATIVE, 2),
        "base": round(total_cash_impact * _REALISATION_MANAGEMENT, 2),
        "high": round(total_cash_impact * stretch_multiplier, 2),
    }


def _build_confidence_features(
    *,
    summary: dict[str, Any],
    metrics: MetricsSnapshot | None,
    pool_count: int,
) -> dict[str, Any]:
    """Assemble deterministic features for ``score_confidence`` (design §5).

    Maps scenario signals onto the shared confidence factors:
    * **data freshness** — snapshot lag hours;
    * **data completeness** — share of the metrics KPIs that resolved;
    * **evidence / reconciliation** — opportunity-pool corroboration;
    * **rule/model certainty** — 1.0 (fully deterministic calculator).
    """
    lag_hours = float(summary.get("snapshot_lag_hours") or 0.0)
    unavailable = sum(
        1
        for warning in (metrics.warnings if metrics else ())
        if warning.startswith("metric_unavailable:")
    )
    completeness = (
        max(0, _METRICS_KPI_COUNT - unavailable) / _METRICS_KPI_COUNT
        if metrics is not None
        else 0.0
    )
    # NOTE: the shared ``score_confidence`` feature schema was designed for the
    # detection agents, so this simulator *repurposes* several generically-named
    # fields as domain proxies. If you tune the confidence heuristic downstream,
    # be aware of these mappings:
    #   findings_with_customer_name_pct -> ledger metrics completeness (resolved KPIs)
    #   drill_down_count / evidence_count -> opportunity-pool corroboration count
    #   coarse_segment_matches / coarse_invoice_count -> pool coverage baseline
    #   rule_model_certainty=1.0 -> the engine is a fully deterministic calculator
    return {
        "finding_count": 1,
        "findings_with_customer_name_pct": round(completeness, 4),
        "snapshot_lag_hours": lag_hours,
        "drill_down_count": pool_count,
        "evidence_count": pool_count,
        "coarse_segment_matches": 1,
        "coarse_invoice_count": max(pool_count, 1),
        "rule_model_certainty": 1.0,
    }


def _score_scenario_confidence(
    runtime: Any,
    agent: "ScenarioSimulationAgent",
    context: AgentContext,
    *,
    features: dict[str, Any],
) -> float | None:
    """Return the 0–1 scalar confidence, or ``None`` when scoring is unavailable."""
    try:
        output = _invoke_tool(
            runtime,
            agent,
            context,
            tool_id="score_confidence",
            input_payload={"features": features},
        )
    except ScenarioToolFailure as exc:
        logger.warning("score_confidence unavailable: %s", exc)
        return None
    value = output.get("confidence")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


def _scenario_id(context: AgentContext) -> str:
    """Deterministic-ish scenario id: date + short run-id suffix."""
    day = context.as_of.date().isoformat()
    suffix = context.run_id.replace("-", "")[:8] or "00000000"
    return f"SCEN-{day}-{suffix}"


def _empty_impact_breakdown() -> dict[str, float]:
    # ``fromkeys`` is safe here because the fill value is an immutable float. If a
    # future value becomes mutable (e.g. a per-lever sub-dict), switch to a dict
    # comprehension so keys don't share one underlying object.
    return dict.fromkeys(_LEVER_NAMES, 0.0)


def _observe_snapshot(
    context: AgentContext,
    *,
    goal: ScenarioSimulationGoal,
) -> dict[str, Any]:
    """Coarse observe pass: report the request surface without running formulas."""
    invoice_rows = context.data.get("invoice_ar")
    bill_rows = context.data.get("bill_ap")
    pool = goal.opportunity_pool or []
    return {
        "detection_phase": _DETECTION_PHASE,
        "scenario_name": goal.scenario_name,
        "segment": goal.segment,
        "currency": goal.currency,
        "time_horizon_days": goal.levers.time_horizon_days,
        "invoice_ar_count": len(invoice_rows) if isinstance(invoice_rows, list) else 0,
        "bill_ap_count": len(bill_rows) if isinstance(bill_rows, list) else 0,
        "opportunity_pool_count": len(pool) if isinstance(pool, list) else 0,
        # ``engine_engaged`` is finalised in ``_simulate`` once metrics are hydrated
        # and the lever formulas run; default False for the observe-only path.
        "engine_engaged": False,
        "pipeline_ready": True,
    }


class ScenarioSimulationAgent:
    """Deterministic working-capital scenario simulator (skeleton — Phase 35a)."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def id(self) -> str:
        return SCENARIO_SIMULATION_AGENT_ID

    @property
    def version(self) -> str:
        return SCENARIO_SIMULATION_AGENT_VERSION

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return SCENARIO_SIMULATION_INPUTS

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return SCENARIO_SIMULATION_TOOLS

    @property
    def goal_schema(self) -> dict[str, Any]:
        return ScenarioSimulationGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return ScenarioSimulationOutput.model_json_schema()

    @property
    def triggers(self) -> Sequence[Trigger]:
        # User-driven only: no cron, no events (§5 of the design).
        return [ManualTrigger()]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            default_route="cfo",
            min_confidence_auto=0.85,
            currency=_DEFAULT_CURRENCY,
            min_impact_threshold=None,
        )

    @property
    def confidence_policy(self) -> ConfidencePolicy:
        return ConfidencePolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = ScenarioSimulationGoal.model_validate(goal)

        snapshot_lag_hours = compute_snapshot_lag_hours(
            context.as_of,
            context.snapshot_captured_at,
        )
        summary = _observe_snapshot(context, goal=spec)
        summary["snapshot_lag_hours"] = snapshot_lag_hours

        output = self._simulate(spec=spec, context=context, summary=summary)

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

    def _simulate(
        self,
        *,
        spec: ScenarioSimulationGoal,
        context: AgentContext,
        summary: dict[str, Any],
    ) -> ScenarioSimulationOutput:
        """Hydrate the baseline metrics and run the deterministic lever engine.

        Assembles the full scenario envelope: the §8 per-lever contributions +
        ``total_cash_impact`` (35c) from the metrics snapshot and reconciled
        opportunity pool (35e), the conservative/management/stretch monetary
        ``confidence_range`` (35d), and the deterministic execution risks +
        achievability guardrail (35f) which dampen the stretch upside when a lever
        exceeds its historically-achievable cap.
        """
        metrics: MetricsSnapshot | None = None
        if self._runtime is not None:
            metrics = _hydrate_metrics(
                self._runtime, self, context, segment=spec.segment
            )

        summary["metrics_engaged"] = metrics is not None
        summary["engine_engaged"] = metrics is not None
        if metrics is not None:
            summary["metrics"] = metrics.to_dict()

        pool, pool_meta = _resolve_pool(self, spec)
        summary["opportunity_pool_count"] = len(pool)
        summary["pool_source"] = pool_meta["source"]

        if metrics is not None:
            impact_breakdown = compute_impact_breakdown(metrics, spec.levers, pool)
            total_cash_impact = round(sum(impact_breakdown.values()), 2)
        else:
            impact_breakdown = _empty_impact_breakdown()
            total_cash_impact = 0.0

        reconciliation = build_reconciliation(
            pool, impact_breakdown, spec.levers, pool_meta
        )

        # Achievability guardrail (§12): surface (never clamp) levers beyond their
        # historically-achievable cap and dampen the stretch upside accordingly.
        breaches = evaluate_achievability(spec.levers)
        confidence_range = compute_confidence_range(
            total_cash_impact, stretch_multiplier=_stretch_multiplier_for(breaches)
        )

        # Deterministic execution risks (§11) from pool/metric signals + breaches.
        execution_risks = build_execution_risks(
            pool,
            snapshot_lag_hours=float(summary.get("snapshot_lag_hours") or 0.0),
            breaches=breaches,
        )

        # 0–1 scalar confidence (data freshness / pool coverage / determinism),
        # surfaced in assumptions alongside the monetary scenario band.
        confidence_scalar: float | None = None
        if self._runtime is not None:
            confidence_scalar = _score_scenario_confidence(
                self._runtime,
                self,
                context,
                features=_build_confidence_features(
                    summary=summary, metrics=metrics, pool_count=len(pool)
                ),
            )

        scenario = {
            "scenario_id": _scenario_id(context),
            "scenario_name": spec.scenario_name,
            "currency": spec.currency,
            "time_horizon_days": spec.levers.time_horizon_days,
            "total_cash_impact": total_cash_impact,
            "impact_breakdown": impact_breakdown,
            "confidence_range": confidence_range,
            "execution_risks": execution_risks,
        }
        assumptions: dict[str, Any] = {
            "levers": spec.levers.model_dump(),
            "detection_phase": _DETECTION_PHASE,
            "realisation_multipliers": {
                "conservative": _REALISATION_CONSERVATIVE,
                "management": _REALISATION_MANAGEMENT,
                "stretch": round(_stretch_multiplier_for(breaches), 4),
            },
            "achievable_caps": dict(_ACHIEVABLE_CAPS),
            "stretch_dampened": bool(breaches),
            "note": (
                "Scenario range from conservative/management/stretch multipliers "
                "(35d); pool reconciled + de-duplicated (35e); execution risks + "
                "achievability guardrail applied (35f); snapshot persisted when "
                "a runtime engine is available (35h)."
            ),
        }
        if metrics is not None:
            assumptions["metrics"] = metrics.to_dict()
        if confidence_scalar is not None:
            assumptions["confidence"] = confidence_scalar

        warnings = list(metrics.warnings) if metrics else []
        warnings.extend(reconciliation_warnings(pool, impact_breakdown, spec.levers))
        warnings.extend(
            f"lever_exceeds_achievable:{breach['lever']}" for breach in breaches
        )

        persisted_id = _persist_scenario_if_possible(
            self,
            context=context,
            spec=spec,
            scenario=scenario,
            assumptions=assumptions,
            reconciliation=reconciliation,
            warnings=warnings,
            summary=summary,
        )
        if persisted_id is not None:
            summary["scenario_persisted"] = True
            summary["persisted_scenario_id"] = persisted_id
        else:
            summary["scenario_persisted"] = False

        return ScenarioSimulationOutput(
            summary=summary,
            scenario=scenario,
            assumptions=assumptions,
            reconciliation=reconciliation,
            warnings=warnings,
        )


def _persist_scenario_if_possible(
    agent: ScenarioSimulationAgent,
    *,
    context: AgentContext,
    spec: ScenarioSimulationGoal,
    scenario: dict[str, Any],
    assumptions: dict[str, Any],
    reconciliation: dict[str, Any],
    warnings: list[str],
    summary: dict[str, Any],
) -> str | None:
    """Best-effort persist into ``scenario_simulation`` (Phase 35h)."""
    runtime = agent._runtime
    engine = getattr(runtime, "engine", None) if runtime is not None else None
    if engine is None:
        return None
    from cfo_agent.scenario_store.record import persist_scenario_snapshot

    return persist_scenario_snapshot(
        engine,
        context_run_id=context.run_id,
        agent_id=agent.id,
        snapshot_id=context.snapshot_id,
        as_of=context.as_of,
        spec_levers=spec.levers.model_dump(),
        scenario=scenario,
        assumptions=assumptions,
        reconciliation=reconciliation,
        warnings=warnings,
        summary=summary,
        parent_run_id=spec.parent_run_id,
        segment=spec.segment,
    )
