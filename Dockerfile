# syntax=docker/dockerfile:1
#
# Образы разделены по назначению:
#   runtime/web  — Python + Daphne (без Node/Chromium);
#   scheduler    — тот же Python-слой, другая команда;
#   pools        — Node + Chromium для DeepSeek/Kimi (без Python).
#
# Это уменьшает web/scheduler-образы и не даёт Chromium-зависимостям
# раздувать основной сервис. По умолчанию (последняя стадия) собирается web.

# ==================== PYTHON BASE ====================
FROM python:3.13.5-slim-bookworm AS python-base
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
RUN rm -f /etc/apt/apt.conf.d/docker-clean && \
    rm -rf /var/lib/apt/lists/partial /var/cache/apt/archives/partial && \
    apt-get update \
        -o Acquire::http::Proxy="$HTTP_PROXY" \
        -o Acquire::https::Proxy="$HTTPS_PROXY" \
        -o Acquire::http::Pipeline-Depth=0 \
        -o Acquire::https::Pipeline-Depth=0 \
        -o Acquire::Languages=none \
        -o Acquire::Retries=5 \
        -o Acquire::http::No-Cache=True \
        -o Acquire::https::No-Cache=True && \
    apt-get install -y --no-install-recommends --fix-missing \
        -o Acquire::http::Proxy="$HTTP_PROXY" \
        -o Acquire::https::Proxy="$HTTPS_PROXY" \
        -o Acquire::http::Pipeline-Depth=0 \
        -o Acquire::https::Pipeline-Depth=0 \
        -o Acquire::Languages=none \
        -o Acquire::Retries=10 \
        -o Acquire::http::Timeout=300 \
        -o Acquire::http::No-Cache=True \
        -o Acquire::https::No-Cache=True \
        ca-certificates curl git tini libarchive13 unar && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# ==================== PYTHON BUILDER ====================
FROM python-base AS python-builder
ARG HTTP_PROXY
ARG HTTPS_PROXY
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip --proxy="$HTTP_PROXY" && \
    pip install --proxy="$HTTP_PROXY" --default-timeout=100 -r requirements.txt
COPY . .

# ==================== WEB (Daphne) ====================
FROM python-base AS web
COPY --from=python-builder /opt/venv /opt/venv
COPY --from=python-builder /app /app
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "--"]
# Bootstrap на старте: явный AI_BOOTSTRAP_ON_START=1 ИЛИ локальный режим
# («нет прокси → локально», ai/core/env_mode.py). С прокси (prod) миграции и
# collectstatic выполняются по DEPLOY.md.
CMD ["bash", "-c", "if [ \"${AI_BOOTSTRAP_ON_START:-0}\" = \"1\" ] || { [ -z \"${HTTP_PROXY:-}\" ] && [ -z \"${HTTPS_PROXY:-}\" ]; }; then tries=0; until python manage.py migrate --noinput; do tries=$((tries+1)); [ \"$tries\" -ge 30 ] && { echo 'migrate failed (db not ready?)'; exit 1; }; echo \"db not ready, retry migrate in 2s ($tries/30)\"; sleep 2; done; python manage.py collectstatic --noinput; fi; python manage.py sync_update_log || true; exec daphne -b 0.0.0.0 -p 8000 DjangoTest.asgi:application"]

# ==================== SCHEDULER ====================
FROM web AS scheduler
CMD ["python", "manage.py", "scheduler"]

