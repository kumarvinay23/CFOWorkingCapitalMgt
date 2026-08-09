"""Intent classification and write-action refusal detection for Ask the Agent."""

from __future__ import annotations

import re
from enum import Enum


class AskIntent(str, Enum):
    TOP_CASH_ACTIONS = "top_cash_actions"
    DSO_DRIVERS = "dso_drivers"
    EARLY_SUPPLIER_PAYMENT = "early_supplier_payment"
    BOARD_BRIEFING = "board_briefing"
    CASH_RELEASE_30D = "cash_release_30d"
    WRITE_ACTION = "write_action"
    GENERAL = "general"


_WRITE_PATTERNS = (
    re.compile(
        r"\b(post|push|write|sync|execute|send|update|create|commit)\b.{0,40}"
        r"\b(erp|sap|oracle|netsuite|source system|ledger|bank)\b",
        re.I,
    ),
    re.compile(
        r"\b(pay|settle|remit|transfer)\b.{0,30}\b(now|immediately|automatically|today)\b",
        re.I,
    ),
    re.compile(
        r"\bexecute\b.{0,20}\b(payment|write.?back|wire|transfer)\b",
        re.I,
    ),
    re.compile(
        r"\b(write back|write-back|auto.?pay|auto.?collect)\b",
        re.I,
    ),
)


def is_write_request(question: str) -> bool:
    """True when the question asks the agent to mutate a source system."""
    text = (question or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _WRITE_PATTERNS)


def classify_intent(question: str) -> AskIntent:
    """Map a natural-language question to a retrieval/reasoner intent."""
    if is_write_request(question):
        return AskIntent.WRITE_ACTION

    q = (question or "").strip().lower()
    if not q:
        return AskIntent.GENERAL

    if any(
        p in q
        for p in (
            "top three actions",
            "top 3 actions",
            "improve cash this month",
            "actions to improve cash",
        )
    ):
        return AskIntent.TOP_CASH_ACTIONS

    if any(
        p in q
        for p in (
            "dso",
            "days sales outstanding",
            "driving the dso",
            "customers are driving",
        )
    ):
        return AskIntent.DSO_DRIVERS

    if any(
        p in q
        for p in (
            "paying suppliers too early",
            "early supplier",
            "early payment",
            "paid earlier than",
            "dpo",
        )
    ):
        return AskIntent.EARLY_SUPPLIER_PAYMENT

    if any(
        p in q
        for p in (
            "tell the board",
            "board this month",
            "board pack",
            "board briefing",
            "cfo narrative",
        )
    ):
        return AskIntent.BOARD_BRIEFING

    if any(
        p in q
        for p in (
            "next 30 days",
            "30 days",
            "release cash",
            "cash in the next",
        )
    ):
        return AskIntent.CASH_RELEASE_30D

    if "cash" in q and ("action" in q or "opportunit" in q):
        return AskIntent.TOP_CASH_ACTIONS

    return AskIntent.GENERAL


SEED_PROMPTS: tuple[str, ...] = (
    "What are the top three actions to improve cash this month?",
    "Which customers are driving the DSO increase?",
    "Where are we paying suppliers too early?",
    "What should I tell the board this month?",
    "Which actions can release cash in the next 30 days?",
)
