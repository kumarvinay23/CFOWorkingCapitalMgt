"""extract_contract_terms — deterministic clause parser for commercial terms.

Maps contract text (plus optional clause-library synonyms) to a normalised
``extracted_terms`` map. Each detected term carries its ``value``, a
``source_ref`` (character span into the source document) and an
``extraction_method`` so downstream mismatch detection (Phase 34e) can cite the
originating clause. The parser is fully deterministic — no LLM — which keeps it
testable and auditable.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from sqlalchemy import Engine

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import build_metadata

_TOOL_ID = "extract_contract_terms"

_METHOD_CLAUSE_MATCH = "clause_match"

_UNITS: dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS: dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_WORD_NUM = (
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[-\s](?:one|two|three|four|five|six|seven|eight|nine))?"
    r"|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen"
    r"|nineteen|one|two|three|four|five|six|seven|eight|nine"
)

_MAX_TERM_DAYS = 366
_ISO_DATE = r"(\d{4}-\d{2}-\d{2})"

_DEFAULT_FREQUENCY_SYNONYMS: dict[str, tuple[str, ...]] = {
    "monthly": ("monthly", "per month", "each month"),
    "quarterly": ("quarterly", "per quarter"),
    "annual": ("annually", "annual", "per annum", "per year", "yearly"),
    "milestone": ("milestone", "on completion"),
}


def _word_to_int(phrase: str) -> int | None:
    total = 0
    matched = False
    for part in re.split(r"[-\s]+", phrase.strip().lower()):
        if part in _TENS:
            total += _TENS[part]
            matched = True
        elif part in _UNITS:
            total += _UNITS[part]
            matched = True
        else:
            return None
    return total if matched else None


def _to_days(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        value = int(raw)
    else:
        value = _word_to_int(raw)
    if value is None or not 1 <= value <= _MAX_TERM_DAYS:
        return None
    return value


def _source_ref(document_id: str | None, start: int, end: int) -> str:
    if document_id:
        return f"doc:{document_id}#char:{start}-{end}"
    return f"char:{start}-{end}"


def _term(value: Any, span: tuple[int, int], document_id: str | None) -> dict[str, Any]:
    return {
        "value": value,
        "source_ref": _source_ref(document_id, span[0], span[1]),
        "extraction_method": _METHOD_CLAUSE_MATCH,
    }


# Patterns are pre-compiled once at import so repeated extraction runs over large
# multi-page documents avoid per-call regex compilation. Payment patterns are
# ordered by specificity (parenthetical / "net" / "within" before the generic
# "<n> days") so the first hit is the most reliable one.
_PAYMENT_REGEXES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\((\d{1,3})\)\s*days",
        r"\bnet\s+(\d{1,3})\b",
        rf"\bnet\s+({_WORD_NUM})\b",
        r"within\s+(\d{1,3})\s+days",
        rf"within\s+({_WORD_NUM})\s+days",
        r"(\d{1,3})\s+days",
        rf"({_WORD_NUM})\s+days",
    )
)

_INDEX_RE = re.compile(r"\b(CPI|RPI)\b")
_CAP_RE = re.compile(
    r"cap(?:ped)?\s+(?:at|of)\s+(\d+(?:\.\d+)?)\s*(?:percent|per cent|%)",
    re.IGNORECASE,
)
_PASS_THROUGH_RE = re.compile(r"pass[-\s]?through|passed\s+through", re.IGNORECASE)
_MIN_COMMITMENT_RE = re.compile(
    r"minimum\s+(?:annual\s+)?(?:commitment|spend)"
    r"(?:\s+of\s+(?:(?:GBP|£)\s?)?([\d,]+(?:\.\d+)?))?",
    re.IGNORECASE,
)
_AUTO_RENEW_RE = re.compile(
    r"renews?\s+automatically|automatic(?:ally)?\s+renew(?:s|al)?|auto[-\s]?renew",
    re.IGNORECASE,
)
# Bounded connector-anchored date patterns: the ISO date must be introduced by an
# explicit connector (on / effective / from / by / colon) within a short window of
# the renew/terminate verb. This prevents an unrelated date later in the same
# sentence from being mis-bound as the renewal/termination date.
_DATE_CONNECTOR = r"(?:\bon\b|\beffective\b|\bfrom\b|\bby\b|\buntil\b|:)"
_RENEWAL_DATE_RE = re.compile(
    rf"renew\w*[^.]{{0,40}}?{_DATE_CONNECTOR}\s*{_ISO_DATE}", re.IGNORECASE
)
_TERMINATION_DATE_RE = re.compile(
    rf"terminat\w*[^.]{{0,40}}?{_DATE_CONNECTOR}\s*{_ISO_DATE}", re.IGNORECASE
)
_DISCOUNT_PCT_RE = re.compile(
    r"discount\s+of\s+(\d+(?:\.\d+)?)\s*(?:percent|per cent|%)"
    r"|(\d+(?:\.\d+)?)\s*(?:percent|per cent|%)\s+(?:early[-\s]payment\s+)?discount",
    re.IGNORECASE,
)
_DISCOUNT_WINDOW_RE = re.compile(r"within\s+(\d{1,3})\s+days", re.IGNORECASE)


def _extract_payment_terms(text: str, document_id: str | None) -> dict[str, Any] | None:
    for regex in _PAYMENT_REGEXES:
        match = regex.search(text)
        if not match:
            continue
        days = _to_days(match.group(1))
        if days is not None:
            return _term(days, match.span(), document_id)
    return None


def _extract_billing_frequency(
    text: str,
    document_id: str | None,
    synonyms: dict[str, tuple[str, ...]],
) -> dict[str, Any] | None:
    best: tuple[int, str, tuple[int, int]] | None = None
    lowered = text.lower()
    for value, keywords in synonyms.items():
        for keyword in keywords:
            idx = lowered.find(keyword.lower())
            if idx == -1:
                continue
            span = (idx, idx + len(keyword))
            if best is None or idx < best[0]:
                best = (idx, value, span)
    if best is None:
        return None
    return _term(best[1], best[2], document_id)


def _extract_cpi(text: str, document_id: str | None) -> dict[str, dict[str, Any]]:
    terms: dict[str, dict[str, Any]] = {}
    index_match = _INDEX_RE.search(text)
    cap_match = _CAP_RE.search(text)
    if index_match:
        # The boolean clause anchors to the widest evidence frame available
        # (index token through cap %) so a UI audit highlights the full clause,
        # while uplift_index stays pinned to the index token itself.
        if cap_match:
            clause_span = (
                min(index_match.start(), cap_match.start()),
                max(index_match.end(), cap_match.end()),
            )
        else:
            clause_span = index_match.span()
        terms["cpi_uplift_clause"] = _term(True, clause_span, document_id)
        terms["uplift_index"] = _term(
            index_match.group(1).upper(), index_match.span(), document_id
        )
    if cap_match:
        terms["cpi_cap_percentage"] = _term(
            float(cap_match.group(1)), cap_match.span(), document_id
        )
    return terms


def _extract_pass_through(text: str, document_id: str | None) -> dict[str, Any] | None:
    match = _PASS_THROUGH_RE.search(text)
    if not match:
        return None
    return _term(True, match.span(), document_id)


def _extract_minimum_commitment(
    text: str, document_id: str | None
) -> dict[str, dict[str, Any]]:
    terms: dict[str, dict[str, Any]] = {}
    match = _MIN_COMMITMENT_RE.search(text)
    if not match:
        return terms
    terms["minimum_commitment"] = _term(True, match.span(), document_id)
    if match.group(1):
        value = float(match.group(1).replace(",", ""))
        terms["minimum_commitment_value_gbp"] = _term(value, match.span(), document_id)
    return terms


def _parse_iso_date(raw: str) -> str | None:
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _extract_dated_clause(
    regex: re.Pattern[str], text: str, document_id: str | None
) -> dict[str, Any] | None:
    match = regex.search(text)
    if not match:
        return None
    parsed = _parse_iso_date(match.group(1))
    if not parsed:
        return None
    return _term(parsed, match.span(1), document_id)


def _extract_renewal(text: str, document_id: str | None) -> dict[str, dict[str, Any]]:
    terms: dict[str, dict[str, Any]] = {}
    auto_match = _AUTO_RENEW_RE.search(text)
    if auto_match:
        terms["auto_renew"] = _term(True, auto_match.span(), document_id)

    renewal = _extract_dated_clause(_RENEWAL_DATE_RE, text, document_id)
    if renewal is not None:
        terms["renewal_date"] = renewal

    termination = _extract_dated_clause(_TERMINATION_DATE_RE, text, document_id)
    if termination is not None:
        terms["termination_date"] = termination
    return terms


def _extract_early_payment_discount(
    text: str, document_id: str | None
) -> dict[str, dict[str, Any]]:
    terms: dict[str, dict[str, Any]] = {}
    pct_match = _DISCOUNT_PCT_RE.search(text)
    if not pct_match:
        return terms
    raw_pct = pct_match.group(1) or pct_match.group(2)
    terms["early_payment_discount_pct"] = _term(
        float(raw_pct), pct_match.span(), document_id
    )

    # Scope the window search to the text after the discount clause so an
    # unrelated "within N days" (e.g. payment terms) is not mis-attributed.
    offset = pct_match.start()
    window_match = _DISCOUNT_WINDOW_RE.search(text[offset:])
    if window_match:
        # Anchor to the full "within N days" phrase, not just the digits, so a
        # UI audit highlights the whole clause context.
        span = (offset + window_match.start(), offset + window_match.end())
        terms["discount_window_days"] = _term(
            int(window_match.group(1)), span, document_id
        )
    return terms


def _frequency_synonyms(
    clause_library: list[dict[str, Any]] | None,
) -> dict[str, tuple[str, ...]]:
    """Merge built-in billing-frequency keywords with clause-library synonyms."""
    if not clause_library:
        return _DEFAULT_FREQUENCY_SYNONYMS
    merged: dict[str, list[str]] = {
        key: list(values) for key, values in _DEFAULT_FREQUENCY_SYNONYMS.items()
    }
    for row in clause_library:
        if not isinstance(row, dict) or row.get("term_family") != "billing_frequency":
            continue
        raw = str(row.get("synonyms") or "")
        for synonym in (part.strip() for part in raw.split(",")):
            if not synonym:
                continue
            bucket = _match_frequency_bucket(synonym)
            if bucket:
                merged.setdefault(bucket, []).append(synonym)
    return {key: tuple(dict.fromkeys(values)) for key, values in merged.items()}


def _match_frequency_bucket(synonym: str) -> str | None:
    lowered = synonym.lower()
    for bucket in _DEFAULT_FREQUENCY_SYNONYMS:
        if bucket in lowered:
            return bucket
    if "month" in lowered:
        return "monthly"
    if "quarter" in lowered:
        return "quarterly"
    if "annum" in lowered or "year" in lowered:
        return "annual"
    if "milestone" in lowered or "completion" in lowered:
        return "milestone"
    return None


def extract_contract_terms(
    text: str,
    *,
    document_id: str | None = None,
    clause_library: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Parse commercial terms from contract text into a normalised term map."""
    if not text or not text.strip():
        return {}

    terms: dict[str, dict[str, Any]] = {}

    payment = _extract_payment_terms(text, document_id)
    if payment is not None:
        terms["payment_terms_days"] = payment

    frequency = _extract_billing_frequency(
        text, document_id, _frequency_synonyms(clause_library)
    )
    if frequency is not None:
        terms["billing_frequency"] = frequency

    terms.update(_extract_cpi(text, document_id))

    pass_through = _extract_pass_through(text, document_id)
    if pass_through is not None:
        terms["pass_through_charges_allowed"] = pass_through

    terms.update(_extract_minimum_commitment(text, document_id))
    terms.update(_extract_renewal(text, document_id))
    terms.update(_extract_early_payment_discount(text, document_id))

    return terms


def make_extract_contract_terms_handler(engine: Engine):
    """Return a handler for the deterministic term extractor.

    The extractor is a pure compute tool; ``engine`` is accepted for a uniform
    handler-factory signature but no database access is required.
    """
    del engine

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        text = input_payload.get("text")
        if not isinstance(text, str):
            raise ValueError("text must be a string")

        document_id = input_payload.get("document_id")
        clause_library = input_payload.get("clause_library")
        if clause_library is not None and not isinstance(clause_library, list):
            raise ValueError("clause_library must be an array when provided")

        extracted_terms = extract_contract_terms(
            text,
            document_id=document_id,
            clause_library=clause_library,
        )

        return {
            "extracted_terms": extracted_terms,
            "metadata": build_metadata(_TOOL_ID, ctx.as_of, len(extracted_terms)),
        }

    return handler
