"""Minimal OpenPGP smart-card client (YubiKey 5 OpenPGP applet) over PC/SC.

Just enough of the OpenPGP card spec v3.4 to run a TRON treasury key that
lives ON the card and can never be exported:

  - SELECT the OpenPGP application
  - VERIFY PW1 (signing PIN) / PW3 (admin PIN)
  - PSO:COMPUTE DIGITAL SIGNATURE over a 32-byte hash  -> raw r||s
  - read the signature public key (04||X||Y)
  - provisioning: set algorithm attributes to secp256k1, set the
    "PW1 valid for several signatures" flag (so one PIN covers a whole
    settlement batch), set the touch/UIF policy, change PINs, and import
    an externally generated EC private key onto the card.

Only the signing side (VERIFY + PSO:CDS + read pubkey) is used by the
running service. The provisioning side is used by
scripts/provision_yubikeys.py.

secp256k1 references:
  - OID 1.3.132.0.10  ->  bytes 2B 81 04 00 0A
  - OpenPGP algorithm id 0x13 = ECDSA
  - AID prefix D2 76 00 01 24 01  (OpenPGP application)

pyscard is imported lazily so the rest of the service (and the test
suite) doesn't need it installed unless SIGNER=yubikey.
"""
from __future__ import annotations

import logging
import subprocess
import sys

log = logging.getLogger("payouts")

# OpenPGP application AID (RID D276000124, app 0x01, version/manufacturer
# wildcarded by the SELECT-by-DF-name match).
_AID = bytes.fromhex("D27600012401")

# secp256k1 curve OID as it appears in OpenPGP algorithm-attribute DOs.
SECP256K1_OID = bytes.fromhex("2B8104000A")
_ALGO_ECDSA = 0x13

# Data Object tags.
_DO_ALGO_ATTR_SIG = 0xC1        # signature-key algorithm attributes
_DO_PW_STATUS = 0xC4            # PW1 status byte (00 = one command, 01 = many)
_DO_UIF_SIG = 0xD6             # user-interaction flag for signing (touch)
_DO_AID = 0x4F

# UIF (touch) policy values. The ~15 s cache window of UIF_CACHED is fixed
# in the YubiKey firmware and cannot be tuned; the only knobs are these
# modes. The "fixed" variants (0x02/0x04) can never be changed again —
# we never set them.
UIF_OFF = 0x00
UIF_ON = 0x01
UIF_CACHED = 0x03              # one touch authorises signatures for ~15s

UIF_NAMES = {
    0x00: "off",
    0x01: "on",
    0x02: "on (fixed, unchangeable)",
    0x03: "cached",
    0x04: "cached (fixed, unchangeable)",
}

# PW references for VERIFY.
_PW1_SIGN = 0x81               # signing PIN (PSO:CDS)
_PW3_ADMIN = 0x83             # admin PIN (provisioning)


class CardError(RuntimeError):
    """An APDU returned a non-9000 status word, or the reader failed."""

    def __init__(self, message: str, sw: int | None = None):
        self.sw = sw
        super().__init__(message if sw is None else f"{message} (SW={sw:04X})")


def _require_pyscard():
    try:
        from smartcard.System import readers  # noqa: F401
        from smartcard.util import toBytes  # noqa: F401
        import smartcard.Exceptions  # noqa: F401
    except ImportError as exc:  # pragma: no cover - env-dependent
        raise CardError(
            "pyscard is not installed — run ./payouts setup "
            "(uv sync) to use SIGNER=yubikey"
        ) from exc
    from smartcard.System import readers as _readers
    return _readers


def _no_reader_hint() -> str:
    """Say WHY the PC/SC reader list is empty — the difference matters:

    - YubiKey absent from the USB tree → not plugged in / bad port;
    - present in USB but no PC/SC reader → its CCID (smart-card) USB
      interface is disabled, or GnuPG's scdaemon holds it exclusively.
    """
    if sys.platform != "darwin":
        return " — is the YubiKey plugged in?"
    try:
        usb = subprocess.run(
            ["system_profiler", "SPUSBDataType"],
            capture_output=True, text=True, timeout=15,
        ).stdout.lower()
    except Exception:
        return " — is the YubiKey plugged in?"
    if "yubi" in usb:
        return (
            ": the YubiKey is visible on USB but not as a smart card — its "
            "CCID interface is disabled (enable: ykman config usb --enable CCID) "
            "or GnuPG holds the card (free it: gpgconf --kill scdaemon)"
        )
    return ": the YubiKey is not visible even on USB — insert it (check the port/cable)"


