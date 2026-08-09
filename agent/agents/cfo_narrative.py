"""CFO Narrative Agent — synthesises executive commentary for board / dashboard.

Phase 37a: typed BoardPackSection contract + CFO approval route.
Phase 37b: bind ``get_kpi``, ``read_opportunities``, ``emit_evidence``,
``score_confidence``, ``queue_action_for_human``; invoke when runtime is bound.
Phase 37c: deterministic executive summary, cited KPI movements and opportunity
decision items, with a dashboard-safe compressed summary.
Phase 37d: cited cash-forecast risks, scenario impact and data-quality caveats.
Phase 37e: persisted sections and approved prior-pack structural grounding.
Phase 37f: monthly/event triggers, five-minute SLA and versioned regeneration.
Phase 37g: approved-only export and live dashboard approval state.
Phase 37h: optional provider-neutral LLM polish with numeric-claim verification.
Legacy ``dashboard_summary`` / ``board_pack_narrative`` strings are preserved.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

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
from cfo_agent.agent.registry import CFO_NARRATIVE_AGENT_ID
from cfo_agent.board_pack.polish import CfoNarrativePolisher, polish_narrative
from cfo_agent.orchestration.consolidate import (
    cash_impact_gbp,
    liquidity_shortfall_narrative_clause,
    opportunity_label,
)
from cfo_agent.scheduler.constants import (
    CFO_NARRATIVE_CRON_TIMEZONE,
    CFO_NARRATIVE_MONTHLY_CRON,
)
from cfo_agent.scheduler.sla import CFO_NARRATIVE_DRAFT_SLA_SECONDS
from cfo_agent.tools.contract import ToolExecutionError, ToolInvocation

logger = logging.getLogger(__name__)

CFO_NARRATIVE_AGENT_VERSION = "1.1.0"
_DETECTION_PHASE = "37h_cfo_narrative"

_DEFAULT_AUDIENCE = "board"
_DEFAULT_TONE = "executive_concise"
_DEFAULT_CURRENCY = "GBP"
_STATUS_PENDING_CFO = "pending_cfo_approval"
_NEVER_AUTO_CONFIDENCE = 1.0
_REVIEW_DUE_DAYS = 5
_DEFAULT_MIN_PENDING_IMPACT_GBP = 25_000.0
_DASHBOARD_SUMMARY_MAX_CHARS = 280
_MAX_DECISION_ITEMS = 5
_OPPORTUNITY_ID_PATTERN = re.compile(r"^OPP-[A-Za-z0-9._-]+$")
_SOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_DATA_QUALITY_THRESHOLD = 0.65
_DATA_QUALITY_WARNING_CONFIDENCE_FACTOR = 0.90
_DEFAULT_SECTION_ORDER: tuple[str, ...] = (
    "executive_summary",
    "movements",
    "cash_risks",
    "decision_items",
    "forecast_impact",
)

_KPI_IDS: tuple[str, ...] = ("dso", "dpo")
_KPI_LABELS: dict[str, str] = {
    "dso": "DSO",
    "dpo": "DPO",
}

CFO_NARRATIVE_TOOLS: tuple[ToolBinding, ...] = (
    ToolBinding(tool_id="get_kpi"),
    ToolBinding(tool_id="read_opportunities"),
    ToolBinding(tool_id="read_prior_board_packs"),
    ToolBinding(tool_id="emit_evidence"),
    ToolBinding(tool_id="score_confidence"),
    ToolBinding(tool_id="queue_action_for_human"),
)

BoardPackStatus = Literal["pending_cfo_approval", "approved", "published"]


def _normalise_section_order(raw: Any) -> list[str]:
    supplied = raw if isinstance(raw, (list, tuple)) else []
    order: list[str] = []
    for value in supplied:
        name = str(value).strip()
        if name in _DEFAULT_SECTION_ORDER and name not in order:
            order.append(name)
    order.extend(name for name in _DEFAULT_SECTION_ORDER if name not in order)
    return order


def _note_tool(tools_invoked: list[str], tool_id: str) -> None:
    """Record a tool id once (order-preserving) for telemetry-friendly summaries."""
    if tool_id not in tools_invoked:
        tools_invoked.append(tool_id)


def _format_data_quality_warning(raw: Any) -> str:
    """Coerce a warning into board-safe prose; never dump a dict ``repr``."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        for key in ("issue", "message", "warning", "text", "detail", "description"):
            value = raw.get(key)
            if value is not None and str(value).strip():
                code = raw.get("code") or raw.get("id")
                text = str(value).strip()
                if code and str(code).strip() and key == "description":
                    return f"{str(code).strip()}: {text}"
                return text
        code = raw.get("code") or raw.get("id")
        if code is not None and str(code).strip():
            return str(code).strip()
        return ""
    return str(raw).strip()


class BoardPackMovement(BaseModel):
    """A single KPI movement row in the board-pack section."""

    model_config = ConfigDict(frozen=True)

    label: str
    value: str
    driver: str = ""
    source_ref: str | None = None


class BoardPackDecisionItem(BaseModel):
    """A CFO decision item that must cite an opportunity ID (guardrail)."""

    model_config = ConfigDict(frozen=True)

    text: str
    opportunity_id: str = Field(..., pattern=_OPPORTUNITY_ID_PATTERN)
    impact_gbp: float | None = None
    time_to_realise_days: int | None = None


class BoardPackSection(BaseModel):
    """Canonical board-pack draft (product sample shape, Phase 37a+)."""

    model_config = ConfigDict(frozen=True)

    section_id: str
    month: str
    audience: str = _DEFAULT_AUDIENCE
    tone: str = _DEFAULT_TONE
    executive_summary: str = ""
    movements: list[BoardPackMovement] = Field(default_factory=list)
    cash_risks: str | None = None
    decision_items: list[BoardPackDecisionItem] = Field(default_factory=list)
    forecast_impact: str | None = None
    linked_opportunity_ids: list[str] = Field(default_factory=list)
    data_quality_caveats: list[str] = Field(default_factory=list)
    missing_sections: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence_range: dict[str, float] | None = None
    status: BoardPackStatus = _STATUS_PENDING_CFO
    section_order: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_SECTION_ORDER)
    )
    assumptions: dict[str, Any] = Field(default_factory=dict)

    @field_validator("section_order", mode="before")
    @classmethod
    def _validate_section_order(cls, value: Any) -> list[str]:
        return _normalise_section_order(value)


