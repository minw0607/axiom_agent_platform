"""/v1/webhooks: register a URL to be told when a job reaches a status (ADR 0020).

Any role may register one. A webhook hears about the jobs its owner can already list: a
submitter's own jobs, or every job for a reviewer or auditor, optionally for one app. The
notification names the job and its new status, never its content.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, field_validator

from axiom.api.auth import Principal, require
from axiom.api.errors import Problem, problems
from axiom.core.registry import enabled_apps
from axiom.jobs.store import JobStore
from axiom.settings import Settings
from axiom.webhooks.delivery import enabled
from axiom.webhooks.destination import MAX_URL, DestinationRefused, parse
from axiom.webhooks.models import (
    NOTIFY_STATUSES,
    DeliveryState,
    NotifyStatus,
    Webhook,
    new_webhook_id,
)
from axiom.webhooks.signing import HEADER, webhook_secret

MAX_PER_PRINCIPAL = 5
URL_PATTERN = r"^https://[!\"$-?A-~]+$"
ANY_ROLE = ("submitter", "reviewer", "auditor")


class WebhookRequest(BaseModel):
    url: str = Field(
        max_length=MAX_URL,
        # Printable ASCII without '@' or '#', spelled out: '\s' means different things to
        # JSON Schema (ECMAScript) and to the server's regex engine (U+0085, for one), so a
        # URL could be valid by the published schema and still refused.
        pattern=URL_PATTERN,
        description="An https URL in printable ASCII (a non-ASCII host in punycode), with no "
        "credentials or fragment, on a host this environment allows",
    )
    events: list[NotifyStatus] = Field(
        default_factory=lambda: list(NOTIFY_STATUSES),
        min_length=1,
        max_length=len(NOTIFY_STATUSES),
        json_schema_extra={"uniqueItems": True},
        description="The job statuses to be told about; all four by default",
    )
    app_id: str | None = Field(
        default=None, max_length=64, description="Only this app's jobs; every app if absent"
    )

    model_config = {"extra": "forbid"}

    @field_validator("events")
    @classmethod
    def unique(cls, v: list[NotifyStatus]) -> list[NotifyStatus]:
        if len(set(v)) != len(v):
            raise ValueError("each status may be listed once")
        return v


class WebhookOut(BaseModel):
    webhook_id: str
    url: str
    events: list[NotifyStatus]
    app_id: str | None
    created_at: datetime


class WebhookCreated(WebhookOut):
    secret: str = Field(
        description=f"Shown once. Verify each delivery's {HEADER} header with it: "
        "t=<unix seconds>,v1=<hex HMAC-SHA256 of '<t>.<body>'>"
    )


class DeliveryOut(BaseModel):
    delivery_id: str
    job_id: str
    app_id: str
    status: NotifyStatus
    state: DeliveryState
    attempts: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


def _out(w: Webhook) -> WebhookOut:
    return WebhookOut(**w.model_dump(include=set(WebhookOut.model_fields)))


def webhook_routes(settings: Settings, store: JobStore) -> APIRouter:
    router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])
    apps = enabled_apps()

    async def owned(webhook_id: str, principal: Principal) -> Webhook:
        for w in await store.list_webhooks(principal.name, principal.role):
            if w.webhook_id == webhook_id:
                return w
        raise Problem(404, "not-found", "No such webhook")

    @router.post(
        "",
        status_code=201,
        response_model=WebhookCreated,
        summary="Register a URL to be told when a job reaches a status",
        description="403 when this environment will not call the URL (webhooks off, or a host "
        "not on its allow-list); 409 when the key already has the most webhooks allowed.",
        responses=problems(400, 401, 403, 409, 413, 422),
    )
    async def create(
        body: WebhookRequest,
        response: Response,
        principal: Annotated[Principal, Depends(require(*ANY_ROLE))],
    ) -> WebhookCreated:
        if not enabled(settings):
            raise Problem(
                403,
                "webhooks-not-enabled",
                "Webhooks are not enabled here",
                "This environment allows no webhook hosts. Poll the job instead.",
            )
        try:
            parse(body.url, settings.webhook_hosts)
        except DestinationRefused as exc:
            raise Problem(
                403, "webhook-url-not-allowed", "The webhook URL is refused", str(exc)
            ) from None
        if body.app_id is not None and body.app_id not in apps:
            raise Problem(422, "invalid-request", "The request is invalid", "Unknown app_id.")
        if len(await store.list_webhooks(principal.name, principal.role)) >= MAX_PER_PRINCIPAL:
            raise Problem(
                409,
                "webhook-limit",
                "Too many webhooks",
                f"A key may register at most {MAX_PER_PRINCIPAL}. Delete one first.",
            )
        webhook = Webhook(
            webhook_id=new_webhook_id(),
            owner=principal.name,
            role=principal.role,
            url=body.url,
            events=body.events,
            app_id=body.app_id,
            created_at=datetime.now(UTC),
        )
        await store.create_webhook(webhook)
        assert settings.webhook_signing_key is not None
        response.headers["Location"] = f"/v1/webhooks/{webhook.webhook_id}"
        return WebhookCreated(
            **_out(webhook).model_dump(),
            secret=webhook_secret(settings.webhook_signing_key, webhook.webhook_id),
        )

    @router.get(
        "",
        response_model=list[WebhookOut],
        summary="This key's webhooks",
        responses=problems(401),
    )
    async def list_mine(
        principal: Annotated[Principal, Depends(require(*ANY_ROLE))],
    ) -> list[WebhookOut]:
        return [_out(w) for w in await store.list_webhooks(principal.name, principal.role)]

    @router.delete(
        "/{webhook_id}",
        status_code=204,
        summary="Delete a webhook and its pending deliveries",
        responses=problems(401, 404),
    )
    async def delete(
        webhook_id: str,
        principal: Annotated[Principal, Depends(require(*ANY_ROLE))],
    ) -> Response:
        if len(webhook_id) > 64 or not await store.delete_webhook(
            principal.name, principal.role, webhook_id
        ):
            raise Problem(404, "not-found", "No such webhook")
        return Response(status_code=204)

    @router.get(
        "/{webhook_id}/deliveries",
        response_model=list[DeliveryOut],
        summary="Recent deliveries for a webhook, newest first",
        responses=problems(401, 404, 422),
    )
    async def deliveries(
        webhook_id: str,
        principal: Annotated[Principal, Depends(require(*ANY_ROLE))],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> list[DeliveryOut]:
        if len(webhook_id) > 64:
            raise Problem(404, "not-found", "No such webhook")
        webhook = await owned(webhook_id, principal)
        return [
            DeliveryOut(**d.model_dump(include=set(DeliveryOut.model_fields)))
            for d in await store.list_deliveries(webhook.webhook_id, limit)
        ]

    return router
