#!/usr/bin/env python
"""Show what's on the inserted YubiKey (OpenPGP applet) without changing it.

By default read-only (no PIN needed): wallet address, applet version,
PIN retry counters, whether the signature slot is occupied.

With --sign-test it additionally asks for the User PIN and makes ONE test
signature on the card, verifying that the address recovered from the
signature matches the key's address — an end-to-end "the card really
signs our wallet" check. Nothing is written to the card.

    ./payouts card
    ./payouts card --sign-test
"""
from __future__ import annotations

import argparse
import getpass
import sys
from hashlib import sha256
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sign-test", action="store_true",
                        help="make a test signature (asks for the User PIN, requires a touch)")
    args = parser.parse_args()

    try:
        import smartcard  # noqa: F401
    except ImportError:
        print("ERROR: pyscard is not installed — run ./payouts setup", file=sys.stderr)
        return 2
    from app.openpgp_card import CardError, OpenPGPCard

    try:
        with OpenPGPCard() as card:
            info = card.read_application_data()
            print(f"  OpenPGP applet : {info.get('applet_version')}")
            print(f"  Serial number  : {info.get('serial')}")
            st = card.read_pin_status()
            print(f"  User PIN tries : {st['pw1_tries_left']}   "
                  f"Admin PIN tries : {st['pw3_tries_left']}")

            pub = card.read_signature_pubkey_or_none()
            if pub is None:
                print("  Signature slot : EMPTY (card not provisioned)")
                return 0
            address = card.read_tron_address()
            print(f"  Wallet (TRON)  : {address}")

            if not args.sign_test:
                print("\n  (for an end-to-end signing check: --sign-test)")
                return 0

            # ── Test signature ───────────────────────────────────────────
            pin = getpass.getpass("\n  User PIN for the test signature: ")
            card.verify_sign_pin(pin)
            print("  Touch the YubiKey to sign...")
            digest = sha256(b"card_info-selftest").digest()
            raw = card.sign_hash(digest)

            from app.signers import build_recoverable_signature, split_rs
            r, s = split_rs(raw)
            pub64 = pub[1:]
            sig = build_recoverable_signature(r, s, digest, pub64)
            recovered = sig.recover_public_key_from_msg_hash(digest).to_base58check_address()
            if recovered == address:
                print(f"  ✓ The on-card signature recovers to {address}")
                print("  Hardware signing works end-to-end.")
            else:
                print(f"  ✗ ERROR: signature recovered to {recovered}, not {address}")
                return 1
        return 0
    except CardError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
