from __future__ import annotations

import logging
import sys
import threading
import time
from decimal import Decimal

from tronpy import Tron
from tronpy.abi import trx_abi
from tronpy.exceptions import AddressNotFound
from tronpy.providers import HTTPProvider

from app.config import (
    FEE_LIMIT_SAFETY_MULT,
    TRON_ENERGY_PRICE_SUN_FALLBACK,
    TRON_HTTP_TIMEOUT,
    TRON_NETWORK,
    TRONGRID_API_KEY,
    USDT_CONTRACT,
    USDT_DECIMALS,
    USDT_FEE_LIMIT_SUN,
)
from app.exceptions import AmbiguousBroadcast, PayoutError, TransactionFailed
from app.signers import signer

# Min fee_limit floor (in SUN). Even if the estimate says ~6 TRX, we never go
# below this — node sometimes spikes energy on contract state changes.
_MIN_FEE_LIMIT_SUN: int = 5_000_000  # 5 TRX

# How long to trust a cached chain energy price before re-fetching.
# EnergyFee changes only via on-chain proposal (months apart historically),
# so even a generous TTL is fine. One hour bounds staleness without
# spamming the node.
_ENERGY_PRICE_TTL_SEC: float = 3600.0

# USDT transfer() base execution energy BEFORE the dynamic-energy penalty.
# Verified against wallet/triggerconstantcontract on 2026-07-06 mainnet:
#   warm recipient (existing USDT storage slot): 14,650
#   cold recipient (fresh storage slot):         29,650
# Rounded up for cushion. Used only when the node simulation is
# unavailable — the simulation itself returns exact per-call numbers.
_BASE_ENERGY_WARM: int = 15_000
_BASE_ENERGY_COLD: int = 30_000

# Dynamic-energy penalty factor for the USDT contract, scaled by 10_000
# (34_000 → ×3.4 penalty on top of base → ×4.4 total). Read live from
# wallet/getcontractinfo (contract_state.energy_factor) and cached; this
# constant is the fallback (2026-07-06 mainnet reading). The factor is
# retuned by the chain every maintenance cycle, hence the short TTL.
_FALLBACK_ENERGY_FACTOR: int = 34_000
_ENERGY_FACTOR_SCALE: int = 10_000
_ENERGY_FACTOR_TTL_SEC: float = 600.0

log = logging.getLogger("payouts")

_ENDPOINTS = {
    "mainnet": "https://api.trongrid.io",
    "shasta": "https://api.shasta.trongrid.io",
    "nile": "https://nile.trongrid.io",
}

MAX_RETRIES = 3
RETRY_DELAY = 2  # seconds


def _is_transient_error(exc: BaseException) -> bool:
    """Detect transient HTTP / network errors that warrant a retry.

    Only used for READ-ONLY / pre-broadcast calls via _with_retry — never
    on the broadcast itself (retrying a broadcast can double-spend).
    Matching is deliberately by exception TYPE (timeout/connection) and by
    HTTP status tokens that only appear in tronpy/requests error strings,
    not by scanning arbitrary content (an address or amount containing
    "500" must not trigger a retry).
    """
    name = type(exc).__name__.lower()
    if "timeout" in name or "connection" in name:
        return True
    msg = str(exc)
    if "timed out" in msg.lower() or "Too Many Requests" in msg:
        return True
    # HTTP status tokens as they appear in requests' HTTPError message:
    # "429 Client Error", "503 Server Error", etc.
    for code in ("429", "500", "502", "503", "504"):
        if f"{code} Client Error" in msg or f"{code} Server Error" in msg:
            return True
    return False


def _is_ambiguous_broadcast_error(exc: BaseException) -> bool:
    """True if a broadcast failure leaves the tx outcome UNKNOWN.

    Timeouts, connection resets, and 5xx gateway errors can all happen
    AFTER the node accepted the signed tx — the tx may be on-chain. A 4xx
    or 429 means the gateway rejected it before the node saw it (no tx), so
    that is NOT ambiguous and the caller may safely release/retry.
    """
    name = type(exc).__name__.lower()
    if "timeout" in name or "connection" in name:
        return True
    msg = str(exc)
    if "timed out" in msg.lower():
        return True
    for code in ("500", "502", "503", "504"):
        if f"{code} Server Error" in msg:
            return True
    return False


