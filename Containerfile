FROM ghcr.io/astral-sh/uv:python3.13-alpine

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY web ./web
RUN uv sync --frozen --no-dev

ENV DATA_DIR=/data \
    PATH="/app/.venv/bin:$PATH"
VOLUME /data
EXPOSE 8480

CMD ["python", "-m", "thread_dashboard.main"]
