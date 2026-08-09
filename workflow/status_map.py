"""Opportunity UI status vocabulary and legacy compatibility (Phase 39a)."""

from __future__ import annotations

from typing import Final, Literal

UiStatus = Literal[
    "new",
    "under_review",
    "approved",
    "in_progress",
    "completed",
    "rejected",
]

# Side-states kept for diagnostics / cancel paths (not Kanban columns).
SideStatus = Literal["voided", "error"]

StorageStatus = UiStatus | SideStatus | Literal["draft", "pending_approval"]

WorkflowStage = Literal[1, 2, 3, 4, 5, 6, 7, 8]

UI_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "new",
        "under_review",
        "approved",
        "in_progress",
        "completed",
        "rejected",
    }
)

LEGACY_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "draft",
        "pending_approval",
        "approved",
        "rejected",
        "voided",
        "error",
    }
)

# Canonical storage labels after Phase 39a migration.
_TO_STORAGE: Final[dict[str, str]] = {
    "draft": "new",
    "pending_approval": "under_review",
    "new": "new",
    "under_review": "under_review",
    "approved": "approved",
    "in_progress": "in_progress",
    "completed": "completed",
    "rejected": "rejected",
    "voided": "voided",
    "error": "error",
}

# Tool / specialist output aliases for pre-39a callers.
_TO_LEGACY: Final[dict[str, str]] = {
    "new": "draft",
    "under_review": "pending_approval",
    "approved": "approved",
    "in_progress": "approved",  # no legacy in-progress; closest open approved work
    "completed": "approved",
    "rejected": "rejected",
    "voided": "voided",
    "error": "error",
    "draft": "draft",
    "pending_approval": "pending_approval",
}

_DEFAULT_STAGE_FOR_STATUS: Final[dict[str, int]] = {
    "new": 3,
    "draft": 3,
    "under_review": 4,
    "pending_approval": 4,
    "approved": 5,
    "in_progress": 6,
    "completed": 8,
    "rejected": 5,
    "voided": 5,
    "error": 2,
}

# Statuses from which complete_action_for_human may approve/reject.
AWAITING_APPROVAL_STORAGE: Final[frozenset[str]] = frozenset(
    {"under_review", "pending_approval"}
)


def normalize_status(status: str | None) -> str:
    """Return a lower-stripped status token (empty string if missing)."""
    if status is None:
        return ""
    return str(status).strip().lower()


def to_storage_status(status: str | None) -> str:
    """Map legacy or UI labels to the canonical DB enum label."""
    key = normalize_status(status)
    if not key:
        return "new"
    if key in _TO_STORAGE:
        return _TO_STORAGE[key]
    raise ValueError(f"Unknown opportunity status: {status!r}")


def to_legacy_status(status: str | None) -> str:
    """Map storage/UI labels back to pre-39a tool output vocabulary."""
    key = normalize_status(status)
    if not key:
        return "draft"
    if key in _TO_LEGACY:
        return _TO_LEGACY[key]
    raise ValueError(f"Unknown opportunity status: {status!r}")


def to_ui_status(status: str | None) -> str:
    """Map any known label to a Kanban UI status (side-states stay as-is)."""
    storage = to_storage_status(status)
    if storage in UI_STATUSES:
        return storage
    return storage


def default_workflow_stage(status: str | None) -> int:
    """Default internal stage (1–8) for a status label."""
    key = normalize_status(status)
    return int(_DEFAULT_STAGE_FOR_STATUS.get(key, 3))


def is_awaiting_approval(status: str | None) -> bool:
    """True when a human approver decision is still required."""
    return to_storage_status(status) in AWAITING_APPROVAL_STORAGE


def is_kanban_visible(status: str | None) -> bool:
    """True when the status belongs on the six-column board."""
    return to_storage_status(status) in UI_STATUSES


def format_display_id(sequence_value: int) -> str:
    """Format a per-tenant sequence integer as ``OPP-001``."""
    if sequence_value < 1:
        raise ValueError("display_id sequence must be >= 1")
    return f"OPP-{sequence_value:03d}"
