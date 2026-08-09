"""Snapshot freshness helpers for agent runs (Phase 21)."""

from __future__ import annotations

from datetime import UTC, datetime

__all__ = [
    "STALE_SNAPSHOT_THRESHOLD_HOURS",
    "compute_snapshot_lag_hours",
    "is_snapshot_stale",
]

STALE_SNAPSHOT_THRESHOLD_HOURS = 24.0


def _ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime object is timezone-aware and defaults to UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def compute_snapshot_lag_hours(
    as_of: datetime,
    snapshot_captured_at: datetime | None,
) -> float:
    """Hours between snapshot capture and the run's ``as_of`` timestamp.

    Guards natively against clock skew and missing capture markers by returning
    a zero lag baseline. Naive datetime instances are interpreted as UTC.
    """
    if snapshot_captured_at is None:
        return 0.0

    captured = _ensure_utc(snapshot_captured_at)
    effective_as_of = _ensure_utc(as_of)

    lag_seconds = (effective_as_of - captured).total_seconds()
    return max(0.0, lag_seconds / 3600.0)


def is_snapshot_stale(
    lag_hours: float,
    *,
    threshold_hours: float = STALE_SNAPSHOT_THRESHOLD_HOURS,
) -> bool:
    """Return True when snapshot lag exceeds the staleness threshold."""
    return lag_hours > threshold_hours
