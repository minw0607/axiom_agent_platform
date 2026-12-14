"""Token caps per job (threat model T-09, ADR 0018): the router refuses a model call once
the job has used its allowance, and the job fails with token_cap_reached."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.evidence.log import verify_chain
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, run_once, tokens_used
from axiom.router.budget import TokenBudget, current_budget, token_budget
from axiom.router.types import TokenCapReached
from axiom.settings import Settings
from test_api import KEYS, SETTINGS_WITH_KEYS, submit
from test_router import request, router


def test_the_router_counts_tokens_and_refuses_past_the_cap(tmp_path: Path) -> None:
    r, fake = router(tmp_path)
    with token_budget(cap=10, used=0) as budget:
        asyncio.run(r.complete(request()))  # 3 in + 2 out
        asyncio.run(r.complete(request()))
        assert budget.used == 10
        with pytest.raises(TokenCapReached, match="10 of 10"):
            asyncio.run(r.complete(request()))
    assert len(fake.calls) == 2  # the refused call never reached the provider


def test_tokens_from_earlier_segments_count(tmp_path: Path) -> None:
    r, fake = router(tmp_path)
    with token_budget(cap=10, used=10), pytest.raises(TokenCapReached):
        asyncio.run(r.complete(request()))
    assert fake.calls == []


def test_no_budget_means_no_cap(tmp_path: Path) -> None:
    r, _ = router(tmp_path)
    assert current_budget() is None
    for _ in range(5):
        asyncio.run(r.complete(request()))


def test_the_budget_ends_with_its_block() -> None:
    with token_budget(cap=5, used=0) as budget:
        assert current_budget() is budget
    assert current_budget() is None
    assert TokenBudget(cap=5, used=6).remaining == 0


# The scripted test recordings record no tokens; the live recordings the demo replays do.
LIVE = replace(SETTINGS_WITH_KEYS, recordings_override=None)


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


def _client(settings: Settings, store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(settings, store)) as c:
        yield c


@pytest.mark.pis("PIS-11")
def test_a_job_past_its_cap_fails_with_token_cap_reached(store: InMemoryJobStore) -> None:
    capped = replace(LIVE, job_token_cap=1000)
    for c in _client(capped, store):
        job_id = submit(c).json()["job_id"]
        assert asyncio.run(run_once(store, build_context(capped), capped))
        job = store.jobs[job_id]
        assert job.status == "failed" and job.error_code == "token_cap_reached"
        # The calls made before the cap are kept for the auditor.
        assert job.result is not None and tokens_used(job.result) > 0
        events = store.evidence[job_id]
        assert events[-1].type == "job_failed"
        assert events[-1].payload["error_code"] == "token_cap_reached"
        assert verify_chain(events).verified
        body = c.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]}).json()
        assert body["error"] == {"code": "token_cap_reached"}


def test_a_resume_counts_the_tokens_the_draft_already_used(store: InMemoryJobStore) -> None:
    # Live recordings need GKN's retrieval to replay a whole run, so the draft replays the
    # scripted recordings, and the job's recorded calls then say what the draft used.
    for c in _client(SETTINGS_WITH_KEYS, store):
        job_id = submit(c).json()["job_id"]
        ctx = build_context(SETTINGS_WITH_KEYS)
        while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
            pass
        job = store.jobs[job_id]
        assert job.result is not None and job.status == "awaiting_review"
        job.result["model_calls"][0]["input_tokens"] = 4000
        assert tokens_used(job.result) == 4000
        r = c.post(
            f"/v1/memos/{job_id}/review",
            json={"decision": "revise", "comments": "Add a sentence on liquidity."},
            headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "r-1"},
        )
        assert r.status_code == 202
        capped = replace(SETTINGS_WITH_KEYS, job_token_cap=4000)
        assert asyncio.run(run_once(store, ctx, capped))
        job = store.jobs[job_id]
        assert job.status == "failed" and job.error_code == "token_cap_reached"


def test_a_job_within_its_cap_is_unaffected(store: InMemoryJobStore) -> None:
    for c in _client(SETTINGS_WITH_KEYS, store):
        assert SETTINGS_WITH_KEYS.job_token_cap == 150_000
        job_id = submit(c).json()["job_id"]
        assert asyncio.run(run_once(store, build_context(SETTINGS_WITH_KEYS), SETTINGS_WITH_KEYS))
        assert store.jobs[job_id].status == "awaiting_review"


def test_token_cap_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AXIOM_JOB_TOKEN_CAP", raising=False)
    assert Settings.from_env().job_token_cap == 150_000
    monkeypatch.setenv("AXIOM_JOB_TOKEN_CAP", "")
    assert Settings.from_env().job_token_cap is None
    monkeypatch.setenv("AXIOM_JOB_TOKEN_CAP", "0")
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env()
