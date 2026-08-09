"""Retry helpers for the tool executor (Phase 21)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from cfo_agent.tools.contract import ToolTransientError

T = TypeVar("T")

try:
    from sqlalchemy.exc import OperationalError as SqlOperationalError
except ImportError:  # pragma: no cover - sqlalchemy always present in this repo
    SqlOperationalError = ()  # type: ignore[misc, assignment]


def is_transient_error(exc: BaseException) -> bool:
    """Return True when ``exc`` represents a retryable tool failure."""
    if isinstance(exc, ToolTransientError):
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if SqlOperationalError and isinstance(exc, SqlOperationalError):
        return True
    return False


def invoke_with_retry(
    operation: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 0.05,
) -> T:
    """Run ``operation`` with exponential backoff on transient failures."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except BaseException as exc:
            if not is_transient_error(exc) or attempt >= max_attempts:
                raise
            last_exc = exc
            delay = base_delay_seconds * (2 ** (attempt - 1))
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc
