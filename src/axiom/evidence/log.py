"""Append-only, hash-chained evidence events (architecture principle: evidence by default).

Each job has its own chain. An event's hash covers its content and the previous event's
hash, so changing, removing or reordering any past event breaks every later link. Postgres
also refuses UPDATE and DELETE on the table (see jobs/store.py).

Hashes alone hold only against someone who cannot recompute them, and anyone who can write
to the database can. So each event is also sealed: an HMAC of its hash under
EVIDENCE_SEAL_KEY, which the API and worker hold and the database never sees (ADR 0019).
Verification also checks that the chain ends with the event the job's status calls for, so
a chain cut short does not pass either.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

GENESIS = "0" * 64

EventType = Literal[
    "job_submitted",
    "job_started",
    "model_call",
    "tool_call",
    "guardrail_checked",
    "node_completed",
    "node_failed",
    "job_awaiting_review",
    "review_submitted",
    "job_resumed",
    "job_approved",
    "job_rejected",
    "job_failed",
]


class EventDraft(BaseModel):
    """An event before it joins the chain: what happened, who did it, and the details."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: EventType
    actor: str
    payload: dict[str, Any]


class EvidenceEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str
    seq: int
    type: EventType
    actor: str
    at: datetime
    payload: dict[str, Any]
    prev_hash: str
    hash: str
    # HMAC-SHA256 of `hash` under EVIDENCE_SEAL_KEY; None where no key was configured.
    seal: str | None = None


def seal_of(key: str, event_hash: str) -> str:
    return hmac.new(key.encode(), event_hash.encode(), hashlib.sha256).hexdigest()


def _sealed_by_any(seal: str, event_hash: str, keys: Sequence[str]) -> bool:
    return any(hmac.compare_digest(seal, seal_of(k, event_hash)) for k in keys)


def event_hash(
    job_id: str,
    seq: int,
    type: str,
    actor: str,
    at: datetime,
    payload: dict[str, Any],
    prev_hash: str,
) -> str:
    body = {
        "job_id": job_id,
        "seq": seq,
        "type": type,
        "actor": actor,
        "at": at.isoformat(),
        "payload": payload,
        "prev_hash": prev_hash,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def chain(
    job_id: str,
    drafts: list[EventDraft],
    after: EvidenceEvent | None,
    at: datetime,
    seal_key: str | None = None,
) -> list[EvidenceEvent]:
    """Link new events onto the end of a job's chain, sealed when there is a key."""
    seq = after.seq if after else 0
    prev = after.hash if after else GENESIS
    out: list[EvidenceEvent] = []
    for d in drafts:
        seq += 1
        # Round-trip the payload through JSON so the stored and hashed forms are identical.
        payload = json.loads(json.dumps(d.payload, default=str))
        h = event_hash(job_id, seq, d.type, d.actor, at, payload, prev)
        out.append(
            EvidenceEvent(
                job_id=job_id,
                seq=seq,
                type=d.type,
                actor=d.actor,
                at=at,
                payload=payload,
                prev_hash=prev,
                hash=h,
                seal=seal_of(seal_key, h) if seal_key else None,
            )
        )
        prev = h
    return out


# The event a job's chain must end with in each status. A running job may end on any event.
LAST_EVENT: Mapping[str, tuple[str, ...]] = {
    "queued": ("job_submitted",),
    "awaiting_review": ("job_awaiting_review",),
    "revising": ("review_submitted",),
    "finalizing": ("review_submitted",),
    "approved": ("job_approved",),
    "rejected": ("job_rejected",),
    "failed": ("job_failed",),
}


class ChainCheck(BaseModel):
    """Whether a job's evidence can be trusted. `verified` is true only when every link
    holds, no seal is broken, and the chain is not short of what the job's status needs."""

    verified: bool
    events: int
    first_broken_seq: int | None = None
    sealed: Literal["verified", "broken", "not_evaluated"] = "not_evaluated"
    complete: bool | None = None
    reason: str | None = None


def verify_chain(
    events: list[EvidenceEvent],
    seal_key: str | None = None,
    status: str | None = None,
    seals_required: bool = False,
    retired_keys: Sequence[str] = (),
) -> ChainCheck:
    """Recompute every hash and link, check every seal where there is a key, and check the
    last event against the job's status where one is given. Seals are not_evaluated, never
    passed, without a key.

    `seals_required` says, from outside the database, that every event must be sealed. Without
    it a chain with no seals at all reads as written before seals (not_evaluated), so someone
    who can rewrite the table could strip every seal and get not_evaluated instead of broken.
    With it, an unsealed event breaks the chain (ADR 0019).

    `retired_keys` are earlier seal keys kept after a rotation: an event sealed under one of
    them still verifies. They count only alongside a current `seal_key`."""
    ordered = sorted(events, key=lambda e: e.seq)
    prev = GENESIS
    for expected_seq, e in enumerate(ordered, 1):
        recomputed = event_hash(e.job_id, e.seq, e.type, e.actor, e.at, e.payload, e.prev_hash)
        if e.seq != expected_seq or e.prev_hash != prev or e.hash != recomputed:
            return ChainCheck(
                verified=False,
                events=len(events),
                first_broken_seq=e.seq,
                reason=f"the chain breaks at event {e.seq}",
            )
        prev = e.hash

    sealed: Literal["verified", "broken", "not_evaluated"] = "not_evaluated"
    if seal_key and ordered and (seals_required or any(e.seal for e in ordered)):
        sealed = "verified"
        for e in ordered:
            if not (e.seal and _sealed_by_any(e.seal, e.hash, (seal_key, *retired_keys))):
                why = "has no seal" if not e.seal else "has a seal that does not match"
                return ChainCheck(
                    verified=False,
                    events=len(events),
                    first_broken_seq=e.seq,
                    sealed="broken",
                    reason=f"event {e.seq} {why}: the record was rewritten",
                )

    complete: bool | None = None
    reason = None
    if status is not None and status in LAST_EVENT:
        last = ordered[-1].type if ordered else None
        complete = last in LAST_EVENT[status]
        if not complete:
            reason = (
                f"the job is {status} but its record ends with {last or 'no event'}: "
                "events are missing from the end"
            )
    return ChainCheck(
        verified=complete is not False,
        events=len(events),
        sealed=sealed,
        complete=complete,
        reason=reason,
    )
