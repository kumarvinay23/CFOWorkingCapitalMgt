"""Cash Opportunities Hub — six-dimension priority scoring.

Weighted dimensions (sum = 1.0):
  Cash impact           35%
  Urgency               20%
  Confidence            15%
  Ease of execution     15%
  Strategic relevance   10%
  Risk adjustment        5%

Priority bands:
  0.80–1.00 Critical
  0.60–0.79 High
  0.40–0.59 Medium
  0.20–0.39 Low
  0.00–0.19 Monitor only
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Mapping

DIMENSION_WEIGHTS: dict[str, float] = {
    "cash_impact": 0.35,
    "urgency": 0.20,
    "confidence": 0.15,
    "ease_of_execution": 0.15,
    "strategic_relevance": 0.10,
    "risk_adjustment": 0.05,
}

# Reference impact for log-normalisation (£2m ≈ full credit).
_IMPACT_REF_GBP = 2_000_000.0

_PRIORITY_BANDS: tuple[tuple[float, float, str, str], ...] = (
    (0.80, 1.00, "critical", "Critical"),
    (0.60, 0.79, "high", "High"),
    (0.40, 0.59, "medium", "Medium"),
    (0.20, 0.39, "low", "Low"),
    (0.00, 0.19, "monitor", "Monitor only"),
)

_STRATEGIC_SEGMENTS = {
    "enterprise": 0.95,
    "strategic": 0.95,
    "key account": 0.95,
    "key": 0.90,
    "public sector": 0.85,
    "government": 0.85,
    "public": 0.80,
    "mid-market": 0.65,
    "mid market": 0.65,
    "midmarket": 0.65,
    "commercial": 0.60,
    "services": 0.55,
    "smb": 0.45,
    "sme": 0.45,
}

_EASY_ACTION_MARKERS = (
    "raise",
    "invoice",
    "collect",
    "dunning",
    "escalate",
    "reminder",
    "contracted payment",
    "payment terms",
    "chase",
)
_HARD_ACTION_MARKERS = (
    "dispute",
    "legal",
    "litigation",
    "contract renegot",
    "framework",
    "cpi",
    "pricing mismatch",
    "write-off",
    "write off",
)
_MEDIUM_ACTION_MARKERS = (
    "credit review",
    "credit",
    "billing",
    "correct",
    "reconcile",
    "approval",
)

_RISKY_MARKERS = (
    "dispute",
    "legal",
    "credit risk",
    "litigation",
    "write-off",
    "fraud",
    "sanction",
)


@dataclass(frozen=True)
class PriorityScore:
    """Scored opportunity priority with per-dimension breakdown."""

    priority_score: float
    priority_band: str
    priority_band_label: str
    dimensions: dict[str, float]
    weights: dict[str, float]
    contributions: dict[str, float]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def priority_band_for(score: float) -> tuple[str, str]:
    """Return (band_id, band_label) for a 0–1 priority score."""
    s = clamp01(score)
    for low, high, band_id, label in _PRIORITY_BANDS:
        if low <= s <= high + 1e-12:
            return band_id, label
    # Floating-point edge above 0.79 but below 0.80, etc.
    if s >= 0.80:
        return "critical", "Critical"
    if s >= 0.60:
        return "high", "High"
    if s >= 0.40:
        return "medium", "Medium"
    if s >= 0.20:
        return "low", "Low"
    return "monitor", "Monitor only"


def score_cash_impact(impact_gbp: float | None) -> float:
    """Log-scale cash impact vs £2m reference (full credit)."""
    impact = abs(float(impact_gbp or 0.0))
    if impact <= 0:
        return 0.0
    return clamp01(math.log1p(impact) / math.log1p(_IMPACT_REF_GBP))


def score_urgency(
    *,
    time_to_realise_days: int | None,
    sla_breached: bool | None = None,
    sla_due_at: Any = None,
    now: datetime | None = None,
) -> float:
    """Shorter realisation windows and SLA pressure raise urgency."""
    if sla_breached:
        base = 0.95
    elif time_to_realise_days is None:
        base = 0.40
    else:
        days = int(time_to_realise_days)
        if days <= 7:
            base = 1.00
        elif days <= 14:
            base = 0.85
        elif days <= 30:
            base = 0.70
        elif days <= 45:
            base = 0.55
        elif days <= 60:
            base = 0.40
        elif days <= 90:
            base = 0.25
        else:
            base = 0.15

    due = _as_datetime(sla_due_at)
    if due is not None and not sla_breached:
        ref = now or datetime.now(UTC)
        if due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        hours = (due - ref).total_seconds() / 3600.0
        if hours <= 0:
            base = max(base, 0.95)
        elif hours <= 24 * 7:
            base = min(1.0, base + 0.12)
        elif hours <= 24 * 14:
            base = min(1.0, base + 0.06)
    return clamp01(base)


def score_confidence(confidence: float | None) -> float:
    if confidence is None:
        return 0.50
    return clamp01(float(confidence))


def score_ease_of_execution(row: Mapping[str, Any]) -> float:
    """Operational feasibility from action type, category, and horizon."""
    text_blob = _action_text(row).lower()
    category = str(row.get("category") or "").lower()
    blob = f"{text_blob} {category}"

    if any(m in blob for m in _HARD_ACTION_MARKERS):
        base = 0.35
    elif any(m in blob for m in _EASY_ACTION_MARKERS):
        base = 0.90
    elif any(m in blob for m in _MEDIUM_ACTION_MARKERS):
        base = 0.60
    else:
        base = 0.55

    # Near-term actions are usually more executable.
    ttr = _as_int(row.get("time_to_realise_days"))
    if ttr is not None:
        if ttr <= 14:
            base = min(1.0, base + 0.08)
        elif ttr >= 60:
            base = max(0.0, base - 0.08)
    return clamp01(base)


def score_strategic_relevance(row: Mapping[str, Any]) -> float:
    """Customer/supplier/entity importance from segment, tags, identity."""
    segment = str(row.get("segment") or "").strip().lower()
    base = 0.50
    if segment:
        base = _STRATEGIC_SEGMENTS.get(segment, 0.55)
        for key, value in _STRATEGIC_SEGMENTS.items():
            if key in segment:
                base = max(base, value)
                break

    tags = _tags_list(row.get("tags"))
    tag_blob = " ".join(tags).lower()
    if any(k in tag_blob for k in ("strategic", "critical", "top-10", "top 10", "key")):
        base = min(1.0, base + 0.12)
    if row.get("customer_id"):
        base = min(1.0, base + 0.05)
    return clamp01(base)


def score_risk_adjustment(row: Mapping[str, Any]) -> float:
    """Higher = healthier risk profile (less residual risk)."""
    likelihood = _as_float(row.get("collection_likelihood"))
    if likelihood is not None:
        base = clamp01(likelihood)
    else:
        base = 0.55

    blob = f"{_action_text(row)} {' '.join(_tags_list(row.get('tags')))}".lower()
    if any(m in blob for m in _RISKY_MARKERS):
        base = max(0.0, base - 0.25)

    conf = _as_float(row.get("confidence"))
    if conf is not None and conf < 0.70:
        base = max(0.0, base - 0.08)
    return clamp01(base)


def score_opportunity(
    row: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> PriorityScore:
    """Compute the Hub priority score for one opportunity row."""
    dimensions = {
        "cash_impact": score_cash_impact(
            _as_float(row.get("estimated_cash_impact_gbp"))
            if row.get("estimated_cash_impact_gbp") is not None
            else _as_float(row.get("forecast_impact_gbp"))
        ),
        "urgency": score_urgency(
            time_to_realise_days=_as_int(row.get("time_to_realise_days")),
            sla_breached=_as_bool(row.get("sla_breached")),
            sla_due_at=row.get("sla_due_at"),
            now=now,
        ),
        "confidence": score_confidence(_as_float(row.get("confidence"))),
        "ease_of_execution": score_ease_of_execution(row),
        "strategic_relevance": score_strategic_relevance(row),
        "risk_adjustment": score_risk_adjustment(row),
    }
    contributions = {
        name: round(dimensions[name] * weight, 6)
        for name, weight in DIMENSION_WEIGHTS.items()
    }
    total = clamp01(sum(contributions.values()))
    band_id, band_label = priority_band_for(total)
    return PriorityScore(
        priority_score=round(total, 4),
        priority_band=band_id,
        priority_band_label=band_label,
        dimensions={k: round(v, 4) for k, v in dimensions.items()},
        weights=dict(DIMENSION_WEIGHTS),
        contributions=contributions,
    )


def priority_band_options() -> list[dict[str, str]]:
    return [
        {"id": band_id, "label": label}
        for _lo, _hi, band_id, label in _PRIORITY_BANDS
    ]


def _action_text(row: Mapping[str, Any]) -> str:
    parts: list[str] = []
    action = row.get("recommended_action")
    if isinstance(action, dict):
        for key in ("summary", "text", "description", "action_type", "title"):
            val = action.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    elif isinstance(action, str):
        parts.append(action)
    for key in ("recommendation", "title", "category"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    return " ".join(parts)


def _tags_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x is not None]
    if isinstance(raw, str) and raw.strip():
        return [raw]
    return []


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "t", "1", "yes"}:
        return True
    if text in {"false", "f", "0", "no"}:
        return False
    return None


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None
