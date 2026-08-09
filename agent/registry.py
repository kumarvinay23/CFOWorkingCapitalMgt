"""Agent registry — maps spec roster names to runnable agent factories."""

from __future__ import annotations

from typing import Callable

from cfo_agent.agent.contract import Agent

WORKING_CAPITAL_ORCHESTRATOR_ID = "working-capital-orchestrator"
DATA_QUALITY_AGENT_ID = "data-quality-agent"
GOVERNANCE_AUDIT_AGENT_ID = "governance-audit-agent"
CFO_NARRATIVE_AGENT_ID = "cfo-narrative-agent"
RECEIVABLES_AGENT_ID = "receivables-agent"
PAYABLES_AGENT_ID = "payables-agent"
BILLING_LEAKAGE_AGENT_ID = "billing-leakage-agent"
CASH_FORECAST_AGENT_ID = "cash-forecast-agent"
CONTRACT_TERMS_AGENT_ID = "contract-terms-agent"
SCENARIO_SIMULATION_AGENT_ID = "scenario-simulation-agent"

# Spec §11.1 roster aliases → canonical agent ids.
SPEC_AGENT_ALIASES: dict[str, str] = {
    "working_capital_orchestrator": WORKING_CAPITAL_ORCHESTRATOR_ID,
    "data_quality_agent": DATA_QUALITY_AGENT_ID,
    "receivables_agent": RECEIVABLES_AGENT_ID,
    "payables_agent": PAYABLES_AGENT_ID,
    "billing_leakage_agent": BILLING_LEAKAGE_AGENT_ID,
    "cash_forecast_agent": CASH_FORECAST_AGENT_ID,
    "contract_terms_agent": CONTRACT_TERMS_AGENT_ID,
    "scenario_simulation_agent": SCENARIO_SIMULATION_AGENT_ID,
    "cfo_narrative_agent": CFO_NARRATIVE_AGENT_ID,
    "governance_audit_agent": GOVERNANCE_AUDIT_AGENT_ID,
}

ORCHESTRATOR_MANAGED_AGENTS: frozenset[str] = frozenset(
    {
        DATA_QUALITY_AGENT_ID,
        GOVERNANCE_AUDIT_AGENT_ID,
        CFO_NARRATIVE_AGENT_ID,
        WORKING_CAPITAL_ORCHESTRATOR_ID,
    }
)

IMPLEMENTED_SPECIALIST_IDS: frozenset[str] = frozenset(
    {
        RECEIVABLES_AGENT_ID,
        PAYABLES_AGENT_ID,
        BILLING_LEAKAGE_AGENT_ID,
        CONTRACT_TERMS_AGENT_ID,
        CASH_FORECAST_AGENT_ID,
    }
)

AgentFactory = Callable[[], Agent]

_REGISTRY: dict[str, AgentFactory] = {}


def register_agent(agent_id: str, factory: AgentFactory) -> None:
    _REGISTRY[agent_id] = factory


def resolve_spec_agent_id(spec_name: str) -> str:
    """Normalize a spec roster name or canonical id."""
    normalized = spec_name.strip()
    if normalized in _REGISTRY:
        return normalized
    return SPEC_AGENT_ALIASES.get(normalized, normalized)


def build_agent(agent_id: str) -> Agent:
    """Instantiate an agent by canonical id."""
    canonical = resolve_spec_agent_id(agent_id)
    factory = _REGISTRY.get(canonical)
    if factory is None:
        raise KeyError(f"Unknown or unregistered agent id {agent_id!r}")
    return factory()


def is_agent_implemented(agent_id: str) -> bool:
    _bootstrap_registry()
    return resolve_spec_agent_id(agent_id) in _REGISTRY


def list_registered_agent_ids() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def _make_stub_factory(stub_id: str) -> AgentFactory:
    from cfo_agent.agent.agents.stub_specialist import StubSpecialistAgent

    def factory() -> Agent:
        return StubSpecialistAgent(stub_id)

    return factory


def _bootstrap_registry() -> None:
    if _REGISTRY:
        return
    from cfo_agent.agent.agents.cfo_narrative import CfoNarrativeAgent
    from cfo_agent.agent.agents.data_quality import DataQualityAgent
    from cfo_agent.agent.agents.governance import GovernanceAuditAgent
    from cfo_agent.agent.agents.orchestrator import WorkingCapitalOrchestratorAgent
    from cfo_agent.agent.agents.billing_leakage import BillingLeakageAgent
    from cfo_agent.agent.agents.cash_forecast import CashForecastAgent
    from cfo_agent.agent.agents.contract_terms import ContractTermsAgent
    from cfo_agent.agent.agents.payables import PayablesAgent
    from cfo_agent.agent.agents.receivables import ReceivablesAgent
    from cfo_agent.agent.agents.scenario_simulation import ScenarioSimulationAgent

    register_agent(WORKING_CAPITAL_ORCHESTRATOR_ID, WorkingCapitalOrchestratorAgent)
    register_agent(DATA_QUALITY_AGENT_ID, DataQualityAgent)
    register_agent(GOVERNANCE_AUDIT_AGENT_ID, GovernanceAuditAgent)
    register_agent(CFO_NARRATIVE_AGENT_ID, CfoNarrativeAgent)
    register_agent(RECEIVABLES_AGENT_ID, ReceivablesAgent)
    register_agent(PAYABLES_AGENT_ID, PayablesAgent)
    register_agent(CASH_FORECAST_AGENT_ID, CashForecastAgent)
    register_agent(BILLING_LEAKAGE_AGENT_ID, BillingLeakageAgent)
    register_agent(CONTRACT_TERMS_AGENT_ID, ContractTermsAgent)
    # User-driven what-if calculator: registered + resolvable, but intentionally
    # NOT in IMPLEMENTED_SPECIALIST_IDS (emits no pool opportunities; see design §16).
    register_agent(SCENARIO_SIMULATION_AGENT_ID, ScenarioSimulationAgent)


def get_agent(agent_id: str) -> Agent:
    _bootstrap_registry()
    return build_agent(agent_id)
