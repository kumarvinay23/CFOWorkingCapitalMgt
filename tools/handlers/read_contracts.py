"""read_contracts — contract lookup with optional pricing rules."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, bindparam, inspect, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    as_of_date,
    build_metadata,
    clamp_limit,
    resolve_as_of,
    serialize_row,
)

_TOOL_ID = "read_contracts"


@dataclass(frozen=True)
class ContractPricingLayout:
    contract_has_rate_card_id: bool
    has_rate_card_table: bool


def resolve_contract_pricing_layout(engine: Engine) -> ContractPricingLayout:
    inspector = inspect(engine)
    contract_cols = {column["name"] for column in inspector.get_columns("contract")}
    return ContractPricingLayout(
        contract_has_rate_card_id="rate_card_id" in contract_cols,
        has_rate_card_table=inspector.has_table("rate_card"),
    )


def _build_query(
    *,
    include_rate_card_id: bool,
    filter_contract_id: bool,
    filter_party_id: bool,
    filter_party_ids: bool,
    filter_party_type: bool,
    apply_active_filter: bool,
) -> text:
    rate_card_select = ", rate_card_id" if include_rate_card_id else ""
    filters = ["created_at <= :as_of"]
    if filter_contract_id:
        filters.append("contract_id = :contract_id")
    if filter_party_id:
        filters.append("party_id = :party_id")
    if filter_party_ids:
        filters.append("party_id IN :party_ids")
    if filter_party_type:
        filters.append("party_type = :party_type")
    if apply_active_filter:
        filters.append(
            """
            (
                (term_start IS NULL OR term_start <= :active_as_of_date)
                AND (term_end IS NULL OR term_end >= :active_as_of_date)
            )
            """
        )

    where_clause = " AND ".join(filters)
    return text(
        f"""
        SELECT
            contract_id,
            party_id,
            party_type,
            contract_type,
            term_start,
            term_end,
            annual_value,
            currency,
            uplift_index,
            uplift_rate,
            last_uplift_due_date,
            uplift_applied
            {rate_card_select}
        FROM contract
        WHERE {where_clause}
        ORDER BY contract_id
        LIMIT :limit
        """
    )


def _pricing_query() -> text:
    return text(
        """
        SELECT
            rate_card_id,
            role_or_sku,
            rate,
            currency,
            effective_from,
            effective_to
        FROM contract_pricing_rule
        WHERE rate_card_id IN :rate_card_ids
          AND (effective_from IS NULL OR effective_from <= :as_of_date)
          AND (effective_to IS NULL OR effective_to >= :as_of_date)
        ORDER BY rate_card_id, role_or_sku
        """
    ).bindparams(bindparam("rate_card_ids", expanding=True))


def _rate_card_link_query() -> text:
    return text(
        """
        SELECT contract_id, service_code AS rate_card_id
        FROM rate_card
        WHERE contract_id IN :contract_ids
        """
    ).bindparams(bindparam("contract_ids", expanding=True))


def _rate_card_ids_by_contract(
    conn,
    records: list[dict],
    layout: ContractPricingLayout,
) -> dict[str, set[str]]:
    by_contract: dict[str, set[str]] = {
        record["contract_id"]: set() for record in records
    }
    if layout.contract_has_rate_card_id:
        for record in records:
            rate_card_id = record.get("rate_card_id")
            if rate_card_id:
                by_contract[record["contract_id"]].add(rate_card_id)
    if layout.has_rate_card_table:
        contract_ids = [record["contract_id"] for record in records]
        rows = conn.execute(
            _rate_card_link_query(),
            {"contract_ids": contract_ids},
        ).mappings()
        for row in rows:
            by_contract[row["contract_id"]].add(row["rate_card_id"])
    return by_contract


def _attach_pricing_rules(
    conn,
    records: list[dict],
    *,
    layout: ContractPricingLayout,
    as_of: datetime,
) -> None:
    for record in records:
        record["pricing_rules"] = []

    if not records:
        return

    rate_card_ids_by_contract = _rate_card_ids_by_contract(conn, records, layout)
    rate_card_ids = {
        rate_card_id
        for card_ids in rate_card_ids_by_contract.values()
        for rate_card_id in card_ids
    }
    if not rate_card_ids:
        return

    pricing_by_card: dict[str, list[dict]] = defaultdict(list)
    rows = conn.execute(
        _pricing_query(),
        {
            "as_of_date": as_of_date(as_of),
            "rate_card_ids": sorted(rate_card_ids),
        },
    ).mappings()
    for row in rows:
        rule = serialize_row(dict(row))
        pricing_by_card[rule["rate_card_id"]].append(rule)

    for record in records:
        card_ids = rate_card_ids_by_contract[record["contract_id"]]
        record["pricing_rules"] = [
            rule
            for card_id in sorted(card_ids)
            for rule in pricing_by_card.get(card_id, [])
        ]


def make_read_contracts_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""
    pricing_layout = resolve_contract_pricing_layout(engine)

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        active_as_of_date = None
        apply_active_filter = False
        if input_payload.get("active_as_of") is not None:
            apply_active_filter = True
            active_as_of_date = as_of_date(
                resolve_as_of({"as_of": input_payload["active_as_of"]}, ctx)
            )

        contract_id = input_payload.get("contract_id")
        party_id = input_payload.get("party_id")
        party_ids = input_payload.get("party_ids")
        party_type = input_payload.get("party_type")

        if party_ids is not None:
            if not isinstance(party_ids, list) or not party_ids:
                raise ValueError("party_ids must be a non-empty array")
            if party_id is not None:
                raise ValueError("party_id and party_ids are mutually exclusive")
            filter_party_ids = True
            filter_party_id = False
        else:
            filter_party_ids = False
            filter_party_id = party_id is not None

        query = _build_query(
            include_rate_card_id=pricing_layout.contract_has_rate_card_id,
            filter_contract_id=contract_id is not None,
            filter_party_id=filter_party_id,
            filter_party_ids=filter_party_ids,
            filter_party_type=party_type is not None,
            apply_active_filter=apply_active_filter,
        )
        if filter_party_ids:
            query = query.bindparams(bindparam("party_ids", expanding=True))
        params: dict = {
            "as_of": as_of,
            "active_as_of_date": active_as_of_date or as_of_date(as_of),
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if contract_id is not None:
            params["contract_id"] = contract_id
        if party_id is not None:
            params["party_id"] = party_id
        if party_ids is not None:
            params["party_ids"] = [str(value) for value in party_ids]
        if party_type is not None:
            params["party_type"] = party_type

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]

            if input_payload.get("include_pricing_rules"):
                _attach_pricing_rules(
                    conn,
                    records,
                    layout=pricing_layout,
                    as_of=as_of,
                )
            else:
                for record in records:
                    record["pricing_rules"] = []

        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
