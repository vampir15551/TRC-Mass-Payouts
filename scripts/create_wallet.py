#!/usr/bin/env python
"""Software wallet in 1Password: create a new one or import an existing one.

The key source is asked interactively: generate new, enter a raw private
key (hex), or a BIP39 seed phrase (path m/44'/195'/0'/0/0 — same as
TronLink/Ledger). Import flows display the derived address and require
confirmation — a typo yields a different address and is caught on the
spot.

The key is stored as a 1Password item:

    title:    TRON-Treasury-<first 8 chars of the address>
    username: <wallet address (T...)>
    password: <private key, hex — this is what the service reads (OP_FIELD=password)>

The private key is NEVER printed or written to disk: it goes to
1Password via stdin (not via arguments — those are visible in ps). After
writing, the script reads the key back and compares it with the
original to rule out corruption — only then is the address safe to fund.

Usage (from the project root):

    ./payouts wallet                # create or import
    ./payouts wallet --update-env   # + write OP_ITEM into .env
    ./payouts wallet --dry-run      # only show the address, no 1Password
                                    # (handy to check what a seed derives to)

Requires: the op CLI + an active session (eval $(op signin)).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def read_env_var(name: str) -> str:
    """Read VAR from .env (quotes/comments stripped)."""
    if not ENV_PATH.exists():
        return ""
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"^{name}=(.*)$", line.strip())
        if m:
            val = m.group(1).split(" #", 1)[0].strip().strip("'\"")
            return val
    return ""


def op(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["op", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
    )


def check_op_ready() -> None:
    try:
        result = op("whoami")
    except FileNotFoundError:
        die("1Password CLI (op) not found — run ./payouts setup")
    except subprocess.TimeoutExpired:
        die("op is not responding — check the 1Password app and retry")
    if result.returncode != 0:
        die("no active 1Password session. Run: eval $(op signin)")


def item_exists(title: str, vault: str) -> bool:
    result = op("item", "get", title, "--vault", vault, "--format", "json")
    return result.returncode == 0


def create_item(title: str, vault: str, address: str, key_hex: str, key_source: str) -> None:
    """op item create with a JSON template via stdin (the key never hits argv)."""
    template = {
        "title": title,
        "category": "LOGIN",
        "tags": ["tron", "payouts"],
        "fields": [
            {
                "id": "username",
                "type": "STRING",
                "purpose": "USERNAME",
                "label": "username",
                "value": address,
            },
            {
                "id": "password",
                "type": "CONCEALED",
                "purpose": "PASSWORD",
                "label": "password",
                "value": key_hex,
            },
            {
                "id": "notesPlain",
                "type": "STRING",
                "purpose": "NOTES",
                "label": "notesPlain",
                "value": (
                    f"TRON treasury wallet for TRC-Mass-Payouts.\n"
                    f"Written by scripts/create_wallet.py {date.today().isoformat()}, "
                    f"key {key_source}.\n"
                    f"Address: {address}\n"
                    f"password = the private key (hex) the service reads."
                ),
            },
        ],
    }
    payload = json.dumps(template)
    # op 2.x reads the JSON template from stdin when the last argument is "-";
    # older builds accept piped stdin without it — try both.
    result = op("item", "create", "--vault", vault, "-", stdin=payload)
    if result.returncode != 0 and "unknown" in (result.stderr or "").lower():
        result = op("item", "create", "--vault", vault, stdin=payload)
    if result.returncode != 0:
        die(f"op item create failed: {(result.stderr or '').strip()}")


def read_back_key(title: str, vault: str) -> str:
    result = op("item", "get", title, "--vault", vault,
                "--fields", "label=password", "--reveal")
    if result.returncode != 0:
        die(f"could not read the key back from 1Password: {(result.stderr or '').strip()}")
    return (result.stdout or "").strip().strip('"')


def update_env(title: str, vault: str) -> None:
    if not ENV_PATH.exists():
        print(f"  ! .env not found ({ENV_PATH}) — set OP_ITEM={title} manually")
        return
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    replaced = {"OP_ITEM": False, "OP_VAULT": False}
    for i, line in enumerate(lines):
        if re.match(r"^OP_ITEM=", line.strip()):
            lines[i] = f"OP_ITEM={title}"
            replaced["OP_ITEM"] = True
        elif re.match(r"^OP_VAULT=", line.strip()):
            lines[i] = f"OP_VAULT={vault}"
            replaced["OP_VAULT"] = True
    for name, done in replaced.items():
        if not done:
            lines.append(f"{name}={title if name == 'OP_ITEM' else vault}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  ✓ .env updated: OP_VAULT={vault}, OP_ITEM={title}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--vault", default=None,
                        help="1Password vault (default: OP_VAULT from .env, or Treasury)")
    parser.add_argument("--title", default=None,
                        help="item title (default: TRON-Treasury-<addr8>)")
    parser.add_argument("--update-env", action="store_true",
                        help="write OP_ITEM/OP_VAULT into .env after creation")
    parser.add_argument("--dry-run", action="store_true",
                        help="only derive and show the address — do NOT write to 1Password "
                             "(a generated key is discarded; useful to preview an import)")
    args = parser.parse_args()

    try:
        from tronpy.keys import PrivateKey
    except ImportError:
        die("tronpy is not installed — run ./payouts setup")

    vault = args.vault or read_env_var("OP_VAULT") or "Treasury"

    # ── Key source: new / raw hex / seed phrase ──────────────────────────
    from app.keygen import interactive_key_source
    from app.security import wipe_bytearray

    priv_raw, source_label = interactive_key_source()
    priv = PrivateKey(bytes(priv_raw))
    wipe_bytearray(priv_raw)
    address = priv.public_key.to_base58check_address()
    key_hex = priv.hex()
    title = args.title or f"TRON-Treasury-{address[:8]}"

    print()
    print(f"  Wallet ({source_label}): {address}")
    print(f"  1Password item: \"{title}\" (vault \"{vault}\")")
    print()

    if args.dry_run:
        print("  --dry-run: nothing was written to 1Password.")
        return 0

    # ── Write to 1Password ───────────────────────────────────────────────
    check_op_ready()

    if item_exists(title, vault):
        die(
            f"item \"{title}\" already exists in vault \"{vault}\" — refusing to overwrite.\n"
            f"If you need another wallet, pass a different name: --title ..."
        )

    create_item(title, vault, address, key_hex, source_label)
    print("  ✓ Written to 1Password")

    # ── Read-back check: the key in 1Password == the one we hold ────────
    stored = read_back_key(title, vault)
    if stored != key_hex:
        die(
            f"THE KEY IN 1PASSWORD DOES NOT MATCH!\n"
            f"Do NOT fund address {address}. Delete item \"{title}\" and re-run the script."
        )
    print("  ✓ Key verified by reading it back from 1Password")

    if args.update_env:
        update_env(title, vault)

    print()
    print("  Next:")
    if not args.update_env:
        print(f"    1. Set in .env:  OP_VAULT={vault}  and  OP_ITEM={title}")
        print("    2. Fund the address: TRX (fees) and USDT")
        print("    3. Check: ./payouts run -> GET /api/v1/balance")
    else:
        print("    1. Fund the address: TRX (fees) and USDT")
        print("    2. Check: ./payouts run -> GET /api/v1/balance")
    print()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(130)
