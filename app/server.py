from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import RATE_LIMIT_MAX, RATE_LIMIT_WINDOW
from app.audit import AuditWriteError
from app.exceptions import (
    AmbiguousBroadcast,
    EnergyTooExpensive,
    InsufficientBalance,
    InvalidAddress,
    PayoutError,
    SelfSend,
    TransactionFailed,
)
from app.idempotency import (
    IdempotencyConflict,
    IdempotencyKeyReuse,
    UnresolvedIdempotency,
)
from app.net import client_address
from app.routes import router
from app.security import lock_key_store
from app.shutdown import mark_started, reset_timer
from app.tron_client import tron

log = logging.getLogger("payouts")


# ---------------------------------------------------------------------------
# Rate limiter (in-memory, per-IP, thread-safe)
# ---------------------------------------------------------------------------

class _RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str) -> bool:
        now = time.time()
        key = key[:64]  # bound key length (a spoofed XFF can't blow up memory)
        with self._lock:
            window = [t for t in self._hits.get(key, ()) if now - t < RATE_LIMIT_WINDOW]
            if len(window) >= RATE_LIMIT_MAX:
                self._hits[key] = window
                return False
            window.append(now)
            self._hits[key] = window
            # Opportunistic sweep so idle keys don't accumulate forever on a
            # long-running server (entries whose newest hit aged out).
            if len(self._hits) > 4096:
                self._hits = {
                    k: v for k, v in self._hits.items()
                    if v and now - v[-1] < RATE_LIMIT_WINDOW
                }
            return True


_limiter = _RateLimiter()


