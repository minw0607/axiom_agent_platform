"""Where a webhook may point (threat model T-15, server-side request forgery).

Two checks. At registration: the URL is https, has no credentials or fragment, and its host
is on the operator's allow-list (AXIOM_WEBHOOK_HOSTS). Before every send: the host is
resolved, and every address it resolves to must be public; the request then goes to one of
those checked addresses, with the host name kept for TLS and the Host header, so a DNS
answer that changes between the check and the connection cannot redirect it inside.
Redirects are never followed.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_URL = 2048

Resolver = Callable[[str, int], list[str]]


class DestinationRefused(ValueError):
    """The URL or the address it resolves to is not one the platform will call."""


@dataclass(frozen=True)
class Destination:
    url: str
    host: str
    port: int
    path: str  # path and query, as sent


def parse(url: str, allowed_hosts: frozenset[str]) -> Destination:
    """The registration check: https, no credentials, an allowed host."""
    if len(url) > MAX_URL:
        raise DestinationRefused(f"The URL is longer than {MAX_URL} characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise DestinationRefused("The URL is not valid.") from None
    if parts.scheme != "https":
        raise DestinationRefused("The URL must use https.")
    if parts.username is not None or parts.password is not None:
        raise DestinationRefused("The URL must not contain credentials.")
    if parts.fragment:
        raise DestinationRefused("The URL must not have a fragment.")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise DestinationRefused("The URL has no host.")
    if not allowed_hosts:
        raise DestinationRefused("This environment allows no webhook hosts.")
    if host not in allowed_hosts:
        raise DestinationRefused(f"The host {host} is not on this environment's allow-list.")
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    return Destination(url=url, host=host, port=port or 443, path=path)


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def public_addresses(dest: Destination, resolve: Resolver = system_resolver) -> list[str]:
    """The send-time check: every address the host resolves to must be public. One private
    address refuses the whole host, so a mixed answer cannot be used to reach inside."""
    try:
        addresses = resolve(dest.host, dest.port)
    except OSError:
        raise DestinationRefused(f"The host {dest.host} does not resolve.") from None
    if not addresses:
        raise DestinationRefused(f"The host {dest.host} does not resolve.")
    blocked = [a for a in addresses if not is_public(a)]
    if blocked:
        raise DestinationRefused(f"The host {dest.host} resolves to an address that is not public.")
    return addresses
