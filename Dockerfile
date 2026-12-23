# ==========================================================
# FILE: Dockerfile   PURPOSE: Multi-stage container image for api, worker, cli, mcp
# PART OF FLOW: Phase 1 (one-command docker compose deployment)
# ==========================================================

FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

# Install build essentials only in builder stage to keep final image small
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md* ./
COPY src ./src
RUN pip install --upgrade pip && pip wheel --wheel-dir /wheels -e ".[dashboard]" || pip wheel --wheel-dir /wheels .

# ---- Runtime stage (non-root user for security) ----
FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/home/agentproof/.local/bin:$PATH"

WORKDIR /app

# Runtime libs for psycopg2 + curl for container healthchecks
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash agentproof

COPY pyproject.toml ./
COPY src ./src
COPY config ./config
COPY alembic.ini ./
COPY alembic ./alembic
COPY scripts ./scripts
COPY docs ./docs

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir . \
    && chown -R agentproof:agentproof /app

# [SECURITY] Never run production API/workers as root
USER agentproof

EXPOSE 8000

CMD ["uvicorn", "agentproof.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
