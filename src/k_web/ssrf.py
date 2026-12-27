"""DNS-resolved egress guard for user-supplied URLs before any network request."""

import ipaddress
import socket
from urllib.parse import urlsplit

from .http import Session, WebError

BLOCKED_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})


class SSRFError(WebError):
    """Destination refused before a socket or HTTP request is opened."""


def is_blocked_ip(address: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = ipaddress.ip_address(address)
    candidates = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)
    return any(
        not candidate.is_global or any(candidate in net for net in BLOCKED_NETWORKS)
        for candidate in candidates
    )


def resolve_addresses(hostname: str, port: int) -> list[str]:
    records = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(record[4][0]) for record in records))


def assert_public_url(url: str) -> tuple[str, list[str]]:
    """Require an http(s) URL whose every DNS answer is a globally routable IP."""
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"}:
        raise SSRFError("Refused non-HTTP(S) URL scheme")
    host = parts.hostname
    if not host or parts.username is not None or parts.password is not None:
        raise SSRFError("Refused credential-bearing or hostless URL")
    normalized = host.lower().rstrip(".")
    if normalized in BLOCKED_HOSTNAMES or normalized.endswith(
        (".localhost", ".local", ".internal")
    ):
        raise SSRFError("Refused local/internal hostname")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as error:
        raise SSRFError("Invalid URL port") from error
    try:
        addresses = resolve_addresses(host, port)
    except (OSError, UnicodeError) as error:
        raise SSRFError(
            "DNS resolution failed; refused to open a network request"
        ) from error
    if not addresses:
        raise SSRFError("No DNS address resolved; refused to open a network request")
    if any(is_blocked_ip(address) for address in addresses):
        raise SSRFError(
            "Blocked loopback/private/CGNAT/link-local destination before any network request"
        )
    return parts.scheme, addresses


class GuardedSession(Session):
    """Session whose every hop (including redirects) passes the strict guard."""

    def validate(self, url, via_proxy=False):
        assert_public_url(url)
        return super().validate(url, via_proxy=via_proxy)
