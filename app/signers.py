"""Transaction signers: local software key or an on-card YubiKey key.

Two backends, chosen by the ``SIGNER`` config:

  - ``local``   — the historical path. The private key is read (from
    1Password / env via key_providers), a tronpy ``PrivateKey`` is built,
    the source bytes are wiped. The key still lives in process memory for
    the process lifetime. See security.py for the honest disclosure.

  - ``yubikey`` — the key lives ON a YubiKey 5 OpenPGP applet and is
    NON-EXTRACTABLE. The service never sees private key bytes; it hands
    the 32-byte transaction hash to the card and gets back a signature.
    One PIN entry at startup covers the whole settlement session (the
    card's PW1-multi flag), and a touch (cached ~15s) authorises each
    burst of signatures.

Both backends expose a ``key`` object that is duck-type compatible with
tronpy's ``PrivateKey`` for signing purposes — it has ``.public_key`` and
``.sign_msg_hash(hash) -> Signature`` — so ``Transaction.sign(key)`` works
unchanged for either backend, and nothing else in tron_client has to know
which one is active.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from typing import Protocol

from tronpy.keys import PrivateKey, PublicKey, Signature

from app.config import SIGNER, YUBIKEY_READER

log = logging.getLogger("payouts")

# secp256k1 group order — for low-s normalisation (BIP-62 / EIP-2).
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_HALF_N = _SECP256K1_N // 2


# ---------------------------------------------------------------------------
# Pure signature helpers (no hardware — unit-tested against tronpy)
# ---------------------------------------------------------------------------

def build_recoverable_signature(r: int, s: int, digest: bytes, pub64: bytes) -> Signature:
    """Turn a bare ECDSA (r, s) over `digest` into a TRON 65-byte signature.

    Steps:
      1. Normalise to low-s (TRON/Ethereum reject high-s as malleable).
      2. Try both recovery ids (v = 0/1), keeping the one whose recovered
         public key equals `pub64` (the known signer key). This is exact,
         not heuristic — the wrong v recovers a different key. (v = 2/3
         would require r >= n, probability ~2^-128 — not handled.)

    `pub64` is the uncompressed public key WITHOUT the 0x04 prefix
    (64 bytes), matching tronpy's PublicKey.to_bytes().
    """
    from coincurve import PublicKey as CCPublicKey

    if s > _HALF_N:
        s = _SECP256K1_N - s
    r_b = r.to_bytes(32, "big")
    s_b = s.to_bytes(32, "big")
    for v in (0, 1):
        candidate = r_b + s_b + bytes([v])
        try:
            recovered = CCPublicKey.from_signature_and_message(
                candidate, digest, hasher=None,
            ).format(compressed=False)[1:]
        except Exception:
            continue
        if recovered == pub64:
            return Signature(candidate)
    raise ValueError("could not recover a matching public key from (r, s)")


def split_rs(raw64: bytes) -> tuple[int, int]:
    if len(raw64) != 64:
        raise ValueError(f"expected 64-byte r||s, got {len(raw64)}")
    return int.from_bytes(raw64[:32], "big"), int.from_bytes(raw64[32:], "big")


# ---------------------------------------------------------------------------
# Card-backed "private key" — quacks like tronpy.PrivateKey for signing
# ---------------------------------------------------------------------------

class CardBackedKey:
    """A stand-in for tronpy's PrivateKey whose signing happens on the card.

    Exposes exactly the two members Transaction.sign() touches:
    ``public_key`` and ``sign_msg_hash``.
    """

    def __init__(self, card, pub_point: bytes):
        # pub_point is 04||X||Y (65 bytes); tronpy PublicKey wants 64.
        self._card = card
        self._pub64 = pub_point[1:] if len(pub_point) == 65 else pub_point
        self.public_key = PublicKey(self._pub64)
        self._lock = threading.Lock()

    def sign_msg_hash(self, message_hash: bytes) -> Signature:
        with self._lock:
            raw = self._card.sign_hash(message_hash)  # 64-byte r||s
        r, s = split_rs(raw)
        return build_recoverable_signature(r, s, message_hash, self._pub64)


# ---------------------------------------------------------------------------
# Signer backends
# ---------------------------------------------------------------------------

class Signer(Protocol):
    key: object      # object with .public_key + .sign_msg_hash (tronpy-compatible)
    address: str

    def load(self) -> None: ...

    def lock(self) -> None: ...


class LocalSigner:
    """Software key from 1Password / env (see key_providers)."""

    def __init__(self) -> None:
        self.key: object = None
        self.address: str = ""
        self._provider = None

    def load(self) -> None:
        from app.key_providers import get_key_provider
        from app.security import wipe_bytearray

        self._provider = get_key_provider()
        raw_key = self._provider.get_private_key()
        priv = PrivateKey(bytes(raw_key))
        wipe_bytearray(raw_key)
        self.key = priv
        self.address = priv.public_key.to_base58check_address()
        log.info("Signer: local software key")

    def lock(self) -> None:
        if self._provider is not None:
            self._provider.lock()


class YubiKeySigner:
    """Non-extractable key on a YubiKey 5 OpenPGP applet.

    PIN source: the ``YUBIKEY_PIN`` env var (set once by run.sh, deleted
    from the environment immediately after we read it). The PIN str copy
    itself can't be wiped in CPython — acceptable: without the physical
    card it signs nothing. No private key ever enters this process.
    """

    _PIN_ENV = "YUBIKEY_PIN"

    def __init__(self) -> None:
        self.key: object = None
        self.address: str = ""
        self._card = None

    def load(self) -> None:
        from app.openpgp_card import OpenPGPCard, CardError

        pin = os.environ.get(self._PIN_ENV, "")
        # Remove immediately so a child process / os.environ dump can't see it.
        os.environ.pop(self._PIN_ENV, None)
        if not pin:
            log.error(
                "SIGNER=yubikey requires the signing PIN in %s "
                "(run.sh prompts for it). Not set — aborting.",
                self._PIN_ENV,
            )
            sys.exit(1)

        try:
            card = OpenPGPCard(reader_substr=YUBIKEY_READER).connect()
            card.verify_sign_pin(pin)
            pub_point = card.read_signature_pubkey()
        except CardError as exc:
            log.error("YubiKey signer init failed: %s", exc)
            sys.exit(1)

        self._card = card
        self.key = CardBackedKey(card, pub_point)
        self.address = self.key.public_key.to_base58check_address()
        log.info("Signer: YubiKey OpenPGP (non-extractable) | wallet %s", self.address)

    def lock(self) -> None:
        if self._card is not None:
            self._card.close()
            log.info("YubiKey card session closed")


# ---------------------------------------------------------------------------
# Factory / singleton
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, type] = {
    "local": LocalSigner,
    "yubikey": YubiKeySigner,
}


def build_signer() -> Signer:
    cls = _REGISTRY.get(SIGNER)
    if cls is None:
        log.error("Unknown SIGNER=%r (valid: %s)", SIGNER, ", ".join(sorted(_REGISTRY)))
        sys.exit(1)
    return cls()


# One signer per process; loaded in tron.init(), locked at shutdown.
signer: Signer = build_signer()
