FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS python-base

FROM python-base AS build
COPY --from=uv /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src

FROM build AS runtime-dependencies
RUN uv sync --locked --no-default-groups --no-editable

FROM python-base AS runtime
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=runtime-dependencies /app/.venv ./.venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY tools/enable_dev_worker.py ./tools/enable_dev_worker.py
USER 65532:65532

FROM build AS verify
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN uv sync --locked --no-editable --group contracts --group integration
COPY alembic.ini AGENTS.md README.md ./
COPY migrations ./migrations
COPY docs ./docs
COPY tools/check_contracts.py tools/enable_dev_worker.py tools/run_integration.py ./tools/
COPY tests ./tests
USER 65532:65532
