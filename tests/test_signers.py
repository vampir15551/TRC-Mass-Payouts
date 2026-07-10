"""Crypto plumbing for the YubiKey signer, tested WITHOUT hardware.

The card only ever produces a bare (r, s) over a hash. Everything that
turns that into a TRON-valid 65-byte recoverable signature — low-s
normalisation and recovery-id search — lives in app.signers and is tested
here against tronpy's own reference signatures and a fake card.
"""
from __future__ import annotations

from hashlib import sha256

import pytest
from coincurve import PrivateKey as CCPrivateKey
from tronpy.keys import PrivateKey

from app.signers import (
    CardBackedKey,
    build_recoverable_signature,
    split_rs,
)

TEST_HEX = "11" * 32


def _der_to_rs(der: bytes) -> tuple[int, int]:
    # minimal DER SEQUENCE{INT r, INT s}
    i = 2 + (der[1] & 0x7F if der[1] & 0x80 else 0)
    rlen = der[i + 1]
    r = int.from_bytes(der[i + 2:i + 2 + rlen], "big")
    j = i + 2 + rlen
    slen = der[j + 1]
    s = int.from_bytes(der[j + 2:j + 2 + slen], "big")
    return r, s


class TestBuildRecoverableSignature:
    def test_matches_tronpy_reference(self):
        """Our (r,s)->65-byte signature must byte-equal tronpy's own."""
        priv = PrivateKey(bytes.fromhex(TEST_HEX))
        pub64 = priv.public_key.to_bytes()
        digest = sha256(b"batch-settle-tx").digest()

        reference = priv.sign_msg_hash(digest).to_bytes()

        # Independently produce (r, s) via coincurve's non-recoverable sign.
        der = CCPrivateKey(bytes.fromhex(TEST_HEX)).sign(digest, hasher=None)
        r, s = _der_to_rs(der)
        ours = build_recoverable_signature(r, s, digest, pub64).to_bytes()

        assert ours == reference

    def test_recovers_correct_address(self):
        priv = PrivateKey(bytes.fromhex("ab" * 32))
        pub64 = priv.public_key.to_bytes()
        digest = sha256(b"whatever").digest()
        der = CCPrivateKey(bytes.fromhex("ab" * 32)).sign(digest, hasher=None)
        r, s = _der_to_rs(der)
        sig = build_recoverable_signature(r, s, digest, pub64)
        recovered = sig.recover_public_key_from_msg_hash(digest).to_base58check_address()
        assert recovered == priv.public_key.to_base58check_address()

    def test_high_s_is_normalised(self):
        """A high-s input must be flipped to low-s and still recover."""
        from app.signers import _SECP256K1_N

        priv = PrivateKey(bytes.fromhex("cd" * 32))
        pub64 = priv.public_key.to_bytes()
        digest = sha256(b"high-s").digest()
        der = CCPrivateKey(bytes.fromhex("cd" * 32)).sign(digest, hasher=None)
        r, s = _der_to_rs(der)
        # Force high-s: coincurve already emits low-s, so flip it ourselves.
        high_s = _SECP256K1_N - s
        sig = build_recoverable_signature(r, high_s, digest, pub64)
        s_out = int.from_bytes(sig.to_bytes()[32:64], "big")
        assert s_out <= _SECP256K1_N // 2
        assert sig.recover_public_key_from_msg_hash(digest).to_bytes() == pub64

    def test_wrong_pubkey_raises(self):
        other = PrivateKey(bytes.fromhex("22" * 32)).public_key.to_bytes()
        digest = sha256(b"x").digest()
        der = CCPrivateKey(bytes.fromhex(TEST_HEX)).sign(digest, hasher=None)
        r, s = _der_to_rs(der)
        with pytest.raises(ValueError):
            build_recoverable_signature(r, s, digest, other)


class TestSplitRs:
    def test_splits_64_bytes(self):
        raw = (123).to_bytes(32, "big") + (456).to_bytes(32, "big")
        assert split_rs(raw) == (123, 456)

    def test_rejects_wrong_length(self):
        with pytest.raises(ValueError):
            split_rs(b"\x00" * 63)


class _FakeCard:
    """Stands in for OpenPGPCard: signs with a software key, returns raw r||s."""

    def __init__(self, priv_hex: str):
        self._cc = CCPrivateKey(bytes.fromhex(priv_hex))
        self.pub_point = self._cc.public_key.format(compressed=False)  # 04||X||Y

    def sign_hash(self, digest: bytes) -> bytes:
        der = self._cc.sign(digest, hasher=None)
        r, s = _der_to_rs(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


class TestCardBackedKey:
    def test_signs_like_the_real_key(self):
        card = _FakeCard(TEST_HEX)
        key = CardBackedKey(card, card.pub_point)

        # Address derived from the card pubkey matches the software key.
        expected = PrivateKey(bytes.fromhex(TEST_HEX)).public_key.to_base58check_address()
        assert key.public_key.to_base58check_address() == expected

        digest = sha256(b"card-signed-tx").digest()
        sig = key.sign_msg_hash(digest)
        assert len(sig.to_bytes()) == 65
        assert sig.recover_public_key_from_msg_hash(digest).to_base58check_address() == expected

    def test_drop_in_for_transaction_sign(self):
        """CardBackedKey must satisfy what tronpy Transaction.sign() touches:
        .public_key and .sign_msg_hash returning a 65-byte Signature."""
        card = _FakeCard("77" * 32)
        key = CardBackedKey(card, card.pub_point)
        assert hasattr(key, "public_key")
        sig = key.sign_msg_hash(sha256(b"z").digest())
        # tronpy's Signature accepts only well-formed 65-byte r||s||v.
        assert sig.to_bytes()[-1] in (0, 1)
