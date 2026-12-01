# Nexora: agent server + simulated company + static site in one container.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PORT=8080 NEXORA_PUBLIC=1 HEADLESS=true \
    REQUIRE_WRITE_APPROVAL=1 AUTO_APPROVE=0 \
    NEXORA_RUNS_DIR=/tmp/nexora-runs TRACE_DIR=/tmp/nexora-traces WORKSPACE_DIR=/tmp/nexora-workspace

COPY --from=ghcr.io/astral-sh/uv:0.11.8 /uv /usr/local/bin/uv
WORKDIR /app

# Dependencies first for layer caching.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra providers --no-install-project

# Chromium for the browser tool, with its system libraries.
RUN uv run playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

COPY agent ./agent
COPY mock_app ./mock_app
COPY server ./server
COPY prompts ./prompts
COPY evals ./evals
COPY web ./web
RUN uv sync --frozen --no-dev --extra providers

RUN useradd --create-home nexora && chown -R nexora /app
USER nexora
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz')"
CMD ["sh", "-c", "uv run --no-sync uvicorn server.app:app --host 0.0.0.0 --port ${PORT}"]
