"""Fixes from the December review: role keys that collide, chunked bodies past the size
limit, and a crash while resuming a reviewed job."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import MAX_BODY_BYTES, create_app
from axiom.core.registry import get_app
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, run_once
from axiom.settings import Settings
from test_api import KEYS, SETTINGS_WITH_KEYS, submit


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS_WITH_KEYS, store)) as c:
        yield c


# A key listed under two roles would silently get the first role it matches, so a
# reviewer key pasted into SUBMITTER_API_KEYS would quietly turn a credit officer into a
# relationship manager. The settings refuse to start instead (fail closed).


@pytest.mark.pis("PIS-07")
def test_a_key_listed_under_two_roles_is_refused() -> None:
    with pytest.raises(ValueError, match="more than one role"):
        replace(SETTINGS_WITH_KEYS, reviewer_keys={KEYS["submitter"]: "co-casey"})


def test_a_key_listed_twice_in_one_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUBMITTER_API_KEYS", "rm-alex:same-key,rm-blair:same-key")
    with pytest.raises(ValueError, match="listed twice"):
        Settings.from_env()


def test_one_person_may_hold_keys_in_two_roles() -> None:
    # Separation of duties compares names, so one person with two different keys is allowed
    # and is still refused when reviewing their own job (tests/test_review.py).
    replace(SETTINGS_WITH_KEYS, reviewer_keys={"another-key": "rm-alex"})


# The size limit read only Content-Length, so a chunked body (no Content-Length) skipped it.


def _chunks(total: int, size: int = 8192) -> Iterator[bytes]:
    sent = 0
    while sent < total:
        yield b"x" * min(size, total - sent)
        sent += size


@pytest.mark.pis("PIS-08")
def test_a_chunked_body_over_the_limit_is_rejected(
    client: TestClient, store: InMemoryJobStore
) -> None:
    r = client.post(
        "/v1/memos",
        content=_chunks(MAX_BODY_BYTES + 1),
        headers={
            "X-API-Key": KEYS["submitter"],
            "Idempotency-Key": "k-chunked",
            "content-type": "application/json",
        },
    )
    assert "content-length" not in r.request.headers
    assert r.status_code == 413
    assert r.json()["type"].endswith("#payload-too-large")
    assert store.jobs == {}


def test_a_chunked_body_under_the_limit_still_works(client: TestClient) -> None:
    def body() -> Iterator[bytes]:
        yield b'{"package_id": '
        yield b'"pkg-01"}'

    r = client.post(
        "/v1/memos",
        content=body(),
        headers={
            "X-API-Key": KEYS["submitter"],
            "Idempotency-Key": "k-chunked-ok",
            "content-type": "application/json",
        },
    )
    assert r.status_code == 202, r.text


# An unexpected error while resuming wiped the job's stored result, so the draft the
# reviewer had read disappeared from the job (the evidence events survived).


def test_a_crash_while_resuming_keeps_the_reviewed_draft(
    client: TestClient, store: InMemoryJobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = build_context(SETTINGS_WITH_KEYS)
    job_id = submit(client).json()["job_id"]
    while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
        pass
    drafted = store.jobs[job_id].result
    assert drafted is not None and store.jobs[job_id].status == "awaiting_review"
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "approve", "comments": ""},
        headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "r-1"},
    )
    assert r.status_code == 202

    app = get_app("credit_memo")

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("worker bug")

    monkeypatch.setattr(app, "resume", boom)
    assert asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS))
    job = store.jobs[job_id]
    assert job.status == "failed" and job.error_code == "internal_error"
    assert job.result == drafted
    assert store.evidence[job_id][-1].type == "job_failed"
