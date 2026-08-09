"""Currency normalisation to a single base currency (GBP by default).

``FxConverter`` is intentionally pluggable. The default implementation uses a
static rate table, but the same interface can be backed by a live FX API or a
rates table in Postgres without touching the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

# Indicative rates: 1 unit of <currency> == <value> base-currency units.
_DEFAULT_RATES_TO_GBP: dict[str, Decimal] = {
    "GBP": Decimal("1"),
    "USD": Decimal("0.79"),
    "EUR": Decimal("0.85"),
    "AUD": Decimal("0.52"),
    "CAD": Decimal("0.58"),
    "INR": Decimal("0.0095"),
}

_CENTS = Decimal("0.01")


@dataclass
class FxConverter:
    """Converts monetary amounts into ``base_currency``."""

    base_currency: str = "GBP"
    rates: dict[str, Decimal] = field(
        default_factory=lambda: dict(_DEFAULT_RATES_TO_GBP)
    )

    def rate(self, currency: str, on: date | None = None) -> Decimal:
        """Return the rate to convert ``currency`` into the base currency.

        ``on`` is accepted so a future date-aware implementation (historical
        rates) is a drop-in replacement; the static table ignores it.
        """
        currency = currency.upper()
        if currency == self.base_currency:
            return Decimal("1")
        try:
            return self.rates[currency]
        except KeyError as exc:
            raise ValueError(
                f"No FX rate configured for {currency} -> {self.base_currency}"
            ) from exc

    def to_base(
        self, amount: Decimal, currency: str, on: date | None = None
    ) -> tuple[Decimal, Decimal]:
        """Convert ``amount`` to the base currency.

        Returns ``(converted_amount, rate_used)`` with the amount rounded to 2dp.
        """
        rate = self.rate(currency, on)
        converted = (amount * rate).quantize(_CENTS, rounding=ROUND_HALF_UP)
        return converted, rate
