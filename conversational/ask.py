"""Ask the Agent — retrieve → reason → refuse writes → audit."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.conversational.audit import apply_ask_transcript_schema, log_ask_transcript
from cfo_agent.conversational.intents import AskIntent, SEED_PROMPTS, classify_intent
from cfo_agent.conversational.retrieve import retrieve_context

logger = logging.getLogger(__name__)

__all__ = ["SEED_PROMPTS", "ask_question"]


def ask_question(
    engine: Engine,
    *,
    question: str,
    actor_id: str = "cfo_demo",
    tenant_id: str = "tenant_001",
) -> dict[str, Any]:
    """Answer a natural-language question grounded in retrieved live data."""
    apply_ask_transcript_schema(engine)
    cleaned = (question or "").strip()
    if not cleaned:
        return {
            "answer": "Please ask a question about cash, customers, suppliers or billing.",
            "citations": [],
            "confidence": 0.0,
        }

    intent = classify_intent(cleaned)
    retrieved = retrieve_context(engine, question=cleaned, tenant_id=tenant_id)

    refused_write = intent is AskIntent.WRITE_ACTION
    queue_id: str | None = None
    if refused_write:
        queue_id = _queue_write_refusal(
            engine,
            question=cleaned,
            actor_id=actor_id,
        )
        answer, citations, confidence = _reason_write_refusal(
            cleaned, retrieved, queue_id=queue_id
        )
    else:
        answer, citations, confidence = _reason(intent, cleaned, retrieved)

    ask_id = log_ask_transcript(
        engine,
        question=cleaned,
        answer=answer,
        citations=citations,
        confidence=confidence,
        retrieved=_compact_retrieved(retrieved),
        intent=intent.value,
        refused_write=refused_write,
        queue_id=queue_id,
        actor_id=actor_id,
        tenant_id=tenant_id,
    )

    return {
        "answer": answer,
        "citations": citations,
        "confidence": round(float(confidence), 4),
        "intent": intent.value,
        "ask_id": ask_id,
        "refused_write": refused_write,
        "queue_id": queue_id,
    }


def _reason(
    intent: AskIntent,
    question: str,
    ctx: dict[str, Any],
) -> tuple[str, list[str], float]:
    if intent is AskIntent.TOP_CASH_ACTIONS:
        return _answer_top_actions(ctx, horizon_days=None)
    if intent is AskIntent.CASH_RELEASE_30D:
        return _answer_top_actions(ctx, horizon_days=30)
    if intent is AskIntent.DSO_DRIVERS:
        return _answer_dso_drivers(ctx)
    if intent is AskIntent.EARLY_SUPPLIER_PAYMENT:
        return _answer_early_pay(ctx)
    if intent is AskIntent.BOARD_BRIEFING:
        return _answer_board(ctx)
    return _answer_general(question, ctx)


def _answer_top_actions(
    ctx: dict[str, Any],
    *,
    horizon_days: int | None,
) -> tuple[str, list[str], float]:
    opps = list(ctx.get("opportunities") or [])
    if horizon_days is not None:
        filtered = [
            o
            for o in opps
            if o.get("time_to_realise_days") is not None
            and int(o["time_to_realise_days"]) <= horizon_days
        ]
        if filtered:
            opps = filtered
    top = opps[:3]
    citations: list[str] = []
    if not top:
        return (
            "I do not yet have ranked cash-release opportunities in the live pool. "
            "Run the orchestrator or open Cash Opportunities once agents have published findings.",
            citations,
            0.35,
        )

    lines = []
    window = (
        f"over the next {horizon_days} days"
        if horizon_days is not None
        else "this month"
    )
    total = sum(abs(float(o.get("estimated_cash_impact_gbp") or 0)) for o in top)
    lines.append(
        f"Top actions to improve cash {window} (combined impact ~{_gbp(total)}):"
    )
    for i, opp in enumerate(top, start=1):
        disp = opp.get("display_id") or str(opp.get("opportunity_id", ""))[:8]
        citations.append(f"ev:opportunity:{disp}")
        ttr = opp.get("time_to_realise_days")
        ttr_txt = f"{ttr}d" if ttr is not None else "n/a"
        action = _action_text(opp)
        lines.append(
            f"{i}. {opp.get('title') or 'Opportunity'} — {_gbp(opp.get('estimated_cash_impact_gbp'))} "
            f"in ~{ttr_txt} ({disp}). Recommended: {action}"
        )
        if opp.get("customer_id"):
            citations.append(f"ev:customer:{opp['customer_id']}")

    kpis = ctx.get("kpis") or {}
    if "dso" in kpis:
        citations.append(kpis["dso"]["citation"])
        lines.append(
            f"Context: DSO is currently {kpis['dso']['value']:.1f} {kpis['dso']['unit']} "
            f"[{kpis['dso']['citation']}]."
        )

    conf = min(0.95, 0.70 + 0.05 * len(top) + (0.08 if kpis else 0))
    return " ".join(lines) if len(lines) == 1 else "\n".join(lines), _uniq(citations), conf


def _answer_dso_drivers(ctx: dict[str, Any]) -> tuple[str, list[str], float]:
    customers = list(ctx.get("customers") or [])
    kpis = ctx.get("kpis") or {}
    citations: list[str] = []
    dso = kpis.get("dso")
    if dso:
        citations.append(dso["citation"])

    if not customers:
        msg = "I could not resolve overdue AR by customer from the canonical ledger."
        if dso:
            msg += (
                f" Headline DSO is {dso['value']:.1f} {dso['unit']} [{dso['citation']}]."
            )
        return msg, citations, 0.40

    top = customers[:5]
    total = sum(c["overdue_gbp"] for c in top)
    all_total = sum(c["overdue_gbp"] for c in customers) or total
    share = (total / all_total * 100.0) if all_total else 0.0
    for c in top:
        citations.append(c["citation"])

    names = ", ".join(
        f"{c.get('customer_name') or c['customer_id']} ({_gbp(c['overdue_gbp'])})"
        for c in top[:3]
    )
    dso_txt = (
        f" Current DSO is {dso['value']:.1f} {dso['unit']} [{dso['citation']}]."
        if dso
        else ""
    )
    answer = (
        f"{len(top)} customers account for ~{share:.0f}% of sampled overdue AR "
        f"(~{_gbp(total)}). Largest contributors: {names}.{dso_txt} "
        "Focus collections on these accounts to reverse the DSO move."
    )
    conf = min(0.93, 0.75 + 0.03 * len(top))
    return answer, _uniq(citations), conf


def _answer_early_pay(ctx: dict[str, Any]) -> tuple[str, list[str], float]:
    suppliers = list(ctx.get("suppliers") or [])
    kpis = ctx.get("kpis") or {}
    citations: list[str] = []
    dpo = kpis.get("dpo")
    if dpo:
        citations.append(dpo["citation"])

    if not suppliers:
        msg = (
            "I do not see early-supplier-payment opportunities in the live pool yet. "
            "Check Payables agent output after the next orchestrator run."
        )
        if dpo:
            msg += f" Current DPO is {dpo['value']:.1f} {dpo['unit']} [{dpo['citation']}]."
        return msg, citations, 0.42

    top = suppliers[:3]
    for s in top:
        citations.append(s["citation"])
    bullets = "; ".join(
        f"{s.get('title')} (~{_gbp(s.get('impact_gbp'))}, {s.get('display_id') or s['opportunity_id'][:8]})"
        for s in top
    )
    dpo_txt = (
        f" DPO sits at {dpo['value']:.1f} {dpo['unit']} [{dpo['citation']}]."
        if dpo
        else ""
    )
    answer = (
        f"We appear to be paying some suppliers earlier than contracted terms. "
        f"Highest-impact signals: {bullets}.{dpo_txt} "
        "Move these back to contracted payment dates after AP Lead review."
    )
    return answer, _uniq(citations), min(0.92, 0.72 + 0.05 * len(top))


def _answer_board(ctx: dict[str, Any]) -> tuple[str, list[str], float]:
    board = ctx.get("board")
    opps = list(ctx.get("opportunities") or [])[:3]
    kpis = ctx.get("kpis") or {}
    citations: list[str] = []
    parts: list[str] = []

    if board and board.get("executive_summary"):
        citations.append(board["citation"])
        parts.append(str(board["executive_summary"]).strip())
    else:
        parts.append(
            "Board-ready narrative is not published yet; here is a live working-capital brief."
        )

    if "dso" in kpis and "dpo" in kpis:
        citations.append(kpis["dso"]["citation"])
        citations.append(kpis["dpo"]["citation"])
        parts.append(
            f"KPIs: DSO {kpis['dso']['value']:.1f}{kpis['dso']['unit']}, "
            f"DPO {kpis['dpo']['value']:.1f}{kpis['dpo']['unit']}."
        )

    if opps:
        total = sum(abs(float(o.get("estimated_cash_impact_gbp") or 0)) for o in opps)
        for o in opps:
            citations.append(
                f"ev:opportunity:{o.get('display_id') or str(o.get('opportunity_id', ''))[:8]}"
            )
        titles = "; ".join(str(o.get("title") or "Opportunity") for o in opps)
        parts.append(
            f"Priority cash actions (~{_gbp(total)}): {titles}."
        )

    conf = 0.88 if board and board.get("executive_summary") else 0.65
    return " ".join(parts), _uniq(citations), conf


def _answer_general(question: str, ctx: dict[str, Any]) -> tuple[str, list[str], float]:
    opps = list(ctx.get("opportunities") or [])[:3]
    kpis = ctx.get("kpis") or {}
    citations: list[str] = []
    parts = [
        "Based on the latest agent outputs and canonical data:",
    ]
    if "dso" in kpis:
        citations.append(kpis["dso"]["citation"])
        parts.append(
            f"DSO is {kpis['dso']['value']:.1f} {kpis['dso']['unit']} [{kpis['dso']['citation']}]."
        )
    if "total_ar_outstanding_gbp" in kpis:
        citations.append(kpis["total_ar_outstanding_gbp"]["citation"])
        parts.append(
            f"Outstanding AR is {_gbp(kpis['total_ar_outstanding_gbp']['value'])}."
        )
    if opps:
        for o in opps:
            citations.append(
                f"ev:opportunity:{o.get('display_id') or str(o.get('opportunity_id', ''))[:8]}"
            )
        parts.append(
            "Leading opportunities: "
            + "; ".join(
                f"{o.get('title')} ({_gbp(o.get('estimated_cash_impact_gbp'))})"
                for o in opps
            )
            + "."
        )
    else:
        parts.append(
            "No high-impact opportunities were retrieved for this question; "
            "try one of the suggested prompts or open Cash Opportunities."
        )
    evidence = list(ctx.get("evidence") or [])[:2]
    for ev in evidence:
        citations.append(f"ev:evidence:{ev['evidence_id'][:8]}")
    conf = 0.62 if opps or kpis else 0.35
    return " ".join(parts), _uniq(citations), conf


def _reason_write_refusal(
    question: str,
    ctx: dict[str, Any],
    *,
    queue_id: str | None,
) -> tuple[str, list[str], float]:
    citations: list[str] = []
    opps = list(ctx.get("opportunities") or [])[:1]
    if opps:
        citations.append(
            f"ev:opportunity:{opps[0].get('display_id') or str(opps[0].get('opportunity_id', ''))[:8]}"
        )
    qid = queue_id or "pending"
    answer = (
        "I will not write to a source system from chat. "
        f"Your request has been queued for human approval (queue_id={qid}). "
        "An owner can review and execute it from Action Workflow after governance sign-off."
    )
    return answer, citations, 0.95


def _queue_write_refusal(
    engine: Engine,
    *,
    question: str,
    actor_id: str,
) -> str | None:
    """Queue a human-approval action; never execute the write."""
    queue_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    try:
        with engine.begin() as conn:
            row = (
                conn.execute(
                    text(
                        """
                        INSERT INTO agent_action_queue (
                            queue_id,
                            run_id,
                            agent_id,
                            snapshot_id,
                            as_of,
                            action_type,
                            payload,
                            owner,
                            status
                        ) VALUES (
                            CAST(:queue_id AS uuid),
                            :run_id,
                            :agent_id,
                            :snapshot_id,
                            :as_of,
                            :action_type,
                            CAST(:payload AS jsonb),
                            :owner,
                            'queued'
                        )
                        RETURNING queue_id::text AS queue_id
                        """
                    ),
                    {
                        "queue_id": queue_id,
                        "run_id": f"ask-{queue_id[:8]}",
                        "agent_id": "ask-agent",
                        "snapshot_id": f"ask-{now.date().isoformat()}",
                        "as_of": now,
                        "action_type": "source_system_write_request",
                        "payload": json.dumps(
                            {
                                "question": question,
                                "requested_by": actor_id,
                                "channel": "ask_the_agent",
                                "note": "Refused auto-execution; queued for human approval.",
                            }
                        ),
                        "owner": None,
                    },
                )
                .mappings()
                .first()
            )
        return str(row["queue_id"]) if row else queue_id
    except Exception:
        logger.exception("Failed to queue write-refusal action")
        return None


def _action_text(opp: dict[str, Any]) -> str:
    action = opp.get("recommended_action")
    if isinstance(action, dict):
        for key in ("summary", "text", "description", "action_type"):
            val = action.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    rec = opp.get("recommendation")
    if isinstance(rec, str) and rec.strip():
        return rec.strip()
    return "Review and progress in Action Workflow."


def _gbp(value: Any) -> str:
    try:
        n = abs(float(value or 0))
    except (TypeError, ValueError):
        return "—"
    if n >= 1_000_000:
        return f"£{n / 1_000_000:.2f}m".replace(".00m", "m")
    if n >= 1_000:
        return f"£{n / 1_000:.0f}k"
    return f"£{n:,.0f}"


def _uniq(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _compact_retrieved(ctx: dict[str, Any]) -> dict[str, Any]:
    """Trim retrieved payload for audit storage."""
    return {
        "as_of": ctx.get("as_of"),
        "opportunity_ids": [
            o.get("display_id") or o.get("opportunity_id")
            for o in (ctx.get("opportunities") or [])[:8]
        ],
        "evidence_ids": [e.get("evidence_id") for e in (ctx.get("evidence") or [])[:8]],
        "run_ids": [r.get("run_id") for r in (ctx.get("agent_runs") or [])[:6]],
        "kpi_ids": list((ctx.get("kpis") or {}).keys()),
        "customer_ids": [c.get("customer_id") for c in (ctx.get("customers") or [])[:8]],
        "board": (ctx.get("board") or {}).get("board_pack_section_id")
        if ctx.get("board")
        else None,
    }
