# Contributing

This is a hobby project that moves real money — small, reviewable
changes are valued over features.

## Dev setup

```bash
./payouts setup      # or just: uv sync
uv run pytest -q
uv run ruff check app tests
```

CI runs the same plus an import smoke and a Docker build.

## Ground rules

- **Synchronous only** — no asyncio in the service code. The ASGI edge
  (FastAPI handlers) stays sync; simplicity beats throughput here.
- **Diagnostics over new flows** — when something misbehaves, prefer
  better logging/error messages to adding retry machinery or new states.
- **Endpoints wrap on-chain primitives directly** — no batch/registration
  state machines.
- Anything touching signing, idempotency, or broadcasting needs tests.
- Security issues: use GitHub's private vulnerability reporting, not a
  public issue (see [SECURITY.md](SECURITY.md)).
