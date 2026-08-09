"""Split a validated row into the entities our canonical tables expect.

One AR row carries both customer and invoice facts. ``normalize`` separates
them and applies currency conversion so the Load stage only deals with
database-shaped records.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from cfo_agent.pipeline.transform.currency import FxConverter
from cfo_agent.pipeline.transform.models import CanonicalArRow, CustomerRow


@dataclass(frozen=True)
class CustomerMasterRecord:
    """A row destined for ``customer_master``."""

    source_system: str
    source_customer_id: str
    name: str
    email: str | None = None
    default_currency: str | None = None
    segment: str | None = None
    country: str | None = None
    credit_terms_days: int | None = None
    credit_score: str | None = None
    parent_source_customer_id: str | None = None


def customer_to_record(row: CustomerRow) -> CustomerMasterRecord:
    """Map a validated customer-master row to a load-ready record."""
    return CustomerMasterRecord(
        source_system=row.source_system,
        source_customer_id=row.source_customer_id,
        name=row.name,
        email=row.email,
        default_currency=row.default_currency,
        segment=row.segment,
        country=row.country,
        credit_terms_days=row.credit_terms_days,
        credit_score=row.credit_score,
        parent_source_customer_id=row.parent_source_customer_id,
    )


@dataclass(frozen=True)
class InvoiceArRecord:
    """A row destined for ``invoice_ar`` (FK to the customer resolved at load)."""

    source_system: str
    source_invoice_id: str
    source_customer_id: str
    invoice_number: str | None
    issue_date: date
    due_date: date | None
    currency: str
    amount_original: Decimal
    outstanding_original: Decimal
    amount_base: Decimal
    outstanding_base: Decimal
    fx_rate: Decimal
    base_currency: str
    status: str | None


def normalize(
    row: CanonicalArRow, fx: FxConverter
) -> tuple[CustomerMasterRecord, InvoiceArRecord]:
    """Convert a validated row into ``(customer, invoice)`` records."""
    amount_base, rate = fx.to_base(row.amount_original, row.currency, row.issue_date)
    outstanding_base, _ = fx.to_base(
        row.outstanding_original, row.currency, row.issue_date
    )

    customer = CustomerMasterRecord(
        source_system=row.source_system,
        source_customer_id=row.source_customer_id,  # set by model validator
        name=row.customer_name,
        email=row.customer_email,
        default_currency=row.customer_currency or row.currency,
    )

    invoice = InvoiceArRecord(
        source_system=row.source_system,
        source_invoice_id=row.source_invoice_id,  # set by model validator
        source_customer_id=row.source_customer_id,
        invoice_number=row.invoice_number,
        issue_date=row.issue_date,
        due_date=row.due_date,
        currency=row.currency,
        amount_original=row.amount_original,
        outstanding_original=row.outstanding_original,
        amount_base=amount_base,
        outstanding_base=outstanding_base,
        fx_rate=rate,
        base_currency=fx.base_currency,
        status=row.status,
    )
    return customer, invoice
