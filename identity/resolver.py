"""Identity directory resolution — owners, principals, and role grants."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from cfo_agent.tools.agent_roles import (
    AGENT_ROLE_MAP,
    HUMAN_REVIEWER_AGENT_ID,
    HUMAN_REVIEWER_ROLES,
    granted_roles_for,
)

__all__ = [
    "OwnerResolution",
    "PrincipalContext",
    "resolve_execution_context_fields",
    "resolve_owner",
    "resolve_principal",
]

_SELECT_OWNERS_FOR_ROLE: Final = text(
    """
    SELECT user_id, display_name, role, segment_scope
    FROM identity_directory
    WHERE active IS TRUE
      AND role = :role
    ORDER BY display_name, user_id
    """
)

_SELECT_BY_USER: Final = text(
    """
    SELECT
        user_id,
        display_name,
        role,
        segment_scope,
        can_view_sensitive,
        active,
        agent_id,
        granted_permissions
    FROM identity_directory
    WHERE user_id = :user_id
    LIMIT 1
    """
)

_SELECT_BY_AGENT: Final = text(
    """
    SELECT
        user_id,
        display_name,
        role,
        segment_scope,
        can_view_sensitive,
        active,
        agent_id,
        granted_permissions
    FROM identity_directory
    WHERE agent_id = :agent_id
      AND active IS TRUE
    LIMIT 1
    """
)


@dataclass(frozen=True)
class OwnerResolution:
    """Named owner resolved from the identity directory."""

    owner_role: str
    owner_name: str
    user_id: str


@dataclass(frozen=True)
class PrincipalContext:
    """Execution principal derived from the directory or static fallback."""

    principal_id: str | None
    granted_roles: tuple[str, ...]
    segment_scope: tuple[str, ...]
    can_view_sensitive: bool


def _pick_owner_row(
    rows: list[dict[str, Any]],
    *,
    segment: str | None,
) -> dict[str, Any] | None:
    if not rows:
        return None
    if segment is None:
        for row in rows:
            if row.get("segment_scope") is None:
                return row
        return rows[0]

    exact = [row for row in rows if row.get("segment_scope") == segment]
    if exact:
        return exact[0]

    global_rows = [row for row in rows if row.get("segment_scope") is None]
    if global_rows:
        return global_rows[0]

    return None


def _normalize_permissions(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if item)


def _normalize_segment_scope(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    return (str(raw),)


def resolve_owner(
    engine: Engine,
    *,
    role: str,
    segment: str | None = None,
    impact_band: str | None = None,
) -> OwnerResolution | None:
    """Resolve a named owner for ``role``, preferring segment-specific assignees."""
    del impact_band  # reserved for future band-aware routing

    try:
        with engine.connect() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    _SELECT_OWNERS_FOR_ROLE,
                    {"role": role},
                )
                .mappings()
                .all()
            ]
    except OperationalError:
        return None

    picked = _pick_owner_row(rows, segment=segment)
    if picked is None:
        return None

    return OwnerResolution(
        owner_role=str(picked["role"]),
        owner_name=str(picked["display_name"]),
        user_id=str(picked["user_id"]),
    )


def resolve_principal(
    engine: Engine,
    *,
    user_id: str,
) -> PrincipalContext | None:
    """Load an active principal by ``user_id``."""
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(_SELECT_BY_USER, {"user_id": user_id})
                .mappings()
                .first()
            )
    except OperationalError:
        return None

    if row is None or not row["active"]:
        return None

    return PrincipalContext(
        principal_id=str(row["user_id"]),
        granted_roles=_normalize_permissions(row["granted_permissions"]),
        segment_scope=_normalize_segment_scope(row["segment_scope"]),
        can_view_sensitive=bool(row["can_view_sensitive"]),
    )


def resolve_execution_context_fields(
    engine: Engine,
    *,
    agent_id: str,
) -> PrincipalContext | None:
    """Resolve tool execution fields for an agent or human reviewer principal."""
    if agent_id == HUMAN_REVIEWER_AGENT_ID:
        return PrincipalContext(
            principal_id=HUMAN_REVIEWER_AGENT_ID,
            granted_roles=HUMAN_REVIEWER_ROLES,
            segment_scope=(),
            can_view_sensitive=True,
        )

    try:
        with engine.connect() as conn:
            row = (
                conn.execute(_SELECT_BY_AGENT, {"agent_id": agent_id})
                .mappings()
                .first()
            )
    except OperationalError:
        return None

    if row is None:
        static_roles = granted_roles_for(agent_id)
        if not static_roles and agent_id not in AGENT_ROLE_MAP:
            return None
        return PrincipalContext(
            principal_id=None,
            granted_roles=static_roles,
            segment_scope=(),
            can_view_sensitive=True,
        )

    raw_permissions = row["granted_permissions"]
    if raw_permissions is not None:
        roles = _normalize_permissions(raw_permissions)
    else:
        roles = granted_roles_for(agent_id)

    return PrincipalContext(
        principal_id=str(row["user_id"]),
        granted_roles=roles,
        segment_scope=_normalize_segment_scope(row["segment_scope"]),
        can_view_sensitive=bool(row["can_view_sensitive"]),
    )
