"""Apply forecast-variance DDL to PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

__all__ = [
    "apply_forecast_variance_schema",
    "load_forecast_variance_rows",
]

_SCHEMA_FILE = "forecast_variance.sql"


def _locate_sql_file(filename: str) -> Path:
    """Find ``sql/<filename>`` by walking up from this module."""
    start = Path(__file__).resolve().parent
    for directory in (start, *start.parents):
        candidate = directory / "sql" / filename
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Could not locate sql/{filename} while searching from {start}"
    )


def _read_schema_sql() -> str:
    return _locate_sql_file(_SCHEMA_FILE).read_text(encoding="utf-8")


def apply_forecast_variance_schema(engine: Engine) -> None:
    """Execute ``sql/forecast_variance.sql`` inside an explicit DDL transaction."""
    sql_script = _read_schema_sql()
    with engine.begin() as conn:
        conn.exec_driver_sql(sql_script)


def load_forecast_variance_rows(
    engine: Engine,
    *,
    segment: str | None = None,
    currency: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return persisted variance observations, newest week_end first."""
    query = """
        SELECT
            variance_id,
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
            error_pct,
            recorded_at
        FROM forecast_variance
        WHERE (:filter_segment IS FALSE OR segment = :segment)
          AND (:filter_currency IS FALSE OR currency = :currency)
        ORDER BY week_end DESC, source_run_id DESC, week_index DESC
        LIMIT :limit
    """
    params = {
        "filter_segment": segment is not None,
        "segment": segment,
        "filter_currency": currency is not None,
        "currency": currency,
        "limit": limit,
    }
    with engine.connect() as conn:
        rows = conn.execute(text(query), params).mappings()
        return [dict(row) for row in rows]
