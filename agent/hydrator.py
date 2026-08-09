"""Snapshot hydrator — coarse bulk-load of AgentInputSpec sources at a point in time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Engine, bindparam, inspect, text

from cfo_agent.agent.contract import AgentInputSpec
from cfo_agent.tools.handlers._common import as_of_date, serialize_row
from cfo_agent.tools.handlers._schema import (
    resolve_ap_ledger_layout,
    resolve_ar_ledger_layout,
)

if TYPE_CHECKING:
    from cfo_agent.data_quality.facts import DataQualityFactsProvider

_ALLOWED_SOURCES = frozenset(
    {
        "invoice_ar",
        "invoice_ar_line",
        "customer_master",
        "contract",
        "contract_pricing_rule",
        "contract_document",
        "clause_library",
        "unbilled_milestone",
        "cash_balance",
        "bill_ap",
        "supplier_master",
        "payment_ap",
        "payment_run_calendar",
        "payroll_calendar",
        "tax_calendar",
        "treasury_override",
        "data_quality_facts",
    }
)

_FORECAST_HORIZON_DAYS = 91

# Shared per-engine cache for ``created_at`` column presence (Phase 29a review).
_ENGINE_CREATED_AT_CACHE: dict[int, dict[str, bool]] = {}


class SnapshotHydrator:
    """Bulk-load declared snapshot sources with coarse, agent-safe filters."""

    def __init__(
        self,
        engine: Engine,
        *,
        coarse_limit: int = 100,
        data_quality_facts_provider: DataQualityFactsProvider | None = None,
    ) -> None:
        self._engine = engine
        self._coarse_limit = coarse_limit
        self._data_quality_facts_provider = data_quality_facts_provider
        self._ar_layout = resolve_ar_ledger_layout(engine)
        self._ap_layout = resolve_ap_ledger_layout(engine)
        self._has_created_at: dict[str, bool] = {}

    def hydrate(
        self,
        inputs: list[AgentInputSpec],
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for spec in inputs:
            if spec.source not in _ALLOWED_SOURCES:
                raise ValueError(
                    f"Unsupported snapshot source {spec.source!r} for key {spec.key!r}. "
                    f"Allowed: {sorted(_ALLOWED_SOURCES)}"
                )

        invoice_spec = next((spec for spec in inputs if spec.source == "invoice_ar"), None)
        invoice_rows: list[dict[str, Any]] | None = None
        if invoice_spec is not None:
            invoice_rows = self._load_invoice_ar(as_of=as_of)
            data[invoice_spec.key] = invoice_rows

        bill_spec = next((spec for spec in inputs if spec.source == "bill_ap"), None)
        bill_rows: list[dict[str, Any]] | None = None
        if bill_spec is not None:
            bill_rows = self._load_bill_ap(as_of=as_of)
            data[bill_spec.key] = bill_rows

        self._hydrate_virtual_sources(inputs, as_of=as_of, data=data)

        scoped_customer_ids: list[str] | None = None
        if invoice_rows:
            scoped_customer_ids = sorted(
                {
                    str(row["customer_id"])
                    for row in invoice_rows
                    if row.get("customer_id")
                }
            )

        scoped_supplier_ids: list[str] | None = None
        if bill_rows:
            scoped_supplier_ids = sorted(
                {
                    str(row["supplier_id"])
                    for row in bill_rows
                    if row.get("supplier_id")
                }
            )

        for spec in inputs:
            if spec.source in {"invoice_ar", "bill_ap", "data_quality_facts"}:
                continue
            if spec.source == "customer_master":
                data[spec.key] = self._load_customer_master(
                    as_of=as_of,
                    scoped_customer_ids=scoped_customer_ids,
                )
                continue
            if spec.source == "supplier_master":
                data[spec.key] = self._load_supplier_master(
                    as_of=as_of,
                    scoped_supplier_ids=scoped_supplier_ids,
                )
                continue
            loader = _SOURCE_LOADERS[spec.source]
            data[spec.key] = loader(self, as_of=as_of)

        return data

    def _hydrate_virtual_sources(
        self,
        inputs: list[AgentInputSpec],
        *,
        as_of: datetime,
        data: dict[str, Any],
    ) -> None:
        facts_spec = next(
            (spec for spec in inputs if spec.source == "data_quality_facts"),
            None,
        )
        if facts_spec is None:
            return
        data[facts_spec.key] = (
            self._data_quality_facts_provider.collect_ar_ap(as_of=as_of)
            if self._data_quality_facts_provider is not None
            else {}
        )

    def estimate_snapshot_captured_at(self, *, as_of: datetime) -> datetime | None:
        """Latest ``created_at`` visible in ``invoice_ar`` at ``as_of``."""
        self._created_at_filter("invoice_ar", "i")
        if not self._has_created_at.get("invoice_ar"):
            return None
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        """
                        SELECT MAX(created_at) AS captured_at
                        FROM invoice_ar
                        WHERE created_at <= :as_of
                        """
                    ),
                    {"as_of": as_of},
                )
                .mappings()
                .one()
            )
        captured = row["captured_at"]
        if captured is None:
            return None
        if isinstance(captured, datetime):
            return captured.replace(tzinfo=UTC) if captured.tzinfo is None else captured
        if isinstance(captured, str):
            parsed = datetime.fromisoformat(captured.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
        return None

    def _execute_rows(self, query: text, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            return [serialize_row(dict(row)) for row in rows]

    def _scoped_query_limit(self, scoped_ids: list[str] | None) -> int:
        """Cap scoped entity loads at ``coarse_limit`` even when IN lists grow."""
        if not scoped_ids:
            return self._coarse_limit
        return min(max(len(scoped_ids), 1), self._coarse_limit)

    def _created_at_filter(self, table: str, alias: str) -> str:
        engine_key = id(self._engine)
        table_cache = _ENGINE_CREATED_AT_CACHE.setdefault(engine_key, {})
        if table not in table_cache:
            inspector = inspect(self._engine)
            columns = {column["name"] for column in inspector.get_columns(table)}
            table_cache[table] = "created_at" in columns
        self._has_created_at[table] = table_cache[table]

        if table_cache[table]:
            return f"{alias}.created_at <= :as_of"
        return "TRUE"

    def _load_invoice_ar(self, *, as_of: datetime) -> list[dict[str, Any]]:
        layout = self._ar_layout
        temporal = self._created_at_filter("invoice_ar", "i")
        query = text(
            f"""
            SELECT
                i.{layout.invoice_pk} AS source_invoice_id,
                i.invoice_number,
                c.{layout.customer_pk} AS customer_id,
                c.{layout.customer_name} AS customer_name,
                c.segment,
                i.issue_date,
                i.due_date,
                i.{layout.outstanding} AS outstanding_base_gbp,
                i.status
            FROM invoice_ar i
            {layout.format_join()}
            WHERE {temporal}
              AND i.{layout.outstanding} > 0
            ORDER BY i.{layout.outstanding} DESC
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {"as_of": as_of, "limit": self._coarse_limit},
        )

    def _load_customer_master(
        self,
        *,
        as_of: datetime,
        scoped_customer_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Load customer rows, optionally restricted to the coarse invoice window."""
        layout = self._ar_layout
        invoice_temporal = self._created_at_filter("invoice_ar", "i")
        customer_name = layout.customer_name
        scope_clause = ""
        if scoped_customer_ids:
            scope_clause = f"AND c.{layout.customer_pk} IN :customer_ids"

        query = text(
            f"""
            WITH customer_balances AS (
                SELECT
                    c.{layout.customer_pk} AS customer_id,
                    c.{customer_name} AS customer_name,
                    c.segment,
                    SUM(i.{layout.outstanding}) AS total_outstanding_gbp
                FROM customer_master c
                JOIN invoice_ar i ON i.{layout.customer_fk} = c.{layout.customer_pk}
                WHERE {invoice_temporal}
                  AND i.{layout.outstanding} > 0
                  {scope_clause}
                GROUP BY c.{layout.customer_pk}, c.{customer_name}, c.segment
            )
            SELECT customer_id, customer_name, segment
            FROM customer_balances
            ORDER BY total_outstanding_gbp DESC, customer_id
            LIMIT :limit
            """
        )
        params: dict[str, Any] = {
            "as_of": as_of,
            "limit": self._scoped_query_limit(scoped_customer_ids),
        }
        if scoped_customer_ids:
            query = query.bindparams(bindparam("customer_ids", expanding=True))
            params["customer_ids"] = scoped_customer_ids

        return self._execute_rows(query, params)

    def _load_bill_ap(self, *, as_of: datetime) -> list[dict[str, Any]]:
        layout = self._ap_layout
        temporal = (
            f"b.created_at <= :as_of"
            if layout.has_created_at
            else "TRUE"
        )
        category_select = (
            f"s.{layout.category_column} AS category"
            if layout.category_column
            else "NULL AS category"
        )
        terms_select = (
            f"s.{layout.payment_terms_column} AS payment_terms_days"
            if layout.payment_terms_column
            else "NULL AS payment_terms_days"
        )
        query = text(
            f"""
            SELECT
                b.{layout.bill_pk} AS bill_id,
                b.bill_number,
                s.{layout.supplier_pk} AS supplier_id,
                s.{layout.supplier_name} AS supplier_name,
                {category_select},
                {terms_select},
                b.issue_date,
                b.due_date,
                b.{layout.outstanding} AS outstanding_base_gbp,
                b.status
            FROM bill_ap b
            {layout.format_join()}
            WHERE {temporal}
              AND b.{layout.outstanding} > 0
            ORDER BY b.{layout.outstanding} DESC
            LIMIT :limit
            """
        )
        params: dict[str, Any] = {"limit": self._coarse_limit}
        if layout.has_created_at:
            params["as_of"] = as_of
        return self._execute_rows(query, params)

    def _load_supplier_master(
        self,
        *,
        as_of: datetime,
        scoped_supplier_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        layout = self._ap_layout
        category_select = (
            f"s.{layout.category_column} AS category"
            if layout.category_column
            else "NULL AS category"
        )
        terms_select = (
            f"s.{layout.payment_terms_column} AS payment_terms_days"
            if layout.payment_terms_column
            else "NULL AS payment_terms_days"
        )
        bill_temporal = (
            "b.created_at <= :as_of" if layout.has_created_at else "TRUE"
        )
        scope_clause = ""
        if scoped_supplier_ids:
            scope_clause = f"AND s.{layout.supplier_pk} IN :supplier_ids"

        group_cols = [
            f"s.{layout.supplier_pk}",
            f"s.{layout.supplier_name}",
        ]
        if layout.category_column:
            group_cols.append(f"s.{layout.category_column}")
        if layout.payment_terms_column:
            group_cols.append(f"s.{layout.payment_terms_column}")
        group_by = ", ".join(group_cols)

        query = text(
            f"""
            WITH supplier_balances AS (
                SELECT
                    s.{layout.supplier_pk} AS supplier_id,
                    s.{layout.supplier_name} AS supplier_name,
                    {category_select},
                    {terms_select},
                    SUM(b.{layout.outstanding}) AS total_outstanding_gbp
                FROM supplier_master s
                JOIN bill_ap b ON b.{layout.supplier_fk} = s.{layout.supplier_pk}
                WHERE {bill_temporal}
                  AND b.{layout.outstanding} > 0
                  {scope_clause}
                GROUP BY {group_by}
            )
            SELECT supplier_id, supplier_name, category, payment_terms_days
            FROM supplier_balances
            ORDER BY total_outstanding_gbp DESC, supplier_id
            LIMIT :limit
            """
        )
        params: dict[str, Any] = {"limit": self._scoped_query_limit(scoped_supplier_ids)}
        if layout.has_created_at:
            params["as_of"] = as_of
        if scoped_supplier_ids:
            query = query.bindparams(bindparam("supplier_ids", expanding=True))
            params["supplier_ids"] = scoped_supplier_ids
        return self._execute_rows(query, params)

    def _load_payment_ap(self, *, as_of: datetime) -> list[dict[str, Any]]:
        lookback_start = as_of_date(as_of) - timedelta(days=90)
        query = text(
            """
            SELECT
                p.bank_reference AS payment_id,
                p.bill_id,
                p.supplier_id,
                p.payment_date,
                p.amount AS amount_gbp,
                p.currency_code,
                p.status
            FROM payment_ap p
            WHERE p.payment_date >= :lookback_start
              AND p.payment_date <= :as_of_date
            ORDER BY p.payment_date DESC
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "lookback_start": lookback_start,
                "as_of_date": as_of_date(as_of),
                "limit": self._coarse_limit,
            },
        )

    def _load_payment_run_calendar(self, *, as_of: datetime) -> list[dict[str, Any]]:
        if not inspect(self._engine).has_table("payment_run_calendar"):
            return []
        window_start = as_of_date(as_of)
        window_end = window_start + timedelta(days=_FORECAST_HORIZON_DAYS)
        query = text(
            """
            SELECT run_id, segment, run_date, status, notes
            FROM payment_run_calendar
            WHERE run_date BETWEEN :window_start AND :window_end
            ORDER BY run_date
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "window_start": window_start,
                "window_end": window_end,
                "limit": self._coarse_limit,
            },
        )

    def _load_payroll_calendar(self, *, as_of: datetime) -> list[dict[str, Any]]:
        if not inspect(self._engine).has_table("payroll_calendar"):
            return []
        temporal = self._created_at_filter("payroll_calendar", "p")
        window_start = as_of_date(as_of)
        window_end = window_start + timedelta(days=_FORECAST_HORIZON_DAYS)
        query = text(
            f"""
            SELECT
                p.payroll_id::text AS payroll_id,
                p.run_type,
                p.pay_date,
                p.amount,
                p.currency,
                p.notes
            FROM payroll_calendar p
            WHERE {temporal}
              AND p.pay_date >= :window_start
              AND p.pay_date <= :window_end
            ORDER BY p.pay_date
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "window_start": window_start,
                "window_end": window_end,
                "limit": self._coarse_limit,
            },
        )

    def _load_tax_calendar(self, *, as_of: datetime) -> list[dict[str, Any]]:
        if not inspect(self._engine).has_table("tax_calendar"):
            return []
        temporal = self._created_at_filter("tax_calendar", "t")
        window_start = as_of_date(as_of)
        window_end = window_start + timedelta(days=_FORECAST_HORIZON_DAYS)
        query = text(
            f"""
            SELECT
                t.tax_id::text AS tax_id,
                t.tax_type,
                t.due_date,
                t.amount,
                t.currency,
                t.notes
            FROM tax_calendar t
            WHERE {temporal}
              AND t.due_date >= :window_start
              AND t.due_date <= :window_end
            ORDER BY t.due_date
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "window_start": window_start,
                "window_end": window_end,
                "limit": self._coarse_limit,
            },
        )

    def _load_treasury_override(self, *, as_of: datetime) -> list[dict[str, Any]]:
        if not inspect(self._engine).has_table("treasury_override"):
            return []
        temporal = self._created_at_filter("treasury_override", "o")
        window_start = as_of_date(as_of)
        window_end = window_start + timedelta(days=_FORECAST_HORIZON_DAYS)
        query = text(
            f"""
            SELECT
                o.override_id,
                o.override_type,
                o.flow_direction,
                o.event_date,
                o.amount,
                o.currency,
                o.segment,
                o.driver_tag,
                o.notes
            FROM treasury_override o
            WHERE {temporal}
              AND o.event_date >= :window_start
              AND o.event_date <= :window_end
            ORDER BY o.event_date
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "window_start": window_start,
                "window_end": window_end,
                "limit": self._coarse_limit,
            },
        )

    def _load_contract(self, *, as_of: datetime) -> list[dict[str, Any]]:
        temporal = self._created_at_filter("contract", "c")
        uplift_columns = ""
        if self._table_has_columns(
            "contract",
            {"uplift_index", "uplift_rate", "last_uplift_due_date", "uplift_applied"},
        ):
            uplift_columns = """
                ,
                uplift_index,
                uplift_rate,
                last_uplift_due_date,
                uplift_applied
            """
        term_columns = ""
        if self._table_has_columns("contract", {"payment_terms_days"}):
            term_columns += ", payment_terms_days"
        if self._table_has_columns("contract", {"billing_frequency"}):
            term_columns += ", billing_frequency"
        query = text(
            f"""
            SELECT
                contract_id,
                party_id,
                party_type,
                contract_type,
                term_start,
                term_end,
                annual_value,
                currency
                {uplift_columns}
                {term_columns}
            FROM contract c
            WHERE {temporal}
              AND (term_end IS NULL OR term_end >= :as_of_date)
            ORDER BY annual_value DESC NULLS LAST, contract_id
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "as_of_date": as_of_date(as_of),
                "limit": self._coarse_limit,
            },
        )

    def _table_has_columns(self, table: str, columns: set[str]) -> bool:
        inspector = inspect(self._engine)
        if not inspector.has_table(table):
            return False
        present = {column["name"] for column in inspector.get_columns(table)}
        return columns <= present

    def _load_contract_pricing_rule(self, *, as_of: datetime) -> list[dict[str, Any]]:
        temporal = self._created_at_filter("contract_pricing_rule", "r")
        query = text(
            f"""
            SELECT
                rate_card_id,
                role_or_sku,
                rate,
                currency,
                effective_from,
                effective_to
            FROM contract_pricing_rule r
            WHERE {temporal}
            ORDER BY rate_card_id, effective_from DESC NULLS LAST, role_or_sku
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "limit": self._coarse_limit,
            },
        )

    def _load_contract_document(self, *, as_of: datetime) -> list[dict[str, Any]]:
        """Load extracted contract text per contract (Phase 34b feed).

        Returns an empty list until the ``contract_document`` table exists, so
        the Phase 34a skeleton hydrates cleanly ahead of the document feed.
        """
        if not self._table_has_columns(
            "contract_document",
            {"document_id", "contract_id", "extracted_text"},
        ):
            return []
        temporal = self._created_at_filter("contract_document", "d")
        query = text(
            f"""
            SELECT
                document_id,
                contract_id,
                source_uri,
                extracted_text,
                language,
                ingested_at
            FROM contract_document d
            WHERE {temporal}
            ORDER BY ingested_at DESC NULLS LAST, document_id
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "limit": self._coarse_limit,
            },
        )

    def _load_clause_library(self, *, as_of: datetime) -> list[dict[str, Any]]:
        """Load reference clause patterns (Phase 34c feed).

        Returns an empty list until the ``clause_library`` table exists.
        """
        if not self._table_has_columns(
            "clause_library",
            {"clause_id", "term_family"},
        ):
            return []
        query = text(
            """
            SELECT
                clause_id,
                term_family,
                pattern,
                synonyms,
                notes
            FROM clause_library
            ORDER BY term_family, clause_id
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {"limit": self._coarse_limit},
        )

    def _load_unbilled_milestone(self, *, as_of: datetime) -> list[dict[str, Any]]:
        temporal = self._created_at_filter("unbilled_milestone", "m")
        query = text(
            f"""
            SELECT
                milestone_id,
                customer_id,
                contract_id,
                description,
                completion_date,
                amount,
                currency,
                status
            FROM unbilled_milestone m
            WHERE {temporal}
            ORDER BY amount DESC NULLS LAST, completion_date DESC NULLS LAST
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "limit": self._coarse_limit,
            },
        )

    def _load_invoice_ar_line(self, *, as_of: datetime) -> list[dict[str, Any]]:
        if not self._table_has_columns(
            "invoice_ar_line",
            {
                "line_id",
                "invoice_id",
                "role_or_sku",
                "quantity",
                "billed_rate",
            },
        ):
            return []

        layout = self._ar_layout
        line_temporal = self._created_at_filter("invoice_ar_line", "l")
        invoice_temporal = self._created_at_filter("invoice_ar", "i")
        query = text(
            f"""
            SELECT
                l.line_id,
                l.invoice_id,
                COALESCE(l.customer_id, c.{layout.customer_pk}) AS customer_id,
                l.contract_id,
                l.role_or_sku,
                l.quantity,
                l.billed_rate,
                l.line_amount AS line_amount_gbp,
                l.rate_card_id,
                l.currency
            FROM invoice_ar_line l
            JOIN invoice_ar i ON i.{layout.invoice_pk} = l.invoice_id
            {layout.format_join(customer_alias="c", invoice_alias="i")}
            WHERE {line_temporal}
              AND {invoice_temporal}
            ORDER BY l.line_amount DESC NULLS LAST, l.line_id
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of": as_of,
                "limit": self._coarse_limit,
            },
        )

    def _load_cash_balance(self, *, as_of: datetime) -> list[dict[str, Any]]:
        query = text(
            """
            WITH ranked_balances AS (
                SELECT
                    account_number,
                    bank_name,
                    balance_date,
                    available_balance,
                    current_balance,
                    currency_code,
                    ROW_NUMBER() OVER (
                        PARTITION BY account_number
                        ORDER BY balance_date DESC
                    ) AS rn
                FROM cash_balance
                WHERE balance_date <= :as_of_date
            )
            SELECT
                account_number,
                bank_name,
                balance_date,
                available_balance,
                current_balance,
                currency_code
            FROM ranked_balances
            WHERE rn = 1
            ORDER BY current_balance DESC NULLS LAST, account_number
            LIMIT :limit
            """
        )
        return self._execute_rows(
            query,
            {
                "as_of_date": as_of_date(as_of),
                "limit": self._coarse_limit,
            },
        )


_SOURCE_LOADERS = {
    "invoice_ar": SnapshotHydrator._load_invoice_ar,
    "customer_master": SnapshotHydrator._load_customer_master,
    "bill_ap": SnapshotHydrator._load_bill_ap,
    "supplier_master": SnapshotHydrator._load_supplier_master,
    "payment_ap": SnapshotHydrator._load_payment_ap,
    "payment_run_calendar": SnapshotHydrator._load_payment_run_calendar,
    "payroll_calendar": SnapshotHydrator._load_payroll_calendar,
    "tax_calendar": SnapshotHydrator._load_tax_calendar,
    "treasury_override": SnapshotHydrator._load_treasury_override,
    "contract": SnapshotHydrator._load_contract,
    "contract_pricing_rule": SnapshotHydrator._load_contract_pricing_rule,
    "contract_document": SnapshotHydrator._load_contract_document,
    "clause_library": SnapshotHydrator._load_clause_library,
    "invoice_ar_line": SnapshotHydrator._load_invoice_ar_line,
    "unbilled_milestone": SnapshotHydrator._load_unbilled_milestone,
    "cash_balance": SnapshotHydrator._load_cash_balance,
}
