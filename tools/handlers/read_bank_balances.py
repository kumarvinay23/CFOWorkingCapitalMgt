"""read_bank_balances — treasury balance snapshots."""

from __future__ import annotations

from sqlalchemy import Engine, text

from cfo_agent.tools.contract import ExecutionContext, ToolInput, ToolOutput
from cfo_agent.tools.handlers._common import (
    as_of_date,
    build_metadata,
    clamp_limit,
    resolve_as_of,
    serialize_row,
)

_TOOL_ID = "read_bank_balances"


def _build_query(
    *,
    filter_account_number: bool,
    filter_bank_name: bool,
    filter_currency_code: bool,
) -> text:
    filters = ["balance_date <= :as_of_date"]
    if filter_account_number:
        filters.append("account_number = :account_number")
    if filter_bank_name:
        filters.append("bank_name = :bank_name")
    if filter_currency_code:
        filters.append("currency_code = :currency_code")

    where_clause = " AND ".join(filters)
    return text(
        f"""
        SELECT DISTINCT ON (account_number)
            account_number,
            bank_name,
            balance_date,
            available_balance,
            current_balance,
            currency_code
        FROM cash_balance
        WHERE {where_clause}
        ORDER BY account_number, balance_date DESC
        LIMIT :limit
        """
    )


def make_read_bank_balances_handler(engine: Engine):
    """Return a handler bound to the given SQLAlchemy engine."""

    def handler(input_payload: ToolInput, ctx: ExecutionContext) -> ToolOutput:
        as_of = resolve_as_of(input_payload, ctx)
        account_number = input_payload.get("account_number")
        bank_name = input_payload.get("bank_name")
        currency_code = input_payload.get("currency_code")

        query = _build_query(
            filter_account_number=account_number is not None,
            filter_bank_name=bank_name is not None,
            filter_currency_code=currency_code is not None,
        )
        params: dict = {
            "as_of_date": as_of_date(as_of),
            "limit": clamp_limit(input_payload.get("limit")),
        }
        if account_number is not None:
            params["account_number"] = account_number
        if bank_name is not None:
            params["bank_name"] = bank_name
        if currency_code is not None:
            params["currency_code"] = currency_code

        with engine.connect() as conn:
            rows = conn.execute(query, params).mappings()
            records = [serialize_row(dict(row)) for row in rows]
        return {
            "records": records,
            "metadata": build_metadata(_TOOL_ID, as_of, len(records)),
        }

    return handler
