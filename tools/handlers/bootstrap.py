"""Register tool handlers on a :class:`HandlerRegistry`."""

from __future__ import annotations

from sqlalchemy import Engine

from cfo_agent.tools.handlers.emit_evidence import make_emit_evidence_handler
from cfo_agent.tools.handlers.extract_contract_terms import (
    make_extract_contract_terms_handler,
)
from cfo_agent.tools.handlers.complete_action_for_human import (
    make_complete_action_for_human_handler,
)
from cfo_agent.tools.handlers.queue_action_for_human import (
    make_queue_action_for_human_handler,
)
from cfo_agent.tools.handlers.get_kpi import make_get_kpi_handler
from cfo_agent.tools.handlers.score_confidence import make_score_confidence_handler
from cfo_agent.tools.handlers.write_opportunity import make_write_opportunity_handler
from cfo_agent.tools.handlers.registry import HandlerRegistry
from cfo_agent.tools.handlers.get_credit_signal import make_get_credit_signal_handler
from cfo_agent.tools.handlers.read_ar_disputes import make_read_ar_disputes_handler
from cfo_agent.tools.handlers.read_ar_ledger import make_read_ar_ledger_handler
from cfo_agent.tools.handlers.read_ar_payments import make_read_ar_payments_handler
from cfo_agent.tools.handlers.read_ap_ledger import make_read_ap_ledger_handler
from cfo_agent.tools.handlers.read_ap_payments import make_read_ap_payments_handler
from cfo_agent.tools.handlers.read_bank_balances import make_read_bank_balances_handler
from cfo_agent.tools.handlers.read_contract_documents import (
    make_read_contract_documents_handler,
)
from cfo_agent.tools.handlers.read_contracts import make_read_contracts_handler
from cfo_agent.tools.handlers.read_invoices import make_read_invoices_handler
from cfo_agent.tools.handlers.read_payroll_calendar import make_read_payroll_calendar_handler
from cfo_agent.tools.handlers.read_tax_calendar import make_read_tax_calendar_handler
from cfo_agent.tools.handlers.read_forecast_variance import make_read_forecast_variance_handler
from cfo_agent.tools.handlers.read_opportunities import make_read_opportunities_handler
from cfo_agent.tools.handlers.read_prior_board_packs import (
    make_read_prior_board_packs_handler,
)
from cfo_agent.tools.handlers.read_treasury_overrides import make_read_treasury_overrides_handler

READ_HANDLER_TOOL_IDS: tuple[str, ...] = (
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
    "get_credit_signal",
)

COMPUTE_HANDLER_TOOL_IDS: tuple[str, ...] = (
    "get_kpi",
    "score_confidence",
    "extract_contract_terms",
)

WRITE_HANDLER_TOOL_IDS: tuple[str, ...] = (
    "emit_evidence",
    "write_opportunity",
    "queue_action_for_human",
    "complete_action_for_human",
)

ACTIVE_HANDLER_TOOL_IDS: tuple[str, ...] = (
    READ_HANDLER_TOOL_IDS + COMPUTE_HANDLER_TOOL_IDS + WRITE_HANDLER_TOOL_IDS
)


def register_read_handlers(handlers: HandlerRegistry, engine: Engine) -> None:
    """Wire the active read adapters to the shared engine pool."""
    handlers.register("read_ar_ledger", make_read_ar_ledger_handler(engine))
    handlers.register("read_ar_payments", make_read_ar_payments_handler(engine))
    handlers.register("read_ar_disputes", make_read_ar_disputes_handler(engine))
    handlers.register("read_ap_ledger", make_read_ap_ledger_handler(engine))
    handlers.register("read_ap_payments", make_read_ap_payments_handler(engine))
    handlers.register("read_contracts", make_read_contracts_handler(engine))
    handlers.register(
        "read_contract_documents",
        make_read_contract_documents_handler(engine),
    )
    handlers.register("read_invoices", make_read_invoices_handler(engine))
    handlers.register("read_bank_balances", make_read_bank_balances_handler(engine))
    handlers.register("read_payroll_calendar", make_read_payroll_calendar_handler(engine))
    handlers.register("read_tax_calendar", make_read_tax_calendar_handler(engine))
    handlers.register(
        "read_treasury_overrides",
        make_read_treasury_overrides_handler(engine),
    )
    handlers.register(
        "read_forecast_variance",
        make_read_forecast_variance_handler(engine),
    )
    handlers.register("read_opportunities", make_read_opportunities_handler(engine))
    handlers.register(
        "read_prior_board_packs",
        make_read_prior_board_packs_handler(engine),
    )
    handlers.register("get_credit_signal", make_get_credit_signal_handler(engine))


def register_compute_handlers(handlers: HandlerRegistry, engine: Engine) -> None:
    """Wire active compute adapters to the shared engine pool."""
    handlers.register("get_kpi", make_get_kpi_handler(engine))
    handlers.register("score_confidence", make_score_confidence_handler(engine))
    handlers.register(
        "extract_contract_terms",
        make_extract_contract_terms_handler(engine),
    )


def register_write_handlers(handlers: HandlerRegistry, engine: Engine) -> None:
    """Wire active write adapters to the shared engine pool."""
    handlers.register("emit_evidence", make_emit_evidence_handler(engine))
    handlers.register("write_opportunity", make_write_opportunity_handler(engine))
    handlers.register(
        "queue_action_for_human",
        make_queue_action_for_human_handler(engine),
    )
    handlers.register(
        "complete_action_for_human",
        make_complete_action_for_human_handler(engine),
    )


def _verify_registration(
    handlers: HandlerRegistry, previously_registered: frozenset[str]
) -> None:
    """Fail fast if the category tuples and the ``.register()`` calls drift apart.

    ``ACTIVE_HANDLER_TOOL_IDS`` is the declared contract; the set actually wired
    by the ``register_*`` routines must match it exactly. Comparing against only
    the newly registered ids keeps this correct even when the registry already
    holds handlers from another caller.
    """
    newly_registered = handlers.registered_tool_ids() - previously_registered
    expected = set(ACTIVE_HANDLER_TOOL_IDS)
    missing = expected - newly_registered
    unexpected = newly_registered - expected
    if missing or unexpected:
        raise AssertionError(
            "Tool handler registration is out of sync with the category tuples: "
            f"missing registration={sorted(missing)}, "
            f"declared without a tuple entry={sorted(unexpected)}"
        )


def register_active_handlers(handlers: HandlerRegistry, engine: Engine) -> None:
    """Register all active (non-stub) tool handlers."""
    previously_registered = handlers.registered_tool_ids()
    register_read_handlers(handlers, engine)
    register_compute_handlers(handlers, engine)
    register_write_handlers(handlers, engine)
    _verify_registration(handlers, previously_registered)
