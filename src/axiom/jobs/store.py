"""Job records and idempotency keys: Postgres in the stack, in memory for tests.

Submitting stores the job, its idempotency key and its first evidence event in one
transaction, so a retried request can never create a second job and no job exists without
a submission record. A review is stored the same way: the review, the job's new status and
the review_submitted event commit together. Evidence events are append-only: Postgres
rejects UPDATE, DELETE and TRUNCATE on that table.

The store also owns the job's graph checkpointer, so a paused job and its record live in
the same database.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from axiom.core.types import MAX_HUMAN_REVISIONS, ReviewDecision
from axiom.evidence.log import EventDraft, EvidenceEvent, chain
from axiom.memory.checkpoint import postgres_checkpointer, serializer
from axiom.webhooks.models import (
    NOTIFY_STATUSES,
    Delivery,
    Webhook,
    hears,
    new_delivery_id,
)

JobStatus = Literal[
    "queued",
    "running",
    "awaiting_review",
    "revising",
    "finalizing",
    "approved",
    "rejected",
    "failed",
]
# A reviewed job waits in one of these until the worker resumes it.
RESUMABLE: tuple[JobStatus, ...] = ("revising", "finalizing")
IDEMPOTENCY_TTL = timedelta(hours=24)
# The app of every job submitted before ADR 0016, when the credit memo was the only app.
DEFAULT_APP_ID = "credit_memo"
ReviewConflict = Literal[
    "not-found", "not-awaiting-review", "separation-of-duties", "revision-limit", "key-reused"
]


class JobRecord(BaseModel):
    job_id: str
    status: JobStatus
    app_id: str = DEFAULT_APP_ID
    package_id: str
    submitter: str
    created_at: datetime
    updated_at: datetime
    result: dict[str, Any] | None = None
    error_code: str | None = None
    human_revisions: int = 0
    pending_review: ReviewDecision | None = None


class SubmitResult(BaseModel):
    job: JobRecord | None
    replayed: bool = False
    key_conflict: bool = False
    # The daily job cap (AXIOM_DAILY_JOB_CAP) is reached; no job was created.
    cap_reached: bool = False


class ReviewResult(BaseModel):
    job: JobRecord | None
    review: ReviewDecision | None = None
    replayed: bool = False
    conflict: ReviewConflict | None = None


class JobSummary(BaseModel):
    """A row in a list of jobs: enough to pick one, without its working state."""

    job_id: str
    status: JobStatus
    package_id: str
    submitter: str
    created_at: datetime
    updated_at: datetime
    draft_recommendation: str | None = None
    human_revisions: int = 0
    app_id: str = DEFAULT_APP_ID


def summary(job: JobRecord) -> JobSummary:
    draft = (job.result or {}).get("draft") or {}
    return JobSummary(
        **job.model_dump(include=set(JobSummary.model_fields) - {"draft_recommendation"}),
        draft_recommendation=draft.get("draft_recommendation"),
    )


def review_event(review: ReviewDecision) -> EventDraft:
    return EventDraft(
        type="review_submitted",
        actor=review.reviewer,
        payload={"round": review.round, "decision": review.decision, "comments": review.comments},
    )


def lost_event(code: str) -> EventDraft:
    """The evidence for a job failed because no worker is running it any more."""
    return EventDraft(type="job_failed", actor="worker", payload={"error_code": code})


def check_review(
    job: JobRecord, reviewer: str, decision: str, max_revisions: int = MAX_HUMAN_REVISIONS
) -> ReviewConflict | None:
    """The rules a review must pass, in the order they are reported."""
    if job.status != "awaiting_review":
        return "not-awaiting-review"
    if reviewer == job.submitter:
        return "separation-of-duties"
    if decision == "revise" and job.human_revisions >= max_revisions:
        return "revision-limit"
    return None


class JobStore(Protocol):
    async def init(self) -> None: ...
    async def ping(self) -> bool: ...
    async def submit(
        self,
        submitter: str,
        idem_key: str,
        request_hash: str,
        package_id: str,
        daily_cap: int | None = None,
        app_id: str = DEFAULT_APP_ID,
    ) -> SubmitResult: ...
    async def get(self, job_id: str) -> JobRecord | None: ...
    async def list_jobs(
        self,
        submitter: str | None,
        statuses: tuple[str, ...] | None,
        limit: int,
        app_id: str | None = None,
    ) -> list[JobSummary]: ...
    async def claim_next(self) -> JobRecord | None: ...
    async def finish(
        self, job_id: str, status: JobStatus, result: dict[str, Any] | None, error_code: str | None
    ) -> None: ...
    async def append_events(self, job_id: str, drafts: list[EventDraft]) -> list[EvidenceEvent]: ...
    async def events(self, job_id: str) -> list[EvidenceEvent]: ...
    async def fail_stale(self, older_than: timedelta, code: str) -> list[str]: ...
    # Webhooks (ADR 0020). A status change in NOTIFY_STATUSES queues a delivery for each
    # webhook that hears it, in the same step as the change.
    async def create_webhook(self, webhook: Webhook) -> None: ...
    async def list_webhooks(self, owner: str, role: str) -> list[Webhook]: ...
    async def delete_webhook(self, owner: str, role: str, webhook_id: str) -> bool: ...
    async def list_deliveries(self, webhook_id: str, limit: int) -> list[Delivery]: ...
    async def due_deliveries(
        self, limit: int, lease: timedelta
    ) -> list[tuple[Delivery, Webhook]]: ...
    async def record_delivery(
        self,
        delivery_id: str,
        delivered: bool,
        status_code: int | None,
        error: str | None,
        next_attempt_at: datetime | None,
    ) -> None: ...
    async def submit_review(
        self,
        job_id: str,
        reviewer: str,
        idem_key: str,
        request_hash: str,
        decision: str,
        comments: str,
        max_revisions: int = MAX_HUMAN_REVISIONS,
    ) -> ReviewResult: ...
    def checkpointer(self) -> AbstractAsyncContextManager[BaseCheckpointSaver[Any]]: ...


def submitted_event(
    submitter: str, package_id: str, request_hash: str, app_id: str = DEFAULT_APP_ID
) -> EventDraft:
    return EventDraft(
        type="job_submitted",
        actor=submitter,
        payload={"app_id": app_id, "package_id": package_id, "request_sha256": request_hash},
    )


def new_job_id() -> str:
    return f"job_{uuid.uuid4().hex}"


def _now() -> datetime:
    return datetime.now(UTC)


def _utc_midnight(moment: datetime) -> datetime:
    """The start of the UTC day; the daily job cap resets then."""
    return moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


class InMemoryJobStore:
    def __init__(self, seal_key: str | None = None) -> None:
        self.seal_key = seal_key
        self.webhooks: dict[str, Webhook] = {}
        self.deliveries: dict[str, Delivery] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.keys: dict[tuple[str, str], tuple[str, str, datetime]] = {}
        self.evidence: dict[str, list[EvidenceEvent]] = {}
        self.reviews: dict[str, list[tuple[str, str, ReviewDecision]]] = {}
        self.saver = InMemorySaver(serde=serializer())
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        return None

    async def ping(self) -> bool:
        return True

    async def submit(
        self,
        submitter: str,
        idem_key: str,
        request_hash: str,
        package_id: str,
        daily_cap: int | None = None,
        app_id: str = DEFAULT_APP_ID,
    ) -> SubmitResult:
        async with self._lock:
            existing = self.keys.get((submitter, idem_key))
            if existing and _now() - existing[2] < IDEMPOTENCY_TTL:
                stored_hash, job_id, _ = existing
                if stored_hash != request_hash:
                    return SubmitResult(job=None, key_conflict=True)
                return SubmitResult(job=self.jobs[job_id], replayed=True)
            now = _now()
            if daily_cap is not None:
                today = sum(1 for j in self.jobs.values() if j.created_at >= _utc_midnight(now))
                if today >= daily_cap:
                    return SubmitResult(job=None, cap_reached=True)
            job = JobRecord(
                job_id=new_job_id(),
                status="queued",
                app_id=app_id,
                package_id=package_id,
                submitter=submitter,
                created_at=now,
                updated_at=now,
            )
            self.jobs[job.job_id] = job
            self.keys[(submitter, idem_key)] = (request_hash, job.job_id, now)
            self.evidence[job.job_id] = chain(
                job.job_id,
                [submitted_event(submitter, package_id, request_hash, app_id)],
                None,
                now,
                self.seal_key,
            )
            return SubmitResult(job=job)

    async def get(self, job_id: str) -> JobRecord | None:
        return self.jobs.get(job_id)

    async def list_jobs(
        self,
        submitter: str | None,
        statuses: tuple[str, ...] | None,
        limit: int,
        app_id: str | None = None,
    ) -> list[JobSummary]:
        jobs = [
            j
            for j in self.jobs.values()
            if (submitter is None or j.submitter == submitter)
            and (statuses is None or j.status in statuses)
            and (app_id is None or j.app_id == app_id)
        ]
        jobs.sort(key=lambda j: j.updated_at, reverse=True)
        return [summary(j) for j in jobs[:limit]]

    async def claim_next(self) -> JobRecord | None:
        async with self._lock:
            ready = sorted(
                (j for j in self.jobs.values() if j.status in ("queued", *RESUMABLE)),
                key=lambda j: j.updated_at,
            )
            if not ready:
                return None
            job = ready[0].model_copy(update={"status": "running", "updated_at": _now()})
            self.jobs[job.job_id] = job
            return job

    async def finish(
        self, job_id: str, status: JobStatus, result: dict[str, Any] | None, error_code: str | None
    ) -> None:
        async with self._lock:
            self.jobs[job_id] = self.jobs[job_id].model_copy(
                update={
                    "status": status,
                    "result": result,
                    "error_code": error_code,
                    "pending_review": None,
                    "updated_at": _now(),
                }
            )
            self._enqueue(self.jobs[job_id])

    def _enqueue(self, job: JobRecord) -> None:
        if job.status not in NOTIFY_STATUSES:
            return
        now = _now()
        for w in self.webhooks.values():
            if hears(w, job.submitter, job.app_id, job.status):
                d = Delivery(
                    delivery_id=new_delivery_id(),
                    webhook_id=w.webhook_id,
                    job_id=job.job_id,
                    app_id=job.app_id,
                    status=job.status,
                    next_attempt_at=now,
                    created_at=now,
                    updated_at=now,
                )
                self.deliveries[d.delivery_id] = d

    async def create_webhook(self, webhook: Webhook) -> None:
        async with self._lock:
            self.webhooks[webhook.webhook_id] = webhook

    async def list_webhooks(self, owner: str, role: str) -> list[Webhook]:
        mine = [w for w in self.webhooks.values() if w.owner == owner and w.role == role]
        return sorted(mine, key=lambda w: w.created_at)

    async def delete_webhook(self, owner: str, role: str, webhook_id: str) -> bool:
        async with self._lock:
            w = self.webhooks.get(webhook_id)
            if w is None or w.owner != owner or w.role != role:
                return False
            del self.webhooks[webhook_id]
            for d in [d for d in self.deliveries.values() if d.webhook_id == webhook_id]:
                del self.deliveries[d.delivery_id]
            return True

    async def list_deliveries(self, webhook_id: str, limit: int) -> list[Delivery]:
        mine = [d for d in self.deliveries.values() if d.webhook_id == webhook_id]
        return sorted(mine, key=lambda d: d.created_at, reverse=True)[:limit]

    async def due_deliveries(self, limit: int, lease: timedelta) -> list[tuple[Delivery, Webhook]]:
        async with self._lock:
            now = _now()
            due = sorted(
                (
                    d
                    for d in self.deliveries.values()
                    if d.state == "pending" and d.next_attempt_at and d.next_attempt_at <= now
                ),
                key=lambda d: d.next_attempt_at or now,
            )[:limit]
            out = []
            for d in due:
                # Leased: another sender skips it until the lease ends or it is recorded.
                self.deliveries[d.delivery_id] = d.model_copy(
                    update={"next_attempt_at": now + lease}
                )
                out.append((d, self.webhooks[d.webhook_id]))
            return out

    async def record_delivery(
        self,
        delivery_id: str,
        delivered: bool,
        status_code: int | None,
        error: str | None,
        next_attempt_at: datetime | None,
    ) -> None:
        async with self._lock:
            d = self.deliveries.get(delivery_id)
            if d is None:
                return
            state = "delivered" if delivered else "pending" if next_attempt_at else "failed"
            self.deliveries[delivery_id] = d.model_copy(
                update={
                    "state": state,
                    "attempts": d.attempts + 1,
                    "next_attempt_at": None if delivered else next_attempt_at,
                    "last_status_code": status_code,
                    "last_error": error,
                    "updated_at": _now(),
                }
            )

    async def append_events(self, job_id: str, drafts: list[EventDraft]) -> list[EvidenceEvent]:
        async with self._lock:
            existing = self.evidence.setdefault(job_id, [])
            new = chain(job_id, drafts, existing[-1] if existing else None, _now(), self.seal_key)
            existing.extend(new)
            return new

    async def events(self, job_id: str) -> list[EvidenceEvent]:
        return list(self.evidence.get(job_id, []))

    async def fail_stale(self, older_than: timedelta, code: str) -> list[str]:
        async with self._lock:
            now = _now()
            stale = [
                j.job_id
                for j in self.jobs.values()
                if j.status == "running" and j.updated_at <= now - older_than
            ]
            for job_id in stale:
                self.jobs[job_id] = self.jobs[job_id].model_copy(
                    update={
                        "status": "failed",
                        "error_code": code,
                        "pending_review": None,
                        "updated_at": now,
                    }
                )
                self._enqueue(self.jobs[job_id])
                existing = self.evidence.setdefault(job_id, [])
                existing.extend(
                    chain(
                        job_id,
                        [lost_event(code)],
                        existing[-1] if existing else None,
                        now,
                        self.seal_key,
                    )
                )
            return stale

    async def submit_review(
        self,
        job_id: str,
        reviewer: str,
        idem_key: str,
        request_hash: str,
        decision: str,
        comments: str,
        max_revisions: int = MAX_HUMAN_REVISIONS,
    ) -> ReviewResult:
        async with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                return ReviewResult(job=None, conflict="not-found")
            for key, stored_hash, review in self.reviews.get(job_id, []):
                if key == idem_key:
                    if stored_hash != request_hash:
                        return ReviewResult(job=job, conflict="key-reused")
                    return ReviewResult(job=job, review=review, replayed=True)
            conflict = check_review(job, reviewer, decision, max_revisions)
            if conflict:
                return ReviewResult(job=job, conflict=conflict)
            review = ReviewDecision(
                decision=decision,  # type: ignore[arg-type]
                comments=comments,
                reviewer=reviewer,
                round=len(self.reviews.get(job_id, [])) + 1,
            )
            self.reviews.setdefault(job_id, []).append((idem_key, request_hash, review))
            job = job.model_copy(
                update={
                    "status": "revising" if decision == "revise" else "finalizing",
                    "human_revisions": job.human_revisions + (decision == "revise"),
                    "pending_review": review,
                    "updated_at": _now(),
                }
            )
            self.jobs[job_id] = job
            existing = self.evidence.setdefault(job_id, [])
            existing.extend(
                chain(job_id, [review_event(review)], existing[-1], _now(), self.seal_key)
            )
            return ReviewResult(job=job, review=review)

    @asynccontextmanager
    async def checkpointer(self) -> AsyncIterator[BaseCheckpointSaver[Any]]:
        yield self.saver


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id      TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    package_id  TEXT NOT NULL,
    submitter   TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    result      JSONB,
    error_code  TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queued ON jobs (created_at) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS jobs_by_update ON jobs (updated_at DESC);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS human_revisions INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS pending_review JSONB;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS app_id TEXT NOT NULL DEFAULT 'credit_memo';
CREATE TABLE IF NOT EXISTS reviews (
    job_id       TEXT NOT NULL REFERENCES jobs (job_id),
    round        INTEGER NOT NULL,
    reviewer     TEXT NOT NULL,
    decision     TEXT NOT NULL,
    comments     TEXT NOT NULL,
    idem_key     TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, round),
    UNIQUE (job_id, idem_key)
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    submitter    TEXT NOT NULL,
    key          TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    job_id       TEXT NOT NULL REFERENCES jobs (job_id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (submitter, key)
);
CREATE TABLE IF NOT EXISTS evidence_events (
    job_id     TEXT NOT NULL REFERENCES jobs (job_id),
    seq        INTEGER NOT NULL,
    type       TEXT NOT NULL,
    actor      TEXT NOT NULL,
    at         TIMESTAMPTZ NOT NULL,
    payload    JSONB NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
-- An HMAC of hash under a key the database never holds (ADR 0019); NULL for older events.
ALTER TABLE evidence_events ADD COLUMN IF NOT EXISTS seal TEXT;
-- Webhooks (ADR 0020): no secrets here; each is derived from a server key when needed.
CREATE TABLE IF NOT EXISTS webhooks (
    webhook_id  TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    role        TEXT NOT NULL,
    url         TEXT NOT NULL,
    events      TEXT[] NOT NULL,
    app_id      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id      TEXT PRIMARY KEY,
    webhook_id       TEXT NOT NULL REFERENCES webhooks (webhook_id) ON DELETE CASCADE,
    job_id           TEXT NOT NULL,
    app_id           TEXT NOT NULL,
    status           TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TIMESTAMPTZ,
    last_status_code INTEGER,
    last_error       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS webhook_deliveries_due
    ON webhook_deliveries (next_attempt_at) WHERE state = 'pending';
CREATE OR REPLACE FUNCTION evidence_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'evidence_events is append-only';
END
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS evidence_events_no_change ON evidence_events;
CREATE TRIGGER evidence_events_no_change BEFORE UPDATE OR DELETE ON evidence_events
    FOR EACH ROW EXECUTE FUNCTION evidence_events_append_only();
DROP TRIGGER IF EXISTS evidence_events_no_truncate ON evidence_events;
CREATE TRIGGER evidence_events_no_truncate BEFORE TRUNCATE ON evidence_events
    FOR EACH STATEMENT EXECUTE FUNCTION evidence_events_append_only();
"""