def _with_retry(fn, description: str):
    """Retry a callable up to MAX_RETRIES times on transient HTTP errors."""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return fn()
        except Exception as exc:
            if _is_transient_error(exc) and attempt < MAX_RETRIES:
                wait = RETRY_DELAY * attempt
                log.warning("%s failed (attempt %d/%d): %s — retrying in %ds",
                            description, attempt, MAX_RETRIES, type(exc).__name__, wait)
                time.sleep(wait)
                continue
            raise


class TronClient:
    """Manages TRON connection and transaction signing."""

    def __init__(self) -> None:
        self.client: Tron | None = None
        # Duck-typed signing key: a tronpy PrivateKey (SIGNER=local) or a
        # CardBackedKey (SIGNER=yubikey). Both expose .public_key +
        # .sign_msg_hash, so Transaction.sign(self.priv_key) works either way.
        self.priv_key = None
        self.address: str = ""
        self._usdt_contract = None
        self._contract_lock = threading.Lock()
        # Cached chain energy price (sun per energy unit). Refreshed lazily
        # on first use and then every _ENERGY_PRICE_TTL_SEC. On RPC failure
        # we keep serving the last known value (better than the configured
        # fallback if we previously had a real reading).
        self._energy_price_sun: int | None = None
        self._energy_price_fetched_at: float = 0.0
        self._energy_price_lock = threading.Lock()
        # Cached USDT dynamic-energy factor (scaled by 10_000). Same
        # keep-last-on-error policy as the price cache.
        self._energy_factor: int | None = None
        self._energy_factor_fetched_at: float = 0.0
        self._energy_factor_lock = threading.Lock()

    # -- lifecycle -----------------------------------------------------------

    def init(self) -> None:
        endpoint = _ENDPOINTS.get(TRON_NETWORK)
        if not endpoint:
            log.error("Unknown TRON_NETWORK: %s", TRON_NETWORK)
            sys.exit(1)

        # Use API key if provided (avoids 429 rate limits).
        # Always pass an explicit timeout so a stuck node can't hang request handlers.
        if TRONGRID_API_KEY:
            provider = HTTPProvider(endpoint, api_key=TRONGRID_API_KEY, timeout=TRON_HTTP_TIMEOUT)
            log.info("Using TronGrid API key (http timeout=%ss)", TRON_HTTP_TIMEOUT)
        else:
            provider = HTTPProvider(endpoint, timeout=TRON_HTTP_TIMEOUT)
            log.warning("No TRONGRID_API_KEY set — rate limits may apply (http timeout=%ss)",
                        TRON_HTTP_TIMEOUT)

        self.client = Tron(provider=provider)
        # Resolve the signing key (software or on-card). For yubikey this
        # opens the card session and verifies the PIN.
        signer.load()
        self.priv_key = signer.key
        self.address = signer.address

        log.info("Wallet loaded: %s (network: %s)", self.address, TRON_NETWORK)

    def destroy(self) -> None:
        self.priv_key = None
        self.address = ""
        self._usdt_contract = None

    # -- contract cache ------------------------------------------------------

    def _get_usdt_contract(self):
        """Cache the USDT contract object to avoid repeated getcontract calls.

        Thread-safe: double-checked locking ensures only one RPC call even
        if multiple requests race on first init.
        """
        if self._usdt_contract is not None:
            return self._usdt_contract
        with self._contract_lock:
            if self._usdt_contract is None:
                self._usdt_contract = _with_retry(
                    lambda: self.client.get_contract(USDT_CONTRACT),
                    "get_contract(USDT)",
                )
            return self._usdt_contract

    # -- queries -------------------------------------------------------------

    def get_trx_balance(self) -> Decimal:
        try:
            return _with_retry(
                lambda: self.client.get_account_balance(self.address),
                "get_trx_balance",
            )
        except AddressNotFound:
            # A brand-new wallet that was never funded does not exist
            # on-chain yet — that's a zero balance, not an error.
            return Decimal(0)

    def get_usdt_balance(self) -> Decimal:
        contract = self._get_usdt_contract()
        raw = _with_retry(
            lambda: contract.functions.balanceOf(self.address),
            "get_usdt_balance",
        )
        return Decimal(raw) / Decimal(10 ** USDT_DECIMALS)

    # -- health ---------------------------------------------------------------

    def check_connection(self) -> bool:
        """Check if TRON node is reachable."""
        try:
            self.client.get_latest_block_number()
            return True
        except Exception:
            return False

    # -- account resources (energy / bandwidth) -----------------------------

    def get_account_resource(self) -> dict:
        """Return raw account resource dict from the chain.

        Important fields (mainnet):
          EnergyLimit / EnergyUsed         — staked-derived energy quota
          NetLimit / NetUsed               — staked-derived bandwidth quota
          freeNetLimit / freeNetUsed       — free 600/day bandwidth pool
          tronPowerLimit                   — total staked TRX (in TRX, not sun)
        """
        return _with_retry(
            lambda: self.client.get_account_resource(self.address),
            "get_account_resource",
        )

    def get_resource_summary(self) -> dict:
        """Operator-friendly summary of energy + bandwidth + stakes."""
        try:
            r = self.get_account_resource()
        except Exception as exc:
            log.warning("get_account_resource failed: %s", exc)
            return {
                "energy_available": 0,
                "energy_limit": 0,
                "bandwidth_free_available": 0,
                "bandwidth_paid_available": 0,
                "tron_power": 0,
            }

        energy_limit = int(r.get("EnergyLimit", 0) or 0)
        energy_used = int(r.get("EnergyUsed", 0) or 0)
        net_limit = int(r.get("NetLimit", 0) or 0)
        net_used = int(r.get("NetUsed", 0) or 0)
        free_net_limit = int(r.get("freeNetLimit", 0) or 0)
        free_net_used = int(r.get("freeNetUsed", 0) or 0)
        tron_power = int(r.get("tronPowerLimit", 0) or 0)

        return {
            "energy_available": max(0, energy_limit - energy_used),
            "energy_limit": energy_limit,
            "bandwidth_free_available": max(0, free_net_limit - free_net_used),
            "bandwidth_paid_available": max(0, net_limit - net_used),
            "tron_power": tron_power,
        }

    # -- energy price (chain parameter) -------------------------------------

    def energy_price_sun(self) -> int:
        """Return the current chain energy price in SUN per energy unit.

        Cached with TTL=_ENERGY_PRICE_TTL_SEC. After expiry the next call
        re-fetches; on RPC failure we keep serving the last known value
        (better than the configured fallback once we've seen a real one).
        """
        now = time.time()
        cached = self._energy_price_sun
        if cached is not None and (now - self._energy_price_fetched_at) < _ENERGY_PRICE_TTL_SEC:
            return cached
        with self._energy_price_lock:
            # Re-check under lock — another thread may have just refreshed.
            now = time.time()
            cached = self._energy_price_sun
            if cached is not None and (now - self._energy_price_fetched_at) < _ENERGY_PRICE_TTL_SEC:
                return cached
            try:
                params = _with_retry(
                    self.client.get_chain_parameters,
                    "get_chain_parameters",
                )
                # Chain param key 11 = "getEnergyFee" (SUN per energy unit).
                price = TRON_ENERGY_PRICE_SUN_FALLBACK
                for entry in params:
                    if entry.get("key") in ("getEnergyFee", "EnergyFee"):
                        v = entry.get("value")
                        if isinstance(v, int) and v > 0:
                            price = v
                            break
                self._energy_price_sun = price
                self._energy_price_fetched_at = now
                log.info("Chain energy price: %s sun/energy (cached %.0fs)",
                         price, _ENERGY_PRICE_TTL_SEC)
            except Exception as exc:
                # Keep the previous value if we have one — a stale real
                # reading beats the configured fallback. Only fall through
                # to the fallback on the very first fetch.
                if self._energy_price_sun is None:
                    log.warning(
                        "Failed to fetch chain energy price (%s): %s — using fallback %s",
                        type(exc).__name__, exc, TRON_ENERGY_PRICE_SUN_FALLBACK,
                    )
                    self._energy_price_sun = TRON_ENERGY_PRICE_SUN_FALLBACK
                    self._energy_price_fetched_at = now
                else:
                    log.warning(
                        "Failed to refresh chain energy price (%s): %s — keeping cached %s",
                        type(exc).__name__, exc, self._energy_price_sun,
                    )
                    # Bump fetched_at to avoid retry-storm on repeated failures.
                    self._energy_price_fetched_at = now
            return self._energy_price_sun

    # -- dynamic energy factor (USDT contract state) -------------------------

    def usdt_energy_factor(self) -> int:
        """Current dynamic-energy penalty factor for USDT, scaled by 10_000.

        34_000 means the chain charges ×3.4 penalty on top of base energy
        (×4.4 total). Read from wallet/getcontractinfo and cached with
        TTL=_ENERGY_FACTOR_TTL_SEC; on RPC failure we keep serving the
        last known value, falling back to _FALLBACK_ENERGY_FACTOR only if
        we never had a real reading.
        """
        now = time.time()
        cached = self._energy_factor
        if cached is not None and (now - self._energy_factor_fetched_at) < _ENERGY_FACTOR_TTL_SEC:
            return cached
        with self._energy_factor_lock:
            now = time.time()
            cached = self._energy_factor
            if cached is not None and (now - self._energy_factor_fetched_at) < _ENERGY_FACTOR_TTL_SEC:
                return cached
            try:
                info = _with_retry(
                    lambda: self.client.provider.make_request(
                        "wallet/getcontractinfo",
                        {"value": USDT_CONTRACT, "visible": True},
                    ),
                    "getcontractinfo(USDT)",
                )
                factor = int((info.get("contract_state") or {}).get("energy_factor") or 0)
                if factor < 0:
                    raise ValueError(f"negative energy_factor: {factor}")
                # factor == 0 is a legal chain state (no penalty).
                self._energy_factor = factor
                self._energy_factor_fetched_at = now
                log.info(
                    "USDT dynamic energy factor: %d (×%.2f total, cached %.0fs)",
                    factor, 1 + factor / _ENERGY_FACTOR_SCALE, _ENERGY_FACTOR_TTL_SEC,
                )
            except Exception as exc:
                if self._energy_factor is None:
                    log.warning(
                        "Failed to fetch USDT energy factor (%s): %s — using fallback %d",
                        type(exc).__name__, exc, _FALLBACK_ENERGY_FACTOR,
                    )
                    self._energy_factor = _FALLBACK_ENERGY_FACTOR
                else:
                    log.warning(
                        "Failed to refresh USDT energy factor (%s): %s — keeping cached %d",
                        type(exc).__name__, exc, self._energy_factor,
                    )
                self._energy_factor_fetched_at = now
            return self._energy_factor

    # -- pre-flight energy estimate -----------------------------------------

    def estimate_transfer_energy(
        self,
        to_address: str,
        amount: Decimal,
        recipient_warm: bool = False,
    ) -> int | None:
        """Estimate TOTAL energy (incl. dynamic penalty) for a USDT transfer.

        Two tiers:

        1. wallet/triggerconstantcontract — free node simulation of the
           exact transfer. Its `energy_used` already INCLUDES the dynamic
           penalty (verified 2026-07-06: warm 64,285 = 14,650 base +
           49,635 penalty). Works on TronGrid, unlike wallet/estimateenergy
           which TronGrid keeps disabled.
        2. Heuristic — warm/cold base constant × live dynamic factor.
           Used when the simulation fails or reports a revert; biased
           upward so the resulting fee_limit still covers the real cost.
        """
        amount_raw = int(amount * Decimal(10 ** USDT_DECIMALS))

        # ── Tier 1: node simulation ──────────────────────────────────────
        try:
            param = trx_abi.encode_single(
                "(address,uint256)", [to_address, amount_raw],
            ).hex()
            resp = _with_retry(
                lambda: self.client.provider.make_request(
                    "wallet/triggerconstantcontract",
                    {
                        "owner_address": self.address,
                        "contract_address": USDT_CONTRACT,
                        "function_selector": "transfer(address,uint256)",
                        "parameter": param,
                        "visible": True,
                    },
                ),
                "triggerconstantcontract(transfer)",
            )
            if (resp.get("result") or {}).get("result") is True:
                # A reverting call still returns energy_used, but for the
                # partial execution only — that would under-fund fee_limit,
                # so treat any revert marker as "no simulation".
                ret0 = ((resp.get("transaction") or {}).get("ret") or [{}])[0]
                reverted = any(
                    isinstance(v, str) and v in ("FAILED", "REVERT")
                    for v in ret0.values()
                )
                energy = int(resp.get("energy_used") or 0)
                if reverted:
                    # The node EXECUTED the call and it reverted — the real
                    # transfer would revert too (blacklisted sender, paused
                    # contract, balance drained since the check) and still
                    # burn energy. Refuse rather than broadcast a guaranteed
                    # loss that would also commit the idempotency key.
                    msg = ((resp.get("result") or {}).get("message")) or ""
                    raise TransactionFailed(
                        f"pre-flight simulation reports the transfer would revert{': ' + msg if msg else ''}"
                    )
                if energy > 0:
                    log.info(
                        "[ESTIMATE] node simulation | energy=%d (penalty=%s) to=%s",
                        energy, resp.get("energy_penalty"), to_address,
                    )
                    return energy
                log.warning(
                    "[ESTIMATE] simulation returned zero energy — falling back to heuristic",
                )
            else:
                log.warning(
                    "[ESTIMATE] simulation rejected: %r — falling back to heuristic",
                    resp.get("result"),
                )
        except PayoutError:
            # A definitive "would revert" verdict must NOT be downgraded to
            # the heuristic — propagate it so the send is blocked.
            raise
        except Exception as exc:
            log.warning(
                "[ESTIMATE] simulation unavailable (%s): %s — falling back to heuristic",
                type(exc).__name__, exc,
            )

        # ── Tier 2: warm/cold heuristic × live dynamic factor ────────────
        base = _BASE_ENERGY_WARM if recipient_warm else _BASE_ENERGY_COLD
        factor = self.usdt_energy_factor()
        energy = base * (_ENERGY_FACTOR_SCALE + factor) // _ENERGY_FACTOR_SCALE
        log.info(
            "[ESTIMATE] heuristic | energy=%d (base=%d factor=%d warm=%s) to=%s",
            energy, base, factor, recipient_warm, to_address,
        )
        return energy

    def compute_fee_limit_sun(self, estimated_energy: int | None) -> int:
        """Pick a per-tx fee_limit (SUN) based on the estimate.

        Bounded by [_MIN_FEE_LIMIT_SUN, USDT_FEE_LIMIT_SUN]. If no estimate
        is available, returns the configured ceiling — the node will refund
        any unused portion, so this is safe (we just lose tx-failure capping).
        """
        if not estimated_energy:
            return USDT_FEE_LIMIT_SUN
        price = self.energy_price_sun()
        # Decimal math because FEE_LIMIT_SAFETY_MULT is Decimal.
        sun = int(Decimal(estimated_energy) * Decimal(price) * FEE_LIMIT_SAFETY_MULT)
        # Floor first, then the operator ceiling — the hard cap always wins.
        return min(USDT_FEE_LIMIT_SUN, max(_MIN_FEE_LIMIT_SUN, sun))

    # -- destination diagnostics --------------------------------------------

    def get_destination_info(self, to_address: str) -> dict:
        """Best-effort pre-flight info about the recipient.

        Diagnostic only — never blocks the send. Failures are logged and
        return safe defaults (exists=True, zero balances) so a flaky RPC
        can't kill an otherwise valid payout.

        Cold recipients (usdt_balance == 0) cost ~18k extra energy because
        the USDT contract initializes a fresh storage slot on first credit.
        Logging this lets post-mortem diagnostics correlate fee_limit
        choices with on-chain reality — the typical "warm = ~13k energy,
        cold = ~32k energy" split.
        """
        contract = self._get_usdt_contract()

        exists = True
        trx = Decimal(0)
        try:
            trx = self.client.get_account_balance(to_address)
        except Exception as exc:
            cls = type(exc).__name__.lower()
            if "not found" in str(exc).lower() or "addressnotfound" in cls:
                exists = False
            else:
                log.warning(
                    "Destination TRX query failed (%s): %s",
                    type(exc).__name__, exc,
                )

        usdt = Decimal(0)
        try:
            raw = contract.functions.balanceOf(to_address)
            usdt = Decimal(raw) / Decimal(10 ** USDT_DECIMALS)
        except Exception as exc:
            log.warning(
                "Destination USDT query failed (%s): %s",
                type(exc).__name__, exc,
            )

        return {"exists": exists, "trx_balance": trx, "usdt_balance": usdt}

    # -- transfer ------------------------------------------------------------

    def send_usdt(
        self,
        to_address: str,
        amount: Decimal,
        fee_limit_sun: int | None = None,
    ) -> str:
        contract = self._get_usdt_contract()
        amount_raw = int(amount * Decimal(10 ** USDT_DECIMALS))

        # fee_limit is a CAP on burn — actual cost is energy_used * price.
        # Lower cap = bounded loss if estimate is wrong. Higher cap = tx
        # survives unexpected energy spikes. We pick min(estimate*1.3, ceiling).
        if fee_limit_sun is None:
            fee_limit_sun = USDT_FEE_LIMIT_SUN
        # Clamp to the floor first, then cap at the operator ceiling — so a
        # ceiling deliberately set below the floor still wins (their hard cap).
        fee_limit_sun = min(USDT_FEE_LIMIT_SUN, max(_MIN_FEE_LIMIT_SUN, fee_limit_sun))

        txn = (
            contract.functions.transfer(to_address, amount_raw)
            .with_owner(self.address)
            .fee_limit(fee_limit_sun)
            .build()
            .sign(self.priv_key)
        )
        # tronpy knows the txid before broadcast (it's the hash of raw_data);
        # capture it so an ambiguous failure can still name the tx.
        known_txid = getattr(txn, "txid", "") or ""
        # NO retry on broadcast — duplicate tx = double spend. A timeout or
        # 5xx here is AMBIGUOUS: the node may have accepted the tx. Surface
        # that distinctly so the caller marks the key UNKNOWN instead of
        # releasing it (a release would let a retry double-send).
        try:
            result = txn.broadcast()
        except Exception as exc:
            if _is_ambiguous_broadcast_error(exc):
                raise AmbiguousBroadcast(str(exc), txid=known_txid) from exc
            raise

        # Always log the raw response so post-mortem diagnostics can see exactly
        # what the node returned — including any extra fields beyond
        # result/code/message/txid (e.g. SIGERROR with a partial txid).
        log.info("Broadcast response: %r", result)

        # tronpy returns the raw node response. Success: {"result": True, "txid": "..."}.
        # Failure: {"code": "BANDWIDTH_ERROR" / "SIGERROR" / ..., "message": "<hex>", ...}.
        # We must reject anything that isn't an unambiguous success — otherwise an empty
        # txid would be cached as "the txid" and all retries would falsely return
        # status=duplicate with no real on-chain transaction.
        if not isinstance(result, dict):
            raise RuntimeError(f"unexpected broadcast response type: {type(result).__name__}")

        if result.get("result") is not True:
            code = result.get("code") or "UNKNOWN"
            message = result.get("message") or ""
            raise RuntimeError(f"broadcast rejected: code={code} message={message!r}")

        txid = result.get("txid") or ""
        if not txid:
            raise RuntimeError(f"broadcast returned empty txid: {result!r}")

        log.info(
            "TX sent: %s -> %s  amount=%s USDT  txid=%s  fee_limit=%s sun",
            self.address, to_address, amount, txid, fee_limit_sun,
        )
        return txid


# Singleton
tron = TronClient()
