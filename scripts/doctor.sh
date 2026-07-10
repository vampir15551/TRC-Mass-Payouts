#!/usr/bin/env bash
# Onboarding + health check. Run it on a new machine and any time in doubt:
#
#   ./payouts setup                  # first run: interactive wizard
#   ./payouts setup                  # later runs: verify-only, no questions
#   ./payouts setup --reconfigure    # re-run the wizard over an existing .env
#
# The wizard asks, in order: how to sign (YubiKey / 1Password / key file),
# which network (mainnet / nile testnet), the API token, a TronGrid key,
# how to expose the API (localhost / ngrok / LAN), and an optional
# post-start webhook. Only the tools your answers require get installed.
# Idempotent — run it as many times as you like.
set -u

cd "$(dirname "$0")/.."

GREEN=$'\033[32m'; RED=$'\033[31m'; YELLOW=$'\033[33m'; DIM=$'\033[90m'; RESET=$'\033[0m'
ok()   { echo "${GREEN}  ✓ $*${RESET}"; }
warn() { echo "${YELLOW}  ! $*${RESET}"; }
fail() { echo "${RED}  ✗ $*${RESET}"; }
step() { echo; echo "── $* ──"; }
say()  { echo "    $*"; }

TODO=()   # what's left to do by hand
FATAL=0   # what we could not fix automatically

WIZARD=""
[[ "${1:-}" == "--reconfigure" ]] && WIZARD=1

# ── Homebrew ─────────────────────────────────────────────────────────────────
step "Homebrew"
if ! command -v brew &>/dev/null; then
    for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
        [[ -x "$b" ]] && eval "$("$b" shellenv)" && break
    done
fi
if command -v brew &>/dev/null; then
    ok "Homebrew: $(brew --version | head -n1)"
else
    fail "Homebrew is not installed"
    say "It installs the tools this service needs. Official script, asks your admin password."
    read -r -p "    Install Homebrew now? [y/N] " answer
    if [[ "$answer" =~ ^[Yy] ]]; then
        /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
        for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
            [[ -x "$b" ]] && eval "$("$b" shellenv)" && break
        done
    fi
    if command -v brew &>/dev/null; then
        ok "Homebrew installed"
        warn "Add brew to PATH permanently: echo 'eval \"\$($(command -v brew) shellenv)\"' >> ~/.zprofile"
    else
        fail "Cannot continue without Homebrew — install it manually (https://brew.sh) and re-run"
        exit 1
    fi
fi

ensure_tool() {  # ensure_tool <command> <brew args...>
    local cmd="$1"; shift
    if command -v "$cmd" &>/dev/null; then
        ok "$cmd installed"
        return 0
    fi
    warn "$cmd not found — installing: brew install $*"
    if brew install "$@"; then
        ok "$cmd installed"
    else
        fail "Could not install $cmd (brew install $*)"
        FATAL=1
        return 1
    fi
}

# ── Python environment (uv) ──────────────────────────────────────────────────
step "Python environment"
ensure_tool uv uv
if command -v uv &>/dev/null; then
    say "Building .venv from uv.lock (uv sync)..."
    if uv sync --quiet; then
        ok "Environment ready: $(.venv/bin/python -V 2>&1)"
    else
        fail "uv sync failed — see output above"
        FATAL=1
    fi
    if [[ -x ".venv/bin/python" ]] \
       && .venv/bin/python -c "import fastapi, uvicorn, tronpy, dotenv, base58, smartcard" 2>/dev/null; then
        ok "All libraries import"
    else
        fail "Libraries do not import — delete .venv and re-run setup"
        FATAL=1
    fi
fi

# ── .env bootstrap ────────────────────────────────────────────────────────────
get_env() {  # get_env KEY -> value without quotes / inline comment
    grep -E "^$1=" .env 2>/dev/null | head -n1 | cut -d= -f2- \
        | sed -e 's/[[:space:]]*#.*$//' -e "s/^['\"]//" -e "s/['\"]$//" -e 's/[[:space:]]*$//'
}
set_env() {  # set_env KEY VALUE — replace the line or append
    KEY="$1" VAL="$2" awk '
        BEGIN { done = 0 }
        $0 ~ "^" ENVIRON["KEY"] "=" { if (!done) { print ENVIRON["KEY"] "=" ENVIRON["VAL"]; done = 1; next } }
        { print }
        END { if (!done) print ENVIRON["KEY"] "=" ENVIRON["VAL"] }
    ' .env > .env.tmp && mv .env.tmp .env && chmod 600 .env
}

