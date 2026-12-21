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
# Circuit breaker: если один и тот же remote-коммит только что провалил
# деплой/health, не пересоздавать контейнеры каждую минуту. Иначе сломанный
# health-check (например, прокси на localhost) устраивает многодневный шторм
# рестартов и убивает batch-прогоны/веб-модели.
FAIL_MARKER_DIR="${DLAI_DEPLOY_FAIL_MARKER_DIR:-/tmp}"
FAIL_BACKOFF_SECONDS="${DLAI_DEPLOY_FAIL_BACKOFF:-1800}"

mkdir -p "$(dirname "$LOG_FILE")"

log() {
    if [ -f "$LOG_FILE" ] && \
       [ "$(stat -c %s "$LOG_FILE" 2>/dev/null || echo 0)" -gt "${DLAI_DEPLOY_LOG_MAX_BYTES:-5242880}" ]; then
        mv -f "$LOG_FILE" "$LOG_FILE.1" 2>/dev/null || true
    fi
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "$*" >> "$LOG_FILE"
}

# Коды выхода deploy.sh — см. заголовок scripts/deploy.sh.
describe_status() {
    case "$1" in
        2)  echo "preflight: текущая версия не проходит health, деплой не начинался" ;;
        10) echo "ошибка сборки/запуска контейнеров" ;;
        11) echo "ошибка migrate" ;;
        12) echo "ошибка collectstatic" ;;
        13) echo "недостаточно места на диске для сборки — деплой не начинался" ;;
        20) echo "контейнер web не стал healthy" ;;
        21) echo "контейнер healthy, но хостовый health-чекер сломан — отката не было" ;;
        30) echo "откат выполнен, health OK; новый релиз не применён" ;;
        31) echo "откат не поднял сервис — нужен ручной разбор" ;;
        *)  echo "неизвестный код" ;;
    esac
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

if ! git fetch --prune --quiet origin main >>"$LOG_FILE" 2>&1; then
    log "авто-деплой: git fetch не удался"
    exit 1
fi

local_rev=$(git rev-parse HEAD)
remote_rev=$(git rev-parse origin/main)
if [ "$local_rev" = "$remote_rev" ]; then
    exit 0
fi

# Локальный HEAD впереди origin/main (ещё не запушен) — НЕ деплоим: иначе
# таймер каждую минуту видел бы «local != remote» и пересоздавал контейнеры,
# хотя merge --ff-only origin/main ничего не меняет. Ждём push/merge в origin.
if ! git merge-base --is-ancestor "$local_rev" "$remote_rev"; then
    log "авто-деплой: локальный HEAD впереди origin/main — ждём push"
    exit 0
fi

FAIL_MARKER="$FAIL_MARKER_DIR/dlai-deploy-failed-$remote_rev"
if [ -f "$FAIL_MARKER" ]; then
    failed_at=$(cat "$FAIL_MARKER" 2>/dev/null || echo 0)
    now=$(date +%s)
    if [ $((now - failed_at)) -lt "$FAIL_BACKOFF_SECONDS" ]; then
        log "авто-деплой: $remote_rev недавно падал — пропуск до $(date -u -d "@$((failed_at + FAIL_BACKOFF_SECONDS))" '+%Y-%m-%d %H:%M:%S UTC')"
        exit 0
    fi
fi

log "авто-деплой: main $local_rev -> $remote_rev"
set +e
/bin/bash "$PROJECT_DIR/scripts/deploy.sh"
status=$?
set -e

if [ "$status" -eq 0 ]; then
    rm -f "$FAIL_MARKER"
    exit 0
fi

date +%s > "$FAIL_MARKER"
log "авто-деплой: deploy.sh завершился с кодом $status ($(describe_status "$status")); повтор для $remote_rev не раньше чем через $((FAIL_BACKOFF_SECONDS / 60)) мин"
exit "$status"
