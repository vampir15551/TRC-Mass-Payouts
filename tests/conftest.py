from __future__ import annotations

import os
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

# Neutralise dotenv before *any* app import. app.config calls load_dotenv()
# at module top, and several tests (test_audit_durable.py) reload it. If
# .env exists at the project root with prod values, every reload would
# silently re-inject AUDIT_LOG_FILE / IDEMPOTENCY_DB_PATH and the test
# environment would drift back to production paths.
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: True
dotenv.find_dotenv = lambda *args, **kwargs: ""

# Set env BEFORE any app module imports.
os.environ.setdefault("AUTH_TOKEN", "test-secret-token")
os.environ.setdefault("TRON_NETWORK", "nile")
os.environ.setdefault("TRONGRID_API_KEY", "")
os.environ.setdefault("USDT_CONTRACT", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")
os.environ.setdefault("SHUTDOWN_TIMEOUT", "600")
os.environ.setdefault("RATE_LIMIT_MAX", "100")
os.environ.setdefault("RATE_LIMIT_WINDOW", "60")

# Hard override (not setdefault): if the operator has these in .env for prod,
# we MUST NOT inherit them in the test process. Tests would otherwise:
#   - write into the production audit log (corrupting forensics),
#   - share the production SQLite idempotency DB (risk of wipe via
#     _reset_for_tests() autouse fixture below).
# load_dotenv() in app.config defaults to override=False, so a value already
# present in os.environ wins over .env — this fully neutralises that path.
os.environ["AUDIT_LOG_FILE"] = ""
os.environ["IDEMPOTENCY_DB_PATH"] = ""

# Now safe to import app modules
import app.config as cfg  # noqa: E402  imports intentionally after env setup
cfg.AUTH_TOKEN = "test-secret-token"
cfg.TRON_NETWORK = "nile"


# ---------------------------------------------------------------------------
# Mock TronClient so no real network calls happen
# ---------------------------------------------------------------------------

@pytest.fixture()
def mock_tron():
    """Patch the tron singleton with predictable return values."""
    from app.tron_client import tron

    original_init = tron.init
    original_destroy = tron.destroy

    tron.init = MagicMock()
    tron.destroy = MagicMock()
    tron.address = "TTestAddress1234567890123456789012"
    tron.priv_key = MagicMock()
    tron.client = MagicMock()
    tron._usdt_contract = MagicMock()

    tron.get_trx_balance = MagicMock(return_value=Decimal("100"))
    tron.get_usdt_balance = MagicMock(return_value=Decimal("5000"))
    tron.send_usdt = MagicMock(return_value="abc123txid")
    tron.check_connection = MagicMock(return_value=True)

    # New cost-optimization helpers — default to "estimate unavailable" which
    # exercises the same code path the production fallback takes when the
    # node refuses estimation.
    tron.estimate_transfer_energy = MagicMock(return_value=None)
    tron.energy_price_sun = MagicMock(return_value=420)
    tron.compute_fee_limit_sun = MagicMock(return_value=30_000_000)
    tron.get_resource_summary = MagicMock(return_value={
        "energy_available": 0,
        "energy_limit": 0,
        "bandwidth_free_available": 600,
        "bandwidth_paid_available": 0,
        "tron_power": 0,
    })

    yield tron

    tron.init = original_init
    tron.destroy = original_destroy


@pytest.fixture()
def client(mock_tron):
    """FastAPI TestClient with mocked tron."""
    from app.server import create_app
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def test_lifespan(_app):
        yield

    app = create_app()
    app.router.lifespan_context = test_lifespan

    # Reset rate limiter between tests
    from app.server import _limiter
    _limiter._hits.clear()

    return TestClient(app)


@pytest.fixture()
def auth_headers():
    return {"X-API-Key": "test-secret-token"}


@pytest.fixture(autouse=True)
def _clear_idempotency():
    """Reset idempotency store between tests.

    Uses the polymorphic _reset_for_tests() on whichever implementation is
    currently wired (in-memory or SQLite).
    """
    from app.idempotency import idempotency
    idempotency._reset_for_tests()