if [[ ! -f .env ]]; then
    cp .env.example .env
    chmod 600 .env
    WIZARD=1
fi
if [[ -n "$WIZARD" && ! -t 0 ]]; then
    warn "No terminal — skipping the interactive wizard. Run ./payouts setup in a terminal."
    TODO+=("Run ./payouts setup interactively to finish onboarding")
    WIZARD=""
fi

# ═══ 1. Signing ═══════════════════════════════════════════════════════════════
step "Signing — where the wallet's private key lives"
if [[ -n "$WIZARD" ]]; then
    say "The service signs USDT transfers. Pick where the key is kept:"
    say "  1) YubiKey     — hardware key on a YubiKey 5; it physically cannot be"
    say "                   extracted, signing needs the card + PIN (+ touch)."
    say "  2) 1Password   — software key in your 1Password vault, fetched at"
    say "                   startup via its CLI; you approve with Touch ID."
    say "  3) Key file    — hex key in a plain file. Simplest, least protected;"
    say "                   meant for servers/Docker rather than laptops."
    cur="$(get_env SIGNER)"; [[ "$cur" == "yubikey" ]] && def=1 || { [[ "$(get_env KEY_PROVIDER)" == "file" ]] && def=3 || def=2; }
    read -r -p "    Choice [$def]: " c; c="${c:-$def}"
    case "$c" in
        1) set_env SIGNER yubikey ;;
        3) set_env SIGNER local; set_env KEY_PROVIDER file ;;
        *) set_env SIGNER local; set_env KEY_PROVIDER 1password ;;
    esac
fi
SIGNER_MODE="$(get_env SIGNER)"; SIGNER_MODE="${SIGNER_MODE:-local}"
PROVIDER="$(get_env KEY_PROVIDER)"; PROVIDER="${PROVIDER:-1password}"

if [[ "$SIGNER_MODE" == "yubikey" ]]; then
    ok "Signing mode: YubiKey (hardware)"
    probe_card() {
        .venv/bin/python -c "
from app.openpgp_card import OpenPGPCard
c = OpenPGPCard().connect()
pub = c.read_signature_pubkey_or_none()
print(c.read_tron_address() if pub else 'EMPTY')
c.close()
" 2>/dev/null
    }
    CARD=""
    while :; do
        CARD="$(probe_card || true)"
        [[ -n "$CARD" ]] && break
        warn "No YubiKey found (not plugged in, or its smart-card mode is off)"
        say "Diagnostics with exact causes: ./payouts card"
        if [[ -t 0 ]]; then
            read -r -p "    Insert the YubiKey and press Enter to re-check (or type skip): " a
            [[ "$a" == "skip" ]] && { TODO+=("Insert the YubiKey and re-run ./payouts setup"); break; }
        else
            TODO+=("Insert the YubiKey and re-run ./payouts setup")
            break
        fi
    done
    if [[ "$CARD" == "EMPTY" ]]; then
        warn "The card has no wallet yet"
        say "Write one (generate new, or import your hex key / seed phrase):"
        say "  ./payouts provision --count 2"
        TODO+=("Provision the YubiKey: ./payouts provision")
    elif [[ -n "$CARD" ]]; then
        ok "Card wallet: $CARD"
        if [[ -n "$WIZARD" && -t 0 ]]; then
            say "Use this wallet, or write a different one onto the card?"
            say "  1) use it (default)"
            say "  2) provision now — generate a new key or import yours (hex / seed);"
            say "     OVERWRITES the card, its current wallet becomes unusable"
            read -r -p "    Choice [1]: " w
            if [[ "$w" == "2" ]]; then
                .venv/bin/python scripts/provision_yubikeys.py || warn "Provisioning did not finish"
                CARD="$(probe_card || true)"
                [[ -n "$CARD" && "$CARD" != "EMPTY" ]] && ok "Card wallet now: $CARD"
                TOUCH_ASKED=1  # provisioning already asked for the touch policy
            fi
        fi
        touch_now="$(.venv/bin/python -c "
