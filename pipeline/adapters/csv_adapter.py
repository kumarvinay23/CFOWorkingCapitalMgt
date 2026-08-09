"""CSV source adapter (e.g. an Aged Debtors report exported from Xero/NetSuite)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd

from cfo_agent.pipeline.adapters.base import RawRow, SourceAdapter


class CsvSourceAdapter(SourceAdapter):
    """Reads a delimited file into canonical rows.

    Everything is read as text (``dtype=str``) on purpose: type coercion and
    cleaning are the Transform stage's job, not the Extract stage's. This keeps
    the adapter dumb and the cleaning rules in one place.
    """

    def __init__(
        self,
        path: str | Path,
        source_system: str,
        field_map: dict[str, str],
        *,
        skiprows: int | None = None,
        read_csv_kwargs: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(source_system, field_map)
        self.path = Path(path)
        self.read_csv_kwargs = read_csv_kwargs or {}
        if skiprows is not None:
            self.read_csv_kwargs.setdefault("skiprows", skiprows)

    def _iter_raw(self) -> Iterator[RawRow]:
        if not self.path.exists():
            raise FileNotFoundError(f"CSV source not found: {self.path}")

        frame = pd.read_csv(
            self.path,
            dtype=str,
            keep_default_na=False,
            na_values=[""],
            **self.read_csv_kwargs,
        )
        frame.columns = [str(col).strip() for col in frame.columns]

        for record in frame.to_dict(orient="records"):
            yield {key: _clean_cell(value) for key, value in record.items()}


def _clean_cell(value: Any) -> Any:
    """Normalise empty/NaN cells to ``None`` and trim whitespace."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if pd.isna(value):
        return None
    return value
