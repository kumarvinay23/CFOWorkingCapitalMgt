# CFO Working Capital Agent

An LLM-powered agent for CFO / working-capital analysis.

## Requirements

- Python 3.13 (a virtual environment is already provided in `.venv`)

## Setup

1. Activate the virtual environment:

   ```bash
   source .venv/bin/activate
   ```

2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Configure credentials:

   ```bash
   cp .env.example .env
   ```

   Then edit `.env` and add your API keys. **Never commit `.env`.**

## Running

```bash
python main.py
```

## Ingestion pipeline (Phase 1 — the "hot path")

A generic, adapter-based ETL pipeline that treats every data source the same.
A CSV export and a live REST API connector both implement one
`SourceAdapter` contract, so the Transform and Load stages never know (or care)
where the data came from.

```
Extract (adapters)  ->  Transform (validate/clean/FX)  ->  Load (PostgreSQL)
  CSV / REST API          pydantic + GBP conversion         customer_master
                                                            invoice_ar
```

### Try it (no database needed)

```bash
python -m cfo_agent.cli ingest-csv data/sample/aged_debtors_xero.csv \
    --preset xero --dry-run
```

### Load into PostgreSQL

```bash
# Point DATABASE_URL at your database in .env, then:
python -m cfo_agent.cli ingest-csv data/sample/aged_debtors_xero.csv \
    --preset xero --create-tables
```

Tables can also be created directly from the raw DDL:

```bash
psql "$DATABASE_URL" -f cfo_agent/pipeline/load/schema.sql
```

### HTTP API

Start the API server:

```bash
python -m cfo_agent.api          # serves on http://127.0.0.1:8000
# data portal UI at  http://127.0.0.1:8000/
# interactive docs at http://127.0.0.1:8000/docs
```

#### Data portal (file upload UI)

Open `http://127.0.0.1:8000/` for the MVP data portal: pick a file type,
drag-and-drop a CSV, optionally tick "Validate only", and upload.

Supported file types (load parents before children due to foreign keys):

| File type | Target table | Depends on | Write mode |
|-----------|--------------|------------|------------|
| Customers | `customer_master` | — | upsert on PK |
| Suppliers | `supplier_master` | — | upsert on PK |
| AR Invoices | `invoice_ar` | `customer_master` | upsert on PK |
| AP Bills | `bill_ap` | `supplier_master` | upsert on PK |
| AR Payments | `payment_ar` | — | insert-only (uuid PK) |
| AP Payments | `payment_ap` | — | insert-only (uuid PK) |
| Bank Balances | `cash_balance` | — | insert-only (uuid PK) |
| Contracts | `contract` | — | upsert on PK |
| Disputes | `dispute` | `invoice_ar` | upsert on PK |
| Payroll Calendar | `payroll_calendar` | — | insert-only (uuid PK) |
| Tax Calendar | `tax_calendar` | — | insert-only (uuid PK) |
| CRM Activities | `crm_activity` | `customer_master` | upsert on PK |
| Credit Signals | `credit_signal` | — | insert-only (uuid PK) |
| Unbilled Milestones | `unbilled_milestone` | `customer_master`, `contract` | upsert on PK |
| Contract Pricing Rules | `contract_pricing_rule` | — | insert-only (uuid PK) |
| Manual Overrides | `manual_override` | — | upsert on PK |

The bottom group (contracts down to manual overrides) uses a **generic,
schema-driven ingestion path** (`GenericTableLoader` + `run_table_pipeline`):
each value is coerced from the reflected column's SQL type (date / numeric /
integer / boolean / text), so no per-table model is needed — feeds are declared
in `cfo_agent/pipeline/feeds.py`. DDL for these tables lives in `sql/`.

Notes on the payment/balance feeds (their primary keys are server-generated
uuids, so rows are appended rather than upserted — re-running re-inserts):

- **AR Payments**: the source has no invoice column, so `invoice_number`
  (NOT NULL) falls back to the payment reference (also stored in
  `reference_number`). `customer_id` is FK-checked against `customer_master`.
- **AP Payments**: `bill_id` and `supplier_id` are FK-checked against
  `bill_ap` and `supplier_master` at ingest (connector + database).
- **Bank Balances**: the single `balance` figure populates both
  `available_balance` and `current_balance`.

### Cross-file referential integrity

The connector enforces parent-child relationships **before insert** (see
`cfo_agent/pipeline/integrity.py`) and the database enforces them via FKs and
a trigger on `contract` (see `sql/referential_integrity.sql`).

| Child feed | Parent reference | Enforced by |
|------------|------------------|-------------|
| `ar_invoices` | `customer_id` → `customer_master` | connector + DB FK |
| `ar_payments` | `customer_id` → `customer_master` | connector + DB FK |
| `ap_bills` | `supplier_id` → `supplier_master` | connector + DB FK |
| `ap_payments` | `supplier_id` → `supplier_master`, `bill_id` → `bill_ap` | connector + DB FK |
| `contracts` | `party_id` → customer or supplier (by `party_type`) | connector + DB trigger |
| `disputes` | `invoice_id` → `invoice_ar` | connector + DB FK |
| `crm_activities` | `customer_id` → `customer_master` | connector + DB FK |
| `credit_signals` | `customer_id` → `customer_master` | connector + DB FK |
| `unbilled_milestones` | `customer_id` → `customer_master`, `contract_id` → `contract` | connector + DB FK |

Apply the integrity migration after creating tables:

```bash
psql $DATABASE_URL -f sql/referential_integrity.sql
```

### Tool registry (agent capabilities)

Declarative catalogue of every tool agents may invoke. Apply after core
ingestion DDL:

```bash
psql "$DATABASE_URL" -f sql/tool_registry.sql
```

Load and resolve tools in Python:

```python
from sqlalchemy import create_engine
from cfo_agent.tools import ToolRegistry

engine = create_engine(config.DATABASE_URL, future=True)
registry = ToolRegistry.from_engine(engine)  # shares orchestrator pool

spec = registry.get("read_ar_ledger")          # latest active/stub version
spec = registry.get("read_ar_ledger", "1.0.0") # pinned version
```

For CLI/tests without a shared engine, ``ToolRegistry.from_url(...)`` still works.

The executor (Phase 3) validates, authorizes, dispatches handlers, and writes
``tool_invocation_log`` audit rows on every attempt. Phase 4 adds read handlers
for ``read_ar_ledger``, ``read_contracts``, and ``read_bank_balances``:

