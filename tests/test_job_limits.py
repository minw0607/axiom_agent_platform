"""A time limit per job segment, and recovery of jobs whose worker died (threat model T-09,
ADR 0018). Both fail closed: the job fails with a public reason and an evidence event."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.core.registry import get_app
from axiom.evidence.log import verify_chain
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, reap_lost_jobs, run_once, stale_after
from axiom.settings import Settings
from test_api import KEYS, SETTINGS_WITH_KEYS, submit

TIMED = replace(SETTINGS_WITH_KEYS, job_timeout_seconds=0.2)


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(TIMED, store)) as c:
        yield c


async def _hang(*args: Any, **kwargs: Any) -> Any:
    await asyncio.sleep(30)


@pytest.mark.pis("PIS-11")
def test_a_run_past_the_time_limit_fails_with_job_timeout(
    client: TestClient, store: InMemoryJobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = submit(client).json()["job_id"]
    monkeypatch.setattr(get_app("credit_memo"), "run", _hang)
    assert asyncio.run(run_once(store, build_context(TIMED), TIMED))
    job = store.jobs[job_id]
    assert job.status == "failed" and job.error_code == "job_timeout"
    last = store.evidence[job_id][-1]
    assert last.type == "job_failed"
    assert last.payload == {"error_code": "job_timeout", "timeout_seconds": 0.2}
    assert verify_chain(store.evidence[job_id]).verified
    body = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]}).json()
    assert body["error"] == {"code": "job_timeout"}


def test_a_resume_past_the_time_limit_keeps_the_draft(
    client: TestClient, store: InMemoryJobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = build_context(TIMED)
    job_id = submit(client).json()["job_id"]
    # Draft without the limit (a real run takes longer than 0.2 s), then resume under it.
    while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
        pass
    drafted = store.jobs[job_id].result
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "approve", "comments": ""},
        headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "r-1"},
    )
    assert r.status_code == 202
    monkeypatch.setattr(get_app("credit_memo"), "resume", _hang)
    assert asyncio.run(run_once(store, ctx, TIMED))
    job = store.jobs[job_id]
    assert job.status == "failed" and job.error_code == "job_timeout"
    assert job.result == drafted


def test_a_run_within_the_limit_is_unaffected(client: TestClient, store: InMemoryJobStore) -> None:
    slow_enough = replace(TIMED, job_timeout_seconds=60)
    job_id = submit(client).json()["job_id"]
    assert asyncio.run(run_once(store, build_context(slow_enough), slow_enough))
    assert store.jobs[job_id].status == "awaiting_review"


# A worker that dies mid-run leaves its job in `running`, which no worker claims again.


def _running(store: InMemoryJobStore, client: TestClient, key: str) -> str:
    job_id: str = submit(client, key=key).json()["job_id"]
    claimed = asyncio.run(store.claim_next())
    assert claimed is not None and claimed.job_id == job_id
    return job_id


@pytest.mark.pis("PIS-11")
def test_a_lost_running_job_fails_with_worker_lost(
    client: TestClient, store: InMemoryJobStore
) -> None:
    lost = _running(store, client, "k-1")
    waiting = submit(client, key="k-2").json()["job_id"]
    assert asyncio.run(store.fail_stale(timedelta(hours=1), "worker_lost")) == []
    assert asyncio.run(store.fail_stale(timedelta(0), "worker_lost")) == [lost]
    job = store.jobs[lost]
    assert job.status == "failed" and job.error_code == "worker_lost"
    assert store.evidence[lost][-1].type == "job_failed"
    assert store.evidence[lost][-1].payload == {"error_code": "worker_lost"}
    assert verify_chain(store.evidence[lost]).verified
    # Only running jobs: a queued job is left for a worker to claim.
    assert store.jobs[waiting].status == "queued"


@pytest.mark.pis("PIS-11")
def test_the_worker_reaps_only_after_the_time_limit_and_a_grace_period(
    client: TestClient, store: InMemoryJobStore
) -> None:
    assert stale_after(TIMED) == timedelta(seconds=0.2) + timedelta(minutes=2)
    lost = _running(store, client, "k-1")
    assert asyncio.run(reap_lost_jobs(store, TIMED)) == []
    store.jobs[lost] = store.jobs[lost].model_copy(
        update={"updated_at": store.jobs[lost].updated_at - timedelta(minutes=3)}
    )
    assert asyncio.run(reap_lost_jobs(store, TIMED)) == [lost]


def test_no_time_limit_means_no_reaping(client: TestClient, store: InMemoryJobStore) -> None:
    untimed = replace(TIMED, job_timeout_seconds=None)
    assert stale_after(untimed) is None
    _running(store, client, "k-1")
    assert asyncio.run(reap_lost_jobs(store, untimed)) == []


def test_time_limit_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AXIOM_JOB_TIMEOUT_SECONDS", raising=False)
    assert Settings.from_env().job_timeout_seconds == 900
    monkeypatch.setenv("AXIOM_JOB_TIMEOUT_SECONDS", "")
    assert Settings.from_env().job_timeout_seconds is None
    monkeypatch.setenv("AXIOM_JOB_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env()


# A segment that stops early still leaves evidence for the steps that finished: the worker
# reads them from the last checkpoint (ADR 0018).


class HangAfter:
    """A router that answers the first `n` calls, then never answers."""

    def __init__(self, router: Any, n: int) -> None:
        self.router, self.n, self.calls = router, n, 0

    async def complete(self, request: Any) -> Any:
        self.calls += 1
        if self.calls > self.n:
            await asyncio.sleep(30)
        return await self.router.complete(request)


def test_a_timed_out_run_records_the_steps_that_finished(
    client: TestClient, store: InMemoryJobStore
) -> None:
    ctx = build_context(TIMED)
    ctx.router = HangAfter(ctx.router, 5)  # intake's five extraction calls answer; analyst hangs
    job_id = submit(client).json()["job_id"]
    settings = replace(TIMED, job_timeout_seconds=1.0)
    assert asyncio.run(run_once(store, ctx, settings))
    assert store.jobs[job_id].error_code == "job_timeout"
    events = store.evidence[job_id]
    kinds = [(e.type, e.payload.get("node")) for e in events]
    assert ("model_call", "intake") in kinds and ("node_completed", "intake") in kinds
    assert events[-1].type == "job_failed" and events[-1].payload["error_code"] == "job_timeout"
    # Recorded once, before the failure, and the chain still verifies.
    assert sum(k == ("node_completed", "intake") for k in kinds) == 1
    assert verify_chain(events, None, "failed").verified


def test_a_crash_records_the_steps_that_finished(
    client: TestClient, store: InMemoryJobStore
) -> None:
    class CrashAfter(HangAfter):
        async def complete(self, request: Any) -> Any:
            self.calls += 1
            if self.calls > self.n:
                raise RuntimeError("worker bug")
            return await self.router.complete(request)

    ctx = build_context(TIMED)
    ctx.router = CrashAfter(ctx.router, 5)
    job_id = submit(client).json()["job_id"]
    assert asyncio.run(run_once(store, ctx, replace(TIMED, job_timeout_seconds=60)))
    assert store.jobs[job_id].error_code == "internal_error"
    kinds = [(e.type, e.payload.get("node")) for e in store.evidence[job_id]]
    assert ("node_completed", "intake") in kinds
