"""Webhooks (ADR 0020, threat model T-15): registration rules, SSRF checks, signatures,
the outbox, delivery with retries, and the routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.jobs.store import InMemoryJobStore
from axiom.jobs.worker import build_context, run_once
from axiom.webhooks import delivery as delivery_module
from axiom.webhooks.delivery import RETRY_SECONDS, body_and_headers, deliver_due, https_sender
from axiom.webhooks.destination import (
    Destination,
    DestinationRefused,
    is_public,
    parse,
    public_addresses,
)
from axiom.webhooks.models import Delivery, Webhook
from axiom.webhooks.signing import HEADER, signature, verify, webhook_secret
from test_api import KEYS, SETTINGS_WITH_KEYS, submit

HOSTS = frozenset({"hooks.example.com"})
KEY = "server-key-for-tests"
SEAL = "seal-key-for-tests"
ON = replace(SETTINGS_WITH_KEYS, webhook_hosts=HOSTS, webhook_signing_key=KEY)
PUBLIC = "93.184.216.34"


# Registration rules -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://hooks.example.com/x", "https"),
        ("https://user:pw@hooks.example.com/x", "credentials"),
        ("https://hooks.example.com/x#frag", "fragment"),
        ("https://other.example.com/x", "allow-list"),
        ("https://hooks.example.com.evil.test/x", "allow-list"),
        ("https:///x", "no host"),
        ("https://hooks.example.com:99999/x", "not valid"),
        ("https://hooks.example.com/" + "a" * 2100, "longer"),
    ],
)
def test_registration_refuses(url: str, reason: str) -> None:
    with pytest.raises(DestinationRefused, match=reason):
        parse(url, HOSTS)


def test_registration_accepts_an_allowed_https_url() -> None:
    d = parse("https://Hooks.Example.com.:8443/axiom?team=credit", HOSTS)
    assert (d.host, d.port, d.path) == ("hooks.example.com", 8443, "/axiom?team=credit")


@pytest.mark.pis("PIS-09")
def test_no_allowed_hosts_refuses_everything() -> None:
    with pytest.raises(DestinationRefused, match="no webhook hosts"):
        parse("https://hooks.example.com/x", frozenset())


# Send-time SSRF checks --------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.5",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
    ],
)
@pytest.mark.pis("PIS-09")
def test_internal_addresses_are_not_public(address: str) -> None:
    assert not is_public(address)


def test_a_public_address_is_public() -> None:
    assert is_public(PUBLIC) and is_public("2606:2800:220:1::1")


DEST = Destination(url="https://hooks.example.com/x", host="hooks.example.com", port=443, path="/x")


@pytest.mark.pis("PIS-09")
def test_one_private_answer_refuses_the_host() -> None:
    with pytest.raises(DestinationRefused, match="not public"):
        public_addresses(DEST, lambda h, p: [PUBLIC, "10.0.0.7"])
    assert public_addresses(DEST, lambda h, p: [PUBLIC]) == [PUBLIC]


def test_a_host_that_does_not_resolve_is_refused() -> None:
    def fail(h: str, p: int) -> list[str]:
        raise OSError("nxdomain")

    with pytest.raises(DestinationRefused, match="does not resolve"):
        public_addresses(DEST, fail)


@pytest.mark.pis("PIS-09")
def test_the_sender_connects_to_the_checked_address_and_keeps_the_host_for_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_post(self: Any, url: str, **kwargs: Any) -> Any:
        seen.update(url=url, **kwargs, follow=self.follow_redirects, trust=self._trust_env)

        class R:
            status_code = 204

        return R()

    monkeypatch.setattr(delivery_module.httpx.AsyncClient, "post", fake_post)
    code = asyncio.run(https_sender(DEST, PUBLIC, {"X": "1"}, b"{}"))
    assert code == 204
    assert seen["url"] == f"https://{PUBLIC}:443/x"
    assert seen["headers"]["Host"] == "hooks.example.com"
    assert seen["extensions"] == {"sni_hostname": "hooks.example.com"}
    assert seen["follow"] is False and seen["trust"] is False
    asyncio.run(https_sender(DEST, "2606:2800:220:1::1", {}, b"{}"))
    assert seen["url"] == "https://[2606:2800:220:1::1]:443/x"


# Signatures -------------------------------------------------------------------------------


def test_signatures_verify_and_tampering_fails() -> None:
    secret = webhook_secret(KEY, "whk_1")
    assert secret == webhook_secret(KEY, "whk_1") != webhook_secret(KEY, "whk_2")
    assert secret != webhook_secret("another-key", "whk_1")
    header = signature(secret, 1_000, b'{"a":1}')
    assert verify(secret, header, b'{"a":1}', now=1_010)
    assert not verify(secret, header, b'{"a":2}', now=1_010)
    assert not verify(secret, header, b'{"a":1}', now=2_000)  # too old: a replay
    assert not verify(webhook_secret(KEY, "whk_2"), header, b'{"a":1}', now=1_010)
    assert not verify(secret, "garbage", b"", now=1_000)


def test_after_a_rotation_both_the_old_and_the_new_secret_verify() -> None:
    new, old = webhook_secret(KEY, "whk_1"), webhook_secret("retired-key", "whk_1")
    header = signature(new, 1_000, b"{}", old)
    assert header.count("v1=") == 2
    assert verify(new, header, b"{}", now=1_000) and verify(old, header, b"{}", now=1_000)
    assert not verify(webhook_secret("third-key", "whk_1"), header, b"{}", now=1_000)
    # One timestamp only: a second t= cannot widen the replay window.
    assert not verify(new, header.replace("t=1000", "t=1000,t=5"), b"{}", now=1_000)
    assert not verify(new, "t=1000", b"{}", now=1_000)


def test_deliveries_sign_with_the_retired_keys_too() -> None:
    webhook = Webhook(
        webhook_id="whk_1",
        owner="rm",
        role="submitter",
        url="https://hooks.example.com/axiom",
        events=["awaiting_review"],
        created_at=datetime.now(UTC),
    )
    now = datetime.now(UTC)
    delivery = Delivery(
        delivery_id="dlv_1",
        webhook_id="whk_1",
        job_id="job_1",
        app_id="credit_memo",
        status="awaiting_review",
        created_at=now,
        updated_at=now,
    )
    body, headers = body_and_headers(delivery, webhook, KEY, 1_000, ("retired-key",))
    for key in (KEY, "retired-key"):
        assert verify(webhook_secret(key, "whk_1"), headers[HEADER], body, now=1_000), key


def test_the_signing_key_is_never_a_seal_key() -> None:
    for seal, retired in ((KEY, ()), ("other", (KEY,))):
        with pytest.raises(ValueError, match="must not be an evidence seal key"):
            replace(ON, evidence_seal_key=seal, evidence_seal_keys_retired=retired)
    with pytest.raises(ValueError, match="also listed as retired"):
        replace(ON, webhook_signing_keys_retired=(KEY,))


# Routes -----------------------------------------------------------------------------------


@pytest.fixture
def store() -> InMemoryJobStore:
    return InMemoryJobStore(seal_key=SEAL)


@pytest.fixture
def client(store: InMemoryJobStore) -> Iterator[TestClient]:
    with TestClient(create_app(ON, store)) as c:
        yield c


def register(client: TestClient, who: str = "submitter", **body: Any):  # type: ignore[no-untyped-def]
    body.setdefault("url", "https://hooks.example.com/axiom")
    return client.post("/v1/webhooks", json=body, headers={"X-API-Key": KEYS[who]})


def test_webhooks_are_off_without_hosts_or_a_key(store: InMemoryJobStore) -> None:
    for settings in (SETTINGS_WITH_KEYS, replace(ON, webhook_signing_key=None)):
        with TestClient(create_app(settings, store)) as c:
            r = register(c)
            assert r.status_code == 403 and r.json()["type"].endswith("#webhooks-not-enabled")


def test_register_list_and_delete(client: TestClient) -> None:
    r = register(client, events=["awaiting_review"], app_id="credit_memo")
    assert r.status_code == 201, r.text
    created = r.json()
    assert r.headers["Location"] == f"/v1/webhooks/{created['webhook_id']}"
    assert created["secret"] == webhook_secret(KEY, created["webhook_id"])
    assert created["events"] == ["awaiting_review"] and created["app_id"] == "credit_memo"
    listed = client.get("/v1/webhooks", headers={"X-API-Key": KEYS["submitter"]}).json()
    assert [w["webhook_id"] for w in listed] == [created["webhook_id"]]
    assert "secret" not in listed[0]  # shown once
    # Another key cannot see or delete it.
    other = {"X-API-Key": KEYS["other"]}
    assert client.get("/v1/webhooks", headers=other).json() == []
    assert client.delete(f"/v1/webhooks/{created['webhook_id']}", headers=other).status_code == 404
    mine = {"X-API-Key": KEYS["submitter"]}
    assert client.delete(f"/v1/webhooks/{created['webhook_id']}", headers=mine).status_code == 204
    assert client.get("/v1/webhooks", headers=mine).json() == []


@pytest.mark.parametrize(
    ("body", "slug"),
    [
        ({"url": "http://hooks.example.com/x"}, "invalid-request"),
        ({"url": "https://u:p@hooks.example.com/x"}, "invalid-request"),
        ({"url": "https://169.254.169.254/latest"}, "webhook-url-not-allowed"),
        ({"url": "https://other.example.com/x"}, "webhook-url-not-allowed"),
        ({"app_id": "nope"}, "invalid-request"),
        ({"events": []}, "invalid-request"),
        ({"events": ["running"]}, "invalid-request"),
        ({"events": ["failed", "failed"]}, "invalid-request"),
        ({"secret": "mine"}, "invalid-request"),
    ],
)
def test_bad_registrations_are_refused(client: TestClient, body: dict, slug: str) -> None:  # type: ignore[type-arg]
    r = register(client, **body)
    status = 403 if slug == "webhook-url-not-allowed" else 422
    assert r.status_code == status and r.json()["type"].endswith(f"#{slug}"), r.text


def test_a_key_may_register_at_most_five(client: TestClient) -> None:
    for _ in range(5):
        assert register(client).status_code == 201
    r = register(client)
    assert r.status_code == 409 and r.json()["type"].endswith("#webhook-limit")


# The outbox and delivery ------------------------------------------------------------------


class Receiver:
    """Stands in for the client's endpoint, and for DNS."""

    def __init__(self, codes: list[int] | None = None, address: str = PUBLIC) -> None:
        self.codes = codes or [204]
        self.address = address
        self.got: list[tuple[str, dict[str, str], bytes]] = []

    async def send(
        self, dest: Destination, address: str, headers: dict[str, str], body: bytes
    ) -> int:
        self.got.append((address, headers, body))
        return self.codes[min(len(self.got), len(self.codes)) - 1]

    def resolve(self, host: str, port: int) -> list[str]:
        return [self.address]