```python
from cfo_agent.agent.contract import ToolBinding
from cfo_agent.tools import ToolInvocation, build_tool_executor
from cfo_agent.tools.agent_roles import granted_roles_for

executor = build_tool_executor(engine)
executor.invoke(
    ToolInvocation(tool_id="read_ar_ledger", input={"limit": 10}),
    ExecutionContext(..., granted_roles=granted_roles_for("receivables-agent")),
    allowed_tools=(ToolBinding(tool_id="read_ar_ledger"),),
)
```

CLI smoke test (use the project virtualenv — it includes the ``psycopg`` driver):

```bash
source .venv/bin/activate
python -m cfo_agent.cli tool-invoke read_ar_ledger \
  --input '{"customer_id": "CUST-001", "limit": 10}'
```

Or from Python (same SQL file, used by tests):

```bash
python -c "from cfo_agent.tools.migrate import apply_tool_registry_schema; import config; apply_tool_registry_schema(config.DATABASE_URL)"
```

Seeds **11 tools** (8 active handlers, 3 stubs). Verify:

```bash
psql "$DATABASE_URL" -c "SELECT tool_id, kind, status, permission FROM tool_registry ORDER BY tool_id;"
```

### Phase 5 — Runtime snapshot wiring

The agent runtime hydrates **coarse** snapshot windows from declared
``AgentInputSpec`` sources, then shares ``as_of`` and ``snapshot_id`` with
``ToolExecutor`` for **drill-down** via ``read_*`` tools (hybrid read model).

```python
from datetime import UTC, datetime
from cfo_agent.agent import build_agent_runtime_from_url
from cfo_agent.agent.agents.receivables import RECEIVABLES_INPUTS, RECEIVABLES_TOOLS
from cfo_agent.tools import ToolInvocation

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
as_of = datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)

# Coarse snapshot (open AR top-N, linked customers, active contracts, latest cash)
context = runtime.hydrate_inputs(
    list(RECEIVABLES_INPUTS),
    snapshot_id="demo-snap",
    as_of=as_of,
)

# Drill-down in the same run (stricter filters via read_ar_ledger)
result = runtime.invoke_tool(
    ToolInvocation(
        tool_id="read_ar_ledger",
        input={"customer_id": "CUST-1043", "ageing_bucket": "90+", "as_of": as_of.isoformat()},
    ),
    run_id="demo-run",
    agent_id="receivables-agent",
    as_of=as_of,
    snapshot_id="demo-snap",
    allowed_tools=RECEIVABLES_TOOLS,
)
```

CLI smoke tests:

```bash
source .venv/bin/activate
python -m cfo_agent.cli snapshot-hydrate --as-of 2026-06-30T23:59:59+00:00
python -m cfo_agent.cli agent-run \
  --customer-id CUST-1043 \
  --ageing-bucket 90+ \
  --as-of 2026-06-30T23:59:59+00:00
```

Snapshots are intentionally coarse (not full table dumps). Agents use
``read_ar_ledger``, ``read_contracts``, and ``read_bank_balances`` for
narrower queries during the Act phase.

### Phase 6 — Deterministic receivables agent

The first production agent implements the hybrid model: triage the coarse
snapshot, drill down via ``read_ar_ledger``, and return structured findings.

```bash
source .venv/bin/activate
python -m cfo_agent.cli agent-run \
  --goal '{"segment": "Enterprise", "ageing_bucket": "90+", "min_outstanding_gbp": 10000, "status": "open"}' \
  --as-of 2026-06-30T23:59:59+00:00
```

```python
from datetime import UTC, datetime
from cfo_agent.agent.factory import build_agent_runtime_from_url

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
run = runtime.run_receivables(
    {
        "segment": "Enterprise",
        "ageing_bucket": "90+",
        "min_outstanding_gbp": 10_000,
        "status": "open",
    },
    as_of=datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC),
)
print(run.output["findings"])
```

The Phase 5 hybrid wiring smoke test remains available as
``agent-hybrid-demo``.

### Phase 7 — Evidence Store + `emit_evidence`

Append-only evidence graph for reproducible agent output. Apply after the tool
registry:

```bash
psql "$DATABASE_URL" -f sql/evidence_store.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.evidence.migrate import apply_evidence_store_schema
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_evidence_store_schema(engine)
"
```

The receivables agent now emits a parent ``query_result`` evidence node plus
one ``record`` child per finding (linked via ``parent_evidence_id``). Each row
stores ``run_id``, ``snapshot_id``, ``as_of``, ``provenance``, and JSON
``payload``.

```bash
python -m cfo_agent.cli agent-run \
  --goal '{"segment": "Enterprise", "ageing_bucket": "90+", "min_outstanding_gbp": 10000}' \
  --as-of 2026-06-30T23:59:59+00:00
```

Inspect persisted evidence:

```python
from sqlalchemy import create_engine
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.evidence import load_evidence_rows
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_evidence_rows(runtime.engine, run_id="cli-agent-run")
```

### Phase 8 — Opportunity Store + `write_opportunity`

Persist recommendations linked to the evidence subgraph. Apply after the
evidence store:

```bash
psql "$DATABASE_URL" -f sql/opportunity_store.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.opportunity.migrate import apply_opportunity_store_schema
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_opportunity_store_schema(engine)
"
```

The receivables agent now files one opportunity per run (when findings exist),
linking all evidence nodes. Status is derived from confidence and cash impact
(`approved` vs `pending_approval`); high-impact runs surface as
``needs_approval`` on the ``AgentRun``.

```bash
python -m cfo_agent.cli agent-run \
  --goal '{"segment": "Enterprise", "ageing_bucket": "90+", "min_outstanding_gbp": 10000}' \
  --as-of 2026-06-30T23:59:59+00:00
```

Inspect persisted opportunities:

```python
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.opportunity import load_opportunity_rows
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_opportunity_rows(runtime.engine, run_id="cli-agent-run")
```

### Phase 9 — Confidence Engine + `score_confidence`

Persist scored confidence and feature values per run. Apply after the
opportunity store:

```bash
psql "$DATABASE_URL" -f sql/confidence_store.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.confidence.migrate import apply_confidence_store_schema
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_confidence_store_schema(engine)
"
```

The receivables agent now invokes ``score_confidence`` after emitting
evidence and before ``write_opportunity``. Scores use a six-factor weighted
model (data completeness, freshness, evidence strength, reconciliation,
historical pattern support, rule/model certainty) rolled into three aggregates
and clamped to ``[0, 1]``. Per-agent weights are persisted on each score row.

```bash
python -m cfo_agent.cli agent-run \
  --goal '{"segment": "Enterprise", "ageing_bucket": "90+", "min_outstanding_gbp": 10000}' \
  --as-of 2026-06-30T23:59:59+00:00
```