from app.openpgp_card import OpenPGPCard, UIF_NAMES
c = OpenPGPCard().connect()
print(UIF_NAMES.get(c.read_touch_policy(), '?'))
c.close()
" 2>/dev/null || true)"
        if [[ -n "$touch_now" ]]; then
            ok "Touch policy: $touch_now"
            if [[ -n "$WIZARD" && -t 0 && -z "${TOUCH_ASKED:-}" ]]; then
                say "How often the card demands a physical touch to sign:"
                say "  cached = one touch covers ~15 s of signatures (default)"
                say "  on     = a touch for EVERY transaction (strictest)"
                say "  off    = no touch at all (long unattended batches; PIN still required)"
                read -r -p "    Change it? (off/on/cached, Enter = keep '$touch_now'): " t
                case "$t" in
                    off|on|cached) .venv/bin/python scripts/card_info.py --set-touch "$t" || warn "Touch policy not changed" ;;
                    "") : ;;
                    *) warn "Unknown value '$t' — keeping '$touch_now'" ;;
                esac
            fi
        fi
    fi

elif [[ "$PROVIDER" == "file" ]]; then
    ok "Signing mode: software key from a file"
    if [[ -n "$WIZARD" ]]; then
        cur="$(get_env PRIVATE_KEY_FILE)"; cur="${cur:-secrets/tron_private_key}"
        read -r -p "    Path to the key file (hex, one line) [$cur]: " p
        set_env PRIVATE_KEY_FILE "${p:-$cur}"
    fi
    KF="$(get_env PRIVATE_KEY_FILE)"
    if [[ -n "$KF" && -f "$KF" ]]; then
        ADDR="$(.venv/bin/python -c "
from app.keygen import from_private_hex, address_of
print(address_of(from_private_hex(open('$KF').read())))
" 2>/dev/null || true)"
        if [[ -n "$ADDR" ]]; then
            ok "Key file OK — wallet: $ADDR"
            [[ "$(stat -f %Lp "$KF" 2>/dev/null || stat -c %a "$KF")" == "600" ]] || warn "Tighten permissions: chmod 600 $KF"
        else
            fail "The file at $KF is not a valid hex private key"
            FATAL=1
        fi
    else
        warn "No key file at ${KF:-<unset>} yet"
        say "Put the wallet's private key there (hex, one line), chmod 600 it."
        say "Preview what a seed/hex derives to (writes nothing): ./payouts wallet --dry-run"
        TODO+=("Create the key file at ${KF:-secrets/tron_private_key} (chmod 600)")
    fi

else
    ok "Signing mode: software key from 1Password"
    ensure_tool op --cask 1password-cli
    if [[ ! -d "/Applications/1Password.app" && ! -d "$HOME/Applications/1Password.app" ]]; then
        warn "The 1Password desktop app is not installed"
        if [[ -t 0 ]]; then
            read -r -p "    Install it now (brew install --cask 1password)? [y/N] " a
            if [[ "$a" =~ ^[Yy] ]]; then
                brew install --cask 1password && ok "1Password app installed" \
                    || { fail "1Password install failed"; FATAL=1; }
            else
                TODO+=("Install the 1Password app and sign in to your account")
            fi
        else
            TODO+=("Install the 1Password app and sign in to your account")
        fi
    fi
    if command -v op &>/dev/null; then
        while ! op whoami &>/dev/null; do
            warn "The op CLI has no active session"
            say "In the 1Password app: Settings -> Developer -> enable"
            say "'Integrate with 1Password CLI', and unlock the app."
            if [[ -t 0 ]]; then
                read -r -p "    Press Enter to re-check (or type skip): " a
                [[ "$a" == "skip" ]] && { TODO+=("Enable the 1Password CLI integration, then re-run ./payouts setup"); break; }
            else
                TODO+=("Enable the 1Password CLI integration (app -> Settings -> Developer), then re-run ./payouts setup")
                break
            fi
        done
        if op whoami &>/dev/null; then
            ok "1Password CLI session active"
            if [[ -n "$WIZARD" ]]; then
                cur="$(get_env OP_VAULT)"; cur="${cur:-Treasury}"
                read -r -p "    Vault that holds (or will hold) the wallet [$cur]: " v
                [[ -n "$v" ]] && set_env OP_VAULT "$v"
            fi
            OP_VAULT_VAL="$(get_env OP_VAULT)"; OP_VAULT_VAL="${OP_VAULT_VAL:-Treasury}"
            OP_ITEM_VAL="$(get_env OP_ITEM)"
            if [[ -n "$OP_ITEM_VAL" ]] && ADDR_LINE="$(op item get "$OP_ITEM_VAL" --vault "$OP_VAULT_VAL" --fields label=username 2>/dev/null)"; then
                ok "Wallet item \"$OP_ITEM_VAL\" found — address ${ADDR_LINE//\"/}"
            else
                warn "No wallet item \"${OP_ITEM_VAL:-<unset>}\" in vault \"$OP_VAULT_VAL\" yet"
                say "Create a new wallet or import yours (hex / seed phrase) —"
                say "it writes the item and .env for you:  ./payouts wallet --update-env"
                TODO+=("Create/import the wallet: ./payouts wallet --update-env")
            fi
        fi
    fi