# ---------------------------------------------------------------------------
# Lifespan (async wrapper required by ASGI, internals are sync)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # All sync calls — no await
    tron.init()
    mark_started()
    reset_timer()
    # Reconcile prior runs' SEND_SUCCESS records with on-chain state and
    # flag same-day duplicate recipients before accepting traffic.
    # Best-effort — never blocks startup. Imported lazily so an import-time
    # error in startup_check can't break service boot.
    try:
        from app.startup_check import run_startup_check
        run_startup_check()
    except Exception as exc:
        log.warning("Startup check failed: %s", exc)
    log.info("Payout service ready")
    yield
    log.info("Payout service stopping")
    tron.destroy()
    # Close the SQLite idempotency store (if that's the backend) so any
    # outstanding WAL is flushed. In-memory store's close() is a no-op.
    from app.idempotency import idempotency as _idem
    _idem.close()
    # Close the durable audit file BEFORE locking 1Password — if the disk
    # write fails, we still want to surface the error in stdout while we
    # have a logger.
    from app.audit import close_audit_file
    close_audit_file()
    lock_key_store()


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app() -> FastAPI:
    app = FastAPI(
        title="TRC-Mass-Payouts",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # ── Middleware (async required by ASGI, body is sync) ─────────────────

    @app.middleware("http")
    async def main_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID", uuid.uuid4().hex[:16])
        request.state.request_id = request_id

        # Probe endpoints are neither rate-limited (run.sh polls
        # /health/live at startup) nor counted as activity.
        path = request.url.path
        is_probe = path in ("/api/v1/health", "/api/v1/health/live", "/api/v1/version")
        if not is_probe:
            client_ip = client_address(request)
            if not _limiter.check(client_ip):
                log.warning("[RATE_LIMIT] ip=%s path=%s", client_ip, path)
                return JSONResponse(
                    status_code=429,
                    content={"error": "Rate limit exceeded", "code": "RATE_LIMIT_EXCEEDED"},
                    headers={"X-Request-ID": request_id},
                )

        response = await call_next(request)

        # Only successful, authenticated, non-probe traffic counts as
        # activity for the idle-shutdown timer. An unauthenticated request
        # (401/403) or a health/version poll must NOT keep the treasury key
        # alive — the timeout bounds how long the key sits unlocked.
        if not is_probe and response.status_code < 400:
            reset_timer()

        response.headers["X-Request-ID"] = request_id
        return response

    # ── Exception handlers ───────────────────────────────────────────────

    @app.exception_handler(InvalidAddress)
    def handle_invalid_address(request: Request, exc: InvalidAddress):
        # Log the full address for forensics; the API response only includes
        # the truncated form via exc.message.
        log.warning("[ERROR] %s | %s | full_address=%s", exc.code, exc.message, exc.address)
        return JSONResponse(status_code=400, content={"error": exc.message, "code": exc.code})

    @app.exception_handler(InsufficientBalance)
    def handle_insufficient_balance(request: Request, exc: InsufficientBalance):
        log.warning("[ERROR] %s | %s", exc.code, exc.message)
        return JSONResponse(status_code=400, content={"error": exc.message, "code": exc.code})

    @app.exception_handler(SelfSend)
    def handle_self_send(request: Request, exc: SelfSend):
        log.warning("[ERROR] %s | %s", exc.code, exc.message)
        return JSONResponse(status_code=400, content={"error": exc.message, "code": exc.code})

    @app.exception_handler(AmbiguousBroadcast)
    def handle_ambiguous_broadcast(request: Request, exc: AmbiguousBroadcast):
        # The tx may be on-chain — do NOT let the client blindly retry.
        log.error("[ERROR] %s | %s | txid=%s", exc.code, exc.message, exc.txid)
        return JSONResponse(
            status_code=409,
            content={"error": exc.message, "code": exc.code, "txid": exc.txid},
        )

    @app.exception_handler(IdempotencyKeyReuse)
    def handle_idempotency_reuse(request: Request, exc: IdempotencyKeyReuse):
        log.warning("[ERROR] IDEMPOTENCY_KEY_REUSED | %s", exc)
        return JSONResponse(
            status_code=409,
            content={"error": str(exc), "code": "IDEMPOTENCY_KEY_REUSED"},
        )

    @app.exception_handler(EnergyTooExpensive)
    def handle_energy_too_expensive(request: Request, exc: EnergyTooExpensive):
        log.warning("[ERROR] %s | %s", exc.code, exc.message)
        return JSONResponse(
            status_code=400,
            content={
                "error": exc.message,
                "code": exc.code,
                "estimated_energy": exc.estimated_energy,
                "estimated_burn_trx": exc.estimated_burn_trx,
                "max_burn_trx": exc.max_burn_trx,
            },
        )

    @app.exception_handler(TransactionFailed)
    def handle_tx_failed(request: Request, exc: TransactionFailed):
        log.error("[ERROR] %s | %s", exc.code, exc.message)
        return JSONResponse(status_code=500, content={"error": "Transaction failed", "code": exc.code})

    @app.exception_handler(IdempotencyConflict)
    def handle_idempotency_conflict(request: Request, exc: IdempotencyConflict):
        log.warning("[ERROR] IDEMPOTENCY_CONFLICT | %s", exc)
        return JSONResponse(
            status_code=409,
            content={"error": str(exc), "code": "IDEMPOTENCY_CONFLICT"},
        )

    @app.exception_handler(UnresolvedIdempotency)
    def handle_idempotency_unresolved(request: Request, exc: UnresolvedIdempotency):
        # This is the dangerous one: a prior process crashed mid-broadcast
        # and we don't know whether the tx made it on-chain. We REFUSE to
        # silently retry. Operator must reconcile before sending again.
        log.error(
            "[ERROR] IDEMPOTENCY_UNRESOLVED | key=%s created_at=%s",
            exc.key, exc.created_at,
        )
        return JSONResponse(
            status_code=409,
            content={
                "error": str(exc),
                "code": "IDEMPOTENCY_UNRESOLVED",
                "idempotency_key": exc.key,
                "created_at": exc.created_at,
            },
        )

    @app.exception_handler(AuditWriteError)
    def handle_audit_write_error(request: Request, exc: AuditWriteError):
        # Durable audit failed mid-request. We don't know whether the
        # broadcast happened (audit could fail before OR after send_usdt),
        # so the response must be 5xx and the operator must investigate
        # tronscan / logs before retrying.
        log.error("[ERROR] AUDIT_WRITE_FAILED | %s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": str(exc), "code": "AUDIT_WRITE_FAILED"},
        )

    @app.exception_handler(PayoutError)
    def handle_payout_error(request: Request, exc: PayoutError):
        log.error("[ERROR] %s | %s", exc.code, exc.message)
        return JSONResponse(status_code=500, content={"error": exc.message, "code": exc.code})

    @app.exception_handler(Exception)
    def handle_unexpected(request: Request, exc: Exception):
        # Last-resort net: the caller gets clean JSON instead of a raw 500
        # body. The traceback still lands in the service log via uvicorn.
        log.error("[ERROR] UNHANDLED %s on %s: %s",
                  type(exc).__name__, request.url.path, exc)
        return JSONResponse(
            status_code=500,
            content={"error": "Internal error — see the service log", "code": "INTERNAL_ERROR"},
        )

    app.include_router(router)
    return app
