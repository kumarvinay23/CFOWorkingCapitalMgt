"""Command-line entry point for the ingestion pipeline.

Examples
--------
Dry-run a Xero Aged Debtors CSV (validate + transform, no DB writes)::

    python -m cfo_agent.cli ingest-csv data/sample/aged_debtors_xero.csv \
        --preset xero --dry-run

Load it into PostgreSQL, creating tables first::

    python -m cfo_agent.cli ingest-csv data/sample/aged_debtors_xero.csv \
        --preset xero --create-tables
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime

import config
from cfo_agent.agent.agents.billing_leakage import (
    BILLING_LEAKAGE_AGENT_ID,
    BillingLeakageAgent,
)
from cfo_agent.agent.agents.contract_terms import ContractTermsAgent
from cfo_agent.agent.agents.cfo_narrative import (
    CfoNarrativeAgent,
    narrative_revision_token,
)
from cfo_agent.agent.agents.payables import (
    PAYABLES_AGENT_ID,
    PayablesAgent,
    PayablesGoal,
    cash_preservation_gbp,
)
from cfo_agent.agent.agents.receivables import (
    RECEIVABLES_AGENT_ID,
    RECEIVABLES_INPUTS,
    ReceivablesAgent,
)
from cfo_agent.agent.contract import ToolBinding
from cfo_agent.agent.factory import build_agent_runtime_from_url
from cfo_agent.pipeline.adapters.csv_adapter import CsvSourceAdapter
from cfo_agent.pipeline.feeds import FEEDS
from cfo_agent.pipeline.load.loader import GenericTableLoader
from cfo_agent.pipeline.adapters.presets import (
    AP_PAYMENT_PRESETS,
    AR_PAYMENT_PRESETS,
    BANK_BALANCE_PRESETS,
    BILL_PRESETS,
    CUSTOMER_PRESETS,
    INVOICE_PRESETS,
    PRESETS,
    SUPPLIER_PRESETS,
)
from cfo_agent.pipeline.load.loader import (
    PostgresLoader,
    ReflectiveApPaymentLoader,
    ReflectiveArPaymentLoader,
    ReflectiveBillLoader,
    ReflectiveCashBalanceLoader,
    ReflectiveCustomerLoader,
    ReflectiveInvoiceLoader,
    ReflectiveSupplierLoader,
)
from cfo_agent.pipeline.runner import (
    PipelineResult,
    run_ap_payment_pipeline,
    run_ar_payment_pipeline,
    run_bill_pipeline,
    run_cash_balance_pipeline,
    run_customer_pipeline,
    run_invoice_pipeline,
    run_pipeline,
    run_supplier_pipeline,
    run_table_pipeline,
)
from cfo_agent.pipeline.transform.currency import FxConverter
from cfo_agent.tools.agent_roles import (
    HUMAN_REVIEWER_AGENT_ID,
    HUMAN_REVIEWER_ROLES,
    granted_roles_for,
)
from cfo_agent.tools.contract import ExecutionContext, ToolInvocation
from cfo_agent.tools.expected import ACTIVE_TOOL_IDS
from cfo_agent.tools.factory import build_tool_executor_from_url
from cfo_agent.scheduler.dispatch import AgentScheduler
from cfo_agent.scheduler.events import ingest_event
from cfo_agent.orchestration.status import (
    format_orchestrator_timeline,
    load_orchestrator_timeline,
    timeline_to_dict,
)

# name -> (help, presets, default_table, loader_cls, runner)
ENTITY_COMMANDS = {
    "ingest-customers": (
        "Ingest a customer-master CSV into customer_master.",
        CUSTOMER_PRESETS,
        "customer_master",
        ReflectiveCustomerLoader,
        run_customer_pipeline,
    ),
    "ingest-suppliers": (
        "Ingest a supplier-master CSV into supplier_master.",
        SUPPLIER_PRESETS,
        "supplier_master",
        ReflectiveSupplierLoader,
        run_supplier_pipeline,
    ),
    "ingest-invoices": (
        "Ingest an AR invoices CSV into invoice_ar.",
        INVOICE_PRESETS,
        "invoice_ar",
        ReflectiveInvoiceLoader,
        run_invoice_pipeline,
    ),
    "ingest-bills": (
        "Ingest an AP bills CSV into bill_ap.",
        BILL_PRESETS,
        "bill_ap",
        ReflectiveBillLoader,
        run_bill_pipeline,
    ),
    "ingest-ar-payments": (
        "Ingest an AR payments CSV into payment_ar.",
        AR_PAYMENT_PRESETS,
        "payment_ar",
        ReflectiveArPaymentLoader,
        run_ar_payment_pipeline,
    ),
    "ingest-ap-payments": (
        "Ingest an AP payments CSV into payment_ap.",
        AP_PAYMENT_PRESETS,
        "payment_ap",
        ReflectiveApPaymentLoader,
        run_ap_payment_pipeline,
    ),
    "ingest-bank-balances": (
        "Ingest a bank balances CSV into cash_balance.",
        BANK_BALANCE_PRESETS,
        "cash_balance",
        ReflectiveCashBalanceLoader,
        run_cash_balance_pipeline,
    ),
}


# Subcommand -> feed_key for connector-layer referential integrity checks.
ENTITY_FEED_KEYS: dict[str, str] = {
    "ingest-invoices": "ar_invoices",
    "ingest-bills": "ap_bills",
    "ingest-ar-payments": "ar_payments",
    "ingest-ap-payments": "ap_payments",
}


def _print_result(result: PipelineResult) -> None:
    print(result.summary())
    for err in result.errors[:20]:
        ref = f" ({err.row_ref})" if err.row_ref else ""
        print(f"  [row {err.index}{ref}] {err.message}")
    if len(result.errors) > 20:
        print(f"  ... and {len(result.errors) - 20} more")


def _ingest_csv(args: argparse.Namespace) -> int:
    field_map = PRESETS[args.preset]
    adapter = CsvSourceAdapter(
        path=args.path,
        source_system=args.preset,
        field_map=field_map,
        skiprows=args.skiprows,
    )
    fx = FxConverter(base_currency=args.base_currency)

    loader = None
    if not args.dry_run:
        loader = PostgresLoader.from_url(args.database_url, echo=args.echo)
        if args.create_tables:
            loader.create_tables()

    result = run_pipeline(adapter, fx=fx, loader=loader, dry_run=args.dry_run)
    _print_result(result)
    return 0 if result.ok else 1


def _ingest_entity(args: argparse.Namespace) -> int:
    _, presets, _, loader_cls, runner = ENTITY_COMMANDS[args.command]
    adapter = CsvSourceAdapter(
        path=args.path,
        source_system=args.source_system,
        field_map=presets[args.preset],
        skiprows=args.skiprows,
    )

    loader = loader_cls.from_url(
        args.database_url, table_name=args.table, echo=args.echo
    )

    result = runner(
        adapter,
        loader=loader,
        dry_run=args.dry_run,
        feed_key=ENTITY_FEED_KEYS.get(args.command),
    )
    _print_result(result)
    return 0 if result.ok else 1


def _ingest_feed(args: argparse.Namespace) -> int:
    spec = FEEDS[args.feed_key]
    adapter = CsvSourceAdapter(
        path=args.path,
        source_system=args.source_system,
        field_map=spec.field_map,
        skiprows=args.skiprows,
    )

    # Generic feeds validate by coercing against the reflected schema, so a
    # loader is built even for dry-run (the run is rolled back instead).
    loader = GenericTableLoader.from_url(
        args.database_url,
        table_name=args.table,
        insert_only=spec.insert_only,
        conflict_keys=spec.conflict_keys,
        echo=args.echo,
    )

    result = run_table_pipeline(
        adapter, loader=loader, dry_run=args.dry_run, feed_key=args.feed_key
    )
    _print_result(result)
    return 0 if result.ok else 1


def _complete_action(args: argparse.Namespace) -> int:
    try:
        executor = build_tool_executor_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    ctx = ExecutionContext(
        run_id=args.run_id,
        agent_id=HUMAN_REVIEWER_AGENT_ID,
        granted_roles=HUMAN_REVIEWER_ROLES,
        as_of=datetime.now(UTC),
        snapshot_id="cli-human-review",
    )
    bindings = (ToolBinding(tool_id="complete_action_for_human"),)
    try:
        result = executor.invoke(
            ToolInvocation(
                tool_id="complete_action_for_human",
                input={
                    "queue_id": args.queue_id,
                    "resolution": args.resolution,
                    **(
                        {"resolution_note": args.resolution_note}
                        if args.resolution_note
                        else {}
                    ),
                    **(
                        {"resolved_by": args.resolved_by}
                        if args.resolved_by
                        else {}
                    ),
                },
            ),
            ctx,
            bindings,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(result.model_dump(), indent=2, default=str))
    return 0


def _tool_invoke(args: argparse.Namespace) -> int:
    try:
        input_payload = json.loads(args.input)
    except json.JSONDecodeError as exc:
        print(f"Invalid --input JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(input_payload, dict):
        print("--input must be a JSON object", file=sys.stderr)
        return 1

    try:
        executor = build_tool_executor_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    bindings = tuple(
        ToolBinding(tool_id=tool_id) for tool_id in ACTIVE_TOOL_IDS
    )
    ctx = ExecutionContext(
        run_id=args.run_id,
        agent_id=args.agent_id,
        granted_roles=granted_roles_for(args.agent_id),
        as_of=datetime.now(UTC),
        snapshot_id="cli",
    )
    try:
        result = executor.invoke(
            ToolInvocation(tool_id=args.tool_id, input=input_payload),
            ctx,
            bindings,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(result.model_dump(), indent=2, default=str))
    return 0


def _parse_as_of(raw: str | None) -> datetime:
    if raw is None:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("as_of must be timezone-aware (e.g. UTC)")
    return parsed


def _snapshot_hydrate(args: argparse.Namespace) -> int:
    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.agent_id != RECEIVABLES_AGENT_ID:
        print(
            f"Unsupported agent-id {args.agent_id!r}; only {RECEIVABLES_AGENT_ID!r} is wired.",
            file=sys.stderr,
        )
        return 1

    context = runtime.hydrate_inputs(
        list(RECEIVABLES_INPUTS),
        run_id=args.run_id,
        agent_id=args.agent_id,
        snapshot_id=args.snapshot_id,
        as_of=as_of,
    )
    payload = {
        "run_id": context.run_id,
        "agent_id": context.agent_id,
        "snapshot_id": context.snapshot_id,
        "as_of": context.as_of.isoformat(),
        "record_counts": {
            key: len(rows) for key, rows in context.data.items() if isinstance(rows, list)
        },
        "data": context.data,
    }
    print(json.dumps(payload, indent=2, default=str))
    return 0


def _agent_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_receivables(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    return 0 if run.status == "completed" else 1


def _payables_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_payables(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _cash_forecast_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_cash_forecast(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _billing_leakage_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_billing_leakage(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _scenario_simulate(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_scenario_simulation(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _cfo_narrative_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1

    run_id = args.run_id or f"run-narrative-{uuid.uuid4().hex[:12]}"
    goal["revision_token"] = narrative_revision_token(run_id)
    try:
        runtime = build_agent_runtime_from_url(args.database_url)
        run = runtime.run_cfo_narrative(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _cfo_narrative_scheduler_tick(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit
    try:
        moment = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1
    try:
        runtime = build_agent_runtime_from_url(args.database_url)
        results = AgentScheduler(runtime).tick(
            CfoNarrativeAgent(),
            goal=goal,
            moment=moment,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(
        json.dumps(
            [
                {
                    "run_id": item.run_id,
                    "trigger_kind": item.trigger_kind,
                    "trigger_source": item.trigger_source,
                    "status": item.status,
                    "duration_ms": item.duration_ms,
                    "sla_target_seconds": item.sla_target_seconds,
                    "sla_breached": item.sla_breached,
                    "event_id": item.event_id,
                }
                for item in results
            ],
            indent=2,
            default=str,
        )
    )
    return 0


def _contract_terms_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        goal = json.loads(args.goal)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_contract_terms(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status in {"completed", "needs_approval"}:
        return 0
    return 1


def _billing_leakage_scheduler_tick(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        moment = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    scheduler = AgentScheduler(runtime)
    try:
        results = scheduler.tick(
            BillingLeakageAgent(),
            goal=goal,
            moment=moment,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    payload = [
        {
            "run_id": item.run_id,
            "trigger_kind": item.trigger_kind,
            "trigger_source": item.trigger_source,
            "status": item.status,
            "duration_ms": item.duration_ms,
            "sla_target_seconds": item.sla_target_seconds,
            "sla_breached": item.sla_breached,
            "event_id": item.event_id,
        }
        for item in results
    ]
    print(json.dumps(payload, indent=2, default=str))
    return 0


def _contract_terms_scheduler_tick(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        moment = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    scheduler = AgentScheduler(runtime)
    try:
        results = scheduler.tick(
            ContractTermsAgent(),
            goal=goal,
            moment=moment,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    payload = [
        {
            "run_id": item.run_id,
            "trigger_kind": item.trigger_kind,
            "trigger_source": item.trigger_source,
            "status": item.status,
            "duration_ms": item.duration_ms,
            "sla_target_seconds": item.sla_target_seconds,
            "sla_breached": item.sla_breached,
            "event_id": item.event_id,
        }
        for item in results
    ]
    print(json.dumps(payload, indent=2, default=str))
    return 0


_DEFAULT_ORCHESTRATOR_GOAL = (
    '{"run_id": "RUN-20260520-001", "tenant_id": "tenant_001", '
    '"requested_by": "cfo_user_001", '
    '"analysis_scope": {"entities": ["UK01","DE01"], '
    '"period_start": "2026-04-01", "period_end": "2026-05-20", "currency": "GBP"}, '
    '"agents_requested": ["data_quality_agent","receivables_agent","payables_agent",'
    '"billing_leakage_agent","cash_forecast_agent","cfo_narrative_agent"], '
    '"materiality_threshold": 25000, "approval_policy": "human_approval_required"}'
)


def _orchestrator_run(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        run = runtime.run_orchestrator(
            goal,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(run.model_dump(), indent=2, default=str))
    if run.status.value in {"completed", "needs_approval"}:
        return 0
    return 1


_DEFAULT_VALIDATION_ORCHESTRATOR_GOAL = (
    '{"tenant_id": "tenant_001", "requested_by": "cfo_user_001", '
    '"analysis_scope": {"entities": ["Enterprise"], "segment": "Enterprise", '
    '"period_start": "2026-04-01", "period_end": "2026-06-30", "currency": "GBP"}, '
    '"agents_requested": ["receivables_agent","payables_agent","billing_leakage_agent",'
    '"cash_forecast_agent","cfo_narrative_agent"], "materiality_threshold": 0, '
    '"approval_policy": "human_approval_required"}'
)


def _validate_agent_workspace(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    parent_run_id = args.parent_run_id

    if args.run_orchestrator:
        try:
            as_of = _parse_as_of(args.as_of)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        goal = _parse_goal_json(args.goal or _DEFAULT_VALIDATION_ORCHESTRATOR_GOAL)
        if goal is None:
            return 1

        try:
            runtime = build_agent_runtime_from_url(args.database_url)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        try:
            run = runtime.run_orchestrator(
                goal,
                as_of=as_of,
                snapshot_id=args.snapshot_id,
                run_id=args.run_id,
            )
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1

        if run.status.value not in {"completed", "needs_approval"}:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "issues": [f"orchestrator status={run.status.value}"],
                        "orchestrator_run_id": run.run_id,
                    },
                    indent=2,
                )
            )
            return 1

        parent_run_id = run.run_id

    from cfo_agent.validation.workspace import validate_agent_workspace

    report = validate_agent_workspace(parent_run_id=parent_run_id)
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


def _orchestrator_status(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    if not args.run_id:
        print("--run-id is required", file=sys.stderr)
        return 1

    try:
        engine = create_engine(args.database_url, future=True)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    timeline = load_orchestrator_timeline(engine, parent_run_id=args.run_id)
    if args.json:
        print(json.dumps(timeline_to_dict(timeline), indent=2, default=str))
    else:
        print(format_orchestrator_timeline(timeline))
    return 0 if timeline.found else 1


_DEFAULT_RECEIVABLES_GOAL = (
    '{"segment": "Enterprise", "ageing_bucket": "90+", '
    '"min_outstanding_gbp": 10000, "status": "open"}'
)
_DEFAULT_PAYABLES_GOAL = (
    '{"segment": "Procurement", "lookback_days": 90, '
    '"min_days_early": 1, "min_payment_impact_gbp": 0}'
)
_DEFAULT_CASH_FORECAST_GOAL = (
    '{"segment": "Treasury", "currency": "GBP", "forecast_horizon_weeks": 13, '
    '"minimum_cash_buffer_gbp": 1500000, "min_shortfall_gbp": 0}'
)
_DEFAULT_BILLING_LEAKAGE_GOAL = (
    '{"segment": "Commercial", "currency": "GBP", "min_impact_gbp": 0}'
)
_DEFAULT_CONTRACT_TERMS_GOAL = (
    '{"segment": "Commercial", "currency": "GBP", "min_impact_gbp": 0}'
)
_DEFAULT_SCENARIO_SIMULATE_GOAL = (
    '{"scenario_name": "Management Case", "currency": "GBP", '
    '"levers": {"dso_reduction_days": 3, "dpo_optimisation_days": 4, '
    '"overdue_ar_recovery_percentage": 0.35, '
    '"billing_leakage_recovery_percentage": 0.60, '
    '"unbilled_revenue_invoice_percentage": 0.70, '
    '"early_payment_stop_percentage": 0.50, "time_horizon_days": 45}}'
)
_DEFAULT_CFO_NARRATIVE_GOAL = (
    '{"currency": "GBP", "audience": "board", "tone": "executive_concise"}'
)


def _parse_goal_json(raw: str) -> dict | None:
    try:
        goal = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"Invalid --goal JSON: {exc}", file=sys.stderr)
        return None
    if not isinstance(goal, dict):
        print("--goal must be a JSON object", file=sys.stderr)
        return None
    return goal


def _ensure_agent_run_signing_config() -> int | None:
    """Return an exit code when signing is misconfigured, else None."""
    if config.AGENT_RUN_SIGNING_KEY or config.ALLOW_DEV_AGENT_RUN_SIGNING:
        return None
    print(
        "Agent run signing is not configured. Set AGENT_RUN_SIGNING_KEY in .env, "
        "or for local development either omit APP_ENV=production or set "
        "ALLOW_DEV_AGENT_RUN_SIGNING=true (see .env.example).",
        file=sys.stderr,
    )
    return 1


def _scheduler_tick(args: argparse.Namespace) -> int:
    signing_exit = _ensure_agent_run_signing_config()
    if signing_exit is not None:
        return signing_exit

    try:
        moment = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    goal = _parse_goal_json(args.goal)
    if goal is None:
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    scheduler = AgentScheduler(runtime)
    try:
        results = scheduler.tick(
            ReceivablesAgent(),
            goal=goal,
            moment=moment,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    payload = [
        {
            "run_id": item.run_id,
            "trigger_kind": item.trigger_kind,
            "trigger_source": item.trigger_source,
            "status": item.status,
            "duration_ms": item.duration_ms,
            "sla_target_seconds": item.sla_target_seconds,
            "sla_breached": item.sla_breached,
            "event_id": item.event_id,
        }
        for item in results
    ]
    print(json.dumps(payload, indent=2, default=str))
    return 0


def _event_ingest(args: argparse.Namespace) -> int:
    payload: dict = {}
    if args.payload:
        try:
            parsed = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            print(f"Invalid --payload JSON: {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed, dict):
            print("--payload must be a JSON object", file=sys.stderr)
            return 1
        payload = parsed

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        result = ingest_event(
            runtime.engine,
            agent_id=args.agent_id,
            event_type=args.event_type,
            payload=payload,
            event_id=args.event_id,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, default=str))
    return 0


def _agent_hybrid_demo(args: argparse.Namespace) -> int:
    try:
        as_of = _parse_as_of(args.as_of)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        runtime = build_agent_runtime_from_url(args.database_url)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        result = runtime.run_receivables_hybrid_demo(
            customer_id=args.customer_id,
            ageing_bucket=args.ageing_bucket,
            as_of=as_of,
            snapshot_id=args.snapshot_id,
            run_id=args.run_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    payload = {
        "run_id": result.run_id,
        "agent_id": result.agent_id,
        "snapshot_id": result.snapshot_id,
        "as_of": result.as_of.isoformat(),
        "snapshot_counts": result.snapshot_counts,
        "drill_down_narrower": result.drill_down_narrower,
        "tool_result": result.tool_result.model_dump(),
    }
    print(json.dumps(payload, indent=2, default=str))
    return 0


def _governance_check(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    from cfo_agent.governance.gate import check_action
    from cfo_agent.governance.migrate import apply_governance_audit_schema
    from cfo_agent.governance.models import decision_to_dict

    try:
        engine = create_engine(args.database_url, future=True)
        apply_governance_audit_schema(engine)
        decision = check_action(
            engine,
            action_requested=args.action,
            actor=args.actor,
            customer=args.customer,
            channel=args.channel,
            supplier=args.supplier,
            amount_gbp=args.amount_gbp,
            segment=args.segment,
            persist_audit=not args.no_persist,
            queue_approvals=bool(args.queue_approvals),
            enforce_permissions=bool(args.enforce_permissions),
            erp_writeback_enabled=args.erp_writeback_enabled,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(decision_to_dict(decision), indent=2, default=str))
    return 0


def _governance_report(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    from cfo_agent.governance.migrate import apply_governance_audit_schema
    from cfo_agent.governance.report import (
        build_compliance_report,
        compliance_report_to_csv,
        report_to_dict,
    )

    try:
        engine = create_engine(args.database_url, future=True)
        apply_governance_audit_schema(engine)
        report = build_compliance_report(
            engine,
            period_start=args.period_start,
            period_end=args.period_end,
            tenant_id=args.tenant_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.format == "csv":
        print(compliance_report_to_csv(report), end="")
    else:
        print(json.dumps(report_to_dict(report), indent=2, default=str))
    return 0


def _workflow_transition(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    from cfo_agent.evidence.migrate import apply_evidence_store_schema
    from cfo_agent.governance.migrate import apply_governance_audit_schema
    from cfo_agent.opportunity.migrate import apply_opportunity_store_schema
    from cfo_agent.workflow.machine import (
        WorkflowTransitionError,
        seed_opportunity,
        transition,
    )

    try:
        engine = create_engine(args.database_url, future=True)
        apply_evidence_store_schema(engine)
        apply_opportunity_store_schema(engine)
        apply_governance_audit_schema(engine)

        if args.seed:
            view = seed_opportunity(
                engine,
                title=args.title or "CLI seeded working-capital opportunity",
                recommendation=args.recommendation
                or "Review and execute recommended cash action",
                actor_id=args.actor,
                actor_type=args.actor_type,
                estimated_cash_impact_gbp=args.amount_gbp,
                confidence=args.confidence,
                segment=args.segment,
                owner_role=args.owner_role,
                tenant_id=args.tenant_id,
            )
            print(json.dumps(view.model_dump(mode="json"), indent=2, default=str))
            return 0

        if not args.opportunity_id or not args.action:
            print(
                "workflow-transition requires --opportunity-id and --action "
                "(or --seed).",
                file=sys.stderr,
            )
            return 2

        view = transition(
            engine,
            opportunity_id=args.opportunity_id,
            action=args.action,
            actor_id=args.actor,
            actor_type=args.actor_type,
            reason=args.reason,
            enforce_governance=not args.no_governance,
            persist_governance_audit=not args.no_persist,
        )
    except WorkflowTransitionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(view.model_dump(mode="json"), indent=2, default=str))
    return 0


def _workflow_sla_tick(args: argparse.Namespace) -> int:
    """Poll opportunity SLA timers: 50%/80% warnings + breach notifications."""
    from sqlalchemy import create_engine

    from cfo_agent.opportunity.migrate import apply_opportunity_store_schema
    from cfo_agent.workflow.sla import poll_workflow_sla

    try:
        moment = _parse_as_of(args.as_of) if args.as_of else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        engine = create_engine(args.database_url, future=True)
        apply_opportunity_store_schema(engine)
        result = poll_workflow_sla(
            engine,
            now=moment,
            tenant_id=args.tenant_id or None,
            limit=args.limit,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(result.as_dict(), indent=2, default=str))
    return 0


def _workflow_demo(args: argparse.Namespace) -> int:
    """Seed New and walk open→submit→approve→start→complete (mock 7/8)."""
    from sqlalchemy import create_engine

    from cfo_agent.evidence.migrate import apply_evidence_store_schema
    from cfo_agent.governance.migrate import apply_governance_audit_schema
    from cfo_agent.opportunity.migrate import apply_opportunity_store_schema
    from cfo_agent.workflow.machine import WorkflowTransitionError, seed_opportunity, transition

    try:
        engine = create_engine(args.database_url, future=True)
        apply_evidence_store_schema(engine)
        apply_opportunity_store_schema(engine)
        apply_governance_audit_schema(engine)

        view = seed_opportunity(
            engine,
            title=args.title or "Workflow demo — overdue receivables sprint",
            recommendation="Launch collections on top overdue accounts",
            actor_id="working-capital-orchestrator",
            actor_type="system",
            estimated_cash_impact_gbp=args.amount_gbp or 1_100_000.0,
            confidence=0.9,
            segment=args.segment or "Enterprise",
            owner_role="ar_lead",
            owner_name="S. Patel",
            tenant_id=args.tenant_id,
        )
        steps = [
            ("open", args.owner or "usr-ar-lead-001", None),
            ("submit_for_approval", args.owner or "usr-ar-lead-001", None),
            ("approve", args.approver or "usr-cfo-001", None),
            ("start_execution", args.owner or "usr-ar-lead-001", None),
            ("complete_execution", args.owner or "usr-ar-lead-001", None),
        ]
        history = [view.model_dump(mode="json")]
        for action, actor, reason in steps:
            view = transition(
                engine,
                opportunity_id=view.opportunity_id,
                action=action,
                actor_id=actor,
                reason=reason,
                enforce_governance=not args.no_governance,
            )
            history.append(view.model_dump(mode="json"))
    except WorkflowTransitionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps({"final": history[-1], "steps": history}, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cfo-agent")
    sub = parser.add_subparsers(dest="command", required=True)

    csv_cmd = sub.add_parser(
        "ingest-csv", help="Ingest an Aged Debtors CSV export."
    )
    csv_cmd.add_argument("path", help="Path to the CSV file.")
    csv_cmd.add_argument(
        "--preset",
        required=True,
        choices=sorted(PRESETS),
        help="Source system column mapping to use.",
    )
    csv_cmd.add_argument(
        "--skiprows", type=int, default=None, help="Header/banner rows to skip."
    )
    csv_cmd.add_argument(
        "--base-currency", default=config.BASE_CURRENCY, help="Currency to normalise to."
    )
    csv_cmd.add_argument(
        "--database-url", default=config.DATABASE_URL, help="SQLAlchemy database URL."
    )
    csv_cmd.add_argument(
        "--create-tables",
        action="store_true",
        help="Create canonical tables before loading.",
    )
    csv_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and transform without writing to the database.",
    )
    csv_cmd.add_argument("--echo", action="store_true", help="Echo SQL statements.")
    csv_cmd.set_defaults(func=_ingest_csv)

    for name, (help_text, presets, default_table, _, _) in ENTITY_COMMANDS.items():
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("path", help="Path to the CSV file.")
        cmd.add_argument(
            "--preset",
            default=next(iter(presets)),
            choices=sorted(presets),
            help="Column mapping to use.",
        )
        cmd.add_argument(
            "--source-system",
            default="internal",
            help="Label identifying where these records came from.",
        )
        cmd.add_argument(
            "--skiprows", type=int, default=None, help="Header/banner rows to skip."
        )
        cmd.add_argument(
            "--database-url", default=config.DATABASE_URL, help="SQLAlchemy database URL."
        )
        cmd.add_argument(
            "--table", default=default_table, help="Target table to upsert into."
        )
        cmd.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate without writing to the database.",
        )
        cmd.add_argument("--echo", action="store_true", help="Echo SQL statements.")
        cmd.set_defaults(func=_ingest_entity)

    for key, spec in FEEDS.items():
        cmd = sub.add_parser(
            f"ingest-{key.replace('_', '-')}",
            help=f"Ingest a CSV into {spec.table}.",
        )
        cmd.add_argument("path", help="Path to the CSV file.")
        cmd.add_argument(
            "--source-system",
            default=spec.source_system,
            help="Label identifying where these records came from.",
        )
        cmd.add_argument(
            "--skiprows", type=int, default=None, help="Header/banner rows to skip."
        )
        cmd.add_argument(
            "--database-url", default=config.DATABASE_URL, help="SQLAlchemy database URL."
        )
        cmd.add_argument(
            "--table", default=spec.table, help="Target table to load into."
        )
        cmd.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate within a rolled-back transaction (no writes).",
        )
        cmd.add_argument("--echo", action="store_true", help="Echo SQL statements.")
        cmd.set_defaults(func=_ingest_feed, feed_key=key)

    tool_cmd = sub.add_parser(
        "tool-invoke",
        help="Invoke a registry tool (read adapters) and print JSON output.",
    )
    tool_cmd.add_argument("tool_id", help="Tool id, e.g. read_ar_ledger")
    tool_cmd.add_argument(
        "--input",
        default="{}",
        help='JSON object of tool arguments (default "{}").',
    )
    tool_cmd.add_argument(
        "--agent-id",
        default="receivables-agent",
        help="Agent id for allow-list roles (default receivables-agent).",
    )
    tool_cmd.add_argument(
        "--run-id",
        default="cli-run",
        help="Run id recorded in tool_invocation_log.",
    )
    tool_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    tool_cmd.set_defaults(func=_tool_invoke)

    complete_cmd = sub.add_parser(
        "complete-action",
        help="Close a queued human review action (CFO/controller workflow).",
    )
    complete_cmd.add_argument(
        "queue_id",
        help="UUID of the queued action row to resolve.",
    )
    complete_cmd.add_argument(
        "--resolution",
        required=True,
        choices=["approve", "reject", "cancel"],
        help="Human resolution: approve, reject (supervisor veto), or cancel (abandon).",
    )
    complete_cmd.add_argument(
        "--resolution-note",
        default=None,
        help="Optional free-text note stored on the queue payload.",
    )
    complete_cmd.add_argument(
        "--resolved-by",
        default=None,
        help="Reviewer identity recorded on the payload (default: human-reviewer).",
    )
    complete_cmd.add_argument(
        "--run-id",
        default="cli-human-review",
        help="Run id recorded in tool_invocation_log.",
    )
    complete_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    complete_cmd.set_defaults(func=_complete_action)

    hydrate_cmd = sub.add_parser(
        "snapshot-hydrate",
        help="Hydrate coarse agent snapshot inputs and print JSON.",
    )
    hydrate_cmd.add_argument(
        "--agent-id",
        default=RECEIVABLES_AGENT_ID,
        help="Agent id whose inputs to hydrate (default receivables-agent).",
    )
    hydrate_cmd.add_argument(
        "--snapshot-id",
        default="cli-snapshot",
        help="Snapshot id recorded in hydrated context.",
    )
    hydrate_cmd.add_argument(
        "--run-id",
        default="cli-snapshot-hydrate",
        help="Run id recorded in hydrated context.",
    )
    hydrate_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    hydrate_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    hydrate_cmd.set_defaults(func=_snapshot_hydrate)

    agent_cmd = sub.add_parser(
        "agent-run",
        help="Run the deterministic receivables agent and print findings JSON.",
    )
    agent_cmd.add_argument(
        "--goal",
        default=_DEFAULT_RECEIVABLES_GOAL,
        help="JSON goal object (segment, ageing_bucket, min_outstanding_gbp, status).",
    )
    agent_cmd.add_argument(
        "--snapshot-id",
        default="cli-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    agent_cmd.add_argument(
        "--run-id",
        default="cli-agent-run",
        help="Run id recorded in tool_invocation_log.",
    )
    agent_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    agent_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    agent_cmd.set_defaults(func=_agent_run)

    payables_cmd = sub.add_parser(
        "payables-run",
        help="Run the deterministic payables agent and print output JSON.",
    )
    payables_cmd.add_argument(
        "--goal",
        default=_DEFAULT_PAYABLES_GOAL,
        help="JSON goal object (segment, lookback_days, min_days_early, min_payment_impact_gbp).",
    )
    payables_cmd.add_argument(
        "--snapshot-id",
        default="cli-payables-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    payables_cmd.add_argument(
        "--run-id",
        default="cli-payables-run",
        help="Run id recorded in tool_invocation_log.",
    )
    payables_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    payables_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    payables_cmd.set_defaults(func=_payables_run)

    cash_forecast_cmd = sub.add_parser(
        "cash-forecast-run",
        help="Run the deterministic cash forecast agent and print output JSON.",
    )
    cash_forecast_cmd.add_argument(
        "--goal",
        default=_DEFAULT_CASH_FORECAST_GOAL,
        help="JSON goal object (segment, currency, forecast_horizon_weeks, minimum_cash_buffer_gbp).",
    )
    cash_forecast_cmd.add_argument(
        "--snapshot-id",
        default="cli-cash-forecast-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    cash_forecast_cmd.add_argument(
        "--run-id",
        default="cli-cash-forecast-run",
        help="Run id recorded in tool_invocation_log.",
    )
    cash_forecast_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    cash_forecast_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    cash_forecast_cmd.set_defaults(func=_cash_forecast_run)

    scenario_cmd = sub.add_parser(
        "scenario-simulate",
        help="Run the deterministic scenario simulation agent and print output JSON.",
    )
    scenario_cmd.add_argument(
        "--goal",
        default=_DEFAULT_SCENARIO_SIMULATE_GOAL,
        help="JSON goal object (scenario_name, levers, optional opportunity_pool).",
    )
    scenario_cmd.add_argument(
        "--snapshot-id",
        default="cli-scenario-simulate-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    scenario_cmd.add_argument(
        "--run-id",
        default="cli-scenario-simulate-run",
        help="Run id recorded in tool_invocation_log.",
    )
    scenario_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    scenario_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    scenario_cmd.set_defaults(func=_scenario_simulate)

    narrative_cmd = sub.add_parser(
        "cfo-narrative-run",
        help="Regenerate and persist a versioned pending-CFO board-pack draft.",
    )
    narrative_cmd.add_argument(
        "--goal",
        default=_DEFAULT_CFO_NARRATIVE_GOAL,
        help="JSON goal object (month, segment, opportunities, forecast, scenario, DQ).",
    )
    narrative_cmd.add_argument(
        "--snapshot-id",
        default="cli-cfo-narrative-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    narrative_cmd.add_argument(
        "--run-id",
        default=None,
        help="Optional idempotency run id (default: generate a new revision).",
    )
    narrative_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    narrative_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    narrative_cmd.set_defaults(func=_cfo_narrative_run)

    narrative_tick_cmd = sub.add_parser(
        "cfo-narrative-scheduler-tick",
        help="Evaluate narrative cron and drain approved-opportunity events.",
    )
    narrative_tick_cmd.add_argument(
        "--goal",
        default=_DEFAULT_CFO_NARRATIVE_GOAL,
        help="JSON goal object passed to each dispatched run.",
    )
    narrative_tick_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 tick moment (default: now UTC).",
    )
    narrative_tick_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    narrative_tick_cmd.set_defaults(func=_cfo_narrative_scheduler_tick)

    billing_leakage_cmd = sub.add_parser(
        "billing-leakage-run",
        help="Run the deterministic billing leakage agent and print output JSON.",
    )
    billing_leakage_cmd.add_argument(
        "--goal",
        default=_DEFAULT_BILLING_LEAKAGE_GOAL,
        help="JSON goal object (segment, currency, min_impact_gbp, entities).",
    )
    billing_leakage_cmd.add_argument(
        "--snapshot-id",
        default="cli-billing-leakage-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    billing_leakage_cmd.add_argument(
        "--run-id",
        default="cli-billing-leakage-run",
        help="Run id recorded in tool_invocation_log.",
    )
    billing_leakage_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    billing_leakage_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    billing_leakage_cmd.set_defaults(func=_billing_leakage_run)

    contract_terms_cmd = sub.add_parser(
        "contract-terms-run",
        help="Run the deterministic contract terms agent and print output JSON.",
    )
    contract_terms_cmd.add_argument(
        "--goal",
        default=_DEFAULT_CONTRACT_TERMS_GOAL,
        help="JSON goal object (segment, currency, min_impact_gbp, entities).",
    )
    contract_terms_cmd.add_argument(
        "--snapshot-id",
        default="cli-contract-terms-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    contract_terms_cmd.add_argument(
        "--run-id",
        default="cli-contract-terms-run",
        help="Run id recorded in tool_invocation_log.",
    )
    contract_terms_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    contract_terms_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    contract_terms_cmd.set_defaults(func=_contract_terms_run)

    billing_leakage_tick_cmd = sub.add_parser(
        "billing-leakage-scheduler-tick",
        help="Evaluate billing leakage cron triggers and drain pending inbox events.",
    )
    billing_leakage_tick_cmd.add_argument(
        "--goal",
        default=_DEFAULT_BILLING_LEAKAGE_GOAL,
        help="JSON goal object passed to each dispatched run.",
    )
    billing_leakage_tick_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 tick moment (default: now UTC).",
    )
    billing_leakage_tick_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    billing_leakage_tick_cmd.set_defaults(func=_billing_leakage_scheduler_tick)

    contract_terms_tick_cmd = sub.add_parser(
        "contract-terms-scheduler-tick",
        help="Evaluate contract terms cron triggers and drain pending inbox events.",
    )
    contract_terms_tick_cmd.add_argument(
        "--goal",
        default=_DEFAULT_CONTRACT_TERMS_GOAL,
        help="JSON goal object passed to each dispatched run.",
    )
    contract_terms_tick_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 tick moment (default: now UTC).",
    )
    contract_terms_tick_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    contract_terms_tick_cmd.set_defaults(func=_contract_terms_scheduler_tick)

    orchestrator_cmd = sub.add_parser(
        "orchestrator-run",
        help="Run the Working Capital Orchestrator (spec §11.1) and print consolidated output.",
    )
    orchestrator_cmd.add_argument(
        "--goal",
        default=_DEFAULT_ORCHESTRATOR_GOAL,
        help="JSON orchestrator goal (run_id, tenant_id, analysis_scope, agents_requested, ...).",
    )
    orchestrator_cmd.add_argument(
        "--snapshot-id",
        default="cli-orchestrator-snapshot",
        help="Snapshot id shared by all child agent hydrations.",
    )
    orchestrator_cmd.add_argument(
        "--run-id",
        default=None,
        help="Parent orchestrator run id (default: goal.run_id or generated RUN-YYYYMMDD-XXXXXX).",
    )
    orchestrator_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    orchestrator_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    orchestrator_cmd.set_defaults(func=_orchestrator_run)

    validate_cmd = sub.add_parser(
        "validate-agent-workspace",
        help=(
            "Run orchestrator E2E (optional) and verify dashboard specialist cards "
            "resolve to live stored runs."
        ),
    )
    validate_cmd.add_argument(
        "--run-orchestrator",
        action="store_true",
        help="Dispatch a fresh orchestrator run before validating the workspace.",
    )
    validate_cmd.add_argument(
        "--goal",
        default=None,
        help="JSON orchestrator goal when --run-orchestrator is set.",
    )
    validate_cmd.add_argument(
        "--parent-run-id",
        default=None,
        help="Validate cards for a specific orchestrator parent run id.",
    )
    validate_cmd.add_argument(
        "--snapshot-id",
        default="cli-validate-workspace",
        help="Snapshot id when --run-orchestrator is set.",
    )
    validate_cmd.add_argument(
        "--run-id",
        default=None,
        help="Parent orchestrator run id when --run-orchestrator is set.",
    )
    validate_cmd.add_argument(
        "--as-of",
        default="2026-06-30T23:59:59Z",
        help="ISO-8601 point-in-time for orchestrator dispatch.",
    )
    validate_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    validate_cmd.set_defaults(func=_validate_agent_workspace)

    status_cmd = sub.add_parser(
        "orchestrator-status",
        help="Show parent/child timeline for an orchestrator run and highlight parallel specialists.",
    )
    status_cmd.add_argument(
        "--run-id",
        required=True,
        help="Parent orchestrator run id (e.g. RUN-DEMO-001).",
    )
    status_cmd.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable timeline JSON instead of a text table.",
    )
    status_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    status_cmd.set_defaults(func=_orchestrator_status)

    tick_cmd = sub.add_parser(
        "scheduler-tick",
        help="Evaluate receivables cron triggers and drain pending inbox events.",
    )
    tick_cmd.add_argument(
        "--goal",
        default=_DEFAULT_RECEIVABLES_GOAL,
        help="JSON goal object passed to each dispatched run.",
    )
    tick_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 tick moment (default: now UTC).",
    )
    tick_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    tick_cmd.set_defaults(func=_scheduler_tick)

    ingest_cmd = sub.add_parser(
        "event-ingest",
        help="Enqueue a domain event for scheduler-driven receivables runs.",
    )
    ingest_cmd.add_argument(
        "--agent-id",
        default=RECEIVABLES_AGENT_ID,
        help="Target agent id (default receivables-agent).",
    )
    ingest_cmd.add_argument(
        "--event-type",
        required=True,
        help=(
            "Event type — receivables: invoice.status_changed, payment.received, "
            "dispute.created; billing-leakage: contract.updated, rate_card.updated, "
            "invoice.billing_updated."
        ),
    )
    ingest_cmd.add_argument(
        "--payload",
        default=None,
        help="Optional JSON payload object for the event.",
    )
    ingest_cmd.add_argument(
        "--event-id",
        default=None,
        help="Optional UUID for idempotent ingestion.",
    )
    ingest_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    ingest_cmd.set_defaults(func=_event_ingest)

    hybrid_cmd = sub.add_parser(
        "agent-hybrid-demo",
        help="Run Phase 5 hybrid snapshot + drill-down smoke demo.",
    )
    hybrid_cmd.add_argument(
        "--customer-id",
        default=None,
        help="Optional customer filter for drill-down.",
    )
    hybrid_cmd.add_argument(
        "--ageing-bucket",
        default="90+",
        help="Ageing bucket for read_ar_ledger drill-down (default 90+).",
    )
    hybrid_cmd.add_argument(
        "--snapshot-id",
        default="cli-snapshot",
        help="Snapshot id shared by hydration and tool invoke.",
    )
    hybrid_cmd.add_argument(
        "--run-id",
        default="cli-agent-run",
        help="Run id recorded in tool_invocation_log.",
    )
    hybrid_cmd.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 point-in-time (default: now UTC).",
    )
    hybrid_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    hybrid_cmd.set_defaults(func=_agent_hybrid_demo)

    gov_check_cmd = sub.add_parser(
        "governance-check",
        help="Evaluate one action against the governance policy matrix.",
    )
    gov_check_cmd.add_argument("--action", required=True, help="Canonical action code.")
    gov_check_cmd.add_argument("--actor", required=True, help="Agent id or human user id.")
    gov_check_cmd.add_argument("--customer", default=None)
    gov_check_cmd.add_argument("--supplier", default=None)
    gov_check_cmd.add_argument("--channel", default=None)
    gov_check_cmd.add_argument("--segment", default=None)
    gov_check_cmd.add_argument("--amount-gbp", type=float, default=None)
    gov_check_cmd.add_argument(
        "--enforce-permissions",
        action="store_true",
        help="Resolve actor via identity directory and enforce RBAC.",
    )
    gov_check_cmd.add_argument(
        "--queue-approvals",
        action="store_true",
        help="Enqueue approval tasks when status is approval_required.",
    )
    gov_check_cmd.add_argument(
        "--no-persist",
        action="store_true",
        help="Skip writing an immutable audit event.",
    )
    gov_check_cmd.add_argument(
        "--erp-writeback-enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Override ERP_WRITEBACK_ENABLED for this check.",
    )
    gov_check_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    gov_check_cmd.set_defaults(func=_governance_check)

    gov_report_cmd = sub.add_parser(
        "governance-report",
        help="Build a governance compliance report for a date period.",
    )
    gov_report_cmd.add_argument(
        "--period-start",
        required=True,
        help="Inclusive start date (YYYY-MM-DD).",
    )
    gov_report_cmd.add_argument(
        "--period-end",
        required=True,
        help="Inclusive end date (YYYY-MM-DD).",
    )
    gov_report_cmd.add_argument("--tenant-id", default=None)
    gov_report_cmd.add_argument(
        "--format",
        choices=("json", "csv"),
        default="json",
        help="Output format (default json).",
    )
    gov_report_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    gov_report_cmd.set_defaults(func=_governance_report)

    wf_cmd = sub.add_parser(
        "workflow-transition",
        help="Apply one Action Workflow state-machine transition (Phase 39b).",
    )
    wf_cmd.add_argument(
        "--seed",
        action="store_true",
        help="Create a New opportunity instead of transitioning.",
    )
    wf_cmd.add_argument("--opportunity-id", default=None)
    wf_cmd.add_argument(
        "--action",
        default=None,
        help="open|submit_for_approval|approve|reject|…",
    )
    wf_cmd.add_argument("--actor", default="usr-cfo-001")
    wf_cmd.add_argument(
        "--actor-type",
        default="human",
        choices=("human", "agent", "system"),
    )
    wf_cmd.add_argument("--reason", default=None)
    wf_cmd.add_argument("--title", default=None)
    wf_cmd.add_argument("--recommendation", default=None)
    wf_cmd.add_argument("--amount-gbp", type=float, default=50_000.0)
    wf_cmd.add_argument("--confidence", type=float, default=0.9)
    wf_cmd.add_argument("--segment", default="Enterprise")
    wf_cmd.add_argument("--owner-role", default="ar_lead")
    wf_cmd.add_argument("--tenant-id", default="tenant_001")
    wf_cmd.add_argument(
        "--no-governance",
        action="store_true",
        help="Skip governance gate on approve/reject.",
    )
    wf_cmd.add_argument(
        "--no-persist",
        action="store_true",
        help="Skip governance audit persistence.",
    )
    wf_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    wf_cmd.set_defaults(func=_workflow_transition)

    wf_sla_cmd = sub.add_parser(
        "workflow-sla-tick",
        help="Poll Action Workflow SLA timers (warn 50%/80%, mark breaches).",
    )
    wf_sla_cmd.add_argument(
        "--as-of",
        default=None,
        help="Optional ISO timestamp to evaluate timers (frozen-clock tests).",
    )
    wf_sla_cmd.add_argument("--tenant-id", default=None)
    wf_sla_cmd.add_argument("--limit", type=int, default=500)
    wf_sla_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    wf_sla_cmd.set_defaults(func=_workflow_sla_tick)

    wf_demo_cmd = sub.add_parser(
        "workflow-demo",
        help="Seed New and walk the happy path to Completed (mock stage 7/8).",
    )
    wf_demo_cmd.add_argument("--title", default=None)
    wf_demo_cmd.add_argument("--amount-gbp", type=float, default=1_100_000.0)
    wf_demo_cmd.add_argument("--segment", default="Enterprise")
    wf_demo_cmd.add_argument("--tenant-id", default="tenant_001")
    wf_demo_cmd.add_argument("--owner", default="usr-ar-lead-001")
    wf_demo_cmd.add_argument("--approver", default="usr-cfo-001")
    wf_demo_cmd.add_argument(
        "--no-governance",
        action="store_true",
        help="Skip governance gate on approve.",
    )
    wf_demo_cmd.add_argument(
        "--database-url",
        default=config.DATABASE_URL,
        help="SQLAlchemy database URL.",
    )
    wf_demo_cmd.set_defaults(func=_workflow_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
