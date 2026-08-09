"""Deterministic action-type policy matrix and evaluator (Phase 38a)."""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

from cfo_agent.governance.models import (
    ROLE_AP_MANAGER,
    ROLE_AR_MANAGER,
    ROLE_BILLING_MANAGER,
    ROLE_CFO,
    ROLE_CONTROLLER,
    ROLE_FINANCE,
    ROLE_LABEL_TO_CODE,
    ROLE_PROCUREMENT,
    ROLE_SYSTEM_OWNER,
    ROLE_TREASURER,
    ActionRequest,
    PolicyDecision,
    PolicyStatus,
)
from cfo_agent.workflow.status_map import is_awaiting_approval

if TYPE_CHECKING:
    from cfo_agent.governance.permissions import ResolvedActor

# Canonical action codes (product matrix + batch helpers).
ACTION_VIEW_DASHBOARD = "view_dashboard"
ACTION_CREATE_OPPORTUNITY = "create_opportunity"
ACTION_REVIEW_OPPORTUNITY = "review_opportunity"
ACTION_SEND_CUSTOMER_PAYMENT_REMINDER = "send_customer_payment_reminder"
ACTION_ISSUE_INVOICE = "issue_invoice"
ACTION_DELAY_SUPPLIER_PAYMENT = "delay_supplier_payment"
ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS = "change_supplier_payment_terms"
ACTION_EXPORT_BOARD_PACK = "export_board_pack"
ACTION_ERP_WRITE_BACK = "erp_write_back"
ACTION_ACCESS_SENSITIVE_DATA = "access_sensitive_data"

POLICY_UNKNOWN = "POL-UNK-001"
POLICY_SEGMENT = "POL-SEG-001"

_AUDIT_COUNTER = itertools.count(1)

_ACTION_ALIASES: dict[str, str] = {
    "send_reminder": ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
    "payment_reminder": ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
    "customer_payment_reminder": ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
    "send_customer_reminder": ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
    "issue_an_invoice": ACTION_ISSUE_INVOICE,
    "delay_payment": ACTION_DELAY_SUPPLIER_PAYMENT,
    "change_payment_terms": ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS,
    "change_supplier_terms": ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS,
    "export_boardpack": ACTION_EXPORT_BOARD_PACK,
    "board_pack_export": ACTION_EXPORT_BOARD_PACK,
    "erp_writeback": ACTION_ERP_WRITE_BACK,
    "erp_write": ACTION_ERP_WRITE_BACK,
    "review_opportunity": ACTION_REVIEW_OPPORTUNITY,
    "create_opportunity": ACTION_CREATE_OPPORTUNITY,
    "view_dashboard": ACTION_VIEW_DASHBOARD,
}


@dataclass(frozen=True, slots=True)
class PolicyRule:
    """Static matrix row for a known action."""

    action_code: str
    policy_check_id: str
    status: PolicyStatus
    approver_roles: tuple[str, ...]
    reason: str
    is_external: bool = False
    erp_gated: bool = False


