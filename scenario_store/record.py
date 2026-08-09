"""Persist and compare scenario simulation snapshots (Phase 35h)."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.scenario_store.migrate import load_scenario_row

logger = logging.getLogger(__name__)

__all__ = [
    "compare_scenarios",
    "persist_scenario_snapshot",
]

_UPSERT = text(
    """
    INSERT INTO scenario_simulation (
        scenario_id,
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        scenario_name,
        segment,
        currency,
        time_horizon_days,
        total_cash_impact,
        levers,
        impact_breakdown,
        confidence_range,
        execution_risks,
        assumptions,
        reconciliation,
        warnings,
        summary,
        parent_run_id
    ) VALUES (
        :scenario_id,
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :scenario_name,
        :segment,
        :currency,
        :time_horizon_days,
        :total_cash_impact,
        CAST(:levers AS JSONB),
        CAST(:impact_breakdown AS JSONB),
        CAST(:confidence_range AS JSONB),
        CAST(:execution_risks AS JSONB),
        CAST(:assumptions AS JSONB),
        CAST(:reconciliation AS JSONB),
        CAST(:warnings AS JSONB),
        CAST(:summary AS JSONB),
        :parent_run_id
    )
    ON CONFLICT (scenario_id) DO UPDATE SET
        run_id = EXCLUDED.run_id,
        agent_id = EXCLUDED.agent_id,
        snapshot_id = EXCLUDED.snapshot_id,
        as_of = EXCLUDED.as_of,
        scenario_name = EXCLUDED.scenario_name,
        segment = EXCLUDED.segment,
        currency = EXCLUDED.currency,
        time_horizon_days = EXCLUDED.time_horizon_days,
        total_cash_impact = EXCLUDED.total_cash_impact,
        levers = EXCLUDED.levers,
        impact_breakdown = EXCLUDED.impact_breakdown,
        confidence_range = EXCLUDED.confidence_range,
        execution_risks = EXCLUDED.execution_risks,
        assumptions = EXCLUDED.assumptions,
        reconciliation = EXCLUDED.reconciliation,
        warnings = EXCLUDED.warnings,
        summary = EXCLUDED.summary,
        parent_run_id = EXCLUDED.parent_run_id,
        created_at = now()
    """
)


def _json_dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, default=str)


def persist_scenario_snapshot(
    engine: Engine,
    *,
    context_run_id: str,
    agent_id: str,
    snapshot_id: str,
    as_of: datetime,
    spec_levers: dict[str, Any],
    scenario: dict[str, Any],
    assumptions: dict[str, Any],
    reconciliation: dict[str, Any],
    warnings: list[str],
    summary: dict[str, Any],
    parent_run_id: str | None = None,
    segment: str | None = None,
) -> str | None:
    """Upsert a scenario snapshot. Returns ``scenario_id`` or ``None`` on failure."""
    scenario_id = str(scenario.get("scenario_id") or "").strip()
    if not scenario_id:
        logger.warning("persist_scenario_snapshot skipped: missing scenario_id")
        return None

    params = {
        "scenario_id": scenario_id,
        "run_id": context_run_id,
        "agent_id": agent_id,
        "snapshot_id": snapshot_id,
        "as_of": as_of,
        "scenario_name": str(scenario.get("scenario_name") or "Management Case"),
        "segment": segment,
        "currency": str(scenario.get("currency") or "GBP")[:3],
        "time_horizon_days": int(scenario.get("time_horizon_days") or 0),
        "total_cash_impact": float(scenario.get("total_cash_impact") or 0.0),
        "levers": _json_dumps(spec_levers),
        "impact_breakdown": _json_dumps(scenario.get("impact_breakdown") or {}),
        "confidence_range": _json_dumps(scenario.get("confidence_range") or {}),
        "execution_risks": _json_dumps(scenario.get("execution_risks") or []),
        "assumptions": _json_dumps(assumptions),
        "reconciliation": _json_dumps(reconciliation),
        "warnings": _json_dumps(warnings),
        "summary": _json_dumps(summary),
        "parent_run_id": parent_run_id,
    }
    try:
        with engine.begin() as conn:
            conn.execute(_UPSERT, params)
    except Exception as exc:  # noqa: BLE001 - never fail the user-facing simulation
        logger.warning("persist_scenario_snapshot failed: %s", exc)
        return None
    return scenario_id


def _float_dict(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for key, raw in value.items():
        try:
            result[str(key)] = float(raw)
        except (TypeError, ValueError):
            continue
    return result


def _delta_maps(left: dict[str, float], right: dict[str, float]) -> dict[str, float]:
    keys = sorted(set(left) | set(right))
    return {key: round(right.get(key, 0.0) - left.get(key, 0.0), 2) for key in keys}


def compare_scenarios(
    engine: Engine,
    *,
    left_id: str,
    right_id: str,
) -> dict[str, Any] | None:
    """Load two snapshots and return a monetary/lever delta report.

    Returns ``None`` when either scenario is missing.
    """
    left = load_scenario_row(engine, left_id)
    right = load_scenario_row(engine, right_id)
    if left is None or right is None:
        return None

    left_total = float(left.get("total_cash_impact") or 0.0)
    right_total = float(right.get("total_cash_impact") or 0.0)
    left_band = _float_dict(left.get("confidence_range"))
    right_band = _float_dict(right.get("confidence_range"))
    left_breakdown = _float_dict(left.get("impact_breakdown"))
    right_breakdown = _float_dict(right.get("impact_breakdown"))

    return {
        "left_scenario_id": left_id,
        "right_scenario_id": right_id,
        "left": {
            "scenario_id": left.get("scenario_id"),
            "scenario_name": left.get("scenario_name"),
            "total_cash_impact": left_total,
            "confidence_range": left_band,
            "impact_breakdown": left_breakdown,
            "time_horizon_days": left.get("time_horizon_days"),
            "currency": left.get("currency"),
        },
        "right": {
            "scenario_id": right.get("scenario_id"),
            "scenario_name": right.get("scenario_name"),
            "total_cash_impact": right_total,
            "confidence_range": right_band,
            "impact_breakdown": right_breakdown,
            "time_horizon_days": right.get("time_horizon_days"),
            "currency": right.get("currency"),
        },
        "delta": {
            "total_cash_impact": round(right_total - left_total, 2),
            "confidence_range": _delta_maps(left_band, right_band),
            "impact_breakdown": _delta_maps(left_breakdown, right_breakdown),
        },
    }
