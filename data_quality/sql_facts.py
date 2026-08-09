"""Complete SQL aggregate facts for AR/AP Data Quality checks (Phase 36h)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    case,
    cast,
    func,
    inspect,
    or_,
    select,
    true,
)
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import FromClause

from cfo_agent.data_quality.models import DatasetName, DatasetQualityFacts


@dataclass(frozen=True)
class _ArLayout:
    invoice_pk: str
    customer_fk: str
    customer_join_pk: str
    outstanding: str


@dataclass(frozen=True)
class _ApLayout:
    bill_pk: str
    supplier_fk: str
    supplier_pk: str
    payment_terms_column: str | None


@dataclass(frozen=True)
class _PaymentLink:
    payment: Table
    source: FromClause
    payment_id: Any
    payment_date: Any
    direct_reference_supported: bool
    legacy_reference_supported: bool


def _first_name(columns: set[str], *names: str) -> str | None:
    return next((name for name in names if name in columns), None)


def _required_name(columns: set[str], *names: str) -> str:
    value = _first_name(columns, *names)
    if value is None:
        raise ValueError(f"Required ledger column is missing; expected one of {names}")
    return value


def _resolve_ar_layout(engine: Engine) -> _ArLayout:
    inspector = inspect(engine)
    invoice = {column["name"] for column in inspector.get_columns("invoice_ar")}
    customer = {
        column["name"] for column in inspector.get_columns("customer_master")
    }
    customer_fk = _required_name(invoice, "customer_id", "source_customer_id")
    if (
        customer_fk == "customer_id"
        and "id" in customer
        and "customer_id" not in customer
    ):
        customer_join_pk = "id"
    else:
        customer_join_pk = _required_name(
            customer,
            customer_fk,
            "customer_id",
            "source_customer_id",
            "id",
        )
    return _ArLayout(
        invoice_pk=_required_name(invoice, "source_invoice_id", "invoice_id"),
        customer_fk=customer_fk,
        customer_join_pk=customer_join_pk,
        outstanding=_required_name(
            invoice,
            "outstanding_base",
            "outstanding_amount",
            "outstanding",
        ),
    )


def _resolve_ap_layout(engine: Engine) -> _ApLayout:
    inspector = inspect(engine)
    bill = {column["name"] for column in inspector.get_columns("bill_ap")}
    supplier = {
        column["name"] for column in inspector.get_columns("supplier_master")
    }
    supplier_fk = _required_name(bill, "supplier_id", "source_supplier_id")
    supplier_pk = _required_name(
        supplier,
        supplier_fk,
        "supplier_id",
        "source_supplier_id",
    )
    return _ApLayout(
        bill_pk=_required_name(bill, "bill_id", "source_bill_id"),
        supplier_fk=supplier_fk,
        supplier_pk=supplier_pk,
        payment_terms_column=_first_name(
            supplier,
            "payment_terms_days",
            "payment_terms",
        ),
    )


def _first_column(table: Table, *names: str) -> Any | None:
    for name in names:
        if name in table.c:
            return table.c[name]
    return None


def _count_if(condition: ColumnElement[bool]) -> Any:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _coalesce_optional(primary: Any | None, fallback: Any | None) -> Any | None:
    if primary is not None and fallback is not None:
        return func.coalesce(primary, fallback)
    return primary if primary is not None else fallback


def _aware_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    return None


class SqlDataQualityFactsProvider:
    """Compute complete ledger issue counts without loading source rows."""

    def __init__(
        self,
        engine: Engine,
        *,
        sample_limit: int = 100,
        payment_lookback_days: int = 90,
        payment_days_tolerance: int = 2,
    ) -> None:
        self._engine = engine
        self._sample_limit = max(1, min(int(sample_limit), 100))
        self._payment_lookback_days = max(1, int(payment_lookback_days))
        self._payment_days_tolerance = max(0, int(payment_days_tolerance))

    def collect_ar_ap(
        self,
        *,
        as_of: datetime,
    ) -> dict[DatasetName, DatasetQualityFacts]:
        facts: dict[DatasetName, DatasetQualityFacts] = {}
        inspector = inspect(self._engine)
        if inspector.has_table("invoice_ar") and inspector.has_table(
            "customer_master"
        ):
            facts["accounts_receivable"] = self._collect_ar(as_of=as_of)
        if inspector.has_table("bill_ap") and inspector.has_table("supplier_master"):
            ap = self._collect_ap(as_of=as_of)
            if ap.row_count > 0:
                facts["accounts_payable"] = ap
        return facts

    def _tables(self, *names: str) -> list[Table]:
        metadata = MetaData()
        return [
            Table(name, metadata, autoload_with=self._engine)
            for name in names
        ]

    @staticmethod
    def _temporal_condition(table: Table, as_of: datetime) -> ColumnElement[bool]:
        created_at = _first_column(table, "created_at")
        return created_at <= as_of if created_at is not None else true()

    def _sample_refs(
        self,
        *,
        source: FromClause,
        identifier: Any,
        where: ColumnElement[bool],
    ) -> list[str]:
        stmt = (
            select(cast(identifier, String))
            .distinct()
            .select_from(source)
            .where(where)
            .limit(self._sample_limit)
        )
        with self._engine.connect() as conn:
            return [
                str(value)
                for value in conn.execute(stmt).scalars()
                if value not in (None, "")
            ]

    def _duplicate_count_and_refs(
        self,
        *,
        table: Table,
        identifier: Any,
        where: ColumnElement[bool],
        source_system: Any | None = None,
    ) -> tuple[int, list[str]]:
        group_columns = (
            [source_system, identifier]
            if source_system is not None
            else [identifier]
        )
        grouped = (
            select(
                identifier.label("identifier"),
                func.count().label("duplicate_count"),
            )
            .select_from(table)
            .where(and_(where, identifier.is_not(None)))
            .group_by(*group_columns)
            .having(func.count() > 1)
            .subquery()
        )
        count_stmt = select(
            func.coalesce(func.sum(grouped.c.duplicate_count - 1), 0)
        )
        refs_stmt = select(cast(grouped.c.identifier, String)).limit(
            self._sample_limit
        )
        with self._engine.connect() as conn:
            duplicate_count = int(conn.execute(count_stmt).scalar_one() or 0)
            refs = [
                str(value)
                for value in conn.execute(refs_stmt).scalars()
                if value not in (None, "")
            ]
        return duplicate_count, refs

    def _collect_ar(self, *, as_of: datetime) -> DatasetQualityFacts:
        invoice, customer = self._tables("invoice_ar", "customer_master")
        layout = _resolve_ar_layout(self._engine)
        invoice_id = invoice.c[layout.invoice_pk]
        customer_fk = invoice.c[layout.customer_fk]
        customer_join_pk = customer.c[layout.customer_join_pk]
        outstanding = invoice.c[layout.outstanding]
        due_date = _first_column(invoice, "due_date")
        issue_date = _first_column(invoice, "issue_date")
        invoice_total = _first_column(
            invoice,
            "total_amount",
            "amount_base_gbp",
            "amount_original",
            "amount_base",
        )
        invoice_terms = _first_column(
            invoice,
            "payment_terms_days",
            "credit_terms_days",
        )
        customer_terms = _first_column(
            customer,
            "payment_terms_days",
            "credit_terms_days",
        )
        terms = _coalesce_optional(invoice_terms, customer_terms)
        temporal = self._temporal_condition(invoice, as_of)
        source = invoice.outerjoin(customer, customer_join_pk == customer_fk)

        conditions: dict[str, ColumnElement[bool]] = {
            "missing_customer_ids": or_(
                customer_fk.is_(None),
                customer_join_pk.is_(None),
            ),
            "negative_balances": outstanding < 0,
        }
        if due_date is not None:
            conditions["missing_due_dates"] = due_date.is_(None)
        if issue_date is not None and due_date is not None:
            conditions["invoice_date_after_due_date"] = issue_date > due_date
        if invoice_total is not None:
            conditions["outstanding_gt_invoice"] = outstanding > invoice_total
        if terms is not None:
            conditions["missing_terms"] = terms.is_(None)

        aggregate_columns = [func.count().label("row_count")]
        aggregate_columns.extend(
            _count_if(condition).label(code)
            for code, condition in conditions.items()
        )
        created_at = _first_column(invoice, "created_at")
        if created_at is not None:
            aggregate_columns.append(func.max(created_at).label("captured_at"))
        aggregate = (
            select(*aggregate_columns)
            .select_from(source)
            .where(temporal)
        )
        with self._engine.connect() as conn:
            row = dict(conn.execute(aggregate).mappings().one())

        duplicate_count, duplicate_refs = self._duplicate_count_and_refs(
            table=invoice,
            identifier=invoice_id,
            where=temporal,
            source_system=_first_column(invoice, "source_system"),
        )
        issue_counts = {
            code: int(row.get(code) or 0)
            for code in conditions
        }
        issue_counts["duplicate_invoice_ids"] = duplicate_count
        sample_refs = {
            code: self._sample_refs(
                source=source,
                identifier=invoice_id,
                where=and_(temporal, condition),
            )
            for code, condition in conditions.items()
            if issue_counts.get(code, 0) > 0
        }
        if duplicate_refs:
            sample_refs["duplicate_invoice_ids"] = duplicate_refs

        columns = set(invoice.c.keys()) | {
            f"customer_master.{name}" for name in customer.c.keys()
        }
        return DatasetQualityFacts(
            dataset="accounts_receivable",
            row_count=int(row.get("row_count") or 0),
            columns_present=frozenset(columns),
            captured_at=_aware_datetime(row.get("captured_at")),
            scan_mode="aggregate_sql",
            scan_complete=True,
            issue_counts=issue_counts,
            sample_refs=sample_refs,
            reconciliation={
                "invoice_total_supported": invoice_total is not None,
                "payment_terms_supported": terms is not None,
            },
        )

    def _payment_days_condition(
        self,
        *,
        issue_date: Any,
        due_date: Any,
        terms: Any,
    ) -> ColumnElement[bool]:
        if self._engine.dialect.name == "sqlite":
            actual_days = func.julianday(due_date) - func.julianday(issue_date)
        else:
            actual_days = due_date - issue_date
        return and_(
            issue_date.is_not(None),
            due_date.is_not(None),
            terms.is_not(None),
            func.abs(actual_days - cast(terms, Integer))
            > self._payment_days_tolerance,
        )

    def _collect_ap(self, *, as_of: datetime) -> DatasetQualityFacts:
        bill, supplier = self._tables("bill_ap", "supplier_master")
        layout = _resolve_ap_layout(self._engine)
        bill_id = bill.c[layout.bill_pk]
        supplier_fk = bill.c[layout.supplier_fk]
        supplier_pk = supplier.c[layout.supplier_pk]
        issue_date = _first_column(bill, "issue_date")
        due_date = _first_column(bill, "due_date")
        bill_terms = _first_column(
            bill,
            "payment_terms_days",
            "payment_terms",
        )
        supplier_terms = (
            supplier.c[layout.payment_terms_column]
            if layout.payment_terms_column
            else None
        )
        terms = _coalesce_optional(bill_terms, supplier_terms)
        temporal = self._temporal_condition(bill, as_of)
        source = bill.outerjoin(supplier, supplier_pk == supplier_fk)

        conditions: dict[str, ColumnElement[bool]] = {
            "missing_supplier_ids": or_(
                supplier_fk.is_(None),
                supplier_pk.is_(None),
            ),
        }
        if terms is not None:
            conditions["missing_terms"] = terms.is_(None)
        if issue_date is not None and due_date is not None and terms is not None:
            conditions["inconsistent_payment_days"] = self._payment_days_condition(
                issue_date=issue_date,
                due_date=due_date,
                terms=terms,
            )

        aggregate_columns = [func.count().label("row_count")]
        aggregate_columns.extend(
            _count_if(condition).label(code)
            for code, condition in conditions.items()
        )
        created_at = _first_column(bill, "created_at")
        if created_at is not None:
            aggregate_columns.append(func.max(created_at).label("captured_at"))
        aggregate = (
            select(*aggregate_columns)
            .select_from(source)
            .where(temporal)
        )
        with self._engine.connect() as conn:
            row = dict(conn.execute(aggregate).mappings().one())

        duplicate_count, duplicate_refs = self._duplicate_count_and_refs(
            table=bill,
            identifier=bill_id,
            where=temporal,
            source_system=_first_column(bill, "source_system"),
        )
        issue_counts = {
            code: int(row.get(code) or 0)
            for code in conditions
        }
        issue_counts["duplicate_bill_ids"] = duplicate_count
        sample_refs = {
            code: self._sample_refs(
                source=source,
                identifier=bill_id,
                where=and_(temporal, condition),
            )
            for code, condition in conditions.items()
            if issue_counts.get(code, 0) > 0
        }
        if duplicate_refs:
            sample_refs["duplicate_bill_ids"] = duplicate_refs

        payment_count, payment_refs, payment_coverage = self._payment_before_invoice(
            bill=bill,
            bill_id=bill_id,
            bill_issue_date=issue_date,
            bill_temporal=temporal,
            as_of=as_of,
        )
        if payment_count:
            issue_counts["payment_before_invoice_date"] = payment_count
            sample_refs["payment_before_invoice_date"] = payment_refs

        columns = set(bill.c.keys()) | {
            f"supplier_master.{name}" for name in supplier.c.keys()
        }
        return DatasetQualityFacts(
            dataset="accounts_payable",
            row_count=int(row.get("row_count") or 0),
            columns_present=frozenset(columns),
            captured_at=_aware_datetime(row.get("captured_at")),
            scan_mode="aggregate_sql",
            scan_complete=True,
            issue_counts=issue_counts,
            sample_refs=sample_refs,
            reconciliation={
                "payment_terms_supported": terms is not None,
                "payment_lookback_days": self._payment_lookback_days,
            },
            source_coverage=payment_coverage,
        )

    def _payment_before_invoice(
        self,
        *,
        bill: Table,
        bill_id: Any,
        bill_issue_date: Any | None,
        bill_temporal: ColumnElement[bool],
        as_of: datetime,
    ) -> tuple[int, list[str], dict[str, str | int | bool | None]]:
        empty_coverage: dict[str, str | int | bool | None] = {
            "payment_scan_supported": False,
            "payment_lookback_days": self._payment_lookback_days,
        }
        if bill_issue_date is None or not inspect(self._engine).has_table("payment_ap"):
            return 0, [], empty_coverage
        payment = self._tables("payment_ap")[0]
        link = self._resolve_payment_link(
            payment=payment,
            bill=bill,
            bill_id=bill_id,
        )
        if link is None:
            return 0, [], empty_coverage

        start = as_of.date() - timedelta(days=self._payment_lookback_days)
        end = as_of.date()
        condition = and_(
            bill_temporal,
            link.payment_date >= start,
            link.payment_date <= end,
            link.payment_date < bill_issue_date,
        )
        matched = (
            select(cast(link.payment_id, String).label("payment_ref"))
            .select_from(link.source)
            .where(condition)
            .distinct()
            .subquery()
        )
        count_stmt = select(func.count()).select_from(matched)
        refs_stmt = select(matched.c.payment_ref).limit(self._sample_limit)
        with self._engine.connect() as conn:
            count = int(conn.execute(count_stmt).scalar_one() or 0)
            refs = [
                str(value)
                for value in conn.execute(refs_stmt).scalars()
                if value not in (None, "")
            ]
        coverage = self._payment_window_coverage(
            link=link,
            start=start,
            end=end,
        )
        return count, refs, coverage

    @staticmethod
    def _resolve_payment_link(
        *,
        payment: Table,
        bill: Table,
        bill_id: Any,
    ) -> _PaymentLink | None:
        payment_bill_id = _first_column(
            payment,
            "bill_id",
            "source_bill_id",
        )
        legacy_invoice_number = _first_column(payment, "invoice_number")
        payment_date = _first_column(payment, "payment_date")
        bill_number = _first_column(bill, "bill_number")
        if payment_date is None:
            return None
        payment_id = _first_column(
            payment,
            "payment_id",
            "bank_reference",
            "id",
        )
        if payment_id is None:
            payment_id = (
                payment_bill_id
                if payment_bill_id is not None
                else legacy_invoice_number
            )
        if payment_id is None:
            return None

        join_conditions: list[ColumnElement[bool]] = []
        if payment_bill_id is not None:
            join_conditions.append(payment_bill_id == bill_id)
        if legacy_invoice_number is not None:
            legacy_targets = [legacy_invoice_number == bill_id]
            if bill_number is not None:
                legacy_targets.append(legacy_invoice_number == bill_number)
            legacy_match = or_(*legacy_targets)
            if payment_bill_id is not None:
                legacy_match = and_(payment_bill_id.is_(None), legacy_match)
            join_conditions.append(legacy_match)
        if not join_conditions:
            return None
        return _PaymentLink(
            payment=payment,
            source=payment.join(bill, or_(*join_conditions)),
            payment_id=payment_id,
            payment_date=payment_date,
            direct_reference_supported=payment_bill_id is not None,
            legacy_reference_supported=legacy_invoice_number is not None,
        )

    def _payment_window_coverage(
        self,
        *,
        link: _PaymentLink,
        start: Any,
        end: Any,
    ) -> dict[str, str | int | bool | None]:
        window_stmt = select(
            func.count().label("rows_scanned"),
            func.min(link.payment_date).label("earliest_payment"),
            func.max(link.payment_date).label("latest_payment"),
        ).select_from(link.payment).where(
            link.payment_date >= start,
            link.payment_date <= end,
        )
        older_stmt = (
            select(func.count())
            .select_from(link.payment)
            .where(link.payment_date < start)
        )
        with self._engine.connect() as conn:
            window = dict(conn.execute(window_stmt).mappings().one())
            older_history_exists = bool(conn.execute(older_stmt).scalar_one())
        return {
            "payment_scan_supported": True,
            "payment_lookback_days": self._payment_lookback_days,
            "lookback_start": start.isoformat(),
            "as_of_date": end.isoformat(),
            "payment_rows_scanned": int(window.get("rows_scanned") or 0),
            "earliest_payment_scanned": (
                str(window["earliest_payment"])
                if window.get("earliest_payment") is not None
                else None
            ),
            "latest_payment_scanned": (
                str(window["latest_payment"])
                if window.get("latest_payment") is not None
                else None
            ),
            "older_history_exists": older_history_exists,
            "bill_id_reference_supported": link.direct_reference_supported,
            "legacy_invoice_reference_supported": link.legacy_reference_supported,
        }
