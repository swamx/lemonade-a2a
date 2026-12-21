"""Reusable discovery abstractions; remote registries can implement resolve()."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

from ..safe_urls import MAX_URL_LENGTH, UnsafeURL, is_public_address, public_dns_name


class SSRFError(ValueError):
    """A remote agent host failed SSRF validation (private/internal target)."""


@dataclass(frozen=True)
class AgentLocation:
    base_url: str
    card_path: str = "/.well-known/agent-card.json"


def validate_remote_url(url: str, *, allow_local: bool = False) -> str:
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise ValueError("Invalid remote agent URL")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
        raise ValueError("Invalid remote agent URL")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in (("https", "http") if allow_local else ("https",)):
        raise ValueError("Remote URLs must use HTTPS")
    if not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query:
        raise ValueError("Invalid remote agent URL")
    if allow_local:
        return url
    host = parsed.hostname.rstrip(".").lower()
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None  # Not a literal IP (e.g. a domain name); DNS is resolved later.
    if literal is not None:
        if not is_public_address(literal):
            raise SSRFError("Non-public IP addresses are not allowed")
        return url
    try:
        public_dns_name(host)
    except UnsafeURL as exc:
        raise SSRFError("Private or local agent URLs are not allowed") from exc
    return url


def _is_global(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is publicly routable, after unwrapping IPv6 wrappers.

    Delegates to :func:`lemonade_a2a.safe_urls.is_public_address` so discovery and
    the URL policy cannot drift: both now reject IPv4-mapped, 6to4, Teredo and
    NAT64 addresses that hide a private IPv4 target.
    """
    return is_public_address(address)


async def resolve_pinned_addresses(hostname: str, *, allow_local: bool = False) -> list[str]:
    """Resolve `hostname` once and return its validated IP literals, in resolver order.

    Resolving exactly once and pinning the connection to that address (rather
    than letting the HTTP stack re-resolve DNS at connect time) closes the
    classic SSRF-via-DNS-rebinding gap: a hostname that resolves to a public
    address during validation and to a private/internal address moments later
    at connection time.
    """
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFError(f"Could not resolve agent host: {hostname}") from exc
    if not infos:
        raise SSRFError(f"Could not resolve agent host: {hostname}")
    addresses = [info[4][0].split("%", 1)[0] for info in infos]
    # Fail closed if ANY answer is private, including later fallback addresses.
    for resolved in addresses:
        try:
            address = ipaddress.ip_address(resolved)
        except ValueError as exc:
            raise SSRFError("Agent DNS returned an invalid address") from exc
        if not allow_local and not _is_global(address):
            raise SSRFError(f"Agent host resolves to a non-public address: {resolved}")
    return list(dict.fromkeys(addresses))  # every answer vetted; resolver order, no repeats


async def resolve_pinned_address(hostname: str, *, allow_local: bool = False) -> str:
    """The first vetted address of ``hostname`` (see :func:`resolve_pinned_addresses`)."""
    return (await resolve_pinned_addresses(hostname, allow_local=allow_local))[0]


@runtime_checkable
class DiscoveryProvider(Protocol):
    """Anything that turns an agent alias into a location: static maps, marketplaces."""

    async def resolve(self, alias: str) -> AgentLocation: ...


class StaticDiscovery:
    """Explicit trusted alias -> A2A base URL mapping (not network lookup)."""

    def __init__(self, agents: dict[str, AgentLocation]) -> None:
        self._agents = dict(agents)

    async def resolve(self, alias: str) -> AgentLocation:
        try:
            return self._agents[alias]
        except KeyError as exc:
            raise LookupError(f"Unknown agent alias: {alias}") from exc
