from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock


# Valid TRON testnet address (base58check valid, starts with T, prefix 0x41)
# Using a known valid Nile testnet address format
VALID_ADDRESS = "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL"


class TestSendEndpoint:
    def _send(self, client, auth_headers, **overrides):
        payload = {
            "to_address": VALID_ADDRESS,
            "amount": "100.50",
            "idempotency_key": "test-key-001",
        }
        payload.update(overrides)
        return client.post("/api/v1/send", json=payload, headers=auth_headers)

    def test_send_success(self, client, auth_headers, mock_tron):
        resp = self._send(client, auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["txid"] == "abc123txid"
        assert data["status"] == "broadcast"
        assert data["amount"] == "100.50"
        assert data["to_address"] == VALID_ADDRESS

    def test_send_returns_request_id(self, client, auth_headers):
        resp = self._send(client, auth_headers)
        assert "x-request-id" in resp.headers

    def test_send_custom_request_id(self, client, auth_headers):
        headers = {**auth_headers, "X-Request-ID": "my-req-123"}
        resp = self._send(client, headers)
        assert resp.headers["x-request-id"] == "my-req-123"

    def test_send_no_auth(self, client):
        resp = client.post("/api/v1/send", json={
            "to_address": VALID_ADDRESS,
            "amount": "100",
            "idempotency_key": "key",
        })
        assert resp.status_code == 401

    def test_send_insufficient_usdt(self, client, auth_headers, mock_tron):
        mock_tron.get_usdt_balance = MagicMock(return_value=Decimal("10"))
        resp = self._send(client, auth_headers, amount="1000")
        assert resp.status_code == 400
        assert "INSUFFICIENT_BALANCE" in resp.json()["code"]

    def test_send_low_trx(self, client, auth_headers, mock_tron):
        mock_tron.get_trx_balance = MagicMock(return_value=Decimal("1"))
        resp = self._send(client, auth_headers)
        assert resp.status_code == 400
        assert "INSUFFICIENT_BALANCE" in resp.json()["code"]

    def test_send_invalid_address_not_T(self, client, auth_headers):
        resp = self._send(client, auth_headers, to_address="A" * 34)
        assert resp.status_code == 400
        assert "INVALID_ADDRESS" in resp.json()["code"]

    def test_send_invalid_address_bad_checksum(self, client, auth_headers):
        resp = self._send(client, auth_headers, to_address="T" + "1" * 33)
        assert resp.status_code == 400
        assert "INVALID_ADDRESS" in resp.json()["code"]

    def test_send_tx_failure(self, client, auth_headers, mock_tron):
        mock_tron.send_usdt = MagicMock(side_effect=RuntimeError("node down"))
        resp = self._send(client, auth_headers)
        assert resp.status_code == 500
        assert resp.json()["code"] == "TX_FAILED"

    def test_send_validation_error_amount_zero(self, client, auth_headers):
        resp = self._send(client, auth_headers, amount="0")
        assert resp.status_code == 422

    def test_send_validation_error_amount_negative(self, client, auth_headers):
        resp = self._send(client, auth_headers, amount="-5")
        assert resp.status_code == 422


class TestBalanceEndpoint:
    def test_balance_success(self, client, auth_headers, mock_tron):
        resp = client.get("/api/v1/balance", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["trx"] == "100"
        assert data["usdt"] == "5000"
        assert data["address"] == mock_tron.address

    def test_balance_no_auth(self, client):
        resp = client.get("/api/v1/balance")
        assert resp.status_code == 401


class TestHealthEndpoint:
    def test_health_success(self, client, auth_headers, mock_tron):
        resp = client.get("/api/v1/health", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["network"] == "nile"
        assert data["node_connected"] is True
        assert "uptime_seconds" in data
        assert "shutdown_in_seconds" in data

    def test_health_node_disconnected(self, client, auth_headers, mock_tron):
        mock_tron.check_connection = MagicMock(return_value=False)
        resp = client.get("/api/v1/health", headers=auth_headers)
        data = resp.json()
        assert data["node_connected"] is False


class TestVersionEndpoint:
    """The /version endpoint is unauthenticated by design — dashboards
    poll it to know which build is deployed without carrying API keys."""

    def test_version_unauthenticated(self, client):
        resp = client.get("/api/v1/version")
        assert resp.status_code == 200
        data = resp.json()
        assert "git_sha" in data
        assert "started_at" in data
        assert "network" in data
        assert isinstance(data["started_at"], (int, float))
        assert data["network"] == "nile"

    def test_version_git_sha_is_string(self, client):
        resp = client.get("/api/v1/version")
        sha = resp.json()["git_sha"]
        # Either a 12-char short sha or "unknown" — never empty.
        assert isinstance(sha, str) and len(sha) > 0


class TestRpcFailureHandling:
    def test_balance_rpc_failure_returns_clean_error(self, client, auth_headers, mock_tron):
        """A TronGrid failure (401/429/down) must yield clean JSON, not an
        ASGI traceback — the exact bug a comment-poisoned API key caused."""
        mock_tron.get_trx_balance.side_effect = RuntimeError("401 Client Error: Unauthorized")
        resp = client.get("/api/v1/balance", headers=auth_headers)
        assert resp.status_code == 500
        body = resp.json()
        assert body["code"] == "RPC_FAILED"
        assert "401" in body["error"]


class TestSendSafety:
    """Money-safety regressions from the July 2026 code review."""

    def _send(self, client, auth_headers, **overrides):
        payload = {
            "to_address": VALID_ADDRESS,
            "amount": "100.50",
            "idempotency_key": "safety-key",
        }
        payload.update(overrides)
        return client.post("/api/v1/send", json=payload, headers=auth_headers)

    def test_ambiguous_broadcast_marks_unknown_and_blocks_retry(
        self, client, auth_headers, mock_tron
    ):
        """CRITICAL: a timeout after the node may have accepted the tx must
        NOT release the key. The first request 409s; a blind retry with the
        same key also 409s (UNKNOWN) instead of double-sending."""
        from app.exceptions import AmbiguousBroadcast
        mock_tron.send_usdt.side_effect = AmbiguousBroadcast("read timeout", txid="deadbeef")

        r1 = self._send(client, auth_headers)
        assert r1.status_code == 409
        assert r1.json()["code"] == "BROADCAST_UNKNOWN"

        # Retry the SAME key — must not re-broadcast; the send path is never
        # reached again.
        mock_tron.send_usdt.side_effect = AssertionError("must not broadcast again")
        r2 = self._send(client, auth_headers)
        assert r2.status_code == 409
        assert r2.json()["code"] == "IDEMPOTENCY_UNRESOLVED"

    def test_self_send_rejected_before_reserve(self, client, auth_headers, mock_tron):
        # Treasury address is a real (valid) address in production; use one so
        # the self-send guard fires rather than address validation.
        mock_tron.address = VALID_ADDRESS
        resp = self._send(client, auth_headers, to_address=VALID_ADDRESS)
        assert resp.status_code == 400
        assert resp.json()["code"] == "SELF_SEND"
        mock_tron.send_usdt.assert_not_called()

    def test_same_key_different_payload_rejected(self, client, auth_headers, mock_tron):
        """A committed key reused for a DIFFERENT recipient/amount must 409,
        not echo the old txid as if the new payment succeeded."""
        r1 = self._send(client, auth_headers, amount="100.50")
        assert r1.status_code == 200

        r2 = self._send(client, auth_headers, amount="250.00")  # same key, new amount
        assert r2.status_code == 409
        assert r2.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    def test_same_key_same_payload_is_duplicate(self, client, auth_headers, mock_tron):
        r1 = self._send(client, auth_headers)
        assert r1.status_code == 200
        r2 = self._send(client, auth_headers)  # identical payload + key
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"
        assert r2.json()["txid"] == r1.json()["txid"]
