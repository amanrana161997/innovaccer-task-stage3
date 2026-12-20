from pathlib import Path

import psycopg

from app.core.config import database_url, tenant_tokens
from app.core.security import hash_token
from app.services.golden_records import lock_tenant, rebuild

MIGRATIONS = Path(__file__).parent / "migrations"


def parse_tokens(raw: str) -> dict[str, str]:
    tokens = {}
    for item in filter(None, (part.strip() for part in raw.split(","))):
        tenant, _, token = item.partition(":")
        if not tenant or len(token) < 16:
            raise ValueError("TENANT_TOKENS needs tenant:token pairs, tokens of 16+ characters")
        if token in tokens:
            raise ValueError("TENANT_TOKENS uses the same token twice")
        tokens[token] = tenant
    return tokens


def migrate(url: str, raw_tokens: str = "") -> list[str]:
    tokens = parse_tokens(raw_tokens)
    applied = []
    with psycopg.connect(url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727001)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
            " name text NOT NULL UNIQUE,"
            " created_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {name for (name,) in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in done:
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
        # Reload tokens from the environment so removed ones stop working.
        conn.execute("DELETE FROM api_tokens")
        for token, tenant in tokens.items():
            conn.execute(
                "INSERT INTO tenants (tenant_name)"
                " SELECT %(name)s WHERE NOT EXISTS"
                " (SELECT 1 FROM tenants WHERE tenant_name = %(name)s)",
                {"name": tenant},
            )
            conn.execute(
                "INSERT INTO api_tokens (tenant_id, token_hash)"
                " SELECT id, %s FROM tenants WHERE tenant_name = %s",
                (hash_token(token), tenant),
            )
    return applied


def rebuild_all(url: str):
    """Apply the v2 switch to golden records that are already saved."""
    with psycopg.connect(url) as conn:
        for (tenant_id,) in conn.execute("SELECT id FROM tenants ORDER BY id").fetchall():
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            lock_tenant(conn, tenant_id)
            rebuild(conn, tenant_id)


if __name__ == "__main__":
    print("applied:", migrate(database_url(), tenant_tokens()))
    rebuild_all(database_url())
