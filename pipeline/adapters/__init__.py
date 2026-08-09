"""Source adapters (the Extract stage).

Every adapter, regardless of the underlying transport (a CSV export, a live
REST API, a database, ...), yields rows keyed by *canonical* field names so the
Transform and Load stages never have to know where the data came from.
"""

from cfo_agent.pipeline.adapters.api_adapter import RestApiSourceAdapter
from cfo_agent.pipeline.adapters.base import RawRow, SourceAdapter
from cfo_agent.pipeline.adapters.csv_adapter import CsvSourceAdapter
from cfo_agent.pipeline.adapters.records_adapter import RecordsSourceAdapter

__all__ = [
    "RawRow",
    "SourceAdapter",
    "CsvSourceAdapter",
    "RestApiSourceAdapter",
    "RecordsSourceAdapter",
]
