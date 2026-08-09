"""Shared scheduler constants (no agent imports)."""

LONDON_TIMEZONE = "Europe/London"

RECEIVABLES_HOURLY_BUSINESS_CRON = "0 8-18 * * 1-5"
RECEIVABLES_DAILY_OVERNIGHT_CRON = "0 2 * * *"

PAYABLES_POST_PAYMENT_RUN_CRON = "0 6 * * 1-5"
PAYABLES_DAILY_OVERNIGHT_CRON = "0 2 * * *"

# 06:00 Europe/London weekdays; CASH_FORECAST_DAILY_SLA_SECONDS (600) targets finish by 07:00 local.
CASH_FORECAST_DAILY_CRON = "0 6 * * 1-5"
CASH_FORECAST_CRON_TIMEZONE = LONDON_TIMEZONE

# 07:00 Europe/London weekdays; BILLING_LEAKAGE_DAILY_SLA_SECONDS (2700) targets finish within 45 min.
BILLING_LEAKAGE_DAILY_CRON = "0 7 * * 1-5"
BILLING_LEAKAGE_CRON_TIMEZONE = LONDON_TIMEZONE

# 05:00 Europe/London weekdays; contract-terms validation runs ahead of the billing/AR passes.
CONTRACT_TERMS_DAILY_CRON = "0 5 * * 1-5"
CONTRACT_TERMS_CRON_TIMEZONE = LONDON_TIMEZONE

# Minimum GBP amount for invoice.issued / payment.received to trigger a cash-forecast refresh.
CASH_FORECAST_EVENT_MATERIALITY_GBP = 25_000.0

# Monthly CFO board-pack draft: 1st day, 07:00 Europe/London.
CFO_NARRATIVE_MONTHLY_CRON = "0 7 1 * *"
CFO_NARRATIVE_CRON_TIMEZONE = LONDON_TIMEZONE
CFO_NARRATIVE_EVENT_MATERIALITY_GBP = 25_000.0
