#!/usr/bin/env bash
#
# test_deploy_scripts.sh — регрессионный тест health-чекера деплоя.
#
# Инцидент 2026-12-14: в systemd-окружении был HTTP_PROXY без no_proxy,
# curl к 127.0.0.1:8000 уходил в корпоративный прокси, получал 400,
# health «никогда не поднимался» — деплой 6 часов откатывался и пересоздавал
# контейнеры.
#
# Проверяем:
#   1) в deploy.sh/scripts/health_check.sh нет голых curl к health — только lib;
#   2) lib/health.sh действительно ходит с --noproxy и опирается на
#      container_health (health контейнера — основной критерий);
#   3) host_health_probe проходит напрямую, даже когда HTTP_PROXY задан и
#      указывает на прокси, отвечающий 400.
#
# Docker не нужен. Запуск: bash scripts/tests/test_deploy_scripts.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP="$(mktemp -d)"
PIDS=()
fail=0

cleanup() {
    local pid
    for pid in "${PIDS[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    rm -rf "$TMP"
}
trap cleanup EXIT

ok()  { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; fail=1; }

# --- 1. Статические проверки ------------------------------------------------
if grep -nE 'curl[^#]*(\$HEALTH_URL|127\.0\.0\.1:8000/health|localhost:8000/health)' \
        "$ROOT/scripts/deploy.sh" "$ROOT/scripts/health_check.sh" 2>/dev/null \
        | grep -v -- '--noproxy'; then
    bad "в скриптах остался голый curl к health (должен быть scripts/lib/health.sh)"
else
    ok "health-запросы в deploy.sh/scripts/health_check.sh идут не напрямую"
fi

if grep -q -- "--noproxy '\*'" "$ROOT/scripts/lib/health.sh"; then
    ok "scripts/lib/health.sh использует curl --noproxy"
else
    bad "scripts/lib/health.sh не использует curl --noproxy"
fi

if grep -q 'container_health web' "$ROOT/scripts/lib/health.sh"; then
    ok "wait_health опирается на health контейнера (container_health)"
else
    bad "wait_health не проверяет health контейнера"
fi

# nginx кэширует IP web на старте; после пересоздания web нужен resolver,
# иначе внешний /ai/ отдаёт 502 (PR-gate «Приложение dl.ai не ответило»).
if grep -q 'resolver 127\.0\.0\.11' "$ROOT/nginx/default.conf" && \
   grep -q 'server web:8000 resolve' "$ROOT/nginx/default.conf"; then
    ok "nginx переразрешает web через Docker DNS (нет 502 после деплоя)"
else
    bad "nginx/default.conf: нет resolver/upstream resolve — после пересоздания web будет 502"
fi

# --- 1b. Оптимизации деплоя ------------------------------------------------
if grep -q 'up -d --build' "$ROOT/scripts/deploy.sh"; then
    bad "deploy.sh пересобирает все сервисы через up -d --build (должны быть режимы full/pools/restart)"
else
    ok "deploy.sh не пересобирает все сервисы без необходимости"
fi

if grep -q 'DEPLOY_MODE="restart"' "$ROOT/scripts/deploy.sh" && \
   grep -q 'docker compose restart Python-сервисов' "$ROOT/scripts/deploy.sh" && \
   grep -q 'docker compose build web deepseek-pool' "$ROOT/scripts/deploy.sh"; then
    ok "deploy.sh выбирает режим по изменённым файлам (full/pools/restart)"
else
    bad "deploy.sh: не найдена логика режимов деплоя"
fi

if grep -q 'DLAI_DEPLOY_MIN_FREE_MB' "$ROOT/scripts/deploy.sh" && \
   grep -q 'недостаточно места на диске для сборки' "$ROOT/scripts/deploy.sh"; then
    ok "deploy.sh проверяет свободное место перед сборкой"
else
    bad "deploy.sh: нет preflight-проверки свободного места на диске"
fi

