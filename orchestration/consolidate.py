"""Consolidate, deduplicate and rank opportunities from specialist agents."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

__all__ = [
    "cash_impact_gbp",
    "consolidate_opportunities",
    "dedupe_key",
    "extract_opportunity_pool_from_child_runs",
    "is_actionable_opportunity",
    "latest_child_run_per_agent",
    "liquidity_shortfall_narrative_clause",
    "opportunity_label",
    "priority_score",
]

_SINGLE_OPPORTUNITY_MARKERS = frozenset(
    {
        "opportunity_id",
        "id",
        "estimated_cash_impact",
        "estimated_cash_impact_gbp",
        "impact_amount",
    }
)

_NON_ACTIONABLE_STATUSES = frozenset({"error", "skipped"})
_NON_ACTIONABLE_CATEGORIES = frozenset({"diagnostic"})


def cash_impact_gbp(opportunity: dict[str, Any]) -> float:
    """Normalize cash impact from specialist agent opportunity payloads."""
    for key in ("estimated_cash_impact_gbp", "estimated_cash_impact", "impact_amount"):
        value = opportunity.get(key)
        if value is not None:
            return float(value)
    return 0.0


def opportunity_label(opportunity: dict[str, Any]) -> str:
    """Human-readable label for an opportunity when ``title`` is absent."""
    title = opportunity.get("title") or opportunity.get("recommendation")
    if title:
        return str(title)

    recommended = (
        opportunity.get("recommended_action")
        if isinstance(opportunity.get("recommended_action"), dict)
        else {}
    )
    summary = str(recommended.get("summary") or "")
    if summary:
        if " for " in summary and ":" in summary:
            return summary.split(" for ", 1)[1].split(":", 1)[0].strip()
        if ":" in summary:
            return summary.split(":", 1)[0].strip()
        return summary[:120]

    customer_name = opportunity.get("customer_name")
    if customer_name:
        return str(customer_name)

    customer_id = str(opportunity.get("customer_id") or "")
    category = str(opportunity.get("category") or "opportunity").replace("_", " ")
    if customer_id:
        return f"{customer_id} ({category})"
    return "Top opportunity"


def liquidity_shortfall_narrative_clause(opportunities: list[dict[str, Any]]) -> str:
    """Return a treasury liquidity sentence when consolidated ops include shortfalls."""
    liquidity = [
        opp
        for opp in opportunities
        if str(opp.get("category") or "") == "liquidity_shortfall"
    ]
    if not liquidity:
        return ""

    top = max(liquidity, key=lambda o: abs(cash_impact_gbp(o)))
    impact = abs(cash_impact_gbp(top))
    if impact <= 0:
        return ""
    title = opportunity_label(top)
    return f" Treasury liquidity shortfall of GBP {impact:,.0f} flagged — {title}."


def is_actionable_opportunity(opportunity: dict[str, Any]) -> bool:
    """Return False for diagnostic/error rows that should not enter the action plan."""
    if str(opportunity.get("status") or "") in _NON_ACTIONABLE_STATUSES:
        return False
    if str(opportunity.get("category") or "") in _NON_ACTIONABLE_CATEGORIES:
        return False
    return True


def latest_child_run_per_agent(child_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the most recent child run per agent when a parent has duplicate dispatches."""
    latest: dict[str, dict[str, Any]] = {}
    for run in child_runs:
        if not isinstance(run, dict):
            continue
        agent_id = str(run.get("agent_id") or "")
        if not agent_id:
            continue
        existing = latest.get(agent_id)
        if existing is None or _run_sort_key(run) >= _run_sort_key(existing):
            latest[agent_id] = run
    return list(latest.values())


def _safe_parse_datetime(val: Any) -> datetime:
    """Safely convert strings or datetime objects to a standard comparison baseline."""
    if isinstance(val, datetime):
        return val
    if isinstance(val, str) and val:
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.min


def _run_sort_key(run: dict[str, Any]) -> tuple[datetime, datetime, str]:
    """Provide a reliable temporal sorting key for runs."""
    started = _safe_parse_datetime(run.get("started_at"))
    finished = _safe_parse_datetime(run.get("finished_at"))
    return (started, finished, str(run.get("run_id") or ""))


