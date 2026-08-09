"""Canonical audit hashing and HMAC signing for persisted agent runs."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from cfo_agent.agent.contract import AgentContext, AgentRun

_DEFAULT_DEV_SIGNING_KEY = "dev-insecure-agent-run-signing-key"


def signing_key_from_env(raw: str | None = None, *, allow_dev_fallback: bool = False) -> str:
    """Return the configured signing key, preventing unsafe fallback in production."""
    if raw:
        return raw
    if not allow_dev_fallback:
        raise ValueError("Production signing key missing. Fallback key disallowed.")
    return _DEFAULT_DEV_SIGNING_KEY


def _iso_utc(value: datetime) -> str:
    """Normalize datetime into an identical string representation without drift."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _normalize_status(status: Any) -> str:
    return status.value if hasattr(status, "value") else str(status)


def _canonical_payload(data: Any) -> Any:
    """Coerce complex payloads or JSON inputs into uniform primitive structures."""
    if data is None:
        return None
    if isinstance(data, (str, int, float, bool)):
        return data
    if isinstance(data, (dict, list)):
        return json.loads(json.dumps(data, default=str))
    return str(data)


def build_audit_document(
    run: AgentRun,
    *,
    snapshot_id: str,
    as_of: datetime,
) -> dict[str, Any]:
    """Build the canonical JSON document hashed and signed for audit."""
    return {
        "run_id": run.run_id,
        "agent_id": run.agent_id,
        "agent_version": run.agent_version,
        "snapshot_id": snapshot_id,
        "as_of": _iso_utc(as_of),
        "status": _normalize_status(run.status),
        "goal": _canonical_payload(run.goal),
        "output": _canonical_payload(run.output),
        "error": _canonical_payload(run.error),
        "started_at": _iso_utc(run.started_at),
        "finished_at": _iso_utc(run.finished_at) if run.finished_at else None,
    }


def build_audit_document_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the canonical audit document from a persisted row."""
    as_of = row["as_of"]
    started_at = row["started_at"]
    finished_at = row["finished_at"]
    return {
        "run_id": row["run_id"],
        "agent_id": row["agent_id"],
        "agent_version": row["agent_version"],
        "snapshot_id": row["snapshot_id"],
        "as_of": _iso_utc(as_of) if isinstance(as_of, datetime) else as_of,
        "status": _normalize_status(row["status"]),
        "goal": _canonical_payload(row["goal"]),
        "output": _canonical_payload(row["output"]),
        "error": _canonical_payload(row["error"]),
        "started_at": _iso_utc(started_at) if isinstance(started_at, datetime) else started_at,
        "finished_at": (
            _iso_utc(finished_at)
            if isinstance(finished_at, datetime)
            else finished_at
        ),
    }


def canonical_json(document: dict[str, Any]) -> str:
    """Serialize an audit document to a stable JSON representation."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def compute_audit_hash(document: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of the canonical audit document."""
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def sign_audit_hash(audit_hash: str, signing_key: str) -> str:
    """Return an HMAC-SHA256 hex signature over the audit hash."""
    return hmac.new(
        signing_key.encode("utf-8"),
        audit_hash.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def seal_agent_run(
    run: AgentRun,
    *,
    context: AgentContext,
    signing_key: str,
) -> tuple[str, str]:
    """Compute ``(audit_hash, signature)`` for an in-memory agent run."""
    document = build_audit_document(
        run,
        snapshot_id=context.snapshot_id,
        as_of=context.as_of,
    )
    audit_hash = compute_audit_hash(document)
    signature = sign_audit_hash(audit_hash, signing_key)
    return audit_hash, signature


def verify_persisted_run(row: dict[str, Any], *, signing_key: str) -> bool:
    """Return True when the row's hash and signature match the stored payload."""
    document = build_audit_document_from_row(row)
    expected_hash = compute_audit_hash(document)
    if expected_hash != row["audit_hash"]:
        return False
    expected_signature = sign_audit_hash(expected_hash, signing_key)
    return hmac.compare_digest(expected_signature, row["signature"])
