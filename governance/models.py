"""Typed contracts for Governance & Audit policy decisions (Phase 38a)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

PolicyStatus = Literal["allowed", "approval_required", "blocked"]

AGENT_NAME = "governance_audit_agent"

# Product-facing role labels (API / audit response strings).
ROLE_AR_MANAGER = "AR Manager"
ROLE_BILLING_MANAGER = "Billing Manager"
ROLE_CONTROLLER = "Controller"
ROLE_AP_MANAGER = "AP Manager"
ROLE_TREASURER = "Treasurer"
ROLE_PROCUREMENT = "Procurement"
ROLE_FINANCE = "Finance"
ROLE_CFO = "CFO"
ROLE_SYSTEM_OWNER = "System Owner"

# Identity-directory role codes (Phase 38b will resolve principals against these).
ROLE_CODE_AR_LEAD = "ar_lead"
ROLE_CODE_BILLING_MANAGER = "billing_manager"
ROLE_CODE_CONTROLLER = "controller"
ROLE_CODE_AP_LEAD = "ap_lead"
ROLE_CODE_TREASURY_LEAD = "treasury_lead"
ROLE_CODE_PROCUREMENT = "procurement"
ROLE_CODE_FINANCE = "finance"
ROLE_CODE_CFO = "cfo"
ROLE_CODE_SYSTEM_OWNER = "system_owner"

ROLE_LABEL_TO_CODE: dict[str, str] = {
    ROLE_AR_MANAGER: ROLE_CODE_AR_LEAD,
    ROLE_BILLING_MANAGER: ROLE_CODE_BILLING_MANAGER,
    ROLE_CONTROLLER: ROLE_CODE_CONTROLLER,
    ROLE_AP_MANAGER: ROLE_CODE_AP_LEAD,
    ROLE_TREASURER: ROLE_CODE_TREASURY_LEAD,
    ROLE_PROCUREMENT: ROLE_CODE_PROCUREMENT,
    ROLE_FINANCE: ROLE_CODE_FINANCE,
    ROLE_CFO: ROLE_CODE_CFO,
    ROLE_SYSTEM_OWNER: ROLE_CODE_SYSTEM_OWNER,
}


class ActionRequest(BaseModel):
    """Canonical single-action gate input (product worked example)."""

    model_config = ConfigDict(frozen=True, extra="allow")

    action_requested: str
    actor: str
    customer: str | None = None
    channel: str | None = None
    supplier: str | None = None
    opportunity_id: str | None = None
    amount_gbp: float | None = None
    segment: str | None = None


class PolicyDecision(BaseModel):
    """Product decision envelope returned for every policy check."""

    model_config = ConfigDict(frozen=True)

    agent_name: str = AGENT_NAME
    policy_check_id: str
    action_requested: str
    status: PolicyStatus
    required_approver_role: str | None = None
    required_approver_roles: list[str] = Field(default_factory=list)
    required_approver_role_codes: list[str] = Field(default_factory=list)
    reason: str
    audit_event_id: str
    queue_id: str | None = None
    actor: str
    redactions_applied: list[str] = Field(default_factory=list)
    opportunity_id: str | None = None


class GovernanceBatchOutput(BaseModel):
    """Orchestrator-compatible batch output with per-item decisions."""

    model_config = ConfigDict(frozen=True)

    agent_name: str = AGENT_NAME
    passed: bool
    violations: list[str] = Field(default_factory=list)
    actions_requiring_approval: int = 0
    high_risk_items: int = 0
    audit_logged: bool = True
    decisions: list[PolicyDecision] = Field(default_factory=list)
    # Single-action convenience: present when the goal requested one action.
    policy_check_id: str | None = None
    action_requested: str | None = None
    status: PolicyStatus | None = None
    required_approver_role: str | None = None
    required_approver_roles: list[str] = Field(default_factory=list)
    reason: str | None = None
    audit_event_id: str | None = None
    actor: str | None = None
    queue_id: str | None = None
    redactions_applied: list[str] = Field(default_factory=list)


def decision_to_dict(decision: PolicyDecision) -> dict[str, Any]:
    return decision.model_dump(mode="json")
