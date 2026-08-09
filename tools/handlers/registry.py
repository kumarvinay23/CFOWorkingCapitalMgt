"""In-process handler registry for tool execution."""

from __future__ import annotations

from collections.abc import Callable

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput

ToolHandler = Callable[[ToolInput, ExecutionContext], ToolOutput]


class HandlerRegistry:
    """Maps ``tool_id`` to callable handlers (code-defined)."""

    def __init__(self) -> None:
        self._handlers: dict[str, ToolHandler] = {}

    def register(self, tool_id: str, handler: ToolHandler) -> None:
        if tool_id in self._handlers:
            raise ValueError(f"Handler already registered for {tool_id}")
        self._handlers[tool_id] = handler

    def get(self, tool_id: str) -> ToolHandler | None:
        return self._handlers.get(tool_id)

    def require(self, tool_id: str) -> ToolHandler:
        handler = self.get(tool_id)
        if handler is None:
            raise KeyError(f"No handler registered for {tool_id}")
        return handler

    def registered_tool_ids(self) -> frozenset[str]:
        return frozenset(self._handlers)
