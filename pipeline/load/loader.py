"""PostgreSQL loader with idempotent upserts.

The loader is the only component that talks to the database. It upserts the
customer first (to resolve the foreign key), then upserts the invoice. Both use
``INSERT ... ON CONFLICT DO UPDATE`` on the natural keys so re-running an
ingestion never creates duplicates.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Engine,
    Integer,
    MetaData,
    Numeric,
    Table,
    create_engine,
)
from sqlalchemy.dialects.postgresql import insert

from cfo_agent.pipeline.load.schema import customer_master, invoice_ar, metadata
from cfo_agent.pipeline.transform import cleaning
from cfo_agent.pipeline.transform.normalize import (
    CustomerMasterRecord,
    InvoiceArRecord,
)

_TRUE_TOKENS = {"true", "t", "yes", "y", "1"}
_FALSE_TOKENS = {"false", "f", "no", "n", "0"}


def coerce_value(column, value):
    """Coerce a raw CSV value to the Python type the column expects.

    Used by :class:`GenericTableLoader` so feed tables can be ingested without a
    bespoke pydantic model per table — the reflected column type drives cleaning.
    Raises ``ValueError`` for values that cannot be coerced (reported as a
    row-level validation error by the runner).
    """
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None

    col_type = column.type
    if isinstance(col_type, (Date, DateTime)):
        if isinstance(value, (date, datetime)):
            return value
        return cleaning.clean_date(value)
    if isinstance(col_type, Integer):
        dec = cleaning.clean_decimal(value)
        return int(dec) if dec is not None else None
    if isinstance(col_type, Numeric):
        if isinstance(value, Decimal):
            return value
        return cleaning.clean_decimal(value)
    if isinstance(col_type, Boolean):
        if isinstance(value, bool):
            return value
        token = str(value).strip().lower()
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
        raise ValueError(f"Could not parse boolean: {value!r}")
    # String / Text / everything else: trim to a clean string (or None).
    return cleaning.clean_string(value)


class GenericTableLoader:
    """Schema-driven loader for arbitrary reflected tables.

    Unlike the typed reflective loaders, this binds a remapped row dict directly
    to the table's real columns and coerces each value from the column's SQL
    type. Tables with a server-generated uuid primary key use ``insert_only``;
    tables with a natural or business key upsert on it (``conflict_keys`` lets
    you target a unique constraint other than the primary key).
    """

    def __init__(
        self,
        engine: Engine,
        table_name: str,
        *,
        insert_only: bool = False,
        conflict_keys: tuple[str, ...] | None = None,
    ) -> None:
        self.engine = engine
        self.table = Table(table_name, MetaData(), autoload_with=engine)
        self.insert_only = insert_only
        self.columns = {c.name: c for c in self.table.columns}
        if conflict_keys:
            self.conflict_columns = list(conflict_keys)
        else:
            self.conflict_columns = [c.name for c in self.table.primary_key.columns]
        if not insert_only and not self.conflict_columns:
            raise ValueError(
                f"Table '{self.table.name}' has no key to upsert on."
            )

    @classmethod
    def from_url(
        cls,
        database_url: str,
        *,
        table_name: str,
        insert_only: bool = False,
        conflict_keys: tuple[str, ...] | None = None,
        echo: bool = False,
    ) -> "GenericTableLoader":
        engine = create_engine(database_url, echo=echo, future=True)
        return cls(
            engine,
            table_name,
            insert_only=insert_only,
            conflict_keys=conflict_keys,
        )

    def upsert(self, conn, record: dict) -> None:
        values = {
            name: coerce_value(col, record[name])
            for name, col in self.columns.items()
            if name in record
        }
        if not values:
            return
        if self.insert_only:
            conn.execute(insert(self.table).values(**values))
            return
        update_cols = {
            column: value
            for column, value in values.items()
            if column not in self.conflict_columns
        }
        stmt = insert(self.table).values(**values)
        if update_cols:
            stmt = stmt.on_conflict_do_update(
                index_elements=self.conflict_columns, set_=update_cols
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=self.conflict_columns)
        conn.execute(stmt)

# Canonical customer attribute -> candidate physical column names, in priority
# order. This lets the loader bind to an *existing* customer_master table no
# matter what the deployment named its columns (it even tolerates the "segement"
# typo seen in some schemas).
CUSTOMER_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "source_customer_id": ("customer_id", "source_customer_id"),
    "source_system": ("source_system",),
    "name": ("company_name", "name"),
    "segment": ("segment", "segement"),
    "country": ("country",),
    "credit_terms_days": ("credit_terms_days", "payment_terms_days"),
    "credit_score": ("credit_score",),
    "parent_source_customer_id": ("parent_customer_id", "parent_source_customer_id"),
    "email": ("email",),
    "default_currency": ("default_currency", "currency"),
}

# InvoiceArRow attribute -> candidate physical columns in invoice_ar.
INVOICE_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "source_invoice_id": ("invoice_id", "source_invoice_id"),
    "source_customer_id": ("customer_id", "source_customer_id"),
    "invoice_number": ("invoice_number",),
    "issue_date": ("issue_date",),
    "due_date": ("due_date",),
    "currency": ("currency",),
    "total_amount": ("total_amount", "amount_original"),
    "outstanding_amount": ("outstanding_amount", "outstanding_original"),
    "status": ("status",),
    "source_system": ("source_system",),
}

# BillApRow attribute -> candidate physical columns in bill_ap.
BILL_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "source_bill_id": ("bill_id", "source_bill_id"),
    "source_supplier_id": ("supplier_id", "source_supplier_id"),
    "bill_number": ("bill_number",),
    "issue_date": ("issue_date",),
    "due_date": ("due_date",),
    "currency": ("currency",),
    "total_amount": ("total_amount", "amount"),
    "outstanding_amount": ("outstanding_amount", "outstanding"),
    "status": ("status",),
    "source_system": ("source_system",),
}

# SupplierRow attribute -> candidate physical columns in supplier_master.
SUPPLIER_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "source_supplier_id": ("supplier_id", "source_supplier_id"),
    "source_system": ("source_system",),
    "name": ("supplier_name", "name"),
    "category": ("category",),
    "payment_terms_days": ("payment_terms_days", "payment_terms"),
}

# ArPaymentRow attribute -> candidate physical columns in payment_ar.
AR_PAYMENT_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "invoice_number": ("invoice_number",),
    "customer_id": ("customer_id",),
    "payment_date": ("payment_date",),
    "amount": ("amount",),
    "currency_code": ("currency_code", "currency"),
    "payment_method": ("payment_method",),
    "reference_number": ("reference_number",),
    "status": ("status",),
}

# ApPaymentRow attribute -> candidate physical columns in payment_ap.
AP_PAYMENT_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "bill_id": ("bill_id",),
    "supplier_id": ("supplier_id",),
    "payment_date": ("payment_date",),
    "amount": ("amount",),
    "currency_code": ("currency_code", "currency"),
    "payment_method": ("payment_method",),
    "bank_reference": ("bank_reference",),
    "status": ("status",),
}

# CashBalanceRow attribute -> candidate physical columns in cash_balance.
CASH_BALANCE_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "account_number": ("account_number",),
    "bank_name": ("bank_name",),
    "balance_date": ("balance_date",),
    "available_balance": ("available_balance",),
    "current_balance": ("current_balance",),
    "currency_code": ("currency_code", "currency"),
}


class PostgresLoader:
    """Persists canonical records into ``customer_master`` and ``invoice_ar``."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @classmethod
    def from_url(cls, database_url: str, *, echo: bool = False) -> "PostgresLoader":
        return cls(create_engine(database_url, echo=echo, future=True))

    def create_tables(self) -> None:
        """Create the canonical tables if they do not yet exist."""
        metadata.create_all(self.engine)

    def upsert_customer(self, conn, customer: CustomerMasterRecord) -> int:
        """Upsert a customer and return its surrogate ``id``."""
        values = {
            "source_system": customer.source_system,
            "source_customer_id": customer.source_customer_id,
            "name": customer.name,
            "email": customer.email,
            "default_currency": customer.default_currency,
            "segment": customer.segment,
            "country": customer.country,
            "credit_terms_days": customer.credit_terms_days,
            "credit_score": customer.credit_score,
            "parent_source_customer_id": customer.parent_source_customer_id,
        }
        # On re-ingestion update everything except the natural key columns.
        update_cols = {
            key: value
            for key, value in values.items()
            if key not in ("source_system", "source_customer_id")
        }
        stmt = (
            insert(customer_master)
            .values(**values)
            .on_conflict_do_update(
                constraint="uq_customer_source", set_=update_cols
            )
            .returning(customer_master.c.id)
        )
        customer_id = conn.execute(stmt).scalar_one()
        return int(customer_id)

    def upsert_invoice(
        self, conn, invoice: InvoiceArRecord, customer_id: int
    ) -> int:
        """Upsert an invoice linked to ``customer_id`` and return its ``id``."""
        stmt = (
            insert(invoice_ar)
            .values(
                source_system=invoice.source_system,
                source_invoice_id=invoice.source_invoice_id,
                customer_id=customer_id,
                invoice_number=invoice.invoice_number,
                issue_date=invoice.issue_date,
                due_date=invoice.due_date,
                currency=invoice.currency,
                amount_original=invoice.amount_original,
                outstanding_original=invoice.outstanding_original,
                base_currency=invoice.base_currency,
                amount_base=invoice.amount_base,
                outstanding_base=invoice.outstanding_base,
                fx_rate=invoice.fx_rate,
                status=invoice.status,
            )
            .on_conflict_do_update(
                constraint="uq_invoice_source",
                set_={
                    "customer_id": customer_id,
                    "invoice_number": invoice.invoice_number,
                    "issue_date": invoice.issue_date,
                    "due_date": invoice.due_date,
                    "currency": invoice.currency,
                    "amount_original": invoice.amount_original,
                    "outstanding_original": invoice.outstanding_original,
                    "base_currency": invoice.base_currency,
                    "amount_base": invoice.amount_base,
                    "outstanding_base": invoice.outstanding_base,
                    "fx_rate": invoice.fx_rate,
                    "status": invoice.status,
                },
            )
            .returning(invoice_ar.c.id)
        )
        invoice_id = conn.execute(stmt).scalar_one()
        return int(invoice_id)


