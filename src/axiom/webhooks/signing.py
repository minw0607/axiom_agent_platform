"""Webhook signatures.

Each webhook's secret is derived from the server key and the webhook's ID, so no secret is
stored: a copy of the database cannot be used to forge notifications. The client gets its
secret once, when it registers the webhook.

The `Axiom-Signature` header is `t=<unix seconds>,v1=<hex>`, where v1 is HMAC-SHA256 of
"<t>.<body>" under the secret. A receiver recomputes it and rejects an old `t` to stop
replays.
"""

from __future__ import annotations

import hashlib
import hmac

HEADER = "Axiom-Signature"


def webhook_secret(server_key: str, webhook_id: str) -> str:
    # Domain-separated from the evidence seals that use the same key.
    message = f"axiom-webhook-secret:{webhook_id}".encode()
    return "whsec_" + hmac.new(server_key.encode(), message, hashlib.sha256).hexdigest()


def signature(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


def verify(secret: str, header: str, body: bytes, now: int, tolerance: int = 300) -> bool:
    """What a receiver does: the reference check, also used in tests."""
    try:
        fields = dict(part.split("=", 1) for part in header.split(","))
        timestamp = int(fields["t"])
    except (KeyError, ValueError):
        return False
    if abs(now - timestamp) > tolerance:
        return False
    return hmac.compare_digest(signature(secret, timestamp, body), header)
