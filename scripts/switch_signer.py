#!/usr/bin/env python
"""Show / switch the service's signing mode (SIGNER in .env).

    ./payouts signer            # show the current mode and both wallets
    ./payouts signer yubikey    # switch signing to the YubiKey
    ./payouts signer local      # back to the software key (1Password)

Switching changes ONLY .env — no keys are copied anywhere. If the card
and 1Password hold different wallets, switching means changing the
treasury address: the script shows both addresses and demands explicit
confirmation (balances don't move by themselves; your funding flow and
callers must know the new address).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def read_env(name: str, default: str = "") -> str:
    if not ENV_PATH.exists():
        return default
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"^{name}=(.*)$", line.strip())
        if m:
            return m.group(1).split(" #", 1)[0].strip().strip("'\"") or default
    return default


def set_env(name: str, value: str) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    for i, line in enumerate(lines):
        if re.match(rf"^{name}=", line.strip()):
            lines[i] = f"{name}={value}"
            break
    else:
        lines.append(f"{name}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def op_wallet_address() -> str | None:
    """Software wallet address — the OP_ITEM's username field (not a secret)."""
    item = read_env("OP_ITEM")
    vault = read_env("OP_VAULT", "Treasury")
    if not item:
        return None
    try:
        result = subprocess.run(
            ["op", "item", "get", item, "--vault", vault, "--fields", "label=username"],
            capture_output=True, text=True, timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    addr = (result.stdout or "").strip().strip('"')
    return addr if result.returncode == 0 and addr.startswith("T") else None


def card_wallet_address() -> tuple[str | None, str]:
    """(address on the inserted YubiKey | None, why it's None)."""
    try:
        from app.openpgp_card import CardError, OpenPGPCard
    except ImportError:
        return None, "pyscard is not installed (./payouts setup)"
    try:
        with OpenPGPCard() as card:
            if card.read_signature_pubkey_or_none() is None:
                return None, "card inserted but the signature slot is empty (./payouts provision)"
            return card.read_tron_address(), ""
    except CardError as exc:
        return None, str(exc)


def confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False  # nobody to confirm without a terminal — use --yes
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", nargs="?", choices=("local", "yubikey"),
                        help="mode to switch to; without it — just show")
    parser.add_argument("--yes", action="store_true",
                        help="don't ask questions (for scripting)")
    args = parser.parse_args()

    current = (read_env("SIGNER", "local") or "local").lower()
    op_addr = op_wallet_address()
    card_addr, card_note = card_wallet_address()

    def line(mode: str, addr: str | None, note: str) -> str:
        mark = "→" if mode == current else " "
        what = addr or f"address unknown ({note})"
        return f"  {mark} {mode:<8s} {what}"

    print(f"Signing now: SIGNER={current}")
    print(line("local", op_addr, "op not signed in or item not found"))
    print(line("yubikey", card_addr, card_note))

    if not args.target:
        print("\nSwitch with: ./payouts signer local|yubikey")
        return 0

    target = args.target
    if target == current:
        print(f"\nAlready SIGNER={target} — nothing to change.")
        return 0

    # ── Is the target mode ready ─────────────────────────────────────────
    if target == "yubikey" and card_addr is None:
        print(f"\nCANNOT switch: the YubiKey is not ready — {card_note}", file=sys.stderr)
        return 1
    if target == "local" and op_addr is None:
        print("\nWARNING: could not verify the 1Password wallet (no op session? "
              "item missing?). The service may fail to start after switching.")

    # ── Does the treasury address change ─────────────────────────────────
    # Confirmation is ALWAYS required, EXCEPT when both addresses are known
    # and equal: switching modes potentially switches the wallet.
    target_addr = card_addr if target == "yubikey" else op_addr
    source_addr = card_addr if current == "yubikey" else op_addr
    need_confirm = True
    if target_addr and source_addr:
        if target_addr == source_addr:
            print("\nSame address — the switch is transparent to callers and funding.")
            need_confirm = False
        else:
            print("\nWARNING: this is a DIFFERENT wallet — the treasury address changes:")
            print(f"  was     {source_addr}")
            print(f"  becomes {target_addr}")
            print("  Balances don't move by themselves; funding and callers must know the new address.")
    else:
        print("\nCannot compare the two modes' addresses (one is unknown) — verify"
              " yourself that this is the wallet your callers and funding expect.")
    if need_confirm and not args.yes and not confirm("Switch?"):
        print("Cancelled." if sys.stdin.isatty() else "Cancelled (no terminal — use --yes).")
        return 1

    set_env("SIGNER", target)
    print(f"\n✓ .env: SIGNER={target}")
    if target == "yubikey":
        print("  Start: ./payouts run — asks for the card PIN; touch to sign.")
    else:
        print("  Start: ./payouts run — unlocks 1Password (Touch ID).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(130)
