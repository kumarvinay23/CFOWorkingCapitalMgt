"""In-memory source adapter.

Wraps an already-materialised iterable of dict records (e.g. a JSON request
body posted to the API) so it flows through the exact same Transform/Load
pipeline as a CSV file or a live API connector.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from cfo_agent.pipeline.adapters.base import RawRow, SourceAdapter


class RecordsSourceAdapter(SourceAdapter):
    """Yields rows from an in-memory iterable of dicts."""

    def __init__(
        self,
        records: Iterable[RawRow],
        source_system: str,
        field_map: dict[str, str],
    ) -> None:
        super().__init__(source_system, field_map)
        self._records = records

    def _iter_raw(self) -> Iterator[RawRow]:
        yield from self._records
