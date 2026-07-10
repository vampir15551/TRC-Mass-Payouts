# Changelog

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
