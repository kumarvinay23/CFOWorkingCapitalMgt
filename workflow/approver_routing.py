"""Approver threshold routing for Action Workflow (Phase 39f).

Reuses the specialist £100k Controller / £500k dual (CFO+Controller) bands,
aligned with ``config.GOVERNANCE_HIGH_RISK_GBP`` for the dual floor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import config
from cfo_agent.governance.models import (
    ROLE_CFO,
    ROLE_CODE_CFO,
    ROLE_CODE_CONTROLLER,
    ROLE_CONTROLLER,
)

__all__ = [
    "ApproverRouting",
    "TIER_CONTROLLER",
    "TIER_DUAL",
    "TIER_OWNER",
    "controller_threshold_gbp",
    "dual_threshold_gbp",
    "effective_impact_gbp",
    "format_approver_role",
    "resolve_approver_routing",
    "role_codes_match",
    "routing_from_row",
]

TIER_OWNER = "owner"
TIER_CONTROLLER = "controller"
TIER_DUAL = "dual"

# Display label for owner-tier cards (not an identity-directory role code).
ROLE_OWNER_LABEL = "Owner"

_DEFAULT_CONTROLLER_GBP = 100_000.0


def controller_threshold_gbp() -> float:
    try:
        return float(
            getattr(config, "WORKFLOW_CONTROLLER_THRESHOLD_GBP", _DEFAULT_CONTROLLER_GBP)
        )
    except (TypeError, ValueError):
        return _DEFAULT_CONTROLLER_GBP


def dual_threshold_gbp() -> float:
    try:
        return float(getattr(config, "GOVERNANCE_HIGH_RISK_GBP", 500_000.0))
    except (TypeError, ValueError):
        return 500_000.0


@dataclass(frozen=True)
class ApproverRouting:
    """Resolved approver tier for one opportunity impact amount."""

    tier: str
    primary_role: str
    approver_roles: tuple[str, ...]
    role_codes: tuple[str, ...]
    amount_gbp: float
    controller_threshold_gbp: float
    dual_threshold_gbp: float

    @property
    def requires_dual_approval(self) -> bool:
        return self.tier == TIER_DUAL

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "primary_role": self.primary_role,
            "approver_roles": list(self.approver_roles),
            "role_codes": list(self.role_codes),
            "amount_gbp": self.amount_gbp,
            "controller_threshold_gbp": self.controller_threshold_gbp,
            "dual_threshold_gbp": self.dual_threshold_gbp,
            "requires_dual_approval": self.requires_dual_approval,
        }


def effective_impact_gbp(
    row: Mapping[str, Any] | None = None,
    *,
    scope_edits: Mapping[str, Any] | None = None,
    amount_gbp: float | None = None,
) -> float:
    """Prefer explicit amount, then scope override, then forecast/estimate."""
    if amount_gbp is not None:
        try:
            return abs(float(amount_gbp))
        except (TypeError, ValueError):
            pass

    row_scope: Mapping[str, Any] = {}
    if row is not None:
        raw = row.get("scope_edits")
        if isinstance(raw, Mapping):
            row_scope = raw

    # Merge so an empty/partial ``scope_edits`` argument does not wipe the row's
    # persisted override (e.g. ``scope_edits={}`` still sees row amount_override).
    if scope_edits is None:
        scope: Mapping[str, Any] = row_scope
    elif isinstance(scope_edits, Mapping):
        scope = {**row_scope, **dict(scope_edits)}
    else:
        scope = row_scope

    if scope.get("amount_override_gbp") is not None:
        try:
            return abs(float(scope["amount_override_gbp"]))
        except (TypeError, ValueError):
            pass

    if row is not None:
        for key in ("estimated_cash_impact_gbp", "forecast_impact_gbp"):
            if row.get(key) is not None:
                try:
                    return abs(float(row[key]))
                except (TypeError, ValueError):
                    continue
    return 0.0


def resolve_approver_routing(
    amount_gbp: float | None,
    *,
    controller_floor: float | None = None,
    dual_floor: float | None = None,
) -> ApproverRouting:
    """Map impact £ to owner / Controller / dual (CFO+Controller)."""
    amount = 0.0
    if amount_gbp is not None:
        try:
            amount = abs(float(amount_gbp))
        except (TypeError, ValueError):
            amount = 0.0

    controller_floor = (
        float(controller_floor)
        if controller_floor is not None
        else controller_threshold_gbp()
    )
    dual_floor = float(dual_floor) if dual_floor is not None else dual_threshold_gbp()
    if dual_floor < controller_floor:
        dual_floor = controller_floor

    if amount >= dual_floor:
        return ApproverRouting(
            tier=TIER_DUAL,
            primary_role=ROLE_CFO,
            approver_roles=(ROLE_CONTROLLER, ROLE_CFO),
            role_codes=(ROLE_CODE_CONTROLLER, ROLE_CODE_CFO),
            amount_gbp=amount,
            controller_threshold_gbp=controller_floor,
            dual_threshold_gbp=dual_floor,
        )
    if amount >= controller_floor:
        return ApproverRouting(
            tier=TIER_CONTROLLER,
            primary_role=ROLE_CONTROLLER,
            approver_roles=(ROLE_CONTROLLER,),
            role_codes=(ROLE_CODE_CONTROLLER,),
            amount_gbp=amount,
            controller_threshold_gbp=controller_floor,
            dual_threshold_gbp=dual_floor,
        )
    return ApproverRouting(
        tier=TIER_OWNER,
        # Display label only — role_codes stays empty (any owner may act).
        primary_role=ROLE_OWNER_LABEL,
        approver_roles=(ROLE_OWNER_LABEL,),
        role_codes=(),
        amount_gbp=amount,
        controller_threshold_gbp=controller_floor,
        dual_threshold_gbp=dual_floor,
    )


def routing_from_row(
    row: Mapping[str, Any],
    *,
    scope_edits: Mapping[str, Any] | None = None,
) -> ApproverRouting:
    """Resolve routing from an opportunity row (and optional scope override)."""
    return resolve_approver_routing(
        effective_impact_gbp(row, scope_edits=scope_edits)
    )


def format_approver_role(routing: ApproverRouting) -> str:
    """Compact label stored on ``agent_opportunity.approver_role``."""
    if routing.tier == TIER_DUAL:
        return f"{ROLE_CONTROLLER}+{ROLE_CFO}"
    return routing.primary_role


def role_codes_match(
    principal_role: str | None,
    required_codes: Sequence[str],
) -> bool:
    if not required_codes:
        return True
    if not principal_role:
        return False
    return str(principal_role).strip().lower() in {
        str(code).strip().lower() for code in required_codes
    }
