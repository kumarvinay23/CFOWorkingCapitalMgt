"""Orchestrator run timeline — load and format parent/child agent_run rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.agent.registry import (
    CFO_NARRATIVE_AGENT_ID,
    DATA_QUALITY_AGENT_ID,
    GOVERNANCE_AUDIT_AGENT_ID,
    ORCHESTRATOR_MANAGED_AGENTS,
    WORKING_CAPITAL_ORCHESTRATOR_ID,
)

_POST_SPECIALIST_MANAGED = frozenset(
    {
        DATA_QUALITY_AGENT_ID,
        GOVERNANCE_AUDIT_AGENT_ID,
        CFO_NARRATIVE_AGENT_ID,
    }
)


@dataclass(frozen=True)
class TimelineRow:
    phase: str
    agent_id: str
    run_id: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: float | None
    skipped: bool | None
    parallel: bool
    notes: str


@dataclass(frozen=True)
class OrchestratorTimeline:
    parent_run_id: str
    found: bool
    parent_status: str | None
    output_summary: dict[str, Any]
    rows: tuple[TimelineRow, ...]
    parallel_specialist_groups: tuple[tuple[str, ...], ...]
    parallel_pair_count: int


def load_orchestrator_timeline(engine: Engine, *, parent_run_id: str) -> OrchestratorTimeline:
    """Load parent orchestrator run and all child rows for timeline display."""
    query = text(
        """
        SELECT
            run_id,
            agent_id,
            status,
            output,
            error,
            started_at,
            finished_at,
            parent_run_id,
            trigger_kind,
            EXTRACT(EPOCH FROM (finished_at - started_at)) * 1000 AS duration_ms
        FROM agent_run
        WHERE run_id = :run_id OR parent_run_id = :run_id
        ORDER BY started_at ASC NULLS LAST, run_id ASC
        """
    )
    with engine.connect() as conn:
        raw_rows = [dict(row) for row in conn.execute(query, {"run_id": parent_run_id}).mappings()]

    parent = next(
        (row for row in raw_rows if row.get("run_id") == parent_run_id),
        None,
    )
    if parent is None:
        return OrchestratorTimeline(
            parent_run_id=parent_run_id,
            found=False,
            parent_status=None,
            output_summary={},
            rows=(),
            parallel_specialist_groups=(),
            parallel_pair_count=0,
        )

    children = [row for row in raw_rows if row.get("parent_run_id") == parent_run_id]
    output = parent.get("output") or {}
    if not isinstance(output, dict):
        output = {}

    specialist_rows = [
        row for row in children if str(row.get("agent_id") or "") not in _POST_SPECIALIST_MANAGED
    ]
    parallel_ids = _parallel_specialist_ids(specialist_rows)
    groups, pair_count = _parallel_groups(specialist_rows)

    timeline_rows: list[TimelineRow] = [
        _parent_timeline_row(parent, output),
    ]
    timeline_rows.extend(_child_timeline_rows(children, parallel_ids))

    return OrchestratorTimeline(
        parent_run_id=parent_run_id,
        found=True,
        parent_status=str(parent.get("status") or ""),
        output_summary=_output_summary(output),
        rows=tuple(timeline_rows),
        parallel_specialist_groups=groups,
        parallel_pair_count=pair_count,
    )


def format_orchestrator_timeline(timeline: OrchestratorTimeline) -> str:
    """Render a human-readable timeline table."""
    if not timeline.found:
        return f"Orchestrator run not found: {timeline.parent_run_id}"

    lines: list[str] = [
        f"Orchestrator run: {timeline.parent_run_id}",
        f"Status: {timeline.parent_status or 'unknown'}",
    ]
    summary = timeline.output_summary
    if summary:
        lines.append(
            "Summary: "
            f"output_status={summary.get('status')} "
            f"dq_score={summary.get('data_quality_score')} "
            f"opportunities={summary.get('opportunities_created')} "
            f"cash_opportunity={summary.get('total_cash_opportunity')} "
            f"{summary.get('currency', '')}".rstrip()
        )
    lines.append("")
    header = (
        f"{'Phase':<14} {'Agent':<26} {'Status':<10} {'Duration':>10}  "
        f"{'Started':<27} {'Notes'}"
    )
    lines.append(header)
    lines.append("-" * len(header))

    for row in timeline.rows:
        duration = _format_duration(row.duration_ms)
        started = _format_ts(row.started_at)
        parallel_flag = "parallel" if row.parallel else ""
        notes = ", ".join(part for part in (parallel_flag, row.notes) if part)
        lines.append(
            f"{row.phase:<14} {row.agent_id:<26} {row.status:<10} {duration:>10}  "
            f"{started:<27} {notes}"
        )

    lines.append("")
    if timeline.parallel_pair_count:
        lines.append(
            f"Parallel specialists detected: {timeline.parallel_pair_count} overlapping pair(s)."
        )
        for group in timeline.parallel_specialist_groups:
            lines.append(f"  - {' ↔ '.join(group)}")
    else:
        specialist_count = sum(1 for row in timeline.rows if row.phase == "specialists")
        if specialist_count > 1:
            lines.append(
                "Parallel specialists: no overlapping execution windows detected "
                "(runs may be too fast or sequential)."
            )
        elif specialist_count == 1:
            lines.append("Parallel specialists: only one specialist child run recorded.")
        else:
            lines.append("Parallel specialists: none (DQ may have blocked the specialist phase).")

    warnings = summary.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for warning in warnings:
            lines.append(f"  - {warning}")

    return "\n".join(lines)


def timeline_to_dict(timeline: OrchestratorTimeline) -> dict[str, Any]:
    """Serialize timeline for JSON CLI output."""
    return {
        "parent_run_id": timeline.parent_run_id,
        "found": timeline.found,
        "parent_status": timeline.parent_status,
        "output_summary": timeline.output_summary,
        "parallel_pair_count": timeline.parallel_pair_count,
        "parallel_specialist_groups": [
            list(group) for group in timeline.parallel_specialist_groups
        ],
        "rows": [
            {
                "phase": row.phase,
                "agent_id": row.agent_id,
                "run_id": row.run_id,
                "status": row.status,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "finished_at": row.finished_at.isoformat() if row.finished_at else None,
                "duration_ms": row.duration_ms,
                "skipped": row.skipped,
                "parallel": row.parallel,
                "notes": row.notes,
            }
            for row in timeline.rows
        ],
    }


def _output_summary(output: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": output.get("status"),
        "data_quality_score": output.get("data_quality_score"),
        "opportunities_created": output.get("opportunities_created"),
        "total_cash_opportunity": output.get("total_cash_opportunity"),
        "currency": output.get("currency"),
        "warnings": output.get("warnings") or [],
    }


def _parent_timeline_row(parent: dict[str, Any], output: dict[str, Any]) -> TimelineRow:
    return TimelineRow(
        phase="parent",
        agent_id=str(parent.get("agent_id") or WORKING_CAPITAL_ORCHESTRATOR_ID),
        run_id=str(parent.get("run_id") or ""),
        status=str(parent.get("status") or ""),
        started_at=parent.get("started_at"),
        finished_at=parent.get("finished_at"),
        duration_ms=_float_or_none(parent.get("duration_ms")),
        skipped=None,
        parallel=False,
        notes="orchestrator",
    )


def _child_timeline_rows(
    children: list[dict[str, Any]],
    parallel_ids: frozenset[str],
) -> list[TimelineRow]:
    rows: list[TimelineRow] = []
    for child in children:
        agent_id = str(child.get("agent_id") or "")
        phase = _phase_for_agent(agent_id)
        child_output = child.get("output") or {}
        skipped = None
        if isinstance(child_output, dict) and "skipped" in child_output:
            skipped = bool(child_output.get("skipped"))

        notes_parts: list[str] = []
        if skipped is True:
            notes_parts.append("stub/skipped")
        elif skipped is False:
            notes_parts.append("executed")
        if child.get("error"):
            notes_parts.append(f"error={child['error']}")

        rows.append(
            TimelineRow(
                phase=phase,
                agent_id=agent_id,
                run_id=str(child.get("run_id") or ""),
                status=str(child.get("status") or ""),
                started_at=child.get("started_at"),
                finished_at=child.get("finished_at"),
                duration_ms=_float_or_none(child.get("duration_ms")),
                skipped=skipped,
                parallel=agent_id in parallel_ids and phase == "specialists",
                notes=", ".join(notes_parts),
            )
        )
    return rows


def _phase_for_agent(agent_id: str) -> str:
    if agent_id == DATA_QUALITY_AGENT_ID:
        return "data_quality"
    if agent_id == GOVERNANCE_AUDIT_AGENT_ID:
        return "governance"
    if agent_id == CFO_NARRATIVE_AGENT_ID:
        return "narrative"
    if agent_id in ORCHESTRATOR_MANAGED_AGENTS:
        return "managed"
    return "specialists"


def _parallel_specialist_ids(specialist_rows: list[dict[str, Any]]) -> frozenset[str]:
    ids: set[str] = set()
    for left, right in _specialist_pairs(specialist_rows):
        if _rows_overlap(left, right):
            ids.add(str(left.get("agent_id") or ""))
            ids.add(str(right.get("agent_id") or ""))
    return frozenset(ids)


def _parallel_groups(
    specialist_rows: list[dict[str, Any]],
) -> tuple[tuple[tuple[str, ...], ...], int]:
    pair_count = 0
    adjacency: dict[str, set[str]] = {}

    for left, right in _specialist_pairs(specialist_rows):
        if not _rows_overlap(left, right):
            continue
        pair_count += 1
        left_id = str(left.get("agent_id") or "")
        right_id = str(right.get("agent_id") or "")
        adjacency.setdefault(left_id, set()).add(right_id)
        adjacency.setdefault(right_id, set()).add(left_id)

    visited: set[str] = set()
    groups: list[tuple[str, ...]] = []
    for agent_id in sorted(adjacency):
        if agent_id in visited:
            continue
        stack = [agent_id]
        component: set[str] = set()
        while stack:
            node = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            component.add(node)
            stack.extend(neighbor for neighbor in adjacency.get(node, ()) if neighbor not in visited)
        if len(component) > 1:
            groups.append(tuple(sorted(component)))

    return tuple(groups), pair_count


def _specialist_pairs(rows: list[dict[str, Any]]):
    for index, left in enumerate(rows):
        for right in rows[index + 1 :]:
            yield left, right


def _rows_overlap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_start = left.get("started_at")
    left_end = left.get("finished_at")
    right_start = right.get("started_at")
    right_end = right.get("finished_at")
    if not all(isinstance(value, datetime) for value in (left_start, left_end, right_start, right_end)):
        return False
    return left_start < right_end and right_start < left_end


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _format_duration(duration_ms: float | None) -> str:
    if duration_ms is None:
        return "-"
    if duration_ms < 1000:
        return f"{duration_ms:.1f}ms"
    return f"{duration_ms / 1000:.2f}s"


def _format_ts(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.isoformat()