POLICY_MATRIX: dict[str, PolicyRule] = {
    ACTION_VIEW_DASHBOARD: PolicyRule(
        action_code=ACTION_VIEW_DASHBOARD,
        policy_check_id="POL-VIEW-001",
        status="allowed",
        approver_roles=(),
        reason="Viewing dashboards is permitted without human approval.",
    ),
    ACTION_CREATE_OPPORTUNITY: PolicyRule(
        action_code=ACTION_CREATE_OPPORTUNITY,
        policy_check_id="POL-OPP-001",
        status="allowed",
        approver_roles=(),
        reason="Creating an opportunity record is permitted without human approval.",
    ),
    ACTION_REVIEW_OPPORTUNITY: PolicyRule(
        action_code=ACTION_REVIEW_OPPORTUNITY,
        policy_check_id="POL-OPP-REV-001",
        status="approval_required",
        approver_roles=(),
        reason="Opportunity review requires human approval under current policy.",
    ),
    ACTION_SEND_CUSTOMER_PAYMENT_REMINDER: PolicyRule(
        action_code=ACTION_SEND_CUSTOMER_PAYMENT_REMINDER,
        policy_check_id="POL-AR-REM-001",
        status="approval_required",
        approver_roles=(ROLE_AR_MANAGER,),
        reason=(
            "External customer communication cannot be sent automatically "
            "under current policy."
        ),
        is_external=True,
    ),
    ACTION_ISSUE_INVOICE: PolicyRule(
        action_code=ACTION_ISSUE_INVOICE,
        policy_check_id="POL-AR-INV-001",
        status="approval_required",
        approver_roles=(ROLE_BILLING_MANAGER, ROLE_CONTROLLER),
        reason=(
            "Issuing an invoice requires Billing Manager / Controller approval "
            "under current policy."
        ),
        is_external=True,
    ),
    ACTION_DELAY_SUPPLIER_PAYMENT: PolicyRule(
        action_code=ACTION_DELAY_SUPPLIER_PAYMENT,
        policy_check_id="POL-AP-DLY-001",
        status="approval_required",
        approver_roles=(ROLE_AP_MANAGER, ROLE_TREASURER),
        reason=(
            "Delaying a supplier payment requires AP Manager / Treasurer "
            "approval under current policy."
        ),
        is_external=True,
    ),
    ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS: PolicyRule(
        action_code=ACTION_CHANGE_SUPPLIER_PAYMENT_TERMS,
        policy_check_id="POL-AP-TRM-001",
        status="approval_required",
        approver_roles=(ROLE_PROCUREMENT, ROLE_FINANCE),
        reason=(
            "Changing supplier payment terms requires Procurement and Finance "
            "approval under current policy."
        ),
        is_external=True,
    ),
    ACTION_EXPORT_BOARD_PACK: PolicyRule(
        action_code=ACTION_EXPORT_BOARD_PACK,
        policy_check_id="POL-BP-EXP-001",
        status="approval_required",
        approver_roles=(ROLE_CFO,),
        reason="Board-pack export requires CFO approval under current policy.",
        is_external=True,
    ),
    ACTION_ERP_WRITE_BACK: PolicyRule(
        action_code=ACTION_ERP_WRITE_BACK,
        policy_check_id="POL-ERP-001",
        status="blocked",
        approver_roles=(ROLE_SYSTEM_OWNER, ROLE_CONTROLLER),
        reason="ERP write-back is disabled under current policy.",
        is_external=True,
        erp_gated=True,
    ),
    ACTION_ACCESS_SENSITIVE_DATA: PolicyRule(
        action_code=ACTION_ACCESS_SENSITIVE_DATA,
        policy_check_id="POL-SENS-001",
        status="allowed",
        approver_roles=(),
        reason="Sensitive financial data access is permitted when logged for audit.",
    ),
}


def allocate_audit_event_id() -> str:
    """Allocate an in-memory AUD-* id (persisted store arrives in Phase 38c)."""
    return f"AUD-{next(_AUDIT_COUNTER):05d}"


def reset_audit_event_counter(start: int = 1) -> None:
    """Test helper to make AUD-* ids deterministic."""
    global _AUDIT_COUNTER
    _AUDIT_COUNTER = itertools.count(start)


