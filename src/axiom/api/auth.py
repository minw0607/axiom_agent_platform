"""Role-scoped API keys (X-API-Key). Keys map to a named principal and one role."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Literal

from fastapi import Request, Security
from fastapi.security import APIKeyHeader

from axiom.api.errors import Problem
from axiom.api.ratelimit import RateLimits
from axiom.settings import Settings

Role = Literal["submitter", "reviewer", "auditor"]
# Declared as a security scheme so the /docs page offers an Authorize button. auto_error is
# off so a missing key still gets the API's own 401 problem response.
API_KEY = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="A submitter, reviewer or auditor key from SUBMITTER_API_KEYS, "
    "REVIEWER_API_KEYS or AUDITOR_API_KEYS",
)


@dataclass(frozen=True)
class Principal:
    name: str
    role: Role


def _match(presented: str, keys: dict[str, str]) -> str | None:
    found = None
    for key, name in keys.items():
        # Compare against every key so timing does not reveal which prefix matched.
        if hmac.compare_digest(presented.encode(), key.encode()):
            found = name
    return found


def authenticate(settings: Settings, presented: str | None) -> Principal:
    if not presented:
        raise Problem(
            401, "unauthorized", "An API key is required", "Send the key in the X-API-Key header."
        )
    for role, keys in (
        ("submitter", settings.submitter_keys),
        ("reviewer", settings.reviewer_keys),
        ("auditor", settings.auditor_keys),
    ):
        name = _match(presented, keys)
        if name is not None:
            return Principal(name=name, role=role)  # type: ignore[arg-type]
    raise Problem(401, "unauthorized", "The API key is not valid")


def require(*roles: Role):  # type: ignore[no-untyped-def]
    def dependency(request: Request, key: str | None = Security(API_KEY)) -> Principal:
        settings: Settings = request.app.state.settings
        # One request, one identity: with two keys there is no safe way to pick one, so a
        # request carrying more than one is refused rather than resolved (PIS-07).
        if len(request.headers.getlist("x-api-key")) > 1:
            raise Problem(
                401, "unauthorized", "Send one API key", "This request has more than one X-API-Key."
            )
        principal = authenticate(settings, key)
        # Counted after authentication, so only real keys have buckets, and before the role
        # check, so a key probing routes it may not use spends its allowance too.
        limits: RateLimits = request.app.state.rate_limits
        wait = limits.check(request.method, f"{principal.role}:{principal.name}")
        if wait is not None:
            raise Problem(
                429,
                "rate-limited",
                "Too many requests for this key",
                f"Retry after {wait} seconds.",
                headers={"Retry-After": str(wait)},
            )
        if principal.role not in roles:
            raise Problem(403, "forbidden", "This key's role cannot perform this action")
        return principal

    return dependency
