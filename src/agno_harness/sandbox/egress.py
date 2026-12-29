"""SSRF and hostname safety validator for dynamic sandbox egress requests."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Sequence

DEFAULT_BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".corp",
    ".arpa",
    ".localhost",
    ".localdomain",
)

_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_IPV6_ULA_NETWORK = ipaddress.IPv6Network("fc00::/7")
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

DNSResolver = Callable[[str, int], Awaitable[Sequence[str]]]


async def _default_dns_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr not in seen:
            seen.append(addr)
    return seen


def _check_public_ip(ip_str: str) -> None:
    """Verify ``ip_str`` is a globally routable public IP address."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise ValueError(f"DNS resolved to invalid IP address {ip_str!r}.") from exc

    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1) so they cannot bypass v4 checks.
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        _check_public_ip(str(addr.ipv4_mapped))
        return

    if addr.is_unspecified:
        raise ValueError(f"Blocked unspecified IP address: {addr}")
    if addr.is_loopback:
        raise ValueError(f"Blocked loopback IP address: {addr}")
    if addr.is_link_local:
        raise ValueError(f"Blocked link-local / metadata IP address: {addr}")
    if addr.is_multicast:
        raise ValueError(f"Blocked multicast IP address: {addr}")
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK:
        raise ValueError(f"Blocked CGNAT IP address (100.64.0.0/10): {addr}")
    if isinstance(addr, ipaddress.IPv6Address) and addr in _IPV6_ULA_NETWORK:
        raise ValueError(f"Blocked IPv6 unique local address (fc00::/7): {addr}")
    if addr.is_private:
        raise ValueError(f"Blocked private IP address: {addr}")
    if addr.is_reserved:
        raise ValueError(f"Blocked reserved IP address: {addr}")
    if not addr.is_global:
        raise ValueError(f"Blocked non-globally-routable IP address: {addr}")


def _matches_domain_pattern(host: str, pattern: str) -> bool:
    cleaned = pattern.strip().lower()
    if cleaned.startswith("*."):
        suffix = cleaned[1:]  # ".example.com"
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == cleaned


class EgressGuard:
    """Validate dynamic read-only egress hostnames against SSRF and private networks.

    Checks performed in order:
    1. Hostname syntax (rejects raw IP literals, wildcards, schemes, ports, paths, single-label hosts).
    2. Blocked names and suffixes (``localhost``, ``.local``, ``.internal``, ``.lan``,
       ``.home``, ``.corp``, ``.arpa``, plus custom ``blocked_suffixes``).
    3. Optional ``allowed_domains`` operator allowlist (exact or leading ``*.example.com``).
    4. Async DNS resolution verifying *every* returned IP is globally routable.
    """

    def __init__(
        self,
        *,
        blocked_suffixes: Sequence[str] = DEFAULT_BLOCKED_SUFFIXES,
        allowed_domains: Sequence[str] | None = None,
        resolver: DNSResolver | None = None,
    ) -> None:
        self.blocked_suffixes: tuple[str, ...] = tuple(
            s.lower() if s.startswith(".") else f".{s.lower()}" for s in blocked_suffixes
        )
        self.allowed_domains: tuple[str, ...] | None = (
            tuple(d.strip().lower() for d in allowed_domains)
            if allowed_domains is not None
            else None
        )
        self._resolver: DNSResolver = resolver or _default_dns_resolver

    def validate_syntax(self, raw_host: str) -> str:
        """Synchronously validate hostname syntax, suffixes, and optional allowlist."""
        host = raw_host.strip().lower()
        if not host:
            raise ValueError("Egress host must not be empty.")
        if "*" in host:
            raise ValueError(f"Wildcard hosts are not allowed for dynamic egress: {raw_host!r}")
        if any(ch in host for ch in ("/", ":", " ", "\t", "\n", "\r", "\\", "\x00", "@", "?")):
            raise ValueError(
                f"Egress host {raw_host!r} must be a bare domain name without scheme, port, or path."
            )

        # Strip optional brackets to catch IPv6 literals even without colons checked above
        bare = host.strip("[]")
        try:
            ipaddress.ip_address(bare)
        except ValueError:
            pass
        else:
            raise ValueError(f"Raw IP addresses are not allowed for dynamic egress: {raw_host!r}")

        try:
            socket.inet_aton(bare)
        except OSError:
            pass
        else:
            raise ValueError(f"Raw IP addresses are not allowed for dynamic egress: {raw_host!r}")

        if host.startswith(".") or host.endswith(".") or len(host) > 253:
            raise ValueError(f"Malformed egress hostname: {raw_host!r}")

        if host == "localhost" or any(host.endswith(suffix) for suffix in self.blocked_suffixes):
            raise ValueError(
                f"Egress host {raw_host!r} targets a blocked local or internal domain."
            )

        labels = host.split(".")
        if len(labels) < 2:
            raise ValueError(
                f"Single-label hostname {raw_host!r} is not allowed for dynamic egress."
            )
        if labels[-1].isdigit() or all(label.isdigit() for label in labels):
            raise ValueError(f"Numeric hostname {raw_host!r} is not allowed for dynamic egress.")
        if not all(_HOSTNAME_LABEL_RE.match(label) for label in labels):
            raise ValueError(f"Malformed egress hostname: {raw_host!r}")

        if self.allowed_domains is not None and not any(
            _matches_domain_pattern(host, pattern) for pattern in self.allowed_domains
        ):
            raise ValueError(
                f"Egress host {host!r} is not permitted by the configured allowed_domains policy."
            )

        return host

    async def validate_host(self, host: str, port: int = 443) -> str:
        """Validate ``host`` syntactically and verify every resolved DNS IP is public."""
        normalized = self.validate_syntax(host)
        try:
            resolved_ips = list(await self._resolver(normalized, port))
        except Exception as exc:
            raise ValueError(f"Failed to resolve egress host {normalized!r}: {exc}") from exc

        if not resolved_ips:
            raise ValueError(f"DNS lookup returned no addresses for egress host {normalized!r}.")

        for ip_str in resolved_ips:
            _check_public_ip(ip_str)

        return normalized


__all__ = [
    "DEFAULT_BLOCKED_SUFFIXES",
    "DNSResolver",
    "EgressGuard",
]