fi

# ═══ 2. Network (which chain) ═════════════════════════════════════════════════
step "TRON network"
if [[ -n "$WIZARD" ]]; then
    say "  1) mainnet — real money (default)"
    say "  2) nile    — free testnet: try the whole flow without risk"
    cur="$(get_env TRON_NETWORK)"; [[ "$cur" == "nile" ]] && def=2 || def=1
    read -r -p "    Choice [$def]: " c; c="${c:-$def}"
    if [[ "$c" == "2" ]]; then
        set_env TRON_NETWORK nile
        set_env USDT_CONTRACT TXLAQ63Xg1NAzckPwKHvzw7CSEmLMEqcdj
        say "(nile USDT contract set automatically; free coins: nileex.io faucet)"
    else
        set_env TRON_NETWORK mainnet
        set_env USDT_CONTRACT TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t
    fi
fi
ok "Network: $(get_env TRON_NETWORK)"

# ═══ 3. API token ═════════════════════════════════════════════════════════════
step "API access token"
current_token="$(get_env AUTH_TOKEN)"
if [[ -z "$current_token" ]]; then
    say "Every caller must send this token in the X-API-Key header —"
    say "it is the only gate in front of the money API."
    pasted=""
    if [[ -t 0 ]]; then
        read -r -p "    Paste an existing token (Enter = generate a strong one): " pasted
    fi
    if [[ -n "$pasted" ]]; then
        set_env AUTH_TOKEN "$pasted"
        ok "Token saved (AUTH_TOKEN)"
    else
        new_token="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null || openssl rand -hex 32)"
        set_env AUTH_TOKEN "$new_token"
        ok "Token generated — copy it from .env (AUTH_TOKEN) into your caller"
    fi
else
    ok "Token set (AUTH_TOKEN)"
fi

# ═══ 4. TronGrid ══════════════════════════════════════════════════════════════
step "TronGrid API key"
if [[ -n "$WIZARD" && -z "$(get_env TRONGRID_API_KEY)" ]]; then
    say "TronGrid is the gateway this service uses to talk to the TRON network."
    say "It works without a key, but with harsh rate limits. A free key fixes"
    say "that: trongrid.io -> sign up -> API keys."
    read -r -p "    TronGrid API key (Enter = skip for now): " k
    [[ -n "$k" ]] && set_env TRONGRID_API_KEY "$k"
fi
if [[ -n "$(get_env TRONGRID_API_KEY)" ]]; then
    ok "TronGrid key set"
else
    warn "No TronGrid key — expect rate-limit errors under load (free key: trongrid.io)"
fi

# ═══ 5. Exposure ══════════════════════════════════════════════════════════════
step "API exposure — who can reach the service"
if [[ -n "$WIZARD" ]]; then
    say "  1) This machine only (127.0.0.1) — callers run locally (default)"
    say "  2) Public URL via an ngrok tunnel — for cloud callers (n8n.cloud, Zapier)"
    say "  3) Local network (0.0.0.0) — other machines on your LAN call it directly"
    cur="$(get_env TUNNEL)"
    if [[ "$cur" == "ngrok" ]]; then def=2; elif [[ "$(get_env SERVER_HOST)" == "0.0.0.0" ]]; then def=3; else def=1; fi
    read -r -p "    Choice [$def]: " c; c="${c:-$def}"
    case "$c" in
        2) set_env TUNNEL ngrok; set_env SERVER_HOST 127.0.0.1 ;;
        3) set_env TUNNEL off; set_env SERVER_HOST 0.0.0.0
           warn "LAN mode: anyone on your network can call the API — the token is the only gate" ;;
        *) set_env TUNNEL off; set_env SERVER_HOST 127.0.0.1 ;;
    esac
    cur="$(get_env SERVER_PORT)"; cur="${cur:-8000}"
    read -r -p "    API port [$cur]: " p
    [[ -n "$p" ]] && set_env SERVER_PORT "$p"
