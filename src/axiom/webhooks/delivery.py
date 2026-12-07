"""Sending due webhook deliveries, with retries and backoff (ADR 0020).

The worker calls `deliver_due` in its loop. Each delivery is checked again before it is
sent: the host must still be allowed, and every address it resolves to must be public. The
request goes to a checked address, with the host name for TLS and the Host header, no
redirects, no proxy from the environment, and a short timeout. A 2xx answer delivers it;
anything else is retried on a fixed schedule, then the delivery fails. Only the status
code or a short reason is kept, never the receiver's body.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx

from axiom.jobs.store import JobStore
from axiom.settings import Settings
from axiom.webhooks.destination import (
    Destination,
    DestinationRefused,
    Resolver,
    parse,
    public_addresses,
    system_resolver,
)
from axiom.webhooks.models import Delivery, Webhook, payload
from axiom.webhooks.signing import HEADER, signature, webhook_secret

log = logging.getLogger("axiom.webhooks")

# Seconds to wait after each failed attempt; after the last, the delivery fails.
RETRY_SECONDS = (10, 60, 300, 1800, 7200)
TIMEOUT_SECONDS = 5.0
LEASE = timedelta(seconds=60)
BATCH = 20

Sender = Callable[[Destination, str, dict[str, str], bytes], Awaitable[int]]


async def https_sender(
    dest: Destination, address: str, headers: dict[str, str], body: bytes
) -> int:
    """POST to a checked address. TLS still verifies the certificate for the host name."""
    literal = f"[{address}]" if ":" in address else address
    host = dest.host if dest.port == 443 else f"{dest.host}:{dest.port}"
    async with httpx.AsyncClient(
        timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False
    ) as client:
        response = await client.post(
            f"https://{literal}:{dest.port}{dest.path}",
            content=body,
            headers={**headers, "Host": host},
            extensions={"sni_hostname": dest.host},
        )
        return response.status_code


def enabled(settings: Settings) -> bool:
    """Webhooks need an allow-list and the key their secrets derive from (fail closed)."""
    return bool(settings.webhook_hosts) and bool(settings.webhook_signing_key)


def body_and_headers(
    delivery: Delivery,
    webhook: Webhook,
    server_key: str,
    now: int,
    retired_keys: tuple[str, ...] = (),
) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload(delivery), separators=(",", ":"), sort_keys=True).encode()
    secret = webhook_secret(server_key, webhook.webhook_id)
    retired = [webhook_secret(k, webhook.webhook_id) for k in retired_keys]
    return body, {
        "Content-Type": "application/json",
        "User-Agent": "axiom-webhooks/1",
        "Axiom-Delivery": delivery.delivery_id,
        HEADER: signature(secret, now, body, *retired),
    }


async def send_one(
    delivery: Delivery,
    webhook: Webhook,
    settings: Settings,
    sender: Sender,
    resolve: Resolver,
) -> tuple[bool, int | None, str | None, bool]:
    """(delivered, status code, error, worth retrying)."""
    try:
        dest = parse(webhook.url, settings.webhook_hosts)
    except DestinationRefused as exc:
        return False, None, str(exc), False  # the host was taken off the allow-list
    try:
        addresses = public_addresses(dest, resolve)
    except DestinationRefused as exc:
        return False, None, str(exc), True  # DNS can change; try again later
    assert settings.webhook_signing_key is not None
    body, headers = body_and_headers(
        delivery,
        webhook,
        settings.webhook_signing_key,
        int(time.time()),
        settings.webhook_signing_keys_retired,
    )
    try:
        code = await sender(dest, addresses[0], headers, body)
    except httpx.HTTPError as exc:
        return False, None, f"request failed ({type(exc).__name__})", True
    if 200 <= code < 300:
        return True, code, None, False
    return False, code, f"HTTP {code}", True


async def deliver_due(
    store: JobStore,
    settings: Settings,
    sender: Sender = https_sender,
    resolve: Resolver = system_resolver,
) -> int:
    """Send what is due. Returns how many deliveries were attempted."""
    if not enabled(settings):
        return 0
    due = await store.due_deliveries(BATCH, LEASE)
    for delivery, webhook in due:
        delivered, code, error, retry = await send_one(delivery, webhook, settings, sender, resolve)
        attempt = delivery.attempts + 1
        next_at = None
        if not delivered and retry and attempt <= len(RETRY_SECONDS):
            next_at = datetime.now(UTC) + timedelta(seconds=RETRY_SECONDS[attempt - 1])
        if not delivered:
            log.info("webhook delivery %s attempt %d: %s", delivery.delivery_id, attempt, error)
        await store.record_delivery(delivery.delivery_id, delivered, code, error, next_at)
    return len(due)
