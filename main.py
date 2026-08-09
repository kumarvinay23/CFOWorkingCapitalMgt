"""Entry point for the CFO Working Capital Agent.

For the data ingestion pipeline, use the dedicated CLI instead::

    python -m cfo_agent.cli ingest-csv <file> --preset xero --dry-run
"""

import config


def main() -> None:
    configured = [
        name
        for name in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "HUGGINGFACEHUB_ACCESS_TOKEN",
            "TAVILY_API_KEY",
            "MONGODB_ATLAS_URI",
            "DATABASE_URL",
        )
        if getattr(config, name)
    ]
    print("CFO Working Capital Agent")
    print(f"Configured credentials: {', '.join(configured) or 'none'}")
    print("Ingestion pipeline CLI: python -m cfo_agent.cli ingest-csv --help")


if __name__ == "__main__":
    main()