Inspect persisted confidence scores:

```python
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.confidence import load_confidence_rows
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_confidence_rows(runtime.engine, run_id="cli-agent-run")
```

### Phase 10 — Action Queue + `queue_action_for_human`

Persist human-review actions when an opportunity requires approval. Apply
after the confidence store:

```bash
psql "$DATABASE_URL" -f sql/action_queue.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.action_queue.migrate import apply_action_queue_schema
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_action_queue_schema(engine)
"
```

When the receivables agent writes an opportunity with status
``pending_approval``, it invokes ``queue_action_for_human`` with
``action_type: review_opportunity``, routes to the owner from
``ApprovalPolicy.default_route`` (``cfo`` or ``controller``), and sets
``due_by`` to seven days after ``as_of``. Rows with an owner are stored as
``assigned``; otherwise ``queued``.

Inspect queued actions:

```python
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.action_queue import load_action_queue_rows
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_action_queue_rows(runtime.engine, run_id="cli-agent-run")
```

### Phase 11 — Agent Run Store (signed audit events)

Persist one signed audit row per agent invocation. Apply after the action
queue:

```bash
psql "$DATABASE_URL" -f sql/agent_run.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.run_store import apply_agent_run_schema
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_agent_run_schema(engine)
"
```

``AgentRuntime.run`` now writes a row after every invocation. The audit
document (goal, output, status, temporal context) is hashed with SHA-256 and
signed with HMAC-SHA256 using ``AGENT_RUN_SIGNING_KEY``. Payloads are
canonicalized to JSON primitives before hashing so in-memory and JSONB-hydrated
rows verify identically; timestamps use a fixed UTC microsecond format.
Production requires ``AGENT_RUN_SIGNING_KEY`` (with ``APP_ENV=production``). Local
development defaults to the insecure dev signing key when no production key is
configured; you can also set ``ALLOW_DEV_AGENT_RUN_SIGNING=true`` explicitly.

Inspect persisted runs:

```python
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.run_store import load_agent_run_rows, verify_persisted_run
from cfo_agent.run_store.signing import signing_key_from_env
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_agent_run_rows(runtime.engine, run_id="cli-agent-run")
signing_key = signing_key_from_env(config.AGENT_RUN_SIGNING_KEY or None, allow_dev_fallback=True)
assert verify_persisted_run(rows[0], signing_key=signing_key)
```

### Phase 12 — Metrics compute tool + `get_kpi`

Compute working-capital KPIs from ledger tables (no separate Metrics Service
yet). Re-apply the tool registry so ``get_kpi`` is activated:

```bash
psql "$DATABASE_URL" -f sql/tool_registry.sql
```

Supported KPIs: ``dso`` (value-weighted **average days outstanding** of open
AR — not classic credit-sales DSO), ``ageing_pct``, ``total_ar_outstanding_gbp``,
``total_ap_outstanding_gbp``. Optional filters: ``segment``, ``customer_id``,
``ageing_bucket`` (for ``ageing_pct``).

The receivables agent now calls ``get_kpi`` after drill-down and before evidence
emission. KPI values land in ``summary.kpis`` and as ``kpi`` evidence nodes
linked to the run's query-result parent.

```bash
python -m cfo_agent.cli agent-run \
  --goal '{"segment": "Enterprise", "ageing_bucket": "90+", "min_outstanding_gbp": 10000}' \
  --as-of 2026-06-30T23:59:59+00:00
```

Inspect KPI output on a run:

```python
from datetime import UTC, datetime

from cfo_agent.agent.agents.receivables import RECEIVABLES_TOOLS
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.tools.contract import ToolInvocation
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
result = runtime.invoke_tool(
    ToolInvocation(
        tool_id="get_kpi",
        input={"kpi_id": "dso", "segment": "Enterprise"},
    ),
    run_id="cli-kpi-demo",
    agent_id="receivables-agent",
    as_of=datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC),
    snapshot_id="cli-kpi-demo",
    allowed_tools=RECEIVABLES_TOOLS,
)
print(result.output)
```

Recommended load order: **customers → suppliers → contracts → ar_invoices →
ap_bills →** then all other child feeds.

### Phase 13 — Episodic memory calibration

Replace the hardcoded ``historical_pattern_support: 0.5`` cold-start default
with aggregates from prior runs for the same goal pattern. Apply the DDL after
the agent run store:

```bash
psql "$DATABASE_URL" -f sql/episodic_memory.sql
```

Each run is keyed by ``(agent_id, goal_fingerprint, segment, ageing_bucket)``.
The fingerprint is a SHA-256 of canonical goal fields (segment, ageing bucket,
minimum outstanding, status). Before ``score_confidence``, the receivables agent
looks up prior aggregates and maps them to a calibration sub-score:

- **Cold start** (no prior terminal runs): ``0.5``
- **Warm start**: Laplace-smoothed success rate mapped to ``0.35 + 0.65 × rate``,
  where completed runs count fully, ``needs_approval`` runs count at 75%, and
  pseudo-counts ``α = 1``, ``β = 2`` pull low-volume histories toward the cold-start
  prior (``α/β = 0.5``). The denominator uses only terminal counts
  (``completed + needs_approval + failed``), not the live ``run_count`` ledger.

After ``persist_agent_run``, ``AgentRuntime.run()`` upserts the episode so the
next run for the same goal pattern benefits from calibration.

```python
from cfo_agent.memory import (
    build_goal_fingerprint,
    load_episodic_memory_rows,
    lookup_historical_pattern_support,
)
from cfo_agent.agent.factory import build_agent_runtime_from_url
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
goal = {
    "segment": "Enterprise",
    "ageing_bucket": "90+",
    "min_outstanding_gbp": 10_000,
    "status": "open",
}
score, meta = lookup_historical_pattern_support(
    runtime.engine,
    agent_id="receivables-agent",
    goal=goal,
)
print(build_goal_fingerprint(goal), score, meta)
print(load_episodic_memory_rows(runtime.engine, agent_id="receivables-agent"))
```

### Phase 14 — Action queue lifecycle + `complete_action_for_human`

Close the human-review loop after Phase 10 queuing. Re-apply the opportunity
store (adds ``rejected`` status) and tool registry:

```bash
psql "$DATABASE_URL" -f sql/opportunity_store.sql
psql "$DATABASE_URL" -f sql/tool_registry.sql
```

The new ``complete_action_for_human`` tool (permission
``role:human.action.complete``) atomically:

- accepts semantic resolutions ``approve``, ``reject``, or ``cancel``
- transitions open queue rows (``queued``, ``assigned``, ``processing``) to
  terminal queue states