def normalise_action_code(raw: str | None) -> str | None:
    """Map free-text / aliases to a canonical action code, or None if empty."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    snake = re.sub(r"[\s\-]+", "_", text.lower())
    snake = re.sub(r"[^a-z0-9_]", "", snake)
    if snake in POLICY_MATRIX:
        return snake
    return _ACTION_ALIASES.get(snake, snake)


def role_codes_for(labels: tuple[str, ...] | list[str]) -> list[str]:
    return [ROLE_LABEL_TO_CODE[label] for label in labels if label in ROLE_LABEL_TO_CODE]


def evaluate_policy(
    request: ActionRequest | Mapping[str, Any],
    *,
    erp_writeback_enabled: bool = False,
    approval_policy: str = "human_approval_required",
    audit_event_id: str | None = None,
    actor_context: ResolvedActor | None = None,
    enforce_permissions: bool = False,
) -> PolicyDecision:
    """Evaluate a single action against the product policy matrix.

    Phase 38b optionally enforces identity-directory permissions when
    ``enforce_permissions`` is true and ``actor_context`` is supplied (or
    resolved by the caller). Persistence remains Phase 38c.
    """
    # Local import avoids a package cycle with ``governance.permissions``.
    from cfo_agent.governance.permissions import (
        ResolvedActor,
        check_actor_permission,
    )

    req = (
        request
        if isinstance(request, ActionRequest)
        else ActionRequest.model_validate(dict(request))
    )
    action = normalise_action_code(req.action_requested) or ""
    event_id = audit_event_id or allocate_audit_event_id()

    if not action or action not in POLICY_MATRIX:
        return PolicyDecision(
            policy_check_id=POLICY_UNKNOWN,
            action_requested=req.action_requested,
            status="blocked",
            reason="Unknown action is prohibited by default.",
            audit_event_id=event_id,
            actor=req.actor,
            opportunity_id=req.opportunity_id,
        )

    rule = POLICY_MATRIX[action]

    # ERP write-back: blocked unless explicitly enabled, then dual approval.
    if rule.erp_gated and not erp_writeback_enabled:
        return _decision_from_rule(
            rule,
            request=req,
            status="blocked",
            reason="ERP write-back is disabled under current policy.",
            event_id=event_id,
        )

    if enforce_permissions:
        resolved = actor_context
        if resolved is None:
            resolved = ResolvedActor(
                actor_id=req.actor,
                actor_type="unknown",
                found=False,
                active=False,
                granted_roles=(),
                segment_scope=(),
            )
        denial = check_actor_permission(
            resolved,
            action_requested=action,
            segment=req.segment,
        )
        if denial is not None:
            return PolicyDecision(
                policy_check_id=denial.policy_check_id,
                action_requested=req.action_requested,
                status="blocked",
                reason=denial.reason,
                audit_event_id=event_id,
                actor=req.actor,
                opportunity_id=req.opportunity_id,
            )

    # ERP enabled → dual-approval path (after permission check).
    if rule.erp_gated and erp_writeback_enabled:
        return _decision_from_rule(
            rule,
            request=req,
            status="approval_required",
            reason=(
                "ERP write-back requires System Owner and Finance Controller "
                "approval under current policy."
            ),
            event_id=event_id,
        )

    # External side effects never auto-allowed under the default approval policy.
    if (
        rule.is_external
        and rule.status == "approval_required"
        and approval_policy == "human_approval_required"
    ):
        return _decision_from_rule(rule, request=req, event_id=event_id)

    if rule.status == "allowed":
        return _decision_from_rule(rule, request=req, event_id=event_id)

    return _decision_from_rule(rule, request=req, event_id=event_id)


def evaluate_segment_block(
    *,
    actor: str,
    opportunity_id: str | None,
    segment: str,
    event_id: str | None = None,
) -> PolicyDecision:
    """Blocked decision when an opportunity falls outside authorised entities."""
    return PolicyDecision(
        policy_check_id=POLICY_SEGMENT,
        action_requested=ACTION_REVIEW_OPPORTUNITY,
        status="blocked",
        reason=f"opportunity segment {segment!r} outside authorised entities",
        audit_event_id=event_id or allocate_audit_event_id(),
        actor=actor,
        opportunity_id=opportunity_id,
    )


def derive_action_from_opportunity(opportunity: Mapping[str, Any]) -> str:
    """Best-effort action code for batch opportunity review."""
    recommended = opportunity.get("recommended_action")
    candidates: list[Any] = [
        opportunity.get("action_requested"),
        opportunity.get("action_type"),
        opportunity.get("action_code"),
    ]
    if isinstance(recommended, dict):
        candidates.extend(
            [
                recommended.get("action_requested"),
                recommended.get("action_type"),
                recommended.get("action_code"),
            ]
        )
    elif isinstance(recommended, str):
        candidates.append(recommended)

    for candidate in candidates:
        code = normalise_action_code(str(candidate) if candidate is not None else None)
        if code and code in POLICY_MATRIX:
            return code

    status = str(
        opportunity.get("status") or opportunity.get("opportunity_status") or ""
    ).strip()
    try:
        awaiting = is_awaiting_approval(status)
    except ValueError:
        awaiting = status == "pending_approval"
    if awaiting:
        return ACTION_REVIEW_OPPORTUNITY
    return ACTION_CREATE_OPPORTUNITY


def _decision_from_rule(
    rule: PolicyRule,
    *,
    request: ActionRequest,
    event_id: str,
    status: PolicyStatus | None = None,
    reason: str | None = None,
) -> PolicyDecision:
    resolved_status = status or rule.status
    roles = list(rule.approver_roles) if resolved_status == "approval_required" else []
    primary = roles[0] if roles else None
    return PolicyDecision(
        policy_check_id=rule.policy_check_id,
        action_requested=request.action_requested
        if request.action_requested
        else rule.action_code,
        status=resolved_status,
        required_approver_role=primary,
        required_approver_roles=roles,
        required_approver_role_codes=role_codes_for(roles),
        reason=reason or rule.reason,
        audit_event_id=event_id,
        actor=request.actor,
        opportunity_id=request.opportunity_id,
    )
