"""Row-level data access and approver authorization (Phase 23)."""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from cfo_agent.identity.resolver import _normalize_permissions
from cfo_agent.tools.agent_roles import TIERED_APPROVAL_OWNERS
from cfo_agent.tools.contract import ExecutionContext, ToolPermissionDeniedError

__all__ = [
    "ALLOWED_SEGMENT_KEYS",
    "SENSITIVE_READ_FIELDS",
    "assert_approver_authorized",
    "apply_read_data_access",
    "filter_records_by_segment_scope",
    "redact_sensitive_fields",
]

SENSITIVE_READ_FIELDS: Final[tuple[str, ...]] = (
    "customer_name",
    "score",
    "score_band",
    "trend",
    "signal_source",
)

ALLOWED_SEGMENT_KEYS: Final[frozenset[str]] = frozenset({"segment"})

_HUMAN_COMPLETE_PERMISSION: Final[str] = "role:human.action.complete"

_SELECT_APPROVER: Final = text(
    """
    SELECT role, granted_permissions
    FROM identity_directory
    WHERE user_id = :user_id
      AND active IS TRUE
    """
)


def _validate_segment_key(segment_key: str) -> None:
    if segment_key not in ALLOWED_SEGMENT_KEYS:
        raise ValueError(
            f"Unsupported segment_key {segment_key!r}; "
            f"allowed keys: {sorted(ALLOWED_SEGMENT_KEYS)}"
        )


def filter_records_by_segment_scope(
    records: list[dict[str, Any]],
    ctx: ExecutionContext,
    *,
    segment_key: str = "segment",
) -> list[dict[str, Any]]:
    """Drop rows outside the caller's segment scope."""
    if not ctx.segment_scope:
        return records

    _validate_segment_key(segment_key)
    allowed = set(ctx.segment_scope)
    filtered: list[dict[str, Any]] = []

    for row in records:
        segment = row.get(segment_key)
        if segment is None:
            continue
        if str(segment) in allowed:
            filtered.append(row)

    return filtered


def redact_sensitive_fields(
    row: dict[str, Any],
    fields: tuple[str, ...] = SENSITIVE_READ_FIELDS,
) -> dict[str, Any]:
    """Return a flat copy with sensitive attributes explicitly stripped."""
    return {key: (None if key in fields else value) for key, value in row.items()}


def apply_read_data_access(
    records: list[dict[str, Any]],
    ctx: ExecutionContext,
    *,
    segment_key: str = "segment",
    sensitive_fields: tuple[str, ...] = SENSITIVE_READ_FIELDS,
) -> list[dict[str, Any]]:
    """Apply segment scoping and optional sensitive-field redaction."""
    scoped = filter_records_by_segment_scope(records, ctx, segment_key=segment_key)
    if ctx.can_view_sensitive:
        return scoped
    return [redact_sensitive_fields(row, sensitive_fields) for row in scoped]


def assert_approver_authorized(
    engine: Engine,
    *,
    user_id: str,
    queue_owner: str,
) -> None:
    """Ensure ``user_id`` may complete a queue task owned by ``queue_owner``.

    Raises ``ToolPermissionDeniedError`` if validation fails or the directory
    cannot be queried.
    """
    if queue_owner not in TIERED_APPROVAL_OWNERS:
        raise ToolPermissionDeniedError(
            f"Unknown queue owner role {queue_owner!r}; cannot authorize completion."
        )

    try:
        with engine.connect() as conn:
            row = (
                conn.execute(_SELECT_APPROVER, {"user_id": user_id})
                .mappings()
                .first()
            )
    except OperationalError as err:
        raise ToolPermissionDeniedError(
            f"Authorization system unavailable due to database error: {err!s}"
        ) from err

    if row is None:
        raise ToolPermissionDeniedError(
            f"Principal {user_id!r} is not an active directory user."
        )

    granted_roles = _normalize_permissions(row["granted_permissions"])
    if _HUMAN_COMPLETE_PERMISSION not in granted_roles:
        raise ToolPermissionDeniedError(
            f"Principal {user_id!r} lacks {_HUMAN_COMPLETE_PERMISSION!r}."
        )

    if str(row["role"]) != queue_owner:
        raise ToolPermissionDeniedError(
            f"Principal {user_id!r} with role {row['role']!r} "
            f"cannot complete tasks owned by {queue_owner!r}."
        )
