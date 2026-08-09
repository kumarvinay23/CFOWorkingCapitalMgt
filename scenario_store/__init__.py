"""Scenario simulation store — persisted what-if snapshots (Phase 35h)."""

from __future__ import annotations

from cfo_agent.scenario_store.migrate import (
    apply_scenario_store_schema,
    load_scenario_row,
    load_scenario_rows,
)
from cfo_agent.scenario_store.record import (
    compare_scenarios,
    persist_scenario_snapshot,
)

__all__ = [
    "apply_scenario_store_schema",
    "compare_scenarios",
    "load_scenario_row",
    "load_scenario_rows",
    "persist_scenario_snapshot",
]
