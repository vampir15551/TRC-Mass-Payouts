"""Memory-safe key handling and X-API-Key auth.

Key loading itself now lives in :mod:`app.signers` (which picks a software
key via :mod:`app.key_providers`, or a non-extractable YubiKey card key).
This module keeps the shared ``wipe_bytearray`` helper, the process-exit
lock hook, and the API-key auth dependency.

Honest disclosure on what wipe buys you for SIGNER=local in CPython:

  - We read the key as raw bytes (no Python ``str`` decode) so the worst
    case where CPython interns or codec-buffers the hex value can't
    happen. Backends honour this as best the underlying interface allows.

  - We hex-decode bytes → bytearray, the only Python type whose backing
    buffer we can deterministically zero. ``wipe_bytearray`` does that.

  - We then construct ``tronpy.PrivateKey`` from ``bytes(bytearray)``.
    That makes a copy that lives inside the PrivateKey object until
    ``destroy()``. CPython's GC will eventually reclaim it but does NOT
    zero the memory. There is no portable way to wipe immutable bytes
    in CPython — this is a CPython limitation, not a code smell.

  - The strongest mitigation for a software key is a short-lived process
    (~10 min auto-shutdown) + the provider's ``lock()`` on exit. For a
    key that never enters the process at all, use ``SIGNER=yubikey``.

In short: ``wipe_bytearray`` is real but bounded by process lifetime;
SIGNER=yubikey removes the exposure entirely.
"""
from __future__ import annotations

import hmac
import logging

from fastapi import HTTPException, Request

from app.config import AUTH_TOKEN

log = logging.getLogger("payouts")


def wipe_bytearray(buf: bytearray) -> None:
    """Overwrite a bytearray with zeros."""
    for i in range(len(buf)):
        buf[i] = 0


def lock_key_store() -> None:
    """Best-effort lock of the active signer at process exit.

    SIGNER=local → signs out 1Password (env backend is a no-op);
    SIGNER=yubikey → closes the card session. Called by the lifespan
    handler and the idle-shutdown path.
    """
    from app.signers import signer
    signer.lock()


# ---------------------------------------------------------------------------
# X-API-Key auth dependency
# ---------------------------------------------------------------------------


def verify_api_key(request: Request) -> str:
    """Validate X-API-Key header (constant-time comparison)."""
    if not AUTH_TOKEN:
        raise HTTPException(500, "AUTH_TOKEN not configured")

    api_key = request.headers.get("X-API-Key", "")
    # Compare as bytes: hmac.compare_digest raises TypeError on a non-ASCII
    # str (uvicorn decodes headers as latin-1, and h11 permits bytes
    # 0x80-0xFF in a header value), which would surface as a 500 instead of
    # a clean 401. latin-1 round-trips every possible header byte 1:1.
    if not api_key or not hmac.compare_digest(
        api_key.encode("latin-1", "replace"), AUTH_TOKEN.encode("utf-8")
    ):
        raise HTTPException(401, "Invalid or missing X-API-Key")

    return api_key
