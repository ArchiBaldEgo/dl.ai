#!/usr/bin/env bash
#
# deploy_if_changed.sh — проверка origin/main и запуск deploy.sh при изменениях.
#
# Вызывается systemd-таймером (scripts/systemd/dlai-deploy.timer) раз в минуту.
# Нужен для серверов в закрытой сети: GitHub-hosted runner не может достучаться
# до приватного 10.x, а сам сервер спокойно ходит на GitHub (fetch).
#
# Ничего не делает, если:
#   * HEAD не на main;
#   * в рабочей копии есть несохранённые изменения (deploy.sh всё равно
#     остановился бы, но не хотим спамить в journal каждую минуту);
#   * origin/main совпадает с локальным HEAD.
set -euo pipefail

export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"

# systemd EnvironmentFile=/etc/environment может отдать логин прокси с сырым
# "\" (DOMAIN\user): Docker/BuildKit парсит такой URL как хост «http» и
# сборка падает. Приводим к URL-encoded виду (%5C), как в .env и у docker
# daemon (docker info показывает корректный прокси).
for _proxy_var in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy PROXY; do
    _proxy_val="${!_proxy_var:-}"
    if [ -n "$_proxy_val" ]; then
        export "$_proxy_var"="${_proxy_val//\\/%5C}"
    fi
done
unset _proxy_var _proxy_val

PROJECT_DIR="${DLAI_PROJECT_DIR:-/home/archi/dlai}"
LOG_FILE="${DLAI_DEPLOY_LOG:-$PROJECT_DIR/backups/deploy.log}"

mkdir -p "$(dirname "$LOG_FILE")"

log() {
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "$*" >> "$LOG_FILE"
}

cd "$PROJECT_DIR" || {
    log "авто-деплой: нет каталога $PROJECT_DIR"
    exit 1
}

branch=$(git rev-parse --abbrev-ref HEAD)
if [ "$branch" != "main" ]; then
    log "авто-деплой: HEAD на ветке $branch, а не main — пропуск"
    exit 0
fi

if [ -n "$(git status --porcelain)" ]; then
    log "авто-деплой: в рабочей копии есть несохранённые изменения — ждём"
    exit 0
fi

if ! git fetch --prune origin main >>"$LOG_FILE" 2>&1; then
    log "авто-деплой: git fetch не удался"
    exit 1
fi

local_rev=$(git rev-parse HEAD)
remote_rev=$(git rev-parse origin/main)
if [ "$local_rev" = "$remote_rev" ]; then
    exit 0
fi

log "авто-деплой: main $local_rev -> $remote_rev"
exec /bin/bash "$PROJECT_DIR/scripts/deploy.sh"
