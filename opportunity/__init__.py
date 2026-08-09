"""Opportunity store — persisted recommendations linked to evidence."""

from cfo_agent.opportunity.migrate import (
    apply_opportunity_store_schema,
    load_opportunity_rows,
)

__all__ = ["apply_opportunity_store_schema", "load_opportunity_rows"]
