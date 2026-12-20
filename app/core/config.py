import os


def database_url() -> str | None:
    return os.environ.get("DATABASE_URL")


def tenant_tokens() -> str:
    return os.environ.get("TENANT_TOKENS", "")


def v2_enabled() -> bool:
    """Set SCHEMA_V2_ENABLED=false and redeploy to go back to v1 data."""
    return os.environ.get("SCHEMA_V2_ENABLED", "true").strip().lower() != "false"
