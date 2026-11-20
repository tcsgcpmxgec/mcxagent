# syntax=docker/dockerfile:1
# ==============================================================================
# Stage 1: Dependency Builder
# ==============================================================================
FROM python:3.11-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    git \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt

# ==============================================================================
# Stage 2: Production Cloud Run Runtime (asia-south1 / Mumbai)
# ==============================================================================
FROM python:3.11-slim-bookworm AS runtime

LABEL org.opencontainers.image.source="https://github.com/tcsgcpmxgec/mcxagent.git" \
      org.opencontainers.image.description="MCX Crude Oil Quantitative Engine & Gemini 2.5 Flash AI Council" \
      com.google.cloud.run.region="asia-south1" \
      com.google.cloud.run.cpu-throttling="false" \
      com.google.cloud.run.min-instances="1"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_HOME="/app" \
    PORT=8080 \
    GCP_REGION="asia-south1" \
    APP_ENV="production"

WORKDIR ${APP_HOME}

# Create dedicated non-root user and group for secure Cloud Run execution
RUN groupadd --gid 10001 appgroup && \
    useradd --uid 10001 --gid appgroup --shell /sbin/nologin --no-create-home appuser

# Copy pre-built virtual environment from builder stage
COPY --from=builder /opt/venv /opt/venv

# Copy application source with non-root ownership
COPY --chown=appuser:appgroup cmv/ ./cmv/
COPY --chown=appuser:appgroup ver/ ./ver/
COPY --chown=appuser:appgroup ai/ ./ai/
COPY --chown=appuser:appgroup ctb/ ./ctb/
COPY --chown=appuser:appgroup rulebooks/ ./rulebooks/
COPY --chown=appuser:appgroup core/ ./core/
COPY --chown=appuser:appgroup daemon/ ./daemon/
COPY --chown=appuser:appgroup engine/ ./engine/
COPY --chown=appuser:appgroup services/ ./services/
COPY --chown=appuser:appgroup scripts/ ./scripts/
COPY --chown=appuser:appgroup research/ ./research/
COPY --chown=appuser:appgroup templates/ ./templates/
COPY --chown=appuser:appgroup tests/ ./tests/
COPY --chown=appuser:appgroup data/ ./data/
COPY --chown=appuser:appgroup broker_executor.py ./broker_executor.py
COPY --chown=appuser:appgroup data_feed.py ./data_feed.py
COPY --chown=appuser:appgroup engine_runner.py ./engine_runner.py
COPY --chown=appuser:appgroup telegram_webhook.py ./telegram_webhook.py
COPY --chown=appuser:appgroup main.py ./main.py

USER appuser:appgroup

EXPOSE 8080

# Execute FastAPI via Uvicorn bound to port 8080 (Cloud Run Always-On CPU / --min-instances=1)
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --loop uvloop --http httptools --no-access-log"]
