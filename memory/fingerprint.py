"""Canonical goal fingerprints for episodic memory keys."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def _normalize_segment(segment: str | None) -> str:
    return segment or ""


def build_goal_fingerprint(goal: dict[str, Any]) -> str:
    """Return a stable SHA-256 hex digest for a typed goal payload."""
    raw_min = goal.get("min_outstanding_gbp", 10_000)
    raw_bucket = goal.get("ageing_bucket")
    canonical = {
        "segment": goal.get("segment"),
        "ageing_bucket": raw_bucket if raw_bucket is not None else "90+",
        "min_outstanding_gbp": float(raw_min) if raw_min is not None else 10_000.0,
        "status": goal.get("status"),
    }
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def memory_segment_key(segment: str | None) -> str:
    """Normalize segment for storage and lookup (NULL -> empty string)."""
    return _normalize_segment(segment)
