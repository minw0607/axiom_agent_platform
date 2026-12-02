"""Create the schema as the owner, and the restricted role the API and worker use (ADR 0021).

    python -m axiom.jobs.migrate

DATABASE_URL is the owner's connection. AXIOM_APP_DATABASE_URL, if set, names the app role
and its password: the role is created or its password updated, and it is granted only
what the code uses. On the evidence table that is SELECT and INSERT: no UPDATE, DELETE or
TRUNCATE, and since the role does not own the table it cannot drop or disable the triggers
that also refuse those. It cannot create or alter tables. Safe to run on every start.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from urllib.parse import unquote, urlsplit

from psycopg import sql

from axiom.jobs.store import SCHEMA
from axiom.memory.checkpoint import postgres_checkpointer

ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

# What the code does to each table, and nothing more.
GRANTS: dict[str, tuple[str, ...]] = {
    "evidence_events": ("SELECT", "INSERT"),
    "jobs": ("SELECT", "INSERT", "UPDATE"),
    "reviews": ("SELECT", "INSERT"),
    "idempotency_keys": ("SELECT", "INSERT", "UPDATE"),
    "webhooks": ("SELECT", "INSERT", "DELETE"),
    "webhook_deliveries": ("SELECT", "INSERT", "UPDATE"),
    # LangGraph's checkpoint tables: the saver writes, overwrites and deletes its own rows.
    "checkpoints": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "checkpoint_blobs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "checkpoint_writes": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "checkpoint_migrations": ("SELECT",),
}


def app_role_from_url(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    if not parts.username or not parts.password:
        raise ValueError("AXIOM_APP_DATABASE_URL needs a user and a password")
    role = unquote(parts.username)
    if not ROLE_NAME.match(role):
        raise ValueError(f"{role!r} is not a plain role name (lower case, digits, underscores)")
    return role, unquote(parts.password)


async def migrate(owner_url: str, app_url: str | None = None) -> None:
    import psycopg

    async with await psycopg.AsyncConnection.connect(owner_url) as conn:
        await conn.execute(SCHEMA)
        await conn.commit()
    # The checkpoint tables, created by LangGraph's own migrations, as the owner.
    async with postgres_checkpointer(owner_url):
        pass
    if app_url is None:
        return
    role, password = app_role_from_url(app_url)
    async with await psycopg.AsyncConnection.connect(owner_url) as conn, conn.transaction():
        exists = await (
            await conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        ).fetchone()
        verb = "ALTER" if exists else "CREATE"
        await conn.execute(
            sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        cur = await conn.execute("SELECT current_schema()")
        row = await cur.fetchone()
        assert row is not None
        await conn.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(row[0]), sql.Identifier(role)
            )
        )
        for table, privileges in GRANTS.items():
            await conn.execute(
                sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    sql.Identifier(table), sql.Identifier(role)
                )
            )
            await conn.execute(
                sql.SQL("GRANT {} ON {} TO {}").format(
                    sql.SQL(", ").join(sql.SQL(p) for p in privileges),
                    sql.Identifier(table),
                    sql.Identifier(role),
                )
            )


def main() -> int:
    owner = os.environ.get("DATABASE_URL")
    if not owner:
        print("DATABASE_URL (the owner's connection) is required", file=sys.stderr)
        return 2
    app = os.environ.get("AXIOM_APP_DATABASE_URL") or None
    asyncio.run(migrate(owner, app))
    print("Schema migrated" + (f"; role {app_role_from_url(app)[0]} granted" if app else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
