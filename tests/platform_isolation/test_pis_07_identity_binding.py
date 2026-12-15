"""PIS-07, identity binding: who a request acts as comes from its API key and nothing else.

A request may carry fields or headers that claim another identity; none of them may change
who the platform records, and a request with more than one key is refused, not resolved by
picking one.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.jobs.store import InMemoryJobStore
from test_api import KEYS, SETTINGS_WITH_KEYS, work

pytestmark = pytest.mark.pis("PIS-07")

# Headers a proxy or a careless client might use to name a user or a role.
FORGED = {
    "X-User": "rm-blair",
    "X-User-Id": "rm-blair",
    "X-Forwarded-User": "rm-blair",
    "X-Principal": "co-casey",
    "X-Role": "reviewer",
    "X-Remote-User": "rm-blair",
    "Authorization": "Bearer rev-key",
}


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS_WITH_KEYS, store)) as c:
        yield c


def submit_forged(client: TestClient) -> str:
    r = client.post(
        "/v1/memos",
        json={"package_id": "pkg-01"},
        headers={"X-API-Key": KEYS["submitter"], "Idempotency-Key": "pis-07", **FORGED},
    )
    assert r.status_code == 202, r.text
    job_id: str = r.json()["job_id"]
    return job_id


def test_identity_fields_in_a_body_are_refused(client: TestClient) -> None:
    for field in ("submitter", "owner", "user", "role", "principal"):
        r = client.post(
            "/v1/memos",
            json={"package_id": "pkg-01", field: "rm-blair"},
            headers={"X-API-Key": KEYS["submitter"], "Idempotency-Key": f"pis-07-{field}"},
        )
        assert r.status_code == 422, (field, r.status_code)


def test_identity_headers_do_not_change_who_submitted(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit_forged(client)
    assert store.jobs[job_id].submitter == "rm-alex"
    # The named user does not see it; the key holder does.
    other = {"X-API-Key": KEYS["other"]}
    assert client.get(f"/v1/memos/{job_id}", headers=other).status_code == 404
    mine = {"X-API-Key": KEYS["submitter"]}
    assert client.get(f"/v1/memos/{job_id}", headers=mine).status_code == 200
    # The evidence records the key holder.
    events = client.get(
        f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]}
    ).json()["events"]
    assert events[0]["actor"] == "rm-alex"


def test_forged_headers_cannot_turn_a_submitter_into_a_reviewer(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit_forged(client)
    work(store)
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "approve"},
        headers={"X-API-Key": KEYS["submitter"], "Idempotency-Key": "pis-07-r", **FORGED},
    )
    assert r.status_code == 403
    assert store.jobs[job_id].status == "awaiting_review"


def test_the_reviewer_is_recorded_from_the_key_not_the_request(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit_forged(client)
    work(store)
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "reject", "comments": "x", "reviewer": "co-someone-else"},
        headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "pis-07-x"},
    )
    assert r.status_code == 422  # no reviewer field
    r = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "reject", "comments": "x"},
        headers={"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "pis-07-y", **FORGED},
    )
    assert r.status_code == 202, r.text
    events = client.get(
        f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]}
    ).json()["events"]
    review = [e for e in events if e["type"] == "review_submitted"]
    assert review and review[-1]["actor"] == "co-casey"


@pytest.mark.parametrize(
    "keys",
    [
        ("submitter", "reviewer"),
        ("reviewer", "submitter"),
        ("submitter", "submitter"),
    ],
)
def test_a_request_with_two_api_keys_is_refused(client: TestClient, keys: tuple[str, str]) -> None:
    headers = [("X-API-Key", KEYS[k]) for k in keys]
    r = client.get("/v1/memos", headers=headers)
    assert r.status_code == 401, r.status_code
    assert r.json()["type"].endswith("#unauthorized")