if [ "$(grep -c '^    build:' "$ROOT/docker-compose.yml")" -eq 2 ] && \
   grep -q 'image: dlai-web:latest' "$ROOT/docker-compose.yml" && \
   grep -q 'image: dlai-pools:latest' "$ROOT/docker-compose.yml"; then
    ok "compose: Python-сервисы и пулы используют общие образы (2 сборки)"
else
    bad "docker-compose.yml: сервисы всё ещё собирают отдельные образы"
fi

if grep -q 'interval: 10s' "$ROOT/docker-compose.yml"; then
    ok "compose: healthcheck web опрашивается каждые 10s"
else
    bad "docker-compose.yml: healthcheck web слишком медленный"
fi

if grep -q 'git fetch --prune --quiet origin main' "$ROOT/scripts/deploy_if_changed.sh" && \
   grep -q 'DLAI_DEPLOY_LOG_MAX_BYTES' "$ROOT/scripts/deploy_if_changed.sh"; then
    ok "deploy_if_changed.sh: тихий fetch и ротация deploy.log"
else
    bad "deploy_if_changed.sh: fetch шумит в лог или нет ротации"
fi

# --- 2. Функциональная проверка против фейкового прокси ---------------------
python3 "$ROOT/scripts/tests/_http_fixture.py" target >"$TMP/target.port" 2>"$TMP/target.err" &
PIDS+=($!)
python3 "$ROOT/scripts/tests/_http_fixture.py" proxy >"$TMP/proxy.port" 2>"$TMP/proxy.err" &
PIDS+=($!)

for _ in $(seq 1 50); do
    if [ -s "$TMP/target.port" ] && [ -s "$TMP/proxy.port" ]; then
        break
    fi
    sleep 0.1
done
if [ ! -s "$TMP/target.port" ] || [ ! -s "$TMP/proxy.port" ]; then
    printf 'FAIL fixtures не стартовали: %s %s\n' \
        "$(cat "$TMP/target.err" 2>/dev/null)" "$(cat "$TMP/proxy.err" 2>/dev/null)"
    exit 1
fi

TARGET_PORT="$(head -n1 "$TMP/target.port")"
PROXY_PORT="$(head -n1 "$TMP/proxy.port")"
TARGET_URL="http://127.0.0.1:${TARGET_PORT}/health"
PROXY_URL="http://127.0.0.1:${PROXY_PORT}"

LOG_FILE="$TMP/health.log"
# shellcheck source=scripts/lib/health.sh
. "$ROOT/scripts/lib/health.sh"

# Санити: с этим прокси и без no_proxy обычный curl действительно ломается,
# иначе тест ниже ничего не доказывает.
if (
    unset no_proxy NO_PROXY all_proxy ALL_PROXY
    export http_proxy="$PROXY_URL" https_proxy="$PROXY_URL"
    export HTTP_PROXY="$PROXY_URL" HTTPS_PROXY="$PROXY_URL"
    curl -fsS --max-time 5 "$TARGET_URL" >/dev/null 2>&1
); then
    bad "фейковый прокси не перехватывает localhost — тест не имеет смысла"
else
    ok "фейковый прокси перехватывает localhost (curl без --noproxy падает)"
fi

# Наш пробер обязан пройти: --noproxy '*' игнорирует http_proxy.
if (
    unset no_proxy NO_PROXY all_proxy ALL_PROXY
    export http_proxy="$PROXY_URL" https_proxy="$PROXY_URL"
    export HTTP_PROXY="$PROXY_URL" HTTPS_PROXY="$PROXY_URL"
    host_health_probe "$TARGET_URL"
); then
    ok "host_health_probe обходит HTTP_PROXY (--noproxy)"
else
    bad "host_health_probe ушёл в прокси: HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?}"
fi

# Диагностика должна быть честной: при живом target видим HTTP 200.
probe_result="$(
    host_health_probe "$TARGET_URL" && printf 'HTTP=%s' "$HEALTH_HTTP_CODE"
)" || probe_result="failed"
if [ "$probe_result" = "HTTP=200" ]; then
    ok "host_health_probe сообщает HTTP 200"
else
    bad "host_health_probe вернул '$probe_result' (ожидали HTTP=200)"
fi

exit "$fail"
