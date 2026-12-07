# One image for gateway, checker, mock_llm and loadgen (D-066); the compose
# command selects the service. Base images pinned by tag and digest (D-081),
# digests looked up 2026-11-26; checked again when pulled on the server.
FROM ghcr.io/astral-sh/uv:0.11.28@sha256:0f36cb9361a3346885ca3677e3767016687b5a170c1a6b88465ec14aefec90aa AS uv

FROM python:3.12.16-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

# stress-ng for fault F4 (D-067); procps for pkill and ps; iproute2 for the v0.2
# tc sidecar (G11, D-177; the services never run tc themselves).
RUN apt-get update \
    && apt-get install -y --no-install-recommends stress-ng procps iproute2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
COPY docs/README.md ./docs/README.md
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY data ./data
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 --no-create-home app
USER app
