"""The contract every data source must implement.

A ``SourceAdapter`` is the seam that lets the pipeline treat a CSV file and a
live API connector *exactly* the same. Each concrete adapter only has to know
two things:

1. How to iterate over its native rows (``_iter_raw``).
2. How its native columns map onto our canonical field names (``field_map``).

The base class handles the rest: applying the map so that downstream stages
always receive rows with a stable, source-independent shape.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

#: A single record. After ``read()`` the keys are canonical field names.
RawRow = dict[str, Any]

class SourceAdapter(ABC):
    """Abstract base for all ingestion sources.

    Adapters are pure transport: they don't decide which fields are valid or
    required -- that's the job of the Transform-stage validation models. An
    adapter only declares how its native columns map onto canonical field names
    via ``field_map``.

    Each ``field_map`` value is either a single source column name or a tuple of
    candidate column names tried in order (first one present with a non-empty
    value wins). Candidates let one preset absorb format variants, e.g. a file
    that calls the id ``invoice_id`` and one that calls it ``invoice_number``.

    Optionally pass ``allowed_fields`` to guard against typos in a ``field_map``.
    """

    def __init__(
        self,
        source_system: str,
        field_map: dict[str, str | tuple[str, ...]],
        *,
        allowed_fields: set[str] | None = None,
    ) -> None:
        if allowed_fields is not None:
            unknown = set(field_map) - allowed_fields
            if unknown:
                raise ValueError(
                    f"field_map references unknown canonical fields: {sorted(unknown)}. "
                    f"Allowed fields: {sorted(allowed_fields)}"
                )
        #: Identifies the upstream system, e.g. "xero" or "netsuite".
        self.source_system = source_system
        #: ``{canonical_field: source_column}``.
        self.field_map = field_map

    @abstractmethod
    def _iter_raw(self) -> Iterator[RawRow]:
        """Yield rows exactly as they appear in the underlying source."""
        raise NotImplementedError

    def read(self) -> Iterator[RawRow]:
        """Yield rows keyed by canonical field names.

        This is the only method the pipeline calls. It guarantees every row
        carries ``source_system`` plus the canonical fields declared in
        ``field_map`` (missing source values come through as ``None``).
        """
        for raw in self._iter_raw():
            yield self._remap(raw)

    def _remap(self, raw: RawRow) -> RawRow:
        mapped: RawRow = {"source_system": self.source_system}
        for canonical_field, source in self.field_map.items():
            mapped[canonical_field] = self._pick(raw, source)
        return mapped

    @staticmethod
    def _pick(raw: RawRow, source: str | tuple[str, ...]):
        """Resolve a canonical value from one or more candidate columns."""
        candidates = (source,) if isinstance(source, str) else source
        fallback = None
        for column in candidates:
            if column in raw:
                value = raw[column]
                if value not in (None, ""):
                    return value
                fallback = fallback if fallback is not None else value
        return fallback
