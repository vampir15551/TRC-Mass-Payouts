#!/usr/bin/env bash
# Check and install everything the service needs on this machine (macOS).
#
# Run when moving to a new computer (or whenever in doubt):
#   ./payouts setup
#
# What it does:
#   - checks Homebrew (offers to install it; asks for an admin password)
#   - installs uv and builds .venv from uv.lock (uv fetches Python itself)
#   - creates .env from .env.example and fills it interactively
#   - installs/checks only the integrations your .env actually uses:
#       1Password CLI (op)  — only for SIGNER=local
#       cloudflared         — only if SETTLEMENT_WEBHOOK_URL is set
#       ngrok               — only if NGROK_DOMAIN is set (or already installed)
#   - probes the YubiKey when SIGNER=yubikey
#   - creates data/
#
# Idempotent — run it as many times as you like.
set -u

cd "$(dirname "$0")/.."

GREEN=$'\033[32m'; RED=$'\033[31m'; YELLOW=$'\033[33m'; RESET=$'\033[0m'
ok()   { echo "${GREEN}  ✓ $*${RESET}"; }
warn() { echo "${YELLOW}  ! $*${RESET}"; }
fail() { echo "${RED}  ✗ $*${RESET}"; }
step() { echo; echo "── $* ──"; }

TODO=()   # what's left to do by hand
FATAL=0   # what we could not fix automatically

# ── Homebrew ─────────────────────────────────────────────────────────────────
step "Homebrew"
# brew may not be on PATH on a fresh machine — try the standard locations.
if ! command -v brew &>/dev/null; then
    for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
        if [[ -x "$b" ]]; then
            eval "$("$b" shellenv)"
            break
        fi
    done
fi
if command -v brew &>/dev/null; then
    ok "Homebrew: $(brew --version | head -n1)"
else
    fail "Homebrew is not installed"
    echo "    Needed to install uv/op/cloudflared/ngrok. Install now?"
    echo "    (official script, asks for your admin password)"
    read -r -p "    Install Homebrew? [y/N] " answer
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
        fail "Cannot continue without Homebrew"
        echo "    Install it manually (https://brew.sh) and re-run setup"
        exit 1
    fi
fi

