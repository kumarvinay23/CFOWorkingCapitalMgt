"""Validated, canonical representation of one Aged Debtors / AR row.

This is the pydantic gatekeeper between messy source data and the database. A
row that survives ``CanonicalArRow.model_validate`` is guaranteed to have clean
dates, real ``Decimal`` amounts, and a valid currency code.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cfo_agent.pipeline.transform import cleaning

_SLUG = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.lower()).strip("-")


class CanonicalArRow(BaseModel):
    """One accounts-receivable invoice line in canonical form."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    source_customer_id: str | None = None
    customer_name: str
    customer_email: str | None = None
    customer_currency: str | None = None

    source_invoice_id: str | None = None
    invoice_number: str | None = None
    issue_date: date
    due_date: date | None = None
    currency: str
    amount_original: Decimal
    outstanding_original: Decimal | None = None
    status: str | None = Field(default=None)

    # --- cleaning validators (run on raw input, before type coercion) ---

    @field_validator(
        "customer_name", "customer_email", "status", "invoice_number", mode="before"
    )
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency", "customer_currency", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        return cleaning.clean_currency_code(value)

    @field_validator("issue_date", "due_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("amount_original", "outstanding_original", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)

    # --- cross-field defaults / derivations ---

    @model_validator(mode="after")
    def _derive_defaults(self) -> "CanonicalArRow":
        # Aged Debtors exports often key on name only; derive a stable id.
        if not self.source_customer_id:
            self.source_customer_id = _slug(self.customer_name)
        if not self.source_invoice_id:
            self.source_invoice_id = self.invoice_number or (
                f"{self.source_customer_id}-{self.issue_date.isoformat()}"
            )
        # If only the total is provided, assume nothing has been paid yet.
        if self.outstanding_original is None:
            self.outstanding_original = self.amount_original
        return self


class CustomerRow(BaseModel):
    """One customer-master record in canonical form (no invoice data)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    source_customer_id: str
    name: str
    segment: str | None = None
    country: str | None = None
    credit_terms_days: int | None = None
    credit_score: str | None = None
    parent_source_customer_id: str | None = None
    email: str | None = None
    default_currency: str | None = None

    @field_validator(
        "source_customer_id",
        "name",
        "segment",
        "country",
        "credit_score",
        "parent_source_customer_id",
        "email",
        mode="before",
    )
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("default_currency", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        return cleaning.clean_currency_code(value)

    @field_validator("credit_terms_days", mode="before")
    @classmethod
    def _clean_terms(cls, value: object) -> int | None:
        cleaned = cleaning.clean_decimal(value)
        return int(cleaned) if cleaned is not None else None


class InvoiceArRow(BaseModel):
    """One AR invoice in canonical form, mapped to an existing customer by id.

    Mirrors the real ``invoice_ar`` table: amounts stay in their original
    currency (no FX conversion -- the table has no base-currency column).
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    source_invoice_id: str | None = None
    invoice_number: str
    source_customer_id: str
    issue_date: date
    due_date: date
    currency: str = "GBP"
    total_amount: Decimal
    outstanding_amount: Decimal | None = None
    status: str = "OUTSTANDING"

    @field_validator(
        "invoice_number", "source_customer_id", "status", mode="before"
    )
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        cleaned = cleaning.clean_currency_code(value)
        return cleaned if cleaned is not None else "GBP"

    @field_validator("issue_date", "due_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("total_amount", "outstanding_amount", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)

    @model_validator(mode="after")
    def _derive_defaults(self) -> "InvoiceArRow":
        if not self.source_invoice_id:
            self.source_invoice_id = self.invoice_number
        if self.outstanding_amount is None:
            self.outstanding_amount = self.total_amount
        if not self.status:
            self.status = "OUTSTANDING"
        return self


class BillApRow(BaseModel):
    """One accounts-payable bill, mapped to an existing supplier by id.

    Mirrors the real ``bill_ap`` table (the AP counterpart of ``invoice_ar``).
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    source_bill_id: str | None = None
    bill_number: str
    source_supplier_id: str
    issue_date: date
    due_date: date
    currency: str = "GBP"
    total_amount: Decimal
    outstanding_amount: Decimal | None = None
    status: str = "OPEN"

    @field_validator("bill_number", "source_supplier_id", "status", mode="before")
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        cleaned = cleaning.clean_currency_code(value)
        return cleaned if cleaned is not None else "GBP"

    @field_validator("issue_date", "due_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("total_amount", "outstanding_amount", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)

    @model_validator(mode="after")
    def _derive_defaults(self) -> "BillApRow":
        if not self.source_bill_id:
            self.source_bill_id = self.bill_number
        if self.outstanding_amount is None:
            self.outstanding_amount = self.total_amount
        if not self.status:
            self.status = "OPEN"
        return self


class SupplierRow(BaseModel):
    """One supplier-master record in canonical form."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    source_supplier_id: str
    name: str
    category: str | None = None
    payment_terms_days: int | None = None

    @field_validator("source_supplier_id", "name", "category", mode="before")
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("payment_terms_days", mode="before")
    @classmethod
    def _clean_terms(cls, value: object) -> int | None:
        cleaned = cleaning.clean_decimal(value)
        return int(cleaned) if cleaned is not None else None


class ArPaymentRow(BaseModel):
    """One accounts-receivable (customer) payment in canonical form.

    Maps to ``payment_ar``. The source files carry a payment reference but no
    invoice number, so ``invoice_number`` (NOT NULL in the table) falls back to
    that reference when absent.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    reference_number: str
    invoice_number: str | None = None
    customer_id: str | None = None
    payment_date: date | None = None
    amount: Decimal
    currency_code: str = "GBP"
    payment_method: str | None = None
    status: str | None = None

    @field_validator(
        "reference_number",
        "invoice_number",
        "customer_id",
        "payment_method",
        "status",
        mode="before",
    )
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency_code", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        cleaned = cleaning.clean_currency_code(value)
        return cleaned if cleaned is not None else "GBP"

    @field_validator("payment_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("amount", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)

    @model_validator(mode="after")
    def _derive_defaults(self) -> "ArPaymentRow":
        if not self.invoice_number:
            self.invoice_number = self.reference_number
        return self


class ApPaymentRow(BaseModel):
    """One accounts-payable (supplier) payment in canonical form.

    Maps to ``payment_ap``. ``supplier_id`` and ``bill_id`` are validated
    against ``supplier_master`` and ``bill_ap`` at ingest.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    bank_reference: str
    bill_id: str
    supplier_id: str
    payment_date: date | None = None
    amount: Decimal
    currency_code: str = "GBP"
    payment_method: str | None = None
    status: str | None = None

    @field_validator(
        "bank_reference",
        "bill_id",
        "supplier_id",
        "payment_method",
        "status",
        mode="before",
    )
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency_code", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        cleaned = cleaning.clean_currency_code(value)
        return cleaned if cleaned is not None else "GBP"

    @field_validator("payment_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("amount", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)


class CashBalanceRow(BaseModel):
    """One daily bank/cash balance snapshot in canonical form.

    Maps to ``cash_balance``. The source carries a single ``balance`` figure,
    which populates both available and current balance.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_system: str
    account_number: str | None = None
    bank_name: str | None = None
    balance_date: date
    available_balance: Decimal | None = None
    current_balance: Decimal | None = None
    currency_code: str = "GBP"

    @field_validator("account_number", "bank_name", mode="before")
    @classmethod
    def _clean_text(cls, value: object) -> str | None:
        return cleaning.clean_string(value)

    @field_validator("currency_code", mode="before")
    @classmethod
    def _clean_currency(cls, value: object) -> str | None:
        cleaned = cleaning.clean_currency_code(value)
        return cleaned if cleaned is not None else "GBP"

    @field_validator("balance_date", mode="before")
    @classmethod
    def _clean_date(cls, value: object) -> date | None:
        return cleaning.clean_date(value)

    @field_validator("available_balance", "current_balance", mode="before")
    @classmethod
    def _clean_amount(cls, value: object) -> Decimal | None:
        return cleaning.clean_decimal(value)
