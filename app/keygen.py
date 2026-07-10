"""Key sources for wallet creation/import (used by scripts, not the service).

Three ways to obtain the 32-byte TRON private key:

  - generate()             — fresh random key (coincurve CSPRNG)
  - from_private_hex(s)    — import an existing key given as hex
  - from_mnemonic(m, p)    — import from a BIP39 seed phrase, derived at
                             the standard TRON path m/44'/195'/0'/0/0
                             (TronLink / Ledger / Trust Wallet default)

BIP39/BIP32 are implemented with the stdlib (pbkdf2, hmac) plus coincurve
for the point math — no extra dependencies. Correctness is pinned by
tests/test_keygen.py against reference vectors (cross-checked with
bip-utils). The operational safety net is one level up: every import
flow SHOWS the derived address and requires the operator to confirm it
matches the expected wallet before anything is written.

BIP39 checksum is NOT validated (that would need the embedded wordlist);
a typo in the phrase yields a different address, which the mandatory
address confirmation catches deterministically.
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import struct
import sys
import unicodedata

# secp256k1 group order.
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

# Standard TRON derivation path m/44'/195'/0'/0/0 (195 = TRON coin type).
TRON_PATH_STR = "m/44'/195'/0'/0/0"
_HARDENED = 0x80000000
_TRON_PATH = (44 | _HARDENED, 195 | _HARDENED, 0 | _HARDENED, 0, 0)


def generate() -> bytearray:
    """Fresh random private key from coincurve's CSPRNG."""
    from coincurve import PrivateKey as CCPrivateKey
    return bytearray(CCPrivateKey().secret)


def from_private_hex(raw: str) -> bytearray:
    """Parse a private key given as hex (0x-prefix and whitespace tolerated)."""
    s = "".join(raw.split()).lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) != 64:
        raise ValueError(f"expected 64 hex characters (32 bytes), got {len(s)}")
    try:
        k = int(s, 16)
    except ValueError:
        raise ValueError("not valid hex — check the pasted string") from None
    if not 1 <= k < _N:
        raise ValueError("value out of the secp256k1 range — not a private key")
    return bytearray(k.to_bytes(32, "big"))


def bip39_seed(mnemonic: str, passphrase: str = "") -> bytes:
    """BIP39: mnemonic string -> 64-byte seed (PBKDF2-HMAC-SHA512, 2048 rounds)."""
    words = unicodedata.normalize("NFKD", " ".join(mnemonic.split()))
    salt = unicodedata.normalize("NFKD", "mnemonic" + passphrase)
    return hashlib.pbkdf2_hmac("sha512", words.encode(), salt.encode(), 2048)


def _bip32_master(seed: bytes) -> tuple[int, bytes]:
    digest = hmac.new(b"Bitcoin seed", seed, hashlib.sha512).digest()
    k = int.from_bytes(digest[:32], "big")
    if k == 0 or k >= _N:  # probability ~2^-128; per spec the seed is invalid
        raise ValueError("the seed yields an invalid BIP32 master key — check the phrase")
    return k, digest[32:]


def _bip32_ckd(k: int, chain: bytes, index: int) -> tuple[int, bytes]:
    """One BIP32 child-key derivation step (private parent -> private child)."""
    if index >= _HARDENED:
        data = b"\x00" + k.to_bytes(32, "big") + struct.pack(">L", index)
    else:
        from coincurve import PrivateKey as CCPrivateKey
        pub = CCPrivateKey(k.to_bytes(32, "big")).public_key.format(compressed=True)
        data = pub + struct.pack(">L", index)
    digest = hmac.new(chain, data, hashlib.sha512).digest()
    il = int.from_bytes(digest[:32], "big")
    child = (il + k) % _N
    if il >= _N or child == 0:  # probability ~2^-128
        raise ValueError("invalid BIP32 child key — astronomically rare, please retry")
    return child, digest[32:]


def from_mnemonic(mnemonic: str, passphrase: str = "") -> bytearray:
    """BIP39 phrase -> TRON private key at m/44'/195'/0'/0/0."""
    n_words = len(mnemonic.split())
    if n_words not in (12, 15, 18, 21, 24):
        raise ValueError(f"a seed phrase has 12/15/18/21/24 words, got {n_words}")
    # Wordlists are lowercase; tolerate pasted capitalisation.
    k, chain = _bip32_master(bip39_seed(mnemonic.lower(), passphrase))
    for index in _TRON_PATH:
        k, chain = _bip32_ckd(k, chain, index)
    return bytearray(k.to_bytes(32, "big"))


def address_of(priv: bytes | bytearray) -> str:
    """TRON base58check address of a private key."""
    from tronpy.keys import PrivateKey
    return PrivateKey(bytes(priv)).public_key.to_base58check_address()


# ---------------------------------------------------------------------------
# Interactive source chooser (shared by create_wallet / provision_yubikeys)
# ---------------------------------------------------------------------------

def _confirm(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def interactive_key_source() -> tuple[bytearray, str]:
    """Ask the operator where the key comes from; return (priv, source label).

    Import flows show the derived address and require confirmation — a
    typo in hex/phrase yields a DIFFERENT address, so this check is exact.
    Without a TTY silently falls back to "generate new" (keeps --dry-run
    pipelines working).
    """
    if not sys.stdin.isatty():
        return generate(), "generated"

    try:
        return _interactive_key_source()
    except EOFError:
        # Ctrl-D at a prompt: treat as a clean cancel, not a traceback.
        raise KeyboardInterrupt from None


def _interactive_key_source() -> tuple[bytearray, str]:
    while True:
        print("\nKey source:")
        print("  1) generate a new key (default)")
        print("  2) import: raw private key (hex)")
        print(f"  3) import: BIP39 seed phrase (path {TRON_PATH_STR})")
        choice = input("Choice [1]: ").strip() or "1"

        if choice == "1":
            return generate(), "generated"

        if choice == "2":
            raw = getpass.getpass("Private key (hex, hidden input): ")
            try:
                priv = from_private_hex(raw)
            except ValueError as exc:
                print(f"  ! {exc}")
                continue
            print(f"  This key's address: {address_of(priv)}")
            if _confirm("  Is this the expected wallet?"):
                return priv, "imported (hex)"
            print("  OK, not this one — starting over.")
            continue

        if choice == "3":
            phrase = getpass.getpass("Seed phrase (12/24 words, hidden input): ")
            passphrase = getpass.getpass("Passphrase / 25th word (usually empty, Enter): ")
            try:
                priv = from_mnemonic(phrase, passphrase)
            except ValueError as exc:
                print(f"  ! {exc}")
                continue
            print(f"  Address at {TRON_PATH_STR}: {address_of(priv)}")
            print("  (wrong address = a typo in the phrase, a different passphrase,"
                  " or a different derivation path)")
            if _confirm("  Is this the expected wallet?"):
                return priv, "imported (seed phrase)"
            print("  OK, not this one — starting over.")
            continue

        print(f"  Unrecognised choice: {choice!r}")
