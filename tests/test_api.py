"""API contract: 202 + Location, idempotency, roles, problem+json, and no model names."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, run_once
from conftest import SETTINGS

KEYS = {"submitter": "sub-key-a", "other": "sub-key-b", "reviewer": "rev-key", "auditor": "aud-key"}
SETTINGS_WITH_KEYS = replace(
    SETTINGS,
    mode="demo",
    gkn_mcp_url=None,
    submitter_keys={KEYS["submitter"]: "rm-alex", KEYS["other"]: "rm-blair"},
    reviewer_keys={KEYS["reviewer"]: "co-casey"},
    auditor_keys={KEYS["auditor"]: "audit-dana"},
)
PROBLEM = "application/problem+json"


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS_WITH_KEYS, store)) as c:
        yield c


def submit(
    client: TestClient, package_id: str = "pkg-01", key: str = "k-1", who: str = "submitter"
):  # type: ignore[no-untyped-def]
    return client.post(
        "/v1/memos",
        json={"package_id": package_id},
        headers={"X-API-Key": KEYS[who], "Idempotency-Key": key},
    )


def work(store: InMemoryJobStore) -> None:
    ctx = build_context(SETTINGS_WITH_KEYS)
    while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
        pass


def test_submit_returns_202_with_location(client: TestClient) -> None:
    r = submit(client)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "queued"
    assert r.headers["Location"] == f"/v1/memos/{body['job_id']}" == body["links"]["self"]


def test_polling_returns_a_draft_with_sourced_figures(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit(client).json()["job_id"]
    queued = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]})
    assert queued.json()["status"] == "queued" and queued.json()["memo"] is None
    work(store)
    r = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "awaiting_review"
    memo = body["memo"]
    assert memo["draft_recommendation"] == "approve"
    assert memo["disclaimer"].startswith("Draft for credit officer review")
    revenue = memo["figures"]["2025"]["revenue"]
    assert revenue == {
        "value": "13801200",
        "source": {"doc_id": "pkg-01-income_statement", "line": 8},
    }
    assert next(s["heading"] for s in memo["sections"]) == "Borrower and request"
    assert {f["outcome"] for f in memo["findings"]} >= {"passed", "not_evaluated"}
    assert all(
        set(f) == {"rule_id", "policy_ref", "outcome", "severity", "message", "citations"}
        for f in memo["findings"]
    )
    assert all(c["citations"] for c in memo["sections"][1]["claims"])


@pytest.mark.pis("PIS-12")
def test_responses_never_name_models_agents_or_prompts(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit(client).json()["job_id"]
    work(store)
    text = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]}).text
    for word in (
        "model_calls",
        "alias",
        "prompt",
        "intake",
        "drafter",
        "analyst",
        "scripted",
        "rule_engine",
        "compliance_reviewer",
    ):
        assert word not in text


def test_same_key_same_body_replays(client: TestClient, store: InMemoryJobStore) -> None:
    first = submit(client, key="same")
    second = submit(client, key="same")
    assert second.status_code == 202
    assert second.json()["job_id"] == first.json()["job_id"]
    assert second.headers["Idempotent-Replayed"] == "true"
    assert len(store.jobs) == 1


def test_same_key_different_body_is_rejected(client: TestClient) -> None:
    submit(client, key="same")
    r = submit(client, package_id="pkg-02", key="same")
    assert r.status_code == 422
    assert r.headers["content-type"] == PROBLEM
    assert r.json()["type"].endswith("#idempotency-key-reused")


@pytest.mark.pis("PIS-01")
def test_keys_are_scoped_per_submitter(client: TestClient) -> None:
    a = submit(client, key="shared", who="submitter")
    b = submit(client, key="shared", who="other", package_id="pkg-02")
    assert a.json()["job_id"] != b.json()["job_id"]


def test_missing_idempotency_key_is_a_problem(client: TestClient) -> None:
    r = client.post(
        "/v1/memos", json={"package_id": "pkg-01"}, headers={"X-API-Key": KEYS["submitter"]}
    )
    assert r.status_code == 400
    assert r.headers["content-type"] == PROBLEM
    assert r.json()["type"].endswith("#idempotency-key-required")


@pytest.mark.parametrize(
    ("headers", "status", "slug"),
    [
        ({}, 401, "unauthorized"),
        ({"X-API-Key": "wrong"}, 401, "unauthorized"),
        ({"X-API-Key": KEYS["reviewer"]}, 403, "forbidden"),
        ({"X-API-Key": KEYS["auditor"]}, 403, "forbidden"),
    ],
)
@pytest.mark.pis("PIS-07")
def test_only_submitters_can_submit(
    client: TestClient, headers: dict[str, str], status: int, slug: str
) -> None:
    r = client.post(
        "/v1/memos", json={"package_id": "pkg-01"}, headers={**headers, "Idempotency-Key": "x"}
    )
    assert r.status_code == status
    assert r.json()["type"].endswith(f"#{slug}")


@pytest.mark.pis("PIS-08")
def test_unknown_and_malformed_packages(client: TestClient) -> None:
    assert submit(client, package_id="pkg-99").json()["type"].endswith("#unknown-package")
    r = submit(client, package_id="../../etc/passwd", key="k-2")
    assert r.status_code == 422
    assert r.json()["type"].endswith("#invalid-request")


@pytest.mark.pis("PIS-07", "PIS-08")
def test_extra_fields_are_rejected(client: TestClient) -> None:
    r = client.post(
        "/v1/memos",
        json={"package_id": "pkg-01", "model": "something"},
        headers={"X-API-Key": KEYS["submitter"], "Idempotency-Key": "k"},
    )
    assert r.status_code == 422


@pytest.mark.pis("PIS-01")
def test_submitters_see_only_their_own_jobs(client: TestClient) -> None:
    job_id = submit(client).json()["job_id"]
    assert (
        client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["other"]}).status_code == 404
    )
    assert (
        client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["reviewer"]}).status_code
        == 200
    )


@pytest.mark.pis("PIS-01")
def test_unknown_job_is_a_problem(client: TestClient) -> None:
    r = client.get("/v1/memos/job_nope", headers={"X-API-Key": KEYS["auditor"]})
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM


@pytest.mark.pis("PIS-08")
def test_oversized_body_is_rejected(client: TestClient) -> None:
    r = client.post(
        "/v1/memos",
        content=b"x" * (70 * 1024),
        headers={
            "X-API-Key": KEYS["submitter"],
            "Idempotency-Key": "k",
            "content-type": "application/json",
        },
    )
    assert r.status_code == 413
    assert r.json()["type"].endswith("#payload-too-large")


@pytest.mark.pis("PIS-05", "PIS-12")
def test_failed_job_reports_only_a_public_reason(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = submit(client).json()["job_id"]
    asyncio.run(
        store.finish(
            job_id, "failed", {"error": "AgentOutputError: drafter ..."}, "output_validation_failed"
        )
    )
    body = client.get(f"/v1/memos/{job_id}", headers={"X-API-Key": KEYS["submitter"]}).json()
    assert body["status"] == "failed"
    assert body["error"] == {"code": "output_validation_failed"}
    assert "drafter" not in str(body)


def test_health_and_ready(client: TestClient) -> None:
    assert client.get("/v1/health").json() == {"status": "ok"}
    assert client.get("/v1/ready").json() == {"status": "ready"}


@pytest.mark.pis("PIS-12")
def test_openapi_documents_the_contract(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    assert "/v1/memos" in spec["paths"]
    assert "202" in spec["paths"]["/v1/memos"]["post"]["responses"]


# Evidence bundle -------------------------------------------------------------------


@pytest.mark.pis("PIS-01", "PIS-12")
@pytest.mark.parametrize("who", ["submitter", "reviewer"])
def test_evidence_is_for_auditors_only(client: TestClient, who: str) -> None:
    job_id = submit(client).json()["job_id"]
    r = client.get(f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS[who]})
    assert r.status_code == 403
    assert r.json()["type"].endswith("#forbidden")


@pytest.mark.pis("PIS-06")
def test_evidence_bundle_reconstructs_the_run(client: TestClient, store: InMemoryJobStore) -> None:
    job_id = submit(client).json()["job_id"]
    work(store)
    r = client.get(f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]})
    assert r.status_code == 200
    bundle = r.json()
    assert bundle["submitter"] == "rm-alex" and bundle["policy_version"] == "CP-2026.2"
    assert bundle["chain"] == {
        "verified": True,
        "events": len(bundle["events"]),
        "first_broken_seq": None,
        # No seal key in these settings: seals are not evaluated, never passed.
        "sealed": "not_evaluated",
        "complete": True,
        "reason": None,
    }
    assert {c["node"] for c in bundle["model_calls"]} == {
        "intake",
        "analyst",
        "drafter",
        "compliance",
    }
    assert {p["collection"] for p in bundle["retrieved"]} == {"job", "lending_refs"}
    assert all(c["alias"] and c["prompt_sha256"] for c in bundle["model_calls"])
    assert bundle["citations"] and bundle["source_hashes"]
    assert bundle["events"][0]["type"] == "job_submitted"


@pytest.mark.pis("PIS-06")
def test_evidence_shows_a_tampered_chain(client: TestClient, store: InMemoryJobStore) -> None:
    job_id = submit(client).json()["job_id"]
    work(store)
    events = store.evidence[job_id]
    events[2] = events[2].model_copy(update={"payload": {"edited": True}})
    bundle = client.get(
        f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]}
    ).json()
    assert bundle["chain"]["verified"] is False and bundle["chain"]["first_broken_seq"] == 3


def test_evidence_for_unknown_job_is_not_found(client: TestClient) -> None:
    r = client.get("/v1/memos/job_nope/evidence", headers={"X-API-Key": KEYS["auditor"]})
    assert r.status_code == 404


def test_docs_page_offers_api_key_authorization(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    scheme = spec["components"]["securitySchemes"]["APIKeyHeader"]
    assert scheme == {**scheme, "type": "apiKey", "in": "header", "name": "X-API-Key"}
    review = spec["paths"]["/v1/memos/{job_id}/review"]["post"]
    assert review["security"] == [{"APIKeyHeader": []}]
    assert "security" not in spec["paths"]["/v1/health"]["get"]


def test_demo_mode_offers_every_package_with_live_recordings(store: InMemoryJobStore) -> None:
    """The live recordings cover the whole catalog, so the keyless demo offers all 25."""
    live = replace(SETTINGS_WITH_KEYS, recordings_override=SETTINGS.data_dir / "recorded")
    with TestClient(create_app(live, store)) as c:
        h = {"X-API-Key": KEYS["submitter"]}
        listed = [p["package_id"] for p in c.get("/v1/packages", headers=h).json()]
        assert listed == [f"pkg-{i:02d}" for i in range(1, 26)]


def test_demo_mode_offers_only_packages_it_can_replay(
    store: InMemoryJobStore, tmp_path: Path
) -> None:
    """A package with no recorded run is neither listed nor accepted in demo mode."""
    (tmp_path / "credit_memo" / "intake" / "v2" / "pkg-10").mkdir(parents=True)
    partial = replace(SETTINGS_WITH_KEYS, recordings_override=tmp_path)
    with TestClient(create_app(partial, store)) as c:
        h = {"X-API-Key": KEYS["submitter"]}
        listed = [p["package_id"] for p in c.get("/v1/packages", headers=h).json()]
        assert listed == ["pkg-10"]
        r = c.post(
            "/v1/memos", json={"package_id": "pkg-11"}, headers={**h, "Idempotency-Key": "k-11"}
        )
        assert r.status_code == 422 and r.headers["content-type"].startswith(PROBLEM)
        assert r.json()["type"].endswith("package-not-recorded")
        ok = c.post(
            "/v1/memos", json={"package_id": "pkg-10"}, headers={**h, "Idempotency-Key": "k-10"}
        )
        assert ok.status_code == 202


def test_daily_cap_refuses_new_jobs_but_replays_old_ones(store: InMemoryJobStore) -> None:
    capped = replace(SETTINGS_WITH_KEYS, daily_job_cap=2)
    with TestClient(create_app(capped, store)) as c:
        assert submit(c, key="k-1").status_code == 202
        assert submit(c, key="k-2", who="other").status_code == 202
        r = submit(c, key="k-3")
        assert r.status_code == 429 and r.headers["content-type"] == PROBLEM
        assert r.json()["type"].endswith("#daily-cap-reached")
        assert 0 < int(r.headers["Retry-After"]) <= 86401
        replay = submit(c, key="k-1")
        assert replay.status_code == 202 and replay.headers["Idempotent-Replayed"] == "true"
    assert len(store.jobs) == 2


def test_no_cap_by_default(client: TestClient) -> None:
    assert SETTINGS_WITH_KEYS.daily_job_cap is None
    for i in range(5):
        assert submit(client, key=f"k-{i}").status_code == 202


def test_cap_setting_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    from axiom.settings import Settings

    monkeypatch.setenv("AXIOM_DAILY_JOB_CAP", "25")
    assert Settings.from_env().daily_job_cap == 25
    monkeypatch.setenv("AXIOM_DAILY_JOB_CAP", "0")
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env()
