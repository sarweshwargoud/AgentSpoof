# ==========================================================
# FILE: src/agentproof/security/ssrf.py
# PURPOSE: SSRF (Server-Side Request Forgery) protection for outbound tool calls
# PART OF FLOW: Step 2 of 6 (security guard used by agent tools & webhook alerts)
# CALLED BY: agent/tools.py, services/monitoring.py
# CALLS: ipaddress, urllib.parse
# ==========================================================

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


# SSRF = attack where user input tricks your server into calling an internal URL
# like http://169.254.169.254/latest/meta-data (cloud secret keys!) or http://localhost:6379.
class SSRFBlockedError(ValueError):
    # Raised when an outbound URL fails SSRF validation rules.
    pass


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # WHAT: Returns True for loopback, private, link-local, multicast, or unspecified IPs.
    # WHY: [SECURITY] Blocks internal VPC databases, Redis, and cloud metadata endpoints.
    # INPUT -> OUTPUT: IPv4Address("169.254.169.254") -> True.
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_outbound_url(
    url: str,
    allowed_hosts: set[str] | None = None,
    allow_http: bool = False,
    resolve_dns: bool = False,
) -> str:
    # WHAT: Validates that an outbound URL is safe before an agent tool or webhook calls it.
    # WHY: [SECURITY] Prevents prompt-injected URLs from leaking internal secrets.
    # INPUT -> OUTPUT: "https://api.example.com/hook" -> returns URL or raises SSRFBlockedError.
    # Step 1: Parse URL and check scheme (default HTTPS only).
    parsed = urlparse(url.strip())
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme.lower() not in allowed_schemes:
        raise SSRFBlockedError(f"Blocked URL scheme '{parsed.scheme}'; allowed: {sorted(allowed_schemes)}.")

    # Step 2: Require a non-empty hostname and block embedded credentials.
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        raise SSRFBlockedError("Blocked URL with empty hostname.")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("Blocked URL containing embedded credentials.")

    # Step 3: Block well-known local/metadata hostnames immediately.
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local") or host.endswith(".internal"):
        raise SSRFBlockedError(f"Blocked internal hostname '{host}'.")

    # Step 4: If host is a literal IP, block private/loopback/link-local ranges.
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _is_blocked_ip(ip_obj):
        raise SSRFBlockedError(f"Blocked non-public IP address '{host}'.")

    # Step 5: Enforce optional strict allowlist (recommended for agent tools).
    if allowed_hosts is not None:
        normalized = {h.lower().strip(".") for h in allowed_hosts}
        if host not in normalized:
            raise SSRFBlockedError(f"Host '{host}' is not in allowlist {sorted(normalized)}.")

    # Step 6: Optional DNS resolution check defeats DNS rebinding to internal IPs.
    if resolve_dns and ip_obj is None:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise SSRFBlockedError(f"Could not resolve hostname '{host}': {exc}") from exc
        for info in infos:
            resolved_ip = ipaddress.ip_address(info[4][0])
            if _is_blocked_ip(resolved_ip):
                raise SSRFBlockedError(f"Hostname '{host}' resolves to blocked IP '{resolved_ip}'.")

    return url
