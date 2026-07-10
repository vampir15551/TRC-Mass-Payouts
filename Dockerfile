# TRC-Mass-Payouts — Linux server deployment, SIGNER=local only.
#
# YubiKey signing is not available inside this container by default:
# pyscard is skipped on Linux (no wheels) and the card would need
# USB/pcscd passthrough. For hardware signing run the service on the
# host. See README "Docker" for the full picture.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

# Dependency layer first — cached until pyproject/lock change.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev

COPY app ./app

# Server-mode defaults: bind all interfaces (publish the port to
# 127.0.0.1 or put a reverse proxy in front), never auto-shutdown,
# durable state under the /app/data volume.
ENV PATH="/app/.venv/bin:$PATH" \
    SERVER_HOST=0.0.0.0 \
    SHUTDOWN_TIMEOUT=0 \
    AUDIT_LOG_FILE=data/audit.log \
    IDEMPOTENCY_DB_PATH=data/idempotency.db

RUN useradd --create-home payouts \
    && mkdir -p /app/data \
    && chown -R payouts:payouts /app/data
USER payouts
VOLUME /app/data

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/live', timeout=3)"

CMD ["python", "-m", "app"]
