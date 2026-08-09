"""Tool registry contracts — typed specs, invocation context, and results."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: JSON Schema document (draft 2020-12 or compatible subset).
JsonSchema = dict[str, Any]

#: Tool argument payload validated against ``ToolSpec.input_schema``.
ToolInput = dict[str, Any]

#: Tool result payload validated against ``ToolSpec.output_schema``.
ToolOutput = dict[str, Any]


class ToolKind(StrEnum):
    READ = "read"
    COMPUTE = "compute"
    WRITE = "write"


class ToolStatus(StrEnum):
    ACTIVE = "active"
    STUB = "stub"
    DEPRECATED = "deprecated"


class ToolSpec(BaseModel):
    """A capability loaded from the ``tool_registry`` catalogue."""

    model_config = ConfigDict(frozen=True)

    tool_id: str
    version: str
    name: str
    description: str
    kind: ToolKind
    input_schema: JsonSchema
    output_schema: JsonSchema
    permission: str
    status: ToolStatus
    rate_limit: dict[str, Any] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ToolInvocation(BaseModel):
    """A single tool call request."""

    model_config = ConfigDict(frozen=True)

    tool_id: str
    input: ToolInput = Field(default_factory=dict)
    version: str | None = None


class ExecutionContext(BaseModel):
    """Runtime context passed to tool handlers and the executor."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    agent_id: str
    granted_roles: tuple[str, ...] = ()
    principal_id: str | None = None
    segment_scope: tuple[str, ...] = ()
    can_view_sensitive: bool = True
    as_of: datetime
    snapshot_id: str

    @field_validator("as_of")
    @classmethod
    def ensure_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError(
                "ExecutionContext.as_of must be timezone-aware (e.g., UTC)."
            )
        return value


class ToolResult(BaseModel):
    """Outcome of a successful tool invocation (executor produces these)."""

    model_config = ConfigDict(frozen=True)

    tool_id: str
    version: str
    output: ToolOutput
    provenance: str = ""

    @model_validator(mode="after")
    def set_default_provenance(self) -> ToolResult:
        if not self.provenance:
            object.__setattr__(self, "provenance", f"tool:{self.tool_id}")
        return self


class ToolRegistryError(Exception):
    """Base error for registry lookups."""


class ToolNotFoundError(ToolRegistryError):
    """Raised when a tool id or version cannot be resolved."""


class ToolDeprecatedError(ToolRegistryError):
    """Raised when the resolved tool version is deprecated."""


class ToolExecutionError(Exception):
    """Base error for execution-phase failures."""


class ToolPermissionDeniedError(ToolExecutionError):
    """Raised when the runtime context lacks the required roles."""


class ToolAllowListDeniedError(ToolExecutionError):
    """Raised when the tool is not declared on the agent's ``ToolBinding`` list."""


class ToolInputValidationError(ToolExecutionError):
    """Raised when invocation input fails JSON Schema validation."""


class ToolOutputValidationError(ToolExecutionError):
    """Raised when handler output fails JSON Schema validation."""


class ToolNotImplementedError(ToolExecutionError):
    """Raised when an agent attempts to invoke a ``stub`` tool."""


class ToolTransientError(ToolExecutionError):
    """Raised when a tool failure is retryable (connection blips, timeouts)."""