fi
TUNNEL_VAL="$(get_env TUNNEL)"; TUNNEL_VAL="${TUNNEL_VAL:-off}"
if [[ "$TUNNEL_VAL" == "ngrok" ]]; then
    ok "Exposure: public URL via ngrok"
    ensure_tool ngrok --cask ngrok
    if command -v ngrok &>/dev/null; then
        if ngrok config check &>/dev/null; then
            ok "ngrok authtoken configured"
        else
            warn "ngrok has no authtoken yet"
            say "1. Get one (free): https://dashboard.ngrok.com/get-started/your-authtoken"
            say "2. Run: ngrok config add-authtoken <token>"
            TODO+=("Configure ngrok: ngrok config add-authtoken <token>")
        fi
        if [[ -n "$WIZARD" && -z "$(get_env NGROK_DOMAIN)" ]]; then
            say "A static domain keeps the public URL stable across restarts"
            say "(free at dashboard.ngrok.com/domains). Without one, every start"
            say "gets a random URL and your caller must be updated each time."
            read -r -p "    Static ngrok domain (Enter = random URL each run): " d
            [[ -n "$d" ]] && set_env NGROK_DOMAIN "$d"
        fi
        [[ -n "$(get_env NGROK_DOMAIN)" ]] && ok "Static domain: $(get_env NGROK_DOMAIN)" \
                                            || ok "Domain: random per run"
    fi
else
    host="$(get_env SERVER_HOST)"; host="${host:-127.0.0.1}"
    if [[ "$host" == "0.0.0.0" ]]; then
        ok "Exposure: LAN (0.0.0.0) — no tunnel"
    else
        ok "Exposure: localhost only — no tunnel"
    fi
fi

# ═══ 6. Post-start webhook (advanced) ════════════════════════════════════════
step "Post-start webhook (advanced, optional)"
if [[ -n "$WIZARD" && -z "$(get_env SETTLEMENT_WEBHOOK_URL)" ]]; then
    say "When the service is up and ready, it can GET one URL to kick off"
    say "your payout flow — e.g. an n8n/Zapier webhook that starts sending"
    say "requests to this API. Most setups don't need this."
    read -r -p "    Webhook URL (Enter = skip): " w
    [[ -n "$w" ]] && set_env SETTLEMENT_WEBHOOK_URL "$w"
fi
if [[ -n "$(get_env SETTLEMENT_WEBHOOK_URL)" ]]; then
    ok "Webhook: $(get_env SETTLEMENT_WEBHOOK_URL)"
    ensure_tool cloudflared cloudflared
    say "(if the webhook is behind Cloudflare Access, auth happens via cloudflared)"
else
    ok "Webhook: off"
fi

# ── Data directory ───────────────────────────────────────────────────────────
step "Data directory"
mkdir -p data && ok "data/ present (audit log, idempotency DB)"

# ── Summary ──────────────────────────────────────────────────────────────────
echo
echo "════════════════════════════════════════════════════════════════"
echo "  Signing:  $SIGNER_MODE$([[ "$SIGNER_MODE" == "local" ]] && echo " ($PROVIDER)")"
echo "  Network:  $(get_env TRON_NETWORK)"
port_now="$(get_env SERVER_PORT)"; port_now="${port_now:-8000}"
host_now="$(get_env SERVER_HOST)"; host_now="${host_now:-127.0.0.1}"
echo "  Exposure: $([[ "$TUNNEL_VAL" == "ngrok" ]] && echo "ngrok tunnel -> port $port_now" || echo "$host_now:$port_now")"
echo "  Webhook:  $([[ -n "$(get_env SETTLEMENT_WEBHOOK_URL)" ]] && echo on || echo off)"
echo "════════════════════════════════════════════════════════════════"
if [[ "$FATAL" -ne 0 ]]; then
    fail "There are unfixed problems — see the output above"
fi
if [[ ${#TODO[@]} -gt 0 ]]; then
    echo "Left to do by hand:"
    for item in "${TODO[@]}"; do
        echo "  • $item"
    done
    echo
    echo "Then run ./payouts setup again to verify."
    exit 1
fi
[[ "$FATAL" -ne 0 ]] && exit 1
ok "All set — run: ./payouts run"
