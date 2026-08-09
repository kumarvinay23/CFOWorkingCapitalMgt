"""Stub specialist agent for roster slots not yet implemented."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Sequence

from cfo_agent.agent.contract import (
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    JsonSchema,
    ManualTrigger,
    ToolBinding,
    Trigger,
)


class StubSpecialistAgent:
    """Returns a skipped run so the orchestrator can complete end-to-end."""

    def __init__(self, agent_id: str, *, version: str = "0.1.0-stub") -> None:
        self._id = agent_id
        self._version = version

    @property
    def id(self) -> str:
        return self._id

    @property
    def version(self) -> str:
        return self._version

    @property
    def inputs(self) -> Sequence[AgentInputSpec]:
        return ()

    @property
    def tools(self) -> Sequence[ToolBinding]:
        return ()

    @property
    def goal_schema(self) -> JsonSchema:
        return {"type": "object"}

    @property
    def output_schema(self) -> JsonSchema:
        return {"type": "object"}

    @property
    def triggers(self) -> Sequence[Trigger]:
        return [ManualTrigger()]

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return ApprovalPolicy()

    def run(self, goal: dict[str, Any], context: AgentContext) -> AgentRun:
        started_at = datetime.now(UTC)
        finished_at = datetime.now(UTC)
        return AgentRun(
            run_id=context.run_id,
            agent_id=self.id,
            agent_version=self.version,
            status=AgentRunStatus.COMPLETED,
            started_at=started_at,
            finished_at=finished_at,
            goal=goal,
            output={
                "skipped": True,
                "reason": f"{self.id} is not yet implemented",
                "opportunities": [],
            },
        )
