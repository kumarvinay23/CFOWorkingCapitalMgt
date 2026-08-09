"""Multi-agent orchestration — parent/child runs and consolidation (spec §11.1)."""

from cfo_agent.orchestration.consolidate import (
    consolidate_opportunities,
    dedupe_key,
    cash_impact_gbp,
    is_actionable_opportunity,
    latest_child_run_per_agent,
    priority_score,
)
from cfo_agent.orchestration.migrate import apply_orchestration_schema, load_child_agent_runs
from cfo_agent.orchestration.status import (
    format_orchestrator_timeline,
    load_orchestrator_timeline,
    timeline_to_dict,
)

__all__ = [
    "apply_orchestration_schema",
    "consolidate_opportunities",
    "dedupe_key",
    "cash_impact_gbp",
    "is_actionable_opportunity",
    "latest_child_run_per_agent",
    "load_child_agent_runs",
    "load_orchestrator_timeline",
    "format_orchestrator_timeline",
    "timeline_to_dict",
    "priority_score",
]
