"""Detect physical column layouts for handler SQL generation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from sqlalchemy import Engine, inspect

__all__ = [
    "ApLedgerLayout",
    "ArLedgerLayout",
    "resolve_ap_ledger_layout",
    "resolve_ar_ledger_layout",
]


@dataclass(frozen=True)
class ArLedgerLayout:
    invoice_pk: str
    customer_fk: str
    customer_pk: str
    customer_name: str
    outstanding: str
    join_template: str

    def format_join(
        self, *, customer_alias: str = "c", invoice_alias: str = "i"
    ) -> str:
        return self.join_template.format(
            customer_alias=customer_alias,
            invoice_alias=invoice_alias,
        )


@dataclass(frozen=True)
class ApLedgerLayout:
    bill_pk: str
    supplier_fk: str
    supplier_pk: str
    supplier_name: str
    category_column: str | None
    segment_column: str | None
    payment_terms_column: str | None
    outstanding: str
    has_created_at: bool
    join_template: str

    def format_join(
        self, *, bill_alias: str = "b", supplier_alias: str = "s"
    ) -> str:
        return self.join_template.format(
            bill_alias=bill_alias,
            supplier_alias=supplier_alias,
        )


def resolve_ap_ledger_layout(engine: Engine) -> ApLedgerLayout:
    """Return Accounts Payable join layout matching the physical schema state."""
    inspector = inspect(engine)
    bill_cols = {column["name"] for column in inspector.get_columns("bill_ap")}
    supplier_cols = {
        column["name"] for column in inspector.get_columns("supplier_master")
    }

    outstanding = _find_first_match(
        bill_cols,
        ["outstanding_amount", "outstanding_base", "outstanding"],
        "bill_ap table has no recognized outstanding column layout",
    )

    bill_pk = "bill_id" if "bill_id" in bill_cols else "source_bill_id"
    supplier_fk = "supplier_id" if "supplier_id" in bill_cols else "source_supplier_id"

    if "supplier_name" in supplier_cols and "supplier_id" in supplier_cols:
        supplier_pk = "supplier_id"
        supplier_name = "supplier_name"
    elif "source_supplier_id" in supplier_cols:
        supplier_pk = "source_supplier_id"
        supplier_name = "name" if "name" in supplier_cols else "supplier_name"
    else:
        supplier_pk = "supplier_id"
        supplier_name = "supplier_name"

    join_template = (
        "JOIN supplier_master {supplier_alias} "
        f"ON {{supplier_alias}}.{supplier_pk} = {{bill_alias}}.{supplier_fk}"
    )

    category_column = "category" if "category" in supplier_cols else None
    segment_column = "segment" if "segment" in supplier_cols else None
    payment_terms_column = _find_first_match(
        supplier_cols, ["payment_terms_days", "payment_terms"]
    )

    return ApLedgerLayout(
        bill_pk=bill_pk,
        supplier_fk=supplier_fk,
        supplier_pk=supplier_pk,
        supplier_name=supplier_name,
        category_column=category_column,
        segment_column=segment_column,
        payment_terms_column=payment_terms_column,
        outstanding=outstanding,
        has_created_at="created_at" in bill_cols,
        join_template=join_template,
    )


def resolve_ar_ledger_layout(engine: Engine) -> ArLedgerLayout:
    """Return Accounts Receivable join layout with validation and fail-closed checks."""
    inspector = inspect(engine)
    invoice_cols = {column["name"] for column in inspector.get_columns("invoice_ar")}
    customer_cols = {
        column["name"] for column in inspector.get_columns("customer_master")
    }

    outstanding = _find_first_match(
        invoice_cols,
        ["outstanding_base", "outstanding_amount", "outstanding"],
        "invoice_ar table has no recognized outstanding column layout",
    )

    invoice_pk = _find_first_match(
        invoice_cols,
        ["source_invoice_id", "invoice_id"],
        "invoice_ar table has no recognized invoice primary key column",
    )

    customer_fk = _find_first_match(
        invoice_cols,
        ["customer_id", "source_customer_id"],
        "invoice_ar table has no recognized customer foreign key column",
    )

    customer_name = _find_first_match(
        customer_cols,
        ["name", "company_name", "customer_name"],
        "customer_master table has no recognized customer name column",
    )

    customer_pk, customer_join_pk = _resolve_ar_customer_keys(
        customer_cols, invoice_cols
    )

    join_template = (
        "JOIN customer_master {customer_alias} "
        f"ON {{customer_alias}}.{customer_join_pk} = {{invoice_alias}}.{customer_fk}"
    )

    return ArLedgerLayout(
        invoice_pk=invoice_pk,
        customer_fk=customer_fk,
        customer_pk=customer_pk,
        customer_name=customer_name,
        outstanding=outstanding,
        join_template=join_template,
    )


def _resolve_ar_customer_keys(
    customer_cols: set[str], invoice_cols: set[str]
) -> tuple[str, str]:
    """Return ``(display_pk, join_pk)`` for ``customer_master``."""
    # Pipeline schema: invoice.customer_id (BIGINT FK) -> customer_master.id
    if (
        "source_customer_id" in customer_cols
        and "id" in customer_cols
        and "customer_id" in invoice_cols
        and "customer_id" not in customer_cols
    ):
        return "source_customer_id", "id"

    if "customer_id" in customer_cols and "customer_id" in invoice_cols:
        return "customer_id", "customer_id"

    if "source_customer_id" in customer_cols and "source_customer_id" in invoice_cols:
        return "source_customer_id", "source_customer_id"

    display_pk = _find_first_match(
        customer_cols, ["source_customer_id", "customer_id", "id"]
    )
    join_pk = _find_first_match(customer_cols, ["id", "customer_id", "source_customer_id"])
    if not display_pk or not join_pk:
        raise ValueError(
            "Could not resolve coherent schema mappings for AR ledger layout integration."
        )
    return display_pk, join_pk


def _find_first_match(
    col_set: set[str],
    candidates: Sequence[str],
    error_msg: str | None = None,
) -> str | None:
    """Return the first candidate column present in ``col_set``."""
    for item in candidates:
        if item in col_set:
            return item
    if error_msg:
        raise ValueError(error_msg)
    return None
