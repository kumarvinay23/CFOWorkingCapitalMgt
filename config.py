"""Loads environment variables from .env and exposes them as settings."""

import getpass
import os
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()


def _build_database_url() -> str:
    """Build a SQLAlchemy URL.

    Prefers an explicit ``DATABASE_URL`` but otherwise assembles one from the
    individual ``HOST`` / ``DATABASE_PORT`` / ``DATABASE_NAME`` settings.
    """
    explicit = os.getenv("DATABASE_URL")
    if explicit:
        return explicit

    host = os.getenv("HOST", "localhost").strip()
    if host == "loclahost":  # tolerate a common typo in .env
        host = "localhost"
    port = os.getenv("DATABASE_PORT", "5432")
    name = os.getenv("DATABASE_NAME", "postgres")
    user = os.getenv("DATABASE_USER", getpass.getuser())
    password = os.getenv("DATABASE_PASSWORD", "")

    auth = f"{user}:{quote_plus(password)}" if password else user
    return f"postgresql+psycopg://{auth}@{host}:{port}/{name}"

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
HUGGINGFACEHUB_ACCESS_TOKEN = os.getenv("HUGGINGFACEHUB_ACCESS_TOKEN", "")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")

MONGODB_ATLAS_URI = os.getenv("MONGODB_ATLAS_URI", "")
MONGODB_DATABASE_NAME = os.getenv("MONGODB_DATABASE_NAME", "")
MONGODB_COLLECTION_NAME = os.getenv("MONGODB_COLLECTION_NAME", "")

# PostgreSQL (canonical store for the ingestion pipeline)
DATABASE_URL = _build_database_url()

# Currency normalisation
BASE_CURRENCY = os.getenv("BASE_CURRENCY", "GBP")

# Phase 34h — optional LLM-assisted contract-terms extraction. Default OFF so the
# contract-terms agent stays fully deterministic; when enabled, an injected LLM
# extractor fills only the term families the deterministic parser could not resolve.
CONTRACT_TERMS_LLM_EXTRACTION_ENABLED = os.getenv(
    "CONTRACT_TERMS_LLM_EXTRACTION_ENABLED", ""
).strip().lower() in ("1", "true", "yes")

# Phase 37h — optional house-style rewrite for already-cited CFO narrative prose.
# Provider injection is required separately; default OFF preserves deterministic output.
CFO_NARRATIVE_LLM_ENABLED = os.getenv(
    "CFO_NARRATIVE_LLM_ENABLED", ""
).strip().lower() in ("1", "true", "yes")

# Phase 35f — historically-achievable caps for the Scenario Simulation Agent.
# A lever above its cap is *surfaced, not clamped*: it adds a warning + an
# execution risk and dampens the stretch multiplier so an unachievable "high" is
# never presented as credible. Base/management is still reported at the user's ask.
SCENARIO_ACHIEVABLE_CAPS: dict[str, float] = {
    "dso_reduction_days": 7.0,
    "dpo_optimisation_days": 10.0,
    "overdue_ar_recovery_percentage": 0.60,
    "billing_leakage_recovery_percentage": 0.85,
    "unbilled_revenue_invoice_percentage": 0.90,
    "early_payment_stop_percentage": 0.80,
}

# When any lever breaches its achievable cap the stretch upside collapses to the
# management case (no credit for an already-unachievable ask).
SCENARIO_STRETCH_DAMPENED_MULTIPLIER = 1.0

# Overdue-pool opportunities whose collection likelihood is below this fraction
# are flagged as an execution risk.
SCENARIO_LOW_COLLECTION_LIKELIHOOD = 0.5

APP_ENV = os.getenv("APP_ENV", "development").strip().lower()

# Phase 38a — Governance & Audit. ERP write-back stays blocked unless operators
# explicitly opt in; high-risk opportunity threshold matches the legacy stub.
ERP_WRITEBACK_ENABLED = os.getenv(
    "ERP_WRITEBACK_ENABLED", ""
).strip().lower() in ("1", "true", "yes")

try:
    GOVERNANCE_HIGH_RISK_GBP = float(
        os.getenv("GOVERNANCE_HIGH_RISK_GBP", "500000") or "500000"
    )
except ValueError:
    GOVERNANCE_HIGH_RISK_GBP = 500_000.0

# Phase 39f — Controller floor for workflow approver routing (£100k).
# Dual floor reuses GOVERNANCE_HIGH_RISK_GBP (£500k).
try:
    WORKFLOW_CONTROLLER_THRESHOLD_GBP = float(
        os.getenv("WORKFLOW_CONTROLLER_THRESHOLD_GBP", "100000") or "100000"
    )
except ValueError:
    WORKFLOW_CONTROLLER_THRESHOLD_GBP = 100_000.0

# Phase 39g — minimum realised/forecast ratio to pass stage-7 verification.
try:
    WORKFLOW_IMPACT_THRESHOLD_PCT = float(
        os.getenv("WORKFLOW_IMPACT_THRESHOLD_PCT", "0.5") or "0.5"
    )
except ValueError:
    WORKFLOW_IMPACT_THRESHOLD_PCT = 0.5

# Phase 38c — append-only governance audit hash chain (prev_hash || payload).
_gov_hash_raw = os.getenv("GOVERNANCE_AUDIT_HASH_CHAIN", "true").strip().lower()
GOVERNANCE_AUDIT_HASH_CHAIN = _gov_hash_raw not in ("0", "false", "no")

try:
    GOVERNANCE_APPROVAL_DUE_DAYS = int(
        os.getenv("GOVERNANCE_APPROVAL_DUE_DAYS", "5") or "5"
    )
except ValueError:
    GOVERNANCE_APPROVAL_DUE_DAYS = 5

# HMAC key for signed agent-run audit events (required in production)
AGENT_RUN_SIGNING_KEY = os.getenv("AGENT_RUN_SIGNING_KEY", "")

# Allow the insecure dev signing key when AGENT_RUN_SIGNING_KEY is unset (local only).
# Explicit ALLOW_DEV_AGENT_RUN_SIGNING always wins; otherwise production requires a key.
_allow_dev_raw = os.getenv("ALLOW_DEV_AGENT_RUN_SIGNING", "").strip().lower()
if _allow_dev_raw in ("1", "true", "yes"):
    ALLOW_DEV_AGENT_RUN_SIGNING = True
elif _allow_dev_raw in ("0", "false", "no"):
    ALLOW_DEV_AGENT_RUN_SIGNING = False
elif AGENT_RUN_SIGNING_KEY:
    ALLOW_DEV_AGENT_RUN_SIGNING = False
elif APP_ENV in ("production", "prod"):
    ALLOW_DEV_AGENT_RUN_SIGNING = False
else:
    ALLOW_DEV_AGENT_RUN_SIGNING = True


def require(*names: str) -> None:
    """Raise a clear error if any of the named settings are missing."""
    missing = [name for name in names if not globals().get(name)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Add them to your .env file (see .env.example)."
        )
