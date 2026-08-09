"""Expected catalogue constants for Phase 1 validation."""

from __future__ import annotations

EXPECTED_TOOL_IDS: tuple[str, ...] = (
    "read_ar_ledger",
    "read_ar_payments",
    "read_ar_disputes",
    "read_ap_ledger",
    "read_ap_payments",
    "read_contracts",
    "read_contract_documents",
    "read_invoices",
    "read_bank_balances",
    "read_payroll_calendar",
    "read_tax_calendar",
    "read_treasury_overrides",
    "read_forecast_variance",
    "get_kpi",
    "score_confidence",
    "extract_contract_terms",
    "get_credit_signal",
    "read_opportunities",
    "read_prior_board_packs",
    "write_opportunity",
    "queue_action_for_human",
    "complete_action_for_human",
    "emit_evidence",
)

ACTIVE_TOOL_IDS: frozenset[str] = frozenset(
    {
        "read_ar_ledger",
        "read_ar_payments",
        "read_ar_disputes",
        "read_ap_ledger",
        "read_ap_payments",
        "read_contracts",
        "read_contract_documents",
        "read_invoices",
        "read_bank_balances",
        "read_payroll_calendar",
        "read_tax_calendar",
        "read_treasury_overrides",
        "read_forecast_variance",
        "read_opportunities",
        "read_prior_board_packs",
        "get_kpi",
        "extract_contract_terms",
        "get_credit_signal",
        "emit_evidence",
        "write_opportunity",
        "score_confidence",
        "queue_action_for_human",
        "complete_action_for_human",
    }
)

STUB_TOOL_IDS: frozenset[str] = frozenset(set(EXPECTED_TOOL_IDS) - ACTIVE_TOOL_IDS)

_AR_READ = "role:agent.ar.read"

TOOL_PERMISSIONS: dict[str, str] = {
    "read_ar_ledger": _AR_READ,
    "read_ar_payments": _AR_READ,
    "read_ar_disputes": _AR_READ,
    "read_ap_ledger": "role:agent.ap.read",
    "read_ap_payments": "role:agent.ap.read",
    "read_contracts": "role:agent.contracts.read",
    "read_contract_documents": "role:agent.contracts.read",
    "read_invoices": "role:agent.billing.read",
    "read_bank_balances": "role:agent.treasury.read",
    "read_payroll_calendar": "role:agent.treasury.read",
    "read_tax_calendar": "role:agent.treasury.read",
    "read_treasury_overrides": "role:agent.treasury.read",
    "read_forecast_variance": "role:agent.treasury.read",
    "read_opportunities": "role:agent.opportunity.read",
    "read_prior_board_packs": "role:agent.board_pack.read",
    "get_kpi": "role:agent.metrics.read",
    "score_confidence": "role:agent.confidence.score",
    "extract_contract_terms": "role:agent.contracts.read",
    "get_credit_signal": "role:agent.external.read",
    "write_opportunity": "role:agent.opportunity.write",
    "queue_action_for_human": "role:agent.action.queue",
    "complete_action_for_human": "role:human.action.complete",
    "emit_evidence": "role:agent.evidence.write",
}
