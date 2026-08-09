"""Persist and lookup prior cash-forecast variance observations (Phase 30e)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Connection, Engine, inspect, text

from cfo_agent.agent.registry import CASH_FORECAST_AGENT_ID
from cfo_agent.forecast_variance.calibration import (
    compute_variance_metrics,
    historical_forecast_error_score,
    summarize_forecast_variance,
)
from cfo_agent.forecast_variance.migrate import load_forecast_variance_rows
from cfo_agent.run_store.migrate import load_agent_run_rows

__all__ = [
    "lookup_historical_forecast_error",
    "reconcile_prior_forecast_variance",
    "resolve_actual_balance_gbp",
]

_MAX_PRIOR_RUNS = 5
_MAX_VARIANCE_LOOKUP_ROWS = 26
_DEFAULT_CURRENCY = "GBP"

_UPSERT_VARIANCE = text(
    """
    INSERT INTO forecast_variance (
        source_run_id,
        forecast_id,
        segment,
        currency,
        week_index,
        week_start,
        week_end,
        projected_balance_gbp,
        actual_balance_gbp,
        error_gbp,
        error_pct
    ) VALUES (
        :source_run_id,
        :forecast_id,
        :segment,
        :currency,
        :week_index,
        :week_start,
        :week_end,
        :projected_balance_gbp,
        :actual_balance_gbp,
        :error_gbp,
        :error_pct
    )
    ON CONFLICT (source_run_id, week_index) DO UPDATE SET
        forecast_id = EXCLUDED.forecast_id,
        segment = EXCLUDED.segment,
        currency = EXCLUDED.currency,
        week_start = EXCLUDED.week_start,
        week_end = EXCLUDED.week_end,
        projected_balance_gbp = EXCLUDED.projected_balance_gbp,
        actual_balance_gbp = EXCLUDED.actual_balance_gbp,
        error_gbp = EXCLUDED.error_gbp,
        error_pct = EXCLUDED.error_pct,
        recorded_at = now()
    """
)

_ACTUAL_BALANCE_QUERY = text(
    """
    SELECT COALESCE(SUM(available_balance), 0) AS total_balance
    FROM cash_balance
    WHERE UPPER(currency_code) = UPPER(:currency)
      AND balance_date = (
          SELECT MAX(balance_date)
          FROM cash_balance
          WHERE UPPER(currency_code) = UPPER(:currency)
            AND balance_date <= :as_of_date
      )
    """
)


def _parse_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return None


def resolve_actual_balance_gbp(
    engine_or_conn: Engine | Connection,
    *,
    currency: str,
    as_of_date: date,
) -> float | None:
    """Return summed treasury balance on the latest ``balance_date`` <= ``as_of_date``.

    Accepts an active :class:`Connection` to reuse an outer transaction context.
    """
    if isinstance(engine_or_conn, Engine):
        if not inspect(engine_or_conn).has_table("cash_balance"):
            return None
        with engine_or_conn.connect() as conn:
            row = (
                conn.execute(
                    _ACTUAL_BALANCE_QUERY,
                    {"currency": currency, "as_of_date": as_of_date},
                )
                .mappings()
                .first()
            )
    else:
        row = (
            engine_or_conn.execute(
                _ACTUAL_BALANCE_QUERY,
                {"currency": currency, "as_of_date": as_of_date},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    total = float(row.get("total_balance") or 0.0)
    return round(total, 2) if total > 0 else None


def _load_prior_forecast_runs(
    engine: Engine,
    *,
    current_run_id: str,
    as_of: datetime,
    limit: int = _MAX_PRIOR_RUNS,
) -> list[dict[str, Any]]:
    rows = load_agent_run_rows(
        engine,
        agent_id=CASH_FORECAST_AGENT_ID,
        status="completed",
    )
    prior: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("run_id")) == current_run_id:
            continue
        row_as_of = row.get("as_of")
        if row_as_of is not None and row_as_of >= as_of:
            continue
        output = row.get("output")
        if not isinstance(output, dict):
            continue
        forecast = output.get("forecast")
        if not isinstance(forecast, dict) or not forecast.get("weeks"):
            continue
        prior.append(row)
        if len(prior) >= limit:
            break
    return prior


def reconcile_prior_forecast_variance(
    engine: Engine,
    *,
    current_run_id: str,
    as_of: datetime,
    segment: str,
    currency: str,
) -> dict[str, Any]:
    """Compare elapsed weeks from prior forecasts against realised bank balances."""
    if not inspect(engine).has_table("forecast_variance"):
        return {
            "forecast_variance_reconciled": False,
            "forecast_variance_rows_written": 0,
        }
    if not inspect(engine).has_table("cash_balance"):
        return {
            "forecast_variance_reconciled": False,
            "forecast_variance_rows_written": 0,
            "prior_forecast_runs_scanned": 0,
        }

    as_of_day = as_of.date() if isinstance(as_of, datetime) else as_of
    prior_runs = _load_prior_forecast_runs(
        engine,
        current_run_id=current_run_id,
        as_of=as_of,
    )
    rows_written = 0
    with engine.begin() as conn:
        for prior_run in prior_runs:
            output = prior_run.get("output") or {}
            forecast = output.get("forecast") or {}
            snapshot = output.get("forecast_snapshot") or {}
            forecast_id = snapshot.get("forecast_id")
            goal = prior_run.get("goal") or {}
            run_segment = str(goal.get("segment") or segment)
            run_currency = str(goal.get("currency") or currency)
            for week in forecast.get("weeks") or []:
                if not isinstance(week, dict):
                    continue
                week_end = _parse_iso_date(week.get("week_end"))
                if week_end is None or week_end > as_of_day:
                    continue
                projected = float(week.get("projected_balance_gbp") or 0.0)
                actual = resolve_actual_balance_gbp(
                    conn,
                    currency=run_currency,
                    as_of_date=week_end,
                )
                if actual is None:
                    continue
                metrics = compute_variance_metrics(projected=projected, actual=actual)
                week_start = _parse_iso_date(week.get("week_start"))
                conn.execute(
                    _UPSERT_VARIANCE,
                    {
                        "source_run_id": str(prior_run["run_id"]),
                        "forecast_id": forecast_id,
                        "segment": run_segment,
                        "currency": run_currency,
                        "week_index": int(week.get("week_index") or 0),
                        "week_start": week_start,
                        "week_end": week_end,
                        "projected_balance_gbp": projected,
                        "actual_balance_gbp": actual,
                        "error_gbp": metrics["error_gbp"],
                        "error_pct": metrics["error_pct"],
                    },
                )
                rows_written += 1

    return {
        "forecast_variance_reconciled": rows_written > 0,
        "forecast_variance_rows_written": rows_written,
        "prior_forecast_runs_scanned": len(prior_runs),
    }


def lookup_historical_forecast_error(
    engine: Engine,
    *,
    segment: str,
    currency: str = _DEFAULT_CURRENCY,
    limit: int = _MAX_VARIANCE_LOOKUP_ROWS,
) -> tuple[float | None, dict[str, Any]]:
    """Return calibration score and metadata from stored variance rows."""
    if not inspect(engine).has_table("forecast_variance"):
        return None, {"source": "cold_start", "prior_variance_count": 0}

    rows = load_forecast_variance_rows(
        engine,
        segment=segment,
        currency=currency,
        limit=limit,
    )
    if not rows:
        return None, {"source": "cold_start", "prior_variance_count": 0}

    summary = summarize_forecast_variance(rows)
    score = historical_forecast_error_score(rows)
    return score, {
        "source": "forecast_variance",
        "historical_forecast_error": score,
        **summary,
    }


def serialize_variance_row(row: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe variance record for tool output."""
    payload = dict(row)
    for key in ("week_start", "week_end", "recorded_at"):
        value = payload.get(key)
        if hasattr(value, "isoformat"):
            payload[key] = value.isoformat()
    if payload.get("variance_id") is not None:
        payload["variance_id"] = str(payload["variance_id"])
    for key in (
        "projected_balance_gbp",
        "actual_balance_gbp",
        "error_gbp",
        "error_pct",
    ):
        if payload.get(key) is not None:
            payload[key] = float(payload[key])
    return payload
