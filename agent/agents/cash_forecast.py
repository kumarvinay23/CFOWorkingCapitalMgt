"""Cash forecast agent — 13-week liquidity roll-forward (design v1 §7, Phase 30c)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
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
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation
from cfo_agent.scheduler.constants import CASH_FORECAST_DAILY_CRON, CASH_FORECAST_CRON_TIMEZONE
from cfo_agent.scheduler.events import SUPPORTED_CASH_FORECAST_EVENT_TYPES

logger = logging.getLogger(__name__)

CASH_FORECAST_AGENT_ID = "cash-forecast-agent"
CASH_FORECAST_AGENT_VERSION = "1.0.0"
STALE_BANK_BALANCE_DAYS = 5
DEGRADED_CONFIDENCE_CAP = 0.65

CASH_FORECAST_INPUTS: tuple[AgentInputSpec, ...] = (
    AgentInputSpec(
        key="cash_balance",
        source="cash_balance",
        description="Latest treasury balance per account for opening position.",
    ),
    AgentInputSpec(
        key="invoice_ar",
        source="invoice_ar",
        description="Coarse open-AR window for scheduled inflows.",
    ),
    AgentInputSpec(
        key="bill_ap",
        source="bill_ap",
        description="Coarse open-AP window for scheduled outflows.",
    ),
    AgentInputSpec(
        key="payroll_calendar",
        source="payroll_calendar",
        description="Payroll runs within the forecast horizon.",
    ),
    AgentInputSpec(
        key="tax_calendar",
        source="tax_calendar",
        description="Tax obligations within the forecast horizon.",
    ),
    AgentInputSpec(
        key="payment_run_calendar",
        source="payment_run_calendar",
        description="Optional AP payment-run dates to refine outflow timing.",
    ),
    AgentInputSpec(
        key="treasury_override",
        source="treasury_override",
        description="One-off treasury inflows and outflows (bonus, dividend, capex).",
    ),
)

CASH_FORECAST_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="read_bank_balances"),
    ToolBinding(tool_id="read_ar_ledger"),
    ToolBinding(tool_id="read_ap_ledger"),
    ToolBinding(tool_id="read_payroll_calendar"),
    ToolBinding(tool_id="read_tax_calendar"),
    ToolBinding(tool_id="read_treasury_overrides"),
    ToolBinding(tool_id="read_forecast_variance"),
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="write_opportunity"),
    ToolBinding(tool_id="queue_action_for_human"),
)

AGENT_INPUTS: dict[str, tuple[AgentInputSpec, ...]] = {
    CASH_FORECAST_AGENT_ID: CASH_FORECAST_INPUTS,
}

AGENT_TOOLS: dict[str, tuple[ToolBinding, ...]] = {
    CASH_FORECAST_AGENT_ID: CASH_FORECAST_TOOLS,
}

OpportunityCategory = Literal["liquidity_shortfall"]
ActionType = Literal["liquidity_mitigation_plan"]

_DEFAULT_OWNER_ROLE = "treasury_lead"
_DEFAULT_SEGMENT = "Treasury"
_DEFAULT_HORIZON_WEEKS = 13
_DEFAULT_MIN_BUFFER_GBP = 1_500_000.0
_DEFAULT_AR_COLLECTION_RATE = 0.85
_DEFAULT_AP_PAYMENT_RATE = 1.0
_AR_BUCKET_COLLECTION_MULTIPLIERS: dict[str, float] = {
    "current": 1.0,
    "1-30": 0.95,
    "31-60": 0.90,
    "61-90": 0.85,
    "90+": 0.60,
}
_TOP_N_COVERAGE_TARGET = 0.80
_MAX_PRESSURE_WEEKS = 3
_DEFAULT_IMPACT_CURRENCY = "GBP"
_DQ_PENALTY = 0.15
_QUEUE_SHORTFALL_THRESHOLD_GBP = 500_000.0
_FORECAST_HORIZON_DAYS = 91
_MAX_PAST_DUE_LOOKBACK_DAYS = 90

_SCENARIO_MANAGEMENT_AR_MULTIPLIER = 1.10
_SCENARIO_MANAGEMENT_AP_MULTIPLIER = 0.90
_SCENARIO_STRETCH_AR_MULTIPLIER = 1.15
_SCENARIO_STRETCH_AP_MULTIPLIER = 0.85
_SCENARIO_SUMMARY_WEEK_INDEX = 4
_CONFIDENCE_RANGE_BASE_SPREAD = 0.09
_PRODUCT_CATEGORY_CASH_DIP_RISK = "cash_dip_risk"

_APPROVAL_TIER_TREASURY = "treasury_lead"
_APPROVAL_TIER_CONTROLLER = "controller"


class CashForecastToolFailure(ToolExecutionError):
    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(message)
        self.tool_id = tool_id


class CashForecastGoal(BaseModel):
    model_config = ConfigDict(frozen=True)

    segment: str = _DEFAULT_SEGMENT
    currency: str = "GBP"
    entities: list[str] = Field(default_factory=list)
    forecast_horizon_weeks: int = Field(default=_DEFAULT_HORIZON_WEEKS, ge=1, le=26)
    minimum_cash_buffer_gbp: float = Field(default=_DEFAULT_MIN_BUFFER_GBP, ge=0.0)
    min_shortfall_gbp: float = Field(default=0.0, ge=0.0)
    ar_collection_rate: float = Field(default=_DEFAULT_AR_COLLECTION_RATE, ge=0.0, le=1.0)
    ap_payment_rate: float = Field(default=_DEFAULT_AP_PAYMENT_RATE, ge=0.0, le=1.0)
    period_start: str | None = None
    period_end: str | None = None
    parent_run_id: str | None = None
    opportunity_pool: list[dict[str, Any]] = Field(default_factory=list)


@dataclass(frozen=True)
class ForecastWeek:
    week_index: int
    week_start: date
    week_end: date
    ar_inflows_gbp: float
    ap_outflows_gbp: float
    payroll_outflows_gbp: float
    tax_outflows_gbp: float
    treasury_override_inflows_gbp: float = 0.0
    treasury_override_outflows_gbp: float = 0.0
    opportunity_pool_inflows_gbp: float = 0.0
    opportunity_pool_outflows_gbp: float = 0.0
    net_flow_gbp: float = 0.0
    projected_balance_gbp: float = 0.0
    below_buffer: bool = False
    shortfall_gbp: float = 0.0
    driver_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class PressureWeek:
    week: ForecastWeek
    payroll_outflows_gbp: float
    tax_outflows_gbp: float
    treasury_override_outflows_gbp: float = 0.0
    driver_tags: tuple[str, ...] = ()


def week_1_start(as_of: datetime) -> date:
    """Monday of the ISO week containing ``as_of``."""
    day = as_of.date() if as_of.tzinfo else as_of.replace(tzinfo=UTC).date()
    return day - timedelta(days=day.weekday())


def horizon_end_date(*, as_of: datetime, horizon_weeks: int) -> date:
    start = week_1_start(as_of)
    return start + timedelta(days=horizon_weeks * 7 - 1)


def _parse_event_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return None


def _currency_matches(record_currency: Any, goal_currency: str) -> bool:
    if record_currency is None:
        return goal_currency == _DEFAULT_IMPACT_CURRENCY
    return str(record_currency).strip().upper() == goal_currency.strip().upper()


def _week_index_for_date(
    event_date: date,
    *,
    week_starts: list[date],
    sweep_past_due: bool = False,
    as_of_day: date | None = None,
    past_due_lookback_days: int = _MAX_PAST_DUE_LOOKBACK_DAYS,
) -> int | None:
    if sweep_past_due and event_date < week_starts[0]:
        if as_of_day is not None:
            oldest_sweep = as_of_day - timedelta(days=past_due_lookback_days)
            if event_date < oldest_sweep:
                return None
        return 1
    for index, start in enumerate(week_starts, start=1):
        end = start + timedelta(days=6)
        if start <= event_date <= end:
            return index
    return None


def _ageing_bucket_for_due_date(due: date, as_of_day: date) -> str:
    if due >= as_of_day:
        return "current"
    days_overdue = (as_of_day - due).days
    if days_overdue <= 30:
        return "1-30"
    if days_overdue <= 60:
        return "31-60"
    if days_overdue <= 90:
        return "61-90"
    return "90+"


def _effective_ar_collection_rate(
    row: dict[str, Any],
    *,
    goal: CashForecastGoal,
    as_of_day: date,
) -> float:
    bucket = row.get("ageing_bucket")
    if not bucket:
        due = _parse_event_date(row.get("due_date"))
        if due is not None:
            bucket = _ageing_bucket_for_due_date(due, as_of_day)
    multiplier = _AR_BUCKET_COLLECTION_MULTIPLIERS.get(str(bucket or ""), 1.0)
    return min(1.0, goal.ar_collection_rate * multiplier)


def _apply_scenario_ar_rate(base_rate: float, scenario_multiplier: float) -> float:
    """Scale AR collection using remaining headroom so scenarios stay sensitive near 100%."""
    if scenario_multiplier <= 1.0:
        return min(1.0, base_rate * scenario_multiplier)
    headroom = max(0.0, 1.0 - base_rate)
    return min(1.0, base_rate + headroom * (scenario_multiplier - 1.0))


def _scenario_goal_ar_rate(goal_rate: float, scenario_multiplier: float) -> float:
    return round(_apply_scenario_ar_rate(goal_rate, scenario_multiplier), 4)


def _scheduled_ap_date(
    due: date,
    *,
    payment_runs: list[dict[str, Any]],
    segment: str,
) -> date:
    if not payment_runs:
        return due
    candidate_dates: list[date] = []
    for run in payment_runs:
        run_segment = run.get("segment")
        if run_segment and str(run_segment) != segment:
            continue
        run_date = _parse_event_date(run.get("run_date"))
        if run_date is None:
            continue
        if str(run.get("status") or "").lower() in {"cancelled", "failed"}:
            continue
        if run_date >= due:
            candidate_dates.append(run_date)
    if not candidate_dates:
        return due
    return min(candidate_dates)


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
    window_end = (as_of + timedelta(days=_FORECAST_HORIZON_DAYS)).date()
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT run_id, segment, run_date, status, notes
                FROM payment_run_calendar
                WHERE (segment IS NULL OR segment = :segment)
                  AND run_date BETWEEN :window_start AND :window_end
                ORDER BY run_date
                LIMIT 50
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

    return {
        "calendar_available": bool(runs),
        "runs": runs,
        "run_count": len(runs),
    }


_OVERRIDE_DRIVER_TAGS: dict[str, str] = {
    "bonus": "annual_bonus_run",
    "annual_bonus": "annual_bonus_run",
    "dividend": "dividend_payment",
    "capex": "capex_spend",
    "quarterly_vat": "quarterly_vat",
}


def driver_tag_for_override(row: dict[str, Any]) -> str:
    """Map a treasury override row to a structured pressure driver tag."""
    explicit = row.get("driver_tag")
    if explicit:
        return str(explicit)
    override_type = str(row.get("override_type") or "").strip().lower()
    return _OVERRIDE_DRIVER_TAGS.get(override_type, "treasury_override")


def _payroll_driver_tag(run_type: Any) -> str | None:
    if "bonus" in str(run_type or "").lower():
        return "annual_bonus_run"
    return None


def _tax_driver_tag(tax_type: Any) -> str | None:
    if "vat" in str(tax_type or "").lower():
        return "quarterly_vat"
    return None


def _append_driver_tag(tags: set[str], tag: str | None) -> None:
    if tag:
        tags.add(tag)


def build_forecast_weeks(
    *,
    as_of: datetime,
    horizon_weeks: int,
    opening_balance_gbp: float,
    minimum_cash_buffer_gbp: float,
    ar_records: list[dict[str, Any]],
    ap_records: list[dict[str, Any]],
    payroll_records: list[dict[str, Any]],
    tax_records: list[dict[str, Any]],
    goal: CashForecastGoal,
    payment_run_records: list[dict[str, Any]] | None = None,
    treasury_override_records: list[dict[str, Any]] | None = None,
    ar_collection_multiplier: float = 1.0,
    ap_payment_multiplier: float = 1.0,
) -> tuple[list[ForecastWeek], dict[str, Any]]:
    """Roll forward weekly balances and return weeks plus schedule DQ metrics."""
    anchor = week_1_start(as_of)
    week_starts = [anchor + timedelta(days=7 * offset) for offset in range(horizon_weeks)]
    as_of_day = as_of.date() if isinstance(as_of, datetime) else as_of
    payment_runs = payment_run_records or []

    ar_by_week = [0.0] * horizon_weeks
    ap_by_week = [0.0] * horizon_weeks
    payroll_by_week = [0.0] * horizon_weeks
    tax_by_week = [0.0] * horizon_weeks
    override_in_by_week = [0.0] * horizon_weeks
    override_out_by_week = [0.0] * horizon_weeks
    week_driver_tags = [set[str]() for _ in range(horizon_weeks)]

    ar_with_due = 0
    ap_with_due = 0
    missing_ar_due_dates = 0
    missing_ap_due_dates = 0

    for row in ar_records:
        if not _currency_matches(row.get("currency") or row.get("currency_code"), goal.currency):
            continue
        due = _parse_event_date(row.get("due_date"))
        if due is None:
            missing_ar_due_dates += 1
            continue
        ar_with_due += 1
        week_index = _week_index_for_date(
            due,
            week_starts=week_starts,
            sweep_past_due=True,
            as_of_day=as_of_day,
        )
        if week_index is None:
            continue
        amount = float(row.get("outstanding_base_gbp") or row.get("outstanding_amount") or 0.0)
        base_rate = _effective_ar_collection_rate(row, goal=goal, as_of_day=as_of_day)
        collection_rate = _apply_scenario_ar_rate(base_rate, ar_collection_multiplier)
        ar_by_week[week_index - 1] += amount * collection_rate

    for row in ap_records:
        if not _currency_matches(row.get("currency") or row.get("currency_code"), goal.currency):
            continue
        due = _parse_event_date(row.get("due_date"))
        if due is None:
            missing_ap_due_dates += 1
            continue
        ap_with_due += 1
        scheduled = _scheduled_ap_date(due, payment_runs=payment_runs, segment=goal.segment)
        week_index = _week_index_for_date(
            scheduled,
            week_starts=week_starts,
            sweep_past_due=True,
            as_of_day=as_of_day,
        )
        if week_index is None:
            continue
        amount = float(row.get("outstanding_base_gbp") or row.get("outstanding_amount") or 0.0)
        ap_rate = min(1.0, goal.ap_payment_rate * ap_payment_multiplier)
        ap_by_week[week_index - 1] += amount * ap_rate

    for row in payroll_records:
        if not _currency_matches(row.get("currency"), goal.currency):
            continue
        pay_date = _parse_event_date(row.get("pay_date"))
        if pay_date is None:
            continue
        week_index = _week_index_for_date(pay_date, week_starts=week_starts)
        if week_index is None:
            continue
        payroll_by_week[week_index - 1] += float(row.get("amount") or 0.0)
        _append_driver_tag(week_driver_tags[week_index - 1], _payroll_driver_tag(row.get("run_type")))

    for row in tax_records:
        if not _currency_matches(row.get("currency"), goal.currency):
            continue
        due = _parse_event_date(row.get("due_date"))
        if due is None:
            continue
        week_index = _week_index_for_date(due, week_starts=week_starts)
        if week_index is None:
            continue
        tax_by_week[week_index - 1] += float(row.get("amount") or 0.0)
        _append_driver_tag(week_driver_tags[week_index - 1], _tax_driver_tag(row.get("tax_type")))

    for row in treasury_override_records or []:
        if not _currency_matches(row.get("currency"), goal.currency):
            continue
        row_segment = row.get("segment")
        if goal.segment and row_segment is not None and str(row_segment) != goal.segment:
            continue
        event_date = _parse_event_date(row.get("event_date"))
        if event_date is None:
            continue
        week_index = _week_index_for_date(event_date, week_starts=week_starts)
        if week_index is None:
            continue
        amount = float(row.get("amount") or 0.0)
        direction = str(row.get("flow_direction") or "outflow").strip().lower()
        if direction == "inflow":
            override_in_by_week[week_index - 1] += amount
        else:
            override_out_by_week[week_index - 1] += amount
        _append_driver_tag(
            week_driver_tags[week_index - 1],
            driver_tag_for_override(row),
        )

    weeks: list[ForecastWeek] = []
    balance = opening_balance_gbp
    for index in range(horizon_weeks):
        ar_in = round(ar_by_week[index], 2)
        ap_out = round(ap_by_week[index], 2)
        payroll_out = round(payroll_by_week[index], 2)
        tax_out = round(tax_by_week[index], 2)
        override_in = round(override_in_by_week[index], 2)
        override_out = round(override_out_by_week[index], 2)
        outflows = ap_out + payroll_out + tax_out + override_out
        net_flow = round(ar_in + override_in - outflows, 2)
        balance = round(balance + net_flow, 2)
        shortfall = round(max(0.0, minimum_cash_buffer_gbp - balance), 2)
        weeks.append(
            ForecastWeek(
                week_index=index + 1,
                week_start=week_starts[index],
                week_end=week_starts[index] + timedelta(days=6),
                ar_inflows_gbp=ar_in,
                ap_outflows_gbp=ap_out,
                payroll_outflows_gbp=payroll_out,
                tax_outflows_gbp=tax_out,
                treasury_override_inflows_gbp=override_in,
                treasury_override_outflows_gbp=override_out,
                net_flow_gbp=net_flow,
                projected_balance_gbp=balance,
                below_buffer=shortfall > 0,
                shortfall_gbp=shortfall,
                driver_tags=tuple(sorted(week_driver_tags[index])),
            )
        )

    schedule_metrics = {
        "ar_with_due_date_count": ar_with_due,
        "ap_with_due_date_count": ap_with_due,
        "missing_ar_due_dates": missing_ar_due_dates,
        "missing_ap_due_dates": missing_ap_due_dates,
        "ar_total_count": len(ar_records),
        "ap_total_count": len(ap_records),
        "payroll_event_count": sum(1 for amount in payroll_by_week if amount > 0),
        "tax_event_count": sum(1 for amount in tax_by_week if amount > 0),
        "treasury_override_event_count": sum(
            1
            for index in range(horizon_weeks)
            if override_in_by_week[index] > 0 or override_out_by_week[index] > 0
        ),
        "payment_run_calendar_applied": bool(payment_runs),
        "treasury_overrides_applied": bool(treasury_override_records),
        "ar_ageing_bucket_rates_applied": True,
    }
    return weeks, schedule_metrics


def _pool_opportunity_impact(opportunity: dict[str, Any]) -> float:
    for key in ("estimated_cash_impact_gbp", "estimated_cash_impact", "impact_amount"):
        value = opportunity.get(key)
        if value is not None:
            return float(value)
    return 0.0


def _should_overlay_pool_opportunity(opportunity: dict[str, Any]) -> bool:
    category = str(opportunity.get("category") or "")
    if category in {"liquidity_shortfall", "diagnostic"}:
        return False
    if str(opportunity.get("product_category") or "") == _PRODUCT_CATEGORY_CASH_DIP_RISK:
        return False
    if str(opportunity.get("status") or "") in {"error", "skipped"}:
        return False
    return _pool_opportunity_impact(opportunity) != 0.0


def _linked_opportunity_ids(
    *,
    pool: list[dict[str, Any]],
    emitted_opportunities: list[dict[str, Any]],
) -> list[str]:
    linked: list[str] = []
    seen: set[str] = set()
    for opportunity in [*pool, *emitted_opportunities]:
        opportunity_id = opportunity.get("opportunity_id")
        if not opportunity_id:
            continue
        token = str(opportunity_id)
        if token in seen:
            continue
        seen.add(token)
        linked.append(token)
    return linked


def apply_opportunity_pool_overlay(
    weeks: list[ForecastWeek],
    opportunity_pool: list[dict[str, Any]],
    *,
    as_of: datetime,
    minimum_cash_buffer_gbp: float,
) -> tuple[list[ForecastWeek], dict[str, Any]]:
    """Adjust weekly balances using sibling specialist opportunity cash impacts."""
    if not weeks or not opportunity_pool:
        return weeks, {
            "opportunity_pool_applied": False,
            "opportunity_pool_count": 0,
            "opportunity_pool_inflow_gbp": 0.0,
            "opportunity_pool_outflow_gbp": 0.0,
            "pool_linked_opportunity_ids": [],
        }

    horizon_weeks = len(weeks)
    week_starts = [week.week_start for week in weeks]
    pool_in_by_week = [0.0] * horizon_weeks
    pool_out_by_week = [0.0] * horizon_weeks
    linked_ids: list[str] = []
    applied_count = 0

    for opportunity in opportunity_pool:
        if not _should_overlay_pool_opportunity(opportunity):
            continue
        impact = _pool_opportunity_impact(opportunity)
        days = int(opportunity.get("time_to_realise_days") or 0)
        target_date = as_of.date() + timedelta(days=max(0, days))
        week_index = _week_index_for_date(target_date, week_starts=week_starts)
        if week_index is None:
            continue
        if impact > 0:
            pool_in_by_week[week_index - 1] += impact
        else:
            pool_out_by_week[week_index - 1] += abs(impact)
        applied_count += 1
        opportunity_id = opportunity.get("opportunity_id")
        if opportunity_id:
            linked_ids.append(str(opportunity_id))

    if applied_count == 0:
        return weeks, {
            "opportunity_pool_applied": False,
            "opportunity_pool_count": 0,
            "opportunity_pool_inflow_gbp": 0.0,
            "opportunity_pool_outflow_gbp": 0.0,
            "pool_linked_opportunity_ids": [],
        }

    opening_balance = round(weeks[0].projected_balance_gbp - weeks[0].net_flow_gbp, 2)
    adjusted: list[ForecastWeek] = []
    balance = opening_balance
    total_in = 0.0
    total_out = 0.0
    for index, week in enumerate(weeks):
        pool_in = round(pool_in_by_week[index], 2)
        pool_out = round(pool_out_by_week[index], 2)
        total_in += pool_in
        total_out += pool_out
        net_flow = round(week.net_flow_gbp + pool_in - pool_out, 2)
        balance = round(balance + net_flow, 2)
        shortfall = round(max(0.0, minimum_cash_buffer_gbp - balance), 2)
        driver_tags = tuple(sorted({*week.driver_tags, "opportunity_pool"}))
        adjusted.append(
            ForecastWeek(
                week_index=week.week_index,
                week_start=week.week_start,
                week_end=week.week_end,
                ar_inflows_gbp=week.ar_inflows_gbp,
                ap_outflows_gbp=week.ap_outflows_gbp,
                payroll_outflows_gbp=week.payroll_outflows_gbp,
                tax_outflows_gbp=week.tax_outflows_gbp,
                treasury_override_inflows_gbp=week.treasury_override_inflows_gbp,
                treasury_override_outflows_gbp=week.treasury_override_outflows_gbp,
                opportunity_pool_inflows_gbp=pool_in,
                opportunity_pool_outflows_gbp=pool_out,
                net_flow_gbp=net_flow,
                projected_balance_gbp=balance,
                below_buffer=shortfall > 0,
                shortfall_gbp=shortfall,
                driver_tags=driver_tags,
            )
        )

    return adjusted, {
        "opportunity_pool_applied": True,
        "opportunity_pool_count": applied_count,
        "opportunity_pool_inflow_gbp": round(total_in, 2),
        "opportunity_pool_outflow_gbp": round(total_out, 2),
        "pool_linked_opportunity_ids": list(dict.fromkeys(linked_ids)),
    }


def _load_opportunity_pool(
    runtime: Any,
    *,
    spec: CashForecastGoal,
    goal: dict[str, Any],
) -> list[dict[str, Any]]:
    """Resolve opportunity pool from goal injection or parent sibling child runs."""
    if spec.opportunity_pool:
        return list(spec.opportunity_pool)

    injected = goal.get("opportunity_pool")
    if isinstance(injected, list) and injected:
        return [row for row in injected if isinstance(row, dict)]

    parent_run_id = spec.parent_run_id or goal.get("parent_run_id")
    if not parent_run_id:
        return []

    engine = getattr(runtime, "engine", None)
    if engine is None:
        return []

    from cfo_agent.orchestration.consolidate import extract_opportunity_pool_from_child_runs
    from cfo_agent.orchestration.migrate import load_child_agent_runs

    child_runs = load_child_agent_runs(engine, parent_run_id=str(parent_run_id))
    return extract_opportunity_pool_from_child_runs(child_runs)


def liquidity_pressure_score(
    *,
    max_shortfall_gbp: float,
    opening_balance_gbp: float,
    minimum_cash_buffer_gbp: float,
) -> float:
    denominator = max(opening_balance_gbp, minimum_cash_buffer_gbp, 1.0)
    return round(min(1.0, max(0.0, max_shortfall_gbp / denominator)), 4)


def select_pressure_weeks(
    weeks: list[ForecastWeek],
    *,
    min_shortfall_gbp: float,
    coverage_target: float = _TOP_N_COVERAGE_TARGET,
    max_weeks: int = _MAX_PRESSURE_WEEKS,
) -> list[PressureWeek]:
    candidates = [
        PressureWeek(
            week=week,
            payroll_outflows_gbp=week.payroll_outflows_gbp,
            tax_outflows_gbp=week.tax_outflows_gbp,
            treasury_override_outflows_gbp=week.treasury_override_outflows_gbp,
            driver_tags=week.driver_tags,
        )
        for week in weeks
        if week.below_buffer and week.shortfall_gbp >= min_shortfall_gbp
    ]
    if not candidates:
        return []

    ranked = sorted(candidates, key=lambda item: item.week.shortfall_gbp, reverse=True)
    total = sum(item.week.shortfall_gbp for item in ranked)
    if total <= 0:
        return ranked[:max_weeks]

    selected: list[PressureWeek] = []
    covered = 0.0
    for item in ranked:
        selected.append(item)
        covered = round(covered + item.week.shortfall_gbp, 2)
        if covered / total >= coverage_target or len(selected) >= max_weeks:
            break
    return selected


def format_forecast_id(as_of: datetime) -> str:
    """Product-style forecast identifier anchored to week-1 ISO week."""
    iso_year, iso_week, _ = week_1_start(as_of).isocalendar()
    return f"FCST-{iso_year}-W{iso_week:02d}"


def format_iso_week_label(week_start: date) -> str:
    iso_year, iso_week, _ = week_start.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def closing_balance_at_week(weeks: list[ForecastWeek], *, week_index: int) -> float:
    if not weeks:
        return 0.0
    target = next((week for week in weeks if week.week_index == week_index), None)
    if target is not None:
        return target.projected_balance_gbp
    return weeks[min(week_index, len(weeks)) - 1].projected_balance_gbp


def build_dips(weeks: list[ForecastWeek]) -> list[dict[str, Any]]:
    dips = [
        {
            "week_start": week.week_start.isoformat(),
            "projected_closing": week.projected_balance_gbp,
            "shortfall": week.shortfall_gbp,
            "drivers": list(week.driver_tags),
        }
        for week in weeks
        if week.below_buffer and week.shortfall_gbp > 0
    ]
    return sorted(dips, key=lambda item: item["shortfall"], reverse=True)


def lowest_cash_week_label(weeks: list[ForecastWeek]) -> str | None:
    if not weeks:
        return None
    lowest = min(weeks, key=lambda week: week.projected_balance_gbp)
    return format_iso_week_label(lowest.week_start)


def confidence_range_for(
    confidence: float,
    *,
    data_quality_issues: list[str] | None = None,
) -> dict[str, float]:
    spread = _CONFIDENCE_RANGE_BASE_SPREAD + 0.02 * len(data_quality_issues or [])
    spread = min(spread, 0.15)
    return {
        "low": round(max(0.0, confidence - spread), 2),
        "high": round(min(1.0, confidence + spread * 0.75), 2),
    }


def is_forecast_degraded(summary: dict[str, Any]) -> bool:
    """True when feeds are too stale for high-confidence opportunity emission."""
    if summary.get("data_stale"):
        return True
    dq_issues = summary.get("data_quality_issues") or []
    return "stale_bank_balance" in dq_issues


def _build_forecast_assumptions(
    *,
    goal: CashForecastGoal,
    summary: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ar_collection_rate": goal.ar_collection_rate,
        "ap_payment_rate": goal.ap_payment_rate,
        "management_ar_collection_rate": _scenario_goal_ar_rate(
            goal.ar_collection_rate,
            _SCENARIO_MANAGEMENT_AR_MULTIPLIER,
        ),
        "management_ap_payment_rate": round(
            min(1.0, goal.ap_payment_rate * _SCENARIO_MANAGEMENT_AP_MULTIPLIER),
            4,
        ),
        "stretch_ar_collection_rate": _scenario_goal_ar_rate(
            goal.ar_collection_rate,
            _SCENARIO_STRETCH_AR_MULTIPLIER,
        ),
        "stretch_ap_payment_rate": round(
            min(1.0, goal.ap_payment_rate * _SCENARIO_STRETCH_AP_MULTIPLIER),
            4,
        ),
        "balance_staleness_days": summary.get("balance_staleness_days"),
        "snapshot_lag_hours": summary.get("snapshot_lag_hours"),
        "ar_schedule_coverage_pct": summary.get("ar_schedule_coverage_pct"),
        "ap_schedule_coverage_pct": summary.get("ap_schedule_coverage_pct"),
        "rule_model_certainty": summary.get("rule_model_certainty"),
        "historical_forecast_error": summary.get("historical_forecast_error"),
    }


def _build_forecast_snapshot(
    *,
    goal: CashForecastGoal,
    as_of: datetime,
    weeks: list[ForecastWeek],
    management_weeks: list[ForecastWeek],
    stretch_weeks: list[ForecastWeek],
    forecast: dict[str, Any],
    summary: dict[str, Any],
    opportunities: list[dict[str, Any]],
    confidence: float | None,
) -> dict[str, Any]:
    base_week4 = closing_balance_at_week(weeks, week_index=_SCENARIO_SUMMARY_WEEK_INDEX)
    management_week4 = closing_balance_at_week(
        management_weeks,
        week_index=_SCENARIO_SUMMARY_WEEK_INDEX,
    )
    stretch_week4 = closing_balance_at_week(
        stretch_weeks,
        week_index=_SCENARIO_SUMMARY_WEEK_INDEX,
    )
    cash_uplift = round(max(0.0, management_week4 - base_week4), 2)
    resolved_confidence = confidence if confidence is not None else float(
        summary.get("rule_model_certainty") or 0.75
    )
    dq_issues = list(summary.get("data_quality_issues") or [])
    degraded = is_forecast_degraded(summary)
    if degraded:
        resolved_confidence = min(resolved_confidence, DEGRADED_CONFIDENCE_CAP)
    return {
        "forecast_id": format_forecast_id(as_of),
        "agent_id": CASH_FORECAST_AGENT_ID,
        "forecast_status": "degraded" if degraded else "ok",
        "forecast_summary": {
            "base_case_closing_cash_4_weeks": round(base_week4, 2),
            "management_case_closing_cash_4_weeks": round(management_week4, 2),
            "stretch_case_closing_cash_4_weeks": round(stretch_week4, 2),
            "cash_uplift_from_actions": cash_uplift,
            "lowest_cash_week": lowest_cash_week_label(weeks),
        },
        "min_buffer": goal.minimum_cash_buffer_gbp,
        "dips": build_dips(weeks),
        "linked_opportunities": _linked_opportunity_ids(
            pool=list(summary.get("opportunity_pool") or []),
            emitted_opportunities=opportunities,
        ),
        "confidence": round(resolved_confidence, 4),
        "confidence_range": confidence_range_for(
            resolved_confidence,
            data_quality_issues=dq_issues,
        ),
        "assumptions": _build_forecast_assumptions(goal=goal, summary=summary),
        "forecast": forecast,
    }


def _entity_scope_payload(spec: CashForecastGoal) -> dict[str, Any]:
    """Map goal entity scope to ledger read filters."""
    if spec.entities:
        return {"entities": list(spec.entities)}
    if spec.segment:
        return {"segment": spec.segment}
    return {}


def _invoke_cash_forecast_tool(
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
            allowed_tools=tuple(CASH_FORECAST_TOOLS),
        )
        return result.output
    except ToolExecutionError as exc:
        raise CashForecastToolFailure(tool_id, str(exc)) from exc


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


def _opening_balance_from_bank_records(
    records: list[dict[str, Any]],
    *,
    currency: str,
) -> tuple[float, date | None]:
    total = 0.0
    latest_date: date | None = None
    for row in records:
        if not _currency_matches(row.get("currency_code"), currency):
            continue
        total += float(row.get("available_balance") or row.get("current_balance") or 0.0)
        balance_date = _parse_event_date(row.get("balance_date"))
        if balance_date is not None and (latest_date is None or balance_date > latest_date):
            latest_date = balance_date
    return round(total, 2), latest_date


def _build_confidence_features(
    *,
    goal: CashForecastGoal,
    summary: dict[str, Any],
    as_of: datetime,
    historical_pattern_support: float,
    historical_pattern_meta: dict[str, Any] | None = None,
    historical_forecast_error: float | None = None,
    historical_forecast_error_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rule_model_certainty = float(summary.get("rule_model_certainty", 0.75))
    if historical_forecast_error is not None:
        rule_model_certainty = round(
            rule_model_certainty * 0.7 + historical_forecast_error * 0.3,
            4,
        )
    features: dict[str, Any] = {
        "forecast_horizon_weeks": goal.forecast_horizon_weeks,
        "opening_balance_gbp": summary.get("opening_balance_gbp"),
        "balance_staleness_days": summary.get("balance_staleness_days"),
        "ar_schedule_coverage_pct": summary.get("ar_schedule_coverage_pct"),
        "ap_schedule_coverage_pct": summary.get("ap_schedule_coverage_pct"),
        "payroll_event_count": summary.get("payroll_event_count"),
        "tax_event_count": summary.get("tax_event_count"),
        "treasury_override_event_count": summary.get("treasury_override_event_count"),
        "pressure_week_count": summary.get("pressure_week_count"),
        "max_shortfall_gbp": summary.get("max_shortfall_gbp"),
        "liquidity_pressure_score": summary.get("liquidity_pressure_score"),
        "ar_collection_rate_assumption": goal.ar_collection_rate,
        "snapshot_lag_hours": summary.get("snapshot_lag_hours"),
        "historical_pattern_support": historical_pattern_support,
        "rule_model_certainty": rule_model_certainty,
    }
    if historical_pattern_meta:
        features["historical_pattern_source"] = historical_pattern_meta.get("source")
    if historical_forecast_error is not None:
        features["historical_forecast_error"] = historical_forecast_error
    if historical_forecast_error_meta:
        features["historical_forecast_error_source"] = (
            historical_forecast_error_meta.get("source")
        )
        if historical_forecast_error_meta.get("mape") is not None:
            features["historical_forecast_error_mape"] = (
                historical_forecast_error_meta.get("mape")
            )
    return features


def _build_opportunity_payload(
    pressure: PressureWeek,
    *,
    goal: CashForecastGoal,
    confidence: float,
    owner_role: str,
    owner_name: str | None,
    owner_user_id: str | None,
    as_of: datetime,
) -> dict[str, Any]:
    week = pressure.week
    shortfall = week.shortfall_gbp
    buffer = goal.minimum_cash_buffer_gbp
    title = (
        f"Week {week.week_index} forecast shows £{shortfall:,.0f} shortfall "
        f"against minimum cash buffer"
    )
    driver_parts: list[str] = []
    if pressure.payroll_outflows_gbp > 0:
        driver_parts.append(f"payroll (£{pressure.payroll_outflows_gbp:,.0f})")
    if pressure.tax_outflows_gbp > 0:
        driver_parts.append(f"tax (£{pressure.tax_outflows_gbp:,.0f})")
    if pressure.treasury_override_outflows_gbp > 0:
        driver_parts.append(
            f"treasury override (£{pressure.treasury_override_outflows_gbp:,.0f})"
        )
    driver_text = " and ".join(driver_parts) if driver_parts else "scheduled outflows"
    recommendation = (
        f"Projected balance £{week.projected_balance_gbp:,.0f} on week ending "
        f"{week.week_end.isoformat()} falls £{shortfall:,.0f} below £{buffer:,.0f} buffer "
        f"after {driver_text}."
    )
    days_to_week = max(0, (week.week_start - week_1_start(as_of)).days)
    return {
        "title": title,
        "recommendation": recommendation,
        "estimated_cash_impact_gbp": shortfall,
        "impact_amount": shortfall,
        "impact_currency": goal.currency,
        "confidence": confidence,
        "segment": goal.segment,
        "tags": ["cash_forecast", "liquidity", f"week_{week.week_index}"],
        "category": "liquidity_shortfall",
        "product_category": _PRODUCT_CATEGORY_CASH_DIP_RISK,
        "time_to_realise_days": days_to_week,
        "pressure_week_index": week.week_index,
        "pressure_week_start": week.week_start.isoformat(),
        "pressure_week_end": week.week_end.isoformat(),
        "drivers": list(pressure.driver_tags),
        "projected_balance_gbp": week.projected_balance_gbp,
        "minimum_cash_buffer_gbp": buffer,
        "recommended_action": {
            "action_type": "liquidity_mitigation_plan",
            "summary": (
                f"Activate receivables sprint and defer discretionary AP by 5 days "
                f"to maintain minimum cash buffer of £{buffer:,.0f}."
            ),
            "owner_role": owner_role,
            "owner_name": owner_name,
            "owner_user_id": owner_user_id,
            "scope": [
                f"week:{week.week_index}",
                "mitigation:ar_acceleration",
                "mitigation:ap_deferral",
            ],
        },
    }


def _forecast_envelope(
    *,
    goal: CashForecastGoal,
    as_of: datetime,
    weeks: list[ForecastWeek],
    summary: dict[str, Any],
) -> dict[str, Any]:
    pressure_indices = [
        week.week_index for week in weeks if week.below_buffer and week.shortfall_gbp > 0
    ]
    return {
        "horizon_weeks": goal.forecast_horizon_weeks,
        "currency": goal.currency,
        "as_of": as_of.isoformat(),
        "opening_balance_gbp": summary.get("opening_balance_gbp"),
        "minimum_cash_buffer_gbp": goal.minimum_cash_buffer_gbp,
        "min_projected_balance_gbp": summary.get("min_projected_balance_gbp"),
        "max_shortfall_gbp": summary.get("max_shortfall_gbp"),
        "first_pressure_week_index": summary.get("first_pressure_week_index"),
        "pressure_week_count": summary.get("pressure_week_count"),
        "liquidity_pressure_score": summary.get("liquidity_pressure_score"),
        "assumptions": _build_forecast_assumptions(goal=goal, summary=summary),
        "weeks": [
            {
                "week_index": week.week_index,
                "week_start": week.week_start.isoformat(),
                "week_end": week.week_end.isoformat(),
                "ar_inflows_gbp": week.ar_inflows_gbp,
                "ap_outflows_gbp": week.ap_outflows_gbp,
                "payroll_outflows_gbp": week.payroll_outflows_gbp,
                "tax_outflows_gbp": week.tax_outflows_gbp,
                "treasury_override_inflows_gbp": week.treasury_override_inflows_gbp,
                "treasury_override_outflows_gbp": week.treasury_override_outflows_gbp,
                "opportunity_pool_inflows_gbp": week.opportunity_pool_inflows_gbp,
                "opportunity_pool_outflows_gbp": week.opportunity_pool_outflows_gbp,
                "driver_tags": list(week.driver_tags),
                "net_flow_gbp": week.net_flow_gbp,
                "projected_balance_gbp": week.projected_balance_gbp,
                "below_buffer": week.below_buffer,
                "shortfall_gbp": week.shortfall_gbp,
            }
            for week in weeks
        ],
        "pressure_weeks": pressure_indices,
    }


def _emit_forecast_evidence(
    runtime: Any,
    *,
    context: AgentContext,
    goal: CashForecastGoal,
    summary: dict[str, Any],
    pressure: PressureWeek,
) -> list[str]:
    evidence_ids: list[str] = []
    week = pressure.week
    try:
        week_output = _invoke_cash_forecast_tool(
            runtime,
            context=context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "record",
                "source_tool_id": "read_bank_balances",
                "payload": {
                    "kind": "forecast_week",
                    "week_index": week.week_index,
                    "projected_balance_gbp": week.projected_balance_gbp,
                    "shortfall_gbp": week.shortfall_gbp,
                    "minimum_cash_buffer_gbp": goal.minimum_cash_buffer_gbp,
                },
            },
        )
        evidence_ids.append(str(week_output["evidence_id"]))
    except CashForecastToolFailure as exc:
        logger.warning("Forecast week evidence emission failed: %s", exc)

    for account in summary.get("bank_accounts") or []:
        try:
            balance_output = _invoke_cash_forecast_tool(
                runtime,
                context=context,
                tool_id="emit_evidence",
                input_payload={
                    "kind": "record",
                    "source_tool_id": "read_bank_balances",
                    "payload": {
                        "account_number": account.get("account_number"),
                        "balance_date": account.get("balance_date"),
                        "available_balance": account.get("available_balance"),
                    },
                },
            )
            evidence_ids.append(str(balance_output["evidence_id"]))
        except CashForecastToolFailure as exc:
            logger.warning("Balance evidence emission failed: %s", exc)
    return evidence_ids


def _process_pressure_week(
    runtime: Any,
    *,
    context: AgentContext,
    goal: CashForecastGoal,
    summary: dict[str, Any],
    pressure: PressureWeek,
    approval_policy: ApprovalPolicy,
    confidence_policy: ConfidencePolicy,
) -> dict[str, Any]:
    from cfo_agent.forecast_variance.record import lookup_historical_forecast_error
    from cfo_agent.memory.record import lookup_historical_pattern_support

    evidence_ids = _emit_forecast_evidence(
        runtime,
        context=context,
        goal=goal,
        summary=summary,
        pressure=pressure,
    )

    pattern_support, pattern_meta = lookup_historical_pattern_support(
        runtime.engine,
        agent_id=context.agent_id,
        goal=goal.model_dump(),
    )
    forecast_error, forecast_error_meta = lookup_historical_forecast_error(
        runtime.engine,
        segment=goal.segment,
        currency=goal.currency,
    )
    confidence_output = _invoke_cash_forecast_tool(
        runtime,
        context=context,
        tool_id="score_confidence",
        input_payload={
            "features": _build_confidence_features(
                goal=goal,
                summary=summary,
                as_of=context.as_of,
                historical_pattern_support=pattern_support,
                historical_pattern_meta=pattern_meta,
                historical_forecast_error=forecast_error,
                historical_forecast_error_meta=forecast_error_meta,
            ),
            "weights": {
                "factor_weights": confidence_policy.factor_weights.as_dict(),
                "rollup_weights": confidence_policy.rollup_weights.as_dict(),
            },
        },
    )
    confidence = float(confidence_output["confidence"])
    if summary.get("data_quality_issues"):
        confidence = round(max(0.0, confidence - _DQ_PENALTY), 4)

    opportunity_payload = _build_opportunity_payload(
        pressure,
        goal=goal,
        confidence=confidence,
        owner_role=_DEFAULT_OWNER_ROLE,
        owner_name=_resolve_owner_name(runtime, role=_DEFAULT_OWNER_ROLE, segment=goal.segment),
        owner_user_id=_resolve_owner_user_id(
            runtime,
            role=_DEFAULT_OWNER_ROLE,
            segment=goal.segment,
        ),
        as_of=context.as_of,
    )
    opportunity_output = _invoke_cash_forecast_tool(
        runtime,
        context=context,
        tool_id="write_opportunity",
        input_payload={
            "opportunity": opportunity_payload,
            "evidence_ids": evidence_ids,
            "min_confidence_auto": approval_policy.min_confidence_auto,
            "min_cash_impact_gbp": approval_policy.min_impact_threshold,
        },
    )

    record: dict[str, Any] = {
        **opportunity_payload,
        "opportunity_id": opportunity_output["opportunity_id"],
        "status": opportunity_output["status"],
        "confidence_score_id": confidence_output["score_id"],
        "evidence_ids": evidence_ids,
    }

    if (
        pressure.week.shortfall_gbp >= _QUEUE_SHORTFALL_THRESHOLD_GBP
        and opportunity_output["status"] == "pending_approval"
    ):
        owner = (
            _APPROVAL_TIER_CONTROLLER
            if pressure.week.shortfall_gbp >= approval_policy.tier_routing_thresholds.get(
                "controller", _QUEUE_SHORTFALL_THRESHOLD_GBP
            )
            else _APPROVAL_TIER_TREASURY
        )
        approver = _resolve_directory_owner(runtime, role=owner, segment=goal.segment)
        try:
            queue_output = _invoke_cash_forecast_tool(
                runtime,
                context=context,
                tool_id="queue_action_for_human",
                input_payload={
                    "action_type": "review_opportunity",
                    "opportunity_id": opportunity_output["opportunity_id"],
                    "due_by": (context.as_of + timedelta(days=7)).isoformat(),
                    "owner": owner,
                    "payload": {
                        "title": opportunity_payload["title"],
                        "estimated_cash_impact_gbp": pressure.week.shortfall_gbp,
                        "confidence": confidence,
                        "category": "liquidity_shortfall",
                        "pressure_week_index": pressure.week.week_index,
                        "approval_owner": owner,
                        "approval_owner_name": approver.owner_name if approver else None,
                        "approval_owner_user_id": approver.user_id if approver else None,
                    },
                },
            )
            record["queue_id"] = queue_output["queue_id"]
            record["queue_status"] = queue_output["status"]
        except CashForecastToolFailure as queue_err:
            logger.error("Human intervention task routing failed: %s", queue_err)
            record["warnings"] = [f"Human intervention task routing failed: {queue_err}"]

    return record


class CashForecastAgent:
    """Deterministic 13-week cash forecast and liquidity shortfall detection."""

    def __init__(self, runtime: Any | None = None) -> None:
        self._runtime = runtime

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def id(self) -> str:
        return CASH_FORECAST_AGENT_ID

    @property
    def version(self) -> str:
        return CASH_FORECAST_AGENT_VERSION

    @property
    def inputs(self) -> list[AgentInputSpec]:
        return list(CASH_FORECAST_INPUTS)

    @property
    def tools(self) -> list[ToolBinding]:
        return list(CASH_FORECAST_TOOLS)

    @property
    def goal_schema(self) -> dict[str, Any]:
        return CashForecastGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["summary", "forecast", "opportunities"],
            "properties": {
                "summary": {"type": "object"},
                "forecast": {"type": "object"},
                "forecast_snapshot": {"type": "object"},
                "opportunities": {"type": "array"},
                "opportunity_count": {"type": "integer"},
            },
        }

    @property
    def triggers(self) -> list[Trigger]:
        return [
            ManualTrigger(),
            CronTrigger(
                expression=CASH_FORECAST_DAILY_CRON,
                timezone=CASH_FORECAST_CRON_TIMEZONE,
            ),
            *[
                EventTrigger(event_type=event_type)
                for event_type in sorted(SUPPORTED_CASH_FORECAST_EVENT_TYPES)
            ],
        ]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            min_confidence_auto=0.85,
            currency="GBP",
            min_impact_threshold=25_000,
            tier_routing_thresholds={"controller": 500_000, "cfo": 2_000_000},
        )

    @property
    def confidence_policy(self) -> ConfidencePolicy:
        return ConfidencePolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = CashForecastGoal.model_validate(goal)

        if self._runtime is None:
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.FAILED,
                started_at=started_at,
                finished_at=datetime.now(UTC),
                goal=goal,
                error="Agent runtime is not bound",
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
        except CashForecastToolFailure as exc:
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
        spec: CashForecastGoal,
        context: AgentContext,
        goal: dict[str, Any],
        started_at: datetime,
        snapshot_lag_hours: float,
        data_stale: bool,
    ) -> AgentRun:
        horizon_end = horizon_end_date(
            as_of=context.as_of,
            horizon_weeks=spec.forecast_horizon_weeks,
        )
        date_start = week_1_start(context.as_of).isoformat()
        date_end = horizon_end.isoformat()

        bank_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_bank_balances",
            input_payload={"currency_code": spec.currency, "limit": 500},
        )
        bank_records = bank_output.get("records", [])
        opening_balance, latest_balance_date = _opening_balance_from_bank_records(
            bank_records,
            currency=spec.currency,
        )

        summary: dict[str, Any] = {
            "snapshot_lag_hours": round(snapshot_lag_hours, 4),
            "data_stale": data_stale,
            "data_quality_issues": [],
            "bank_account_count": len(bank_records),
            "bank_accounts": bank_records,
            "opening_balance_gbp": opening_balance,
            "currency": spec.currency,
        }

        if not bank_records or opening_balance <= 0:
            summary["diagnostic"] = True
            summary["error_message"] = (
                "No treasury opening balance available for cash forecast."
            )
            summary["data_quality_issues"].append("missing_opening_balance")
            finished = datetime.now(UTC)
            diagnostic_forecast = _forecast_envelope(
                goal=spec,
                as_of=context.as_of,
                weeks=[],
                summary=summary,
            )
            return AgentRun(
                run_id=context.run_id,
                agent_id=self.id,
                agent_version=self.version,
                status=AgentRunStatus.COMPLETED,
                started_at=started_at,
                finished_at=finished,
                goal=goal,
                output={
                    "summary": summary,
                    "forecast": diagnostic_forecast,
                    "forecast_snapshot": _build_forecast_snapshot(
                        goal=spec,
                        as_of=context.as_of,
                        weeks=[],
                        management_weeks=[],
                        stretch_weeks=[],
                        forecast=diagnostic_forecast,
                        summary=summary,
                        opportunities=[],
                        confidence=None,
                    ),
                    "opportunities": [],
                    "opportunity_count": 0,
                },
            )

        if latest_balance_date is not None:
            summary["balance_staleness_days"] = (
                context.as_of.date() - latest_balance_date
            ).days
            if summary["balance_staleness_days"] > STALE_BANK_BALANCE_DAYS:
                summary["data_quality_issues"].append("stale_bank_balance")

        ar_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_ar_ledger",
            input_payload={"status": "open", "limit": 5000, **_entity_scope_payload(spec)},
        )
        ap_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_ap_ledger",
            input_payload={"limit": 5000, **_entity_scope_payload(spec)},
        )
        payroll_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_payroll_calendar",
            input_payload={
                "date_start": date_start,
                "date_end": date_end,
                "currency": spec.currency,
                "limit": 500,
            },
        )
        tax_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_tax_calendar",
            input_payload={
                "date_start": date_start,
                "date_end": date_end,
                "currency": spec.currency,
                "limit": 500,
            },
        )
        treasury_output = _invoke_cash_forecast_tool(
            self._runtime,
            context=context,
            tool_id="read_treasury_overrides",
            input_payload={
                "date_start": date_start,
                "date_end": date_end,
                "currency": spec.currency,
                "limit": 500,
                **_entity_scope_payload(spec),
            },
        )

        ar_records = ar_output.get("records", [])
        ap_records = ap_output.get("records", [])
        payroll_records = payroll_output.get("records", [])
        tax_records = tax_output.get("records", [])
        treasury_override_records = treasury_output.get("records", [])

        payment_run_calendar = _load_payment_run_calendar(
            self._runtime,
            as_of=context.as_of,
            segment=spec.segment,
        )
        summary["payment_run_calendar"] = payment_run_calendar

        weeks, schedule_metrics = build_forecast_weeks(
            as_of=context.as_of,
            horizon_weeks=spec.forecast_horizon_weeks,
            opening_balance_gbp=opening_balance,
            minimum_cash_buffer_gbp=spec.minimum_cash_buffer_gbp,
            ar_records=ar_records,
            ap_records=ap_records,
            payroll_records=payroll_records,
            tax_records=tax_records,
            goal=spec,
            payment_run_records=payment_run_calendar.get("runs") or [],
            treasury_override_records=treasury_override_records,
        )
        summary.update(schedule_metrics)

        opportunity_pool = _load_opportunity_pool(
            self._runtime,
            spec=spec,
            goal=goal,
        )
        weeks, pool_metrics = apply_opportunity_pool_overlay(
            weeks,
            opportunity_pool,
            as_of=context.as_of,
            minimum_cash_buffer_gbp=spec.minimum_cash_buffer_gbp,
        )
        summary.update(pool_metrics)
        summary["opportunity_pool"] = opportunity_pool

        scenario_kwargs = {
            "as_of": context.as_of,
            "horizon_weeks": spec.forecast_horizon_weeks,
            "opening_balance_gbp": opening_balance,
            "minimum_cash_buffer_gbp": spec.minimum_cash_buffer_gbp,
            "ar_records": ar_records,
            "ap_records": ap_records,
            "payroll_records": payroll_records,
            "tax_records": tax_records,
            "goal": spec,
            "payment_run_records": payment_run_calendar.get("runs") or [],
            "treasury_override_records": treasury_override_records,
        }
        management_weeks, _ = build_forecast_weeks(
            **scenario_kwargs,
            ar_collection_multiplier=_SCENARIO_MANAGEMENT_AR_MULTIPLIER,
            ap_payment_multiplier=_SCENARIO_MANAGEMENT_AP_MULTIPLIER,
        )
        stretch_weeks, _ = build_forecast_weeks(
            **scenario_kwargs,
            ar_collection_multiplier=_SCENARIO_STRETCH_AR_MULTIPLIER,
            ap_payment_multiplier=_SCENARIO_STRETCH_AP_MULTIPLIER,
        )

        ar_total = schedule_metrics["ar_total_count"]
        ap_total = schedule_metrics["ap_total_count"]
        summary["ar_schedule_coverage_pct"] = round(
            schedule_metrics["ar_with_due_date_count"] / ar_total if ar_total else 1.0,
            4,
        )
        summary["ap_schedule_coverage_pct"] = round(
            schedule_metrics["ap_with_due_date_count"] / ap_total if ap_total else 1.0,
            4,
        )
        if summary["ar_schedule_coverage_pct"] < 0.95:
            summary["data_quality_issues"].append("missing_ar_due_dates")
        if summary["ap_schedule_coverage_pct"] < 0.95:
            summary["data_quality_issues"].append("missing_ap_due_dates")
        if not payroll_records:
            summary["data_quality_issues"].append("empty_payroll_calendar")
        if not tax_records:
            summary["data_quality_issues"].append("empty_tax_calendar")

        projected_balances = [week.projected_balance_gbp for week in weeks]
        shortfalls = [week.shortfall_gbp for week in weeks if week.shortfall_gbp > 0]
        summary["min_projected_balance_gbp"] = (
            min(projected_balances) if projected_balances else opening_balance
        )
        summary["max_shortfall_gbp"] = round(max(shortfalls) if shortfalls else 0.0, 2)
        summary["pressure_week_count"] = sum(1 for week in weeks if week.below_buffer)
        first_pressure = next((week for week in weeks if week.below_buffer), None)
        summary["first_pressure_week_index"] = (
            first_pressure.week_index if first_pressure else None
        )
        summary["liquidity_pressure_score"] = liquidity_pressure_score(
            max_shortfall_gbp=summary["max_shortfall_gbp"],
            opening_balance_gbp=opening_balance,
            minimum_cash_buffer_gbp=spec.minimum_cash_buffer_gbp,
        )
        coverage_penalty = 0.0
        if summary["ar_schedule_coverage_pct"] < 0.8:
            coverage_penalty += 0.1
        if summary["ap_schedule_coverage_pct"] < 0.8:
            coverage_penalty += 0.1
        summary["rule_model_certainty"] = round(max(0.5, 0.9 - coverage_penalty), 4)

        from cfo_agent.forecast_variance.record import (
            lookup_historical_forecast_error,
            reconcile_prior_forecast_variance,
        )

        variance_metrics = reconcile_prior_forecast_variance(
            self._runtime.engine,
            current_run_id=context.run_id,
            as_of=context.as_of,
            segment=spec.segment,
            currency=spec.currency,
        )
        summary.update(variance_metrics)
        forecast_error, forecast_error_meta = lookup_historical_forecast_error(
            self._runtime.engine,
            segment=spec.segment,
            currency=spec.currency,
        )
        summary["historical_forecast_error"] = forecast_error
        summary["historical_forecast_error_meta"] = forecast_error_meta

        forecast_degraded = is_forecast_degraded(summary)
        summary["forecast_status"] = "degraded" if forecast_degraded else "ok"
        if forecast_degraded:
            summary["rule_model_certainty"] = min(
                summary["rule_model_certainty"],
                DEGRADED_CONFIDENCE_CAP,
            )
            summary["opportunities_suppressed"] = True

        selected_pressure = select_pressure_weeks(
            weeks,
            min_shortfall_gbp=spec.min_shortfall_gbp,
        )

        opportunities: list[dict[str, Any]] = []
        if not forecast_degraded:
            for pressure in selected_pressure:
                opportunities.append(
                    _process_pressure_week(
                        self._runtime,
                        context=context,
                        goal=spec,
                        summary=summary,
                        pressure=pressure,
                        approval_policy=self.approval_policy,
                        confidence_policy=self.confidence_policy,
                    )
                )

        forecast = _forecast_envelope(
            goal=spec,
            as_of=context.as_of,
            weeks=weeks,
            summary=summary,
        )
        primary_confidence = opportunities[0]["confidence"] if opportunities else None
        forecast_snapshot = _build_forecast_snapshot(
            goal=spec,
            as_of=context.as_of,
            weeks=weeks,
            management_weeks=management_weeks,
            stretch_weeks=stretch_weeks,
            forecast=forecast,
            summary=summary,
            opportunities=opportunities,
            confidence=primary_confidence,
        )
        output: dict[str, Any] = {
            "summary": summary,
            "forecast": forecast,
            "forecast_snapshot": forecast_snapshot,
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
            if any(opp.get("queue_id") for opp in opportunities):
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
