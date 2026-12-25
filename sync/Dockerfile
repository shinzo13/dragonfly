FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-editable


FROM python:3.12-slim-bookworm

RUN useradd --system --uid 10001 --no-create-home ffsync \
    && mkdir /data /plugins \
    && chown ffsync:ffsync /data \
    && chmod 700 /data

COPY --from=build /app/.venv /app/.venv

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    FFSYNC_HOST=0.0.0.0 \
    FFSYNC_PORT=38091 \
    FFSYNC_PLUGINS=/plugins \
    FFSYNC_DATA=/data \
    FIREFLY_TOKEN_FILE=/run/secrets/firefly_token

USER ffsync
VOLUME /data
EXPOSE 38091

CMD ["ffsync"]
