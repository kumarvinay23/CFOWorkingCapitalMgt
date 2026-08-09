"""Live REST API source adapter.

Demonstrates that a network connector plugs into the exact same pipeline as a
CSV file: it implements ``_iter_raw`` and declares a ``field_map``. The rest of
the system cannot tell the difference.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Callable

import requests

from cfo_agent.pipeline.adapters.base import RawRow, SourceAdapter


class RestApiSourceAdapter(SourceAdapter):
    """Pulls JSON records from an HTTP endpoint.

    Parameters
    ----------
    url:
        Endpoint returning JSON.
    source_system / field_map:
        Same contract as every other adapter.
    headers / params:
        Optional request metadata (auth tokens, query filters, ...).
    records_path:
        Dotted path to the list of records inside the JSON body, e.g.
        ``"data.invoices"``. Defaults to the top-level body.
    next_page:
        Optional callable ``(json_body) -> next_params | None`` used to drive
        pagination. Return ``None`` to stop.
    session:
        Inject a pre-configured ``requests.Session`` (handy for tests/mocks).
    """

    def __init__(
        self,
        url: str,
        source_system: str,
        field_map: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        records_path: str | None = None,
        next_page: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        session: requests.Session | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(source_system, field_map)
        self.url = url
        self.headers = headers or {}
        self.params = params or {}
        self.records_path = records_path
        self.next_page = next_page
        self.session = session or requests.Session()
        self.timeout = timeout

    def _iter_raw(self) -> Iterator[RawRow]:
        params = dict(self.params)
        while True:
            response = self.session.get(
                self.url, headers=self.headers, params=params, timeout=self.timeout
            )
            response.raise_for_status()
            body = response.json()

            yield from self._extract_records(body)

            if self.next_page is None:
                break
            next_params = self.next_page(body)
            if not next_params:
                break
            params = next_params

    def _extract_records(self, body: Any) -> Iterator[RawRow]:
        node = body
        if self.records_path:
            for key in self.records_path.split("."):
                node = node[key]
        if isinstance(node, dict):
            node = [node]
        if not isinstance(node, list):
            raise TypeError(
                f"Expected a list of records at '{self.records_path or '<root>'}', "
                f"got {type(node).__name__}"
            )
        yield from node
