"""Factory helpers for wiring registry, handlers, and executor."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine

from cfo_agent.tools.executor import ToolExecutor
from cfo_agent.tools.handlers import HandlerRegistry, register_active_handlers
from cfo_agent.tools.migrate import apply_active_tool_status
from cfo_agent.tools.registry import ToolRegistry

_PSYCOPG_HELP = (
    "PostgreSQL driver 'psycopg' is not installed in this Python environment. "
    "Activate the project virtualenv first:\n"
    "  source .venv/bin/activate\n"
    "Then install dependencies if needed:\n"
    "  pip install -r requirements.txt"
)


def create_db_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine, with a clear message if psycopg is missing."""
    try:
        return create_engine(database_url, future=True)
    except ModuleNotFoundError as exc:
        if exc.name in {"psycopg", "psycopg2"}:
            raise RuntimeError(_PSYCOPG_HELP) from exc
        raise


def build_tool_executor(
    engine: Engine,
    *,
    cache_ttl_seconds: float = 60.0,
) -> ToolExecutor:
    """Create an executor with registry + Phase 4 read handlers on one engine."""
    apply_active_tool_status(engine)
    registry = ToolRegistry.from_engine(engine, cache_ttl_seconds=cache_ttl_seconds)
    handlers = HandlerRegistry()
    register_active_handlers(handlers, engine)
    return ToolExecutor(registry, handlers, engine)


def build_tool_executor_from_url(
    database_url: str,
    *,
    cache_ttl_seconds: float = 60.0,
) -> ToolExecutor:
    engine = create_db_engine(database_url)
    return build_tool_executor(engine, cache_ttl_seconds=cache_ttl_seconds)
