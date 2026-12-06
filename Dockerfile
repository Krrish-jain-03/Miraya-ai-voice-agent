# syntax=docker/dockerfile:1
# LiveKit's uv template (docs: Builds and Dockerfiles), adapted for this project (D-056).
# Secrets are NOT in the image: LiveKit Cloud injects them as environment variables at runtime,
# and LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET are injected by LiveKit Cloud itself.

ARG PYTHON_VERSION=3.12
FROM ghcr.io/astral-sh/uv:python${PYTHON_VERSION}-bookworm-slim AS base

# Unbuffered output, so a crash never swallows its last log lines.
ENV PYTHONUNBUFFERED=1
# Compile to bytecode at build time: a faster cold start.
ENV UV_COMPILE_BYTECODE=1
# Model downloads land inside /app, so the production stage copies them with the code.
ENV HF_HOME=/app/.cache/huggingface
# Each turn's metrics also go to stdout, where `lk agent logs` reads them (numbers only).
ENV METRICS_STDOUT=1

# --- Build stage: dependencies, native extensions, model files ---
FROM base AS build

RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    python3-dev \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Lockfile first, for layer caching. --no-dev: pytest and ruff stay out of production.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

COPY . .

# Silero VAD and the turn-detector weights, downloaded now so the first call never waits.
RUN uv run --no-dev src/agent.py download-files

# --- Production stage: no build tools ---
FROM base

ARG UID=10001
RUN adduser \
    --disabled-password \
    --gecos "" \
    --home "/app" \
    --shell "/sbin/nologin" \
    --uid "${UID}" \
    appuser

WORKDIR /app
COPY --from=build --chown=appuser:appuser /app /app
USER appuser

# Production mode: connects to LiveKit Cloud and waits for jobs, with a shutdown drain.
CMD ["uv", "run", "--no-dev", "src/agent.py", "start"]
