FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev && rm -rf /root/.cache/uv

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data /config \
    && chown -R appuser:appuser /app /data /config
USER appuser

VOLUME ["/data", "/config"]
EXPOSE 8888

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8888/health', timeout=4)" || exit 1

CMD ["ibk", "--config", "/config/config.toml"]
