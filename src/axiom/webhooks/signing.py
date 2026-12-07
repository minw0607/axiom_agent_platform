"""Webhook signatures.

Each webhook's secret is derived from WEBHOOK_SIGNING_KEY and the webhook's ID, so no secret
is stored: a copy of the database cannot be used to forge notifications. The client gets its
secret once, when it registers the webhook. The signing key is never the evidence seal key
(ADR 0020).

The `Axiom-Signature` header is `t=<unix seconds>,v1=<hex>`, where v1 is HMAC-SHA256 of
"<t>.<body>" under the secret. A receiver recomputes it and rejects an old `t` to stop
replays. After a key rotation the header carries one more `v1=` for each retired key, so a
receiver holding a secret from before the rotation keeps working until it registers again.
A receiver accepts the delivery if any v1 matches.
"""

from __future__ import annotations

import hashlib
import hmac

HEADER = "Axiom-Signature"


def webhook_secret(server_key: str, webhook_id: str) -> str:
    # Domain-separated, so the derived secrets can never double as anything else.
    message = f"axiom-webhook-secret:{webhook_id}".encode()
    return "whsec_" + hmac.new(server_key.encode(), message, hashlib.sha256).hexdigest()


def _mac(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def signature(secret: str, timestamp: int, body: bytes, *retired: str) -> str:
    """The header value: a v1 under `secret`, then one under each of the `retired` secrets."""
    macs = ",".join(f"v1={_mac(s, timestamp, body)}" for s in (secret, *retired))
    return f"t={timestamp},{macs}"


def verify(secret: str, header: str, body: bytes, now: int, tolerance: int = 300) -> bool:
    """What a receiver does: the reference check, also used in tests."""
    try:
        pairs = [part.split("=", 1) for part in header.split(",")]
        timestamps = [int(v) for k, v in pairs if k == "t"]
        macs = [v for k, v in pairs if k == "v1"]
    except ValueError:
        return False
    if len(timestamps) != 1 or not macs or abs(now - timestamps[0]) > tolerance:
        return False
    expected = _mac(secret, timestamps[0], body)
    return any(hmac.compare_digest(expected, m) for m in macs)