class CfoNarrativeGoal(BaseModel):
    """Goal payload from the orchestrator or a direct regenerate call."""

    model_config = ConfigDict(frozen=True)

    opportunities: list[dict[str, Any]] = Field(default_factory=list)
    total_cash_opportunity: float = 0.0
    currency: str = _DEFAULT_CURRENCY
    confidence_score: float = Field(default=0.0, ge=0.0, le=1.0)
    data_quality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    audience: str = _DEFAULT_AUDIENCE
    tone: str = _DEFAULT_TONE
    month: str | None = None
    segment: str | None = None
    parent_run_id: str | None = None
    revision_token: str | None = None
    # Optional cross-agent envelopes (populated in 37d; accepted early).
    forecast_snapshot: dict[str, Any] | None = None
    scenario: dict[str, Any] | None = None
    data_quality: dict[str, Any] | None = None
    data_quality_warnings: list[str] = Field(default_factory=list)

    @field_validator("revision_token")
    @classmethod
    def _validate_revision_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip()
        if not token or len(token) > 20 or _SOURCE_ID_PATTERN.fullmatch(token) is None:
            raise ValueError(
                "revision_token must be 1-20 letters, numbers, dots, underscores or hyphens"
            )
        return token

    @field_validator("data_quality_warnings", mode="before")
    @classmethod
    def _sanitize_data_quality_warnings(cls, value: Any) -> list[str]:
        if value is None:
            return []
        items = value if isinstance(value, list) else [value]
        out: list[str] = []
        for item in items:
            text = _format_data_quality_warning(item)
            if text and text not in out:
                out.append(text)
        return out


class CfoNarrativeOutput(BaseModel):
    """Typed run envelope — structured section + legacy dashboard strings."""

    model_config = ConfigDict(frozen=True)

    summary: dict[str, Any]
    board_pack_section: BoardPackSection
    board_pack_narrative: str
    dashboard_summary: str


class NarrativeToolFailure(Exception):
    """Raised when a bound tool invocation fails during narrative synthesis."""

    def __init__(self, tool_id: str, message: str) -> None:
        super().__init__(f"{tool_id} failed: {message}")
        self.tool_id = tool_id


def _default_month(as_of: datetime) -> str:
    return as_of.astimezone(UTC).strftime("%Y-%m")


def _section_id_for_month(month: str, revision_token: str | None = None) -> str:
    base = f"BP-{month}-WC"
    return f"{base}-{revision_token}" if revision_token else base


def narrative_revision_token(run_id: str) -> str:
    """Return a stable, validator-safe revision token for a regenerate run."""
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:12]
    return f"r{digest}"