def deliver(store: InMemoryJobStore, receiver: Receiver, settings: Any = ON) -> int:
    return asyncio.run(deliver_due(store, settings, receiver.send, receiver.resolve))


def drafted(
    client: TestClient, store: InMemoryJobStore, who: str = "submitter", key: str = "k-1"
) -> str:
    job_id: str = submit(client, key=key, who=who).json()["job_id"]
    ctx = build_context(ON)
    while asyncio.run(run_once(store, ctx, ON)):
        pass
    return job_id


@pytest.mark.pis("PIS-01")
def test_a_webhook_hears_only_jobs_its_owner_can_list(
    client: TestClient, store: InMemoryJobStore
) -> None:
    mine = register(client).json()
    theirs = register(client, who="other").json()
    officer = register(client, who="reviewer", app_id="credit_memo").json()
    elsewhere = register(client, who="auditor", app_id="model_review").json()
    job_id = drafted(client, store)
    heard = {d.webhook_id for d in store.deliveries.values()}
    assert heard == {mine["webhook_id"], officer["webhook_id"]}
    assert theirs["webhook_id"] not in heard and elsewhere["webhook_id"] not in heard
    assert {d.job_id for d in store.deliveries.values()} == {job_id}
    assert {d.status for d in store.deliveries.values()} == {"awaiting_review"}


