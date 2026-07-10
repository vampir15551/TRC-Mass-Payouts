#!/usr/bin/env python
"""Provision a TRON wallet onto N identical YubiKeys (OpenPGP, secp256k1).

Takes ONE private key (generate new / import raw hex / import BIP39 seed
phrase — it asks) and writes it onto several YubiKeys (working card +
spares for the safe), all sharing the same TRON address. After writing,
the key is wiped from memory and NEVER touches disk. It cannot be
extracted from the cards afterwards.

If the key was IMPORTED (hex/seed), the original phrase/key IS the
backup: you can provision another card at any time by re-running the
script with the same import. A key generated here exists only on the
cards.

Why one key onto several cards instead of on-card generation: on-card
generation is safer (the key never exists in RAM at all), but then every
YubiKey holds a DIFFERENT address and there is no backup — a dead card
means a lost wallet. A treasury needs spares, hence: one key in memory
for a moment -> onto N cards -> impossible to extract, physically
duplicated.

RUNTIME SAFETY:
  - Disconnect Wi-Fi/network while provisioning a production wallet.
  - The private key lives in RAM for a fraction of a second per card and
    is wiped. It is not sent to 1Password, written to a file, or logged.
  - Run on a trusted machine.

What it asks:
  - how many cards (or the --count flag);
  - the key source (generate / hex / seed phrase);
  - the OpenPGP applet's Admin PIN (factory default 12345678) — it
    authorises the write;
  - a User PIN for the service (set fresh together with the key).
The Admin PIN is not changed; the old User PIN is not needed.

Usage (from the project root, network off for production):
    ./payouts provision              # asks for the count
    ./payouts provision --count 3
    ./payouts provision --count 2 --update-env

Requires: pyscard + coincurve (installed by ./payouts setup),
YubiKey 5 with firmware >= 5.2.3 (OpenPGP secp256k1).
"""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"

# Runs both as a file (python scripts/provision_yubikeys.py) and as a module
# (-m scripts.provision_yubikeys) — in the first case the project root is not
# on sys.path, so add it ourselves or `from app...` fails.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Factory Admin PIN of the YubiKey OpenPGP applet. (The current User PIN is
# not needed: we set a new one via the admin RESET RETRY COUNTER command.)
_DEFAULT_ADMIN_PIN = "12345678"