def _linked_opportunity_ids(opportunities: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    for row in opportunities:
        raw = row.get("opportunity_id") or row.get("id")
        if raw is None or not str(raw).strip():
            continue
        oid = str(raw).strip()
        if oid not in ids:
            ids.append(oid)
    return ids


def _format_amount_gbp(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}£{abs(value):,.0f}"


def _format_kpi_value(value: Any, unit: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = (
            f"{float(value):,.0f}"
            if float(value).is_integer()
            else f"{float(value):,.2f}".rstrip("0").rstrip(".")
        )
    elif isinstance(value, str) and value.strip():
        number = value.strip()
    else:
        return None

    normalized_unit = str(unit or "").strip()
    if normalized_unit.lower() in {"day", "days"}:
        return f"{number}d"
    if normalized_unit in {"%", "percent", "percentage"}:
        return f"{number}%"
    return f"{number} {normalized_unit}".strip()


def _movement_value(row: dict[str, Any]) -> str | None:
    display = row.get("display_value")
    if isinstance(display, str) and display.strip():
        return display.strip()

    current = _format_kpi_value(row.get("value"), row.get("unit"))
    if current is None:
        return None
    trend = row.get("trend") or row.get("change_mom") or row.get("period_delta")
    if isinstance(trend, str) and trend.strip():
        return f"{current} ({trend.strip()})"
    return current


def _build_movements(
    kpi_snapshot: dict[str, Any],
) -> tuple[list[BoardPackMovement], list[str]]:
    movements: list[BoardPackMovement] = []
    missing: list[str] = []
    for kpi_id in _KPI_IDS:
        raw = kpi_snapshot.get(kpi_id)
        if not isinstance(raw, dict):
            missing.append(f"movements.{kpi_id}")
            continue
        value = _movement_value(raw)
        source_ref = raw.get("source_ref")
        if value is None or not isinstance(source_ref, str) or not source_ref.strip():
            missing.append(f"movements.{kpi_id}")
            continue
        driver = raw.get("driver")
        movements.append(
            BoardPackMovement(
                label=_KPI_LABELS.get(kpi_id, kpi_id.upper()),
                value=value,
                driver=driver.strip() if isinstance(driver, str) else "",
                source_ref=source_ref.strip(),
            )
        )
    return movements, missing


def _prior_movement_vocabulary(
    section: dict[str, Any],
) -> tuple[list[str], dict[str, str]]:
    movement_order: list[str] = []
    movement_labels: dict[str, str] = {}
    movements = section.get("movements")
    if not isinstance(movements, list):
        return movement_order, movement_labels
    for movement in movements:
        if not isinstance(movement, dict):
            continue
        source_ref = movement.get("source_ref")
        label = movement.get("label")
        if not isinstance(source_ref, str) or not source_ref.startswith("kpi:"):
            continue
        if source_ref not in movement_order:
            movement_order.append(source_ref)
        if isinstance(label, str) and label.strip():
            movement_labels[source_ref] = label.strip()[:80]
    return movement_order, movement_labels


def _style_from_prior_record(
    record: dict[str, Any],
    *,
    before_month: str,
) -> dict[str, Any] | None:
    if str(record.get("status") or "") not in {"approved", "published"}:
        return None
    prior_month = str(record.get("month") or "")
    if not prior_month or prior_month >= before_month:
        return None
    section = record.get("section") or record.get("board_pack_section")
    if not isinstance(section, dict):
        return None
    movement_order, movement_labels = _prior_movement_vocabulary(section)
    return {
        "section_id": str(
            record.get("section_id") or section.get("section_id") or ""
        ),
        "month": prior_month,
        "section_order": _normalise_section_order(
            record.get("section_order") or section.get("section_order")
        ),
        "movement_order": movement_order,
        "movement_labels": movement_labels,
    }


def _prior_pack_style(
    records: list[dict[str, Any]],
    *,
    before_month: str,
) -> dict[str, Any] | None:
    """Extract safe structural vocabulary from the newest approved prior pack."""
    for record in records:
        style = _style_from_prior_record(record, before_month=before_month)
        if style is not None:
            return style
    return None


def _apply_prior_movement_style(
    movements: list[BoardPackMovement],
    style: dict[str, Any] | None,
) -> list[BoardPackMovement]:
    if not style:
        return movements
    labels = style.get("movement_labels")
    order = style.get("movement_order")
    label_map = labels if isinstance(labels, dict) else {}
    order_list = order if isinstance(order, list) else []

    styled = [
        movement.model_copy(
            update={"label": label_map.get(movement.source_ref, movement.label)}
        )
        for movement in movements
    ]
    rank = {source_ref: index for index, source_ref in enumerate(order_list)}
    original_rank = {
        movement.source_ref: index for index, movement in enumerate(styled)
    }
    return sorted(
        styled,
        key=lambda movement: (
            rank.get(movement.source_ref, len(rank)),
            original_rank.get(movement.source_ref, len(styled)),
        ),
    )


def _opportunity_id(row: dict[str, Any]) -> str | None:
    """Prefer human display ids (OPP-*) so decision items can be persisted."""
    for key in ("display_id", "opportunity_id", "id"):
        raw = row.get(key)
        if raw is None:
            continue
        opportunity_id = str(raw).strip()
        if _OPPORTUNITY_ID_PATTERN.fullmatch(opportunity_id) is not None:
            return opportunity_id
    return None


def _decision_action(row: dict[str, Any]) -> str:
    action = ""
    recommended = row.get("recommended_action")
    if isinstance(recommended, dict):
        for key in ("summary", "text", "description", "action_type"):
            value = recommended.get(key)
            if isinstance(value, str) and value.strip():
                action = value.strip().replace("_", " ")
                break
    elif isinstance(recommended, str) and recommended.strip():
        action = recommended.strip()
    if not action:
        action = opportunity_label(row).strip()
    if action.lower().startswith("approve "):
        return action[8:].strip()
    return action


def _coerce_time_to_realise_days(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        days = int(value)
    except (TypeError, ValueError):
        return None
    return days if days >= 0 else None


def _build_decision_items(
    opportunities: list[dict[str, Any]],
) -> list[BoardPackDecisionItem]:
    candidates: list[tuple[float, float, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in opportunities:
        opportunity_id = _opportunity_id(row)
        if opportunity_id is None or opportunity_id in seen:
            continue
        seen.add(opportunity_id)
        signed_impact = cash_impact_gbp(row)
        candidates.append(
            (abs(signed_impact), signed_impact, opportunity_id, row)
        )
    candidates.sort(key=lambda item: (-item[0], item[2]))

    decisions: list[BoardPackDecisionItem] = []
    for _magnitude, signed_impact, opportunity_id, row in candidates[
        :_MAX_DECISION_ITEMS
    ]:
        days = _coerce_time_to_realise_days(row.get("time_to_realise_days"))
        qualifiers = [opportunity_id]
        if signed_impact != 0:
            qualifiers.append(_format_amount_gbp(signed_impact))
        if days is not None:
            qualifiers.append(f"{days}d")
        decisions.append(
            BoardPackDecisionItem(
                text=f"Approve {_decision_action(row)} ({', '.join(qualifiers)}).",
                opportunity_id=opportunity_id,
                impact_gbp=signed_impact if signed_impact != 0 else None,
                time_to_realise_days=days,
            )
        )
    return decisions


def _build_executive_summary(
    *,
    opportunities: list[dict[str, Any]],
    total_cash_opportunity: float,
    currency: str,
    movements: list[BoardPackMovement],
    missing_movements: list[str],
) -> str:
    """Build cited deterministic prose without synthesising absent figures."""
    sentences: list[str] = []
    if opportunities:
        noun = "opportunity" if len(opportunities) == 1 else "opportunities"
        sentences.append(
            f"Working-capital actions identify {currency} "
            f"{total_cash_opportunity:,.0f} of potential cash impact across "
            f"{len(opportunities)} {noun}."
        )
        top = max(opportunities, key=lambda row: abs(cash_impact_gbp(row)))
        top_id = _opportunity_id(top)
        top_impact = cash_impact_gbp(top)
        if top_id and top_impact != 0:
            sentences.append(
                f"The largest decision is {_format_amount_gbp(top_impact)} for "
                f"{opportunity_label(top)} ({top_id})."
            )
    else:
        sentences.append(
            "No approved or material pending working-capital opportunities are available."
        )

    if movements:
        movement_text = "; ".join(
            f"{movement.label} {movement.value} [{movement.source_ref}]"
            for movement in movements
        )
        sentences.append(f"Current KPI position: {movement_text}.")
    if missing_movements:
        labels = ", ".join(item.rsplit(".", 1)[-1].upper() for item in missing_movements)
        sentences.append(f"{labels} movement unavailable from the KPI feed.")

    liquidity_line = liquidity_shortfall_narrative_clause(opportunities)
    if liquidity_line:
        sentences.append(liquidity_line.strip())
    return " ".join(sentences)


def _build_dashboard_summary(
    *,
    opportunities: list[dict[str, Any]],
    total_cash_opportunity: float,
    currency: str,
    decision_count: int,
) -> str:
    if not opportunities:
        return "No approved or material pending working-capital opportunities are available."
    top = max(opportunities, key=lambda row: abs(cash_impact_gbp(row)))
    top_id = _opportunity_id(top)
    top_suffix = f"; top: {top_id} — {opportunity_label(top)}" if top_id else ""
    noun = "opportunity" if len(opportunities) == 1 else "opportunities"
    decision_noun = "decision" if decision_count == 1 else "decisions"
    summary = (
        f"{currency} {total_cash_opportunity:,.0f} potential cash impact across "
        f"{len(opportunities)} {noun}; {decision_count} CFO {decision_noun}{top_suffix}."
    )
    liquidity = liquidity_shortfall_narrative_clause(opportunities).strip()
    if liquidity:
        summary = f"{summary} {liquidity}"
    if len(summary) <= _DASHBOARD_SUMMARY_MAX_CHARS:
        return summary
    return f"{summary[: _DASHBOARD_SUMMARY_MAX_CHARS - 1].rstrip()}…"


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _source_ref(prefix: str, raw_id: Any) -> str | None:
    if raw_id is None:
        return None
    source_id = str(raw_id).strip()
    if _SOURCE_ID_PATTERN.fullmatch(source_id) is None:
        return None
    return f"{prefix}:{source_id}"


def _forecast_snapshot(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    nested = raw.get("forecast_snapshot")
    if isinstance(nested, dict):
        return nested
    return raw


def _latest_agent_output(engine: Any, agent_id: str) -> dict[str, Any] | None:
    """Best-effort load of the newest agent_run.output for cross-agent hydration."""
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        """
                        SELECT output
                        FROM agent_run
                        WHERE agent_id = :agent_id
                        ORDER BY finished_at DESC NULLS LAST, started_at DESC
                        LIMIT 1
                        """
                    ),
                    {"agent_id": agent_id},
                )
                .mappings()
                .first()
            )
    except Exception:  # noqa: BLE001 — hydration must never fail the narrative run
        return None
    if not row:
        return None
    output = row.get("output")
    return output if isinstance(output, dict) else None


def _scenario_snapshot(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    nested = raw.get("scenario")
    if isinstance(nested, dict):
        return nested
    return raw


def _largest_valid_dip(dips: list[Any]) -> tuple[float, dict[str, Any]] | None:
    candidates: list[tuple[float, dict[str, Any]]] = []
    for item in dips:
        if not isinstance(item, dict):
            continue
        shortfall = _finite_float(
            item.get("shortfall")
            if item.get("shortfall") is not None
            else item.get("shortfall_gbp")
        )
        if shortfall is not None and shortfall > 0:
            candidates.append((shortfall, item))
    return max(candidates, key=lambda item: item[0]) if candidates else None


def _cash_risk_details(
    snapshot: dict[str, Any],
    dip: dict[str, Any],
) -> str:
    details: list[str] = []
    min_buffer = _finite_float(snapshot.get("min_buffer"))
    if min_buffer is not None:
        details.append(f"minimum buffer {_format_amount_gbp(min_buffer)}")
    projected_closing = _finite_float(
        dip.get("projected_closing")
        if dip.get("projected_closing") is not None
        else dip.get("projected_closing_gbp")
    )
    if projected_closing is not None:
        details.append(f"projected closing cash {_format_amount_gbp(projected_closing)}")
    drivers = dip.get("drivers")
    if isinstance(drivers, list):
        clean_drivers = [
            str(driver).strip().replace("_", " ")
            for driver in drivers
            if str(driver).strip()
        ]
        if clean_drivers:
            details.append(f"drivers {', '.join(clean_drivers[:3])}")
    return "; ".join(details)


def _build_cash_risks(
    raw_forecast: dict[str, Any] | None,
) -> tuple[str | None, str | None]:
    snapshot = _forecast_snapshot(raw_forecast)
    if snapshot is None:
        return None, None
    source_ref = _source_ref("forecast", snapshot.get("forecast_id"))
    dips = snapshot.get("dips")
    if not isinstance(dips, list):
        return None, source_ref
    if not dips:
        if source_ref is None:
            return None, None
        return (
            f"No minimum cash-buffer breach is projected [{source_ref}].",
            source_ref,
        )

    largest_dip = _largest_valid_dip(dips)
    if largest_dip is None or source_ref is None:
        return None, source_ref

    shortfall, dip = largest_dip
    week_start = str(dip.get("week_start") or "").strip()
    citation = source_ref
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", week_start):
        citation = f"{source_ref}#dip:{week_start}"
    period = f" w/c {week_start}" if week_start else ""
    sentence = (
        f"Short-term cash dip projected{period}: "
        f"{_format_amount_gbp(shortfall)} below the minimum cash buffer"
    )
    details = _cash_risk_details(snapshot, dip)
    if details:
        sentence += f"; {details}"
    return f"{sentence} [{citation}].", citation


def _build_forecast_impact(
    raw_scenario: dict[str, Any] | None,
) -> tuple[str | None, str | None]:
    scenario = _scenario_snapshot(raw_scenario)
    if scenario is None:
        return None, None
    source_ref = _source_ref("scenario", scenario.get("scenario_id"))
    total_impact = _finite_float(scenario.get("total_cash_impact"))
    if source_ref is None or total_impact is None:
        return None, source_ref

    raw_name = scenario.get("scenario_name")
    scenario_name = (
        raw_name.strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else "Management case"
    )
    sentence = (
        f"{scenario_name} indicates {_format_amount_gbp(total_impact)} "
        "of modelled cash impact"
    )
    horizon = _coerce_time_to_realise_days(scenario.get("time_horizon_days"))
    if horizon is not None:
        sentence += f" over {horizon} days"

    confidence_range = scenario.get("confidence_range")
    if isinstance(confidence_range, dict):
        low = _finite_float(confidence_range.get("low"))
        high = _finite_float(confidence_range.get("high"))
        if low is not None and high is not None:
            sentence += (
                f"; scenario range {_format_amount_gbp(low)} to "
                f"{_format_amount_gbp(high)}"
            )
    return f"{sentence} [{source_ref}].", source_ref


def _data_quality_score(spec: CfoNarrativeGoal) -> float | None:
    if isinstance(spec.data_quality, dict):
        for key in ("overall_score", "data_quality_score"):
            if key in spec.data_quality:
                score = _finite_float(spec.data_quality.get(key))
                if score is not None:
                    return max(0.0, min(1.0, score))
    # The legacy scalar defaults to 0.0 and is commonly round-tripped through
    # model_dump(), so zero cannot distinguish "missing" from an actual score.
    # Canonical ``data_quality`` envelopes can represent an explicit zero.
    if spec.data_quality_score > 0:
        return float(spec.data_quality_score)
    return None


def _append_unique(rows: list[str], value: str) -> None:
    if value and value not in rows:
        rows.append(value)


def _envelope_data_quality_caveats(data_quality: dict[str, Any] | None) -> list[str]:
    if not isinstance(data_quality, dict):
        return []
    caveats: list[str] = []
    raw_warnings = data_quality.get("warnings")
    if isinstance(raw_warnings, list):
        for warning in raw_warnings:
            _append_unique(caveats, _format_data_quality_warning(warning))
    if str(data_quality.get("status") or "") == "failed":
        _append_unique(
            caveats,
            _format_data_quality_warning(data_quality.get("recommendation")),
        )
    return caveats


def _data_quality_caveats(
    spec: CfoNarrativeGoal,
    forecast: dict[str, Any] | None,
) -> list[str]:
    caveats = list(spec.data_quality_warnings)
    for caveat in _envelope_data_quality_caveats(spec.data_quality):
        _append_unique(caveats, caveat)

    score = _data_quality_score(spec)
    if score is not None and score < _DATA_QUALITY_THRESHOLD:
        warning = (
            f"data_quality_score={score:.2f} below product threshold "
            f"{_DATA_QUALITY_THRESHOLD:.2f}"
        )
        _append_unique(caveats, warning)

    snapshot = _forecast_snapshot(forecast)
    if (
        isinstance(snapshot, dict)
        and str(snapshot.get("forecast_status") or "").lower() == "degraded"
    ):
        _append_unique(
            caveats,
            "Cash forecast is degraded; liquidity-risk timing may be incomplete.",
        )
    return caveats


def _data_quality_missing_sections(spec: CfoNarrativeGoal) -> list[str]:
    if not isinstance(spec.data_quality, dict):
        score = _data_quality_score(spec)
        return ["data_quality"] if score is not None and score < _DATA_QUALITY_THRESHOLD else []

    missing: list[str] = []
    score = _data_quality_score(spec)
    if (
        str(spec.data_quality.get("status") or "") == "failed"
        or (score is not None and score < _DATA_QUALITY_THRESHOLD)
    ):
        missing.append("data_quality")
    dataset_scores = spec.data_quality.get("dataset_scores")
    if isinstance(dataset_scores, dict):
        for dataset, raw_score in sorted(dataset_scores.items()):
            dataset_score = _finite_float(raw_score)
            safe_name = str(dataset).strip().replace(" ", "_")
            if (
                dataset_score is not None
                and dataset_score < _DATA_QUALITY_THRESHOLD
                and _SOURCE_ID_PATTERN.fullmatch(safe_name) is not None
            ):
                missing.append(f"data_quality.{safe_name}")
    return missing


def _has_qualitative_quality_warning(
    spec: CfoNarrativeGoal,
    forecast: dict[str, Any] | None,
) -> bool:
    if spec.data_quality_warnings:
        return True
    if isinstance(spec.data_quality, dict):
        warnings = spec.data_quality.get("warnings")
        if isinstance(warnings, list) and bool(warnings):
            return True
        if (
            str(spec.data_quality.get("status") or "") == "failed"
            and bool(spec.data_quality.get("recommendation"))
        ):
            return True
    snapshot = _forecast_snapshot(forecast)
    return bool(
        isinstance(snapshot, dict)
        and str(snapshot.get("forecast_status") or "").lower() == "degraded"
    )


def _adjust_confidence_for_data_quality(
    confidence: float,
    *,
    spec: CfoNarrativeGoal,
    apply_warning_penalty: bool,
) -> float:
    adjusted = float(confidence)
    score = _data_quality_score(spec)
    if score is not None:
        adjusted = min(adjusted, score)
    if apply_warning_penalty:
        adjusted *= _DATA_QUALITY_WARNING_CONFIDENCE_FACTOR
    return round(max(0.0, min(1.0, adjusted)), 4)


def _section_confidence_range(
    confidence: float,
    raw_forecast: dict[str, Any] | None,
) -> dict[str, float] | None:
    snapshot = _forecast_snapshot(raw_forecast)
    raw_range = snapshot.get("confidence_range") if isinstance(snapshot, dict) else None
    if not isinstance(raw_range, dict):
        return None
    low = _finite_float(raw_range.get("low"))
    high = _finite_float(raw_range.get("high"))
    if low is None or high is None or not (0 <= low <= 1 and 0 <= high <= 1):
        return None
    return {
        "low": round(min(low, confidence), 4),
        "base": round(confidence, 4),
        "high": round(max(confidence, high), 4),
    }


def _section_missing_content(
    *,
    movement_gaps: list[str],
    cash_risks: str | None,
    forecast_impact: str | None,
    decision_items: list[BoardPackDecisionItem],
    spec: CfoNarrativeGoal,
) -> list[str]:
    missing = list(movement_gaps)
    missing.extend(
        name
        for name, value in (
            ("cash_risks", cash_risks),
            ("forecast_impact", forecast_impact),
            ("decision_items", decision_items),
        )
        if not value
    )
    missing.extend(_data_quality_missing_sections(spec))
    return missing


def _build_board_pack_section(
    *,
    spec: CfoNarrativeGoal,
    month: str,
    opportunities: list[dict[str, Any]],
    total_cash_opportunity: float,
    confidence: float,
    tools_engaged: bool,
    kpi_snapshot: dict[str, Any],
    prior_board_packs: list[dict[str, Any]],
) -> BoardPackSection:
    linked = _linked_opportunity_ids(opportunities)
    movements, movement_gaps = _build_movements(kpi_snapshot)
    prior_style = _prior_pack_style(prior_board_packs, before_month=month)
    movements = _apply_prior_movement_style(movements, prior_style)
    decision_items = _build_decision_items(opportunities)
    cash_risks, forecast_ref = _build_cash_risks(spec.forecast_snapshot)
    forecast_impact, scenario_ref = _build_forecast_impact(spec.scenario)
    missing = _section_missing_content(
        movement_gaps=movement_gaps,
        cash_risks=cash_risks,
        forecast_impact=forecast_impact,
        decision_items=decision_items,
        spec=spec,
    )

    caveats = _data_quality_caveats(spec, spec.forecast_snapshot)
    confidence = _adjust_confidence_for_data_quality(
        confidence,
        spec=spec,
        apply_warning_penalty=_has_qualitative_quality_warning(
            spec,
            spec.forecast_snapshot,
        ),
    )
    narrative = _build_executive_summary(
        opportunities=opportunities,
        total_cash_opportunity=total_cash_opportunity,
        currency=spec.currency,
        movements=movements,
        missing_movements=movement_gaps,
    )
    if cash_risks:
        narrative = f"{narrative} {cash_risks}"
    if forecast_impact:
        narrative = f"{narrative} {forecast_impact}"

    numbers_from = ["orchestrator_consolidated_opportunities"]
    if tools_engaged:
        numbers_from = ["read_opportunities", "get_kpi", *numbers_from]
    if _forecast_snapshot(spec.forecast_snapshot):
        numbers_from.append("forecast_snapshot")
    if _scenario_snapshot(spec.scenario):
        numbers_from.append("scenario")
    if spec.data_quality or spec.data_quality_warnings:
        numbers_from.append("data_quality")

    citations = [
        *[movement.source_ref for movement in movements if movement.source_ref],
        *[f"opp:{item.opportunity_id}" for item in decision_items],
    ]
    for source_ref in (forecast_ref, scenario_ref):
        if source_ref and source_ref not in citations:
            citations.append(source_ref)

    return BoardPackSection(
        section_id=_section_id_for_month(month, spec.revision_token),
        month=month,
        audience=spec.audience,
        tone=spec.tone,
        executive_summary=narrative,
        movements=movements,
        cash_risks=cash_risks,
        decision_items=decision_items,
        forecast_impact=forecast_impact,
        linked_opportunity_ids=linked,
        data_quality_caveats=caveats,
        missing_sections=missing,
        confidence=confidence,
        confidence_range=_section_confidence_range(
            confidence,
            spec.forecast_snapshot,
        ),
        status=_STATUS_PENDING_CFO,
        section_order=(
            prior_style["section_order"]
            if prior_style
            else list(_DEFAULT_SECTION_ORDER)
        ),
        assumptions={
            "numbers_from": numbers_from,
            "fabricated_figures": False,
            "auto_publish_disabled": True,
            "approval_route": "cfo",
            "detection_phase": _DETECTION_PHASE,
            "builder": "deterministic_37h",
            "kpi_snapshot": kpi_snapshot,
            "tools_engaged": tools_engaged,
            "citations": citations,
            "prior_pack_grounding": (
                {
                    "section_id": prior_style["section_id"],
                    "month": prior_style["month"],
                    "structural_only": True,
                }
                if prior_style
                else None
            ),
        },
    )


def _invoke_tool(
    runtime: Any,
    agent: "CfoNarrativeAgent",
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
        raise NarrativeToolFailure(tool_id, str(exc)) from exc


def _safe_invoke(
    runtime: Any,
    agent: "CfoNarrativeAgent",
    context: AgentContext,
    *,
    tool_id: str,
    input_payload: dict[str, Any],
) -> dict[str, Any] | None:
    try:
        return _invoke_tool(
            runtime,
            agent,
            context,
            tool_id=tool_id,
            input_payload=input_payload,
        )
    except Exception as exc:  # noqa: BLE001 - tool path is best-effort in 37b
        logger.debug("narrative tool %s skipped: %s", tool_id, exc)
        return None


def _total_cash(opportunities: list[dict[str, Any]], fallback: float) -> float:
    if not opportunities:
        return float(fallback)
    return round(sum(cash_impact_gbp(row) for row in opportunities), 2)


class CfoNarrativeAgent:
    """Deterministic narrative synthesiser (LLM polish optional in Phase 37h)."""

    def __init__(
        self,
        runtime: Any | None = None,
        *,
        narrative_polisher: CfoNarrativePolisher | None = None,
        llm_enabled: bool | None = None,
    ) -> None:
        self._runtime = runtime
        self._narrative_polisher = narrative_polisher
        self._llm_enabled = (
            config.CFO_NARRATIVE_LLM_ENABLED
            if llm_enabled is None
            else bool(llm_enabled)
        )

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    def bind_narrative_polisher(
        self,
        polisher: CfoNarrativePolisher | None,
        *,
        llm_enabled: bool | None = None,
    ) -> None:
        """Bind the composition-root provider without coupling to its implementation."""
        self._narrative_polisher = polisher
        if llm_enabled is not None:
            self._llm_enabled = bool(llm_enabled)

    @property
    def llm_active(self) -> bool:
        """True only when polish is enabled and a provider is bound."""
        return self._llm_enabled and self._narrative_polisher is not None

    @property
    def id(self) -> str:
        return CFO_NARRATIVE_AGENT_ID

    @property
    def version(self) -> str:
        return CFO_NARRATIVE_AGENT_VERSION

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        # Orchestrator injects the goal; hydrator inputs remain unused in 37b.
        return ()

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return CFO_NARRATIVE_TOOLS

    @property
    def goal_schema(self) -> dict[str, Any]:
        return CfoNarrativeGoal.model_json_schema()

    @property
    def output_schema(self) -> dict[str, Any]:
        return CfoNarrativeOutput.model_json_schema()

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [
            CronTrigger(
                expression=CFO_NARRATIVE_MONTHLY_CRON,
                timezone=CFO_NARRATIVE_CRON_TIMEZONE,
            ),
            EventTrigger(event_type="opportunity.approved"),
            EventTrigger(event_type="opportunity.completed"),
            ManualTrigger(),
        ]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy(
            default_route="cfo",
            min_confidence_auto=_NEVER_AUTO_CONFIDENCE,
            currency=_DEFAULT_CURRENCY,
            min_impact_threshold=0,
        )

    @property
    def confidence_policy(self) -> ConfidencePolicy:
        return ConfidencePolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        spec = CfoNarrativeGoal.model_validate(goal)
        month = (spec.month or "").strip() or _default_month(context.as_of)

        tools_invoked: list[str] = []
        kpi_snapshot: dict[str, Any] = {}
        store_opportunities: list[dict[str, Any]] = []
        prior_board_packs: list[dict[str, Any]] = []
        evidence_id: str | None = None
        queue_id: str | None = None
        persisted_section_id: str | None = None
        scored_confidence: float | None = None
        tools_engaged = False

        if self._runtime is not None:
            tools_engaged = True
            # Single list owned by run(); helpers mutate via _note_tool (unique).
            store_opportunities = self._load_store_opportunities(
                context, spec=spec, tools_invoked=tools_invoked
            )
            kpi_snapshot = self._load_kpi_snapshot(
                context, spec=spec, tools_invoked=tools_invoked
            )
            prior_board_packs = self._load_prior_board_packs(
                context,
                spec=spec,
                month=month,
                tools_invoked=tools_invoked,
            )
            # Manual regenerate / cron often omit cross-agent envelopes — hydrate
            # from the latest specialist runs so cash risks + forecast impact fill.
            spec = self._hydrate_cross_agent_inputs(spec, tools_invoked=tools_invoked)

        # Goal-injected opportunities (orchestrator) remain authoritative for the
        # prose when present; regenerate-without-goal uses the store filter.
        if spec.opportunities:
            opportunities = list(spec.opportunities)
            opportunity_source = "goal"
        else:
            opportunities = store_opportunities
            opportunity_source = "read_opportunities"

        total = (
            float(spec.total_cash_opportunity)
            if spec.opportunities
            else _total_cash(opportunities, spec.total_cash_opportunity)
        )

        if self._runtime is not None:
            evidence_id = self._emit_tool_evidence(
                context,
                spec=spec,
                opportunities=opportunities,
                opportunity_source=opportunity_source,
                kpi_snapshot=kpi_snapshot,
                prior_board_packs=prior_board_packs,
                tools_invoked=tools_invoked,
            )
            scored_confidence = self._score_run_confidence(
                context,
                opportunity_count=len(opportunities),
                kpi_snapshot=kpi_snapshot,
                evidence_id=evidence_id,
                tools_invoked=tools_invoked,
            )

        confidence = (
            scored_confidence
            if scored_confidence is not None
            else float(spec.confidence_score)
        )
        section = _build_board_pack_section(
            spec=spec,
            month=month,
            opportunities=opportunities,
            total_cash_opportunity=total,
            confidence=confidence,
            tools_engaged=tools_engaged,
            kpi_snapshot=kpi_snapshot,
            prior_board_packs=prior_board_packs,
        )
        section = self._polish_section(section)
        dashboard_summary = _build_dashboard_summary(
            opportunities=opportunities,
            total_cash_opportunity=total,
            currency=spec.currency,
            decision_count=len(section.decision_items),
        )

        if self._runtime is not None:
            persisted_section_id = self._persist_section(
                context,
                spec=spec,
                section=section,
            )
            queue_id = self._queue_cfo_review(
                context,
                section=section,
                persisted_board_pack_section_id=persisted_section_id,
                tools_invoked=tools_invoked,
            )

        output = CfoNarrativeOutput(
            summary={
                "detection_phase": _DETECTION_PHASE,
                "month": month,
                "section_id": section.section_id,
                "status": section.status,
                "opportunity_count": len(opportunities),
                "linked_opportunity_count": len(section.linked_opportunity_ids),
                "missing_section_count": len(section.missing_sections),
                "audience": spec.audience,
                "tone": spec.tone,
                "confidence_score": section.confidence,
                "approval_route": "cfo",
                "auto_publish_disabled": True,
                "revision_token": spec.revision_token,
                "draft_sla_seconds": CFO_NARRATIVE_DRAFT_SLA_SECONDS,
                "tools_engaged": tools_engaged,
                "tools_invoked": tools_invoked,
                "opportunity_source": opportunity_source,
                "store_opportunity_count": len(store_opportunities),
                "kpi_snapshot": kpi_snapshot,
                "prior_board_pack_count": len(prior_board_packs),
                "prior_pack_source_id": (
                    section.assumptions.get("prior_pack_grounding") or {}
                ).get("section_id"),
                "board_pack_persisted": persisted_section_id is not None,
                "persisted_board_pack_section_id": persisted_section_id,
                "evidence_id": evidence_id,
                "queue_id": queue_id,
                "llm_polish": section.assumptions.get("llm_polish"),
                "llm_polish_applied": bool(
                    (section.assumptions.get("llm_polish") or {}).get("applied")
                ),
            },
            board_pack_section=section,
            board_pack_narrative=section.executive_summary,
            dashboard_summary=dashboard_summary,
        )
        finished_at = datetime.now(UTC)
        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=AgentRunStatus.COMPLETED,
            started_at=started_at,
            finished_at=finished_at,
            goal=goal,
            output=output.model_dump(),
        )

    def _polish_section(self, section: BoardPackSection) -> BoardPackSection:
        raw_citations = section.assumptions.get("citations") or []
        citations = [str(value) for value in raw_citations if str(value).strip()]
        outcome = polish_narrative(
            draft=section.executive_summary,
            audience=section.audience,
            tone=section.tone,
            citations=citations,
            polisher=self._narrative_polisher,
            enabled=self._llm_enabled,
        )
        return section.model_copy(
            update={
                "executive_summary": outcome.text,
                "assumptions": {
                    **section.assumptions,
                    "llm_polish": outcome.metadata,
                },
            }
        )

    def _hydrate_cross_agent_inputs(
        self,
        spec: CfoNarrativeGoal,
        *,
        tools_invoked: list[str],
    ) -> CfoNarrativeGoal:
        """Fill forecast_snapshot / scenario from latest specialist runs when omitted."""
        updates: dict[str, Any] = {}
        engine = getattr(self._runtime, "engine", None)
        if engine is None:
            return spec

        if not (
            isinstance(_forecast_snapshot(spec.forecast_snapshot), dict)
            and isinstance(
                (_forecast_snapshot(spec.forecast_snapshot) or {}).get("dips"), list
            )
        ):
            loaded = _latest_agent_output(engine, "cash-forecast-agent")
            if loaded:
                snap = loaded.get("forecast_snapshot")
                if isinstance(snap, dict) and isinstance(snap.get("dips"), list):
                    updates["forecast_snapshot"] = snap
                    _note_tool(tools_invoked, "hydrate_forecast_snapshot")
                elif isinstance(loaded.get("dips"), list):
                    updates["forecast_snapshot"] = loaded
                    _note_tool(tools_invoked, "hydrate_forecast_snapshot")

        scenario_present = _scenario_snapshot(spec.scenario)
        if scenario_present is None or _finite_float(
            scenario_present.get("total_cash_impact")
        ) is None:
            loaded = _latest_agent_output(engine, "scenario-simulation-agent")
            if loaded:
                scenario = loaded.get("scenario")
                if isinstance(scenario, dict) and _finite_float(
                    scenario.get("total_cash_impact")
                ) is not None:
                    updates["scenario"] = scenario
                    _note_tool(tools_invoked, "hydrate_scenario")

        if not updates:
            return spec
        return spec.model_copy(update=updates)

    def _load_store_opportunities(
        self,
        context: AgentContext,
        *,
        spec: CfoNarrativeGoal,
        tools_invoked: list[str],
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "statuses": ["approved", "completed"],
            "include_pending_material": True,
            "min_cash_impact_gbp": _DEFAULT_MIN_PENDING_IMPACT_GBP,
            "limit": 100,
            "as_of": context.as_of.isoformat(),
        }
        if spec.parent_run_id:
            payload["run_id"] = spec.parent_run_id
        if spec.segment:
            payload["segment"] = spec.segment
        output = _safe_invoke(
            self._runtime,
            self,
            context,
            tool_id="read_opportunities",
            input_payload=payload,
        )
        _note_tool(tools_invoked, "read_opportunities")
        if not output:
            return []
        records = output.get("records") or []
        return [row for row in records if isinstance(row, dict)]

    def _load_kpi_snapshot(
        self,
        context: AgentContext,
        *,
        spec: CfoNarrativeGoal,
        tools_invoked: list[str],
    ) -> dict[str, Any]:
        snapshot: dict[str, Any] = {}
        for kpi_id in _KPI_IDS:
            payload: dict[str, Any] = {
                "kpi_id": kpi_id,
                "as_of": context.as_of.isoformat(),
            }
            if spec.segment and kpi_id == "dso":
                payload["segment"] = spec.segment
            output = _safe_invoke(
                self._runtime,
                self,
                context,
                tool_id="get_kpi",
                input_payload=payload,
            )
            _note_tool(tools_invoked, "get_kpi")
            if output is None:
                snapshot[kpi_id] = None
                continue
            snapshot[kpi_id] = {
                "value": output.get("value"),
                "unit": output.get("unit"),
                "source_ref": f"kpi:{kpi_id}",
                **{
                    key: output[key]
                    for key in (
                        "display_value",
                        "trend",
                        "change_mom",
                        "period_delta",
                        "driver",
                    )
                    if output.get(key) is not None
                },
            }
        return snapshot

    def _load_prior_board_packs(
        self,
        context: AgentContext,
        *,
        spec: CfoNarrativeGoal,
        month: str,
        tools_invoked: list[str],
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "before_month": month,
            "audience": spec.audience,
            "limit": 5,
            "as_of": context.as_of.isoformat(),
        }
        if spec.segment:
            payload["segment"] = spec.segment
        output = _safe_invoke(
            self._runtime,
            self,
            context,
            tool_id="read_prior_board_packs",
            input_payload=payload,
        )
        _note_tool(tools_invoked, "read_prior_board_packs")
        if not output:
            return []
        records = output.get("records") or []
        return [
            row
            for row in records
            if isinstance(row, dict)
            and str(row.get("status") or "") in {"approved", "published"}
            and str(row.get("month") or "") < month
        ]

    def _emit_tool_evidence(
        self,
        context: AgentContext,
        *,
        spec: CfoNarrativeGoal,
        opportunities: list[dict[str, Any]],
        opportunity_source: str,
        kpi_snapshot: dict[str, Any],
        prior_board_packs: list[dict[str, Any]],
        tools_invoked: list[str],
    ) -> str | None:
        output = _safe_invoke(
            self._runtime,
            self,
            context,
            tool_id="emit_evidence",
            input_payload={
                "kind": "query_result",
                "source_tool_id": opportunity_source,
                "payload": {
                    "month": spec.month,
                    "opportunity_ids": _linked_opportunity_ids(opportunities),
                    "opportunity_source": opportunity_source,
                    "kpi_snapshot": kpi_snapshot,
                    "forecast_snapshot": _forecast_snapshot(spec.forecast_snapshot),
                    "scenario": _scenario_snapshot(spec.scenario),
                    "data_quality": spec.data_quality,
                    "data_quality_warnings": list(spec.data_quality_warnings),
                    "prior_board_pack_ids": [
                        str(row.get("section_id"))
                        for row in prior_board_packs
                        if row.get("section_id")
                    ],
                    "detection_phase": _DETECTION_PHASE,
                },
            },
        )
        _note_tool(tools_invoked, "emit_evidence")
        if not output:
            return None
        evidence_id = output.get("evidence_id")
        return str(evidence_id) if evidence_id else None

    def _score_run_confidence(
        self,
        context: AgentContext,
        *,
        opportunity_count: int,
        kpi_snapshot: dict[str, Any],
        evidence_id: str | None,
        tools_invoked: list[str],
    ) -> float | None:
        kpi_present = sum(
            1
            for value in kpi_snapshot.values()
            if isinstance(value, dict) and value.get("value") is not None
        )
        features = {
            "finding_count": opportunity_count,
            "findings_with_customer_name_pct": 1.0 if opportunity_count else 0.0,
            "snapshot_lag_hours": 0.0,
            "drill_down_count": kpi_present,
            "evidence_count": 1 if evidence_id else 0,
            "coarse_segment_matches": opportunity_count,
            "coarse_invoice_count": max(opportunity_count, 1),
            "historical_pattern_support": 0.7,
            "rule_model_certainty": 0.9,
        }
        output = _safe_invoke(
            self._runtime,
            self,
            context,
            tool_id="score_confidence",
            input_payload={"features": features},
        )
        _note_tool(tools_invoked, "score_confidence")
        if not output:
            return None
        raw = output.get("confidence")
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _persist_section(
        self,
        context: AgentContext,
        *,
        spec: CfoNarrativeGoal,
        section: BoardPackSection,
    ) -> str | None:
        engine = getattr(self._runtime, "engine", None)
        if engine is None:
            return None
        from cfo_agent.board_pack.record import persist_board_pack_section

        return persist_board_pack_section(
            engine,
            run_id=context.run_id,
            agent_id=self.id,
            snapshot_id=context.snapshot_id,
            as_of=context.as_of,
            section=section.model_dump(),
            segment=spec.segment,
            parent_run_id=spec.parent_run_id,
        )

    def _queue_cfo_review(
        self,
        context: AgentContext,
        *,
        section: BoardPackSection,
        persisted_board_pack_section_id: str | None,
        tools_invoked: list[str],
    ) -> str | None:
        due_by = (context.as_of + timedelta(days=_REVIEW_DUE_DAYS)).astimezone(UTC)
        output = _safe_invoke(
            self._runtime,
            self,
            context,
            tool_id="queue_action_for_human",
            input_payload={
                "action_type": "review_board_pack_section",
                "owner": "cfo",
                "due_by": due_by.isoformat(),
                "payload": {
                    "section_id": section.section_id,
                    "month": section.month,
                    "status": section.status,
                    "confidence": section.confidence,
                    "linked_opportunity_ids": section.linked_opportunity_ids,
                    "board_pack_section_id": persisted_board_pack_section_id,
                },
            },
        )
        _note_tool(tools_invoked, "queue_action_for_human")
        if not output:
            return None
        queue_id = output.get("queue_id")
        return str(queue_id) if queue_id else None
