"""Pipeline orchestrator: Extract -> Transform -> Load.

This is the "hot path". It is deliberately source-agnostic: hand it *any*
``SourceAdapter`` and it runs the same Extract -> validate -> normalise -> Load
flow. Per-row validation failures are collected and reported rather than
aborting the whole batch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import InvalidOperation
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from cfo_agent.pipeline.adapters.base import SourceAdapter
from cfo_agent.pipeline.errors import describe, describe_db_error, row_label
from cfo_agent.pipeline.integrity import check_row
from cfo_agent.pipeline.load.loader import PostgresLoader
from cfo_agent.pipeline.transform.currency import FxConverter
from cfo_agent.pipeline.transform.models import (
    ApPaymentRow,
    ArPaymentRow,
    BillApRow,
    CanonicalArRow,
    CashBalanceRow,
    CustomerRow,
    InvoiceArRow,
    SupplierRow,
)
from cfo_agent.pipeline.transform.normalize import (
    CustomerMasterRecord,
    customer_to_record,
    normalize,
)


class CustomerLoader(Protocol):
    """Minimal interface a customer loader must provide."""

    engine: object

    def upsert_customer(self, conn, customer: CustomerMasterRecord) -> object: ...


class InvoiceLoader(Protocol):
    """Minimal interface an invoice loader must provide."""

    engine: object

    def upsert_invoice_row(self, conn, invoice: InvoiceArRow) -> object: ...


class BillLoader(Protocol):
    """Minimal interface an AP bill loader must provide."""

    engine: object

    def upsert_bill_row(self, conn, bill: BillApRow) -> object: ...


class SupplierLoader(Protocol):
    """Minimal interface a supplier loader must provide."""

    engine: object

    def upsert_supplier(self, conn, supplier: SupplierRow) -> object: ...


class PaymentLoader(Protocol):
    """Minimal interface a payment loader must provide."""

    engine: object

    def upsert_payment(self, conn, payment) -> object: ...


class BalanceLoader(Protocol):
    """Minimal interface a cash-balance loader must provide."""

    engine: object

    def upsert_balance(self, conn, balance: CashBalanceRow) -> object: ...


@dataclass
class RowError:
    index: int
    message: str
    raw: dict
    row_ref: str | None = None


def _validation_error(index: int, raw: dict, exc: Exception) -> RowError:
    return RowError(index, describe(exc, raw), raw, row_label(raw))


def _db_error(index: int, raw: dict, exc: Exception) -> RowError:
    return RowError(index, describe_db_error(exc, raw), raw, row_label(raw))


@dataclass
class PipelineResult:
    rows_read: int = 0
    customers_upserted: int = 0
    invoices_upserted: int = 0
    bills_upserted: int = 0
    suppliers_upserted: int = 0
    ar_payments_upserted: int = 0
    ap_payments_upserted: int = 0
    balances_upserted: int = 0
    records_upserted: int = 0
    errors: list[RowError] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def total_upserted(self) -> int:
        return (
            self.customers_upserted
            + self.invoices_upserted
            + self.bills_upserted
            + self.suppliers_upserted
            + self.ar_payments_upserted
            + self.ap_payments_upserted
            + self.balances_upserted
            + self.records_upserted
        )

    def summary(self) -> str:
        return (
            f"read={self.rows_read} "
            f"upserted={self.total_upserted} "
            f"errors={len(self.errors)}"
        )


def run_pipeline(
    adapter: SourceAdapter,
    *,
    fx: FxConverter | None = None,
    loader: PostgresLoader | None = None,
    dry_run: bool = False,
) -> PipelineResult:
    """Run the ingestion pipeline for a single source.

    Parameters
    ----------
    adapter:
        Any source (CSV, REST API, ...).
    fx:
        Currency converter; defaults to a GBP converter with static rates.
    loader:
        Required unless ``dry_run`` is True.
    dry_run:
        Validate and transform every row without writing to the database.
    """
    fx = fx or FxConverter()
    result = PipelineResult()

    if not dry_run and loader is None:
        raise ValueError("A loader is required unless dry_run=True")

    if dry_run or loader is None:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                row = CanonicalArRow.model_validate(raw)
                normalize(row, fx)
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))
        return result

    with loader.engine.begin() as conn:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                row = CanonicalArRow.model_validate(raw)
                customer, invoice = normalize(row, fx)
                customer_id = loader.upsert_customer(conn, customer)
                loader.upsert_invoice(conn, invoice, customer_id)
                result.customers_upserted += 1
                result.invoices_upserted += 1
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))

    return result


def run_customer_pipeline(
    adapter: SourceAdapter,
    *,
    loader: CustomerLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest a customer-master source into ``customer_master``.

    Same Extract -> validate -> Load flow as :func:`run_pipeline`, but for rows
    that carry only customer attributes (no invoice/AR data).
    """
    result = PipelineResult()

    if not dry_run and loader is None:
        raise ValueError("A loader is required unless dry_run=True")

    if dry_run or loader is None:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                row = CustomerRow.model_validate(raw)
                customer_to_record(row)
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))
        return result

    with loader.engine.begin() as conn:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                row = CustomerRow.model_validate(raw)
                loader.upsert_customer(conn, customer_to_record(row))
                result.customers_upserted += 1
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))

    return result