_EVENT_COLUMNS = "job_id, seq, type, actor, at, payload, prev_hash, hash, seal"


def _event(row: tuple[Any, ...]) -> EvidenceEvent:
    return EvidenceEvent(**dict(zip(_EVENT_COLUMNS.split(", "), row, strict=True)))


async def _append(
    conn: Any, job_id: str, drafts: list[EventDraft], seal_key: str | None
) -> list[EvidenceEvent]:
    """Append within the caller's transaction, serialized per job by an advisory lock."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"evidence:{job_id}",))
    cur = await conn.execute(
        f"SELECT {_EVENT_COLUMNS} FROM evidence_events WHERE job_id = %s ORDER BY seq DESC LIMIT 1",
        (job_id,),
    )
    row = await cur.fetchone()
    new = chain(job_id, drafts, None if row is None else _event(row), _now(), seal_key)
    for e in new:
        await conn.execute(
            f"INSERT INTO evidence_events ({_EVENT_COLUMNS}) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                e.job_id,
                e.seq,
                e.type,
                e.actor,
                e.at,
                json.dumps(e.payload),
                e.prev_hash,
                e.hash,
                e.seal,
            ),
        )
    return new


_SUMMARY_FIELDS = tuple(JobSummary.model_fields)
_COLUMNS = (
    "job_id, status, package_id, submitter, created_at, updated_at, result, error_code, "
    "human_revisions, pending_review, app_id"
)


def _record(row: tuple[Any, ...]) -> JobRecord:
    return JobRecord(**dict(zip(_COLUMNS.split(", "), row, strict=True)))


def _review_row(row: tuple[Any, ...]) -> ReviewDecision:
    return ReviewDecision(round=row[0], reviewer=row[1], decision=row[2], comments=row[3])


_WEBHOOK_COLUMNS = "webhook_id, owner, role, url, events, app_id, created_at"
_DELIVERY_COLUMNS = (
    "delivery_id, webhook_id, job_id, app_id, status, state, attempts, next_attempt_at, "
    "last_status_code, last_error, created_at, updated_at"
)


def _webhook(row: tuple[Any, ...]) -> Webhook:
    return Webhook(**dict(zip(_WEBHOOK_COLUMNS.split(", "), row, strict=True)))


def _delivery(row: tuple[Any, ...]) -> Delivery:
    return Delivery(**dict(zip(_DELIVERY_COLUMNS.split(", "), row, strict=True)))


async def _enqueue(conn: Any, job_id: str) -> None:
    """Queue a delivery for each webhook that hears this job's current status, inside the
    caller's transaction: the notification exists exactly when the change does."""
    await conn.execute(
        "INSERT INTO webhook_deliveries "
        "(delivery_id, webhook_id, job_id, app_id, status, next_attempt_at) "
        "SELECT 'dlv_' || md5(random()::text || clock_timestamp()::text || w.webhook_id), "
        "w.webhook_id, j.job_id, j.app_id, j.status, now() "
        "FROM jobs j JOIN webhooks w ON j.status = ANY(w.events) "
        "AND (w.app_id IS NULL OR w.app_id = j.app_id) "
        "AND (w.role <> 'submitter' OR w.owner = j.submitter) "
        "WHERE j.job_id = %s AND j.status = ANY(%s)",
        (job_id, list(NOTIFY_STATUSES)),
    )