def dedupe_key(opportunity: dict[str, Any]) -> tuple[str, ...]:
    """Stable fingerprint for cross-agent deduplication.

    Includes structural fallbacks to avoid global collisions on missing attributes.
    """
    customer_id = str(opportunity.get("customer_id") or "")
    category = str(opportunity.get("category") or "")

    action_type = ""
    recommended = opportunity.get("recommended_action")
    if isinstance(recommended, dict):
        action_type = str(recommended.get("action_type") or "")

    opportunity_ref = str(
        opportunity.get("opportunity_id")
        or opportunity.get("id")
        or opportunity.get("reference")
        or opportunity.get("title")
        or opportunity.get("recommendation")
        or ""
    )

    return (customer_id, category, action_type, opportunity_ref)


def priority_score(opportunity: dict[str, Any]) -> float:
    """Rank by estimated impact weighted by confidence."""
    impact = abs(cash_impact_gbp(opportunity))
    confidence = float(opportunity.get("confidence") or 0.0)
    return round(impact * confidence, 4)


def _extract_opportunities(output: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Return opportunity rows from a child output payload, or None if unsupported."""
    opportunities = output.get("opportunities")
    if isinstance(opportunities, list):
        return opportunities

    if any(marker in output for marker in _SINGLE_OPPORTUNITY_MARKERS):
        return [output]
    return None


_POOL_OVERLAY_EXCLUDED_CATEGORIES = frozenset(
    {
        "liquidity_shortfall",
        "diagnostic",
    }
)
_POOL_OVERLAY_EXCLUDED_AGENTS = frozenset(
    {
        "cash-forecast-agent",
        "data-quality-agent",
        "governance-audit-agent",
        "cfo-narrative-agent",
        "working-capital-orchestrator",
    }
)


def extract_opportunity_pool_from_child_runs(
    child_runs: list[dict[str, Any]],
    *,
    exclude_agent_ids: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Collect sibling specialist opportunities for cash-forecast pool overlay."""
    excluded = _POOL_OVERLAY_EXCLUDED_AGENTS if exclude_agent_ids is None else exclude_agent_ids
    pool: list[dict[str, Any]] = []

    for run in latest_child_run_per_agent(child_runs):
        if not isinstance(run, dict):
            continue
        agent_id = str(run.get("agent_id") or "")
        if agent_id in excluded:
            continue
        output = run.get("output")
        if not isinstance(output, dict):
            continue
        opportunities = _extract_opportunities(output)
        if not opportunities:
            continue
        for raw in opportunities:
            if not isinstance(raw, dict):
                continue
            if not is_actionable_opportunity(raw):
                continue
            category = str(raw.get("category") or "")
            if category in _POOL_OVERLAY_EXCLUDED_CATEGORIES:
                continue
            if str(raw.get("product_category") or "") == "cash_dip_risk":
                continue
            impact = cash_impact_gbp(raw)
            if impact == 0.0:
                continue
            enriched = copy.deepcopy(raw)
            enriched.setdefault("source_agent_id", agent_id)
            enriched.setdefault("estimated_cash_impact_gbp", impact)
            pool.append(enriched)
    return pool


def consolidate_opportunities(
    child_runs: list[dict[str, Any]],
    *,
    materiality_threshold: float = 0.0,
) -> list[dict[str, Any]]:
    """Merge opportunities from child runs, dedupe and rank by priority score."""
    merged: dict[tuple[str, ...], dict[str, Any]] = {}

    for run in latest_child_run_per_agent(child_runs):
        if not isinstance(run, dict):
            continue

        output = run.get("output")
        if not isinstance(output, dict):
            continue

        agent_id = str(run.get("agent_id") or "")
        if agent_id in {
            "data-quality-agent",
            "governance-audit-agent",
            "cfo-narrative-agent",
            "working-capital-orchestrator",
        }:
            continue

        opportunities = _extract_opportunities(output)
        if not opportunities:
            continue

        for raw in opportunities:
            if not isinstance(raw, dict):
                continue
            if not is_actionable_opportunity(raw):
                continue

            impact = cash_impact_gbp(raw)
            if abs(impact) < materiality_threshold:
                continue

            enriched = copy.deepcopy(raw)
            enriched.setdefault("source_agent_id", agent_id)

            if "estimated_cash_impact_gbp" not in enriched:
                enriched["estimated_cash_impact_gbp"] = impact

            enriched["priority_score"] = priority_score(enriched)
            key = dedupe_key(enriched)
            existing = merged.get(key)
            if existing is None or enriched["priority_score"] > existing["priority_score"]:
                merged[key] = enriched

    return sorted(
        merged.values(),
        key=lambda item: item.get("priority_score", 0.0),
        reverse=True,
    )
