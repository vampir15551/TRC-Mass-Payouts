#!/usr/bin/env bash
# Start the payout service:
#   1. Quick environment checks (full install: ./payouts setup)
#   2. Unlock the signing key: YubiKey PIN or 1Password (op signin)
#   3. ngrok tunnel (so an external caller can reach the API) — optional
#   4. Start the server, wait for readiness (/api/v1/health/live)
#   5. GET the settlement webhook (optional, via Cloudflare Access)
set -euo pipefail

cd "$(dirname "$0")"

# ── Session log: everything visible in the terminal is also written to a file ─
# (data/ is also needed for audit.log/SQLite — without it durable audit 500s)
mkdir -p data
exec > >(tee -a "data/service-$(date +%Y-%m-%d).log") 2>&1
echo "════════ Startup $(date '+%Y-%m-%d %H:%M:%S') ════════"

# Session start moment — for the end-of-session summary (UTC, as in audit.log).
SESSION_START="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"

# ── Preflight ────────────────────────────────────────────────────────────────
PYTHON=".venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
    echo "ERROR: no .venv virtualenv — run ./payouts setup" >&2
    exit 1
fi

# Helper: read VAR from .env (an existing env var wins). Strips inline
# comments and surrounding quotes so it agrees with doctor.sh's get_env and
# python-dotenv — otherwise a hand-edited "TUNNEL=ngrok  # note" would be
# read as the literal "ngrok  # note".
env_or_dotenv() {
    local name="$1" val
    val="${!name:-}"
    if [[ -z "$val" && -f .env ]]; then
        val="$(grep -E "^${name}=" .env | tail -n1 | cut -d= -f2- \
               | sed -e 's/[[:space:]]*#.*$//' -e "s/^['\"]//" -e "s/['\"]$//" -e 's/[[:space:]]*$//' || true)"
    fi
    printf '%s' "$val"
}

SIGNER_VAL="$(env_or_dotenv SIGNER)"
SIGNER_VAL="${SIGNER_VAL:-local}"

WEBHOOK_URL="$(env_or_dotenv SETTLEMENT_WEBHOOK_URL)"
if [[ -n "$WEBHOOK_URL" ]] && ! command -v cloudflared &>/dev/null \
        && [[ -z "${CF_ACCESS_CLIENT_ID:-}" ]]; then
    echo "ERROR: SETTLEMENT_WEBHOOK_URL is set but cloudflared is not installed —" >&2
    echo "       run ./payouts setup" >&2
    exit 1
fi

# ── Unlock the key: YubiKey (PIN) or 1Password (Touch ID) ────────────────────
if [[ "$SIGNER_VAL" == "yubikey" ]]; then
    # The PIN goes into the child python process environment; YubiKeySigner
    # reads it and immediately deletes it from os.environ. Never hits disk.
    if [[ -z "${YUBIKEY_PIN:-}" ]]; then
        read -rs -p "YubiKey PIN (signing): " YUBIKEY_PIN; echo
    fi
    if [[ -z "$YUBIKEY_PIN" ]]; then
        echo "ERROR: no PIN entered" >&2
        exit 1
    fi
    # Deliberately NOT `export`ed: a shell-wide export would leak the PIN
    # into ngrok's environment (readable via `ps -E` for the session). We
    # pass it only to the python server child, at launch, below.
    echo "YubiKey: PIN accepted (the key never leaves the card; touch when signing)"
else
    if ! command -v op &>/dev/null; then
        echo "ERROR: 1Password CLI (op) not found — run ./payouts setup" >&2
        exit 1
    fi
    echo "Unlocking 1Password (confirm with Touch ID or your password)..."
    eval "$(op signin)"
    echo "1Password unlocked"
fi

# ── Resolve server port (env > .env > --port arg > default 8000) ─────────────
PORT="$(env_or_dotenv SERVER_PORT)"
prev=""
for arg in "$@"; do
    [[ "$prev" == "--port" ]] && PORT="$arg"
    [[ "$arg" == --port=* ]] && PORT="${arg#--port=}"
    prev="$arg"
done
PORT="${PORT:-8000}"

# ── Kill a server left over from a previous run ──────────────────────────────
# Typical case — Ctrl+Z: it does NOT stop the service, it freezes it together
# with ngrok; the port stays busy and the next start fails. (Stop the service
# with Ctrl+C.) A frozen process ignores TERM, so after a pause we KILL it.
#
# We identify the stale server by a PID FILE we wrote last run — NOT by
# grepping command lines: on macOS `python -m app` re-execs as "Python", so a
# command-line match both misses our own server and risks killing an unrelated
# `python -m app` from another project. The extra `-m app` check guards the
# rare case where our PID was recycled by a different process.
PIDFILE="data/server.pid"
if [[ -f "$PIDFILE" ]]; then
    STALE_PID="$(cat "$PIDFILE" 2>/dev/null || true)"
    rm -f "$PIDFILE"
    if [[ -n "$STALE_PID" ]] && kill -0 "$STALE_PID" 2>/dev/null \
       && ps -p "$STALE_PID" -o command= 2>/dev/null | grep -q -- '-m app'; then
        echo "Found a server from a previous run (pid $STALE_PID) — stopping it..."
        kill "$STALE_PID" 2>/dev/null || true
        sleep 1
        kill -9 "$STALE_PID" 2>/dev/null || true
    fi