# ensure_tool <command> <brew args...>
ensure_tool() {
    local cmd="$1"; shift
    if command -v "$cmd" &>/dev/null; then
        ok "$cmd installed ($(command -v "$cmd"))"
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
# uv finds/downloads the Python from .python-version and builds .venv
# strictly from uv.lock (dependencies are declared in pyproject.toml).
step "Python environment (uv)"
ensure_tool uv uv
if command -v uv &>/dev/null; then
    echo "    Building .venv from uv.lock (uv sync)..."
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

# ── .env ─────────────────────────────────────────────────────────────────────
step "Configuration (.env)"
FRESH_ENV=""
if [[ ! -f .env ]]; then
    cp .env.example .env
    chmod 600 .env
    FRESH_ENV=1
    ok "Created .env from .env.example"
fi

get_env() {  # get_env KEY -> value without quotes / inline comment
    grep -E "^$1=" .env | head -n1 | cut -d= -f2- \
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

# AUTH_TOKEN: paste an existing one (from your automation) or generate.
current_token="$(get_env AUTH_TOKEN)"
if [[ -z "$current_token" ]]; then
    pasted=""
    if [[ -t 0 ]]; then
        echo "    AUTH_TOKEN — the API key your automation sends as X-API-Key."
        read -r -p "    Paste an existing token (Enter = generate a new one): " pasted
    fi
    if [[ -n "$pasted" ]]; then
        set_env AUTH_TOKEN "$pasted"
        ok "AUTH_TOKEN saved"
    else
        new_token="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null || openssl rand -hex 32)"
        set_env AUTH_TOKEN "$new_token"
        ok "Generated AUTH_TOKEN — configure the same value in your caller (it's in .env)"
    fi
else
    ok "AUTH_TOKEN set"
fi

# Remaining fields. On a fresh .env ask everything; on re-runs only the
# empty ones. Enter keeps the value shown in brackets.
prompt_env() {  # prompt_env KEY "description" [required]
    local key="$1" desc="$2" required="${3:-}" cur val=""
    cur="$(get_env "$key")"
    if [[ -t 0 && ( -n "$FRESH_ENV" || -z "$cur" ) ]]; then
        read -r -p "    $key — $desc [${cur:-empty}]: " val
    fi
    if [[ -n "$val" ]]; then
        set_env "$key" "$val"
        ok "$key saved"
    elif [[ -n "$cur" ]]; then
        ok "$key set"
    elif [[ -n "$required" ]]; then
        warn "$key is empty in .env"
        TODO+=("Fill $key in .env")
    else
        ok "$key left empty"
    fi
}
[[ -t 0 && -n "$FRESH_ENV" ]] && echo "    Let's fill .env (Enter keeps the value in brackets):"
prompt_env TRONGRID_API_KEY "API key from trongrid.io; strongly recommended (rate limits)" required
prompt_env NGROK_DOMAIN "static ngrok domain to expose the API (optional, Enter to skip)"
prompt_env SETTLEMENT_WEBHOOK_URL "webhook to GET once the service is up (optional)"

SIGNER_MODE="$(get_env SIGNER)"; SIGNER_MODE="${SIGNER_MODE:-local}"
if [[ "$SIGNER_MODE" != "yubikey" ]]; then
    prompt_env OP_VAULT "1Password vault holding the wallet key"
    prompt_env OP_ITEM "1Password item (written by ./payouts wallet --update-env)"
fi

# ── 1Password: CLI, session, wallet item (SIGNER=local only) ─────────────────
if [[ "$SIGNER_MODE" != "yubikey" ]]; then
    step "1Password (key source for SIGNER=local)"
    ensure_tool op --cask 1password-cli
    if [[ ! -d "/Applications/1Password.app" && ! -d "$HOME/Applications/1Password.app" ]]; then
        warn "1Password desktop app not found in /Applications"
        TODO+=("Install the 1Password app and sign in")
    fi
    if command -v op &>/dev/null; then
        if op whoami &>/dev/null; then
            ok "1Password CLI session active"
            OP_VAULT_VAL="$(get_env OP_VAULT)"
            OP_ITEM_VAL="$(get_env OP_ITEM)"
            if [[ -n "$OP_ITEM_VAL" ]] && op item get "$OP_ITEM_VAL" --vault "${OP_VAULT_VAL:-Treasury}" --format json &>/dev/null; then
                ok "Item \"$OP_ITEM_VAL\" found in vault \"${OP_VAULT_VAL:-Treasury}\""
            else
                warn "Item \"${OP_ITEM_VAL:-<empty>}\" not found in vault \"${OP_VAULT_VAL:-Treasury}\""
                echo "    Create or import a wallet: ./payouts wallet --update-env"
                TODO+=("Create/import a wallet (./payouts wallet --update-env) or fix OP_VAULT/OP_ITEM in .env")
            fi
        else
            warn "No active 1Password CLI session"
            echo "    1. 1Password app -> Settings -> Developer -> enable 'Integrate with 1Password CLI'"
            echo "    2. Run: eval \$(op signin)"
            TODO+=("Set up 1Password CLI: enable the Developer integration and run: eval \$(op signin)")
        fi
    fi
else
    step "1Password"
    ok "SIGNER=yubikey — 1Password is not required"
fi

# ── Hardware key (YubiKey / OpenPGP) ─────────────────────────────────────────
# pyscard is installed together with the other dependencies (uv sync).
step "Hardware key (YubiKey)"
if [[ "$SIGNER_MODE" == "yubikey" ]]; then
    if .venv/bin/python -c "
from app.openpgp_card import OpenPGPCard
c = OpenPGPCard().connect()
print(c.read_signature_pubkey()[:1].hex())
c.close()
" >/dev/null 2>&1; then
        ok "YubiKey connected, signature key present on the card"
        # Touch policy: how often the card demands a physical touch to sign.
        touch_now="$(.venv/bin/python -c "
from app.openpgp_card import OpenPGPCard, UIF_NAMES
c = OpenPGPCard().connect()
print(UIF_NAMES.get(c.read_touch_policy(), '?'))
c.close()
" 2>/dev/null || true)"
        if [[ -n "$touch_now" ]]; then
            ok "Touch policy: $touch_now"
            if [[ -t 0 ]]; then
                echo "    cached = one touch covers ~15 s of signatures (default)"
                echo "    on     = a touch for EVERY transaction (strictest)"
                echo "    off    = no touch at all (long unattended batches; PIN still required)"
                read -r -p "    Change it? (off/on/cached, Enter = keep): " t
                case "$t" in
                    off|on|cached)
                        .venv/bin/python scripts/card_info.py --set-touch "$t" \
                            || warn "Touch policy not changed" ;;
                    "") : ;;
                    *) warn "Unknown value '$t' — keeping '$touch_now'" ;;
                esac
            fi
        fi
    else
        warn "No provisioned card found (is the YubiKey plugged in?)"
        echo "    Diagnostics:      ./payouts card"
        echo "    Provision cards:  ./payouts provision --count 2"
        TODO+=("Insert a provisioned YubiKey or run ./payouts provision")
    fi
else
    ok "Signing mode: local (key from 1Password). YubiKey not required."
fi

# ── cloudflared (only when the settlement webhook is used) ───────────────────
step "Settlement webhook (cloudflared)"
if [[ -n "$(get_env SETTLEMENT_WEBHOOK_URL)" ]]; then
    ensure_tool cloudflared cloudflared
else
    ok "SETTLEMENT_WEBHOOK_URL empty — webhook disabled, cloudflared not needed"
fi

# ── ngrok (only when a tunnel is wanted) ─────────────────────────────────────
step "Tunnel (ngrok)"
if [[ -n "$(get_env NGROK_DOMAIN)" ]] || command -v ngrok &>/dev/null; then
    ensure_tool ngrok --cask ngrok
    if command -v ngrok &>/dev/null; then
        if ngrok config check &>/dev/null; then
            ok "ngrok configured"
        else
            warn "ngrok has no authtoken"
            echo "    1. Get a token: https://dashboard.ngrok.com/get-started/your-authtoken"
            echo "    2. Run: ngrok config add-authtoken <token>"
            echo "    3. Static domain (for your caller): https://dashboard.ngrok.com/domains -> NGROK_DOMAIN in .env"
            TODO+=("Configure ngrok: ngrok config add-authtoken <token>")
        fi
    fi
else
    ok "NGROK_DOMAIN empty — the API stays on localhost (set it to expose the API)"
fi

# ── data/ ────────────────────────────────────────────────────────────────────
step "Data directory"
mkdir -p data && ok "data/ present (audit.log, idempotency.db)"

# ── Summary ──────────────────────────────────────────────────────────────────
echo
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
if [[ "$FATAL" -ne 0 ]]; then
    exit 1
fi
ok "All set — run: ./payouts run"
