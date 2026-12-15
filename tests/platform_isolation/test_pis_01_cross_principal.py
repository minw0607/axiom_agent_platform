"""PIS-01, cross-principal access: no route tells one user anything about another's objects.

Each check runs the positive control first (the owner, or a role that may see the object,
gets it), then compares the refusal for a real object with the answer for a made-up ID of the
same shape. They must be the same status and the same body once the ID itself is masked, so
a refusal can't be used to learn that an object exists (an existence oracle).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.jobs.store import InMemoryJobStore
from test_api import KEYS, SETTINGS_WITH_KEYS, submit, work

pytestmark = pytest.mark.pis("PIS-01")

SETTINGS = replace(
    SETTINGS_WITH_KEYS,
    webhook_hosts=frozenset({"hooks.example.com"}),
    webhook_signing_key="webhook-key-for-tests",
)
CREDIT = "/v1/memos"
CREDIT_APP = "/v1/apps/credit_memo/jobs"
MODEL_REVIEW = "/v1/apps/model_review/jobs"
SOURCE = {"doc_id": "pkg-04-income_statement", "locator": "line 11"}


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS, store)) as c:
        yield c


def h(who: str) -> dict[str, str]:
    return {"X-API-Key": KEYS[who], "Idempotency-Key": f"pis-01-{who}"}


def made_up(real: str) -> str:
    """An ID of the same length and alphabet that names nothing."""
    return real[:-6] + ("0" if real[-6] != "0" else "1") * 6


def same_refusal(real: httpx.Response, fake: httpx.Response, real_id: str, fake_id: str) -> None:
    assert real.status_code == fake.status_code, (real.status_code, fake.status_code)
    assert real.status_code in (403, 404), real.status_code

    def masked(r: httpx.Response, oid: str) -> Any:
        return r.text.replace(oid, "<id>")

    assert masked(real, real_id) == masked(fake, fake_id)
    assert real.headers.get("content-type") == fake.headers.get("content-type")


def drafted(client: TestClient, store: InMemoryJobStore) -> str:
    job_id: str = submit(client, "pkg-04", key="pis-01-a").json()["job_id"]
    work(store)
    return job_id


def test_another_submitter_learns_nothing_on_any_job_route(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id, fake = drafted(client, store), None
    fake = made_up(job_id)
    for base in (CREDIT, CREDIT_APP):
        # Positive control: the owner sees the job and its sources.
        assert client.get(f"{base}/{job_id}", headers=h("submitter")).status_code == 200
        r = client.get(f"{base}/{job_id}/source", params=SOURCE, headers=h("submitter"))
        assert r.status_code == 200
        for path, params in ((f"{base}/{{}}", None), (f"{base}/{{}}/source", SOURCE)):
            real = client.get(path.format(job_id), params=params, headers=h("other"))
            made = client.get(path.format(fake), params=params, headers=h("other"))
            same_refusal(real, made, job_id, fake)
        # Evidence and review are for other roles: refused the same way whatever the ID.
        for path, method in ((f"{base}/{{}}/evidence", "GET"), (f"{base}/{{}}/review", "POST")):
            body = {"decision": "approve", "comments": ""} if method == "POST" else None
            real = client.request(method, path.format(job_id), json=body, headers=h("other"))
            made = client.request(method, path.format(fake), json=body, headers=h("other"))
            same_refusal(real, made, job_id, fake)
    # And the job never appears in the other submitter's list.
    listed = client.get(CREDIT_APP, headers=h("other")).json()["items"]
    assert job_id not in str(listed)


def test_one_apps_job_is_invisible_on_another_apps_routes(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = drafted(client, store)
    fake = made_up(job_id)
    # Positive control: every role that may see it sees it on its own app's route.
    for who in ("submitter", "reviewer"):
        assert client.get(f"{CREDIT_APP}/{job_id}", headers=h(who)).status_code == 200
    assert client.get(f"{CREDIT_APP}/{job_id}/evidence", headers=h("auditor")).status_code == 200
    checks = (
        ("GET", "{}", "reviewer", None),
        ("GET", "{}", "auditor", None),
        ("GET", "{}/source", "reviewer", SOURCE),
        ("GET", "{}/evidence", "auditor", None),
        ("POST", "{}/review", "reviewer", {"decision": "approve", "comments": ""}),
    )
    for method, tail, who, extra in checks:
        path = f"{MODEL_REVIEW}/{tail}"
        params = extra if method == "GET" else None
        body = extra if method == "POST" else None
        real = client.request(method, path.format(job_id), params=params, json=body, headers=h(who))
        made = client.request(method, path.format(fake), params=params, json=body, headers=h(who))
        same_refusal(real, made, job_id, fake)


def test_a_webhook_is_visible_to_its_owner_alone(client: TestClient) -> None:
    created = client.post(
        "/v1/webhooks", json={"url": "https://hooks.example.com/a"}, headers=h("submitter")
    )
    assert created.status_code == 201, created.text
    hook = created.json()["webhook_id"]
    fake = made_up(hook)
    # Positive control: the owner lists it and reads its deliveries.
    assert client.get(f"/v1/webhooks/{hook}/deliveries", headers=h("submitter")).status_code == 200
    for who in ("other", "reviewer", "auditor"):
        assert hook not in client.get("/v1/webhooks", headers=h(who)).text
        for method, tail in (("GET", "/deliveries"), ("DELETE", "")):
            real = client.request(method, f"/v1/webhooks/{hook}{tail}", headers=h(who))
            made = client.request(method, f"/v1/webhooks/{fake}{tail}", headers=h(who))
            same_refusal(real, made, hook, fake)
    # Nobody else's attempt removed it.
    assert client.get(f"/v1/webhooks/{hook}/deliveries", headers=h("submitter")).status_code == 200
