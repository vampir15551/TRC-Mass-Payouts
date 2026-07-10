from __future__ import annotations


class PayoutError(Exception):
    """Base exception for payout service."""

    def __init__(self, message: str, *, code: str = "PAYOUT_ERROR"):
        self.message = message
        self.code = code
        super().__init__(message)


class InsufficientBalance(PayoutError):
    def __init__(self, asset: str, available: str, required: str):
        self.asset = asset
        self.available = available
        self.required = required
        super().__init__(
            f"Insufficient {asset}: have {available}, need {required}",
            code="INSUFFICIENT_BALANCE",
        )


class InvalidAddress(PayoutError):
    """Raised on a malformed TRON address.

    The full address is preserved in `self.address` for log/audit context,
    but the error message exposed to the API client truncates to 8 chars
    so a misclick doesn't echo the whole address back to a potentially
    different recipient.
    """

    def __init__(self, address: str, reason: str = "invalid format"):
        self.address = address
        # Public message: truncated. Logs/audit can read self.address for full.
        super().__init__(
            f"Invalid address {address[:8]}...: {reason}",
            code="INVALID_ADDRESS",
        )


class TransactionFailed(PayoutError):
    def __init__(self, reason: str):
        super().__init__(f"Transaction failed: {reason}", code="TX_FAILED")


class AmbiguousBroadcast(PayoutError):
    """The signed transaction was broadcast but the node's answer was lost
    (timeout / connection reset / 5xx). The tx MAY already be on-chain, so
    the caller must NOT blindly retry — reconcile on tronscan first.

    Carries the known txid (tronpy computes it before broadcast) so the
    operator can look it up directly.
    """

    def __init__(self, reason: str, txid: str = ""):
        self.txid = txid
        super().__init__(
            f"Broadcast outcome unknown (tx may be on-chain): {reason}",
            code="BROADCAST_UNKNOWN",
        )


class SelfSend(PayoutError):
    """The recipient equals the treasury wallet — a no-op that only burns
    energy. Almost always a client misconfiguration (from-address pasted
    into the to-field)."""

    def __init__(self, address: str):
        self.address = address
        super().__init__(
            "Refusing to send to the treasury's own address (self-send "
            "burns fees for a no-op)",
            code="SELF_SEND",
        )


class EnergyTooExpensive(PayoutError):
    """Raised when the on-chain energy estimate would burn more TRX than
    MAX_ENERGY_BURN_TRX allows. The operator should top up cheaper energy
    (stake TRX) or raise the ceiling deliberately."""

    def __init__(self, estimated_energy: int, estimated_burn_trx, max_burn_trx):
        self.estimated_energy = estimated_energy
        self.estimated_burn_trx = str(estimated_burn_trx)
        self.max_burn_trx = str(max_burn_trx)
        super().__init__(
            f"Estimated energy burn ({estimated_burn_trx} TRX) exceeds limit "
            f"({max_burn_trx} TRX) — stake TRX or rent energy",
            code="ENERGY_TOO_EXPENSIVE",
        )
