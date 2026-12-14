"""Per-key rate limits (threat model T-09): a token bucket per key, one for writes and one
for reads, answered with 429 rate-limited and Retry-After."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from axiom.api.app import create_app
from axiom.api.ratelimit import RateLimiter, RateLimits
from axiom.jobs.store import InMemoryJobStore
from axiom.settings import Settings
from test_api import KEYS, PROBLEM, SETTINGS_WITH_KEYS, submit


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_bucket_allows_its_burst_then_refuses_until_it_refills() -> None:
    clock = Clock()
    limiter = RateLimiter(per_minute=3, clock=clock)
    assert [limiter.take("a") for _ in range(3)] == [None, None, None]
    wait = limiter.take("a")
    assert wait is not None and 19 < wait <= 20  # one token every 20 seconds
    assert limiter.take("b") is None  # each key has its own bucket
    clock.now += 20
    assert limiter.take("a") is None
    assert limiter.take("a") is not None


def test_a_bucket_never_holds_more_than_its_burst() -> None:
    clock = Clock()
    limiter = RateLimiter(per_minute=2, clock=clock)
    limiter.take("a")
    clock.now += 3600
    assert [limiter.take("a") is None for _ in range(3)] == [True, True, False]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(clock: Clock) -> Iterator[TestClient]:
    limited = replace(SETTINGS_WITH_KEYS, rate_limit_writes=2, rate_limit_reads=3)
    app = create_app(limited, InMemoryJobStore())
    app.state.rate_limits = RateLimits.from_settings(limited, clock)
    with TestClient(app) as c:
        yield c


@pytest.mark.pis("PIS-08")
def test_writes_past_the_limit_get_429_with_retry_after(client: TestClient, clock: Clock) -> None:
    assert submit(client, key="k-1").status_code == 202
    assert submit(client, key="k-2").status_code == 202
    r = submit(client, key="k-3")
    assert r.status_code == 429 and r.headers["content-type"] == PROBLEM
    assert r.json()["type"].endswith("#rate-limited")
    assert r.headers["Retry-After"] == "30"
    # Another key has its own allowance.
    assert submit(client, key="k-4", who="other").status_code == 202
    clock.now += 30
    assert submit(client, key="k-3").status_code == 202


def test_reads_and_writes_have_separate_allowances(client: TestClient) -> None:
    h = {"X-API-Key": KEYS["submitter"]}
    for i in range(2):
        assert submit(client, key=f"k-{i}").status_code == 202
    assert submit(client, key="k-9").status_code == 429
    for _ in range(3):
        assert client.get("/v1/memos", headers=h).status_code == 200
    r = client.get("/v1/memos", headers=h)
    assert r.status_code == 429 and r.json()["type"].endswith("#rate-limited")


def test_a_bad_key_is_refused_before_the_limit_is_counted(client: TestClient) -> None:
    # Only authenticated keys have buckets, so a flood of made-up keys cannot fill memory.
    for _ in range(5):
        assert client.get("/v1/memos", headers={"X-API-Key": "made-up"}).status_code == 401
    assert client.get("/v1/memos", headers={"X-API-Key": KEYS["submitter"]}).status_code == 200


def test_a_refused_role_still_counts(client: TestClient) -> None:
    # A reviewer key trying to submit uses its allowance too, so probing is limited.
    h = {"X-API-Key": KEYS["reviewer"], "Idempotency-Key": "x"}
    codes = [
        client.post("/v1/memos", json={"package_id": "pkg-01"}, headers=h).status_code
        for _ in range(3)
    ]
    assert codes == [403, 403, 429]


def test_health_is_never_limited(client: TestClient) -> None:
    assert all(client.get("/v1/health").status_code == 200 for _ in range(10))


def test_limits_off_when_unset() -> None:
    assert SETTINGS_WITH_KEYS.rate_limit_writes is None
    with TestClient(create_app(SETTINGS_WITH_KEYS, InMemoryJobStore())) as c:
        assert all(submit(c, key=f"k-{i}").status_code == 202 for i in range(10))


def test_every_authenticated_operation_declares_429(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if "401" in op.get("responses", {}):
                assert "429" in op["responses"], f"{method.upper()} {path}"


def test_settings_default_on_and_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AXIOM_RATE_LIMIT_WRITES_PER_MINUTE", raising=False)
    monkeypatch.delenv("AXIOM_RATE_LIMIT_READS_PER_MINUTE", raising=False)
    s = Settings.from_env()
    assert (s.rate_limit_writes, s.rate_limit_reads) == (60, 600)
    monkeypatch.setenv("AXIOM_RATE_LIMIT_WRITES_PER_MINUTE", "")
    monkeypatch.setenv("AXIOM_RATE_LIMIT_READS_PER_MINUTE", "100")
    s = Settings.from_env()
    assert (s.rate_limit_writes, s.rate_limit_reads) == (None, 100)
    monkeypatch.setenv("AXIOM_RATE_LIMIT_READS_PER_MINUTE", "0")
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env()
