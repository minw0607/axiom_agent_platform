"""PIS-10, browser rendering: text from a document can never run in a reviewer's browser.

A document line carrying markup reaches the API as plain JSON text. The API's responses say
they are JSON and forbid sniffing; the review page builds every node with textContent-style
calls under a strict policy, and never turns API data into a link.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import REVIEW_PAGE, create_app
from axiom.jobs.store import InMemoryJobStore
from test_api import KEYS, SETTINGS_WITH_KEYS, submit

pytestmark = pytest.mark.pis("PIS-10")

PLANTED = '<script>alert("x")</script><img src=x onerror="alert(1)">'


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS_WITH_KEYS, store)) as c:
        yield c


def test_markup_from_a_document_comes_back_as_json_text(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit(client).json()["job_id"]
    # As if a document's line had reached the job's public error text.
    store.jobs[job_id] = store.jobs[job_id].model_copy(
        update={"status": "failed", "error": PLANTED}
    )
    for who in ("submitter", "reviewer", "auditor"):
        r = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS[who]})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/json")
        assert r.headers["x-content-type-options"] == "nosniff"
        # Either the platform withholds the text, or it is a value inside JSON, never markup.
        assert r.json()["job_id"] == job_id
        assert "<script" not in r.text.split('"', 1)[0]


def test_every_api_response_forbids_sniffing(client: TestClient) -> None:
    for path, headers in (
        ("/v1/health", {}),
        ("/v1/memos", {}),
        ("/v1/memos", {"X-API-Key": KEYS["submitter"]}),
        ("/v1/memos/nope", {"X-API-Key": KEYS["submitter"]}),
        ("/openapi.json", {}),
    ):
        r = client.get(path, headers=headers)
        assert r.headers.get("x-content-type-options") == "nosniff", path


def test_the_page_never_makes_a_link_or_a_url_from_api_data() -> None:
    js = (REVIEW_PAGE / "review.js").read_text()
    assert "href" not in js
    assert not re.search(r"\.(src|action|formAction)\s*=(?!=)", js)
    assert "location.assign" not in js and "window.open" not in js
    # The one place a URL from the API is shown, it is shown as text.
    assert 'el("div", { class: "url" }, p.source_url)' in js
