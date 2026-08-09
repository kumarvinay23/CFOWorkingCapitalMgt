"""Optional, provider-neutral LLM polish with deterministic safety checks."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

_NUMERIC_CLAIM = re.compile(
    r"(?<![A-Za-z0-9])(?:£|GBP\s*)?[+\-−]?\d[\d,]*(?:\.\d+)?"
    r"(?:\s?(?:%|[kmb]|days?|d))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_MAX_POLISHED_CHARS = 20_000


@runtime_checkable
class CfoNarrativePolisher(Protocol):
    """Provider boundary for house-style rewriting of cited deterministic prose."""

    def polish(
        self,
        *,
        draft: str,
        audience: str,
        tone: str,
        citations: list[str],
    ) -> str:
        """Return rewritten prose without introducing factual claims."""
        ...


@dataclass(frozen=True)
class NarrativePolishOutcome:
    text: str
    metadata: dict[str, object]


def _text_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _numeric_claims(value: str) -> set[str]:
    claims: set[str] = set()
    for match in _NUMERIC_CLAIM.finditer(value):
        claim = match.group(0).strip().lower()
        claim = claim.replace("−", "-").replace(",", "")
        claim = re.sub(r"\s+", " ", claim)
        claims.add(claim)
    return claims


def _metadata(
    *,
    enabled: bool,
    attempted: bool,
    applied: bool,
    reason: str,
    source: str,
    output: str,
) -> dict[str, object]:
    return {
        "enabled": enabled,
        "attempted": attempted,
        "applied": applied,
        "fallback_used": not applied,
        "reason": reason,
        "source_sha256": _text_sha256(source),
        "output_sha256": _text_sha256(output),
    }


def polish_narrative(
    *,
    draft: str,
    audience: str,
    tone: str,
    citations: list[str],
    polisher: CfoNarrativePolisher | None,
    enabled: bool,
) -> NarrativePolishOutcome:
    """Best-effort rewrite; any unsafe/malformed response returns ``draft``."""
    if not enabled:
        return NarrativePolishOutcome(
            draft,
            _metadata(
                enabled=False,
                attempted=False,
                applied=False,
                reason="disabled",
                source=draft,
                output=draft,
            ),
        )
    if polisher is None:
        return NarrativePolishOutcome(
            draft,
            _metadata(
                enabled=True,
                attempted=False,
                applied=False,
                reason="provider_unavailable",
                source=draft,
                output=draft,
            ),
        )

    source_claims = _numeric_claims(draft)
    if source_claims and not citations:
        return NarrativePolishOutcome(
            draft,
            _metadata(
                enabled=True,
                attempted=False,
                applied=False,
                reason="source_numeric_claims_uncited",
                source=draft,
                output=draft,
            ),
        )

    try:
        candidate = polisher.polish(
            draft=draft,
            audience=audience,
            tone=tone,
            citations=list(citations),
        )
    except Exception:  # noqa: BLE001 - optional provider must never fail the draft
        logger.warning("CFO narrative polish provider failed", exc_info=True)
        return NarrativePolishOutcome(
            draft,
            _metadata(
                enabled=True,
                attempted=True,
                applied=False,
                reason="provider_error",
                source=draft,
                output=draft,
            ),
        )

    if not isinstance(candidate, str) or not candidate.strip():
        reason = "invalid_response"
    elif len(candidate) > _MAX_POLISHED_CHARS:
        reason = "response_too_long"
    elif _numeric_claims(candidate) - source_claims:
        reason = "new_numeric_claims"
    elif candidate.strip() == draft.strip():
        reason = "unchanged"
    else:
        polished = candidate.strip()
        return NarrativePolishOutcome(
            polished,
            _metadata(
                enabled=True,
                attempted=True,
                applied=True,
                reason="accepted",
                source=draft,
                output=polished,
            ),
        )

    return NarrativePolishOutcome(
        draft,
        _metadata(
            enabled=True,
            attempted=True,
            applied=False,
            reason=reason,
            source=draft,
            output=draft,
        ),
    )