# ---------------------------------------------------------------------------
# BER-TLV: only the tiny slice we need (single/two-byte tags, def-length)
# ---------------------------------------------------------------------------

# OpenPGP nesting DOs whose tags don't set the BER "constructed" bit but
# still contain nested TLVs (spec uses its own tag encoding).
_CONSTRUCTED_TAGS = frozenset({0x4D, 0x65, 0x6E, 0x7F48, 0x7F49, 0xA4, 0xB6, 0xB8})


def _tlv_find(data: bytes, tag: int) -> bytes | None:
    """Return the value of the first BER-TLV object with `tag`, searching
    one level and recursing into constructed objects. Tags are 1 or 2 bytes.
    """
    i = 0
    n = len(data)
    while i < n:
        t = data[i]
        i += 1
        # Two-byte tag when the low 5 bits of the first byte are all set.
        if (t & 0x1F) == 0x1F:
            if i >= n:  # truncated: tag claims a 2nd byte that isn't there
                break
            t = (t << 8) | data[i]
            i += 1
        if i >= n:
            break
        length = data[i]
        i += 1
        if length & 0x80:
            num = length & 0x7F
            if num == 0 or i + num > n:  # indefinite/overrun length — malformed
                break
            length = int.from_bytes(data[i:i + num], "big")
            i += num
        if i + length > n:  # value claims more bytes than remain
            break
        value = data[i:i + length]
        i += length
        if t == tag:
            return value
        # Recurse into constructed objects: BER bit 6 of the first tag byte,
        # plus the OpenPGP nesting tags that don't follow that rule.
        first = (t >> 8) if t > 0xFF else t
        if (first & 0x20) or t in _CONSTRUCTED_TAGS:
            found = _tlv_find(value, tag)
            if found is not None:
                return found
    return None


def _tlv(tag: int, value: bytes) -> bytes:
    """Encode one BER-TLV object with a (possibly 2-byte) tag, def length."""
    tag_bytes = tag.to_bytes(2, "big") if tag > 0xFF else bytes([tag])
    n = len(value)
    if n < 0x80:
        length = bytes([n])
    elif n < 0x100:
        length = bytes([0x81, n])
    else:
        length = bytes([0x82]) + n.to_bytes(2, "big")
    return tag_bytes + length + value


# ---------------------------------------------------------------------------
# Card session
# ---------------------------------------------------------------------------

