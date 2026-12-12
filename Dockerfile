# ---- Stage 1: Builder ----
FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    libffi-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies first for better layer caching
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy source code
COPY src/ ./

# ---- Stage 2: Runtime ----
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:$PATH"

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app /app

# Clean up existing /app/recordings if it exists, then symlink to the volume mount
RUN if [ -d "/app/recordings" ]; then \
      rm -rf /app/recordings && \
      echo "Removed existing /app/recordings directory"; \
    fi

RUN mkdir -p /recordings && chmod 777 /recordings

RUN ln -s /recordings /app/recordings

# Set environment defaults
ENV TIKTOK_USER=""
ENV TIKTOK_COOKIE=""
ENV TIKTOK_DC=""
ENV INTERVAL=""
ENV MODE="automatic"
ENV CONFIG_DIR=""
ENV WAF_BACKOFF_FIRST=""
ENV WAF_BACKOFF_RETRY=""

VOLUME /recordings

RUN chmod +x /app/entrypoint.sh

ENTRYPOINT ["/app/entrypoint.sh"]