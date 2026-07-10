# Changelog

## Unreleased — hardening

Money-safety and robustness fixes from a full adversarial code review.

- **Double-send prevention (critical).** An ambiguous broadcast (timeout /
  5xx after the node may have accepted the tx) no longer releases the
  idempotency key — it's marked UNKNOWN so a retry gets 409 and the
  operator reconciles, instead of re-sending. Same for a commit failure
  after a successful broadcast.
- **Fail-closed idempotency.** If `IDEMPOTENCY_DB_PATH` is set but the
  SQLite store can't open, the service now exits instead of silently
  degrading to in-memory (which would forget committed keys and re-send a
  redelivered batch).
- **Idempotency key reuse.** A key reused with a different recipient/amount
  returns 409 `IDEMPOTENCY_KEY_REUSED` instead of echoing the old txid.
- **Reverting transfers blocked pre-broadcast** (blacklist / paused /
  drained balance) instead of burning energy on a guaranteed revert.
- **Self-send rejected** (400 `SELF_SEND`).
- **Rate-limit bypass fixed:** X-Forwarded-For is now parsed right-to-left
  (a spoofed leftmost IP can't forge the limiter identity); rate-limiter
  memory is bounded.
- **Idle auto-shutdown** only counts authenticated, non-probe traffic and
  no longer tears down mid-request (SIGTERM lets uvicorn drain first).
- **Config poisoning caught:** a value parsed as an inline comment
  (`KEY=  # ...`) fails validation at startup with a clear message.
- Clean 401 on a non-ASCII API key; clean JSON on any RPC failure.
- YubiKey: bounded APDU response loop, robust TLV parsing on malformed
  card responses, PIN/data length validation, card-removal-mid-session
  surfaces as a clean error.
- Ops scripts: no secrets in the public export, `run.sh` never kills an
  unrelated `python -m app` / ngrok, the YubiKey PIN no longer leaks into
  ngrok's environment, `./payouts status` balance readout fixed.

## v0.1.0 — 2026-07-10

Initial public release.

- USDT (TRC-20) payout API: `POST /send` with mandatory idempotency keys
  (crash-safe: unresolved states answer 409 instead of retrying money),
  balance / health / version endpoints, auth token + per-IP rate limiting.
- YubiKey hardware signing: non-extractable secp256k1 key on the OpenPGP
  applet, PIN per session, configurable touch policy (cached / on / off).
- Software signing fallback: key from 1Password, a secret file (Docker),
  or an env var (CI only).
- Wallet tooling: generate or import (raw hex / BIP39 seed phrase at
  m/44'/195'/0'/0/0), provisioning onto multiple cards with read-back and
  test-sign verification, one-command signer switching.
- Energy cost preflight: on-node simulation per transfer, burn caps
  (`MAX_ENERGY_BURN_TRX`), estimate-derived `fee_limit`.
- Durable audit log (fsync per record) + on-chain reconciliation of the
  day's payouts at startup; end-of-session balance reconciliation report.
- Single CLI entry point (`./payouts`): setup, run, status, signer, card,
  provision, wallet, report, settle, smoke.
- Deployment: macOS laptop flow (uv-managed env), Docker image for Linux
  servers, systemd unit example.
