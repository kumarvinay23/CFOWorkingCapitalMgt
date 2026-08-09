"""Low-level value cleaners shared by the validation models.

These functions are deliberately permissive on input (accounting exports are
messy) and strict on output: they either return a well-typed value or raise a
``ValueError`` that the validation layer turns into a row-level error.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from dateutil import parser as date_parser

_CURRENCY_SYMBOLS = re.compile(r"[^\d\-.,()]")
_THOUSANDS = re.compile(r",(?=\d{3}\b)")


def clean_string(value: Any) -> str | None:
    """Trim and collapse a value to a non-empty string, or ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def clean_currency_code(value: Any) -> str | None:
    """Return an upper-case ISO-4217-ish 3-letter currency code."""
    text = clean_string(value)
    if text is None:
        return None
    code = text.upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"Invalid currency code: {value!r}")
    return code


def clean_decimal(value: Any) -> Decimal | None:
    """Parse a monetary value into a :class:`~decimal.Decimal`.

    Handles thousands separators, currency symbols, and accounting-style
    parentheses for negatives, e.g. ``"£(1,234.50)"`` -> ``Decimal("-1234.50")``.
    """
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))

    text = str(value).strip()
    if not text:
        return None

    # Accounting style: parentheses anywhere denote a negative, even when a
    # currency symbol precedes them, e.g. "£(500.00)".
    negative = "(" in text and ")" in text
    text = _CURRENCY_SYMBOLS.sub("", text)
    text = _THOUSANDS.sub("", text)
    text = text.replace("(", "").replace(")", "")
    if not text or text in {"-", ".", "-."}:
        return None

    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Could not parse numeric value: {value!r}") from exc

    return -amount if negative else amount


def clean_date(value: Any) -> date | None:
    """Parse a date from common export formats (ISO, DD/MM/YYYY, etc.)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip()
    if not text:
        return None

    # ISO-style YYYY-MM-DD (or YYYY/MM/DD) is unambiguous and must be read
    # year-first; otherwise dayfirst would flip e.g. 2026-03-12 -> 12 Mar wrong.
    # For everything else assume day-first, since UK/EU exports dominate here.
    iso_like = bool(re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", text))
    try:
        return date_parser.parse(
            text, yearfirst=iso_like, dayfirst=not iso_like
        ).date()
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Could not parse date: {value!r}") from exc
