"""Shared services for agent tool execution."""

from cfo_agent.tools.agent_roles import AGENT_ROLE_MAP, granted_roles_for
from cfo_agent.tools.contract import (
    ExecutionContext,
    JsonSchema,
    ToolAllowListDeniedError,
    ToolDeprecatedError,
    ToolExecutionError,
    ToolInput,
    ToolInputValidationError,
    ToolInvocation,
    ToolKind,
    ToolNotFoundError,
    ToolNotImplementedError,
    ToolOutput,
    ToolOutputValidationError,
    ToolPermissionDeniedError,
    ToolRegistryError,
    ToolResult,
    ToolSpec,
    ToolStatus,
)
from cfo_agent.tools.executor import ToolExecutor
from cfo_agent.tools.factory import build_tool_executor, build_tool_executor_from_url
from cfo_agent.tools.handlers import (
    HandlerRegistry,
    ToolHandler,
    register_active_handlers,
    register_read_handlers,
    register_write_handlers,
)
from cfo_agent.tools.registry import ToolRegistry

__all__ = [
    "AGENT_ROLE_MAP",
    "ExecutionContext",
    "HandlerRegistry",
    "JsonSchema",
    "ToolAllowListDeniedError",
    "ToolDeprecatedError",
    "ToolExecutionError",
    "ToolExecutor",
    "ToolHandler",
    "ToolInput",
    "ToolInputValidationError",
    "ToolInvocation",
    "ToolKind",
    "ToolNotFoundError",
    "ToolNotImplementedError",
    "ToolOutput",
    "ToolOutputValidationError",
    "ToolPermissionDeniedError",
    "ToolRegistry",
    "ToolRegistryError",
    "ToolResult",
    "ToolSpec",
    "ToolStatus",
    "build_tool_executor",
    "build_tool_executor_from_url",
    "granted_roles_for",
    "register_active_handlers",
    "register_read_handlers",
    "register_write_handlers",
]