- updates linked opportunities to ``approved``, ``rejected``, or ``voided``
- adjusts episodic memory on ``approve``/``reject`` (not on administrative
  ``cancel``)

Resolution semantics:

| Resolution | Queue status | Opportunity | Episodic |
|---|---|---|---|
| ``approve`` | ``completed`` | ``approved`` | ``needs_approval → completed`` |
| ``reject`` | ``completed`` | ``rejected`` | ``needs_approval → failed`` |
| ``cancel`` | ``cancelled`` | ``voided`` | no change |

Agents cannot invoke this tool; use the human reviewer identity
(``human-reviewer``) or the CLI:

```bash
python -m cfo_agent.cli complete-action \
  <queue-id> \
  --resolution approve \
  --resolution-note "Approved by CFO" \
  --resolved-by cfo \
  --run-id cli-agent-run
```

Inspect closed actions:

```python
from cfo_agent.action_queue import load_action_queue_rows
from cfo_agent.agent.factory import build_agent_runtime_from_url
import config

runtime = build_agent_runtime_from_url(config.DATABASE_URL)
rows = load_action_queue_rows(runtime.engine, run_id="cli-agent-run")
```

### Phase 15 — Contract + treasury context in the receivables Reason phase

The receivables agent now drills into ``read_contracts`` and
``read_bank_balances`` after KPI computation, folding the results into a
``summary.context`` block:

- ``contract_coverage_pct`` — fraction of finding customers with an active
  customer contract as of the snapshot
- ``contract_backed_customer_ids`` / ``contract_backed_customer_count``
- ``total_available_liquidity_gbp`` — sum of latest available balances per
  account on or before the snapshot
- ``liquidity_cover_ratio`` — available liquidity ÷ outstanding exposure

These ride along inside the run's ``query_result`` evidence payload (no extra
evidence nodes). Two of them feed scoring:

- ``contract_coverage_pct`` corroborates ``reconciliation_quality`` — centred at
  0.5 so full coverage adds and zero coverage subtracts up to ``0.10`` (the
  adjustment is skipped entirely when the feature is absent, so non-receivables
  scoring is unchanged)
- ``liquidity_cover_ratio`` is recorded as a feature and surfaced in the
  opportunity recommendation text

No new schema or tools — contracts and bank balances were already bound to the
agent and seeded.

Recommended schema apply order (new environments):

```bash
psql "$DATABASE_URL" -f sql/tool_registry.sql
psql "$DATABASE_URL" -f sql/evidence_store.sql
psql "$DATABASE_URL" -f sql/opportunity_store.sql
psql "$DATABASE_URL" -f sql/confidence_store.sql
psql "$DATABASE_URL" -f sql/action_queue.sql
psql "$DATABASE_URL" -f sql/agent_run.sql
psql "$DATABASE_URL" -f sql/episodic_memory.sql
```

### Phase 16 — Customer clustering + structured Opportunities

The receivables agent now mirrors the spec's reasoning approach: instead of one
run-level recommendation, it clusters overdue invoices by customer, ranks the
clusters by impact, selects the "vital few" that cover the majority of the
balance, and files **one Opportunity per selected customer cluster**.

Reason-phase additions (`cfo_agent/agent/agents/receivables.py`):

- `_cluster_findings_by_customer()` — groups findings by `customer_id`,
  aggregating `outstanding_gbp` and `invoice_count`
- `_rank_and_select_clusters()` — sorts clusters by impact and keeps the
  Pareto top-N (default: cover ≥ 80% of the overdue balance, capped at 10
  clusters)
- `_resolve_category()` / `_decide_action_type()` /
  `_estimate_collection_likelihood()` — derive the structured output fields

Each Opportunity now carries structured fields:

- `category` — `overdue_receivable` (default) or `public_sector_receivable`
  (when the customer segment is public-sector) — `credit_risk` is reserved for
  a later phase
- `recommended_action` — `{action_type, owner_role, owner_name}` where
  `action_type ∈ {dunning, collections_escalation, payment_plan,
  dispute_resolution, credit_review}` (Phase 16 deterministically selects
  `dunning`/`collections_escalation`; the dispute/credit/payment-plan branches
  light up in later phases) and `owner_role` defaults to `ar_lead`
- `impact_currency` (default `GBP`), `time_to_realise_days` (30 for overdue,
  90 for public-sector), and `collection_likelihood` (placeholder derived from
  contract backing until payment-history lands)

Each cluster is scored independently and, when it requires approval, gets its
own human-review queue item. The run output gains an `opportunities[]` array
(one entry per cluster, each with its own `confidence_score_id`, evidence
subset and optional `queue_id`); the top-level `opportunity_id` /
`queue_id` / `confidence_score_id` mirror the highest-impact cluster for
backward compatibility.

Schema additions (idempotent, additive — re-apply `sql/opportunity_store.sql`):

```sql
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS category VARCHAR(64);
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS customer_id VARCHAR(128);
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS impact_currency VARCHAR(8) NOT NULL DEFAULT 'GBP';
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS time_to_realise_days INTEGER;
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS collection_likelihood NUMERIC(5, 4);
ALTER TABLE agent_opportunity ADD COLUMN IF NOT EXISTS recommended_action JSONB;
```

The `write_opportunity` tool accepts these fields on the `opportunity` object
(its input schema already allows additional properties) and persists them; the
tool's output contract is unchanged.

### Phase 17 — Payment history + behavioural ranking

Phase 16 ranked clusters purely by outstanding balance and used a placeholder
`collection_likelihood`. Phase 17 brings **prior payment behaviour** into the
loop via a new read tool and uses it for ranking, likelihood and confidence.

New tool **`read_ar_payments`** (`role:agent.ar.read`, active) summarises
`payment_ar` per customer, joining `invoice_ar` on `invoice_number` for due
dates:

- `avg_days_late` — mean `payment_date - due_date` (negative = pays early)
- `on_time_rate` — share of matched payments on/before the due date
- `payments_count`, `total_paid_gbp`, `last_payment_date`,
  `matched_invoice_count`

It returns the standard `{records, metadata}` read-tool shape and degrades to an
empty result set when `payment_ar`/`invoice_ar` are unavailable, so behaviour is
strictly optional enrichment.

How the receivables agent uses it (`cfo_agent/agent/agents/receivables.py`):

- **Ranking** — `_cluster_priority()` re-weights impact by behavioural risk:
  `priority = outstanding * (1 + 0.5 * risk)`, where `risk ∈ [0, 1]` rises with
  lateness and missed due dates (`_behaviour_risk()`). A chronically-late
  mid-size customer can now outrank a larger, reliably-paying one — matching the
  spec's "ranks by impact, dispute count, prior payment behaviour and credit
  signal." With no history, `risk = 0` and ranking is impact-only (Phase 16
  behaviour preserved).