fi

# ── Cleanup on exit ──────────────────────────────────────────────────────────
# Signal both processes at once (a double Ctrl-C must not leave ngrok alive),
# then wait for the server's graceful exit (it locks 1Password and flushes
# SQLite). HUP in the trap so closing the terminal window also cleans up.
SERVER_PID=""
SERVER_STARTED=""
NGROK_PID=""
NGROK_LOG=""
BAL_START_FILE=""
CLEANED=""
cleanup() {
    [[ -n "$CLEANED" ]] && return 0
    CLEANED=1
    [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
    [[ -n "$NGROK_PID" ]] && kill "$NGROK_PID" 2>/dev/null || true
    [[ -n "$SERVER_PID" ]] && wait "$SERVER_PID" 2>/dev/null || true
    [[ -n "$NGROK_PID" ]] && wait "$NGROK_PID" 2>/dev/null || true
    [[ -n "$NGROK_LOG" ]] && rm -f "$NGROK_LOG"
    rm -f "$PIDFILE" 2>/dev/null || true
    [[ -n "${NGROK_PIDFILE:-}" ]] && rm -f "$NGROK_PIDFILE" 2>/dev/null || true
    # Session summary — after the server stopped (audit already flushed).
    if [[ -n "$SERVER_STARTED" ]]; then
        report_args=(--since "$SESSION_START")
        [[ -n "$BAL_START_FILE" && -f "$BAL_START_FILE" ]] \
            && report_args+=(--balance-start "$BAL_START_FILE")
        "$PYTHON" scripts/report.py "${report_args[@]}" 2>/dev/null || true
    fi
    [[ -n "$BAL_START_FILE" ]] && rm -f "$BAL_START_FILE"
    return 0
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM HUP

# ── Tunnel (per the TUNNEL choice made in ./payouts setup) ──────────────────
NGROK_DOMAIN_VAL="$(env_or_dotenv NGROK_DOMAIN)"
TUNNEL_VAL="$(env_or_dotenv TUNNEL)"
# Legacy .env without TUNNEL: a configured ngrok domain used to imply a tunnel.
if [[ -z "$TUNNEL_VAL" ]]; then
    [[ -n "$NGROK_DOMAIN_VAL" ]] && TUNNEL_VAL="ngrok" || TUNNEL_VAL="off"
fi
if [[ "$TUNNEL_VAL" == "ngrok" ]] && command -v ngrok &>/dev/null; then
    # Kill an ngrok WE started on a previous run (identified by a pidfile,
    # not a global `pkill -x ngrok` which would also tear down an unrelated
    # tunnel the user is running for something else). A leftover ours holds
    # port 4040 and, on the free plan, the single agent session, so a new
    # tunnel won't come up until it's gone. The pidfile survives a crash
    # (cleanup removes it on a clean exit), which is exactly when we need it.
    NGROK_PIDFILE="data/ngrok.pid"
    if [[ -f "$NGROK_PIDFILE" ]]; then
        OLD_NGROK="$(cat "$NGROK_PIDFILE" 2>/dev/null || true)"
        rm -f "$NGROK_PIDFILE"
        if [[ -n "$OLD_NGROK" ]] && kill -0 "$OLD_NGROK" 2>/dev/null \
           && ps -p "$OLD_NGROK" -o command= 2>/dev/null | grep -qi ngrok; then
            echo "Found our ngrok from a previous run (pid $OLD_NGROK) — stopping it..."
            kill "$OLD_NGROK" 2>/dev/null || true
            for _ in $(seq 1 10); do
                kill -0 "$OLD_NGROK" 2>/dev/null || break
                sleep 0.5
            done
            kill -9 "$OLD_NGROK" 2>/dev/null || true
        fi
    fi

    NGROK_LOG="$(mktemp -t ngrok.XXXXXX.log)"
    ngrok_args=(http "$PORT" --log=stdout --log-format=logfmt)
    [[ -n "$NGROK_DOMAIN_VAL" ]] && ngrok_args+=(--domain="$NGROK_DOMAIN_VAL")
    ngrok "${ngrok_args[@]}" >"$NGROK_LOG" 2>&1 &
    NGROK_PID=$!
    echo "$NGROK_PID" > "$NGROK_PIDFILE"

    echo "Starting ngrok tunnel for http://localhost:${PORT} ..."
    NGROK_URL=""
    for _ in $(seq 1 60); do
        # --max-time: a half-dead ngrok API may accept the connection and go
        # silent — without a timeout this curl used to hang the script forever.
        NGROK_URL=$(curl -fs --max-time 2 http://127.0.0.1:4040/api/tunnels 2>/dev/null \
                    | grep -oE '"public_url":"https://[^"]+"' \
                    | head -n1 \
                    | sed -E 's/.*"public_url":"([^"]+)".*/\1/' || true)
        [[ -n "$NGROK_URL" ]] && break
        kill -0 "$NGROK_PID" 2>/dev/null || break
        sleep 0.5
    done

    if [[ -n "$NGROK_URL" ]]; then
        echo
        echo "================================================================"
        echo "  ngrok tunnel: $NGROK_URL"
        echo "  Inspect:      http://localhost:4040"
        echo "================================================================"
        echo
    elif [[ -n "$NGROK_DOMAIN_VAL" ]]; then
        # A domain is configured -> the tunnel is mandatory: without it the
        # external caller can't reach the service, no point continuing.
        echo "ERROR: the ngrok tunnel for domain $NGROK_DOMAIN_VAL did not come up." >&2
        echo "Last lines of the ngrok log:" >&2
        tail -n 8 "$NGROK_LOG" >&2 2>/dev/null || true
        exit 1
    else
        echo "WARNING: ngrok tunnel did not come up (no authtoken?) — log: $NGROK_LOG" >&2
    fi
elif [[ "$TUNNEL_VAL" == "ngrok" ]]; then
    echo "ERROR: TUNNEL=ngrok but ngrok is not installed — run ./payouts setup" >&2
    exit 1
else
    HOST_VAL="$(env_or_dotenv SERVER_HOST)"
    echo "Tunnel: off — the API listens on ${HOST_VAL:-127.0.0.1}:${PORT}"
fi

# ── Start the server (background) and wait until it actually serves ─────────
echo "Starting the USDT TRC-20 payout service..."
# YUBIKEY_PIN (if set) is passed ONLY to this child via an env-assignment
# prefix — it never enters the shell environment or ngrok's. The var is
# unset in the local branch, so the prefix is a harmless empty assignment.
YUBIKEY_PIN="${YUBIKEY_PIN:-}" "$PYTHON" -m app "$@" &
SERVER_PID=$!
SERVER_STARTED=1
echo "$SERVER_PID" > "$PIDFILE"

# The startup audit-vs-chain reconciliation talks to TronGrid, so readiness
# can take a few minutes on a slow network / many same-day transactions.
HEALTH_URL="http://127.0.0.1:${PORT}/api/v1/health/live"
READY=""
for i in $(seq 1 720); do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        echo "ERROR: the server exited during startup — see the log above" >&2
        exit 1
    fi
    if curl -fs --max-time 2 "$HEALTH_URL" >/dev/null 2>&1; then
        READY=1
        break
    fi
    (( i % 20 == 0 )) && echo "  ...waiting for the service ($((i / 2))s)"
    sleep 0.5
done

if [[ -z "$READY" ]]; then
    echo "ERROR: the service did not answer at $HEALTH_URL within 360 seconds" >&2
    exit 1
fi
echo "Service ready: $HEALTH_URL"

# ── Wallet summary: is there enough for today's settlement ───────────────────
# The balance snapshot is saved to a file — report.py uses it at session end
# to reconcile "sent per the journal" against the real balance change.
AUTH_TOKEN_VAL="$(env_or_dotenv AUTH_TOKEN)"
if [[ -n "$AUTH_TOKEN_VAL" ]]; then
    BAL_START_FILE="$(mktemp -t balstart.XXXXXX.json)"
    if curl -fs --max-time 25 -H "X-API-Key: $AUTH_TOKEN_VAL" \
            -o "$BAL_START_FILE" "http://127.0.0.1:${PORT}/api/v1/balance" 2>/dev/null; then
        "$PYTHON" - "$BAL_START_FILE" <<'PYEOF' || true
import json, sys
from decimal import Decimal
try:
    with open(sys.argv[1], encoding="utf-8") as fp:
        d = json.load(fp)
    trx, usdt = Decimal(d["trx"]), Decimal(d["usdt"])
except Exception:
    sys.exit(0)  # the balance is not critical for startup — skip silently
# ~13 TRX per transfer — conservative, priced for a cold recipient.
n = int(trx / Decimal(13))
print(f"Wallet balance: {usdt:.2f} USDT | {trx:.2f} TRX (enough for ~{n} transfers)")
if n < 5:
    print("WARNING: TRX is almost gone — top up the wallet or payouts will stall.")
PYEOF
    else
        rm -f "$BAL_START_FILE"
        BAL_START_FILE=""
    fi
fi

# ── Trigger the settlement webhook ───────────────────────────────────────────
if [[ -n "$WEBHOOK_URL" ]]; then
    if ! ./scripts/trigger_settlement.sh; then
        echo "WARNING: the settlement webhook failed — the service keeps running." >&2
        echo "         Retry manually: ./payouts settle" >&2
    fi
else
    echo "SETTLEMENT_WEBHOOK_URL not set in .env — skipping the webhook call."
fi

# ── Foreground until the server exits (Ctrl-C stops everything) ─────────────
wait "$SERVER_PID"
