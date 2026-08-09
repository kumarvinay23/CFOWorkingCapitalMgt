"""Default identity directory rows for local development and tests."""

from __future__ import annotations

import json

from sqlalchemy import Engine, text

from cfo_agent.tools.agent_roles import granted_roles_for

_RECEIVABLES_AGENT_ID = "receivables-agent"
_PAYABLES_AGENT_ID = "payables-agent"

_CASH_FORECAST_AGENT_ID = "cash-forecast-agent"
_BILLING_LEAKAGE_AGENT_ID = "billing-leakage-agent"
_CONTRACT_TERMS_AGENT_ID = "contract-terms-agent"
_SCENARIO_SIMULATION_AGENT_ID = "scenario-simulation-agent"

_SEED_ROWS: tuple[dict, ...] = (
    {
        "user_id": "user_treasury_lead_001",
        "display_name": "S. Okonkwo",
        "role": "treasury_lead",
        "segment_scope": "Treasury",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "user_ap_lead_001",
        "display_name": "M. Chen",
        "role": "ap_lead",
        "segment_scope": "Procurement",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-ar-lead-001",
        "display_name": "S. Patel",
        "role": "ar_lead",
        "segment_scope": "Enterprise",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-controller-001",
        "display_name": "J. Morgan",
        "role": "controller",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-commercial-finance-001",
        "display_name": "R. Okafor",
        "role": "commercial_finance",
        "segment_scope": "Commercial",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-cfo-001",
        "display_name": "A. Chen",
        "role": "cfo",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-contract-owner-001",
        "display_name": "L. Nakamura",
        "role": "contract_owner",
        "segment_scope": "Commercial",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-analyst-restricted",
        "display_name": "R. Analyst",
        "role": "analyst",
        "segment_scope": "Enterprise",
        "can_view_sensitive": False,
        "agent_id": None,
        "granted_permissions": ["role:agent.ar.read"],
    },
    {
        "user_id": "usr-billing-manager-001",
        "display_name": "T. Billing",
        "role": "billing_manager",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-procurement-001",
        "display_name": "P. Nguyen",
        "role": "procurement",
        "segment_scope": "Procurement",
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-finance-001",
        "display_name": "F. Adeyemi",
        "role": "finance",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "usr-system-owner-001",
        "display_name": "S. Owner",
        "role": "system_owner",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": None,
        "granted_permissions": ["role:human.action.complete"],
    },
    {
        "user_id": "svc-receivables-agent",
        "display_name": "Receivables Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _RECEIVABLES_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_RECEIVABLES_AGENT_ID)),
    },
    {
        "user_id": "svc-payables-agent",
        "display_name": "Payables Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _PAYABLES_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_PAYABLES_AGENT_ID)),
    },
    {
        "user_id": "svc-cash-forecast-agent",
        "display_name": "Cash Forecast Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _CASH_FORECAST_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_CASH_FORECAST_AGENT_ID)),
    },
    {
        "user_id": "svc-billing-leakage-agent",
        "display_name": "Billing Leakage Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _BILLING_LEAKAGE_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_BILLING_LEAKAGE_AGENT_ID)),
    },
    {
        "user_id": "svc-contract-terms-agent",
        "display_name": "Contract Terms Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _CONTRACT_TERMS_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_CONTRACT_TERMS_AGENT_ID)),
    },
    {
        "user_id": "svc-scenario-simulation-agent",
        "display_name": "Scenario Simulation Agent",
        "role": "service",
        "segment_scope": None,
        "can_view_sensitive": True,
        "agent_id": _SCENARIO_SIMULATION_AGENT_ID,
        "granted_permissions": list(granted_roles_for(_SCENARIO_SIMULATION_AGENT_ID)),
    },
)

_INSERT = text(
    """
    INSERT INTO identity_directory (
        user_id,
        display_name,
        role,
        segment_scope,
        can_view_sensitive,
        active,
        agent_id,
        granted_permissions
    ) VALUES (
        :user_id,
        :display_name,
        :role,
        :segment_scope,
        :can_view_sensitive,
        TRUE,
        :agent_id,
        CAST(:granted_permissions AS JSONB)
    )
    ON CONFLICT (user_id) DO UPDATE SET
        display_name = EXCLUDED.display_name,
        role = EXCLUDED.role,
        segment_scope = EXCLUDED.segment_scope,
        can_view_sensitive = EXCLUDED.can_view_sensitive,
        active = TRUE,
        agent_id = EXCLUDED.agent_id,
        granted_permissions = EXCLUDED.granted_permissions
    """
)


def seed_identity_directory(engine: Engine) -> None:
    """Upsert the default directory principals used in dev and tests."""
    params = [
        {
            **row,
            "granted_permissions": json.dumps(row["granted_permissions"]),
        }
        for row in _SEED_ROWS
    ]
    with engine.begin() as conn:
        conn.execute(_INSERT, params)