class PostgresJobStore:
    def __init__(self, url: str, seal_key: str | None = None, migrate: bool = True) -> None:
        self.url = url
        self.seal_key = seal_key
        # False when connecting as the restricted app role (ADR 0021): the owner's migration
        # has created the schema, and this role may not.
        self.migrate = migrate

    async def _connect(self) -> Any:
        import psycopg

        return await psycopg.AsyncConnection.connect(self.url)

    async def init(self) -> None:
        async with await self._connect() as conn:
            if self.migrate:
                await conn.execute(SCHEMA)
                await conn.commit()
                return
            cur = await conn.execute("SELECT to_regclass('evidence_events') IS NOT NULL")
            row = await cur.fetchone()
            if not (row and row[0]):
                raise RuntimeError(
                    "The database is not migrated: run python -m axiom.jobs.migrate as its owner"
                )

    async def ping(self) -> bool:
        try:
            async with await self._connect() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def submit(
        self,
        submitter: str,
        idem_key: str,
        request_hash: str,
        package_id: str,
        daily_cap: int | None = None,
        app_id: str = DEFAULT_APP_ID,
    ) -> SubmitResult:
        async with await self._connect() as conn, conn.transaction():
            # Serialize concurrent submissions with the same key.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{submitter}:{idem_key}",)
            )
            cur = await conn.execute(
                "SELECT request_hash, job_id, created_at FROM idempotency_keys "
                "WHERE submitter = %s AND key = %s",
                (submitter, idem_key),
            )
            row = await cur.fetchone()
            if row is not None and _now() - row[2] < IDEMPOTENCY_TTL:
                if row[0] != request_hash:
                    return SubmitResult(job=None, key_conflict=True)
                cur = await conn.execute(
                    f"SELECT {_COLUMNS} FROM jobs WHERE job_id = %s", (row[1],)
                )
                job_row = await cur.fetchone()
                return SubmitResult(job=_record(job_row), replayed=True)
            if daily_cap is not None:
                # One lock for every submitter, so two new jobs cannot both take the last slot.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('axiom-daily-cap'))")
                cur = await conn.execute(
                    "SELECT count(*) FROM jobs WHERE created_at >= %s", (_utc_midnight(_now()),)
                )
                count_row = await cur.fetchone()
                if count_row is not None and count_row[0] >= daily_cap:
                    return SubmitResult(job=None, cap_reached=True)
            job_id = new_job_id()
            cur = await conn.execute(
                f"INSERT INTO jobs (job_id, status, package_id, submitter, app_id) "
                f"VALUES (%s, 'queued', %s, %s, %s) RETURNING {_COLUMNS}",
                (job_id, package_id, submitter, app_id),
            )
            job_row = await cur.fetchone()
            await conn.execute(
                "INSERT INTO idempotency_keys (submitter, key, request_hash, job_id) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (submitter, key) DO UPDATE SET "
                "request_hash = EXCLUDED.request_hash, job_id = EXCLUDED.job_id, "
                "created_at = now()",
                (submitter, idem_key, request_hash, job_id),
            )
            await _append(
                conn,
                job_id,
                [submitted_event(submitter, package_id, request_hash, app_id)],
                self.seal_key,
            )
            return SubmitResult(job=_record(job_row))

    async def get(self, job_id: str) -> JobRecord | None:
        async with await self._connect() as conn:
            cur = await conn.execute(f"SELECT {_COLUMNS} FROM jobs WHERE job_id = %s", (job_id,))
            row = await cur.fetchone()
        return None if row is None else _record(row)

    async def list_jobs(
        self,
        submitter: str | None,
        statuses: tuple[str, ...] | None,
        limit: int,
        app_id: str | None = None,
    ) -> list[JobSummary]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                "SELECT job_id, status, package_id, submitter, created_at, updated_at, "
                "result->'draft'->>'draft_recommendation', human_revisions, app_id FROM jobs "
                "WHERE (%(sub)s::text IS NULL OR submitter = %(sub)s) "
                "AND (%(st)s::text[] IS NULL OR status = ANY(%(st)s)) "
                "AND (%(app)s::text IS NULL OR app_id = %(app)s) "
                "ORDER BY updated_at DESC LIMIT %(n)s",
                {
                    "sub": submitter,
                    "st": None if statuses is None else list(statuses),
                    "app": app_id,
                    "n": limit,
                },
            )
            rows = await cur.fetchall()
        return [JobSummary(**dict(zip(_SUMMARY_FIELDS, r, strict=True))) for r in rows]

    async def claim_next(self) -> JobRecord | None:
        async with await self._connect() as conn, conn.transaction():
            cur = await conn.execute(
                f"UPDATE jobs SET status = 'running', updated_at = now() WHERE job_id = ("
                "SELECT job_id FROM jobs WHERE status IN ('queued', 'revising', 'finalizing') "
                f"ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING {_COLUMNS}"
            )
            row = await cur.fetchone()
        return None if row is None else _record(row)

    async def finish(
        self, job_id: str, status: JobStatus, result: dict[str, Any] | None, error_code: str | None
    ) -> None:
        async with await self._connect() as conn, conn.transaction():
            await conn.execute(
                "UPDATE jobs SET status = %s, result = %s, error_code = %s, "
                "pending_review = NULL, updated_at = now() WHERE job_id = %s",
                (status, None if result is None else json.dumps(result), error_code, job_id),
            )
            await _enqueue(conn, job_id)

    async def append_events(self, job_id: str, drafts: list[EventDraft]) -> list[EvidenceEvent]:
        async with await self._connect() as conn, conn.transaction():
            return await _append(conn, job_id, drafts, self.seal_key)

    async def fail_stale(self, older_than: timedelta, code: str) -> list[str]:
        """Fail running jobs not updated for `older_than`, each with its evidence event, in
        one transaction. SKIP LOCKED leaves a job another transaction holds."""
        async with await self._connect() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE jobs SET status = 'failed', error_code = %s, pending_review = NULL, "
                "updated_at = now() WHERE job_id IN (SELECT job_id FROM jobs "
                "WHERE status = 'running' AND updated_at <= now() - %s "
                "FOR UPDATE SKIP LOCKED) RETURNING job_id",
                (code, older_than),
            )
            stale = [row[0] for row in await cur.fetchall()]
            for job_id in stale:
                await _append(conn, job_id, [lost_event(code)], self.seal_key)
                await _enqueue(conn, job_id)
        return sorted(stale)

    async def create_webhook(self, webhook: Webhook) -> None:
        async with await self._connect() as conn, conn.transaction():
            await conn.execute(
                f"INSERT INTO webhooks ({_WEBHOOK_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    webhook.webhook_id,
                    webhook.owner,
                    webhook.role,
                    webhook.url,
                    list(webhook.events),
                    webhook.app_id,
                    webhook.created_at,
                ),
            )

    async def list_webhooks(self, owner: str, role: str) -> list[Webhook]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_WEBHOOK_COLUMNS} FROM webhooks WHERE owner = %s AND role = %s "
                "ORDER BY created_at",
                (owner, role),
            )
            return [_webhook(r) for r in await cur.fetchall()]

    async def delete_webhook(self, owner: str, role: str, webhook_id: str) -> bool:
        async with await self._connect() as conn, conn.transaction():
            cur = await conn.execute(
                "DELETE FROM webhooks WHERE webhook_id = %s AND owner = %s AND role = %s",
                (webhook_id, owner, role),
            )
            return bool(cur.rowcount)

    async def list_deliveries(self, webhook_id: str, limit: int) -> list[Delivery]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_DELIVERY_COLUMNS} FROM webhook_deliveries WHERE webhook_id = %s "
                "ORDER BY created_at DESC LIMIT %s",
                (webhook_id, limit),
            )
            return [_delivery(r) for r in await cur.fetchall()]

    async def due_deliveries(self, limit: int, lease: timedelta) -> list[tuple[Delivery, Webhook]]:
        """Claim due deliveries: each is leased until it is recorded or the lease ends, so two
        workers never send the same one at once."""
        async with await self._connect() as conn, conn.transaction():
            cur = await conn.execute(
                f"SELECT {_DELIVERY_COLUMNS} FROM webhook_deliveries "
                "WHERE state = 'pending' AND next_attempt_at <= now() "
                "ORDER BY next_attempt_at LIMIT %s FOR UPDATE SKIP LOCKED",
                (limit,),
            )
            due = [_delivery(r) for r in await cur.fetchall()]
            out = []
            for d in due:
                await conn.execute(
                    "UPDATE webhook_deliveries SET next_attempt_at = now() + %s "
                    "WHERE delivery_id = %s",
                    (lease, d.delivery_id),
                )
                wcur = await conn.execute(
                    f"SELECT {_WEBHOOK_COLUMNS} FROM webhooks WHERE webhook_id = %s",
                    (d.webhook_id,),
                )
                row = await wcur.fetchone()
                if row is not None:
                    out.append((d, _webhook(row)))
            return out

    async def record_delivery(
        self,
        delivery_id: str,
        delivered: bool,
        status_code: int | None,
        error: str | None,
        next_attempt_at: datetime | None,
    ) -> None:
        state = "delivered" if delivered else "pending" if next_attempt_at else "failed"
        async with await self._connect() as conn, conn.transaction():
            await conn.execute(
                "UPDATE webhook_deliveries SET state = %s, attempts = attempts + 1, "
                "next_attempt_at = %s, last_status_code = %s, last_error = %s, "
                "updated_at = now() WHERE delivery_id = %s",
                (
                    state,
                    None if delivered else next_attempt_at,
                    status_code,
                    error,
                    delivery_id,
                ),
            )

    async def events(self, job_id: str) -> list[EvidenceEvent]:
        async with await self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM evidence_events WHERE job_id = %s ORDER BY seq",
                (job_id,),
            )
            rows = await cur.fetchall()
        return [_event(r) for r in rows]

    async def submit_review(
        self,
        job_id: str,
        reviewer: str,
        idem_key: str,
        request_hash: str,
        decision: str,
        comments: str,
        max_revisions: int = MAX_HUMAN_REVISIONS,
    ) -> ReviewResult:
        async with await self._connect() as conn, conn.transaction():
            # Lock the job row: concurrent reviews of one job are serialized here.
            cur = await conn.execute(
                f"SELECT {_COLUMNS} FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,)
            )
            row = await cur.fetchone()
            if row is None:
                return ReviewResult(job=None, conflict="not-found")
            job = _record(row)
            cur = await conn.execute(
                "SELECT round, reviewer, decision, comments, request_hash FROM reviews "
                "WHERE job_id = %s AND idem_key = %s",
                (job_id, idem_key),
            )
            prior = await cur.fetchone()
            if prior is not None:
                if prior[4] != request_hash:
                    return ReviewResult(job=job, conflict="key-reused")
                return ReviewResult(job=job, review=_review_row(prior), replayed=True)
            conflict = check_review(job, reviewer, decision, max_revisions)
            if conflict:
                return ReviewResult(job=job, conflict=conflict)
            cur = await conn.execute("SELECT count(*) FROM reviews WHERE job_id = %s", (job_id,))
            count = await cur.fetchone()
            review = ReviewDecision(
                decision=decision,  # type: ignore[arg-type]
                comments=comments,
                reviewer=reviewer,
                round=int(count[0]) + 1 if count else 1,
            )
            await conn.execute(
                "INSERT INTO reviews (job_id, round, reviewer, decision, comments, idem_key, "
                "request_hash) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (job_id, review.round, reviewer, decision, comments, idem_key, request_hash),
            )
            cur = await conn.execute(
                "UPDATE jobs SET status = %s, human_revisions = human_revisions + %s, "
                f"pending_review = %s, updated_at = now() WHERE job_id = %s RETURNING {_COLUMNS}",
                (
                    "revising" if decision == "revise" else "finalizing",
                    int(decision == "revise"),
                    review.model_dump_json(),
                    job_id,
                ),
            )
            updated = await cur.fetchone()
            await _append(conn, job_id, [review_event(review)], self.seal_key)
            return ReviewResult(job=_record(updated) if updated else job, review=review)

    def checkpointer(self) -> AbstractAsyncContextManager[BaseCheckpointSaver[Any]]:
        return postgres_checkpointer(self.url, setup=self.migrate)
