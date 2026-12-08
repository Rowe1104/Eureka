FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM postgres:16.16-bookworm@sha256:cd0e9518bda5f2ea667ff84d22795d089720c883f288e215d97ce57437e8ef37 AS pg-client
# Match the supported server major. Keep the private recovery toolchain out of the API image.
RUN mkdir -p /client/bin /client/lib && \
    cp /usr/lib/postgresql/16/bin/pg_dump /usr/lib/postgresql/16/bin/psql /client/bin/ && \
    ldd /client/bin/* | awk '/=> \// {print $3}' | sort -u | xargs -I{} cp -L {} /client/lib/

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS python-base

FROM python-base AS source
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src

FROM source AS build
COPY --from=uv /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy

FROM build AS runtime-dependencies
RUN uv sync --locked --no-default-groups --no-editable

FROM python-base AS runtime
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=runtime-dependencies /app/.venv ./.venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY tools/enable_dev_worker.py ./tools/enable_dev_worker.py
COPY docs/standards/contracts/openapi.yaml ./arp-openapi.yaml
RUN install -d -o 65532 -g 65532 -m 0700 /run/eureka-private /run/eureka-study && \
    install -d -o 65532 -g 65532 -m 0755 /run/eureka-trust && \
    touch /run/eureka-private/.volume /run/eureka-study/.volume /run/eureka-trust/.volume
USER 65532:65532

FROM runtime AS disaster-recovery
COPY --from=pg-client /client /opt/eureka-pg

FROM build AS verify-dependencies
RUN uv sync --locked --no-editable --group contracts --group integration

# Both the document check and verify see exactly these repository files.
FROM source AS verify-files
COPY alembic.ini AGENTS.md README.md ./
COPY migrations ./migrations
COPY docs ./docs
COPY tools/change_impact.py tools/check_doc_links.py tools/check_contracts.py tools/ci_groups.py tools/compose_lanes.py tools/enable_dev_worker.py tools/measure_pg_locks.py tools/quality_gate.py tools/run_integration.py tools/serve_arp_fixture.py ./tools/
COPY tests ./tests
COPY tools/examples/item132-c2-approval.example.json ./tools/examples/
COPY tools/probe_codex_request_bound.py tools/run_agenda_turn.py tools/read_agenda_turn.py tools/orca_c1_client.py tools/run_orca_c1.py tools/run_sort_study.py ./tools/

FROM verify-files AS verify
COPY --from=uv /uv /bin/uv
COPY --from=verify-dependencies /app/.venv ./.venv
COPY --from=pg-client /client /opt/eureka-pg
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
USER 65532:65532
