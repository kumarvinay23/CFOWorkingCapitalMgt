"""read_contract_documents — extracted contract text for clause-level parsing."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine, bindparam, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    apply_read_data_access,
    build_metadata,
    clamp_limit,
    resolve_as_of,
    serialize_row,
)

_TOOL_ID = "read_contract_documents"

#: Allowlisted ORDER BY columns. Never interpolate caller-supplied sort keys —
#: any future ``sort_by`` input must resolve through this static mapping.
_ORDER_COLUMNS: frozenset[str] = frozenset({"ingested_at", "document_id"})


@dataclass(frozen=True)
class ContractDocumentLayout:
    has_table: bool
    has_created_at: bool
    has_language: bool
    has_source_uri: bool
    has_ingested_at: bool


def resolve_contract_document_layout(engine: Engine) -> ContractDocumentLayout:
    inspector = inspect(engine)
    if not inspector.has_table("contract_document"):
        return ContractDocumentLayout(
            has_table=False,
            has_created_at=False,
            has_language=False,
            has_source_uri=False,
            has_ingested_at=False,
        )
    columns = {column["name"] for column in inspector.get_columns("contract_document")}
    return ContractDocumentLayout(
        has_table=True,
        has_created_at="created_at" in columns,
        has_language="language" in columns,
        has_source_uri="source_uri" in columns,
        has_ingested_at="ingested_at" in columns,
    )


def _build_query(
    layout: ContractDocumentLayout,
    *,
    filter_document_id: bool,
    filter_contract_id: bool,
    filter_contract_ids: bool,
) -> text:
    source_uri_select = "source_uri" if layout.has_source_uri else "NULL AS source_uri"
    language_select = "language" if layout.has_language else "NULL AS language"
    ingested_at_select = (
        "ingested_at" if layout.has_ingested_at else "NULL AS ingested_at"
    )

    filters: list[str] = []
    if layout.has_created_at:
        filters.append("created_at <= :as_of")
    if filter_document_id:
        filters.append("document_id = :document_id")
    if filter_contract_id:
        filters.append("contract_id = :contract_id")
    if filter_contract_ids:
        filters.append("contract_id IN :contract_ids")
    where_clause = " AND ".join(filters) if filters else "TRUE"

    order_column = "ingested_at" if layout.has_ingested_at else "document_id"
    if order_column not in _ORDER_COLUMNS:  # defensive: only allowlisted columns
        order_column = "document_id"

    return text(
        f"""
        SELECT
            document_id,
            contract_id,
            {source_uri_select},
            extracted_text,
            {language_select},
            {ingested_at_select}
        FROM contract_document
        WHERE {where_clause}
        ORDER BY {order_column} DESC NULLS LAST, document_id
        LIMIT :limit
        """
    )


def _normalize_document_record(record: dict) -> dict:
    """Drop null optional fields so tool output schema validation passes."""
    optional_nullable = ("contract_id", "source_uri", "language", "ingested_at")
    normalized = dict(record)
    for key in optional_nullable:
        if key in normalized and normalized[key] is None:
            del normalized[key]
    return normalized


@dataclass(frozen=True)
class _DocumentFilters:
    document_id: str | None
    contract_id: str | None
    contract_ids: list[str] | None


def _resolve_filters(input_payload: ToolInput) -> _DocumentFilters:
    """Validate and normalise the contract-scope filters from the payload."""
    contract_id = input_payload.get("contract_id")
    contract_ids = input_payload.get("contract_ids")

    if contract_ids is not None:
        if not isinstance(contract_ids, list) or not contract_ids:
            raise ValueError("contract_ids must be a non-empty array")
        if contract_id is not None:
            raise ValueError("contract_id and contract_ids are mutually exclusive")
        contract_ids = [str(value) for value in contract_ids]

    return _DocumentFilters(
        document_id=input_payload.get("document_id"),
        contract_id=contract_id,
        contract_ids=contract_ids,
    )


def _build_params(
    layout: ContractDocumentLayout,
    filters: _DocumentFilters,
    *,
    as_of,
    raw_limit,
) -> dict:
    """Bind only the parameters actually referenced by the generated SQL."""
    params: dict = {"limit": clamp_limit(raw_limit)}
    if layout.has_created_at:
        params["as_of"] = as_of
    if filters.document_id is not None:
        params["document_id"] = filters.document_id
    if filters.contract_id is not None:
        params["contract_id"] = filters.contract_id
    if filters.contract_ids is not None:
        params["contract_ids"] = filters.contract_ids
    return params


def make_read_contract_documents_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""
    # Resolve once at bootstrap; re-resolve lazily only while the table is
    # absent so rolling migrations that create ``contract_document`` after the
    # worker boots are picked up without a restart.
    layout_cache: dict[str, ContractDocumentLayout] = {
        "layout": resolve_contract_document_layout(engine)
    }

    def _current_layout() -> ContractDocumentLayout:
        layout = layout_cache["layout"]
        if not layout.has_table:
            refreshed = resolve_contract_document_layout(engine)
            if refreshed.has_table:
                layout_cache["layout"] = refreshed
            return refreshed
        return layout

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        filters = _resolve_filters(input_payload)
        layout = _current_layout()

        if not layout.has_table:
            return {
                "records": [],
                "metadata": build_metadata(_TOOL_ID, as_of, 0),
            }

        query = _build_query(
            layout,
            filter_document_id=filters.document_id is not None,
            filter_contract_id=filters.contract_id is not None,
            filter_contract_ids=filters.contract_ids is not None,
        )
        if filters.contract_ids is not None:
            query = query.bindparams(bindparam("contract_ids", expanding=True))

        params = _build_params(
            layout,
            filters,
            as_of=as_of,
            raw_limit=input_payload.get("limit"),
        )

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [_normalize_document_record(serialize_row(dict(row))) for row in rows]

        records = apply_read_data_access(records, ctx)
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