def _run_savepoint_pipeline(
    adapter: SourceAdapter,
    *,
    model_cls,
    upsert,
    count_attr: str,
    loader,
    dry_run: bool,
    feed_key: str | None = None,
) -> PipelineResult:
    """Generic Extract -> validate -> per-row savepoint upsert flow.

    Each row is committed in its own savepoint so a single failure (e.g. a row
    referencing a parent record that doesn't exist yet) is recorded as a
    row-level error instead of aborting the whole batch.

    When ``feed_key`` is set, referential integrity is checked against parent
    tables before insert (connector-layer compliance).
    """
    result = PipelineResult()

    if not dry_run and loader is None:
        raise ValueError("A loader is required unless dry_run=True")

    if loader is None:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                model_cls.model_validate(raw)
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))
        return result

    with loader.engine.begin() as conn:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1
            try:
                row = model_cls.model_validate(raw)
            except (ValidationError, ValueError) as exc:
                result.errors.append(_validation_error(index, raw, exc))
                continue

            integrity_msg = check_row(feed_key, row, conn)
            if integrity_msg:
                result.errors.append(
                    RowError(index, integrity_msg, raw, row_label(raw))
                )
                continue

            if dry_run:
                setattr(result, count_attr, getattr(result, count_attr) + 1)
                continue

            savepoint = conn.begin_nested()
            try:
                upsert(loader, conn, row)
                savepoint.commit()
                setattr(result, count_attr, getattr(result, count_attr) + 1)
            except SQLAlchemyError as exc:
                savepoint.rollback()
                result.errors.append(_db_error(index, raw, exc))

    return result


def run_invoice_pipeline(
    adapter: SourceAdapter,
    *,
    loader: InvoiceLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest AR invoices into ``invoice_ar``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=InvoiceArRow,
        upsert=lambda ldr, conn, row: ldr.upsert_invoice_row(conn, row),
        count_attr="invoices_upserted",
        loader=loader,
        dry_run=dry_run,
        feed_key=feed_key or "ar_invoices",
    )


def run_bill_pipeline(
    adapter: SourceAdapter,
    *,
    loader: BillLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest AP bills into ``bill_ap``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=BillApRow,
        upsert=lambda ldr, conn, row: ldr.upsert_bill_row(conn, row),
        count_attr="bills_upserted",
        loader=loader,
        dry_run=dry_run,
        feed_key=feed_key or "ap_bills",
    )


def run_supplier_pipeline(
    adapter: SourceAdapter,
    *,
    loader: SupplierLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest supplier-master records into ``supplier_master``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=SupplierRow,
        upsert=lambda ldr, conn, row: ldr.upsert_supplier(conn, row),
        count_attr="suppliers_upserted",
        loader=loader,
        dry_run=dry_run,
    )


def run_ar_payment_pipeline(
    adapter: SourceAdapter,
    *,
    loader: PaymentLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest AR (customer) payments into ``payment_ar``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=ArPaymentRow,
        upsert=lambda ldr, conn, row: ldr.upsert_payment(conn, row),
        count_attr="ar_payments_upserted",
        loader=loader,
        dry_run=dry_run,
        feed_key=feed_key or "ar_payments",
    )


def run_ap_payment_pipeline(
    adapter: SourceAdapter,
    *,
    loader: PaymentLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest AP (supplier) payments into ``payment_ap``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=ApPaymentRow,
        upsert=lambda ldr, conn, row: ldr.upsert_payment(conn, row),
        count_attr="ap_payments_upserted",
        loader=loader,
        dry_run=dry_run,
        feed_key=feed_key or "ap_payments",
    )


def run_cash_balance_pipeline(
    adapter: SourceAdapter,
    *,
    loader: BalanceLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Ingest bank/cash balance snapshots into ``cash_balance``."""
    return _run_savepoint_pipeline(
        adapter,
        model_cls=CashBalanceRow,
        upsert=lambda ldr, conn, row: ldr.upsert_balance(conn, row),
        count_attr="balances_upserted",
        loader=loader,
        dry_run=dry_run,
    )


class TableLoader(Protocol):
    """Minimal interface a schema-driven table loader must provide."""

    engine: object

    def upsert(self, conn, record: dict) -> object: ...


def run_table_pipeline(
    adapter: SourceAdapter,
    *,
    loader: TableLoader | None = None,
    dry_run: bool = False,
    feed_key: str | None = None,
) -> PipelineResult:
    """Schema-driven Extract -> coerce -> upsert flow for generic feed tables.

    Values are coerced from each reflected column's SQL type by the loader, so
    no per-table pydantic model is needed. Each row is upserted inside its own
    savepoint; a single bad row is reported, not fatal. A ``dry_run`` performs
    the real inserts inside a transaction that is rolled back at the end (so it
    validates types *and* constraints) when a loader is supplied; without a
    loader it simply counts rows.
    """
    result = PipelineResult()

    if not dry_run and loader is None:
        raise ValueError("A loader is required unless dry_run=True")

    if loader is None:
        for _ in adapter.read():
            result.rows_read += 1
        return result

    conn = loader.engine.connect()
    trans = conn.begin()
    try:
        for index, raw in enumerate(adapter.read()):
            result.rows_read += 1

            integrity_msg = check_row(feed_key, raw, conn)
            if integrity_msg:
                result.errors.append(
                    RowError(index, integrity_msg, raw, row_label(raw))
                )
                continue

            savepoint = conn.begin_nested()
            try:
                loader.upsert(conn, raw)
                savepoint.commit()
                result.records_upserted += 1
            except SQLAlchemyError as exc:
                savepoint.rollback()
                result.errors.append(_db_error(index, raw, exc))
            except (ValueError, TypeError, InvalidOperation) as exc:
                savepoint.rollback()
                result.errors.append(_validation_error(index, raw, exc))
        if dry_run:
            trans.rollback()
            result.records_upserted = 0
        else:
            trans.commit()
    finally:
        conn.close()

    return result
