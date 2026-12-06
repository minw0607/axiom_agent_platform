"""Webhook registrations and deliveries, as the job store keeps them."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

# The statuses a client can be notified of: the ones where someone has something to do or
# the job has ended. Running, revising and finalizing pass too quickly to be worth a call.
NotifyStatus = Literal["awaiting_review", "approved", "rejected", "failed"]
NOTIFY_STATUSES: tuple[NotifyStatus, ...] = ("awaiting_review", "approved", "rejected", "failed")
DeliveryState = Literal["pending", "delivered", "failed"]


class Webhook(BaseModel):
    webhook_id: str
    owner: str  # the principal's name
    role: str  # the principal's role: a submitter hears only about their own jobs
    url: str
    events: list[NotifyStatus]
    app_id: str | None = None  # None: every app
    created_at: datetime


class Delivery(BaseModel):
    delivery_id: str
    webhook_id: str
    job_id: str
    app_id: str
    status: NotifyStatus
    state: DeliveryState = "pending"
    attempts: int = 0
    next_attempt_at: datetime | None = None
    last_status_code: int | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime


def new_webhook_id() -> str:
    return f"whk_{uuid.uuid4().hex}"


def new_delivery_id() -> str:
    return f"dlv_{uuid.uuid4().hex}"


def hears(webhook: Webhook, submitter: str, app_id: str, status: str) -> bool:
    """Whether a webhook is told about this change: the same jobs its owner can list."""
    return (
        status in webhook.events
        and (webhook.app_id is None or webhook.app_id == app_id)
        and (webhook.role != "submitter" or webhook.owner == submitter)
    )


def payload(delivery: Delivery) -> dict[str, Any]:
    """What is sent: which job changed and to what, never its content."""
    return {
        "type": "job.status_changed",
        "delivery_id": delivery.delivery_id,
        "webhook_id": delivery.webhook_id,
        "job_id": delivery.job_id,
        "app_id": delivery.app_id,
        "status": delivery.status,
        "occurred_at": delivery.created_at.isoformat(),
        "links": {"job": f"/v1/apps/{delivery.app_id}/jobs/{delivery.job_id}"},
    }
