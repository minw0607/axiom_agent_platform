"""Sealed evidence chains (threat model T-10, ADR 0019).

A hash chain shows that a record was changed only to someone who cannot recompute it, and
anyone with write access to the database can. Each event is also sealed with an HMAC under
a key the database never holds, and the chain's last event must match the job's status, so
a rewritten chain and a chain cut short both fail verification."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.evidence.log import (
    GENESIS,
    EventDraft,
    EvidenceEvent,
    chain,
    event_hash,
    seal_of,
    verify_chain,
)
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, run_once
from test_api import KEYS, SETTINGS_WITH_KEYS, submit

KEY = "seal-key-for-tests"
SEALED = replace(SETTINGS_WITH_KEYS, evidence_seal_key=KEY)


def _events(n: int = 3, key: str | None = KEY) -> list[EvidenceEvent]:
    from datetime import UTC, datetime

    drafts = [
        EventDraft(type="job_submitted", actor="rm", payload={"package_id": "pkg-01"}),
        *[
            EventDraft(type="node_completed", actor="worker", payload={"node": f"n{i}"})
            for i in range(n - 1)
        ],
    ]
    return chain("job_x", drafts, None, datetime(2026, 12, 1, tzinfo=UTC), key)


def _rehash(events: list[EvidenceEvent]) -> list[EvidenceEvent]:
    """What someone with database access but no key can do: recompute every hash."""
    out, prev = [], GENESIS
    for e in events:
        h = event_hash(e.job_id, e.seq, e.type, e.actor, e.at, e.payload, prev)
        out.append(e.model_copy(update={"prev_hash": prev, "hash": h}))
        prev = h
    return out


def test_every_event_is_sealed_over_its_hash() -> None:
    events = _events()
    assert all(e.seal == seal_of(KEY, e.hash) for e in events)
    check = verify_chain(events, KEY)
    assert check.verified and check.sealed == "verified" and check.reason is None


def test_a_rewritten_and_rehashed_chain_fails_on_its_seals() -> None:
    events = _events()
    forged = _rehash(
        [events[0], events[1].model_copy(update={"payload": {"node": "forged"}}), events[2]]
    )
    assert verify_chain(forged).verified  # the hashes alone cannot tell
    check = verify_chain(forged, KEY)
    assert not check.verified and check.sealed == "broken"
    assert check.first_broken_seq == 2
    assert "seal" in (check.reason or "")


def test_a_seal_made_with_another_key_fails() -> None:
    assert verify_chain(_events(key="another-key"), KEY).sealed == "broken"


def test_one_missing_seal_breaks_the_chain() -> None:
    events = _events()
    events[1] = events[1].model_copy(update={"seal": None})
    check = verify_chain(events, KEY)
    assert check.sealed == "broken" and check.first_broken_seq == 2


def test_without_a_key_seals_are_not_evaluated_never_passed() -> None:
    check = verify_chain(_events(), None)
    assert check.verified and check.sealed == "not_evaluated"


def test_a_chain_from_before_seals_is_not_evaluated() -> None:
    check = verify_chain(_events(key=None), KEY)
    assert check.verified and check.sealed == "not_evaluated"


def test_a_chain_with_every_seal_stripped_breaks_when_seals_are_required() -> None:
    """Rewrite an event, recompute the hashes and remove every seal. Without knowing that
    seals are required, that reads as a chain from before seals; with it, it breaks."""
    events = _events()
    forged = _rehash(
        [events[0], events[1].model_copy(update={"payload": {"node": "forged"}}), events[2]]
    )
    stripped = [e.model_copy(update={"seal": None}) for e in forged]
    assert verify_chain(stripped, KEY).sealed == "not_evaluated"  # the gap this closes
    check = verify_chain(stripped, KEY, seals_required=True)
    assert not check.verified and check.sealed == "broken"
    assert check.first_broken_seq == 1
    assert "has no seal" in (check.reason or "")


def test_a_sealed_chain_passes_when_seals_are_required() -> None:
    check = verify_chain(_events(), KEY, seals_required=True)
    assert check.verified and check.sealed == "verified"


def test_requiring_seals_without_a_key_still_does_not_evaluate_them() -> None:
    check = verify_chain(_events(key=None), None, seals_required=True)
    assert check.verified and check.sealed == "not_evaluated"


def test_an_empty_chain_is_never_called_sealed() -> None:
    assert verify_chain([], KEY, seals_required=True).sealed == "not_evaluated"


def test_seals_are_required_unless_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from axiom.settings import Settings

    monkeypatch.delenv("EVIDENCE_SEALS_REQUIRED", raising=False)
    assert Settings.from_env().evidence_seals_required
    monkeypatch.setenv("EVIDENCE_SEALS_REQUIRED", "")  # what compose passes when unset
    assert Settings.from_env().evidence_seals_required
    for off in ("0", "false", "No"):
        monkeypatch.setenv("EVIDENCE_SEALS_REQUIRED", off)
        assert not Settings.from_env().evidence_seals_required


@pytest.mark.parametrize(
    ("status", "complete"),
    [("queued", False), ("approved", False), ("running", None), ("revising", False)],
)
def test_the_last_event_must_match_the_jobs_status(status: str, complete: bool | None) -> None:
    # The chain ends with node_completed, which only a running job can end on.
    check = verify_chain(_events(), KEY, status)
    assert check.complete is complete
    assert check.verified is (complete is not False)


def test_a_chain_cut_short_is_incomplete() -> None:
    events = _events(1)
    assert verify_chain(events, KEY, "queued").complete is True
    assert verify_chain(events, KEY, "approved").complete is False
    assert "approved" in (verify_chain(events, KEY, "approved").reason or "")


# Through the stores and the API.


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore(seal_key=KEY)


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(SEALED, store)) as c:
        yield c


def _drafted(client: TestClient, store: InMemoryJobStore) -> str:
    job_id: str = submit(client).json()["job_id"]
    ctx = build_context(SEALED)
    while asyncio.run(run_once(store, ctx, SEALED)):
        pass
    return job_id


def _evidence(client: TestClient, job_id: str) -> dict:  # type: ignore[type-arg]
    r = client.get(f"/v1/memos/{job_id}/evidence", headers={"X-API-Key": KEYS["auditor"]})
    assert r.status_code == 200
    return r.json()  # type: ignore[no-any-return]


def test_the_store_seals_every_event_it_writes(client: TestClient, store: InMemoryJobStore) -> None:
    job_id = _drafted(client, store)
    events = store.evidence[job_id]
    assert len(events) > 3 and all(e.seal == seal_of(KEY, e.hash) for e in events)
    chain_check = _evidence(client, job_id)["chain"]
    assert chain_check == {
        "verified": True,
        "events": len(events),
        "first_broken_seq": None,
        "sealed": "verified",
        "complete": True,
        "reason": None,
    }


@pytest.mark.pis("PIS-06")
def test_the_api_reports_a_forged_chain(client: TestClient, store: InMemoryJobStore) -> None:
    job_id = _drafted(client, store)
    events = store.evidence[job_id]
    events[1] = events[1].model_copy(update={"actor": "someone-else"})
    store.evidence[job_id] = _rehash(events)
    chain_check = _evidence(client, job_id)["chain"]
    assert chain_check["verified"] is False and chain_check["sealed"] == "broken"


@pytest.mark.pis("PIS-06")
def test_the_api_reports_a_chain_cut_short(client: TestClient, store: InMemoryJobStore) -> None:
    job_id = _drafted(client, store)
    del store.evidence[job_id][-1]  # drop job_awaiting_review
    chain_check = _evidence(client, job_id)["chain"]
    assert chain_check["verified"] is False and chain_check["complete"] is False


def test_the_auditor_dashboard_lists_a_broken_seal(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = _drafted(client, store)
    events = store.evidence[job_id]
    events[0] = events[0].model_copy(update={"seal": "0" * 64})
    r = client.get("/v1/dashboard", headers={"X-API-Key": KEYS["auditor"]})
    text = str(r.json())
    assert job_id in text and "seal" in text


def _strip_and_forge(store: InMemoryJobStore, job_id: str) -> None:
    events = store.evidence[job_id]
    events[1] = events[1].model_copy(update={"actor": "someone-else"})
    store.evidence[job_id] = [e.model_copy(update={"seal": None}) for e in _rehash(events)]


def test_the_api_reports_a_chain_with_every_seal_stripped(
    client: TestClient, store: InMemoryJobStore
) -> None:
    job_id = _drafted(client, store)
    _strip_and_forge(store, job_id)
    chain_check = _evidence(client, job_id)["chain"]
    assert chain_check["verified"] is False and chain_check["sealed"] == "broken"
    assert "has no seal" in chain_check["reason"]
    r = client.get("/v1/dashboard", headers={"X-API-Key": KEYS["auditor"]})
    assert job_id in str(r.json())


def test_switching_seals_off_reads_unsealed_chains_as_older_than_seals(
    store: InMemoryJobStore,
) -> None:
    """For a store that still holds jobs from before seals (EVIDENCE_SEALS_REQUIRED=0)."""
    lenient = replace(SEALED, evidence_seals_required=False)
    with TestClient(create_app(lenient, store)) as c:
        job_id = _drafted(c, store)
        _strip_and_forge(store, job_id)
        chain_check = _evidence(c, job_id)["chain"]
    assert chain_check["verified"] is True and chain_check["sealed"] == "not_evaluated"


# Rotating the seal key (ADR 0019): a retired key verifies what it sealed, never seals.


def _rotated(old: str = "old-seal-key", new: str = KEY) -> list[EvidenceEvent]:
    """A job begun under the old key and finished under the new one."""
    from datetime import UTC, datetime

    first = _events(2, key=old)
    more = chain(
        "job_x",
        [EventDraft(type="node_completed", actor="worker", payload={"node": "after"})],
        first[-1],
        datetime(2026, 12, 2, tzinfo=UTC),
        new,
    )
    return first + more


def test_a_retired_key_still_verifies_what_it_sealed() -> None:
    events = _rotated()
    assert verify_chain(events, KEY, seals_required=True).sealed == "broken"
    check = verify_chain(events, KEY, seals_required=True, retired_keys=("old-seal-key",))
    assert check.verified and check.sealed == "verified"
    # A key that sealed nothing here does not help.
    assert verify_chain(events, KEY, retired_keys=("unrelated",)).sealed == "broken"


def test_a_retired_key_alone_checks_nothing() -> None:
    from axiom.settings import Settings

    settings = Settings(evidence_seal_keys_retired=("old-seal-key",))
    assert settings.seal_keys_retired == ()
    assert replace(settings, evidence_seal_key=KEY).seal_keys_retired == ("old-seal-key",)
    with pytest.raises(ValueError, match="also listed as retired"):
        Settings(evidence_seal_key=KEY, evidence_seal_keys_retired=(KEY,))


def test_retired_keys_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from axiom.settings import Settings

    monkeypatch.setenv("EVIDENCE_SEAL_KEY", KEY)
    monkeypatch.setenv("EVIDENCE_SEAL_KEYS_RETIRED", " old-1, ,old-2 ")
    monkeypatch.setenv("WEBHOOK_SIGNING_KEY", "hook-key")
    monkeypatch.setenv("WEBHOOK_SIGNING_KEYS_RETIRED", "hook-old")
    s = Settings.from_env()
    assert s.evidence_seal_keys_retired == ("old-1", "old-2")
    assert s.webhook_signing_key == "hook-key"
    assert s.webhook_signing_keys_retired == ("hook-old",)


def test_the_api_and_dashboard_accept_a_retired_key(store: InMemoryJobStore) -> None:
    rotated = replace(SEALED, evidence_seal_key="new-seal-key")
    with TestClient(create_app(SEALED, store)) as c:
        job_id = _drafted(c, store)
    # The key changed after the job was drafted: without the old key its seals read broken.
    with TestClient(create_app(rotated, store)) as c:
        assert _evidence(c, job_id)["chain"]["sealed"] == "broken"
        board = c.get("/v1/dashboard", headers={"X-API-Key": KEYS["auditor"]}).json()
        assert job_id in str(board)
    with TestClient(create_app(replace(rotated, evidence_seal_keys_retired=(KEY,)), store)) as c:
        chain_check = _evidence(c, job_id)["chain"]
        assert chain_check["verified"] is True and chain_check["sealed"] == "verified"
        board = c.get("/v1/dashboard", headers={"X-API-Key": KEYS["auditor"]}).json()
        assert job_id not in str(board)
