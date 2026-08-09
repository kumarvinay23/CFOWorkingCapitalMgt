"""Apply scenario-store DDL and load persisted snapshots."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

__all__ = [
    "apply_scenario_store_schema",
    "load_scenario_row",
    "load_scenario_rows",
]

_SCHEMA_FILE = "scenario_store.sql"


def _locate_sql_file(filename: str) -> Path:
    start = Path(__file__).resolve().parent
    for directory in (start, *start.parents):
        candidate = directory / "sql" / filename
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Could not locate sql/{filename} while searching from {start}"
    )


def apply_scenario_store_schema(engine: Engine) -> None:
    """Execute ``sql/scenario_store.sql`` inside an explicit DDL transaction."""
    sql_script = _locate_sql_file(_SCHEMA_FILE).read_text(encoding="utf-8")
    with engine.begin() as conn:
        conn.exec_driver_sql(sql_script)


def _normalise_json_field(value: Any) -> Any:
    """Coerce JSON/JSONB columns to Python objects when the driver returns strings."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    for key in (
        "levers",
        "impact_breakdown",
        "confidence_range",
        "execution_risks",
        "assumptions",
        "reconciliation",
        "warnings",
        "summary",
    ):
        if key in payload:
            payload[key] = _normalise_json_field(payload[key])
    # Numeric drivers may return Decimal; normalise headline impact to float.
    if payload.get("total_cash_impact") is not None:
        payload["total_cash_impact"] = float(payload["total_cash_impact"])
    return payload


def load_scenario_row(engine: Engine, scenario_id: str) -> dict[str, Any] | None:
    """Return a single persisted scenario snapshot, or ``None`` if missing."""
    query = text(
        """
        SELECT
            scenario_id, run_id, agent_id, snapshot_id, as_of,
            scenario_name, segment, currency, time_horizon_days,
            total_cash_impact, levers, impact_breakdown, confidence_range,
            execution_risks, assumptions, reconciliation, warnings, summary,
            parent_run_id, created_at
        FROM scenario_simulation
        WHERE scenario_id = :scenario_id
        """
    )
    with engine.connect() as conn:
        row = conn.execute(query, {"scenario_id": scenario_id}).mappings().first()
    return _row_to_dict(dict(row)) if row is not None else None


def load_scenario_rows(
    engine: Engine,
    *,
    segment: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return persisted scenario snapshots, newest first."""
    query = text(
        """
        SELECT
            scenario_id, run_id, agent_id, snapshot_id, as_of,
            scenario_name, segment, currency, time_horizon_days,
            total_cash_impact, levers, impact_breakdown, confidence_range,
            execution_risks, assumptions, reconciliation, warnings, summary,
            parent_run_id, created_at
        FROM scenario_simulation
        WHERE (:filter_segment IS FALSE OR segment = :segment)
        ORDER BY created_at DESC, scenario_id DESC
        LIMIT :limit
        """
    )
    params = {
        "filter_segment": segment is not None,
        "segment": segment,
        "limit": max(1, min(int(limit), 500)),
    }
    with engine.connect() as conn:
        rows = conn.execute(query, params).mappings()
        return [_row_to_dict(dict(row)) for row in rows]