@pytest.mark.pis("PIS-05")
def test_a_delivery_is_signed_and_says_only_what_changed(
    client: TestClient, store: InMemoryJobStore
) -> None:
    created = register(client).json()
    job_id = drafted(client, store)
    receiver = Receiver()
    assert deliver(store, receiver) == 1
    address, headers, body = receiver.got[0]
    assert address == PUBLIC
    now = int(datetime.now(UTC).timestamp())
    assert verify(created["secret"], headers[HEADER], body, now)
    sent = json.loads(body)
    assert sent["job_id"] == job_id and sent["status"] == "awaiting_review"
    assert sent["links"] == {"job": f"/v1/apps/credit_memo/jobs/{job_id}"}
    assert set(sent) == {
        "type",
        "delivery_id",
        "webhook_id",
        "job_id",
        "app_id",
        "status",
        "occurred_at",
        "links",
    }  # no memo content, no names
    assert deliver(store, receiver) == 0  # delivered once
    rows = client.get(
        f"/v1/webhooks/{created['webhook_id']}/deliveries",
        headers={"X-API-Key": KEYS["submitter"]},
    ).json()
    assert rows[0]["state"] == "delivered" and rows[0]["last_status_code"] == 204


def test_failures_are_retried_on_a_schedule_then_given_up(
    client: TestClient, store: InMemoryJobStore
) -> None:
    register(client)
    drafted(client, store)
    receiver = Receiver(codes=[500])
    for attempt in range(1, len(RETRY_SECONDS) + 2):
        assert deliver(store, receiver) == 1
        [d] = store.deliveries.values()
        assert d.attempts == attempt and d.last_error == "HTTP 500"
        if attempt <= len(RETRY_SECONDS):
            assert d.state == "pending"
            wait = (d.next_attempt_at - d.updated_at).total_seconds()  # type: ignore[operator]
            assert abs(wait - RETRY_SECONDS[attempt - 1]) < 2
            assert deliver(store, receiver) == 0  # not due yet
            store.deliveries[d.delivery_id] = d.model_copy(
                update={"next_attempt_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
    assert d.state == "failed" and d.next_attempt_at is None
    assert len(receiver.got) == len(RETRY_SECONDS) + 1


@pytest.mark.pis("PIS-05", "PIS-09")
def test_a_host_that_resolves_inside_is_never_called(
    client: TestClient, store: InMemoryJobStore
) -> None:
    register(client)
    drafted(client, store)
    receiver = Receiver(address="10.0.0.5")
    deliver(store, receiver)
    [d] = store.deliveries.values()
    assert receiver.got == [] and d.state == "pending" and "not public" in (d.last_error or "")


def test_a_host_taken_off_the_allow_list_fails_without_retry(
    client: TestClient, store: InMemoryJobStore
) -> None:
    register(client)
    drafted(client, store)
    receiver = Receiver()
    deliver(store, receiver, replace(ON, webhook_hosts=frozenset({"new.example.com"})))
    [d] = store.deliveries.values()
    assert receiver.got == [] and d.state == "failed" and "allow-list" in (d.last_error or "")


def test_deleting_a_webhook_drops_its_pending_deliveries(
    client: TestClient, store: InMemoryJobStore
) -> None:
    created = register(client).json()
    drafted(client, store)
    assert len(store.deliveries) == 1
    client.delete(f"/v1/webhooks/{created['webhook_id']}", headers={"X-API-Key": KEYS["submitter"]})
    assert store.deliveries == {}
    assert deliver(store, Receiver()) == 0


def test_a_failed_job_is_announced_too(client: TestClient, store: InMemoryJobStore) -> None:
    register(client, events=["failed"])
    job_id = submit(client).json()["job_id"]
    asyncio.run(store.claim_next())
    asyncio.run(store.fail_stale(timedelta(0), "worker_lost"))
    [d] = store.deliveries.values()
    assert d.job_id == job_id and d.status == "failed"


@pytest.mark.parametrize(
    "url",
    [
        "https://a\u0085b",  # NEL: whitespace to Python's regex, not to ECMAScript's
        "https://a\u00a0b",
        "https://hooks.example.com/ x",
        "https://u@hooks.example.com/",
        "https://hooks.example.com/#x",
        "https://hööks.example.com/",
    ],
)
def test_the_url_rule_reads_the_same_in_the_schema_and_the_server(
    client: TestClient, url: str
) -> None:
    # Found by Schemathesis in CI: a URL valid by the published pattern was refused. The
    # pattern is plain ASCII ranges, which every regex dialect reads alike, and these are
    # all refused by the schema (422), never accepted by it and refused by policy.
    import re

    from axiom.api.webhooks import URL_PATTERN

    assert URL_PATTERN.isascii() and "\\s" not in URL_PATTERN and "\\w" not in URL_PATTERN
    assert re.match(URL_PATTERN, url) is None
    r = register(client, url=url)
    assert r.status_code == 422 and r.json()["type"].endswith("#invalid-request")
    assert register(client, url="https://hooks.example.com/a?b=1&c=%20").status_code == 201
