"""BER-TLV and signing plumbing for the OpenPGP card client.

These are the parts that must be exactly right for key import and pubkey
readback; they're pure byte-wrangling and need no hardware.
"""
from __future__ import annotations

from hashlib import sha256

import pytest

from app.openpgp_card import (
    SECP256K1_OID,
    _tlv,
    _tlv_find,
)


class TestTlv:
    def test_short_length(self):
        assert _tlv(0x92, b"\x01\x02") == bytes([0x92, 0x02, 0x01, 0x02])

    def test_two_byte_tag(self):
        out = _tlv(0x7F48, b"\xaa")
        assert out == bytes([0x7F, 0x48, 0x01, 0xAA])

    def test_long_length_81(self):
        val = b"\x00" * 200
        out = _tlv(0x5F48, val)
        assert out[:2] == bytes([0x5F, 0x48])
        assert out[2] == 0x81 and out[3] == 200

    def test_long_length_82(self):
        val = b"\x00" * 300
        out = _tlv(0x30, val)
        assert out[1] == 0x82
        assert int.from_bytes(out[2:4], "big") == 300

    def test_find_nested_import_header(self):
        """The exact structure import_sig_key builds must round-trip."""
        priv = bytes(range(32))
        pub = b"\x04" + bytes(range(64))
        key_desc = bytes([0x92, 32, 0x99, 65])
        ehl = _tlv(
            0x4D,
            _tlv(0xB6, b"") + _tlv(0x7F48, key_desc) + _tlv(0x5F48, priv + pub),
        )
        assert _tlv_find(ehl, 0x7F48) == key_desc
        assert _tlv_find(ehl, 0x5F48) == priv + pub
        assert _tlv_find(ehl, 0xB6) == b""

    def test_find_pubkey_point_in_generate_response(self):
        point = b"\x04" + bytes(range(64))
        resp = _tlv(0x7F49, _tlv(0x86, point))
        assert _tlv_find(resp, 0x86) == point

    def test_find_returns_none_when_absent(self):
        assert _tlv_find(_tlv(0x30, b"abc"), 0x86) is None


class TestSignHash:
    """sign_hash hands back the card's raw r||s and rejects anything else."""

    @staticmethod
    def _card_returning(monkeypatch, resp: bytes):
        from app.openpgp_card import OpenPGPCard
        card = OpenPGPCard.__new__(OpenPGPCard)  # no reader / connect needed
        monkeypatch.setattr(card, "_transmit", lambda apdu: resp)
        return card

    def test_raw_rs_passthrough(self, monkeypatch):
        raw = bytes(range(64))
        card = self._card_returning(monkeypatch, raw)
        assert card.sign_hash(sha256(b"m").digest()) == raw

    def test_unexpected_signature_length_raises(self, monkeypatch):
        from app.openpgp_card import CardError
        card = self._card_returning(monkeypatch, b"\x00" * 40)
        with pytest.raises(CardError):
            card.sign_hash(sha256(b"m").digest())

    def test_rejects_non_32_byte_digest(self, monkeypatch):
        from app.openpgp_card import CardError
        card = self._card_returning(monkeypatch, bytes(64))
        with pytest.raises(CardError):
            card.sign_hash(b"short")


def test_secp256k1_oid_constant():
    # OID 1.3.132.0.10 -> 2B 81 04 00 0A
    assert SECP256K1_OID == bytes.fromhex("2B8104000A")


class TestTouchPolicy:
    def test_read_touch_policy_returns_mode_byte(self, monkeypatch):
        from app.openpgp_card import UIF_CACHED, UIF_NAMES, OpenPGPCard
        card = OpenPGPCard.__new__(OpenPGPCard)  # no reader / connect needed
        monkeypatch.setattr(card, "_transmit", lambda apdu: b"\x03\x20")
        assert card.read_touch_policy() == UIF_CACHED
        assert UIF_NAMES[UIF_CACHED] == "cached"

    def test_empty_uif_response_raises(self, monkeypatch):
        from app.openpgp_card import CardError, OpenPGPCard
        card = OpenPGPCard.__new__(OpenPGPCard)
        monkeypatch.setattr(card, "_transmit", lambda apdu: b"")
        with pytest.raises(CardError):
            card.read_touch_policy()


class TestReadTronAddress:
    """The card's TRON address is derived from its public point — same
    result as building the wallet from the software key directly."""

    def test_matches_software_derivation(self, monkeypatch):
        from coincurve import PrivateKey as CCPrivateKey
        from tronpy.keys import PrivateKey
        from app.openpgp_card import OpenPGPCard

        priv_hex = "44" * 32
        pub_point = CCPrivateKey(bytes.fromhex(priv_hex)).public_key.format(
            compressed=False,
        )  # 04||X||Y as the card would return it
        expected = PrivateKey(bytes.fromhex(priv_hex)).public_key.to_base58check_address()

        card = OpenPGPCard.__new__(OpenPGPCard)  # no reader / connect needed
        monkeypatch.setattr(card, "read_signature_pubkey", lambda: pub_point)
        assert card.read_tron_address() == expected


class TestTlvRobustness:
    def test_truncated_two_byte_tag_no_indexerror(self):
        # 0x7F sets the low-5-bits pattern -> parser reads a 2nd tag byte;
        # a truncated buffer must return None, not raise IndexError.
        assert _tlv_find(b"\x7f", 0x86) is None
        assert _tlv_find(b"\x30\x02\xab\xcd\x7f", 0x86) is None

    def test_length_overrun_no_indexerror(self):
        # Length byte claims more bytes than remain.
        assert _tlv_find(b"\x86\x7f\x01\x02", 0x86) is None
