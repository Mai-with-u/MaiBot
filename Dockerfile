# Image layers are arranged by frequency of change from lowest to highest.
# Once Python, uv, or Bun image changes all subsequent layers are rebuilt, therefore pin all three.
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS base
FROM --platform=$BUILDPLATFORM oven/bun:1.2.23-slim@sha256:9654aa08d4b7e778b84148921bab8edc1409c8d0a85707b8c801dd7cf1878971 AS webui-builder

# Build WebUI static assets directly from source so Docker images always match the exact commit.
ARG USE_OFFICIAL_NPM_REGISTRY=0
ENV ELECTRON_SKIP_BINARY_DOWNLOAD=1
WORKDIR /webui
COPY dashboard/package.json dashboard/bun.lock ./
RUN --mount=type=cache,target=/root/.bun/install/cache \
    if [ "$USE_OFFICIAL_NPM_REGISTRY" = "1" ]; then \
      bun -e 'const fs = require("node:fs"); let s = fs.readFileSync("bun.lock", "utf8"); s = s.replaceAll("https://mirrors.cloud.tencent.com/npm/", "https://registry.npmjs.org/").replaceAll("https://registry.npmmirror.com/", "https://registry.npmjs.org/"); fs.writeFileSync("bun.lock", s);'; \
    fi && \
    bun install --frozen-lockfile --ignore-scripts
COPY dashboard/ ./
RUN bun run --bun build

# Install third-party runtime dependencies in a separate stage.
FROM base AS deps
COPY --from=uv /uv /bin/
WORKDIR /MaiMBot
COPY pyproject.toml ./
COPY tools/release/pyproject.toml tools/release/pyproject.toml
# Place uv cache in the cache mount.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --no-install-project --link-mode=copy \
        --no-install-package maibot-dashboard \
        --no-install-package maibot-plugin-sdk \
        --no-install-package maim-message
# Store the Playwright package separately so it can be mounted when the runtime image installs.
RUN mkdir /playwright && cp -a .venv/lib/python3*/site-packages/playwright /playwright/

# Runtime image
FROM base
COPY --from=uv /uv /uvx /bin/

# Working directory
WORKDIR /MaiMBot

ENV MAIBOT_LEGACY_0X_UPGRADE_CONFIRMED=1
ENV PATH="/MaiMBot/.venv/bin:${PATH}"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Install system libraries required by Playwright Chromium. The browser binary
# itself is downloaded lazily into the configured data directory at runtime.
# This layer is rebuilt only when the Playwright version changes.
RUN --mount=type=bind,from=deps,source=/playwright,target=/tmp/playwright \
    PYTHONPATH=/tmp/playwright python -m playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deps /MaiMBot/.venv /MaiMBot/.venv

# Reuse the lock generated in the dependency stage for this build.
COPY --from=deps /MaiMBot/uv.lock ./uv.lock
# Install the remaining internal Python dependencies (plugin SDK, maim-message);
# maibot-dashboard is packaged offline below from the webui-builder stage so .venv metadata
# stays complete for plugin dependency installation without pulling WebUI from PyPI.
COPY pyproject.toml ./
COPY tools/release/pyproject.toml tools/release/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --link-mode=copy \
        --no-install-package maibot-dashboard

# Expose the bundled imageio-ffmpeg binary on PATH for plugins invoking ffmpeg directly.
RUN ln -sf "$(/MaiMBot/.venv/bin/python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" /usr/local/bin/ffmpeg

# Copy project source and install freshly built maibot-dashboard wheel offline into .venv
COPY . .
RUN --mount=type=bind,from=webui-builder,source=/webui/dist,target=/tmp/webui-dist \
    WHEEL=$(python3 scripts/build_dashboard_wheel.py --dist /tmp/webui-dist --output /tmp/webui-wheel) && \
    uv pip install --python /MaiMBot/.venv/bin/python --no-deps --offline "$WHEEL" && \
    rm -rf /tmp/webui-wheel

RUN chmod +x docker-entrypoint.sh

EXPOSE 8000 8001

ENTRYPOINT [ "./docker-entrypoint.sh" ]
