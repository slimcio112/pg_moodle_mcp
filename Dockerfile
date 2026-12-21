FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app

# Create non-root user and persistent state directory
RUN useradd --create-home --shell /usr/sbin/nologin mcp \
    && mkdir -p /data \
    && chown -R mcp:mcp /app /data

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN uv sync --no-dev

ENV PATH="/app/.venv/bin:$PATH" \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_PATH=/mcp \
    PG_MOODLE_STATE_FILE=/data/state.json

USER mcp

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["pg-moodle-mcp", "serve", "--transport", "http", "--stateless"]
