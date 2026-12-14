"""The app registry and per-app routes (ADR 0016, steps 1b and 2c)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.apps.credit_memo import APP
from axiom.core.app import App
from axiom.core.registry import AppConfigError, enabled_apps, load_apps
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, error_codes, run_once
from test_api import KEYS, SETTINGS_WITH_KEYS

ROUTE = "/v1/apps/credit_memo/jobs"


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore()


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SETTINGS_WITH_KEYS, store)) as c:
        yield c


def h(who: str, key: str | None = None) -> dict[str, str]:
    return {"X-API-Key": KEYS[who]} | ({"Idempotency-Key": key} if key else {})


def work(store: InMemoryJobStore) -> None:
    ctx = {"credit_memo": build_context(SETTINGS_WITH_KEYS)}
    while asyncio.run(run_once(store, ctx, SETTINGS_WITH_KEYS)):
        pass


def test_the_credit_memo_meets_the_app_contract() -> None:
    assert isinstance(APP, App)
    assert enabled_apps()["credit_memo"] is APP
    assert list(enabled_apps()) == ["credit_memo", "model_review"]
    assert error_codes(APP)["IntakeError"] == "invalid_package"
    assert error_codes(APP)["GuardrailFailed"] == "guardrail_failed"


def test_an_app_package_without_a_contract_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "apps.yaml"
    config.write_text("version: 1\napps:\n  - credit_memo: axiom.apps.credit_memo.domain\n")
    with pytest.raises(AppConfigError, match="App protocol"):
        load_apps(config)


def test_apps_are_listed_with_their_role_names(client: TestClient) -> None:
    r = client.get("/v1/apps", headers=h("auditor"))
    assert r.status_code == 200
    assert r.json() == [
        {
            "app_id": "credit_memo",
            "title": "Credit memo",
            "noun": "memo",
            "roles": {
                "submitter": "Relationship manager",
                "reviewer": "Credit officer",
                "auditor": "Auditor",
            },
        },
        {
            "app_id": "model_review",
            "title": "Model documentation review",
            "noun": "report",
            "roles": {
                "submitter": "Model owner",
                "reviewer": "Model validator",
                "auditor": "Auditor",
            },
        },
    ]
    assert client.get("/v1/apps").status_code == 401


@pytest.mark.pis("PIS-11")
def test_a_job_submitted_on_the_app_route_runs_and_is_the_same_job_on_v1_memos(
    client: TestClient, store: InMemoryJobStore
) -> None:
    r = client.post(ROUTE, json={"package_id": "pkg-01"}, headers=h("submitter", "k-app"))
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert r.headers["Location"] == f"{ROUTE}/{job_id}"
    assert store.jobs[job_id].app_id == "credit_memo"
    work(store)
    on_app = client.get(f"{ROUTE}/{job_id}", headers=h("reviewer")).json()
    on_memos = client.get(f"/v1/memos/{job_id}", headers=h("reviewer")).json()
    assert on_app == on_memos
    assert on_app["status"] == "awaiting_review" and on_app["memo"]
    listed = client.get(ROUTE, headers=h("reviewer")).json()["items"]
    assert [j["job_id"] for j in listed] == [job_id]
    events = client.get(f"{ROUTE}/{job_id}/evidence", headers=h("auditor")).json()["events"]
    assert events[0]["type"] == "job_submitted"
    assert events[0]["payload"]["app_id"] == "credit_memo"


@pytest.mark.pis("PIS-01")
def test_another_apps_job_is_not_found_on_the_credit_memo_routes(
    client: TestClient, store: InMemoryJobStore
) -> None:
    other = asyncio.run(store.submit("rm-alex", "k-x", "h", "pkg-01", None, "other_app"))
    assert other.job is not None
    job_id = other.job.job_id
    for path in (f"{ROUTE}/{job_id}", f"/v1/memos/{job_id}"):
        assert client.get(path, headers=h("reviewer")).status_code == 404
    assert client.get(f"/v1/memos/{job_id}/evidence", headers=h("auditor")).status_code == 404
    review = client.post(
        f"/v1/memos/{job_id}/review",
        json={"decision": "approve"},
        headers=h("reviewer", "k-r"),
    )
    assert review.status_code == 404
    assert client.get("/v1/memos", headers=h("reviewer")).json()["items"] == []


def test_each_app_route_has_the_apps_own_schemas(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    for path in (ROUTE, "/v1/memos"):
        body = spec["paths"][path]["post"]["requestBody"]["content"]["application/json"]
        assert body["schema"]["$ref"].endswith("/MemoRequest")
        job = spec["paths"][f"{path}/{{job_id}}"]["get"]["responses"]["200"]["content"]
        assert job["application/json"]["schema"]["$ref"].endswith("/MemoJob")
    assert (
        "pkg-01" in spec["components"]["schemas"]["MemoRequest"]["properties"]["package_id"]["enum"]
    )


def test_each_app_has_its_own_prompts_recordings_and_settings() -> None:
    from axiom.settings import Settings
    from conftest import SETTINGS

    live = Settings()
    assert live.app_prompts_dir("credit_memo") == live.prompts_dir / "credit_memo"
    assert (live.app_prompts_dir("credit_memo") / "drafter").is_dir()
    assert (live.app_recordings_dir("credit_memo") / "intake").is_dir()
    assert (live.app_config_dir("credit_memo") / "policy_thresholds.yaml").is_file()
    assert (SETTINGS.app_recordings_dir("credit_memo") / "drafter").is_dir()  # test fixtures
    # Every folder under a shared root belongs to an app package.
    packages = {p.name for p in (Path(__file__).parents[1] / "src/axiom/apps").iterdir()}
    for root in (live.prompts_dir, live.recordings_dir, live.config_dir / "apps"):
        assert {p.name for p in root.iterdir() if p.is_dir()} <= packages, root
    assert not (live.config_dir / "policy_thresholds.yaml").exists()


def test_the_core_decision_rail_has_no_phrases_of_its_own() -> None:
    from axiom.apps.credit_memo.guardrails import DECISION_LANGUAGE, controls
    from axiom.core.types import Citation, Claim
    from axiom.guardrails import Subject, default_controls
    from axiom.guardrails.output import RAILS, decision_language

    assert "decision_language" not in RAILS
    claim = Claim(text="The loan is approved.", citations=(Citation(doc_id="d", locator="line 1"),))

    class Section:
        heading = "Recommendation"
        claims = (claim,)

    class Draft:
        sections = (Section(),)

    subject = Subject(job_id="j", node="drafter", draft=Draft())
    core = asyncio.run(decision_language({}).check(subject))
    assert core.outcome == "not_evaluated"
    assert asyncio.run(DECISION_LANGUAGE.check(subject)).outcome == "triggered"
    names = [c.name for c in controls()]
    assert names == [c.name for c in default_controls()]
    assert controls()[names.index("decision_language")] is DECISION_LANGUAGE
