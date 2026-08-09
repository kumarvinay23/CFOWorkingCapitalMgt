"""Factory helpers for the agent runtime layer."""

from __future__ import annotations

from sqlalchemy import Engine

from cfo_agent.agent.hydrator import SnapshotHydrator
from cfo_agent.agent.runtime import AgentRuntime
from cfo_agent.board_pack.polish import CfoNarrativePolisher
from cfo_agent.data_quality.sql_facts import SqlDataQualityFactsProvider
from cfo_agent.tools.factory import build_tool_executor, create_db_engine


def build_agent_runtime(
    engine: Engine,
    *,
    cache_ttl_seconds: float = 60.0,
    coarse_limit: int = 100,
    cfo_narrative_polisher: CfoNarrativePolisher | None = None,
    cfo_narrative_llm_enabled: bool | None = None,
) -> AgentRuntime:
    """Create runtime sharing one engine pool with registry, handlers, and hydrator."""
    executor = build_tool_executor(engine, cache_ttl_seconds=cache_ttl_seconds)
    facts_provider = SqlDataQualityFactsProvider(engine)
    hydrator = SnapshotHydrator(
        engine,
        coarse_limit=coarse_limit,
        data_quality_facts_provider=facts_provider,
    )
    return AgentRuntime(
        engine=engine,
        executor=executor,
        hydrator=hydrator,
        cfo_narrative_polisher=cfo_narrative_polisher,
        cfo_narrative_llm_enabled=cfo_narrative_llm_enabled,
    )


def build_agent_runtime_from_url(
    database_url: str,
    *,
    cache_ttl_seconds: float = 60.0,
    coarse_limit: int = 100,
    cfo_narrative_polisher: CfoNarrativePolisher | None = None,
    cfo_narrative_llm_enabled: bool | None = None,
) -> AgentRuntime:
    engine = create_db_engine(database_url)
    return build_agent_runtime(
        engine,
        cache_ttl_seconds=cache_ttl_seconds,
        coarse_limit=coarse_limit,
        cfo_narrative_polisher=cfo_narrative_polisher,
        cfo_narrative_llm_enabled=cfo_narrative_llm_enabled,
    )
