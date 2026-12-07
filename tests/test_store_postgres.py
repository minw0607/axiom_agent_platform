"""PostgresJobStore against a real Postgres, in a throwaway schema.

Runs only against the database named in AXIOM_TEST_DATABASE_URL, and is skipped without it:
there is no default, so the tests never touch a running stack's database by accident. CI
sets it for its Postgres service container. To run them locally, start a throwaway one:

    docker run -d --rm --name axiom-test-db -p 127.0.0.1:55432:5432 \
        -e POSTGRES_USER=axiom -e POSTGRES_PASSWORD=axiom -e POSTGRES_DB=axiom_test \
        postgres:17.11-alpine
    AXIOM_TEST_DATABASE_URL=postgresql://axiom:axiom@127.0.0.1:55432/axiom_test uv run pytest
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator

import pytest

from axiom.evidence.log import EventDraft, verify_chain
from axiom.jobs.store import PostgresJobStore

BASE_URL = os.environ.get("AXIOM_TEST_DATABASE_URL", "")


def _reachable() -> bool:
    if not BASE_URL:
        return False
    try:
        import psycopg

        with psycopg.connect(BASE_URL, connect_timeout=2):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _reachable(), reason="AXIOM_TEST_DATABASE_URL not set or not reachable"
)


@pytest.fixture
def store() -> Iterator[PostgresJobStore]:
    import psycopg

    schema = f"test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE_URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in BASE_URL else "?"
    s = PostgresJobStore(f"{BASE_URL}{sep}options=-csearch_path%3D{schema}")
    asyncio.run(s.init())
    try:
        yield s
    finally:
        with psycopg.connect(BASE_URL, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_submit_replay_and_conflict(store: PostgresJobStore) -> None:
    first = asyncio.run(store.submit("rm-a", "k1", "hash-1", "pkg-01"))
    again = asyncio.run(store.submit("rm-a", "k1", "hash-1", "pkg-01"))
    clash = asyncio.run(store.submit("rm-a", "k1", "hash-2", "pkg-02"))
    other = asyncio.run(store.submit("rm-b", "k1", "hash-2", "pkg-02"))
    assert first.job is not None and again.job is not None and other.job is not None
    assert again.replayed and again.job.job_id == first.job.job_id
    assert clash.key_conflict and clash.job is None
    assert other.job.job_id != first.job.job_id


def test_concurrent_same_key_creates_one_job(store: PostgresJobStore) -> None:
    async def race() -> set[str]:
        results = await asyncio.gather(
            *(store.submit("rm-a", "race", "h", "pkg-01") for _ in range(8))
        )
        return {r.job.job_id for r in results if r.job}

    assert len(asyncio.run(race())) == 1


def test_claim_is_exclusive_and_finish_stores_result(store: PostgresJobStore) -> None:
    for i in range(3):
        asyncio.run(store.submit("rm-a", f"k{i}", f"h{i}", "pkg-01"))

    async def claim_all() -> list[str]:
        claimed = await asyncio.gather(*(store.claim_next() for _ in range(5)))
        return [j.job_id for j in claimed if j is not None]

    ids = asyncio.run(claim_all())
    assert len(ids) == len(set(ids)) == 3
    asyncio.run(store.finish(ids[0], "awaiting_review", {"draft": {"x": 1}}, None))
    job = asyncio.run(store.get(ids[0]))
    assert job is not None and job.status == "awaiting_review" and job.result == {"draft": {"x": 1}}
    assert asyncio.run(store.ping())


def test_evidence_chain_survives_the_database_round_trip(store: PostgresJobStore) -> None:
    job = asyncio.run(store.submit("rm-a", "ev", "h", "pkg-01")).job
    assert job is not None
    drafts = [
        EventDraft(type="model_call", actor="worker", payload={"tokens": 12, "valid": True}),
        EventDraft(type="node_failed", actor="worker", payload={"node": "intake", "error": "x"}),
    ]
    asyncio.run(store.append_events(job.job_id, drafts))
    events = asyncio.run(store.events(job.job_id))
    assert [e.type for e in events] == ["job_submitted", "model_call", "node_failed"]
    assert verify_chain(events).verified


def test_concurrent_appends_keep_one_unbroken_chain(store: PostgresJobStore) -> None:
    job = asyncio.run(store.submit("rm-a", "cc", "h", "pkg-01")).job
    assert job is not None

    async def race() -> None:
        await asyncio.gather(
            *(
                store.append_events(
                    job.job_id, [EventDraft(type="model_call", actor="w", payload={"i": i})]
                )
                for i in range(8)
            )
        )

    asyncio.run(race())
    events = asyncio.run(store.events(job.job_id))
    assert len(events) == 9 and verify_chain(events).verified


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE evidence_events SET actor = 'someone'",
        "DELETE FROM evidence_events",
        "TRUNCATE evidence_events CASCADE",
    ],
)
def test_the_database_refuses_to_change_evidence(store: PostgresJobStore, statement: str) -> None:
    import psycopg

    asyncio.run(store.submit("rm-a", "ro", "h", "pkg-01"))

    async def attempt() -> None:
        async with await store._connect() as conn:
            await conn.execute(statement)

    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        asyncio.run(attempt())


# Human review against Postgres ------------------------------------------------------------


def test_review_round_trip_and_rules(store: PostgresJobStore) -> None:
    job = asyncio.run(store.submit("rm-a", "k1", "h", "pkg-01")).job
    assert job is not None
    early = asyncio.run(store.submit_review(job.job_id, "co-b", "r1", "h1", "approve", ""))
    assert early.conflict == "not-awaiting-review"
    asyncio.run(store.finish(job.job_id, "awaiting_review", {"draft": {}}, None))
    own = asyncio.run(store.submit_review(job.job_id, "rm-a", "r1", "h1", "approve", ""))
    assert own.conflict == "separation-of-duties"
    ok = asyncio.run(store.submit_review(job.job_id, "co-b", "r1", "h1", "revise", "more"))
    assert ok.conflict is None and ok.review is not None and ok.job is not None
    assert ok.job.status == "revising" and ok.job.human_revisions == 1
    assert ok.job.pending_review == ok.review
    again = asyncio.run(store.submit_review(job.job_id, "co-b", "r1", "h1", "revise", "more"))
    assert again.replayed and again.review == ok.review
    clash = asyncio.run(store.submit_review(job.job_id, "co-b", "r1", "h2", "reject", ""))
    assert clash.conflict == "key-reused"
    claimed = asyncio.run(store.claim_next())
    assert claimed is not None and claimed.pending_review == ok.review
    events = asyncio.run(store.events(job.job_id))
    assert [e.type for e in events] == ["job_submitted", "review_submitted"]
    assert events[-1].actor == "co-b" and verify_chain(events).verified


def test_a_paused_job_resumes_through_a_new_store(store: PostgresJobStore) -> None:
    """The worker that drafted the memo and the one that finalizes it share only Postgres."""
    from dataclasses import replace

    from axiom.jobs.worker import build_context, run_once
    from conftest import SETTINGS

    settings = replace(SETTINGS, mode="demo", gkn_mcp_url=None)
    job = asyncio.run(store.submit("rm-a", "k1", "h", "pkg-01")).job
    assert job is not None
    assert asyncio.run(run_once(store, build_context(settings), settings))
    paused = asyncio.run(store.get(job.job_id))
    assert paused is not None and paused.status == "awaiting_review"

    restarted = PostgresJobStore(store.url)  # nothing carried over but the database
    review = asyncio.run(restarted.submit_review(job.job_id, "co-b", "r1", "h1", "approve", "ok"))
    assert review.conflict is None
    assert asyncio.run(run_once(restarted, build_context(settings), settings))
    done = asyncio.run(restarted.get(job.job_id))
    assert done is not None and done.status == "approved", done.error_code
    events = asyncio.run(restarted.events(job.job_id))
    assert events[-1].type == "job_approved" and verify_chain(events).verified


def test_list_jobs_filters_by_submitter_and_status(store: PostgresJobStore) -> None:
    a = asyncio.run(store.submit("rm-a", "k1", "h1", "pkg-01")).job
    b = asyncio.run(store.submit("rm-b", "k1", "h2", "pkg-02")).job
    assert a is not None and b is not None
    result = {"draft": {"draft_recommendation": "approve", "sections": []}}
    asyncio.run(store.finish(a.job_id, "awaiting_review", result, None))
    everyone = asyncio.run(store.list_jobs(None, None, 10))
    assert [j.job_id for j in everyone] == [a.job_id, b.job_id]  # most recently updated first
    assert (
        everyone[0].draft_recommendation == "approve" and everyone[1].draft_recommendation is None
    )
    mine = asyncio.run(store.list_jobs("rm-b", None, 10))
    assert [j.job_id for j in mine] == [b.job_id]
    waiting = asyncio.run(store.list_jobs(None, ("awaiting_review",), 10))
    assert [j.job_id for j in waiting] == [a.job_id]
    assert len(asyncio.run(store.list_jobs(None, None, 1))) == 1


def test_daily_cap_is_shared_and_exact_under_a_race(store: PostgresJobStore) -> None:
    async def race() -> list[bool]:
        results = await asyncio.gather(
            *(store.submit(f"rm-{i}", f"k{i}", "h", "pkg-01", daily_cap=3) for i in range(8))
        )
        return [r.job is not None for r in results]

    created = asyncio.run(race())
    assert sum(created) == 3
    capped = asyncio.run(store.submit("rm-x", "k-new", "h", "pkg-01", daily_cap=3))
    assert capped.cap_reached and capped.job is None
    # A retry of a job that got in still returns it after the cap is reached.
    i = created.index(True)
    replay = asyncio.run(store.submit(f"rm-{i}", f"k{i}", "h", "pkg-01", daily_cap=3))
    assert replay.replayed and replay.job is not None


def test_jobs_carry_their_app_and_lists_filter_by_it(store: PostgresJobStore) -> None:
    memo = asyncio.run(store.submit("rm-a", "k-m", "h", "pkg-01"))
    other = asyncio.run(store.submit("rm-a", "k-o", "h", "pkg-01", None, "other_app"))
    assert memo.job is not None and other.job is not None
    assert memo.job.app_id == "credit_memo" and other.job.app_id == "other_app"
    got = asyncio.run(store.get(other.job.job_id))
    assert got is not None and got.app_id == "other_app"
    listed = asyncio.run(store.list_jobs(None, None, 10, "credit_memo"))
    assert [j.job_id for j in listed] == [memo.job.job_id]
    assert len(asyncio.run(store.list_jobs(None, None, 10))) == 2
    first = asyncio.run(store.events(other.job.job_id))[0]
    assert first.payload["app_id"] == "other_app"


def test_jobs_from_before_the_app_column_become_credit_memo_jobs() -> None:
    import psycopg

    schema = f"test_{uuid.uuid4().hex[:10]}"
    sep = "&" if "?" in BASE_URL else "?"
    url = f"{BASE_URL}{sep}options=-csearch_path%3D{schema}"
    with psycopg.connect(BASE_URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(
                "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                "package_id TEXT NOT NULL, submitter TEXT NOT NULL, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), result JSONB, error_code TEXT)"
            )
            conn.execute("INSERT INTO jobs VALUES ('job_old', 'approved', 'pkg-01', 'rm-a')")
        store = PostgresJobStore(url)
        asyncio.run(store.init())
        old = asyncio.run(store.get("job_old"))
        assert old is not None and old.app_id == "credit_memo"
    finally:
        with psycopg.connect(BASE_URL, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_a_lost_running_job_fails_with_its_evidence(store: PostgresJobStore) -> None:
    from datetime import timedelta

    lost = asyncio.run(store.submit("rm-a", "k-lost", "h", "pkg-01"))
    queued = asyncio.run(store.submit("rm-a", "k-queued", "h", "pkg-02"))
    assert lost.job is not None and queued.job is not None
    claimed = asyncio.run(store.claim_next())
    assert claimed is not None and claimed.job_id == lost.job.job_id
    assert asyncio.run(store.fail_stale(timedelta(hours=1), "worker_lost")) == []
    assert asyncio.run(store.fail_stale(timedelta(0), "worker_lost")) == [lost.job.job_id]
    job = asyncio.run(store.get(lost.job.job_id))
    assert job is not None and job.status == "failed" and job.error_code == "worker_lost"
    events = asyncio.run(store.events(lost.job.job_id))
    assert events[-1].type == "job_failed" and events[-1].payload == {"error_code": "worker_lost"}
    assert verify_chain(events).verified
    still = asyncio.run(store.get(queued.job.job_id))
    assert still is not None and still.status == "queued"


def test_events_are_sealed_and_older_rows_read_as_unsealed(store: PostgresJobStore) -> None:
    from axiom.evidence.log import seal_of

    sealed = PostgresJobStore(store.url, seal_key="pg-seal-key")
    asyncio.run(sealed.init())
    old = asyncio.run(store.submit("rm-a", "k-old", "h", "pkg-01"))
    new = asyncio.run(sealed.submit("rm-a", "k-new", "h", "pkg-01"))
    assert old.job is not None and new.job is not None
    asyncio.run(
        sealed.append_events(
            new.job.job_id, [EventDraft(type="job_started", actor="w", payload={})]
        )
    )
    events = asyncio.run(sealed.events(new.job.job_id))
    assert [e.seal == seal_of("pg-seal-key", e.hash) for e in events] == [True, True]
    check = verify_chain(events, "pg-seal-key", "running")
    assert check.verified and check.sealed == "verified"
    unsealed = asyncio.run(store.events(old.job.job_id))
    assert unsealed[0].seal is None
    assert verify_chain(unsealed, "pg-seal-key", "queued").sealed == "not_evaluated"


def test_webhook_outbox_on_postgres(store: PostgresJobStore) -> None:
    from datetime import UTC, datetime, timedelta

    from axiom.webhooks.models import Webhook

    now = datetime.now(UTC)
    mine = Webhook(
        webhook_id="whk_mine",
        owner="rm-a",
        role="submitter",
        url="https://h/x",
        events=["awaiting_review", "failed"],
        created_at=now,
    )
    theirs = mine.model_copy(update={"webhook_id": "whk_theirs", "owner": "rm-b"})
    officer = mine.model_copy(
        update={"webhook_id": "whk_co", "owner": "co", "role": "reviewer", "app_id": "other_app"}
    )
    for w in (mine, theirs, officer):
        asyncio.run(store.create_webhook(w))
    assert [w.webhook_id for w in asyncio.run(store.list_webhooks("rm-a", "submitter"))] == [
        "whk_mine"
    ]
    job = asyncio.run(store.submit("rm-a", "k-w", "h", "pkg-01")).job
    assert job is not None
    asyncio.run(store.finish(job.job_id, "awaiting_review", {}, None))
    due = asyncio.run(store.due_deliveries(10, timedelta(seconds=60)))
    assert [(d.webhook_id, d.status) for d, _ in due] == [("whk_mine", "awaiting_review")]
    assert asyncio.run(store.due_deliveries(10, timedelta(seconds=60))) == []  # leased
    [(d, w)] = due
    assert w.url == "https://h/x"
    later = now + timedelta(minutes=5)
    asyncio.run(store.record_delivery(d.delivery_id, False, 500, "HTTP 500", later))
    [row] = asyncio.run(store.list_deliveries("whk_mine", 10))
    assert (row.state, row.attempts, row.last_status_code) == ("pending", 1, 500)
    asyncio.run(store.record_delivery(d.delivery_id, True, 204, None, None))
    [row] = asyncio.run(store.list_deliveries("whk_mine", 10))
    assert (row.state, row.next_attempt_at) == ("delivered", None)
    assert not asyncio.run(store.delete_webhook("rm-b", "submitter", "whk_mine"))
    assert asyncio.run(store.delete_webhook("rm-a", "submitter", "whk_mine"))
    assert asyncio.run(store.list_deliveries("whk_mine", 10)) == []
