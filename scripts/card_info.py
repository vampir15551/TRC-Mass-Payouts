#!/usr/bin/env python
"""Show what's on the inserted YubiKey (OpenPGP applet).

By default read-only (no PIN needed): wallet address, applet version,
PIN retry counters, touch policy, whether the signature slot is occupied.

With --sign-test it additionally asks for the User PIN and makes ONE test
signature on the card, verifying that the address recovered from the
signature matches the key's address — an end-to-end "the card really
signs our wallet" check.

With --set-touch it changes the signing touch policy (asks the Admin
PIN). The ~15 s cache window of "cached" is fixed in the YubiKey
firmware; for settlements that run longer, "off" removes the touch
requirement — signing is then gated by the card PIN and physical
possession only (see SECURITY.md for the trade-off).

    ./payouts card
    ./payouts card --sign-test
    ./payouts card --set-touch off|cached|on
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
                        help="make a test signature (asks for the User PIN, may require a touch)")
    parser.add_argument("--set-touch", choices=("off", "on", "cached"),
                        help="change the signing touch policy (asks the Admin PIN)")
    args = parser.parse_args()

    try:
        import smartcard  # noqa: F401
    except ImportError:
        print("ERROR: pyscard is not installed — run ./payouts setup", file=sys.stderr)
        return 2
    from app.openpgp_card import (
        UIF_CACHED,
        UIF_NAMES,
        UIF_OFF,
        UIF_ON,
        CardError,
        OpenPGPCard,
    )

    try:
        with OpenPGPCard() as card:
            info = card.read_application_data()
            print(f"  OpenPGP applet : {info.get('applet_version')}")
            print(f"  Serial number  : {info.get('serial')}")
            st = card.read_pin_status()
            print(f"  User PIN tries : {st['pw1_tries_left']}   "
                  f"Admin PIN tries : {st['pw3_tries_left']}")
            touch = card.read_touch_policy()
            print(f"  Touch policy   : {UIF_NAMES.get(touch, hex(touch))}")

            # ── Change the touch policy ──────────────────────────────────
            if args.set_touch:
                target = {"off": UIF_OFF, "on": UIF_ON, "cached": UIF_CACHED}[args.set_touch]
                if touch == target:
                    print(f"\n  Touch policy is already '{args.set_touch}' — nothing to change.")
                    return 0
                if touch in (0x02, 0x04):
                    print("\n  ERROR: the current policy is 'fixed' — the card firmware "
                          "forbids changing it.", file=sys.stderr)
                    return 1
                print("\n  The change is authorised by the OpenPGP Admin PIN (>= 8 chars,")
                print("  factory: 12345678). NOT the 6-digit FIDO/passkeys PIN — that")
                print("  belongs to a different applet on the same key.")
                while True:
                    admin = getpass.getpass("  Admin PIN (Enter = cancel): ")
                    if not admin:
                        print("  Cancelled — touch policy not changed.")
                        return 1
                    if len(admin) < 8:
                        print(f"  That's {len(admin)} characters — the OpenPGP Admin PIN is"
                              " always >= 8. Not sent to the card (no retry burned).")
                        continue
                    try:
                        card.verify_admin_pin(admin)
                        break
                    except CardError as exc:
                        if exc.sw == 0x6A80:
                            print("  The card rejected the input as malformed — usually this"
                                  " means a FIDO PIN was entered. No retry was burned.")
                            continue
                        if exc.sw is not None and (exc.sw & 0xFFF0) == 0x63C0:
                            left = exc.sw & 0x0F
                            print(f"  Wrong Admin PIN — {left} tries left before the admin"
                                  " PIN locks.")
                            if left <= 1:
                                print("  STOP: last try. Double-check the PIN before retrying"
                                      " (a locked admin PIN needs a full applet reset).")
                            continue
                        raise
                card.set_touch_policy(target)
                now = card.read_touch_policy()
                print(f"  ✓ Touch policy : {UIF_NAMES.get(now, hex(now))}")
                if target == UIF_OFF:
                    print("    Signing now needs no touch — only the card PIN and physical")
                    print("    possession. Remove the key right after each settlement.")
                return 0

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
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(130)