class OpenPGPCard:
    """A connected OpenPGP card session. Use as a context manager."""

    def __init__(self, reader_substr: str = "yubikey"):
        self._reader_substr = reader_substr.lower()
        self._conn = None

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> "OpenPGPCard":
        readers = _require_pyscard()
        candidates = readers()
        if not candidates:
            raise CardError("no PC/SC smart-card readers found" + _no_reader_hint())
        # Prefer a reader whose name mentions the YubiKey; fall back to first.
        chosen = None
        for r in candidates:
            if self._reader_substr in str(r).lower():
                chosen = r
                break
        chosen = chosen or candidates[0]
        try:
            self._conn = chosen.createConnection()
            self._conn.connect()
        except Exception as exc:
            raise CardError(
                f"could not connect to reader {chosen!r}: {exc} — another process "
                "may hold the card (gpg/scdaemon): gpgconf --kill scdaemon"
            ) from exc
        self._select()
        return self

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.disconnect()
            except Exception:
                pass
            self._conn = None

    def __enter__(self) -> "OpenPGPCard":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- raw APDU ------------------------------------------------------------

    # Bound the GET RESPONSE chain: real OpenPGP responses here are a few KB.
    # A wedged reader/card that keeps answering 61xx would otherwise spin the
    # signing thread forever while holding the card lock.
    _MAX_GET_RESPONSE_ROUNDS = 64
    _MAX_RESPONSE_BYTES = 65536

    def _transmit(self, apdu: list[int]) -> bytes:
        """Send one APDU, transparently handling 61xx (GET RESPONSE) chaining
        and 6Cxx (wrong Le) retry. Returns the response data (no SW)."""
        try:
            data, sw1, sw2 = self._conn.transmit(apdu)
            out = bytes(data)
            rounds = 0
            while sw1 == 0x61:  # more data available
                rounds += 1
                if rounds > self._MAX_GET_RESPONSE_ROUNDS or len(out) > self._MAX_RESPONSE_BYTES:
                    raise CardError("GET RESPONSE chain did not terminate (wedged reader/card?)")
                get_resp = [0x00, 0xC0, 0x00, 0x00, sw2]
                data, sw1, sw2 = self._conn.transmit(get_resp)
                out += bytes(data)
            if sw1 == 0x6C:  # wrong Le — resend with the exact length
                apdu = apdu[:-1] + [sw2]
                data, sw1, sw2 = self._conn.transmit(apdu)
                out = bytes(data)
        except CardError:
            raise
        except Exception as exc:
            # Card removed / reader reset / scdaemon grabbed it mid-session.
            # Surface as a clean CardError so callers (and the signer) don't
            # see a raw pyscard exception; the session is dead — restart.
            raise CardError(
                f"card communication failed ({type(exc).__name__}: {exc}) — "
                "card removed or reader reset? restart the service and re-enter the PIN"
            ) from exc
        sw = (sw1 << 8) | sw2
        if sw != 0x9000:
            raise CardError(self._describe_sw(sw), sw)
        return out

    @staticmethod
    def _describe_sw(sw: int) -> str:
        # 63CX = wrong PIN with X tries remaining.
        if (sw & 0xFFF0) == 0x63C0:
            return f"wrong PIN ({sw & 0x0F} tries left)"
        known = {
            # YubiKey returns 6982 both for "no PIN verified yet" and for a
            # wrong PIN on VERIFY — treat it as "PIN rejected".
            0x6982: "PIN rejected / security status not satisfied",
            0x6983: "PIN blocked (too many wrong attempts)",
            0x6A80: "wrong data (algorithm attributes / key material?)",
            0x6A88: "referenced data not found (key not present?)",
            0x6D00: "instruction not supported (wrong applet/firmware?)",
            0x6700: "wrong length",
        }
        return known.get(sw, "APDU failed")

    def _select(self) -> None:
        # SELECT by DF name (the OpenPGP AID).
        apdu = [0x00, 0xA4, 0x04, 0x00, len(_AID)] + list(_AID)
        self._transmit(apdu)

    # -- verify --------------------------------------------------------------

    def verify_sign_pin(self, pin: str) -> None:
        """VERIFY PW1 in mode 81 (authorises PSO:CDS)."""
        self._verify(_PW1_SIGN, pin)

    def verify_admin_pin(self, pin: str) -> None:
        """VERIFY PW3 (authorises PUT DATA / key import)."""
        self._verify(_PW3_ADMIN, pin)

    def _verify(self, ref: int, pin: str) -> None:
        pin_bytes = pin.encode("utf-8")
        # OpenPGP PWs are <= 127 bytes; reject before the length byte would
        # overflow (len 256 -> Lc 0x00 -> a malformed APDU the card might
        # misread). Catches e.g. a whole seed phrase pasted into the PIN.
        if not 1 <= len(pin_bytes) <= 127:
            raise CardError(f"PIN length {len(pin_bytes)} out of range (1..127 bytes)")
        apdu = [0x00, 0x20, 0x00, ref, len(pin_bytes)] + list(pin_bytes)
        self._transmit(apdu)

    # -- signing -------------------------------------------------------------

    def sign_hash(self, digest: bytes) -> bytes:
        """PSO:COMPUTE DIGITAL SIGNATURE over a 32-byte hash.

        Returns raw r||s (64 bytes for secp256k1). Requires a prior
        verify_sign_pin(); with the PW1-status flag set to 0x01 (see
        set_pw1_valid_multiple) one VERIFY covers the whole session.
        """
        if len(digest) != 32:
            raise CardError(f"expected a 32-byte hash, got {len(digest)}")
        # 00 2A 9E 9A Lc <digest> 00  (extended-le short form: trailing 00)
        apdu = [0x00, 0x2A, 0x9E, 0x9A, len(digest)] + list(digest) + [0x00]
        raw = self._transmit(apdu)
        # The OpenPGP spec mandates plain r||s (64 bytes) for ECDSA — any
        # other length means the key slot is mis-provisioned.
        if len(raw) != 64:
            raise CardError(f"unexpected signature length {len(raw)} from card")
        return raw

    # -- public key ----------------------------------------------------------

    def read_signature_pubkey(self) -> bytes:
        """Read the signature key's public point as 04||X||Y (65 bytes)."""
        # GENERATE ASYMMETRIC KEY PAIR, P1=81 = "read existing public key".
        apdu = [0x00, 0x47, 0x81, 0x00, 0x02, 0xB6, 0x00, 0x00]
        resp = self._transmit(apdu)
        point = _tlv_find(resp, 0x86)  # public key point DO inside 7F49
        if not point:
            raise CardError("no public key point (86) in GENERATE response")
        if len(point) == 65 and point[0] == 0x04:
            return point
        if len(point) == 64:  # some cards omit the 04 prefix
            return b"\x04" + point
        raise CardError(f"unexpected public point length {len(point)}")

    def read_application_data(self) -> dict:
        """Read-only: parse Application Related Data (DO 6E).

        Returns applet version, card serial, and the current signature-key
        algorithm attributes. Requires no PIN and changes nothing — safe to
        run against a card that already holds unrelated keys.
        """
        resp = self._transmit([0x00, 0xCA, 0x00, 0x6E, 0x00])
        info: dict = {}
        aid = _tlv_find(resp, _DO_AID)
        if aid and len(aid) >= 14:
            info["aid"] = aid.hex()
            info["applet_version"] = f"{aid[6]}.{aid[7]}"
            info["serial"] = aid[10:14].hex()
        c1 = _tlv_find(resp, _DO_ALGO_ATTR_SIG)
        if c1:
            info["sig_algo_attr"] = c1.hex()
            info["sig_is_secp256k1"] = (
                c1[:1] == bytes([_ALGO_ECDSA]) and SECP256K1_OID in c1
            )
        return info

    def read_touch_policy(self) -> int:
        """Read-only: current UIF (touch) mode for signing — GET DATA D6.

        Returns the raw mode byte; UIF_NAMES maps it to a human label.
        """
        raw = self._transmit([0x00, 0xCA, 0x00, _DO_UIF_SIG, 0x00])
        if not raw:
            raise CardError("empty UIF response")
        return raw[0]

    def read_signature_pubkey_or_none(self) -> bytes | None:
        """Like read_signature_pubkey() but returns None if no key is present
        (blank slot) instead of raising — used to detect an occupied card."""
        try:
            return self.read_signature_pubkey()
        except CardError:
            return None

    def read_tron_address(self) -> str:
        """Read-only: the TRON address of the on-card signature key.

        Derives the base58check address from the public point — no PIN, no
        signing, nothing written. Handy for confirming which wallet a card
        holds before funding it or wiring it into the service.
        """
        from tronpy.keys import PublicKey
        point = self.read_signature_pubkey()  # 04||X||Y
        return PublicKey(point[1:]).to_base58check_address()

    # -- provisioning (admin PIN required) -----------------------------------

    def set_sig_algo_secp256k1(self) -> None:
        """PUT DATA C1: set signature-key algorithm attributes to ECDSA/secp256k1."""
        attrs = bytes([_ALGO_ECDSA]) + SECP256K1_OID
        self._put_data(_DO_ALGO_ATTR_SIG, attrs)

    def set_pw1_valid_multiple(self, multiple: bool = True) -> None:
        """PUT DATA C4 first byte: 01 = PW1 stays valid for several PSO:CDS.

        This is what lets one PIN entry cover an entire settlement batch
        instead of re-prompting per transfer.
        """
        self._put_data(_DO_PW_STATUS, bytes([0x01 if multiple else 0x00]))

    def set_touch_policy(self, mode: int = UIF_CACHED) -> None:
        """PUT DATA D6: user-interaction (touch) flag for signing.

        UIF_CACHED = one touch authorises signatures for ~15s, so a batch
        needs only a few touches. The second byte (0x20) is the general
        feature-management content byte required by the spec.
        """
        self._put_data(_DO_UIF_SIG, bytes([mode, 0x20]))

    def change_sign_pin(self, old: str, new: str) -> None:
        self._change_reference_data(_PW1_SIGN, old, new)

    def change_admin_pin(self, old: str, new: str) -> None:
        self._change_reference_data(_PW3_ADMIN, old, new)

    def read_pin_status(self) -> dict:
        """Read-only: PW status DO (C4) — retry counters, no PIN required.

        Returns pw1_multi flag and remaining tries for PW1 / reset code /
        PW3. Essential before poking PINs: each wrong VERIFY burns a try.
        """
        raw = self._transmit([0x00, 0xCA, 0x00, _DO_PW_STATUS, 0x00])
        if len(raw) < 7:
            raise CardError(f"short PW status response ({len(raw)} bytes)")
        return {
            "pw1_valid_multiple": raw[0] == 0x01,
            "pw1_tries_left": raw[4],
            "reset_code_tries_left": raw[5],
            "pw3_tries_left": raw[6],
        }

    def set_user_pin_via_admin(self, new_user_pin: str) -> None:
        """RESET RETRY COUNTER: set a fresh PW1 using admin rights.

        Requires a prior verify_admin_pin(). Sets PW1 to `new_user_pin`
        AND resets its retry counter — works even when the old PW1 is
        unknown or blocked. This is why provisioning never needs to ask
        for the current user PIN.
        """
        pin = new_user_pin.encode("utf-8")
        if not 1 <= len(pin) <= 127:
            raise CardError(f"User PIN length {len(pin)} out of range (1..127 bytes)")
        apdu = [0x00, 0x2C, 0x02, _PW1_SIGN, len(pin)] + list(pin)
        self._transmit(apdu)

    def import_sig_key(self, priv_scalar: bytes, pub_point: bytes) -> None:
        """Import an external secp256k1 key as the signature key.

        priv_scalar : 32-byte big-endian private key d
        pub_point   : 65-byte 04||X||Y public point (stored so the card can
                      answer read_signature_pubkey without recomputation)

        Builds the Extended Header List (DO 4D) per OpenPGP v3.4 §7.2.11:
            4D { B6 00 , 7F48 {92 <len d>, 99 <len pub>} , 5F48 {d || pub} }
        """
        if len(priv_scalar) != 32:
            raise CardError(f"private scalar must be 32 bytes, got {len(priv_scalar)}")
        if len(pub_point) != 65 or pub_point[0] != 0x04:
            raise CardError("public point must be 65 bytes starting with 0x04")
        crt = _tlv(0xB6, b"")  # control reference template: signature key
        # 7F48: describes the *lengths* of each following key field.
        key_desc = bytes([0x92, len(priv_scalar), 0x99, len(pub_point)])
        template = _tlv(0x7F48, key_desc)
        key_data = _tlv(0x5F48, priv_scalar + pub_point)
        ehl = _tlv(0x4D, crt + template + key_data)
        # PUT DATA (DB) with DO 3FFF-in-body form: 00 DB 3F FF <Lc> <ehl>
        self._put_data_raw(0x3FFF, ehl)

    # -- PUT DATA primitives -------------------------------------------------

    def _put_data(self, tag: int, value: bytes) -> None:
        # 00 DA P1 P2 Lc <value>   (single-byte DO tag -> P1=00 P2=tag)
        if len(value) > 255:
            raise CardError(f"PUT DATA value too long for short Lc: {len(value)} bytes")
        apdu = [0x00, 0xDA, (tag >> 8) & 0xFF, tag & 0xFF, len(value)] + list(value)
        self._transmit(apdu)

    def _put_data_raw(self, p1p2: int, value: bytes) -> None:
        # Extended-length PUT DATA for the (large) key-import body.
        p1 = (p1p2 >> 8) & 0xFF
        p2 = p1p2 & 0xFF
        n = len(value)
        if n < 256:
            apdu = [0x00, 0xDB, p1, p2, n] + list(value)
        else:
            # Extended Lc: 00 <len-hi> <len-lo>
            apdu = [0x00, 0xDB, p1, p2, 0x00, (n >> 8) & 0xFF, n & 0xFF] + list(value)
        self._transmit(apdu)

    def _change_reference_data(self, ref: int, old: str, new: str) -> None:
        body = old.encode("utf-8") + new.encode("utf-8")
        if not 1 <= len(body) <= 255:
            raise CardError(f"CHANGE REFERENCE DATA body length {len(body)} out of range")
        apdu = [0x00, 0x24, 0x00, ref, len(body)] + list(body)
        self._transmit(apdu)
