from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field, field_validator


class SendRequest(BaseModel):
    to_address: str = Field(
        ...,
        description="TRON address (T...)",
        min_length=34,
        max_length=34,
    )
    amount: Decimal = Field(..., gt=0, description="Amount in USDT (e.g. 245.0572)")
    idempotency_key: str = Field(
        ...,
        description="Unique key: wallet + date (e.g. TAJ9cefSdh4jZs83hQyNi9mtVuDnGEDKJ62026-04-03)",
        min_length=1,
        max_length=128,
    )

    @field_validator("amount")
    @classmethod
    def amount_max_decimals(cls, v: Decimal) -> Decimal:
        if v.as_tuple().exponent < -6:
            raise ValueError("USDT supports max 6 decimal places")
        return v


class SendResponse(BaseModel):
    txid: str
    from_address: str
    to_address: str
    amount: str
    idempotency_key: str
    status: str = "broadcast"


class BalanceResponse(BaseModel):
    address: str
    trx: str
    usdt: str
    # Resource visibility — operator can see at a glance whether they need
    # to top up TRX, stake more for energy, or rent energy externally.
    energy_available: int = 0
    bandwidth_free_available: int = 0
    bandwidth_paid_available: int = 0
    tron_power_staked: int = 0


class HealthLiveResponse(BaseModel):
    """Lightweight liveness probe — no external calls, no auth required.

    Used for k8s/load-balancer liveness checks. Suitable to be polled
    aggressively without burning RPC calls or auth-key audit noise.
    """
    status: str = "ok"
    uptime_seconds: int


class HealthResponse(BaseModel):
    """Full readiness probe — requires auth, hits TronGrid."""
    status: str = "ok"
    address: str
    network: str
    uptime_seconds: int
    shutdown_in_seconds: int
    node_connected: bool
    # Same resource snapshot as /balance, so liveness dashboards don't need
    # two calls.
    energy_available: int = 0
    bandwidth_free_available: int = 0
    bandwidth_paid_available: int = 0
    tron_power_staked: int = 0


class VersionResponse(BaseModel):
    """Build/version info — useful for "what's deployed?" dashboards.

    `git_sha` is captured at boot from `git rev-parse HEAD` (best effort —
    "unknown" if the working tree isn't a git checkout, e.g. inside a
    Docker image built from a tarball). `started_at` is the unix
    timestamp of process start.
    """
    git_sha: str
    started_at: float
    network: str
