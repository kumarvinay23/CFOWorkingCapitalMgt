"""Governance redaction and sensitive-access logging (Phase 38e)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from sqlalchemy import Engine

from cfo_agent.governance.models import ActionRequest, PolicyDecision
from cfo_agent.governance.policy import allocate_audit_event_id

__all__ = [
    "ACTION_ACCESS_SENSITIVE_DATA",
    "POLICY_SENSITIVE_ACCESS",
    "RedactionResult",
    "find_sensitive_paths",
    "load_audit_event_for_viewer",
    "log_sensitive_data_access",
    "mask_email",
    "mask_phone",
    "redact_for_audit",
    "redact_for_viewer",
]

ACTION_ACCESS_SENSITIVE_DATA = "access_sensitive_data"
POLICY_SENSITIVE_ACCESS = "POL-SENS-001"

# Always nulled before audit / queue persistence.
_SENSITIVE_NULL_KEYS = frozenset(
    {
        "iban",
        "account_number",
        "account_no",
        "sort_code",
        "routing_number",
        "pan",
        "card_number",
        "cvv",
        "cvc",
        "password",
        "secret",
        "token",
        "ssn",
        "national_insurance",
        "api_key",
        "client_secret",
        "erp_password",
        "connection_string",
        "private_key",
    }
)

# Partially masked in audit snapshots; further stripped for non-sensitive viewers.
_PII_PARTIAL_KEYS = frozenset(
    {
        "email",
        "email_address",
        "customer_email",
        "contact_email",
        "phone",
        "phone_number",
        "mobile",
        "contact_phone",
    }
)

# Large text blobs replaced with a reference stub.
_BLOB_KEYS = frozenset(
    {
        "contract_text",
        "document_text",
        "document_body",
        "raw_document",
        "clause_text",
        "source_document",
    }
)

# Additional fields stripped for viewers without can_view_sensitive.
_VIEWER_EXTRA_KEYS = frozenset(
    {
        "customer_name",
        "supplier_name",
        "score",
        "score_band",
        "trend",
        "signal_source",
        "bank_name",
    }
)

_EMAIL_RE = re.compile(r"^([^@\s]+)@([^@\s]+)$")


@dataclass(frozen=True, slots=True)
class RedactionResult:
    """Redacted payload plus the field paths that were changed."""

    payload: Any
    paths: tuple[str, ...]


def mask_email(value: Any) -> str | None:
    """Keep domain; mask local-part beyond the first character.

    Non-email / non-standard text is replaced with a uniform ``***`` stub so
    compliance scrubbing does not leak raw values through partial matches.
    """
    if value is None:
        return None
    text = str(value).strip()
    match = _EMAIL_RE.match(text)
    if not match:
        return "***"
    local, domain = match.group(1), match.group(2)
    if not local or local == "***":
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


def mask_phone(value: Any) -> str | None:
    """Keep last four digits only."""
    if value is None:
        return None
    digits = re.sub(r"\D+", "", str(value))
    if not digits:
        return "***"
    return f"***{digits[-4:]}"


def find_sensitive_paths(payload: Any, *, prefix: str = "") -> list[str]:
    """Return dotted paths of sensitive keys present with non-empty values."""
    found: list[str] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            key_l = str(key).lower()
            if key_l in _SENSITIVE_NULL_KEYS | _PII_PARTIAL_KEYS | _BLOB_KEYS:
                if value not in (None, "", [], {}, ()):
                    found.append(path)
            found.extend(find_sensitive_paths(value, prefix=path))
    elif isinstance(payload, (list, tuple)):
        for index, item in enumerate(payload):
            path = f"{prefix}[{index}]" if prefix else f"[{index}]"
            found.extend(find_sensitive_paths(item, prefix=path))
    return found


def redact_for_audit(payload: Any, *, prefix: str = "") -> RedactionResult:
    """Deep-copy payload for immutable audit / queue storage.

    - Bank/card/secret keys → ``None``
    - Email/phone → masked
    - Document blobs → ``"[redacted:ref]"``
    Sequence container types (list vs tuple) are preserved.
    """
    paths: list[str] = []

    def _walk(node: Any, path: str) -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for key, value in node.items():
                key_s = str(key)
                child = f"{path}.{key_s}" if path else key_s
                key_l = key_s.lower()
                if key_l in _SENSITIVE_NULL_KEYS:
                    out[key_s] = None
                    if value not in (None, "", [], {}, ()):
                        paths.append(child)
                elif key_l in _PII_PARTIAL_KEYS:
                    if "email" in key_l:
                        out[key_s] = mask_email(value)
                    else:
                        out[key_s] = mask_phone(value)
                    if value not in (None, "", [], {}, ()):
                        paths.append(child)
                elif key_l in _BLOB_KEYS:
                    out[key_s] = "[redacted:ref]" if value not in (None, "") else value
                    if value not in (None, "", [], {}, ()):
                        paths.append(child)
                else:
                    out[key_s] = _walk(value, child)
            return out
        if isinstance(node, list):
            return [_walk(item, f"{path}[{idx}]") for idx, item in enumerate(node)]
        if isinstance(node, tuple):
            return tuple(
                _walk(item, f"{path}[{idx}]") for idx, item in enumerate(node)
            )
        return node

    return RedactionResult(payload=_walk(payload, prefix), paths=tuple(paths))


def redact_for_viewer(
    payload: Any,
    *,
    can_view_sensitive: bool,
    prefix: str = "",
) -> RedactionResult:
    """Apply viewer-aware redaction on top of already-persisted snapshots."""
    if can_view_sensitive:
        return RedactionResult(payload=payload, paths=())

    # Re-run audit redaction, then strip extra viewer fields.
    base = redact_for_audit(payload, prefix=prefix)
    paths = list(base.paths)

    def _walk(node: Any, path: str) -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for key, value in node.items():
                key_s = str(key)
                child = f"{path}.{key_s}" if path else key_s
                if key_s.lower() in _VIEWER_EXTRA_KEYS:
                    out[key_s] = None
                    if value not in (None, "", [], {}, ()):
                        paths.append(child)
                else:
                    out[key_s] = _walk(value, child)
            return out
        if isinstance(node, list):
            return [_walk(item, f"{path}[{idx}]") for idx, item in enumerate(node)]
        if isinstance(node, tuple):
            return tuple(
                _walk(item, f"{path}[{idx}]") for idx, item in enumerate(node)
            )
        return node

    return RedactionResult(payload=_walk(base.payload, prefix), paths=tuple(dict.fromkeys(paths)))


def log_sensitive_data_access(
    engine: Engine,
    *,
    actor: str,
    sensitive_paths: list[str] | tuple[str, ...],
    run_id: str | None = None,
    snapshot_id: str | None = None,
    source_action: str | None = None,
    hash_chain: bool = True,
) -> str | None:
    """Persist an ``access_sensitive_data`` audit event; return its id."""
    if not sensitive_paths:
        return None

    # Local import avoids cycle with audit_store → redaction.
    from cfo_agent.governance.audit_store import (
        AuditPersistContext,
        persist_policy_decision,
    )

    paths = list(dict.fromkeys(str(p) for p in sensitive_paths if p))
    decision = PolicyDecision(
        policy_check_id=POLICY_SENSITIVE_ACCESS,
        action_requested=ACTION_ACCESS_SENSITIVE_DATA,
        status="allowed",
        reason=(
            "Sensitive financial data access recorded for audit: "
            + ", ".join(paths[:20])
            + ("…" if len(paths) > 20 else "")
        ),
        audit_event_id=allocate_audit_event_id(),
        actor=actor,
        redactions_applied=paths,
    )
    request = ActionRequest(
        action_requested=ACTION_ACCESS_SENSITIVE_DATA,
        actor=actor,
    )
    # skip_sensitive_access_log=True is required: this call is already the
    # sensitive-access audit row. Without it, persist_policy_decision would
    # re-enter log_sensitive_data_access when request fields look sensitive.
    stored = persist_policy_decision(
        engine,
        decision=decision,
        request=request,
        persist_context=AuditPersistContext(
            run_id=run_id,
            snapshot_id=snapshot_id,
        ),
        hash_chain=hash_chain,
        extra_request_fields={
            "sensitive_paths": paths,
            "source_action": source_action,
        },
        skip_sensitive_access_log=True,
    )
    return stored.audit_event_id


def load_audit_event_for_viewer(
    engine: Engine,
    audit_event_id: str,
    *,
    can_view_sensitive: bool,
) -> dict[str, Any] | None:
    """Load an audit event and apply viewer-aware redaction to snapshots."""
    from cfo_agent.governance.audit_store import load_audit_event

    row = load_audit_event(engine, audit_event_id)
    if row is None:
        return None
    req = redact_for_viewer(
        row.get("request_snapshot") or {},
        can_view_sensitive=can_view_sensitive,
    )
    resp = redact_for_viewer(
        row.get("response_snapshot") or {},
        can_view_sensitive=can_view_sensitive,
    )
    row = dict(row)
    row["request_snapshot"] = req.payload
    row["response_snapshot"] = resp.payload
    row["viewer_redactions"] = list(
        dict.fromkeys([*req.paths, *resp.paths])
    )
    row["can_view_sensitive"] = bool(can_view_sensitive)
    return row
