# Security model

This service moves real money. Read this before running it, and assume
every deployment decision is yours to own.

## Key custody

### `SIGNER=yubikey` (recommended)

- The secp256k1 key lives on the YubiKey's OpenPGP applet and is
  **non-extractable** — the protocol has no command to read it back.
- Signing requires all three: physical possession of the card, the User
  PIN (3 wrong attempts block it; unblock needs the Admin PIN), and —
  by default — a touch on the sensor (`cached` policy: one touch
  authorises ~15 s; the window is fixed in the card firmware). The touch
  policy is configurable (`./payouts card --set-touch off|cached|on`);
  see the trade-off below.
- The host process only ever sees 32-byte transaction hashes and
  signatures. Malware that fully compromises the machine **cannot steal
  the key** — see "What this does not protect against" below.
- The card is host-agnostic by design: any computer with the card, the
  PIN, and PC/SC software can sign. Treat card + PIN like cash.
- During provisioning the key material exists briefly in the RAM of the
  provisioning machine (that is what makes multi-card backups possible).
  Provision on a trusted machine, ideally offline. After import the key
  never leaves the card again.

### `SIGNER=local` (fallback)

- The key is fetched from 1Password at startup and lives in process
  memory for the run. CPython cannot reliably wipe immutable buffers;
  the honest mitigations are a short-lived process (auto-shutdown after
  idle) and `op signout` on exit. A fully compromised host CAN steal a
  software key. Use the YubiKey mode for anything you'd mind losing.

## What this does NOT protect against

- **Blind signing.** The YubiKey has no display; it signs the hash it is
  given. Malware on the host could substitute its own transaction hash
  during the touch window while the card is inserted and the PIN session
  is open. Mitigations: the service is started manually per settlement,
  auto-stops after idle, each touch covers only ~15 s, the audit log +
  startup reconciliation surface anything unexpected, and
  `MAX_ENERGY_BURN_TRX` / `fee_limit` bound the burn. Remove the card
  when not settling. If your amounts justify a signing device with a
  screen (what-you-see-is-what-you-sign), use one.
  **Touch policy trade-off:** with `--set-touch off` the malware window
  widens from the ~15 s touch windows to the whole PIN session — signing
  is gated by possession + PIN only. Reasonable for long unattended
  settlement batches, but then treat "card inserted + service running"
  as an open vault: start the session for the batch, remove the card
  immediately after. `cached` (default) is the better choice whenever
  someone is at the keyboard anyway; `on` is the strictest.
- **A malicious operator.** Anyone with the API token can send funds to
  any address; anyone with the card + PIN can sign anywhere.
- **Compromised dependencies.** Dependencies are pinned via `uv.lock`;
  review updates before syncing.

## Network exposure

- The server binds `127.0.0.1` and is meant to be reached through an
  authenticated tunnel (ngrok / Cloudflare). Everything except
  `health/live` and `version` requires `X-API-Key` (constant-time
  comparison), with per-IP rate limiting; `TRUSTED_PROXIES` controls
  whether `X-Forwarded-For` is believed.
- The API deliberately exposes no OpenAPI/docs endpoints.

## Money-safety mechanics

- **Idempotency**: `/send` requires an idempotency key, persisted in
  SQLite. Replays return the original txid; crashes mid-broadcast leave
  the key in an unresolved state that returns 409 until a human
  reconciles against the chain. The service never retries a broadcast.
- **Audit**: append-only JSON log, fsync per record; on startup today's
  successes are reconciled against on-chain state and anomalies logged.
- **Cost caps**: every transfer is simulated first; estimates above
  `MAX_ENERGY_BURN_TRX` are rejected, and `fee_limit` is bounded.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting ("Report a vulnerability"
on the Security tab) rather than a public issue. Include reproduction
steps; expect an acknowledgement within a few days — this is a hobby
project, but money-handling reports get priority.