# ==================== CHROMIUM BASE (только пулы) ====================
FROM debian:bookworm-slim AS chromium-base
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
RUN rm -f /etc/apt/apt.conf.d/docker-clean && \
    rm -rf /var/lib/apt/lists/partial /var/cache/apt/archives/partial && \
    apt-get update \
        -o Acquire::http::Proxy="$HTTP_PROXY" \
        -o Acquire::https::Proxy="$HTTPS_PROXY" \
        -o Acquire::http::Pipeline-Depth=0 \
        -o Acquire::https::Pipeline-Depth=0 \
        -o Acquire::Languages=none \
        -o Acquire::Retries=5 \
        -o Acquire::http::No-Cache=True \
        -o Acquire::https::No-Cache=True && \
    apt-get install -y --no-install-recommends --fix-missing \
        -o Acquire::http::Proxy="$HTTP_PROXY" \
        -o Acquire::https::Proxy="$HTTPS_PROXY" \
        -o Acquire::http::Pipeline-Depth=0 \
        -o Acquire::https::Pipeline-Depth=0 \
        -o Acquire::Languages=none \
        -o Acquire::Retries=10 \
        -o Acquire::http::Timeout=300 \
        -o Acquire::http::No-Cache=True \
        -o Acquire::https::No-Cache=True \
        ca-certificates curl tini fonts-liberation libasound2 libatk-bridge2.0-0 \
        libatk1.0-0 libcairo2 libcups2 libdbus-1-3 libdrm2 libexpat1 libgbm1 \
        libglib2.0-0 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 \
        libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 \
        libxrandr2 xdg-utils && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# ==================== NODE BUILDER ====================
FROM chromium-base AS node-builder
ARG NPM_HTTP_PROXY
ARG NPM_HTTPS_PROXY
ARG NODE_VERSION=20.20.2
RUN ARCH="$(dpkg --print-architecture)" && \
    [ "$ARCH" = amd64 ] && ARCH=x64; \
    NODE_TARBALL="node-v${NODE_VERSION}-linux-${ARCH}.tar.gz" && \
    curl --proxy "$NPM_HTTP_PROXY" -fsSL --retry 5 -o "/tmp/$NODE_TARBALL" \
        "https://nodejs.org/dist/v${NODE_VERSION}/$NODE_TARBALL" && \
    curl --proxy "$NPM_HTTP_PROXY" -fsSL --retry 5 "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt" \
        | grep " $NODE_TARBALL\$" | (cd /tmp && sha256sum -c -) && \
    tar -xzf "/tmp/$NODE_TARBALL" -C /usr/local --strip-components=1 && \
    rm -f "/tmp/$NODE_TARBALL" && \
    node -v && npm -v
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm config set proxy "$NPM_HTTP_PROXY" && \
    npm config set https-proxy "$NPM_HTTPS_PROXY" && \
    if [ -z "$NPM_HTTP_PROXY" ]; then export PUPPETEER_SKIP_DOWNLOAD=1; fi && \
    PUPPETEER_CACHE_DIR=/opt/puppeteer-cache \
    HTTP_PROXY="$NPM_HTTP_PROXY" HTTPS_PROXY="$NPM_HTTPS_PROXY" \
    npm ci --omit=dev --no-audit --no-fund && \
    mkdir -p /opt/puppeteer-runtime && \
    if [ "$NPM_HTTP_PROXY" != "" ]; then cp -r /opt/puppeteer-cache/. /opt/puppeteer-runtime/; fi

# ==================== BOT POOLS (Node + Chromium) ====================
FROM chromium-base AS pools
COPY --from=node-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=node-builder /opt/puppeteer-runtime /opt/puppeteer-runtime
COPY --from=node-builder /app/node_modules /app/node_modules
WORKDIR /app
COPY package.json package-lock.json ./
COPY WebPools ./WebPools
COPY WebKimi/seed.js ./WebKimi/seed.js
RUN chmod +x /app/WebPools/pool-entrypoint.sh
ENV PATH="/usr/local/bin:$PATH" \
    PUPPETEER_CACHE_DIR=/opt/puppeteer-runtime \
    NODE_ENV=production \
    NODE_OPTIONS="--max-old-space-size=384"
EXPOSE 3000 3001
ENTRYPOINT ["/usr/bin/tini", "--", "/app/WebPools/pool-entrypoint.sh"]
CMD ["node", "/app/WebPools/api/index.js", "--site=deepseek"]

# ==================== DEFAULT (web) ====================
FROM web AS runtime
