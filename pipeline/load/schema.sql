-- Canonical schema for the CFO Working Capital ingestion pipeline.
-- Apply with: psql "$DATABASE_URL" -f cfo_agent/pipeline/load/schema.sql
-- (or let the pipeline create tables via SQLAlchemy with --create-tables)

CREATE TABLE IF NOT EXISTS customer_master (
    id                 BIGSERIAL PRIMARY KEY,
    source_system      VARCHAR(64)  NOT NULL,
    source_customer_id VARCHAR(128) NOT NULL,
    name               VARCHAR(512) NOT NULL,
    email              VARCHAR(320),
    default_currency   VARCHAR(3),
    segment            VARCHAR(64),
    country            VARCHAR(8),
    credit_terms_days  INTEGER,
    credit_score       VARCHAR(8),
    parent_source_customer_id VARCHAR(128),
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_customer_source UNIQUE (source_system, source_customer_id)
);

CREATE TABLE IF NOT EXISTS invoice_ar (
    id                   BIGSERIAL PRIMARY KEY,
    source_system        VARCHAR(64)  NOT NULL,
    source_invoice_id    VARCHAR(128) NOT NULL,
    customer_id          BIGINT       NOT NULL
        REFERENCES customer_master (id) ON DELETE CASCADE,
    invoice_number       VARCHAR(128),
    issue_date           DATE         NOT NULL,
    due_date             DATE,
    currency             VARCHAR(3)   NOT NULL,
    amount_original      NUMERIC(18, 2) NOT NULL,
    outstanding_original NUMERIC(18, 2) NOT NULL,
    base_currency        VARCHAR(3)   NOT NULL,
    amount_base          NUMERIC(18, 2) NOT NULL,
    outstanding_base     NUMERIC(18, 2) NOT NULL,
    fx_rate              NUMERIC(18, 8) NOT NULL,
    status               VARCHAR(64),
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_invoice_source UNIQUE (source_system, source_invoice_id)
);

CREATE INDEX IF NOT EXISTS ix_invoice_ar_customer_id ON invoice_ar (customer_id);
CREATE INDEX IF NOT EXISTS ix_invoice_ar_due_date ON invoice_ar (due_date);
