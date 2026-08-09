"""Human-readable formatting for row-level ingestion errors.

Turns raw pydantic/SQLAlchemy exceptions into messages an operator can act on,
e.g. ``"country: String should have at most 8 characters (received: 'UNITED')"``
instead of ``"1 validation error for CustomerRow"``.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

# Map internal canonical field names to the column names a user actually sees in
# their CSV / JSON payload, so error messages point at something recognisable.
FIELD_LABELS: dict[str, str] = {
    "source_customer_id": "customer_id",
    "source_invoice_id": "invoice_number",
    "source_bill_id": "bill_id",
    "source_supplier_id": "supplier_id",
    "customer_name": "name",
    "parent_source_customer_id": "parent_customer_id",
    "amount_original": "total_amount",
    "outstanding_original": "outstanding_amount",
}

# Foreign-key column -> (parent table) for friendlier integrity errors.
FK_PARENTS: dict[str, str] = {
    "source_customer_id": "customer_master",
    "customer_id": "customer_master",
    "source_supplier_id": "supplier_master",
    "supplier_id": "supplier_master",
    "invoice_id": "invoice_ar",
    "bill_id": "bill_ap",
    "contract_id": "contract",
    "party_id": "customer_master or supplier_master",
}


def field_label(name: str) -> str:
    return FIELD_LABELS.get(name, name)


def row_label(raw: dict[str, Any]) -> str | None:
    """A short, friendly reference for the offending record."""
    bill = raw.get("source_bill_id") or raw.get("bill_number")
    if bill:
        return f"bill {bill}"
    invoice = raw.get("source_invoice_id") or raw.get("invoice_number")
    if invoice:
        return f"invoice {invoice}"
    if raw.get("source_supplier_id") and not raw.get("source_customer_id"):
        return f"supplier {raw['source_supplier_id']}"
    customer = (
        raw.get("source_customer_id")
        or raw.get("customer_name")
        or raw.get("name")
    )
    if customer:
        return f"customer {customer}"
    # Generic fallback for schema-driven feeds: first populated *_id column.
    for key, value in raw.items():
        if key != "source_system" and key.endswith("_id") and value:
            return f"{key.replace('_', ' ')} {value}"
    return None


def describe_validation_error(exc: ValidationError) -> str:
    """Flatten a pydantic ValidationError into one readable line."""
    parts: list[str] = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        field = ".".join(field_label(str(p)) for p in loc) if loc else "(record)"
        msg = err.get("msg", "invalid value")
        # pydantic prefixes errors raised from our custom validators.
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]

        etype = err.get("type")
        received = err.get("input")

        if etype == "missing":
            parts.append(f"{field}: required value is missing")
        elif isinstance(received, (str, int, float)) and str(received) != "":
            parts.append(f"{field}: {msg} (received: {received!r})")
        else:
            parts.append(f"{field}: {msg}")
    return "; ".join(parts) if parts else str(exc)


def describe_db_error(exc: Exception, raw: dict[str, Any]) -> str:
    """Translate common database integrity errors into plain language."""
    orig = getattr(exc, "orig", exc)
    text = str(orig).strip()
    low = text.lower()

    if "foreign key" in low:
        for key, parent in FK_PARENTS.items():
            ident = raw.get(key)
            if ident:
                return (
                    f"{field_label(key)} {ident!r} does not exist in {parent} "
                    f"— load it into {parent} first"
                )
        return "referenced parent record does not exist (foreign key violation)"
    if "null value" in low or "not-null" in low:
        return f"a required column was empty ({text.splitlines()[0]})"
    if "duplicate key" in low or "unique constraint" in low:
        return f"duplicate key ({text.splitlines()[0]})"
    if "invalid input syntax" in low or "value too long" in low:
        return text.splitlines()[0]
    return text.splitlines()[0] if text else exc.__class__.__name__


def describe(exc: Exception, raw: dict[str, Any]) -> str:
    """Describe any row-level exception (validation or value error)."""
    if isinstance(exc, ValidationError):
        return describe_validation_error(exc)
    return str(exc)
