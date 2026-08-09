"""score_confidence — compute and persist run confidence from feature values."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, text

from cfo_agent.confidence.scoring import compute_confidence
from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import build_metadata, serialize_row

_TOOL_ID = "score_confidence"

_INSERT = text(
    """
    INSERT INTO agent_confidence_score (
        run_id,
        agent_id,
        snapshot_id,
        as_of,
        confidence,
        data_quality,
        evidence_strength,
        calibration_factor,
        features,
        subscores,
        weights
    ) VALUES (
        :run_id,
        :agent_id,
        :snapshot_id,
        :as_of,
        :confidence,
        :data_quality,
        :evidence_strength,
        :calibration_factor,
        CAST(:features AS JSONB),
        CAST(:subscores AS JSONB),
        CAST(:weights AS JSONB)
    )
    RETURNING score_id, confidence, data_quality, evidence_strength, calibration_factor, created_at
    """
)


def _resolve_weight_payload(input_payload: ToolInput) -> tuple[dict[str, float] | None, dict[str, float] | None]:
    raw_weights = input_payload.get("weights")
    if not isinstance(raw_weights, dict):
        return None, None

    factor_weights = raw_weights.get("factor_weights")
    rollup_weights = raw_weights.get("rollup_weights")
    factor = dict(factor_weights) if isinstance(factor_weights, dict) else None
    rollup = dict(rollup_weights) if isinstance(rollup_weights, dict) else None
    return factor, rollup


def make_score_confidence_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        features = input_payload["features"]
        if not isinstance(features, dict):
            raise ValueError("features must be a JSON object")

        factor_weights, rollup_weights = _resolve_weight_payload(input_payload)
        scores = compute_confidence(
            features,
            factor_weights=factor_weights,
            rollup_weights=rollup_weights,
        )

        with engine.begin() as conn:
            row = (
                conn.execute(
                    _INSERT,
                    {
                        "run_id": ctx.run_id,
                        "agent_id": ctx.agent_id,
                        "snapshot_id": ctx.snapshot_id,
                        "as_of": ctx.as_of,
                        "confidence": scores["confidence"],
                        "data_quality": scores["data_quality"],
                        "evidence_strength": scores["evidence_strength"],
                        "calibration_factor": scores["calibration_factor"],
                        "features": json.dumps(features),
                        "subscores": json.dumps(scores["subscores"]),
                        "weights": json.dumps(scores["weights"]),
                    },
                )
                .mappings()
                .one()
            )

        serialized = serialize_row(dict(row))
        computed_at = datetime.now(UTC)
        return {
            "confidence": float(serialized["confidence"]),
            "data_quality": float(serialized["data_quality"]),
            "evidence_strength": float(serialized["evidence_strength"]),
            "calibration_factor": float(serialized["calibration_factor"]),
            "subscores": scores["subscores"],
            "weights": scores["weights"],
            "score_id": str(serialized["score_id"]),
            "metadata": {
                **build_metadata(_TOOL_ID, ctx.as_of, 1),
                "computed_at": computed_at.isoformat(),
            },
        }

    return handler
