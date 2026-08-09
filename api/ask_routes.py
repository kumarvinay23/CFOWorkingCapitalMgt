"""Ask the Agent HTTP API — conversational RAG surface."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from cfo_agent.api.workflow_routes import get_db_engine
from cfo_agent.conversational.ask import SEED_PROMPTS, ask_question
from cfo_agent.conversational.audit import apply_ask_transcript_schema

router = APIRouter(tags=["ask"])
logger = logging.getLogger(__name__)

EngineDep = Annotated[Engine, Depends(get_db_engine)]


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)
    actor_id: str = Field(default="cfo_demo", max_length=128)
    tenant_id: str = Field(default="tenant_001", max_length=64)


class AskResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    answer: str
    citations: list[str]
    confidence: float
    intent: str | None = None
    ask_id: str | None = None
    refused_write: bool = False
    queue_id: str | None = None


@router.post("/api/ask", response_model=AskResponse, status_code=status.HTTP_200_OK)
def post_ask(payload: AskRequest, engine: EngineDep) -> AskResponse:
    """Natural-language Q&A grounded in evidence, KPIs, and opportunities."""
    try:
        apply_ask_transcript_schema(engine)
        result = ask_question(
            engine,
            question=payload.question,
            actor_id=payload.actor_id,
            tenant_id=payload.tenant_id,
        )
    except SQLAlchemyError as exc:
        logger.exception("Ask the Agent failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ask service unavailable",
        ) from exc
    return AskResponse.model_validate(result)


@router.get("/api/ask/seeds")
def ask_seeds() -> dict:
    """Suggested seed prompts for the Agent Analysis chat surface."""
    return {"seeds": list(SEED_PROMPTS)}
