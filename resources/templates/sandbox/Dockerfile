FROM ghcr.io/astral-sh/uv:0.7 AS uv-bin

FROM node:22-bookworm-slim AS node-builder

ARG NPM_REGISTRY=""

WORKDIR /opt/node-pkgs
RUN if [ -n "$NPM_REGISTRY" ]; then \
        npm install --no-audit --no-fund --registry="$NPM_REGISTRY" pptxgenjs@^3.12.0 sharp@^0.33.5; \
    else \
        npm install --no-audit --no-fund pptxgenjs@^3.12.0 sharp@^0.33.5; \
    fi

# ── Shared OS-only runtime base stages (no /opt/analytics-venv duplication) ──
FROM nvcr.io/nvidia/base/ubuntu:24.04 AS slim-base

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/analytics-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && if ! id -u sandbox >/dev/null 2>&1; then \
        groupadd --system sandbox && useradd --system --gid sandbox --create-home --home-dir /sandbox sandbox; \
    fi \
    && mkdir -p /sandbox/data /sandbox/outputs /sandbox/workspace \
    && chown -R sandbox:sandbox /sandbox

FROM slim-base AS analytics-base

ENV MPLBACKEND=Agg

RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

FROM analytics-base AS office-base

ENV PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/pw-browsers \
    NODE_PATH=/usr/local/lib/node_modules

RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-impress \
        poppler-utils \
        fonts-noto-cjk \
        fonts-dejavu-core \
        fonts-liberation \
        libatomic1 \
        libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -f

# ── Tier 1: slim ──────────────────────────────────────────────────────────
FROM nvcr.io/nvidia/base/ubuntu:24.04 AS slim-builder

ARG UV_DEFAULT_INDEX=""

ENV DEBIAN_FRONTEND=noninteractive \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 \
        python3.12-venv \
        ca-certificates \
        build-essential \
        libxml2-dev \
        libxslt1-dev \
        zlib1g-dev \
        libjpeg-dev \
        libfreetype6-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv-bin /uv /usr/local/bin/uv

RUN uv venv --python /usr/bin/python3.12 /opt/analytics-venv && \
    UV_INDEX_FLAG=""; \
    if [ -n "$UV_DEFAULT_INDEX" ]; then UV_INDEX_FLAG="--default-index $UV_DEFAULT_INDEX"; fi; \
    uv pip install --python /opt/analytics-venv/bin/python --no-cache $UV_INDEX_FLAG \
        httpx \
        requests \
        tenacity \
        beautifulsoup4 \
        lxml \
        orjson \
        python-dateutil \
        charset-normalizer \
        openpyxl \
        tabulate \
        pyyaml \
        pydantic && \
    uv pip freeze --python /opt/analytics-venv/bin/python > /opt/analytics-venv/PACKAGES.txt && \
    chmod -R a+rX /opt/analytics-venv

FROM slim-base AS slim

COPY --from=slim-builder /opt/analytics-venv /opt/analytics-venv

WORKDIR /sandbox
USER sandbox

# ── Tier 2: analytics (default :latest) ───────────────────────────────────
FROM slim-builder AS analytics-builder

ARG UV_DEFAULT_INDEX=""

RUN UV_INDEX_FLAG=""; \
    if [ -n "$UV_DEFAULT_INDEX" ]; then UV_INDEX_FLAG="--default-index $UV_DEFAULT_INDEX"; fi; \
    uv pip install --python /opt/analytics-venv/bin/python --no-cache $UV_INDEX_FLAG \
        duckdb \
        pyarrow \
        pandas \
        numpy \
        matplotlib \
        pillow \
        scipy && \
    uv pip freeze --python /opt/analytics-venv/bin/python > /opt/analytics-venv/PACKAGES.txt && \
    chmod -R a+rX /opt/analytics-venv

FROM analytics-base AS analytics

COPY --from=analytics-builder /opt/analytics-venv /opt/analytics-venv

WORKDIR /sandbox
USER sandbox

# ── Tier 3: office (analytics + Node 22 + PptxGenJS + Playwright + LO) ───
FROM analytics-builder AS office-builder

ARG UV_DEFAULT_INDEX=""

ENV PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/pw-browsers

RUN apt-get update && apt-get install -y --no-install-recommends \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/* && \
    UV_INDEX_FLAG=""; \
    if [ -n "$UV_DEFAULT_INDEX" ]; then UV_INDEX_FLAG="--default-index $UV_DEFAULT_INDEX"; fi; \
    uv pip install --python /opt/analytics-venv/bin/python --no-cache $UV_INDEX_FLAG \
        python-pptx \
        playwright \
        markitdown \
        pdfplumber && \
    uv pip freeze --python /opt/analytics-venv/bin/python > /opt/analytics-venv/PACKAGES.txt && \
    /opt/analytics-venv/bin/python -c 'import pathlib, sysconfig; p = pathlib.Path(sysconfig.get_path("purelib")); code = "import os\nos.environ.setdefault(\"PLAYWRIGHT_BROWSERS_PATH\", \"/usr/local/share/pw-browsers\")\nos.environ.setdefault(\"NODE_PATH\", \"/usr/local/lib/node_modules\")\n"; (p / "sitecustomize.py").write_text(code, encoding="utf-8"); (p / "_agno_sandbox_env.pth").write_text("import os; os.environ.setdefault(\"PLAYWRIGHT_BROWSERS_PATH\", \"/usr/local/share/pw-browsers\"); os.environ.setdefault(\"NODE_PATH\", \"/usr/local/lib/node_modules\")\n", encoding="utf-8")' && \
    mkdir -p /usr/local/share/pw-browsers && \
    /opt/analytics-venv/bin/playwright install chromium-headless-shell && \
    chmod -R a+rX /opt/analytics-venv /usr/local/share/pw-browsers && \
    find /usr/local/share/pw-browsers -name 'chrome-headless-shell' -exec chmod a+rx {} +

FROM office-base AS office

COPY --from=office-builder /opt/analytics-venv /opt/analytics-venv
COPY --from=office-builder /usr/local/share/pw-browsers /usr/local/share/pw-browsers
COPY --from=node-builder /usr/local/bin/node /usr/local/bin/node-bin
COPY --from=node-builder /opt/node-pkgs/node_modules /usr/local/lib/node_modules

RUN printf '%s\n' \
        '#!/bin/sh' \
        'export NODE_PATH="${NODE_PATH:-/usr/local/lib/node_modules}"' \
        'exec /usr/local/bin/node-bin "$@"' \
        > /usr/bin/node && \
    /opt/analytics-venv/bin/playwright install-deps chromium-headless-shell && \
    rm -rf /var/lib/apt/lists/* && \
    chmod -R a+rX /usr/local/lib/node_modules && \
    chmod a+rx /usr/bin/node /usr/local/bin/node-bin

WORKDIR /sandbox
USER sandbox
