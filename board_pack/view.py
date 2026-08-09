"""Assemble the Board Pack page view model (six product sections)."""

from __future__ import annotations

import calendar
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

logger = logging.getLogger(__name__)

_DB_ERRORS = (OperationalError, DBAPIError, ProgrammingError)

_STATUS_LABELS = {
    "pending_cfo_approval": "Pending CFO approval",
    "approved": "Approved",
    "published": "Published",
}


def month_label(month: str) -> str:
    """Turn YYYY-MM into 'November 2026'."""
    try:
        year, mon = month.split("-")
        return f"{calendar.month_name[int(mon)]} {year}"
    except (ValueError, IndexError, KeyError):
        return month


def build_board_pack_view(
    record: dict[str, Any],
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Map a persisted board_pack_section row into the page view model."""
    section = record.get("section") if isinstance(record.get("section"), dict) else {}
    status = str(record.get("status") or section.get("status") or "pending_cfo_approval")
    month = str(record.get("month") or section.get("month") or "")
    created = record.get("created_at") or record.get("updated_at")
    drafted_label = _format_drafted(created)

    movements = _as_list(section.get("movements"))
    decision_items = _as_list(section.get("decision_items"))
    linked_ids = [
        str(x) for x in _as_list(section.get("linked_opportunity_ids")) if x
    ]
    opportunities = _load_opportunity_rows(
        engine,
        linked_ids=linked_ids,
        decision_items=decision_items,
    )

    cash_risks = str(section.get("cash_risks") or "").strip()
    forecast_impact = str(section.get("forecast_impact") or "").strip()
    if engine is not None and hasattr(engine, "connect"):
        if not cash_risks:
            cash_risks = _live_cash_risks(engine) or ""
        if not forecast_impact:
            forecast_impact = _live_forecast_impact(engine) or ""
        if not decision_items:
            decision_items = _live_decision_items(opportunities)

    return {
        "board_pack_section_id": record.get("board_pack_section_id"),
        "section_id": record.get("section_id") or section.get("section_id"),
        "run_id": record.get("run_id"),
        "month": month,
        "month_label": month_label(month) if month else "",
        "status": status,
        "status_label": _STATUS_LABELS.get(status, status),
        "editable": status == "pending_cfo_approval",
        "drafted_at": created.isoformat() if hasattr(created, "isoformat") else created,
        "drafted_label": drafted_label,
        "audience": record.get("audience") or section.get("audience"),
        "tone": record.get("tone") or section.get("tone"),
        "confidence": section.get("confidence"),
        "assumptions": section.get("assumptions")
        if isinstance(section.get("assumptions"), dict)
        else {},
        "missing_sections": _as_list(section.get("missing_sections")),
        "data_quality_caveats": _as_list(section.get("data_quality_caveats")),
        "sections": {
            "executive_summary": str(section.get("executive_summary") or ""),
            "movements": [
                {
                    "label": str(m.get("label") or ""),
                    "value": str(m.get("value") or ""),
                    "driver": str(m.get("driver") or ""),
                    "source_ref": m.get("source_ref"),
                    "tone": _movement_tone(str(m.get("value") or "")),
                }
                for m in movements
                if isinstance(m, dict)
            ],
            "cash_risks": cash_risks,
            "opportunities": opportunities,
            "decision_items": [
                {
                    "text": str(d.get("text") or ""),
                    "opportunity_id": d.get("opportunity_id"),
                    "impact_gbp": d.get("impact_gbp"),
                    "time_to_realise_days": d.get("time_to_realise_days"),
                }
                for d in decision_items
                if isinstance(d, dict)
            ],
            "forecast_impact": forecast_impact,
        },
        "raw_section": section,
    }


def apply_inline_edits(
    section: dict[str, Any],
    *,
    executive_summary: str | None = None,
    cash_risks: str | None = None,
    forecast_impact: str | None = None,
    decision_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a shallow-copied section dict with editable fields updated."""
    updated = dict(section)
    if executive_summary is not None:
        updated["executive_summary"] = executive_summary.strip()
    if cash_risks is not None:
        updated["cash_risks"] = cash_risks.strip() or None
    if forecast_impact is not None:
        updated["forecast_impact"] = forecast_impact.strip() or None
    if decision_items is not None:
        updated["decision_items"] = decision_items
    return updated


def render_board_pack_markdown(view: dict[str, Any]) -> str:
    """Deterministic Markdown for copy-into-board-templates."""
    sections = view.get("sections") or {}
    lines = [
        f"# {view.get('month_label') or view.get('month') or 'Board pack'} — Working Capital",
        "",
        f"_Status: {view.get('status_label')} · {view.get('drafted_label') or ''}_",
        "",
        "## 1. Executive summary",
        "",
        str(sections.get("executive_summary") or "—"),
        "",
        "## 2. Key working-capital movements",
        "",
    ]
    for m in sections.get("movements") or []:
        driver = m.get("driver") or ""
        suffix = f" — {driver}" if driver else ""
        lines.append(f"- **{m.get('label')}**: {m.get('value')}{suffix}")
    if not sections.get("movements"):
        lines.append("_No movements available._")
    lines.extend(
        [
            "",
            "## 3. Cash risks",
            "",
            str(sections.get("cash_risks") or "—"),
            "",
            "## 4. Cash release opportunities",
            "",
            "| Action | Impact | Days | Conf. |",
            "| --- | --- | --- | --- |",
        ]
    )
    for opp in sections.get("opportunities") or []:
        conf = opp.get("confidence")
        conf_s = f"{round(float(conf) * 100)}%" if conf is not None else "—"
        days = opp.get("time_to_realise_days")
        days_s = str(days) if days is not None else "—"
        impact = opp.get("impact_gbp")
        impact_s = _gbp(impact) if impact is not None else "—"
        lines.append(
            f"| {opp.get('action') or '—'} | {impact_s} | {days_s} | {conf_s} |"
        )
    if not sections.get("opportunities"):
        lines.append("| — | — | — | — |")
    lines.extend(["", "## 5. Actions requiring executive decision", ""])
    decisions = sections.get("decision_items") or []
    if not decisions:
        lines.append("_None pending._")
    else:
        for i, item in enumerate(decisions, start=1):
            lines.append(f"{i}. {item.get('text')}")
    lines.extend(
        [
            "",
            "## 6. Forecast impact",
            "",
            str(sections.get("forecast_impact") or "—"),
            "",
        ]
    )
    assumptions = view.get("assumptions") or {}
    if assumptions:
        lines.append("### Assumptions")
        lines.append("")
        for key, val in assumptions.items():
            lines.append(f"- **{key}**: {val}")
        lines.append("")
    return "\n".join(lines)


def render_board_pack_print_html(view: dict[str, Any], *, draft: bool = False) -> str:
    """Deterministic HTML template for print / Save-as-PDF (no LLM)."""
    import html as html_lib

    sections = view.get("sections") or {}
    title = html_lib.escape(
        f"{view.get('month_label') or ''} — Working Capital section"
    )
    watermark = (
        "<div class='watermark'>DRAFT — Pending CFO approval</div>" if draft else ""
    )

    def esc(v: Any) -> str:
        return html_lib.escape(str(v or ""))

    movements_html = "".join(
        f"<div class='movement'><div><strong>{esc(m.get('label'))}</strong>"
        f"<p>{esc(m.get('driver'))}</p></div>"
        f"<div class='val {esc(m.get('tone'))}'>{esc(m.get('value'))}</div></div>"
        for m in sections.get("movements") or []
    ) or "<p class='empty'>No movements available.</p>"

    opp_rows = "".join(
        "<tr>"
        f"<td>{esc(o.get('action'))}</td>"
        f"<td>{esc(_gbp(o.get('impact_gbp')) if o.get('impact_gbp') is not None else '—')}</td>"
        f"<td>{esc(o.get('time_to_realise_days') if o.get('time_to_realise_days') is not None else '—')}</td>"
        f"<td>{esc(_pct(o.get('confidence')))}</td>"
        "</tr>"
        for o in sections.get("opportunities") or []
    ) or "<tr><td colspan='4'>No opportunities.</td></tr>"

    decisions_html = "".join(
        f"<li>{esc(d.get('text'))}</li>" for d in sections.get("decision_items") or []
    ) or "<li>None pending.</li>"

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
  body {{ font: 15px/1.55 system-ui, sans-serif; color: #111; max-width: 820px; margin: 40px auto; padding: 0 24px; }}
  h1 {{ font-size: 22px; margin: 0 0 8px; }}
  .meta {{ color: #666; font-size: 12px; margin-bottom: 28px; }}
  h2 {{ font-size: 16px; margin: 28px 0 10px; display: flex; align-items: center; gap: 10px; }}
  .n {{ width: 24px; height: 24px; border-radius: 999px; background: #eef2f7; display: inline-flex; align-items: center; justify-content: center; font-size: 12px; }}
  .movement {{ display: flex; justify-content: space-between; gap: 16px; padding: 10px 0; border-bottom: 1px solid #eee; }}
  .movement p {{ margin: 4px 0 0; color: #666; font-size: 13px; }}
  .val {{ font-weight: 700; white-space: nowrap; }}
  .val.bad {{ color: #dc2626; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 6px; border-bottom: 1px solid #eee; }}
  th {{ color: #666; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }}
  ol {{ padding-left: 1.2em; }}
  .watermark {{ color: #b45309; background: #fffbeb; border: 1px solid #fde68a; padding: 8px 12px; border-radius: 8px; margin-bottom: 16px; font-size: 13px; }}
  @media print {{ body {{ margin: 0; }} .watermark {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }} }}
</style></head><body>
{watermark}
<h1>{title}</h1>
<p class="meta">BOARD PACK · SECTION 4: Working Capital &amp; Cash Position · {esc(view.get('drafted_label'))} · {esc(view.get('status_label'))}</p>
<h2><span class="n">1</span> Executive summary</h2>
<p>{esc(sections.get('executive_summary')) or '—'}</p>
<h2><span class="n">2</span> Key working-capital movements</h2>
{movements_html}
<h2><span class="n">3</span> Cash risks</h2>
<p>{esc(sections.get('cash_risks')) or '—'}</p>
<h2><span class="n">4</span> Cash release opportunities</h2>
<table><thead><tr><th>Action</th><th>Impact</th><th>Days</th><th>Conf.</th></tr></thead>
<tbody>{opp_rows}</tbody></table>
<h2><span class="n">5</span> Actions requiring executive decision</h2>
<ol>{decisions_html}</ol>
<h2><span class="n">6</span> Forecast impact</h2>
<p>{esc(sections.get('forecast_impact')) or '—'}</p>
</body></html>"""


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _format_drafted(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%-d %b, %H:%M %Z").strip() or value.strftime(
                "%d %b, %H:%M UTC"
            )
        except ValueError:
            return value.strftime("%d %b, %H:%M UTC")
    return str(value)


def _movement_tone(value: str) -> str:
    v = value.lower()
    if value.strip().startswith("+") or "+£" in value or "+$" in value:
        return "bad"
    if "vs target" in v and ("-" in value or "−" in value):
        return "bad"
    return ""


def _gbp(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    av = abs(v)
    sign = "-" if v < 0 else ""
    if av >= 1_000_000:
        text = f"{av / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{sign}£{text}m"
    if av >= 1_000:
        return f"{sign}£{av / 1_000:.0f}k"
    return f"£{v:,.0f}"


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{round(float(value) * 100)}%"
    except (TypeError, ValueError):
        return "—"


def _latest_agent_output(engine: Engine, agent_id: str) -> dict[str, Any] | None:
    try:
        with engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        """
                        SELECT output
                        FROM agent_run
                        WHERE agent_id = :agent_id
                        ORDER BY finished_at DESC NULLS LAST, started_at DESC
                        LIMIT 1
                        """
                    ),
                    {"agent_id": agent_id},
                )
                .mappings()
                .first()
            )
    except _DB_ERRORS:
        return None
    if not row:
        return None
    output = row.get("output")
    return output if isinstance(output, dict) else None


def _live_cash_risks(engine: Engine) -> str | None:
    """Derive cash-risks copy from the latest cash-forecast run when draft is blank."""
    from cfo_agent.agent.agents.cfo_narrative import _build_cash_risks

    loaded = _latest_agent_output(engine, "cash-forecast-agent")
    if not loaded:
        return None
    snap = loaded.get("forecast_snapshot")
    raw = snap if isinstance(snap, dict) else loaded
    text_out, _ref = _build_cash_risks(raw if isinstance(raw, dict) else None)
    return text_out


def _live_forecast_impact(engine: Engine) -> str | None:
    """Derive forecast-impact copy from the latest scenario run when draft is blank."""
    from cfo_agent.agent.agents.cfo_narrative import _build_forecast_impact

    loaded = _latest_agent_output(engine, "scenario-simulation-agent")
    if not loaded:
        return None
    scenario = loaded.get("scenario") if isinstance(loaded.get("scenario"), dict) else loaded
    text_out, _ref = _build_forecast_impact(scenario if isinstance(scenario, dict) else None)
    return text_out


def _live_decision_items(opportunities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build executive-decision rows from the live opportunity table when draft is blank."""
    items: list[dict[str, Any]] = []
    for opp in opportunities[:5]:
        oid = opp.get("opportunity_id") or ""
        action = str(opp.get("action") or "review opportunity").strip()
        if action.lower().startswith("approve "):
            action = action[8:]
        impact = opp.get("impact_gbp")
        days = opp.get("time_to_realise_days")
        parts = [str(oid)] if oid else []
        if impact is not None:
            parts.append(_gbp(impact))
        if days is not None:
            parts.append(f"{int(days)}d")
        suffix = f" ({', '.join(parts)})" if parts else ""
        items.append(
            {
                "text": f"Approve {action}{suffix}.",
                "opportunity_id": oid or None,
                "impact_gbp": impact,
                "time_to_realise_days": days,
            }
        )
    return items


def _load_opportunity_rows(
    engine: Engine | None,
    *,
    linked_ids: list[str],
    decision_items: list[Any],
) -> list[dict[str, Any]]:
    """Section 4: approved / in-progress opportunities (live inventory)."""
    rows: list[dict[str, Any]] = []
    if engine is not None and hasattr(engine, "connect"):
        try:
            with engine.connect() as conn:
                db_rows = (
                    conn.execute(
                        text(
                            """
                            SELECT
                                opportunity_id::text AS opportunity_id,
                                COALESCE(display_id, opportunity_id::text) AS display_id,
                                COALESCE(
                                    NULLIF(title, ''),
                                    NULLIF(recommended_action::text, ''),
                                    NULLIF(recommended_action::text, 'null'),
                                    'Opportunity'
                                ) AS title,
                                CASE
                                  WHEN jsonb_typeof(recommended_action) = 'string'
                                  THEN TRIM(BOTH '\"' FROM recommended_action::text)
                                  ELSE NULL
                                END AS recommended_action_text,
                                estimated_cash_impact_gbp,
                                time_to_realise_days,
                                confidence,
                                status::text AS status
                            FROM agent_opportunity
                            WHERE status::text IN (
                                'approved', 'in_progress', 'pending_approval',
                                'under_review', 'new'
                            )
                              AND COALESCE(estimated_cash_impact_gbp, 0) <> 0
                              AND COALESCE(source_agent_id, '') NOT ILIKE '%cash-forecast%'
                              AND COALESCE(title, '') NOT ILIKE '%shortfall%'
                            ORDER BY ABS(COALESCE(estimated_cash_impact_gbp, 0)) DESC
                            LIMIT 24
                            """
                        )
                    )
                    .mappings()
                    .all()
                )
                linked = {str(x) for x in linked_ids}
                ordered = list(db_rows)
                if linked:
                    preferred = [
                        r
                        for r in ordered
                        if str(r.get("display_id") or "") in linked
                        or str(r.get("opportunity_id") or "") in linked
                    ]
                    rest = [
                        r
                        for r in ordered
                        if str(r.get("display_id") or "") not in linked
                        and str(r.get("opportunity_id") or "") not in linked
                    ]
                    if preferred:
                        ordered = preferred + rest
                for row in ordered:
                    action = str(
                        row.get("recommended_action_text")
                        or row.get("title")
                        or "Opportunity"
                    ).strip()
                    if action.startswith('"') and action.endswith('"'):
                        action = action[1:-1]
                    rows.append(
                        {
                            "action": action,
                            "impact_gbp": float(row["estimated_cash_impact_gbp"] or 0),
                            "time_to_realise_days": row.get("time_to_realise_days"),
                            "confidence": float(row["confidence"])
                            if row.get("confidence") is not None
                            else None,
                            "opportunity_id": row.get("display_id"),
                            "status": row.get("status"),
                        }
                    )
        except _DB_ERRORS:
            logger.debug("Board-pack opportunity inventory unavailable", exc_info=True)

    if rows:
        return rows[:8]

    for item in decision_items:
        if not isinstance(item, dict):
            continue
        action = str(item.get("text") or "")
        if action.lower().startswith("approve "):
            action = action[8:]
        action = action.rstrip(".")
        rows.append(
            {
                "action": action,
                "impact_gbp": item.get("impact_gbp"),
                "time_to_realise_days": item.get("time_to_realise_days"),
                "confidence": None,
                "opportunity_id": item.get("opportunity_id"),
                "status": None,
            }
        )
    return rows[:8]
