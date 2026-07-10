#!/usr/bin/env bash
# Fires the settlement webhook (GET SETTLEMENT_WEBHOOK_URL).
#
# If the webhook is behind Cloudflare Access (Zero Trust), auth works two ways:
#   1. Default — SSO via `cloudflared access login`. On the first run (and
#      after the session expires) a browser opens — sign in with the account
#      allowed by the Access policy. The token is cached in ~/.cloudflared/.
#   2. Optional — a Cloudflare service token: set the environment variables
#      CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET (no browser).
#
# Called automatically by run.sh after the service is up; can also be fired
# manually: ./payouts settle
set -euo pipefail

cd "$(dirname "$0")/.."

# ── Resolve webhook URL (env > .env) ─────────────────────────────────────────
URL="${SETTLEMENT_WEBHOOK_URL:-}"
if [[ -z "$URL" && -f .env ]]; then
    URL="$(grep -E '^SETTLEMENT_WEBHOOK_URL=' .env | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
fi
if [[ -z "$URL" ]]; then
    echo "[settlement] ERROR: SETTLEMENT_WEBHOOK_URL is not set (neither env nor .env)" >&2
    exit 2
fi

# ── Build auth headers ───────────────────────────────────────────────────────
AUTH_HEADERS=()
if [[ -n "${CF_ACCESS_CLIENT_ID:-}" && -n "${CF_ACCESS_CLIENT_SECRET:-}" ]]; then
    echo "[settlement] Auth: Cloudflare Access service token"
    AUTH_HEADERS=(-H "CF-Access-Client-Id: ${CF_ACCESS_CLIENT_ID}"
                  -H "CF-Access-Client-Secret: ${CF_ACCESS_CLIENT_SECRET}")
else
    if ! command -v cloudflared &>/dev/null; then
        echo "[settlement] ERROR: cloudflared is not installed — run ./payouts setup" >&2
        exit 2
    fi

    fetch_token() {
        # `access token` prints a JWT (three dot-separated segments) or an error.
        local t
        t="$(cloudflared access token --app="$URL" 2>/dev/null || true)"
        [[ "$t" == *.*.* ]] && printf '%s' "$t" || printf ''
    }

    TOKEN="$(fetch_token)"
    if [[ -z "$TOKEN" ]]; then
        echo "[settlement] No valid Cloudflare Access token."
        echo "[settlement] Opening a browser — sign in with an allowed account..."
        cloudflared access login "$URL"
        TOKEN="$(fetch_token)"
        if [[ -z "$TOKEN" ]]; then
            echo "[settlement] ERROR: could not obtain a token after login" >&2
            exit 1
        fi
    fi
    AUTH_HEADERS=(-H "cf-access-token: ${TOKEN}")
fi

# ── Fire the webhook ─────────────────────────────────────────────────────────
call() {
    BODY_FILE="$(mktemp -t settlement.XXXXXX)"
    HTTP_CODE="$(curl -sS -o "$BODY_FILE" -w '%{http_code}' --max-time 60 \
                 "${AUTH_HEADERS[@]}" "$URL")" || HTTP_CODE="000"
}

echo "[settlement] GET $URL"
call

# 302/401/403 usually means an expired SSO session — re-login and retry once
# (browser flow only; a service token can't be fixed this way).
if [[ "$HTTP_CODE" =~ ^(302|401|403)$ && -z "${CF_ACCESS_CLIENT_ID:-}" ]]; then
    echo "[settlement] HTTP $HTTP_CODE — Cloudflare session expired, logging in again..."
    cloudflared access login "$URL"
    TOKEN="$(fetch_token)"
    AUTH_HEADERS=(-H "cf-access-token: ${TOKEN}")
    call
fi

BODY="$(head -c 500 "$BODY_FILE" 2>/dev/null || true)"
rm -f "$BODY_FILE"

if [[ "$HTTP_CODE" =~ ^2 ]]; then
    echo "[settlement] OK — webhook answered HTTP $HTTP_CODE${BODY:+: $BODY}"
    exit 0
fi

echo "[settlement] ERROR: webhook returned HTTP $HTTP_CODE${BODY:+: $BODY}" >&2
echo "[settlement] Settlement NOT started. Retry manually: ./payouts settle" >&2
exit 1