class ReflectiveLoader:
    """Upserts records into an *existing* table discovered by reflection.

    Instead of imposing a schema, this loader reflects whatever table is already
    in the database and binds canonical attributes to the columns that actually
    exist (via a candidate map). Subclasses just declare their default table and
    candidate map. This keeps the Load stage as pluggable as the Extract stage
    and works against pre-existing schemas.
    """

    #: Subclasses override these.
    default_table: str = ""
    candidates: dict[str, tuple[str, ...]] = {}
    #: When True, rows are plain-inserted (used for tables whose primary key is a
    #: server-generated uuid not present in the source data, so there is no
    #: natural key to upsert on).
    insert_only: bool = False

    def __init__(self, engine: Engine, table_name: str | None = None) -> None:
        self.engine = engine
        self.table = Table(
            table_name or self.default_table, MetaData(), autoload_with=engine
        )

        existing = set(self.table.c.keys())
        self.column_for: dict[str, str] = {}
        for attr, candidate_columns in self.candidates.items():
            for column in candidate_columns:
                if column in existing:
                    self.column_for[attr] = column
                    break

        self.conflict_columns = [c.name for c in self.table.primary_key.columns]
        if not self.insert_only and not self.conflict_columns:
            raise ValueError(
                f"Table '{self.table.name}' has no primary key to upsert on."
            )

    @classmethod
    def from_url(
        cls, database_url: str, *, table_name: str | None = None, echo: bool = False
    ):
        engine = create_engine(database_url, echo=echo, future=True)
        return cls(engine, table_name=table_name)

    def upsert(self, conn, record) -> None:
        """Insert or upsert a record-like object (dataclass or pydantic model)."""
        values = {
            column: getattr(record, attr)
            for attr, column in self.column_for.items()
        }
        if self.insert_only:
            conn.execute(insert(self.table).values(**values))
            return

        update_cols = {
            column: value
            for column, value in values.items()
            if column not in self.conflict_columns
        }
        stmt = insert(self.table).values(**values)
        if update_cols:
            stmt = stmt.on_conflict_do_update(
                index_elements=self.conflict_columns, set_=update_cols
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=self.conflict_columns)
        conn.execute(stmt)


