"""PIS-06, reconstruction: the auditor's evidence bundle alone rebuilds a job from start to end.

An investigator should be able to answer, from the record and nothing else: who asked, with
which inputs; which steps ran, with which models and prompts; which checks ran and what they
found; who decided; and whether the record is whole. Each event type must carry the fields
that answer its part (REQUIRED below), every event must be sealed, and the events must tell
the story in order.

Scoring reconstruction from OTel traces, with the OTel evaluation repo's reconstruct.py, is
still to come (ADR 0022).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.jobs.store import InMemoryJobStore
from test_api import KEYS, SETTINGS_WITH_KEYS, submit

pytestmark = pytest.mark.pis("PIS-06")

SEALED = replace(SETTINGS_WITH_KEYS, evidence_seal_key="seal-key-for-tests")

# What each event must say for the record to answer its question.
EVERY_EVENT = {"seq", "type", "actor", "at", "prev_hash", "hash", "seal", "payload"}
REQUIRED: dict[str, set[str]] = {
    "job_submitted": {"app_id", "package_id", "request_sha256"},  # who asked, for what
    "job_started": {"mode", "policy_version", "prompt_versions", "trace_id"},
    "model_call": {"node", "alias", "prompt_id", "prompt_version", "prompt_sha256", "valid"},
    "guardrail_checked": {"control", "stage", "node", "enabled", "outcome", "action"},
    "node_completed": {"node", "output_sha256"},
    "job_awaiting_review": {"result_sha256"},
    "review_submitted": {"decision", "round", "comments"},  # the actor is the reviewer
    "job_resumed": {"decision", "round"},
    "job_approved": {"reviewer", "round", "result_sha256"},
}
STORY = [
    "job_submitted",
    "job_started",
    "job_awaiting_review",
    "review_submitted",
    "job_resumed",
    "job_approved",
]


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore(seal_key=SEALED.evidence_seal_key)


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SEALED, store)) as c:
        yield c


def run_to_approval(client: TestClient, store: InMemoryJobStore) -> dict[str, Any]:
    import asyncio

    from axiom.jobs.worker import build_context, run_once

    ctx = build_context(SEALED)

    def work() -> None:
        while asyncio.run(run_once(store, ctx, SEALED)):
            pass

    job_id = submit(client).json()["job_id"]
    work()
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "approve"},
        headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "pis-06"},
    )
    assert r.status_code == 202, r.text
    work()
    bundle: dict[str, Any] = client.get(
        f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]}
    ).json()
    return bundle


def test_every_event_carries_what_its_question_needs(
    client: TestClient, store: InMemoryJobStore
) -> None:
    bundle = run_to_approval(client, store)
    assert bundle["chain"]["verified"] and bundle["chain"]["sealed"] == "verified"
    assert bundle["chain"]["complete"] is True
    seen = set()
    for event in bundle["events"]:
        assert set(event) >= EVERY_EVENT, event["type"]
        assert event["seal"], event["seq"]
        needed = REQUIRED.get(event["type"])
        assert needed is not None, f"no reconstruction rule for {event['type']}"
        missing = needed - set(event["payload"])
        assert not missing, (event["type"], missing)
        seen.add(event["type"])
    assert set(STORY) <= seen and {"model_call", "guardrail_checked", "node_completed"} <= seen


def test_the_record_tells_the_story_in_order_with_the_right_people(
    client: TestClient, store: InMemoryJobStore
) -> None:
    bundle = run_to_approval(client, store)
    events = bundle["events"]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert [e["at"] for e in events] == sorted(e["at"] for e in events)
    order = [e["type"] for e in events if e["type"] in STORY]
    assert order == STORY
    by_type = {e["type"]: e for e in events}
    # Who asked and who decided, from the keys, and never the same person.
    assert by_type["job_submitted"]["actor"] == bundle["submitter"] == "rm-alex"
    assert by_type["review_submitted"]["actor"] == "co-casey"
    assert by_type["job_approved"]["payload"]["reviewer"] == "co-casey"
    # Each step's model calls come before that step completes.
    for done in (e for e in events if e["type"] == "node_completed"):
        node = done["payload"]["node"]
        calls = [e for e in events if e["type"] == "model_call" and e["payload"]["node"] == node]
        assert all(c["seq"] < done["seq"] for c in calls), node
    # The inputs can be checked against the documents: each has a fingerprint.
    assert bundle["source_hashes"] and all(len(h) == 64 for h in bundle["source_hashes"].values())
