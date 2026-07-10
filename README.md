# TRC-Mass-Payouts

[![tests](https://github.com/vampir15551/TRC-Mass-Payouts/actions/workflows/test.yml/badge.svg)](https://github.com/vampir15551/TRC-Mass-Payouts/actions/workflows/test.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.12-blue)](pyproject.toml)

Self-hosted USDT (TRC-20) payout service with **hardware signing on a
YubiKey**: the treasury private key lives on the card's OpenPGP applet,
is physically non-extractable, and every transaction is authorised by a
touch. The host only ever sees transaction hashes and signatures.

Built for a real daily-settlement workflow: an automation tool (n8n,
Zapier, cron — anything that speaks HTTP) calls the local API, the
service checks balances and energy costs, signs on the card, broadcasts,
and writes a durable audit trail. API-first, CLI-first, deliberately
**synchronous** and small enough to audit by reading.

## Why

Software wallets keep the key in process memory; a leaked laptop or a
malicious dependency can exfiltrate it. A YubiKey 5 (firmware ≥ 5.2.3)
can hold a secp256k1 key on its OpenPGP applet and sign on-card. This
project wires that into a payout API:

- **Non-extractable key** — there is no command to read it back; theft
  of the laptop, the repo, or your password manager does not leak it.
- **Possession + PIN + touch** — signing requires the physical card,
  the User PIN (3 attempts, then blocked), and a touch on the sensor.
- **Verified provisioning** — keys are written to N cards (working +
  spares), read back, and test-signed before the wallet is ever funded.
- **Software mode as fallback** — `SIGNER=local` reads the key from
  1Password for setups without a YubiKey; switching modes is one command.

See [SECURITY.md](SECURITY.md) for the full threat model, including what
this does NOT protect against (blind signing while the card is inserted).

## Features

- `POST /send` with **mandatory idempotency keys** — retries can never
  double-spend; unresolved crash states return 409 and refuse to guess.
- **Durable audit log** (fsync per record) + on-chain reconciliation of
  today's payouts at startup.
- **Energy cost preflight** — every transfer is simulated on the node
  first; overpriced transfers are rejected (`MAX_ENERGY_BURN_TRX`), and
  `fee_limit` is derived from the estimate, not a blanket ceiling.
- Auth token, per-IP rate limiting, trusted-proxy support for tunnels.
- Auto-shutdown after idle (default 10 min) — the signing session and
  the unlocked key store do not outlive the settlement.
- Single CLI entry point (`./payouts`) for setup, running, wallets,
  YubiKey provisioning, signer switching, status, and reports.

## Quickstart (macOS)

```bash
git clone https://github.com/vampir15551/TRC-Mass-Payouts && cd TRC-Mass-Payouts
./payouts setup     # installs Homebrew deps, uv, Python env, creates .env
./payouts run       # tunnel + server + optional settlement webhook
```

`setup` is an interactive wizard on the first run: it asks how to sign
(YubiKey / 1Password / key file), which network (mainnet / nile testnet),
how to expose the API (localhost / ngrok tunnel / LAN), the API token,
and an optional post-start webhook — and installs only the tools your
answers need. Later runs verify silently; `--reconfigure` re-opens the
wizard. Python and all dependencies are managed by
[uv](https://github.com/astral-sh/uv) from the committed `uv.lock`.

### Docker (Linux server, `SIGNER=local`)

Hardware signing needs the physical card next to the process, so the
container path is for software keys only:

```bash
mkdir -p secrets && chmod 700 secrets
# put your wallet's private key (hex, one line) into secrets/tron_private_key
# (preview what a seed/hex derives to with: ./payouts wallet --dry-run)
chmod 600 secrets/tron_private_key
export AUTH_TOKEN=$(openssl rand -hex 32)
docker compose up -d
curl -s -H "X-API-Key: $AUTH_TOKEN" http://127.0.0.1:8000/api/v1/balance
```

Prebuilt images ship with releases:
`ghcr.io/vampir15551/trc-mass-payouts` (swap `build: .` for `image:` in
the compose file). For bare Linux with systemd, see
[deploy/trc-mass-payouts.service](deploy/trc-mass-payouts.service).

The image runs with auto-shutdown disabled (`SHUTDOWN_TIMEOUT=0`),
publishes the port to `127.0.0.1` only (add your own TLS / reverse proxy
for external access), keeps `data/` — the idempotency DB and audit log —
on a named volume, and reads the key from a Docker **secret file**
(`KEY_PROVIDER=file`), never from an environment variable.

## Signing modes

| Mode | Key lives in | Unlock at start | Per-signature |
|---|---|---|---|
| `yubikey` | YubiKey 5 OpenPGP applet (non-extractable) | card PIN | touch (configurable) |
| `local` | 1Password (in process memory while running) | Touch ID / `op signin` | — |

```bash
./payouts signer            # show current mode + both wallet addresses
./payouts signer yubikey    # switch to the card
./payouts signer local      # switch to the software key
```

Switching asks for confirmation whenever it would change the treasury
address (i.e. the card and 1Password hold different wallets).

**Touch policy.** The default is `cached`: one touch authorises ~15 s of
signatures. That window is fixed in the YubiKey firmware and cannot be
extended — for settlements that run longer, either touch the key again
when it blinks, or disable the touch requirement (signing is then gated
by the card PIN and physical possession only — trade-off in
[SECURITY.md](SECURITY.md)):

```bash
./payouts card --set-touch off      # asks the Admin PIN
./payouts card --set-touch cached   # back to one-touch-per-15s
./payouts card --set-touch on       # strictest: a touch per signature
```

### Wallets: create or import

Both destinations accept three key sources: generate new, import a raw
private key (hex), or import a BIP39 seed phrase (derived at
`m/44'/195'/0'/0/0`, the TronLink/Ledger default — verified against
reference vectors).

```bash
./payouts wallet --update-env    # software wallet -> 1Password
./payouts provision --count 2    # hardware wallet -> N YubiKeys
```

Import flows display the derived address and require explicit
confirmation before anything is written. A seed-imported wallet is its
own backup: you can provision additional cards (or 1Password) with the
same wallet at any time, and mode switching stays transparent because
the address doesn't change.

## API

All endpoints under `/api/v1`; auth header `X-API-Key: <AUTH_TOKEN>`
(except `health/live` and `version`).

| Method | Path | Purpose |
|---|---|---|
| POST | `/send` | Send USDT: `{to_address, amount, idempotency_key}` |
| GET | `/balance` | TRX/USDT balances + energy/bandwidth |
| GET | `/health` | Full readiness incl. node connectivity |
| GET | `/health/live` | Liveness, no auth |
| GET | `/version` | Git SHA + network, no auth |

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/send \
  -H "X-API-Key: $AUTH_TOKEN" -H 'Content-Type: application/json' \
  -d '{"to_address":"T...", "amount":"125.5", "idempotency_key":"T...-2026-07-10"}'
```

```json
{"txid": "7f3a…", "from_address": "T…", "to_address": "T…",
 "amount": "125.5", "idempotency_key": "T...-2026-07-10", "status": "broadcast"}
```

Errors come back as `{"error": "...", "code": "..."}` with a matching
HTTP status — e.g. `400 INSUFFICIENT_BALANCE`, `400 ENERGY_TOO_EXPENSIVE`,
`400 SELF_SEND`, `409 IDEMPOTENCY_KEY_REUSED`, `429 RATE_LIMIT_EXCEEDED`.

Two 409s deserve care — both mean "do NOT blindly retry, reconcile first":
`IDEMPOTENCY_UNRESOLVED` (a prior process crashed mid-broadcast) and
`BROADCAST_UNKNOWN` (the node's response was lost after a timeout/5xx, so
the tx may already be on-chain). The response includes the `txid` to look
up on tronscan before deciding whether to resend with a fresh key.

Idempotency semantics: a repeated key returns the original `txid` with
`status=duplicate`; if a previous process died mid-broadcast the key
answers **409 IDEMPOTENCY_UNRESOLVED** until an operator reconciles
against the chain — the service refuses to silently retry money.

## CLI

```
./payouts setup       install/verify environment (idempotent)
./payouts run         settlement session: tunnel + server + webhook
./payouts status      what's running, balances, key presence
./payouts signer      show/switch signing mode (local <-> yubikey)
./payouts card        YubiKey status; --sign-test for an end-to-end check
./payouts provision   write a wallet onto YubiKey(s) — new or imported
./payouts wallet      software wallet in 1Password — new or imported
./payouts report      payout report from the audit log
./payouts settle      re-fire the settlement webhook
./payouts smoke       read-only checks against a running instance
```

Commands that need a configured project offer to run `setup` first.

## Configuration

Created interactively by `setup`; see [.env.example](.env.example) for
every knob with comments. The important ones:

| Var | Meaning |
|---|---|
| `AUTH_TOKEN` | API key your automation sends in `X-API-Key` |
| `SIGNER` | `local` or `yubikey` (use `./payouts signer` to switch) |
| `KEY_PROVIDER` | `1password` (laptop), `file` (Docker secrets), `env` (CI only) |
| `TRON_NETWORK` | `mainnet` / `shasta` / `nile` |
| `MAX_ENERGY_BURN_TRX` | reject transfers whose estimated burn exceeds this |
| `TUNNEL` / `NGROK_DOMAIN` | `ngrok` = public URL via tunnel; `off` = localhost/LAN only |
| `SETTLEMENT_WEBHOOK_URL` | optional webhook fired once the service is up |
| `IDEMPOTENCY_DB_PATH` / `AUDIT_LOG_FILE` | durable state (keep defaults) |

## Development

```bash
uv run pytest -q             # no network needed
uv run ruff check app tests
```

Dependencies are pinned in `pyproject.toml` + `uv.lock`; CI runs lint,
tests, and an import smoke on every push. Code rules: synchronous only
(no asyncio), prefer diagnostics over new flows, endpoints wrap on-chain
primitives directly.

## Status

Extracted from a working personal treasury setup (July 2026). The
laptop flow (`./payouts`) assumes macOS + Homebrew; Linux servers are
covered by the Docker image (`SIGNER=local` only). The tunnel/webhook
helpers are ngrok/cloudflared-specific and fully optional.

## License

[MIT](LICENSE)
