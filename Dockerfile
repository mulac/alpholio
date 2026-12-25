# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.8.22@sha256:9874eb7afe5ca16c363fe80b294fe700e460df29a55532bbfea234a0f12eddb1 AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS builder
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_DEV=1
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY alpholio ./alpholio
COPY main.py ./

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
RUN groupadd --gid 1000 alpholio \
    && useradd --uid 1000 --gid 1000 --home-dir /home/alpholio --create-home alpholio \
    && mkdir -p /data \
    && chown alpholio:alpholio /data
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/alpholio /app/alpholio
COPY --from=builder /app/main.py /app/main.py
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOME=/tmp \
    DB=/data/alpholio.sqlite \
    MONZO_TOKEN_FILE=/data/monzo.json \
    ALPHOLIO_HOST=0.0.0.0 \
    ALPHOLIO_PORT=8080
USER 1000:1000
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"]
CMD ["python", "main.py", "serve"]