- **Collection likelihood** — `_estimate_collection_likelihood()` starts neutral
  at 0.5, adjusts for on-time rate and lateness, and adds a small contract-
  backing uplift.
- **Confidence features** — per-customer `customer_on_time_rate`,
  `customer_avg_days_late` and `customer_payments_count` are recorded on the
  score for calibration/observability.

Each emitted opportunity also surfaces `avg_days_late` and `on_time_rate`. No new
schema (uses the existing `payment_ar` feed); just register the updated tool
registry (`sql/tool_registry.sql`) so `read_ar_payments` is available.

### Phase 18 — Dispute log + dispute-aware routing

An overdue invoice that is actively disputed should not be dunned or escalated —
you resolve the dispute first. Phase 18 wires the **`dispute`** case log into the
receivables Reason phase so disputed customers are routed to a dedicated
`dispute_resolution` action (spec edge case: *"Active dispute → route as
dispute-resolution, not pure collections"*).

New tool **`read_ar_disputes`** (`role:agent.ar.read`, active) summarises open
disputes per customer by joining `dispute` (status `'open'`) to `invoice_ar`:

- `open_dispute_count` — number of open dispute cases
- `disputed_outstanding_gbp` — open balance on the disputed invoices
- `latest_opened_at`, `reasons` — distinct dispute reasons

It returns the standard `{records, metadata}` shape, applies the same temporal
isolation as the other AR reads (`created_at <= as_of`, so back-dated runs cannot
see future disputes), and degrades to an empty result set when the `dispute`
table is unavailable — dispute awareness is strictly optional enrichment. Load it
with `python -m cfo_agent.cli ingest-disputes disputes.csv`.

How the receivables agent uses it (`cfo_agent/agent/agents/receivables.py`):

- **Routing** — `_decide_action_type()` returns `dispute_resolution` whenever a
  cluster has an active dispute, taking precedence over both collections
  escalation and public-sector dunning. A cluster counts as disputed if the
  `dispute` log shows an open case **or** any invoice carries
  `status = 'disputed'` (`_cluster_has_active_dispute()`), so routing still works
  when the case log is empty but invoice status is set.
- **Ranking** — `_cluster_priority()` adds a `+0.5` uplift to disputed clusters
  so they surface for resolution alongside behavioural risk.
- **Recommendation + tags** — dispute-resolution opportunities are tagged
  `disputed` and the recommendation names the open dispute count and reasons.
- **Confidence features** — `open_dispute_count` is recorded on the score, and
  the run summary reports `open_dispute_customer_count`.

No new schema beyond the existing `dispute` table/feed; just register the updated
tool registry (`sql/tool_registry.sql`) so `read_ar_disputes` is available.

### Phase 19 — Credit signals + `credit_risk` opportunities

Phase 19 activates the last branch of the action/category taxonomy by wiring in
external credit signals: a customer whose credit is deteriorating is
re-categorised as `credit_risk` and routed to a `credit_review` action rather
than routine collection.

The `get_credit_signal` tool (`role:agent.external.read`) is promoted from
**stub to active** with a real handler. It reads the latest credit observation
per customer from the `credit_signal` feed, normalising both physical layouts
(the generic `signal_type`/`signal_score`/`signal_source`/`signal_date` model in
the current deployment, and the canonical `score_band`/`score`/`trend`/
`observed_at` model) to a single `{records, metadata}` shape:

- `score_band`, `score`, `trend` — latest observation per customer
- `deteriorating` — derived flag (trend `deteriorating`, or score below the
  credit-score floor of 50)

With a `customer_id` it returns that customer's latest signal; without one it
returns the latest per customer (so the agent can scan). It applies the same
temporal isolation as the other reads and degrades to an empty result set when
the table is unavailable. Load it with
`python -m cfo_agent.cli ingest-credit-signals credit_signals.csv`.

How the receivables agent uses it (`cfo_agent/agent/agents/receivables.py`):

- **Category + routing** — `_resolve_category()` returns `credit_risk` for a
  deteriorating customer (public sector still wins the category), and
  `_decide_action_type()` returns `credit_review`. Precedence is dispute →
  credit → balance, so an active dispute still routes to dispute resolution
  first.
- **Ranking** — `_cluster_priority()` adds a credit-risk uplift
  (`_credit_risk()` ∈ [0, 1], combining trend and a low-score signal), so a
  deteriorating customer ranks above a same-size healthy one.
- **Collection likelihood** — deteriorating credit applies a penalty in
  `_estimate_collection_likelihood()`.
- **Confidence features** — `customer_credit_score` and
  `customer_credit_deteriorating` are recorded on the score; the run summary
  reports `credit_signal_customer_count` and
  `deteriorating_credit_customer_count`. Each opportunity surfaces
  `credit_deteriorating`, `credit_score` and `credit_trend`.

The three per-customer enrichment records (payment behaviour, disputes, credit)
are bundled into a `ClusterEnrichment` value passed to `_process_cluster()`.

**Scope note:** credit signals enrich the customers surfaced by the run's
goal (segment + ageing window). A deteriorating customer with **no** overdue AR
in scope produces no cluster and so no opportunity — a standalone non-overdue
credit-risk stream (with its own exposure/evidence model) is a future
enhancement.

No new schema (uses the existing `credit_signal` feed); just register the updated
tool registry (`sql/tool_registry.sql`) so `get_credit_signal` is active.

### Phase 20 — Tiered approval routing

Phase 20 replaces the flat single-route approval queue with **impact-band routing**
so review tasks land with the right approver for the cluster's estimated cash impact.

The auto-approve gate is unchanged (`write_opportunity.resolve_opportunity_status`):
confidence ≥ `min_confidence_auto` (0.85) and impact below `min_impact_threshold`
(£25k, currency `GBP`) still auto-approve. When status is `pending_approval`, routing
uses `ApprovalPolicy.tier_routing_thresholds` on `estimated_cash_impact_gbp`:

| Impact (GBP) | Tier | Queue owner(s) |
|--------------|------|----------------|
| &lt; £100k | `ar_lead` | AR Lead |
| £100k – &lt; £500k | `controller` | Controller |
| ≥ £500k | `dual` | CFO **and** Controller (two queue rows) |

Implementation (`cfo_agent/agent/agents/receivables.py`):

- **`_resolve_approval_routing()`** — maps impact to tier + owner tuple.
- **`_queue_cluster_review()`** — calls `queue_action_for_human` once per owner;
  dual approval creates two `agent_action_queue` rows for the same
  `opportunity_id`. Queue payload includes `approval_tier`, `approval_owners`,
  and per-row `approval_owner`.
- **Run output** — each opportunity exposes `approval_tier`, `approval_owners`,
  and `queue_reviews[]`; top-level `queue_id` / `queue_status` remain the
  primary (first) review for backward compatibility.

Thresholds are configured on `ReceivablesAgent.approval_policy` via the universal
`ApprovalPolicy` in `cfo_agent/agent/contract.py` (`currency`, `min_impact_threshold`,
`tier_routing_thresholds`). Valid queue owners are listed in `TIERED_APPROVAL_OWNERS`
(`cfo_agent/tools/agent_roles.py`).

`ConfidenceFactorWeights` and `ConfidenceRollupWeights` enforce that configured
weights sum to 1.0 at validation time. `Trigger` uses a Pydantic discriminator on
``kind`` to avoid sequential union parsing.

### Phase 21 — Failure handling & staleness

Phase 21 adds resilience so receivables runs degrade predictably instead of failing
silently or returning bare `FAILED` statuses.

**Snapshot freshness**

- `SnapshotHydrator.estimate_snapshot_captured_at()` reads the latest `invoice_ar.created_at`
  visible at `as_of` and stores it on `AgentContext.snapshot_captured_at`.
- `compute_snapshot_lag_hours()` derives lag vs `context.as_of`; values above **24h**
  set `summary.data_stale` and add a `data-stale` tag on opportunities.
- Confidence scoring applies an extra `data_freshness` cap (`STALE_DATA_FRESHNESS_CAP = 0.5`)
  when lag exceeds 24h (`cfo_agent/confidence/scoring.py`).

**Tool retry**

- `ToolExecutor` wraps handler dispatch in `invoke_with_retry()` (`cfo_agent/tools/retry.py`):
  transient failures (`ToolTransientError`, `OperationalError`, connection/timeouts)
  retry up to 3 times with exponential backoff before surfacing `ToolExecutionError`.

**Diagnostic opportunities**

- Unrecoverable tool failures in the receivables pipeline emit a **diagnostic**
  opportunity (`category="diagnostic"`, `status="error"`) via `write_opportunity`
  with `force_status="error"` rather than aborting with an empty failed run.
- The `opportunity_status` enum gains `error` (`sql/opportunity_store.sql`).
- Run status remains `completed` with `summary.diagnostic=true` and the failed
  tool id recorded for operators.

### Phase 22 — Triggers, scheduler & SLA

Phase 22 turns declared receivables triggers into scheduled and event-driven
runs, and records SLA compliance on every persisted audit row.

**Cron scheduler**

- `RECEIVABLES_HOURLY_BUSINESS_CRON` (`0 8-18 * * 1-5`) — hourly pass during
  business hours (Mon–Fri).
- `RECEIVABLES_DAILY_OVERNIGHT_CRON` (`0 2 * * *`) — daily overnight full pass.
- `AgentScheduler.tick()` evaluates due cron triggers via `croniter` and dispatches
  runs through the same `AgentRuntime` path as `agent-run`.

**Event ingestion**

- `agent_event_inbox` table (`sql/agent_schedule.sql`) stores pending domain events.
- Supported types: `invoice.status_changed`, `payment.received`, `dispute.created`.
- `scheduler-tick` drains pending inbox rows (with `FOR UPDATE SKIP LOCKED`) and
  marks them processed after a successful run.

**Receivables triggers**

- `ReceivablesAgent.triggers` declares manual, both cron schedules, and the three
  supported event types (replacing the prior weekly stub).

**SLA tracking**

- Daily overnight pass budget: **30 minutes** (`DAILY_FULL_PASS_SLA_SECONDS`).
- Event-driven and hourly cron runs: **5 minutes** (`EVENT_RUN_SLA_SECONDS`).
- `agent_run` gains `trigger_kind`, `trigger_source`, `duration_ms`,
  `sla_target_seconds`, and `sla_breached` (applied by `apply_agent_run_schema`).

CLI:

```bash
# Enqueue a domain event
python -m cfo_agent.cli event-ingest \
  --event-type payment.received \
  --payload '{"invoice_id":"INV-001","amount_gbp":5000}'

# Evaluate cron triggers + drain pending events
python -m cfo_agent.cli scheduler-tick
```

### Phase 23 — Identity, RBAC & assignment directory

Phase 23 replaces static role strings with a people directory and enforces
data-access guardrails on read tools.

**Identity directory**

- ``sql/identity_directory.sql`` — ``user_id``, ``display_name``, ``role``,
  ``segment_scope``, ``can_view_sensitive``, ``agent_id``, ``granted_permissions``.
- ``seed_identity_directory()`` loads dev/test principals (S. Patel / AR Lead,
  J. Morgan / Controller, A. Chen / CFO, plus the receivables service account).

**Owner resolution**

- ``resolve_owner(role, segment)`` returns ``owner_role``, ``owner_name``, ``user_id``.
- Receivables opportunities populate ``recommended_action.owner_name`` and
  ``owner_user_id``; queue payloads include ``approval_owner_name``.

**RBAC on reads**

- ``ExecutionContext`` gains ``principal_id``, ``segment_scope``, ``can_view_sensitive``.
- ``read_ar_ledger``, ``read_ar_disputes``, and ``get_credit_signal`` apply
  ``apply_read_data_access()`` — segment filtering and sensitive-field redaction.

**Human review enforcement**

- ``complete_action_for_human`` validates ``resolved_by`` against the queue
  ``owner`` role when the directory is present.
- ``credit_review`` opportunities always require human approval (never auto-approved).

Apply schema and seed:

```bash
psql "$DATABASE_URL" -f sql/identity_directory.sql
python -c "
from sqlalchemy import create_engine
from cfo_agent.identity import apply_identity_directory_schema, seed_identity_directory
import config
engine = create_engine(config.DATABASE_URL, future=True)
apply_identity_directory_schema(engine)
seed_identity_directory(engine)
"
```

### Phase 24 — Working Capital Orchestrator (spec §11.1)

The orchestrator coordinates specialist agents over a shared snapshot without
direct agent-to-agent chaining. Domain agents run in parallel; outputs are
consolidated, deduplicated, ranked, governance-checked, and passed to the CFO
Narrative Agent for board-pack commentary.

**Roster**

| Agent | Role |
| --- | --- |
| `working-capital-orchestrator` | End-to-end coordination |
| `data-quality-agent` | Pre-analysis DQ gate (completeness / consistency / freshness / reconciliation / master match) |
| `receivables-agent` | AR acceleration (implemented) |
| `payables-agent`, `cash-forecast-agent` | Implemented specialists (Phase 25 / 29) |
| `billing-leakage-agent` | Implemented specialist — missed uplift + unbilled milestones (Phase 33) |
| `governance-audit-agent` | Policy checks and approval counts |
| `cfo-narrative-agent` | Executive summary synthesis |

**Flow**

1. Validate scope → run Data Quality Agent
2. If DQ passes threshold → run requested specialists in parallel
3. Consolidate opportunities → dedupe → rank by priority score
4. Run Governance & Audit → run CFO Narrative (when requested)
5. Persist signed parent + child runs with `parent_run_id`

Apply orchestration DDL (included in `apply_agent_run_schema`):

```bash
psql "$DATABASE_URL" -f sql/orchestration.sql
```

Run an orchestrated analysis:

```bash
python -m cfo_agent.cli orchestrator-run \
  --goal '{"run_id":"RUN-20260520-001","tenant_id":"tenant_001","requested_by":"cfo_user_001","analysis_scope":{"entities":["UK01","DE01"],"period_start":"2026-04-01","period_end":"2026-05-20","currency":"GBP"},"agents_requested":["receivables_agent","cfo_narrative_agent"],"materiality_threshold":25000,"approval_policy":"human_approval_required"}' \
  --as-of 2026-06-30T23:59:59Z
```

Child runs are queryable with `parent_run_id` on `agent_run`. Consolidated
opportunities appear in the orchestrator output under `opportunities`.

**Validate orchestrator E2E + dashboard (smoke check)**

Runs a fresh orchestrator dispatch (receivables + payables + billing leakage + cash forecast) and
verifies `/api/v1/dashboard/agent-workspace` resolves all four specialist cards
to `data_source: live` with persisted `run_id`s:

```bash
python -m cfo_agent.cli validate-agent-workspace --run-orchestrator
```

To validate an existing parent run only:

```bash
python -m cfo_agent.cli validate-agent-workspace --parent-run-id RUN-ORCH-29D-001
```

### Phase 29 — Cash Forecast Agent

Deterministic **13-week treasury roll-forward** with liquidity shortfall detection.
Design reference: [`docs/cash-forecast-agent-design-v1.md`](docs/cash-forecast-agent-design-v1.md).

**Phases delivered**

| Track | Scope |
| --- | --- |
| 29a | `read_payroll_calendar`, `read_tax_calendar`, hydrator loaders |
| 29b | `cash-forecast-agent`, CLI `cash-forecast-run`, `output.forecast` cross-agent block |
| 29c | Daily cron (`0 6 * * 1-5` Europe/London), SLA 600s, `bank.balance.updated` events, ageing-bucket AR rates |
| 29d | Dashboard catalog inputs, CFO narrative liquidity clause, orchestrator E2E |
| 30a–30e | Treasury overrides, forecast snapshot, opportunity pool overlay, ops/degraded UX, variance calibration |
| 31 | Entity-scoped AR/AP reads, orchestrator £5m default buffer, event materiality filter, dashboard degraded banner |
| 32 | Cash forecast daily cron evaluated in `Europe/London` (`CronTrigger.timezone`) |
| 33a | Billing Leakage Agent skeleton — inputs, tools, registry, CLI `billing-leakage-run` |
| 33b | `read_invoices` handler — schema-adaptive invoice + rate-card query |
| 33c | Missed CPI uplift detection — grouped `missed_uplift` opportunities, evidence + approval routing |
| 33d | Unbilled milestone detection — `completed_not_invoiced` grouped by customer/contract into `unbilled_revenue` opportunities |
| 33e | Scheduler — `0 7 * * 1-5` Europe/London daily cron; `contract.updated`, `rate_card.updated`, `invoice.billing_updated` events; SLA 45 min / 10 min |
| 33f | Orchestrator default roster + dashboard E2E — `billing_leakage_agent` in `IMPLEMENTED_SPECIALIST_IDS`, workspace validation |
| 33g | Rate-card variance — `invoice_ar_line` input, line-level `read_invoices`, `billing_leakage` opportunities with `rate_card_correction` |

**Run standalone**

```bash
python -m cfo_agent.cli cash-forecast-run \
  --as-of 2026-06-30T23:59:59Z
```

**Run with receivables + payables + cash forecast**

```bash
python -m cfo_agent.cli orchestrator-run \
  --goal '{"run_id":"RUN-CF-001","tenant_id":"tenant_001","requested_by":"cfo_user_001","analysis_scope":{"segment":"Enterprise","entities":["Enterprise"],"period_start":"2026-04-01","period_end":"2026-06-30","currency":"GBP"},"agents_requested":["receivables_agent","payables_agent","billing_leakage_agent","cash_forecast_agent","cfo_narrative_agent"],"materiality_threshold":0,"approval_policy":"human_approval_required"}' \
  --as-of 2026-06-30T23:59:59Z
```

Child `cash-forecast-agent` runs expose `output.forecast` (week roll-forward, pressure weeks,
`liquidity_pressure_score`) for downstream Payables Phase 28 urgency weighting.

### Phase 33 — Billing Leakage Agent

Compares contracts, pricing rules, invoices and milestone records to detect underbilling.
Design reference: [`docs/billing-leakage-agent-design-v1.md`](docs/billing-leakage-agent-design-v1.md).

**Phase 33a delivered:** agent skeleton, hydrator inputs (`contract`, `contract_pricing_rule`,
`unbilled_milestone`), registry, CLI, `commercial_finance` identity principal.

**Phase 33b delivered:** `read_invoices` handler (invoice ledger + optional contract/rate-card
linkage); agent run drills `read_invoices` and reports `drilled_invoice_count`.

**Phase 33c delivered:** missed CPI uplift detection — contracts with `uplift_applied=false`
and overdue `last_uplift_due_date` are grouped by root cause into `missed_uplift` opportunities
with `billing_rule_correction` actions, evidence subgraphs, and commercial-finance approval
routing (< £100k → `commercial_finance`; £100k–£500k → `controller`; > £500k → dual CFO +
controller).

**Phase 33d delivered:** unbilled milestone detection — `completed_not_invoiced` milestones
grouped by customer and contract into `unbilled_revenue` opportunities with
`milestone_true_up` actions, evidence subgraphs, and the same commercial-finance
approval routing as 33c.

**Phase 33e delivered:** scheduler integration — weekday `07:00 Europe/London` daily cron
(`BILLING_LEAKAGE_DAILY_CRON`), domain events (`contract.updated`, `rate_card.updated`,
`invoice.billing_updated`), SLA budgets of 45 minutes (daily) and 10 minutes (event), plus
CLI `billing-leakage-scheduler-tick`.

**Phase 33f delivered:** orchestrator integration — `billing_leakage_agent` joins the default
specialist roster (`IMPLEMENTED_SPECIALIST_IDS`), child goals propagate orchestrator
`materiality_threshold` as `min_impact_gbp`, consolidated opportunities include billing leakage
categories, and `validate-agent-workspace` / dashboard cards resolve billing leakage to
`data_source: live`.

**Phase 33g delivered:** rate-card variance detection — `invoice_ar_line` hydrator input,
`read_invoices` line drill-down (`include_lines`), grouped `billing_leakage` opportunities
when billed unit rates fall below `contract_pricing_rule` card rates, with
`rate_card_correction` actions and the same commercial-finance approval routing.

**Run standalone**

```bash
python -m cfo_agent.cli billing-leakage-run \
  --as-of 2026-06-30T23:59:59Z
```

**Run scheduled tick (cron + inbox events)**

```bash
python -m cfo_agent.cli billing-leakage-scheduler-tick \
  --as-of 2026-07-01T06:00:00Z
```

**Enqueue a billing change event**

```bash
python -m cfo_agent.cli event-ingest \
  --agent-id billing-leakage-agent \
  --event-type contract.updated \
  --payload '{"contract_id":"CON-503","party_id":"CUST-1108"}'
```

### Phase 28 — Payables cash-forecast cross-input

When payables runs under an orchestrator parent (or with `sibling_forecast` / `parent_run_id`
in the goal), it reads the cash-forecast `output.forecast` block and applies treasury urgency:

- `liquidity_pressure_score > 0.5` with payment-run overlap → confidence boost and earlier
  `time_to_realise_days`
- `max_shortfall_gbp` escalates `supplier_risk` when treasury is constrained
- Without sibling forecast, payables behaviour matches Phase 27 parity

Orchestrator dispatch runs **cash-forecast before payables** when both are requested so the
forecast envelope is available in the payables goal.

Inspect a run timeline (parent + child phases, parallel specialist overlap):

```bash
python -m cfo_agent.cli orchestrator-status --run-id RUN-DEMO-001
python -m cfo_agent.cli orchestrator-status --run-id RUN-DEMO-001 --json
```

It is backed by:

**`POST /api/v1/ingest/upload`** (multipart/form-data)

```bash
curl -X POST http://127.0.0.1:8000/api/v1/ingest/upload \
  -F "file_type=ar_invoices" \
  -F "file=@data/sample/ar_invoices.csv;type=text/csv"
```

- `file` — the CSV file
- `file_type` — `customers`, `suppliers`, `ar_invoices`, `ap_bills`,
  `ar_payments`, `ap_payments`, or `bank_balances`
  (see `GET /api/v1/ingest/upload/types`)
- `source_system` (optional), `dry_run` (optional)

CLI equivalents:

```bash
python -m cfo_agent.cli ingest-suppliers data/sample/suppliers.csv
python -m cfo_agent.cli ingest-bills ap_bills.csv
python -m cfo_agent.cli ingest-ar-payments ar_payments.csv
python -m cfo_agent.cli ingest-ap-payments ap_payments.csv
python -m cfo_agent.cli ingest-bank-balances bank_balances.csv

# Schema-driven feeds (load contracts before unbilled milestones)
python -m cfo_agent.cli ingest-contracts contracts.csv
python -m cfo_agent.cli ingest-disputes disputes.csv
python -m cfo_agent.cli ingest-payroll-calendar payroll_calendar.csv
python -m cfo_agent.cli ingest-tax-calendar tax_calendar.csv
python -m cfo_agent.cli ingest-crm-activities crm_activities.csv
python -m cfo_agent.cli ingest-credit-signals credit_signals.csv
python -m cfo_agent.cli ingest-unbilled-milestones unbilled_milestones.csv
python -m cfo_agent.cli ingest-contract-pricing-rules rate_cards.csv
python -m cfo_agent.cli ingest-manual-overrides manual_overrides.csv
```

Rows that fail (validation errors, or an invoice referencing a non-existent
customer) are reported per-row in `errors[]` with a `207` status; valid rows in
the same file are still committed.

**`POST /api/v1/ingest/customers`** — accepts a payload of master customer
records and upserts them into `customer_master`. Add `?dry_run=true` to
validate without writing.

```bash
curl -X POST http://127.0.0.1:8000/api/v1/ingest/customers \
  -H "Content-Type: application/json" \
  -d '{
        "source_system": "api",
        "records": [
          {"customer_id": "CUST-9001", "name": "Acme API Ltd",
           "segment": "Enterprise", "country": "GB",
           "credit_terms_days": 45, "credit_score": "A"}
        ]
      }'
```

Response:

```json
{"source_system":"api","received":1,"upserted":1,"rejected":0,"dry_run":false,"errors":[]}
```

- `200 OK` — every record ingested.
- `207 Multi-Status` — some records failed validation; see `errors[]` (other
  records still upserted).
- `422 Unprocessable Entity` — malformed payload (missing `customer_id`/`name`,
  empty `records`).
- `503 Service Unavailable` — database unreachable.

The endpoint reuses the same Transform/Load stages as the CSV path: a JSON
record and a CSV row are validated, cleaned, and upserted identically.

### Adding a new source

- **New file format / ERP**: add a `{canonical_field: source_column}` map in
  `cfo_agent/pipeline/adapters/presets.py`.
- **New transport** (API, queue, DB): subclass `SourceAdapter` and implement
  `_iter_raw`. The rest of the pipeline is unchanged.

### Tests

```bash
pytest
```

## Project layout

```
.
├── .env.example                  # Template for environment variables
├── requirements.txt              # Python dependencies
├── config.py                     # Loads/validates env vars (incl. DATABASE_URL)
├── main.py                       # Entry point
├── data/sample/                  # Sample Aged Debtors CSV
├── tests/                        # Pipeline tests
└── cfo_agent/
    ├── cli.py                    # `python -m cfo_agent.cli`
    ├── agent/                    # Universal agent contract
    ├── tools/                    # Tool registry (catalogue + migration)
    ├── api/                      # FastAPI app (`python -m cfo_agent.api`)
    └── pipeline/
        ├── adapters/             # Extract: base + CSV + REST API + in-memory + presets
        ├── transform/            # Transform: cleaning, currency, validation
        ├── load/                 # Load: SQLAlchemy schema + Postgres loaders
        └── runner.py             # Orchestrator (Extract -> Transform -> Load)
```
