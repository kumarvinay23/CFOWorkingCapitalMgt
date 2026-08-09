"""Action queue resolution mapping and transition guards."""

from __future__ import annotations

QUEUE_STATUSES: frozenset[str] = frozenset(
    {"queued", "assigned", "processing", "completed", "cancelled"}
)

OPEN_QUEUE_STATUSES: frozenset[str] = frozenset(
    {"queued", "assigned", "processing"}
)

TERMINAL_QUEUE_STATUSES: frozenset[str] = frozenset(
    {"completed", "cancelled"}
)

VALID_RESOLUTIONS: frozenset[str] = frozenset({"approve", "reject", "cancel"})


def resolve_human_action(
    resolution: str,
) -> tuple[str, str | None]:
    """Map a human resolution to queue and opportunity terminal statuses.

    Returns:
        ``(queue_terminal_status, opportunity_status)`` where ``opportunity_status``
        is ``None`` when no linked opportunity should be updated.
    """
    if resolution not in VALID_RESOLUTIONS:
        raise ValueError(
            f"resolution must be one of {sorted(VALID_RESOLUTIONS)}; got {resolution!r}"
        )
    if resolution == "approve":
        return "completed", "approved"
    if resolution == "reject":
        return "completed", "rejected"
    return "cancelled", "voided"


def assert_queue_is_open(current_status: str, *, queue_id: str) -> None:
    """Raise when a queue row is terminal or has an invalid lifecycle status."""
    if current_status in TERMINAL_QUEUE_STATUSES:
        raise ValueError(
            f"Action processing halted: queue {queue_id} is already in a terminal "
            f"state ({current_status!r}) and cannot accept further transitions."
        )
    if current_status not in OPEN_QUEUE_STATUSES:
        raise ValueError(
            f"Action processing halted: queue {queue_id} possesses an invalid or "
            f"corrupted lifecycle status: {current_status!r}."
        )
