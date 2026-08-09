"""Registry of schema-driven feed tables.

Each :class:`FeedSpec` describes how to ingest one CSV into one reflected table
using the generic, schema-driven path (no bespoke pydantic model required):

* ``field_map`` maps the *physical table column* to the candidate CSV column
  names (a tuple, tried in order). Because the keys are the real column names,
  the remapped row binds straight onto the table.
* ``insert_only`` is used for tables whose primary key is a server-generated
  uuid with no business key (rows are appended).
* ``conflict_keys`` upserts on a unique business key other than the primary key.

The same registry powers the CLI ``ingest-<feed>`` commands and the data-portal
upload types, so adding a feed here wires it everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass

FieldMap = dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class FeedSpec:
    key: str
    label: str
    table: str
    field_map: FieldMap
    insert_only: bool = False
    conflict_keys: tuple[str, ...] | None = None
    source_system: str = "internal"


# --- contracts.csv -> contract -------------------------------------------------
CONTRACTS_CSV: FieldMap = {
    "contract_id": ("contract_id",),
    "party_id": ("party_id",),
    "party_type": ("party_type",),
    "contract_type": ("contract_type",),
    "term_start": ("term_start",),
    "term_end": ("term_end",),
    "annual_value": ("annual_value",),
    "currency": ("currency", "currency_code", "ccy"),
    "uplift_index": ("uplift_index",),
    "uplift_rate": ("uplift_rate",),
    "last_uplift_due_date": ("last_uplift_due_date",),
    "uplift_applied": ("uplift_applied",),
}

# --- disputes.csv -> dispute ---------------------------------------------------
DISPUTES_CSV: FieldMap = {
    "dispute_id": ("dispute_id",),
    "invoice_id": ("invoice_id", "invoice_number"),
    "opened_at": ("opened_at", "opened_date", "date"),
    "reason": ("reason",),
    "status": ("status",),
    "notes": ("notes",),
}

# --- payroll_calendar.csv -> payroll_calendar ----------------------------------
PAYROLL_CALENDAR_CSV: FieldMap = {
    "run_type": ("run_type",),
    "pay_date": ("pay_date", "date"),
    "amount": ("amount", "value"),
    "currency": ("currency", "currency_code", "ccy"),
    "notes": ("notes",),
}

# --- tax_calendar.csv -> tax_calendar ------------------------------------------
TAX_CALENDAR_CSV: FieldMap = {
    "tax_type": ("tax_type",),
    "due_date": ("due_date", "date"),
    "amount": ("amount", "value"),
    "currency": ("currency", "currency_code", "ccy"),
    "notes": ("notes",),
}

# --- crm_activities.csv -> crm_activity ----------------------------------------
CRM_ACTIVITIES_CSV: FieldMap = {
    "activity_id": ("activity_id",),
    "customer_id": ("customer_id",),
    "activity_date": ("activity_date", "date"),
    "channel": ("channel",),
    "summary": ("summary",),
    "owner": ("owner",),
}

# --- credit_signals.csv -> credit_signal ---------------------------------------
# The live credit_signal table uses a generic signal model, so the source
# columns are mapped onto it: score_band -> signal_type, score -> signal_score,
# trend -> signal_source, observed_at -> signal_date. (The CSV's free-text
# "notes" has no column and is not stored.)
CREDIT_SIGNALS_CSV: FieldMap = {
    "customer_id": ("customer_id",),
    "signal_date": ("observed_at", "signal_date", "date"),
    "signal_type": ("score_band", "signal_type", "band"),
    "signal_score": ("score", "signal_score"),
    "signal_source": ("trend", "signal_source"),
}

# --- unbilled_milestones.csv -> unbilled_milestone -----------------------------
UNBILLED_MILESTONES_CSV: FieldMap = {
    "milestone_id": ("milestone_id",),
    "customer_id": ("customer_id",),
    "contract_id": ("contract_id",),
    "description": ("description",),
    "completion_date": ("completion_date", "date"),
    "amount": ("amount", "value"),
    "currency": ("currency", "currency_code", "ccy"),
    "status": ("status",),
}

# --- rate_cards.csv -> contract_pricing_rule -----------------------------------
CONTRACT_PRICING_RULES_CSV: FieldMap = {
    "rate_card_id": ("rate_card_id",),
    "role_or_sku": ("role_or_sku", "role", "sku"),
    "rate": ("rate", "amount"),
    "currency": ("currency", "currency_code", "ccy"),
    "effective_from": ("effective_from",),
    "effective_to": ("effective_to",),
}

# --- rate_cards.csv -> rate_card -----------------------------------------------
# The live rate_card table is service-oriented: the card id (e.g. RC-22) maps to
# service_code and the role/SKU description to service_name.
RATE_CARDS_CSV: FieldMap = {
    "service_code": ("rate_card_id", "service_code"),
    "service_name": ("role_or_sku", "service_name", "role", "sku"),
    "rate_amount": ("rate", "rate_amount", "amount"),
    "currency_code": ("currency", "currency_code", "ccy"),
    "effective_from": ("effective_from",),
    "effective_to": ("effective_to",),
    "contract_id": ("contract_id",),
}

# --- manual_overrides.csv -> manual_override -----------------------------------
MANUAL_OVERRIDES_CSV: FieldMap = {
    "override_id": ("override_id",),
    "entity_id": ("entity_id",),
    "field": ("field",),
    "new_value": ("new_value", "value"),
    "author": ("author",),
    "applied_at": ("applied_at", "date"),
    "notes": ("notes",),
}


FEEDS: dict[str, FeedSpec] = {
    "contracts": FeedSpec(
        "contracts", "Contracts (contract)", "contract", CONTRACTS_CSV
    ),
    "disputes": FeedSpec(
        "disputes", "Disputes (dispute)", "dispute", DISPUTES_CSV
    ),
    "payroll_calendar": FeedSpec(
        "payroll_calendar",
        "Payroll Calendar (payroll_calendar)",
        "payroll_calendar",
        PAYROLL_CALENDAR_CSV,
        insert_only=True,
    ),
    "tax_calendar": FeedSpec(
        "tax_calendar",
        "Tax Calendar (tax_calendar)",
        "tax_calendar",
        TAX_CALENDAR_CSV,
        insert_only=True,
    ),
    "crm_activities": FeedSpec(
        "crm_activities",
        "CRM Activities (crm_activity)",
        "crm_activity",
        CRM_ACTIVITIES_CSV,
    ),
    "credit_signals": FeedSpec(
        "credit_signals",
        "Credit Signals (credit_signal)",
        "credit_signal",
        CREDIT_SIGNALS_CSV,
        insert_only=True,
    ),
    "unbilled_milestones": FeedSpec(
        "unbilled_milestones",
        "Unbilled Milestones (unbilled_milestone)",
        "unbilled_milestone",
        UNBILLED_MILESTONES_CSV,
    ),
    "contract_pricing_rules": FeedSpec(
        "contract_pricing_rules",
        "Contract Pricing Rules (contract_pricing_rule)",
        "contract_pricing_rule",
        CONTRACT_PRICING_RULES_CSV,
        insert_only=True,
    ),
    "manual_overrides": FeedSpec(
        "manual_overrides",
        "Manual Overrides (manual_override)",
        "manual_override",
        MANUAL_OVERRIDES_CSV,
    ),
    "rate_cards": FeedSpec(
        "rate_cards",
        "Rate Cards (rate_card)",
        "rate_card",
        RATE_CARDS_CSV,
        insert_only=True,
    ),
}
