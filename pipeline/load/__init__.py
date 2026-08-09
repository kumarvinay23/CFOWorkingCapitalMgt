"""Load stage: persist canonical records into PostgreSQL."""

from cfo_agent.pipeline.load.loader import PostgresLoader
from cfo_agent.pipeline.load.schema import customer_master, invoice_ar, metadata

__all__ = ["PostgresLoader", "customer_master", "invoice_ar", "metadata"]
