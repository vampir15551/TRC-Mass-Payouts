#!/usr/bin/env python3
"""Payout summary from the data/audit.log journal.

Usage:
    ./payouts report                        # since local midnight today
    ./payouts report --since <ISO time>     # since a given moment (UTC)

run.sh calls this automatically when the service stops — it prints the
session summary: how many transfers went through and for how much, which
failed and why, per wallet.

Standard library only — works with the system python3 too.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_TRONGRID_HOSTS = {
    "mainnet": "https://api.trongrid.io",
    "shasta": "https://api.shasta.trongrid.io",
    "nile": "https://nile.trongrid.io",
}
_DEFAULT_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


def read_env_var(name: str) -> str:
    env = ROOT / ".env"
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"^{name}=(.*)$", line.strip())
        if m:
            return m.group(1).split(" #", 1)[0].strip().strip("'\"")
    return ""


def parse_since(value: str | None) -> datetime:
    if value:
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            print(f"ERROR: cannot parse --since {value!r} (ISO format expected)", file=sys.stderr)
            sys.exit(2)
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    # Default — since local midnight today.
    now_local = datetime.now().astimezone()
    return now_local.replace(hour=0, minute=0, second=0, microsecond=0)


def load_entries(path: Path, since: datetime) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fp:
            for raw in fp:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not str(entry.get("event", "")).startswith("SEND_"):
                    continue
                try:
                    ts = datetime.fromisoformat(entry.get("timestamp", ""))
                    if ts.tzinfo is None:  # a naive line would break the compare
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts >= since:
                        out.append(entry)
                except (ValueError, TypeError):
                    continue  # skip one bad line, don't crash the whole report
    except OSError as exc:
        print(f"Could not read the journal {path}: {exc}", file=sys.stderr)
        sys.exit(1)
    return out


def to_decimal(s: str) -> Decimal:
    try:
        return Decimal(s)
    except (InvalidOperation, TypeError):
        return Decimal(0)


def fmt_row(addr: str, amount: str, tail: str) -> str:
    return f"    {addr:<36} {amount:>12} USDT  {tail}"


def fetch_current_balances(address: str) -> tuple[Decimal, Decimal] | None:
    """Current (TRX, USDT) of the wallet straight from TronGrid (v1 accounts).

    Needed for the end-of-session reconciliation: the service is already
    stopped at that point, so /balance can't be asked. Read-only request.
    """
    host = _TRONGRID_HOSTS.get(read_env_var("TRON_NETWORK") or "mainnet",
                               _TRONGRID_HOSTS["mainnet"])
    usdt_contract = read_env_var("USDT_CONTRACT") or _DEFAULT_USDT
    headers = {}
    api_key = read_env_var("TRONGRID_API_KEY")
    if api_key:
        headers["TRON-PRO-API-KEY"] = api_key
    try:
        req = urllib.request.Request(f"{host}/v1/accounts/{address}", headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.load(resp)
    except Exception:
        return None
    data = (payload.get("data") or [{}])[0]
    trx = Decimal(data.get("balance", 0) or 0) / Decimal(1_000_000)
    usdt = Decimal(0)
    for token in data.get("trc20", []):
        if usdt_contract in token:
            usdt = Decimal(token[usdt_contract]) / Decimal(1_000_000)
    return trx, usdt


def print_reconciliation(start_file: str, sent_total: Decimal, sent_count: int) -> None:
    """Consistency line: balances before -> after vs the journal total."""
    try:
        start = json.loads(Path(start_file).read_text(encoding="utf-8"))
        address = start["address"]
        trx0, usdt0 = Decimal(start["trx"]), Decimal(start["usdt"])
    except Exception:
        return  # no valid starting snapshot — nothing to reconcile against

    current = fetch_current_balances(address)
    if current is None:
        print("Balance check: could not fetch the current balance from TronGrid — "
              "verify manually: GET /api/v1/balance on the next run.")
        return
    trx1, usdt1 = current

    usdt_delta = usdt0 - usdt1           # what actually left the wallet
    usdt_diff = usdt_delta - sent_total  # discrepancy vs the journal
    line = f"USDT balance: {usdt0} -> {usdt1} | journal total sent {sent_total}"
    if abs(usdt_diff) <= Decimal("0.000001"):
        print(f"{line} — consistent ✓")
    else:
        sign = "+" if usdt_diff > 0 else ""
        print(f"{line} — DISCREPANCY {sign}{usdt_diff}")
        print("    (deposits or withdrawals may have bypassed the service — "
              "compare data/audit.log with tronscan.org)")

    trx_burn = trx0 - trx1
    if trx_burn >= 0:
        per_tx = f", ~{(trx_burn / sent_count).quantize(Decimal('0.01'))} TRX/transfer" if sent_count else ""
        print(f"TRX balance:  {trx0} -> {trx1} | burned {trx_burn}{per_tx}")
    else:
        print(f"TRX balance:  {trx0} -> {trx1} | topped up +{-trx_burn}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Payout summary from audit.log")
    parser.add_argument("--since", help="period start, ISO time (default: local midnight today)")
    parser.add_argument("--audit", help="path to audit.log (default: from .env / data/audit.log)")
    parser.add_argument("--balance-start",
                        help="JSON file with the /balance response at session start — "
                             "enables balance reconciliation (used by run.sh)")
    args = parser.parse_args()

    since = parse_since(args.since)
    audit_path = Path(args.audit or read_env_var("AUDIT_LOG_FILE") or "data/audit.log")
    if not audit_path.is_absolute():
        audit_path = ROOT / audit_path

    header_since = since.astimezone().strftime("%Y-%m-%d %H:%M %Z")
    print()
    print(f"═══ Payout summary (since {header_since}) ═══")

    entries = []
    if audit_path.exists():
        entries = load_entries(audit_path, since)
    else:
        print(f"Journal {audit_path} not found — no payouts yet, or AUDIT_LOG_FILE is not set.")

    successes = [e for e in entries if e.get("event") == "SEND_SUCCESS"]
    failures = [e for e in entries if e.get("event") in ("SEND_FAILED", "SEND_REJECTED")]
    duplicates = [e for e in entries if e.get("event") == "SEND_DUPLICATE"]
    total = sum((to_decimal(e.get("amount", "0")) for e in successes), Decimal(0))

    if not successes and not failures and not duplicates:
        print("No transfers.")
    if successes:
        print(f"Succeeded: {len(successes)} transfers, {total} USDT")
        for e in successes:
            txid = (e.get("txid") or "")[:16]
            print(fmt_row(e.get("to_address", "?"), e.get("amount", "?"), f"txid={txid}…"))

    if failures:
        print(f"Failed: {len(failures)}")
        for e in failures:
            reason = e.get("result", "?")
            details = (e.get("details") or "").strip()
            tail = reason if not details else f"{reason}: {details[:60]}"
            print(fmt_row(e.get("to_address", "?"), e.get("amount", "?"), tail))
        print("  See data/audit.log and the service log for details.")

    if duplicates:
        print(f"Duplicate requests (no new broadcast): {len(duplicates)}")

    if args.balance_start:
        print_reconciliation(args.balance_start, total, len(successes))

    return 0


if __name__ == "__main__":
    sys.exit(main())
