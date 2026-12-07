"""A separate database role for the API and worker (threat model T-10, ADR 0021).

The migration runs as the owner: it creates the tables and the evidence triggers, and grants
the app role only what the code uses. The app role can add evidence but never change,
remove or truncate it, and cannot drop the triggers that also refuse it, because it does
not own the table. Skipped when no database is reachable.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.evidence.log import EventDraft, verify_chain
from axiom.jobs.migrate import app_role_from_url, migrate
from axiom.jobs.store import PostgresJobStore
from axiom.jobs.worker import build_context, run_once
from test_api import KEYS, SETTINGS_WITH_KEYS, submit
from test_store_postgres import BASE_URL, _reachable

pytestmark = pytest.mark.skipif(not _reachable(), reason="Postgres not reachable")


def _url(base: str, user: str, password: str, schema: str) -> str:
    rest = base.split("@", 1)[1]
    sep = "&" if "?" in rest else "?"
    return f"postgresql://{user}:{password}@{rest}{sep}options=-csearch_path%3D{schema}"


@pytest.fixture
def db() -> Iterator[tuple[str, str]]:
    """An owner URL and an app URL on a throwaway schema, with a throwaway app role."""
    import psycopg

    tag = uuid.uuid4().hex[:10]
    schema, role, password = f"test_roles_{tag}", f"axiom_app_{tag}", f"pw_{tag}"
    with psycopg.connect(BASE_URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    owner = _url(BASE_URL, "axiom", "axiom", schema)
    app = _url(BASE_URL, role, password, schema)
    try:
        yield owner, app
    finally:
        with psycopg.connect(BASE_URL, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")
            conn.execute(f"DROP OWNED BY {role}")
            conn.execute(f"DROP ROLE IF EXISTS {role}")


def _as_app(app_url: str, sql: str) -> None:
    import psycopg

    with psycopg.connect(app_url, autocommit=True) as conn:
        conn.execute(sql)


def test_the_role_comes_from_the_app_url() -> None:
    assert app_role_from_url("postgresql://axiom_app:s3cret@db:5432/axiom") == (
        "axiom_app",
        "s3cret",
    )
    with pytest.raises(ValueError, match="user and a password"):
        app_role_from_url("postgresql://db:5432/axiom")
    with pytest.raises(ValueError, match="role name"):
        app_role_from_url("postgresql://bad;name:pw@db/axiom")


def test_the_migration_is_idempotent(db: tuple[str, str]) -> None:
    owner, app = db
    asyncio.run(migrate(owner, app))
    asyncio.run(migrate(owner, app))  # a restart runs it again


def test_the_app_role_runs_a_whole_job_without_ddl(db: tuple[str, str]) -> None:
    owner, app = db
    asyncio.run(migrate(owner, app))
    store = PostgresJobStore(app, seal_key="k", migrate=False)
    with TestClient(create_app(replace(SETTINGS_WITH_KEYS, evidence_seal_key="k"), store)) as c:
        job_id = submit(c).json()["job_id"]
        ctx = build_context(SETTINGS_WITH_KEYS)
        while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
            pass
        r = c.post(
            f"/v1/memos/{job_id}/review",
            json={"decision": "approve", "comments": ""},
            headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "r-1"},
        )
        assert r.status_code == 202
        while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
            pass
        job = asyncio.run(store.get(job_id))
        assert job is not None and job.status == "approved"
        events = asyncio.run(store.events(job_id))
        assert verify_chain(events, "k", "approved").verified


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("UPDATE evidence_events SET actor = 'x'", "permission denied"),
        ("DELETE FROM evidence_events", "permission denied"),
        ("TRUNCATE evidence_events", "permission denied"),
        ("DROP TRIGGER evidence_events_no_change ON evidence_events", "must be owner"),
        ("ALTER TABLE evidence_events DISABLE TRIGGER ALL", "must be owner"),
        ("DROP TABLE evidence_events", "must be owner"),
        ("CREATE TABLE sneaky (x int)", "permission denied"),
        ("DELETE FROM jobs", "permission denied"),
    ],
)
def test_the_app_role_cannot_change_the_evidence_or_the_schema(
    db: tuple[str, str], sql: str, error: str
) -> None:
    import psycopg

    owner, app = db
    asyncio.run(migrate(owner, app))
    store = PostgresJobStore(app, migrate=False)
    job = asyncio.run(store.submit("rm-a", "k", "h", "pkg-01")).job
    assert job is not None
    asyncio.run(
        store.append_events(job.job_id, [EventDraft(type="job_started", actor="w", payload={})])
    )
    with pytest.raises(psycopg.Error, match=error):
        _as_app(app, sql)


def test_without_the_migration_the_app_role_creates_nothing(db: tuple[str, str]) -> None:
    import psycopg

    _, app = db
    with psycopg.connect(BASE_URL, autocommit=True) as conn:
        role, password = app_role_from_url(app)
        conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    store = PostgresJobStore(app, migrate=False)
    with pytest.raises(RuntimeError, match="not migrated"):
        asyncio.run(store.init())
