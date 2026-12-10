# Backend API image. Build context: repository root.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /srv/api

# Dependencies first (cached layer), exactly as pinned in uv.lock.
COPY services/api/pyproject.toml services/api/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY services/api/ ./
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 --no-create-home app \
    && mkdir -p /data/blobs /data/models \
    && chown app:app /data/blobs /data/models && chmod 0700 /data/blobs /data/models
USER app

# The app user has no home directory. Hugging Face downloads (embedding and transcription
# models) keep their cache, locks and logs under HF_HOME, on the writable model volume.
ENV PATH="/opt/venv/bin:$PATH" \
    HF_HOME=/data/models/huggingface
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
