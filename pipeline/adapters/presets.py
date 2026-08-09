"""Ready-made field maps for common Aged Debtors exports.

These map a vendor's column names onto our canonical fields. Adding support for
a new ERP/accounting system is just a new entry here -- no pipeline code change.
"""

from __future__ import annotations

# Xero "Aged Receivables Detail" export.
XERO_AGED_DEBTORS: dict[str, str] = {
    "source_customer_id": "Contact ID",
    "customer_name": "Contact",
    "customer_email": "Email",
    "source_invoice_id": "Invoice ID",
    "invoice_number": "Invoice Number",
    "issue_date": "Date",
    "due_date": "Due Date",
    "currency": "Currency",
    "amount_original": "Total",
    "outstanding_original": "Due",
    "status": "Status",
}

# NetSuite "A/R Aging Detail" saved-search export.
NETSUITE_AGED_DEBTORS: dict[str, str] = {
    "source_customer_id": "Customer Internal ID",
    "customer_name": "Customer",
    "customer_email": "Email",
    "source_invoice_id": "Document Number",
    "invoice_number": "Document Number",
    "issue_date": "Date",
    "due_date": "Due Date/Receive By",
    "currency": "Currency",
    "amount_original": "Amount",
    "outstanding_original": "Amount Remaining",
    "status": "Status",
}

PRESETS: dict[str, dict[str, str]] = {
    "xero": XERO_AGED_DEBTORS,
    "netsuite": NETSUITE_AGED_DEBTORS,
}

# Internal customer-master CSV (one row per customer; no invoice data).
CUSTOMER_MASTER_CSV: dict[str, str] = {
    "source_customer_id": "customer_id",
    "name": "name",
    "segment": "segment",
    "country": "country",
    "credit_terms_days": "credit_terms_days",
    "credit_score": "credit_score",
    "parent_source_customer_id": "parent_customer_id",
}

# Customer-master records posted to the JSON API. Same canonical targets as the
# CSV preset, plus the optional contact/currency fields the API accepts.
CUSTOMER_MASTER_API: dict[str, str] = {
    **CUSTOMER_MASTER_CSV,
    "email": "email",
    "default_currency": "default_currency",
}

CUSTOMER_PRESETS: dict[str, dict[str, str]] = {
    "customers": CUSTOMER_MASTER_CSV,
}

# Internal AR invoices CSV that references existing customers by id.
# Values may list several candidate columns to absorb common format variants
# (e.g. invoice_id vs invoice_number, amount vs total_amount).
AR_INVOICES_CSV: dict[str, str | tuple[str, ...]] = {
    "source_invoice_id": ("invoice_id", "invoice_number"),
    "source_customer_id": ("customer_id", "customer"),
    "invoice_number": ("invoice_number", "invoice_id"),
    "issue_date": ("issue_date", "date", "invoice_date"),
    "due_date": ("due_date", "due"),
    "currency": ("currency", "ccy"),
    "total_amount": ("total_amount", "amount", "total"),
    "outstanding_amount": ("outstanding_amount", "outstanding", "amount_outstanding"),
    "status": ("status",),
}

INVOICE_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "ar_invoices": AR_INVOICES_CSV,
}

# Internal AP bills CSV that references existing suppliers by id.
AP_BILLS_CSV: dict[str, str | tuple[str, ...]] = {
    "source_bill_id": ("bill_id", "bill_number"),
    "source_supplier_id": ("supplier_id", "supplier"),
    "bill_number": ("bill_number", "bill_id"),
    "issue_date": ("issue_date", "date", "bill_date"),
    "due_date": ("due_date", "due"),
    "currency": ("currency", "ccy"),
    "total_amount": ("total_amount", "amount", "total"),
    "outstanding_amount": ("outstanding_amount", "outstanding", "amount_outstanding"),
    "status": ("status",),
}

BILL_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "ap_bills": AP_BILLS_CSV,
}

# Supplier-master CSV.
SUPPLIERS_CSV: dict[str, str | tuple[str, ...]] = {
    "source_supplier_id": ("supplier_id", "id"),
    "name": ("supplier_name", "name"),
    "category": ("category",),
    "payment_terms_days": ("payment_terms_days", "payment_terms"),
}

SUPPLIER_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "suppliers": SUPPLIERS_CSV,
}

# AR (customer) payments CSV.
AR_PAYMENTS_CSV: dict[str, str | tuple[str, ...]] = {
    "reference_number": ("payment_id", "reference_number", "payment_ref"),
    "invoice_number": ("invoice_number", "invoice_id", "invoice"),
    "customer_id": ("customer_id", "customer"),
    "payment_date": ("payment_date", "value_date", "date"),
    "amount": ("amount", "value", "total"),
    "currency_code": ("currency", "currency_code", "ccy"),
    "payment_method": ("payment_method", "instrument", "method"),
    "status": ("status",),
}

AR_PAYMENT_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "ar_payments": AR_PAYMENTS_CSV,
}

# AP (supplier) payments CSV — bill_id and supplier_id are FK-checked at ingest.
AP_PAYMENTS_CSV: dict[str, str | tuple[str, ...]] = {
    "bank_reference": ("payment_id", "bank_reference", "payment_ref"),
    "bill_id": ("bill_id", "bill"),
    "supplier_id": ("supplier_id", "supplier"),
    "payment_date": ("payment_date", "value_date", "date"),
    "amount": ("amount", "value", "total"),
    "currency_code": ("currency", "currency_code", "ccy"),
    "payment_method": ("payment_method", "instrument", "method"),
    "status": ("status",),
}

AP_PAYMENT_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "ap_payments": AP_PAYMENTS_CSV,
}

# Bank / cash balance snapshots CSV.
BANK_BALANCES_CSV: dict[str, str | tuple[str, ...]] = {
    "account_number": ("account_id", "account_number", "account"),
    "bank_name": ("bank_name", "bank"),
    "balance_date": ("balance_date", "date", "as_of_date"),
    "available_balance": ("available_balance", "balance", "available"),
    "current_balance": ("current_balance", "balance", "current"),
    "currency_code": ("currency", "currency_code", "ccy"),
}

BANK_BALANCE_PRESETS: dict[str, dict[str, str | tuple[str, ...]]] = {
    "bank_balances": BANK_BALANCES_CSV,
}
