"""Synchronous tool executor — validate, authorize, dispatch, audit."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Sequence
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from sqlalchemy import Engine, text

from cfo_agent.agent.contract import ToolBinding
from cfo_agent.tools.contract import (
    ExecutionContext,
    ToolAllowListDeniedError,
    ToolExecutionError,
    ToolInput,
    ToolInputValidationError,
    ToolInvocation,
    ToolNotImplementedError,
    ToolOutput,
    ToolOutputValidationError,
    ToolPermissionDeniedError,
    ToolRegistryError,
    ToolResult,
    ToolSpec,
    ToolStatus,
)
from cfo_agent.tools.handlers import HandlerRegistry, register_active_handlers
from cfo_agent.tools.registry import ToolRegistry
from cfo_agent.tools.retry import invoke_with_retry

logger = logging.getLogger(__name__)

_INVOCATION_INSERT = text(
    """
    INSERT INTO tool_invocation_log (
        run_id, agent_id, tool_id, tool_version, input_hash,
        status, duration_ms, output_record_count, error_message
    ) VALUES (
        :run_id, :agent_id, :tool_id, :tool_version, :input_hash,
        :status, :duration_ms, :output_record_count, :error_message
    )
    """
)


def _input_hash(payload: ToolInput) -> str:
    normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _validate_schema(
    schema: dict[str, Any],
    instance: dict[str, Any],
    *,
    label: str,
) -> None:
    try:
        Draft202012Validator(schema).validate(instance)
    except JsonSchemaValidationError as exc:
        if label == "input":
            raise ToolInputValidationError(str(exc)) from exc
        raise ToolOutputValidationError(str(exc)) from exc


def _output_record_count(output: ToolOutput) -> int | None:
    metadata = output.get("metadata")
    if isinstance(metadata, dict) and "record_count" in metadata:
        value = metadata["record_count"]
        return int(value) if value is not None else None
    records = output.get("records")
    if isinstance(records, list):
        return len(records)
    return None


def _format_exception(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class ToolExecutor:
    """Eight-step invoke pipeline: resolve, allow-list, permission, validate,
    dispatch, validate output, audit, return."""

    def __init__(
        self,
        registry: ToolRegistry,
        handlers: HandlerRegistry,
        engine: Engine,
        *,
        max_retries: int = 3,
        retry_base_delay_seconds: float = 0.05,
    ) -> None:
        self._registry = registry
        self._handlers = handlers
        self._engine = engine
        self._max_retries = max_retries
        self._retry_base_delay_seconds = retry_base_delay_seconds

    def invoke(
        self,
        invocation: ToolInvocation,
        ctx: ExecutionContext,
        allowed_tools: Sequence[ToolBinding],
    ) -> ToolResult:
        started = time.monotonic()
        spec: ToolSpec | None = None
        audit_status = "error"
        error_message: str | None = None
        output_record_count: int | None = None
        tool_version = invocation.version or "unknown"

        try:
            binding = self._find_binding(invocation.tool_id, allowed_tools)
            if binding is None:
                raise ToolAllowListDeniedError(
                    f"Tool {invocation.tool_id} is not in the agent allow-list"
                )

            tool_version = self._resolve_version(invocation, binding) or "unknown"
            spec = self._registry.get(invocation.tool_id, tool_version if tool_version != "unknown" else None)
            self._check_binding_version(binding, spec)
            self._check_permission(spec, ctx)
            _validate_schema(spec.input_schema, invocation.input, label="input")

            if spec.status == ToolStatus.STUB:
                raise ToolNotImplementedError(
                    f"Tool {spec.tool_id}@{spec.version} is not implemented"
                )

            handler = self._handlers.require(spec.tool_id)

            def _dispatch() -> ToolOutput:
                output = handler(invocation.input, ctx)
                _validate_schema(spec.output_schema, output, label="output")
                return output

            output = invoke_with_retry(
                _dispatch,
                max_attempts=self._max_retries,
                base_delay_seconds=self._retry_base_delay_seconds,
            )

            output_record_count = _output_record_count(output)
            audit_status = "success"
            return ToolResult(
                tool_id=spec.tool_id,
                version=spec.version,
                output=output,
            )
        except (ToolAllowListDeniedError, ToolPermissionDeniedError) as exc:
            audit_status = "denied"
            error_message = str(exc)
            raise
        except ToolRegistryError as exc:
            error_message = str(exc)
            raise
        except ToolExecutionError as exc:
            error_message = str(exc)
            raise
        except Exception as exc:
            error_message = _format_exception(exc)
            raise ToolExecutionError(error_message) from exc
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            self._write_audit(
                ctx=ctx,
                tool_id=invocation.tool_id,
                tool_version=spec.version if spec is not None else tool_version,
                input_hash=_input_hash(invocation.input),
                status=audit_status,
                duration_ms=duration_ms,
                output_record_count=output_record_count,
                error_message=error_message,
            )

    @staticmethod
    def _find_binding(
        tool_id: str,
        allowed_tools: Sequence[ToolBinding],
    ) -> ToolBinding | None:
        for binding in allowed_tools:
            if binding.tool_id == tool_id:
                return binding
        return None

    @staticmethod
    def _resolve_version(
        invocation: ToolInvocation,
        binding: ToolBinding,
    ) -> str | None:
        if invocation.version and binding.version:
            if invocation.version != binding.version:
                raise ToolAllowListDeniedError(
                    f"Invocation version {invocation.version} does not match "
                    f"binding version {binding.version} for {invocation.tool_id}"
                )
        return invocation.version or binding.version

    @staticmethod
    def _check_binding_version(binding: ToolBinding, spec: ToolSpec) -> None:
        if binding.version and binding.version != spec.version:
            raise ToolAllowListDeniedError(
                f"Resolved version {spec.version} does not match binding "
                f"version {binding.version} for {spec.tool_id}"
            )

    @staticmethod
    def _check_permission(spec: ToolSpec, ctx: ExecutionContext) -> None:
        if spec.permission not in ctx.granted_roles:
            raise ToolPermissionDeniedError(
                f"Role {spec.permission} required for {spec.tool_id}"
            )

    def _write_audit(
        self,
        *,
        ctx: ExecutionContext,
        tool_id: str,
        tool_version: str,
        input_hash: str,
        status: str,
        duration_ms: int,
        output_record_count: int | None,
        error_message: str | None,
    ) -> None:
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    _INVOCATION_INSERT,
                    {
                        "run_id": ctx.run_id,
                        "agent_id": ctx.agent_id,
                        "tool_id": tool_id,
                        "tool_version": tool_version,
                        "input_hash": input_hash,
                        "status": status,
                        "duration_ms": duration_ms,
                        "output_record_count": output_record_count,
                        "error_message": error_message,
                    },
                )
        except Exception as audit_exc:
            logger.error(
                "Failed to write tool audit log for run %s tool %s: %s",
                ctx.run_id,
                tool_id,
                audit_exc,
                exc_info=audit_exc,
            )
