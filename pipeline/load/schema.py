"""Canonical PostgreSQL schema (SQLAlchemy Core).

Two tables form the canonical model:

* ``customer_master`` -- one row per customer per source system.
* ``invoice_ar``      -- one row per outstanding AR invoice, with both the
                         original-currency and base-currency (GBP) amounts.

Natural keys ``(source_system, source_*_id)`` make ingestion idempotent: the
same export can be loaded repeatedly and rows are upserted, not duplicated.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Column,
    UniqueConstraint,
    func,
)

metadata = MetaData()

_MONEY = Numeric(18, 2)
_RATE = Numeric(18, 8)

customer_master = Table(
    "customer_master",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("source_system", String(64), nullable=False),
    Column("source_customer_id", String(128), nullable=False),
    Column("name", String(512), nullable=False),
    Column("email", String(320)),
    Column("default_currency", String(3)),
    Column("segment", String(64)),
    Column("country", String(8)),
    Column("credit_terms_days", Integer),
    Column("credit_score", String(8)),
    Column("parent_source_customer_id", String(128)),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    ),
    UniqueConstraint(
        "source_system", "source_customer_id", name="uq_customer_source"
    ),
)

invoice_ar = Table(
    "invoice_ar",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("source_system", String(64), nullable=False),
    Column("source_invoice_id", String(128), nullable=False),
    Column(
        "customer_id",
        BigInteger,
        ForeignKey("customer_master.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("invoice_number", String(128)),
    Column("issue_date", Date, nullable=False),
    Column("due_date", Date),
    Column("currency", String(3), nullable=False),
    Column("amount_original", _MONEY, nullable=False),
    Column("outstanding_original", _MONEY, nullable=False),
    Column("base_currency", String(3), nullable=False),
    Column("amount_base", _MONEY, nullable=False),
    Column("outstanding_base", _MONEY, nullable=False),
    Column("fx_rate", _RATE, nullable=False),
    Column("status", String(64)),
    Column("created_at", DateTime(timezone=True), server_default=func.now()),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    ),
    UniqueConstraint("source_system", "source_invoice_id", name="uq_invoice_source"),
)
