"""Connector-layer referential integrity checks at ingest time.

Validates that child records reference existing parent rows *before* insert,
giving clear row-level errors (e.g. "load customer_master first") instead of
opaque database exceptions. Rules mirror the cross-file FK spec; polymorphic
relationships (contract.party_id) are checked here because PostgreSQL cannot
express them as a single foreign key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

# Whitelist of parent tables the checker may query.
_ALLOWED_TABLES = frozenset(
    {
        "customer_master",
        "supplier_master",
        "invoice_ar",
        "bill_ap",
        "contract",
    }
)


class ReferentialIntegrityError(Exception):
    """Raised when a child row references a parent that does not exist."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class RefRule:
    """Check that a child field value exists in a parent table."""

    child_fields: tuple[str, ...]
    parent_table: str
    parent_column: str
    required: bool = True

    def describe(self, value: Any) -> str:
        return (
            f"{self.child_fields[0]} {value!r} does not exist in "
            f"{self.parent_table} — load {self.parent_table} first"
        )


@dataclass(frozen=True)
class ConditionalRefRule:
    """Pick parent table based on a discriminator field (e.g. party_type)."""

    type_field: str
    rules_by_type: dict[str, RefRule]

    def describe(self, party_type: str, value: Any) -> str:
        rule = self.rules_by_type.get(party_type)
        if rule:
            return rule.describe(value)
        return (
            f"party_id {value!r} is invalid for party_type {party_type!r}"
        )


def _row_value(row: Any, field: str) -> Any:
    if isinstance(row, dict):
        return row.get(field)
    return getattr(row, field, None)


def _first_value(row: Any, fields: tuple[str, ...]) -> Any:
    for field in fields:
        value = _row_value(row, field)
        if value not in (None, ""):
            return value
    return None


class IntegrityChecker:
    """Caches parent-table existence lookups within one ingest batch."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._cache: dict[tuple[str, str, str], bool] = {}

    def exists(self, table: str, column: str, value: Any) -> bool:
        if table not in _ALLOWED_TABLES:
            raise ValueError(f"Integrity check table not allowed: {table}")
        key = (table, column, str(value))
        if key not in self._cache:
            stmt = text(
                f"SELECT 1 FROM {table} WHERE {column} = :value LIMIT 1"
            )
            hit = self._conn.execute(stmt, {"value": value}).first() is not None
            self._cache[key] = hit
        return self._cache[key]

    def check_rule(self, row: Any, rule: RefRule) -> str | None:
        value = _first_value(row, rule.child_fields)
        if value is None:
            if rule.required:
                return f"{rule.child_fields[0]}: required parent reference is missing"
            return None
        if not self.exists(rule.parent_table, rule.parent_column, value):
            return rule.describe(value)
        return None

    def check_conditional(
        self, row: Any, rule: ConditionalRefRule
    ) -> str | None:
        party_type = _row_value(row, rule.type_field)
        if not party_type:
            return f"{rule.type_field}: required to resolve party_id parent"
        sub = rule.rules_by_type.get(str(party_type).lower())
        if sub is None:
            return (
                f"{rule.type_field}: unsupported value {party_type!r} "
                f"(expected one of {sorted(rule.rules_by_type)})"
            )
        return self.check_rule(row, sub)


# Feed key -> integrity rules applied before insert/upsert.
INTEGRITY_RULES: dict[str, list[RefRule | ConditionalRefRule]] = {
    "ar_invoices": [
        RefRule(
            ("source_customer_id", "customer_id"),
            "customer_master",
            "customer_id",
        ),
    ],
    "ar_payments": [
        RefRule(("customer_id",), "customer_master", "customer_id"),
    ],
    "ap_bills": [
        RefRule(
            ("source_supplier_id", "supplier_id"),
            "supplier_master",
            "supplier_id",
        ),
    ],
    "ap_payments": [
        RefRule(("supplier_id",), "supplier_master", "supplier_id"),
        RefRule(("bill_id",), "bill_ap", "bill_id"),
    ],
    "contracts": [
        ConditionalRefRule(
            type_field="party_type",
            rules_by_type={
                "customer": RefRule(
                    ("party_id",), "customer_master", "customer_id"
                ),
                "supplier": RefRule(
                    ("party_id",), "supplier_master", "supplier_id"
                ),
            },
        ),
    ],
    "disputes": [
        RefRule(("invoice_id",), "invoice_ar", "invoice_id"),
    ],
    "crm_activities": [
        RefRule(("customer_id",), "customer_master", "customer_id"),
    ],
    "credit_signals": [
        RefRule(("customer_id",), "customer_master", "customer_id"),
    ],
    "unbilled_milestones": [
        RefRule(("customer_id",), "customer_master", "customer_id"),
        RefRule(("contract_id",), "contract", "contract_id"),
    ],
}


def check_row(
    feed_key: str | None, row: Any, conn: Connection
) -> str | None:
    """Return an error message if the row fails integrity checks, else None."""
    if not feed_key or feed_key not in INTEGRITY_RULES:
        return None
    checker = IntegrityChecker(conn)
    for rule in INTEGRITY_RULES[feed_key]:
        if isinstance(rule, ConditionalRefRule):
            msg = checker.check_conditional(row, rule)
        else:
            msg = checker.check_rule(row, rule)
        if msg:
            return msg
    return None
