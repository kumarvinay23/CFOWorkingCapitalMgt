"""Per-agent role map with identity-directory override (Phase 23).

The executor intersects granted roles with each tool's ``permission`` column.
When ``identity_directory`` is present, service principals are resolved from
that table; otherwise the static map below is used as a dev fallback.
"""
from __future__ import annotations

HUMAN_REVIEWER_AGENT_ID = "human-reviewer"
HUMAN_REVIEWER_ROLES: tuple[str, ...] = ("role:human.action.complete",)

#: Queue ``owner`` values used by tiered approval routing (Phase 20).
TIERED_APPROVAL_OWNERS: frozenset[str] = frozenset(
    {
        "ar_lead",
        "ap_lead",
        "treasury_lead",
        "commercial_finance",
        "controller",
        "cfo",
        # Phase 38d — governance action-matrix owners
        "billing_manager",
        "procurement",
        "finance",
        "system_owner",
        "contract_owner",
    }
)

AGENT_ROLE_MAP: dict[str, tuple[str, ...]] = {
    "receivables-agent": (
        "role:agent.ar.read",
        "role:agent.contracts.read",
        "role:agent.treasury.read",
        "role:agent.external.read",
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.opportunity.write",
        "role:agent.action.queue",
    ),
    "payables-agent": (
        "role:agent.ap.read",
        "role:agent.contracts.read",
        "role:agent.treasury.read",
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.opportunity.write",
        "role:agent.action.queue",
    ),
    "cash-forecast-agent": (
        "role:agent.treasury.read",
        "role:agent.ar.read",
        "role:agent.ap.read",
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.opportunity.write",
        "role:agent.action.queue",
    ),
    "billing-leakage-agent": (
        "role:agent.billing.read",
        "role:agent.contracts.read",
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.opportunity.write",
        "role:agent.action.queue",
    ),
    "contract-terms-agent": (
        "role:agent.contracts.read",
        "role:agent.billing.read",
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.opportunity.write",
        "role:agent.action.queue",
    ),
    # User-driven simulator: metrics + confidence + optional evidence / human
    # routing. No opportunity.write — it reads the pool, never emits into it.
    "scenario-simulation-agent": (
        "role:agent.metrics.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.action.queue",
    ),
    # Board-pack synthesiser (Phase 37e tool roles).
    "cfo-narrative-agent": (
        "role:agent.metrics.read",
        "role:agent.opportunity.read",
        "role:agent.board_pack.read",
        "role:agent.confidence.score",
        "role:agent.evidence.write",
        "role:agent.action.queue",
    ),
}


def granted_roles_for(agent_id: str) -> tuple[str, ...]:
    """Return roles granted to an agent, or empty if unknown."""
    if agent_id == HUMAN_REVIEWER_AGENT_ID:
        return HUMAN_REVIEWER_ROLES
    return AGENT_ROLE_MAP.get(agent_id, ())