class ReflectiveCustomerLoader(ReflectiveLoader):
    """Upserts customers into an existing ``customer_master`` table."""

    default_table = "customer_master"
    candidates = CUSTOMER_COLUMN_CANDIDATES

    def upsert_customer(self, conn, customer: CustomerMasterRecord) -> None:
        self.upsert(conn, customer)


class ReflectiveInvoiceLoader(ReflectiveLoader):
    """Upserts AR invoices into an existing ``invoice_ar`` table."""

    default_table = "invoice_ar"
    candidates = INVOICE_COLUMN_CANDIDATES

    def upsert_invoice_row(self, conn, invoice) -> None:
        self.upsert(conn, invoice)


class ReflectiveBillLoader(ReflectiveLoader):
    """Upserts AP bills into an existing ``bill_ap`` table."""

    default_table = "bill_ap"
    candidates = BILL_COLUMN_CANDIDATES

    def upsert_bill_row(self, conn, bill) -> None:
        self.upsert(conn, bill)


class ReflectiveSupplierLoader(ReflectiveLoader):
    """Upserts suppliers into an existing ``supplier_master`` table."""

    default_table = "supplier_master"
    candidates = SUPPLIER_COLUMN_CANDIDATES

    def upsert_supplier(self, conn, supplier) -> None:
        self.upsert(conn, supplier)


class ReflectiveArPaymentLoader(ReflectiveLoader):
    """Inserts AR payments into an existing ``payment_ar`` table.

    Insert-only because the primary key is a server-generated uuid.
    """

    default_table = "payment_ar"
    candidates = AR_PAYMENT_COLUMN_CANDIDATES
    insert_only = True

    def upsert_payment(self, conn, payment) -> None:
        self.upsert(conn, payment)


class ReflectiveApPaymentLoader(ReflectiveLoader):
    """Inserts AP payments into an existing ``payment_ap`` table.

    Insert-only because the primary key is a server-generated uuid.
    """

    default_table = "payment_ap"
    candidates = AP_PAYMENT_COLUMN_CANDIDATES
    insert_only = True

    def upsert_payment(self, conn, payment) -> None:
        self.upsert(conn, payment)


class ReflectiveCashBalanceLoader(ReflectiveLoader):
    """Inserts bank balances into an existing ``cash_balance`` table.

    Insert-only because the primary key is a server-generated uuid.
    """

    default_table = "cash_balance"
    candidates = CASH_BALANCE_COLUMN_CANDIDATES
    insert_only = True

    def upsert_balance(self, conn, balance) -> None:
        self.upsert(conn, balance)
