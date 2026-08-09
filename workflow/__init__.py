"""Action Workflow & State Machine — domain model (Phase 39a+).

State machine APIs live in ``cfo_agent.workflow.machine`` (Phase 39b) and are
imported from that submodule to avoid circular imports with governance.
"""

from cfo_agent.workflow.migrate import (
    allocate_display_id,
    apply_opportunity_workflow_schema,
    backfill_missing_display_ids,
)
from cfo_agent.workflow.models import OpportunityWorkflowFields, WorkflowEventRecord
from cfo_agent.workflow.status_map import (
    AWAITING_APPROVAL_STORAGE,
    LEGACY_STATUSES,
    UI_STATUSES,
    default_workflow_stage,
    format_display_id,
    is_awaiting_approval,
    is_kanban_visible,
    to_legacy_status,
    to_storage_status,
    to_ui_status,
)

__all__ = [
    "AWAITING_APPROVAL_STORAGE",
    "LEGACY_STATUSES",
    "UI_STATUSES",
    "OpportunityWorkflowFields",
    "WorkflowEventRecord",
    "allocate_display_id",
    "apply_opportunity_workflow_schema",
    "backfill_missing_display_ids",
    "default_workflow_stage",
    "format_display_id",
    "is_awaiting_approval",
    "is_kanban_visible",
    "to_legacy_status",
    "to_storage_status",
    "to_ui_status",
]
