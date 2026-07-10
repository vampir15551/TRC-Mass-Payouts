from __future__ import annotations

import logging
import os
import signal
import threading
import time

from app.config import SHUTDOWN_TIMEOUT

log = logging.getLogger("payouts")

_lock = threading.Lock()
_timer: threading.Timer | None = None
_last_activity: float = 0.0
_start_time: float = 0.0


def _on_timeout() -> None:
    idle_since = time.strftime("%H:%M:%S", time.localtime(_last_activity))
    log.warning(
        "Inactivity timeout — no API requests since %s (%ds) — shutting down",
        idle_since, SHUTDOWN_TIMEOUT,
    )
    # Only SIGNAL here. Do NOT tear down the tron client / idempotency store /
    # signer from this Timer thread: a request may still be in flight (the
    # timer measures idle time since the last request STARTED). SIGTERM lets
    # uvicorn drain in-flight requests first, then run the lifespan shutdown
    # hook, which does the teardown once, in order. Tearing down here would
    # both race the in-flight request and double-close everything.
    os.kill(os.getpid(), signal.SIGTERM)


def mark_started() -> None:
    global _last_activity, _start_time
    now = time.time()
    _last_activity = now
    _start_time = now


def reset_timer() -> None:
    global _timer, _last_activity
    with _lock:
        _last_activity = time.time()
        if _timer is not None:
            _timer.cancel()
            _timer = None
        if SHUTDOWN_TIMEOUT == 0:  # 0 = auto-shutdown disabled (server mode)
            return
        _timer = threading.Timer(SHUTDOWN_TIMEOUT, _on_timeout)
        _timer.daemon = True
        _timer.start()


def uptime() -> int:
    return int(time.time() - _start_time)


def seconds_remaining() -> int:
    if SHUTDOWN_TIMEOUT == 0:
        return -1  # auto-shutdown disabled
    return max(0, int(SHUTDOWN_TIMEOUT - (time.time() - _last_activity)))
