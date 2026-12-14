#!/usr/bin/env bash
#
# deploy.sh — обновление прод-копии dl.ai и перезапуск контейнеров.
#
# Вызывается GitHub Actions по SSH. На сервере ключ из authorized_keys
# ограничен forced command, поэтому снаружи нельзя выполнить ничего, кроме
# этого скрипта.
#
# Правила:
#   * не трогаем грязную рабочую копию (ручные правки не теряются);
#   * обновляемся только fast-forward до origin/main;
#   * после сборки ждём /health; при провале откатываемся на прежний коммит.
#
# Важно: откат возвращает код, но НЕ откатывает миграции БД.
set -euo pipefail

# SSH forced command запускается неинтерактивной оболочкой — не полагаемся
# на PATH из .bashrc.
export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"

# Скрипт может обновиться тем же git merge, который он выполняет.
# Исполняем копию содержимого, чтобы bash не дочитывал уже заменённый файл.
if [ -z "${DLAI_DEPLOY_CHILD:-}" ]; then
    export DLAI_DEPLOY_CHILD=1
    exec bash -c "$(cat "$0")"
fi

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
HEALTH_URL="${DLAI_HEALTH_URL:-http://127.0.0.1:8000/health}"
HEALTH_TRIES="${DLAI_HEALTH_TRIES:-60}"
HEALTH_DELAY="${DLAI_HEALTH_DELAY:-5}"
LOCK_FILE="${DLAI_DEPLOY_LOCK:-/tmp/dlai-deploy.lock}"
LOG_FILE="${DLAI_DEPLOY_LOG:-$PROJECT_DIR/backups/deploy.log}"

mkdir -p "$(dirname "$LOG_FILE")"

log() {
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S UTC')" "$*" | tee -a "$LOG_FILE"
}

fail() {
    log "ОШИБКА: $*"
    exit 1
}

exec 9>"$LOCK_FILE"
flock -n 9 || fail "деплой уже выполняется (lock: $LOCK_FILE)"

cd "$PROJECT_DIR" || fail "нет каталога проекта: $PROJECT_DIR"

COMPOSE=(docker compose --env-file .env)

if [ -n "$(git status --porcelain)" ]; then
    git status --porcelain | tee -a "$LOG_FILE"
    fail "в рабочей копии есть несохранённые изменения — деплой остановлен"
fi

OLD_REV=$(git rev-parse HEAD)
log "Текущий коммит: $OLD_REV"

log "git fetch origin main"
git fetch --prune origin main >>"$LOG_FILE" 2>&1 || fail "git fetch не удался"

if ! git merge --ff-only origin/main >>"$LOG_FILE" 2>&1; then
    fail "не удалось обновиться до origin/main (не fast-forward)"
fi

NEW_REV=$(git rev-parse HEAD)
log "Новый коммит: $NEW_REV"
if [ "$OLD_REV" = "$NEW_REV" ]; then
    log "Код не изменился — пересобираем и проверяем контейнеры."
fi

build_and_start() {
    log "docker compose up -d --build"
    "${COMPOSE[@]}" up -d --build >>"$LOG_FILE" 2>&1 || return 1

    log "python manage.py migrate"
    "${COMPOSE[@]}" exec -T web python manage.py migrate --noinput \
        >>"$LOG_FILE" 2>&1 || return 1

    log "python manage.py collectstatic"
    "${COMPOSE[@]}" exec -T web python manage.py collectstatic --noinput \
        >>"$LOG_FILE" 2>&1 || return 1

    return 0
}

wait_health() {
    local i code
    for ((i = 1; i <= HEALTH_TRIES; i++)); do
        # --noproxy: /etc/environment задаёт HTTP_PROXY, но не no_proxy.
        # Без этого curl отправляет 127.0.0.1:8000 через корпоративный прокси,
        # получает 400 и health «никогда не поднимается» — деплой откатывается
        # и повторяется каждую минуту (шторм пересоздания контейнеров).
        if curl --noproxy '*' -fsS --max-time 10 "$HEALTH_URL" >/dev/null 2>&1; then
            return 0
        else
            code=$?
        fi
        if (( i == 1 || i % 12 == 0 )); then
            log "health пока не готов: попытка $i/$HEALTH_TRIES, curl exit $code ($HEALTH_URL)"
        fi
        sleep "$HEALTH_DELAY"
    done
    return 1
}

if build_and_start && wait_health; then
    log "Деплой успешен: $NEW_REV; health OK"
    exit 0
fi

log "Деплой не удался — откат к $OLD_REV"
git reset --hard "$OLD_REV" >>"$LOG_FILE" 2>&1 || true

if build_and_start && wait_health; then
    log "Откат выполнен, health OK. ВНИМАНИЕ: миграции БД автоматически не откатываются."
    exit 1
fi

fail "откат тоже не поднял сервис — нужен ручной разбор"