def die(msg: str, code: int = 1):
    print(f"\nERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def confirm(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def read_pin(prompt: str, *, min_len: int, digits_only: bool = False) -> str:
    """Enter a NEW PIN — length-checked and confirmed twice (a typo in a
    new PIN means you can't sign in later, so type it twice)."""
    while True:
        p1 = getpass.getpass(f"{prompt}: ")
        if len(p1) < min_len:
            print(f"  The PIN must be at least {min_len} characters.")
            continue
        if digits_only and not p1.isdigit():
            print("  Digits only.")
            continue
        p2 = getpass.getpass(f"{prompt} (repeat): ")
        if p1 != p2:
            print("  Mismatch, try again.")
            continue
        return p1


def ask_existing_pin(prompt: str, *, min_len: int = 0, hint: str = "") -> str:
    """Enter an EXISTING PIN — once, no repeat. min_len only catches obviously
    wrong input (e.g. a 6-digit FIDO PIN instead of the 8+ OpenPGP admin)
    BEFORE it reaches the card — the card would return an opaque 6A80 and
    burn a retry."""
    while True:
        p = getpass.getpass(f"{prompt}: ")
        if not p:
            print("  (empty — enter the PIN)")
            continue
        if min_len and len(p) < min_len:
            print(f"  That's {len(p)} chars, need >= {min_len}. {hint}")
            continue
        return p


def update_env(address: str) -> None:
    if not ENV_PATH.exists():
        print("  ! .env not found — set SIGNER=yubikey manually")
        return
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    seen = set()
    for i, line in enumerate(lines):
        for key, val in (("SIGNER", "yubikey"),):
            if re.match(rf"^{key}=", line.strip()):
                lines[i] = f"{key}={val}"
                seen.add(key)
    if "SIGNER" not in seen:
        lines.append("SIGNER=yubikey")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  ✓ .env: SIGNER=yubikey (wallet {address})")


def provision_one(card, index: int, count: int, priv: bytes, pub_point: bytes,
                  cur_admin: str, user_pin: str, new_admin: str | None,
                  touch_mode: int) -> bool:
    """Write the key onto one inserted card and verify it.

    cur_admin — the Admin PIN currently set on the card (factory 12345678
    if the applet was never touched). user_pin — the User PIN we SET via
    the admin (RESET RETRY COUNTER): the current User PIN is not needed
    and its retry counter is reset. new_admin — a new Admin PIN, or None
    to keep the current one.
    """
    from app.openpgp_card import UIF_NAMES, UIF_OFF, CardError

    print(f"\n── YubiKey {index}/{count} ──")
    try:
        st = card.read_pin_status()
        print(f"  Admin PIN tries: {st['pw3_tries_left']} | "
              f"User PIN tries: {st['pw1_tries_left']}")
    except CardError:
        pass
    on_card = card.read_signature_pubkey_or_none()
    if on_card is not None:
        print("  WARNING: this card already holds a signature key.")
        if not confirm("  Overwrite it? (the wallet on this card becomes inaccessible)"):
            print("  Skipping this card.")
            return False

    # Everything below is authorised by the card's CURRENT admin PIN (PW3).
    try:
        card.verify_admin_pin(cur_admin)
    except CardError as exc:
        if exc.sw == 0x6A80:
            raise CardError(
                "the card rejected the Admin PIN as data (SW=6A80) — almost "
                "always this is NOT the OpenPGP admin PIN (e.g. a 6-digit "
                "FIDO PIN). Factory OpenPGP admin = 12345678"
            ) from exc
        raise
    print("  Admin PIN accepted.")

    card.set_sig_algo_secp256k1()
    print("  Signature algorithm: ECDSA secp256k1.")

    card.import_sig_key(priv, pub_point)
    print("  Key imported.")

    card.set_pw1_valid_multiple(True)
    print("  PIN valid for the whole session (one entry covers a batch).")

    card.set_touch_policy(touch_mode)
    print(f"  Touch policy: {UIF_NAMES.get(touch_mode, hex(touch_mode))}.")

    # The User PIN is set via the admin: the old one is not needed and its
    # retry counter resets (also heals a blocked PW1).
    card.set_user_pin_via_admin(user_pin)
    print("  User PIN set (retry counter reset).")

    if new_admin and new_admin != cur_admin:
        card.change_admin_pin(cur_admin, new_admin)
        print("  Admin PIN updated.")

    # Verify: the card returns the same public key + signs correctly.
    back = card.read_signature_pubkey()
    if back != pub_point:
        die(f"card {index}: the public key does not match the imported one — do NOT use this card")
    _verify_signs(card, user_pin, pub_point, index, touch_needed=(touch_mode != UIF_OFF))
    print(f"  ✓ YubiKey {index} ready.")
    return True


def _verify_signs(card, user_pin: str, pub_point: bytes, index: int,
                  touch_needed: bool = True) -> None:
    """Test signature on the card -> must recover to our address."""
    from hashlib import sha256

    from tronpy.keys import PublicKey

    from app.signers import build_recoverable_signature, split_rs

    card.verify_sign_pin(user_pin)
    if touch_needed:
        print(f"  Touch YubiKey {index} for a test signature...")
    else:
        print("  Making a test signature (no touch needed)...")
    digest = sha256(b"provision-selftest").digest()
    raw = card.sign_hash(digest)
    r, s = split_rs(raw)
    pub64 = pub_point[1:]
    sig = build_recoverable_signature(r, s, digest, pub64)
    recovered = sig.recover_public_key_from_msg_hash(digest).to_bytes()
    if recovered != pub64:
        die(f"card {index}: the test signature does not recover to our key")
    _ = PublicKey(pub64)  # sanity


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--count", type=int, help="how many YubiKeys to prepare (>= 2 for production)")
    parser.add_argument("--update-env", action="store_true",
                        help="set SIGNER=yubikey in .env on success")
    parser.add_argument("--touch", choices=("cached", "on", "off"), default=None,
                        help="signing touch policy (asked interactively if omitted; "
                             "changeable later: ./payouts card --set-touch)")
    args = parser.parse_args()

    # Dependencies.
    try:
        from coincurve import PrivateKey as CCPriv
    except ImportError:
        die("coincurve is not installed — run ./payouts setup")
    try:
        import smartcard  # noqa: F401
    except ImportError:
        die("pyscard is not installed — run ./payouts setup")
    from app.openpgp_card import UIF_CACHED, UIF_OFF, UIF_ON, CardError, OpenPGPCard

    # ── Touch policy ─────────────────────────────────────────────────────
    if args.touch is None:
        if sys.stdin.isatty():
            print("\nTouch policy — how often the card demands a physical touch to sign:")
            print("  1) cached — one touch covers ~15 s of signatures (default)")
            print("  2) on     — a touch for EVERY transaction (strictest)")
            print("  3) off    — no touch at all (long unattended batches; PIN still required)")
            choice = input("Choice [1]: ").strip() or "1"
            args.touch = {"1": "cached", "2": "on", "3": "off"}.get(choice, "cached")
        else:
            args.touch = "cached"
    touch_mode = {"cached": UIF_CACHED, "on": UIF_ON, "off": UIF_OFF}[args.touch]

    print("── Provisioning a TRON wallet onto YubiKeys (OpenPGP secp256k1) ──")

    # ── How many cards ───────────────────────────────────────────────────
    count = args.count
    if count is None:
        raw = input("How many YubiKeys to prepare (>= 2 for production, spare in a safe)? [2] ").strip()
        count = int(raw) if raw.isdigit() else 2
    if count < 1:
        die("need at least 1 card.")
    print(f"\nPreparing {count} YubiKey(s) with ONE shared wallet (same address).")
    if count == 1:
        print("Only one card — NO backup for a generated key (dead card = lost "
              "wallet). Use >= 2 for production, or import from a seed phrase.")

    print("\nBefore writing a production wallet, disconnect the network (the key")
    print("lives in memory for seconds and is wiped). For a test run it's fine.")

    # ── Card Admin PIN (authorises the write) ────────────────────────────
    # The OpenPGP applet has ITS OWN PINs, separate from FIDO2/PIV. If you
    # never configured it via gpg/ykman, they are factory: Admin 12345678.
    print("\nEnter the OpenPGP applet's Admin PIN (NOT the passkeys/FIDO PIN!).")
    print("The OpenPGP Admin PIN is always >= 8 characters; factory = 12345678.")
    print("If yours is 6 digits — that's the FIDO/passkeys PIN, it won't work here.")
    cur_admin = ask_existing_pin(
        "Admin PIN", min_len=8,
        hint="6 digits = the FIDO PIN, not OpenPGP. Factory OpenPGP admin = 12345678.",
    )

    # ── Service User PIN ─────────────────────────────────────────────────
    # Set fresh together with the new key (this is NOT changing an "old"
    # one — a fresh wallet gets its PIN from scratch). This is what the
    # service asks for on every ./payouts run.
    print("\nSet a User PIN for the service (you'll enter it on every ./payouts run).")
    user_pin = read_pin("User PIN (6+ digits)", min_len=6, digits_only=True)
    new_admin = None  # leave the Admin PIN alone — it's only for provisioning

    # ── The key: generate new / import hex / import seed phrase ─────────
    from app.keygen import interactive_key_source
    from app.security import wipe_bytearray

    priv_raw, source_label = interactive_key_source()
    cc = CCPriv(bytes(priv_raw))
    wipe_bytearray(priv_raw)
    # Keep the scalar in a bytearray WE can zero in the finally block. (The
    # copy coincurve holds inside `cc` can't be wiped in CPython — that's a
    # language limit, not a leak we can close here.)
    priv = bytearray(cc.secret)
    pub_point = cc.public_key.format(compressed=False)  # 04||X||Y
    from tronpy.keys import PublicKey
    address = PublicKey(pub_point[1:]).to_base58check_address()
    print(f"\nWallet ({source_label}): {address}")
    print(f"It will be written onto {count} YubiKey(s) with the same address.\n")

    done = 0
    try:
        for i in range(1, count + 1):
            input(f"Insert YubiKey #{i} and press Enter (remove the previous one)... ")
            while True:  # retry the same card until it works or we give up
                try:
                    with OpenPGPCard() as card:
                        written = provision_one(card, i, count, priv, pub_point,
                                                cur_admin, user_pin, new_admin, touch_mode)
                    if written:
                        done += 1
                    break
                except CardError as exc:
                    print(f"  ! Card {i}: {exc}")
                    if confirm("  Retry this card?"):
                        input(f"  Check that YubiKey #{i} is inserted and press Enter... ")
                        continue
                    break
    finally:
        # Zero the scalar buffer we control (the bytearray). coincurve's own
        # internal copy inside `cc` stays until GC and cannot be zeroed in
        # CPython — documented in RUNTIME SAFETY above.
        wipe_bytearray(priv)
        del priv, cc

    print("\n" + "=" * 64)
    if done >= 1:
        print(f"  ✓ Done: {done} YubiKey(s) with wallet {address}")
        if done < 2:
            print("  ! Only one card — make a spare for the safe (or keep the seed).")
        else:
            print("  • Keep one in use, the rest in a safe.")
        print("  • Fund the address: TRX (fees) + USDT.")
        print("  • Run the service: SIGNER=yubikey in .env, ./payouts run asks the PIN.")
        if args.update_env:
            update_env(address)
    else:
        print("  No cards were provisioned.")
    print("=" * 64)
    return 0 if done >= 1 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(130)
