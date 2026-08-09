"""Agent execution layer — runtime boundary for all agents."""

from cfo_agent.agent.contract import (
    Agent,
    AgentContext,
    AgentInputSpec,
    AgentRun,
    AgentRunStatus,
    ApprovalPolicy,
    CronTrigger,
    EventTrigger,
    GoalPayload,
    JsonSchema,
    ManualTrigger,
    ToolBinding,
    Trigger,
)
from cfo_agent.agent.agents.receivables import ReceivablesAgent
from cfo_agent.agent.factory import build_agent_runtime, build_agent_runtime_from_url
from cfo_agent.agent.hydrator import SnapshotHydrator
from cfo_agent.agent.runtime import (
    AgentRuntime,
    HybridRunResult,
    build_execution_context,
    execution_context_from_agent,
    prepare_tool_input,
)

__all__ = [
    "Agent",
    "AgentContext",
    "AgentInputSpec",
    "AgentRun",
    "AgentRunStatus",
    "AgentRuntime",
    "ApprovalPolicy",
    "CronTrigger",
    "EventTrigger",
    "GoalPayload",
    "HybridRunResult",
    "JsonSchema",
    "ManualTrigger",
    "ReceivablesAgent",
    "SnapshotHydrator",
    "ToolBinding",
    "Trigger",
    "build_agent_runtime",
    "build_agent_runtime_from_url",
    "build_execution_context",
    "execution_context_from_agent",
    "prepare_tool_input",
]
