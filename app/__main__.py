"""
Entry point: python -m app [--lan]
"""
from __future__ import annotations

import argparse
import logging

import uvicorn

from app.config import SERVER_HOST, SERVER_PORT, SHUTDOWN_TIMEOUT, validate_config
from app.logging_config import setup_logging

setup_logging()
log = logging.getLogger("payouts")


def main() -> None:
    parser = argparse.ArgumentParser(description="USDT TRC-20 Payout Service")
    parser.add_argument("--host", default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")
    args = parser.parse_args()

    validate_config()

    host = args.host or SERVER_HOST
    port = args.port or SERVER_PORT

    shutdown_desc = f"{SHUTDOWN_TIMEOUT}s" if SHUTDOWN_TIMEOUT else "disabled"
    log.info("Starting on %s:%d  (auto-shutdown: %s)", host, port, shutdown_desc)

    uvicorn.run(
        "app.server:create_app",
        factory=True,
        host=host,
        port=port,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
