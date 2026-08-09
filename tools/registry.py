"""DB-backed tool registry with version resolution and in-memory cache.

Concurrency notes
-----------------
* Catalogue reads are synchronous SQLAlchemy — suitable for the Phase 3
  in-process executor. If the orchestrator moves to ``asyncio``, introduce
  an async counterpart (``create_async_engine`` / ``await refresh()``) rather
  than calling this registry from async handlers directly.
* Pass a shared :class:`sqlalchemy.Engine` via :meth:`from_engine` so the
  orchestrator and registry share one connection pool.
* Cache refresh is guarded by a lock to prevent thundering-herd DB queries
  when the TTL expires under concurrent agent load.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, create_engine, text

from cfo_agent.tools.contract import (
    ToolDeprecatedError,
    ToolKind,
    ToolNotFoundError,
    ToolSpec,
    ToolStatus,
)


def _parse_semver(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in version.split("."):
        digits = "".join(char for char in piece if char.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _row_to_spec(row: dict[str, Any]) -> ToolSpec:
    return ToolSpec(
        tool_id=row["tool_id"],
        version=row["version"],
        name=row["name"],
        description=row["description"],
        kind=ToolKind(row["kind"]),
        input_schema=row["input_schema"],
        output_schema=row["output_schema"],
        permission=row["permission"],
        status=ToolStatus(row["status"]),
        rate_limit=row.get("rate_limit"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


@dataclass
class _RegistryCache:
    specs: tuple[ToolSpec, ...]
    loaded_at: float


class ToolRegistry:
    """Load and resolve tool definitions from PostgreSQL.

    Version resolution rules:

    * ``version=None`` — latest non-deprecated version (``active`` or ``stub``).
    * ``version`` pinned — exact match; raises if missing or ``deprecated``.
    """

    _SELECT_SQL = text(
        """
        SELECT tool_id, version, name, description, kind,
               input_schema, output_schema, permission, status,
               rate_limit, created_at, updated_at
        FROM tool_registry
        ORDER BY tool_id, version
        """
    )

    def __init__(self, engine: Engine, *, cache_ttl_seconds: float = 60.0) -> None:
        self._engine = engine
        self._cache_ttl_seconds = cache_ttl_seconds
        self._cache: _RegistryCache | None = None
        self._refresh_lock = threading.Lock()

    @classmethod
    def from_engine(
        cls,
        engine: Engine,
        *,
        cache_ttl_seconds: float = 60.0,
    ) -> ToolRegistry:
        """Construct a registry that shares an existing SQLAlchemy engine/pool."""
        return cls(engine, cache_ttl_seconds=cache_ttl_seconds)

    @classmethod
    def from_url(
        cls,
        database_url: str,
        *,
        cache_ttl_seconds: float = 60.0,
    ) -> ToolRegistry:
        """Construct a registry with its own engine (convenient for CLI/tests)."""
        return cls(
            create_engine(database_url, future=True),
            cache_ttl_seconds=cache_ttl_seconds,
        )

    def refresh(self) -> None:
        """Reload the full catalogue from the database."""
        with self._refresh_lock:
            self._load_cache()

    def invalidate(self) -> None:
        """Drop the in-memory cache so the next access reloads."""
        self._cache = None

    def list_tools(
        self,
        *,
        kind: ToolKind | None = None,
        status: ToolStatus | None = None,
    ) -> list[ToolSpec]:
        """Return catalogue entries, optionally filtered."""
        specs = self._ensure_loaded()
        result = list(specs)
        if kind is not None:
            result = [spec for spec in result if spec.kind == kind]
        if status is not None:
            result = [spec for spec in result if spec.status == status]
        return result

    def get(self, tool_id: str, version: str | None = None) -> ToolSpec:
        """Resolve a tool spec by id and optional version pin."""
        specs = self._ensure_loaded()
        versions = [spec for spec in specs if spec.tool_id == tool_id]
        if not versions:
            raise ToolNotFoundError(f"Unknown tool: {tool_id}")

        if version is not None:
            for spec in versions:
                if spec.version == version:
                    if spec.status == ToolStatus.DEPRECATED:
                        raise ToolDeprecatedError(
                            f"Tool {tool_id}@{version} is deprecated"
                        )
                    return spec
            raise ToolNotFoundError(f"Unknown tool version: {tool_id}@{version}")

        eligible = [
            spec for spec in versions if spec.status != ToolStatus.DEPRECATED
        ]
        if not eligible:
            raise ToolDeprecatedError(f"Tool {tool_id} has no active versions")

        return max(eligible, key=lambda spec: _parse_semver(spec.version))

    def resolve(self, tool_id: str, version: str | None = None) -> ToolSpec:
        """Alias for :meth:`get` — matches agent ``ToolBinding`` semantics."""
        return self.get(tool_id, version)

    def _ensure_loaded(self) -> tuple[ToolSpec, ...]:
        if self._cache is not None and not self._is_stale():
            return self._cache.specs

        with self._refresh_lock:
            if self._cache is None or self._is_stale():
                self._load_cache()

        assert self._cache is not None
        return self._cache.specs

    def _load_cache(self) -> None:
        specs = self._fetch_specs()
        self._cache = _RegistryCache(specs=specs, loaded_at=time.monotonic())

    def _fetch_specs(self) -> tuple[ToolSpec, ...]:
        with self._engine.connect() as conn:
            rows = conn.execute(self._SELECT_SQL).mappings()
            return tuple(_row_to_spec(dict(row)) for row in rows)

    def _is_stale(self) -> bool:
        if self._cache is None:
            return True
        if self._cache_ttl_seconds == 0:
            return True
        if self._cache_ttl_seconds < 0:
            return False
        age = time.monotonic() - self._cache.loaded_at
        return age >= self._cache_ttl_seconds
