"""Agent workspace validation — orchestrator E2E dashboard checks."""

from __future__ import annotations

from typing import Any

from cfo_agent.agent.registry import (
    BILLING_LEAKAGE_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    IMPLEMENTED_SPECIALIST_IDS,
    PAYABLES_AGENT_ID,
    RECEIVABLES_AGENT_ID,
)
from cfo_agent.api.dashboard_routes import (
    _AGENT_CATALOG,
    _build_card,
    _load_workspace_runs,
)

_VALIDATED_SPECIALIST_IDS: tuple[str, ...] = (
    RECEIVABLES_AGENT_ID,
    PAYABLES_AGENT_ID,
    BILLING_LEAKAGE_AGENT_ID,
    CONTRACT_TERMS_AGENT_ID,
    CASH_FORECAST_AGENT_ID,
)


_OPPORTUNITY_OUTPUT_AGENTS = frozenset(
    {BILLING_LEAKAGE_AGENT_ID, CONTRACT_TERMS_AGENT_ID}
)


def _validate_child_output(agent_id: str, output: Any) -> list[str]:
    """Return per-agent shape issues for a child run's output payload."""
    if not isinstance(output, dict):
        return [f"{agent_id}: child run output is not a JSON object"]

    if agent_id == CASH_FORECAST_AGENT_ID:
        forecast = output.get("forecast")
        if not isinstance(forecast, dict) or forecast.get("horizon_weeks") is None:
            return [f"{agent_id}: output.forecast.horizon_weeks missing"]
        return []

    if agent_id == PAYABLES_AGENT_ID:
        if not isinstance(output.get("summary"), dict):
            return [f"{agent_id}: output.summary missing"]
        return []

    if agent_id in _OPPORTUNITY_OUTPUT_AGENTS:
        issues: list[str] = []
        if not isinstance(output.get("summary"), dict):
            issues.append(f"{agent_id}: output.summary missing")
        if not isinstance(output.get("opportunities"), list):
            issues.append(f"{agent_id}: output.opportunities missing")
        return issues

    return []


def _validate_specialist_card(
    agent_id: str,
    *,
    catalog_by_id: dict[str, Any],
    child_by_agent: dict[str, Any],
    parent_run_id: str | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Build one specialist card and collect its validation issues.

    Returns ``(card_summary, issues)``. ``card_summary`` is ``None`` when the
    card is skipped (no child run for a parent-scoped request).
    """
    if agent_id not in IMPLEMENTED_SPECIALIST_IDS:
        return None, [f"{agent_id}: not registered as implemented specialist"]

    catalog = catalog_by_id.get(agent_id)
    if catalog is None:
        return None, [f"{agent_id}: missing dashboard catalog entry"]

    child = child_by_agent.get(agent_id)
    if parent_run_id and child is None:
        return None, []

    card = _build_card(catalog, child)
    summary = {
        "agent_id": agent_id,
        "title": card.title,
        "data_source": card.data_source,
        "run_id": card.run_id,
        "status": card.status,
        "key_finding": card.key_finding,
    }

    issues: list[str] = []
    if card.data_source != "live":
        issues.append(f"{agent_id}: expected data_source=live, got {card.data_source!r}")
    if not card.run_id:
        issues.append(f"{agent_id}: missing run_id on workspace card")
    if child is not None:
        issues.extend(_validate_child_output(agent_id, child.get("output")))
    return summary, issues


def validate_agent_workspace(
    *,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    """Validate dashboard specialist cards resolve to live stored runs.

    Returns a report dict with ``ok``, per-card summaries, and ``issues``.
    """
    child_by_agent, parent, last_sync = _load_workspace_runs(parent_run_id=parent_run_id)
    catalog_by_id = {str(item["agent_id"]): item for item in _AGENT_CATALOG}

    cards: list[dict[str, Any]] = []
    issues: list[str] = []
    for agent_id in _VALIDATED_SPECIALIST_IDS:
        card, card_issues = _validate_specialist_card(
            agent_id,
            catalog_by_id=catalog_by_id,
            child_by_agent=child_by_agent,
            parent_run_id=parent_run_id,
        )
        if card is not None:
            cards.append(card)
        issues.extend(card_issues)

    effective_parent = parent_run_id
    if effective_parent is None and parent is not None:
        effective_parent = str(parent.get("run_id") or "") or None

    return {
        "ok": not issues,
        "parent_run_id": effective_parent,
        "last_sync_at": last_sync.isoformat() if last_sync is not None else None,
        "cards": cards,
        "issues": issues,
    }
