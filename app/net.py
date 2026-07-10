"""Network helpers — client IP resolution with X-Forwarded-For support."""
from __future__ import annotations

from fastapi import Request

from app.config import TRUSTED_PROXIES


def client_address(request: Request) -> str:
    """Return the originating client IP for logging / rate limiting.

    By default we trust ONLY the direct peer (request.client.host) — XFF
    headers from clients can be trivially spoofed.

    If the direct peer is in TRUSTED_PROXIES, we walk X-Forwarded-For from
    the RIGHT, skipping trusted-proxy hops, and return the first untrusted
    address. This is the correct direction: proxies APPEND the real peer,
    so a client-supplied "X-Forwarded-For: 1.2.3.4" ends up on the LEFT and
    must be ignored — taking the leftmost value would let any client forge
    its rate-limit identity and bypass the limiter entirely.

    Returns "unknown" only if the peer is missing entirely (extremely
    unusual — would indicate a misconfigured ASGI server).
    """
    direct = request.client.host if request.client else "unknown"
    if direct == "unknown" or not TRUSTED_PROXIES:
        return direct
    if direct not in TRUSTED_PROXIES:
        return direct
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if not xff:
        return direct
    # Walk right-to-left: strip our own trusted proxies, return the first
    # hop we did NOT add. Everything left of it is client-controlled.
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        if hop not in TRUSTED_PROXIES:
            return hop
    # All hops are trusted proxies (unusual) — fall back to the direct peer.
    return direct
