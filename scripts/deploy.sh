#!/usr/bin/env bash
#
# deploy.sh — обновление прод-копии dl.ai и перезапуск контейнеров.
#
# Вызывается GitHub Actions по SSH и systemd-таймером (deploy_if_changed.sh).
# На сервере ключ из authorized_keys ограничен forced command, поэтому снаружи
# нельзя выполнить ничего, кроме этого скрипта.
#
# Правила:
#   * не трогаем грязную рабочую копию (ручные правки не теряются);
#   * обновляемся только fast-forward до origin/main;
#   * PREFLIGHT: до merge проверяем, что ТЕКУЩАЯ версия проходит health.
#     Если нет — деплой не начинается: иначе сломанный чекер устроит шторм
#     откатов и пересоздания контейнеров (инцидент 2026-12-14, 6 часов);
#   * после сборки ждём health: контейнер web healthy + хостовый curl.
#     Если контейнер healthy, а хостовый curl нет — это проблема чекера/прокси,
#     а не деплоя: откат НЕ выполняем;
#   * при провале откатываемся на прежний коммит.
#
# Важно: откат возвращает код, но НЕ откатывает миграции БД. Скрипт лишь
# предупреждает (в лог и Telegram), если БД оказалась впереди откаченного кода.
#
# Аварийный деплой при нездоровом baseline: DLAI_DEPLOY_SKIP_PRECHECK=1.
#
# Коды выхода (их разбирает deploy_if_changed.sh и алерты):
#   0  — успех;
#   1  — ошибка окружения (грязная копия, git fetch/merge и т.п.);
#   2  — preflight: текущая версия не проходит health, деплой не начинался;
#  10  — ошибка сборки/запуска/рестарта контейнеров;
#  11  — ошибка `manage.py migrate`;
#  12  — ошибка `manage.py collectstatic`;
#  13  — недостаточно места на диске для сборки — деплой не начинался;
#  20  — контейнер web не стал healthy → откат;
#  21  — контейнер healthy, но хостовый чекер не проходит → БЕЗ отката;
#  30  — откат выполнен, health OK;
#  31  — откат не поднял сервис, нужен ручной разбор.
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
PRECHECK_TRIES="${DLAI_PRECHECK_TRIES:-12}"
LOCK_FILE="${DLAI_DEPLOY_LOCK:-/tmp/dlai-deploy.lock}"
LOG_FILE="${DLAI_DEPLOY_LOG:-$PROJECT_DIR/backups/deploy.log}"

mkdir -p "$(dirname "$LOG_FILE")"

log() {
    # Ротация лога, чтобы он не рос бесконечно при ежеминутном таймере.
    if [ -f "$LOG_FILE" ] && \
       [ "$(stat -c %s "$LOG_FILE" 2>/dev/null || echo 0)" -gt "${DLAI_DEPLOY_LOG_MAX_BYTES:-5242880}" ]; then
        mv -f "$LOG_FILE" "$LOG_FILE.1" 2>/dev/null || true
    fi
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

# shellcheck source=scripts/lib/health.sh
. "$PROJECT_DIR/scripts/lib/health.sh"
# shellcheck source=scripts/lib/notify.sh
. "$PROJECT_DIR/scripts/lib/notify.sh"

if [ -n "$(git status --porcelain)" ]; then
    git status --porcelain | tee -a "$LOG_FILE"
    fail "в рабочей копии есть несохранённые изменения — деплой остановлен"
fi

OLD_REV=$(git rev-parse HEAD)
log "Текущий коммит: $OLD_REV"

# --- Preflight: текущая (рабочая) версия должна проходить health ------------
# Без этого сломанный чекер (например, прокси на localhost) приводит к тому,
# что КАЖДЫЙ деплой «падает», откатывается и повторяется — инцидент 2026-12-14.
if [ "${DLAI_DEPLOY_SKIP_PRECHECK:-0}" = "1" ]; then
    log "preflight пропущен (DLAI_DEPLOY_SKIP_PRECHECK=1)"
else
    log "preflight: проверяю health текущей версии $OLD_REV"
    preflight_rc=0
    wait_health "$HEALTH_URL" "$PRECHECK_TRIES" "$HEALTH_DELAY" || preflight_rc=$?
    case "$preflight_rc" in
        0)
            log "preflight OK: текущая версия проходит health"
            ;;
        21)
            log "ОШИБКА: контейнер web healthy, но хостовый health-чекер не проходит" \
                "(HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?})." \
                "Это сломанный чекер/прокси, а не проблема деплоя — деплой не начинаю."
            dlai_notify "⚠️ dl.ai: деплой остановлен на preflight. Контейнер healthy, но хостовый health-чекер не проходит (HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?}). Проверьте no_proxy/прокси; откатов не было."
            exit 2
            ;;
        *)
            log "ОШИБКА: текущая версия не проходит health (код $preflight_rc)." \
                "Сначала восстановите сервис; деплой не начинаю." \
                "Аварийный деплой: DLAI_DEPLOY_SKIP_PRECHECK=1."
            dlai_notify "⛔ dl.ai: авто-деплой остановлен: текущая версия $OLD_REV не проходит health (код $preflight_rc). Новый код не применялся."
            exit 2
            ;;
    esac
fi

log "git fetch origin main"
git fetch --prune --quiet origin main >>"$LOG_FILE" 2>&1 || fail "git fetch не удался"

CANDIDATE_REV=$(git rev-parse origin/main)

# Режим деплоя по составу изменений (OLD_REV..origin/main):
#   full    — менялись образ/зависимости: собрать образы web и pools, up всех;
#   pools   — менялся только JS пулов: собрать pools и перезапустить пулы;
#   restart — только Python/шаблоны/статика (код смонтирован volume'ом):
#             образ не пересобираем, только рестарт Python-сервисов.
IMAGE_FILES_RE='(^|/)(requirements\.txt|Dockerfile|docker-compose\.ya?ml|\.dockerignore)$'
POOL_FILES_RE='^(WebPools/|WebKimi/|package(-lock)?\.json$)'
DEPLOY_MODE="restart"
changed_files=""
if [ "$OLD_REV" = "$CANDIDATE_REV" ]; then
    DEPLOY_MODE="full"
    log "Код не изменился — пересобираем и проверяем контейнеры."
else
    changed_files=$(git diff --name-only "$OLD_REV" "$CANDIDATE_REV" || true)
    if printf '%s\n' "$changed_files" | grep -qE "$IMAGE_FILES_RE"; then
        DEPLOY_MODE="full"
    elif printf '%s\n' "$changed_files" | grep -qE "$POOL_FILES_RE"; then
        # Если вместе с пулами менялся и Python-код — полная сборка/рестарт всех.
        if printf '%s\n' "$changed_files" | grep -vE "$POOL_FILES_RE" | grep -q .; then
            DEPLOY_MODE="full"
        else
            DEPLOY_MODE="pools"
        fi
    else
        DEPLOY_MODE="restart"
    fi
fi

# Сборка требует места на диске: не начинаем, если его заведомо мало
# (инцидент 2026-12-20: сборка + старый build cache заняли весь диск,
# откат не смог записать файлы).
MIN_FREE_MB="${DLAI_DEPLOY_MIN_FREE_MB:-2048}"
if [ "$DEPLOY_MODE" != "restart" ]; then
    free_mb=$(df -Pk "$PROJECT_DIR" | awk 'NR==2 {print int($4 / 1024)}')
    if [ -z "$free_mb" ] || [ "$free_mb" -lt "$MIN_FREE_MB" ]; then
        log "ОШИБКА: недостаточно места на диске для сборки ($DEPLOY_MODE):" \
            "свободно ${free_mb:-?} МБ, нужно ${MIN_FREE_MB} МБ. Деплой не начинаю."
        dlai_notify "⚠️ dl.ai: деплой остановлен — мало места на диске (${free_mb:-?} МБ < ${MIN_FREE_MB} МБ). Новый код не применялся."
        exit 13
    fi
fi

if ! git merge --ff-only origin/main >>"$LOG_FILE" 2>&1; then
    fail "не удалось обновиться до origin/main (не fast-forward)"
fi

NEW_REV=$(git rev-parse HEAD)
log "Новый коммит: $NEW_REV (режим $DEPLOY_MODE, файлов: $(printf '%s\n' "${changed_files:-}" | grep -c . || true))"

# build_and_start — сборка/запуск + миграции + статика.
# Разные коды возврата нужны, чтобы в логе/алерте было видно, что именно упало.
PYTHON_SERVICES=(web scheduler prompt-lab-worker arm-worker check-ai-worker)
POOL_SERVICES=(deepseek-pool kimi-pool)
build_and_start() {
    local mode="${1:-full}"
    case "$mode" in
        full)
            log "docker compose build web deepseek-pool"
            "${COMPOSE[@]}" build web deepseek-pool >>"$LOG_FILE" 2>&1 || return 10
            log "docker compose up -d --no-build"
            "${COMPOSE[@]}" up -d --no-build >>"$LOG_FILE" 2>&1 || return 10
            ;;
        pools)
            log "docker compose build deepseek-pool (только пулы)"
            "${COMPOSE[@]}" build deepseek-pool >>"$LOG_FILE" 2>&1 || return 10
            log "docker compose up -d --no-build deepseek-pool kimi-pool"
            "${COMPOSE[@]}" up -d --no-build "${POOL_SERVICES[@]}" >>"$LOG_FILE" 2>&1 || return 10
            ;;
        restart)
            log "docker compose restart Python-сервисов (образ не пересобирается)"
            "${COMPOSE[@]}" restart "${PYTHON_SERVICES[@]}" >>"$LOG_FILE" 2>&1 || return 10
            ;;
        *)
            log "ОШИБКА: неизвестный режим деплоя '$mode'"
            return 10
            ;;
    esac

    # nginx резолвит web через Docker DNS (resolver в nginx/default.conf), но
    # после пересоздания web полезно сразу перечитать конфиг/кэш имён, иначе
    # внешний /ai/ может отдавать 502 до истечения valid=10s (PR-gate).
    log "nginx -s reload"
    "${COMPOSE[@]}" exec -T nginx nginx -s reload >>"$LOG_FILE" 2>&1 \
        || "${COMPOSE[@]}" restart nginx >>"$LOG_FILE" 2>&1 || true

    log "python manage.py migrate"
    "${COMPOSE[@]}" exec -T web python manage.py migrate --noinput \
        >>"$LOG_FILE" 2>&1 || return 11

    log "python manage.py collectstatic"
    "${COMPOSE[@]}" exec -T web python manage.py collectstatic --noinput \
        >>"$LOG_FILE" 2>&1 || return 12

    return 0
}

# read_applied_migrations — применённые миграции ai.* из django_migrations.
# Возвращает 1, если запрос к БД не удался (отличаем от пустой свежей БД).
read_applied_migrations() {
    local out
    out="$("${COMPOSE[@]}" exec -T db sh -c \
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -F "." -c "select app, name from django_migrations"' \
        2>/dev/null)" || return 1
    printf '%s\n' "$out" | tr -d '\r' | sed -n '/^ai\./p' | sort -u
}

# warn_migrations_ahead OLD_REV — предупредить, что откат кода не откатил БД.
# Сравниваем ТОЛЬКО миграции, применённые этим деплоем (delta к baseline,
# снятому до build_and_start), иначе исторические переименования миграций
# в django_migrations давали бы вечные ложные срабатывания.
warn_migrations_ahead() {
    local rev="$1" applied known newly ahead
    if [ "${MIGRATIONS_BEFORE_OK:-0}" != "1" ]; then
        log "миграции: baseline БД до деплоя недоступен — проверку пропускаю"
        return 0
    fi

    applied="$(read_applied_migrations)" || {
        log "миграции: не удалось прочитать django_migrations — проверку пропускаю"
        return 0
    }
    known="$("${COMPOSE[@]}" exec -T web python manage.py showmigrations --list ai \
        2>/dev/null | awk '$1 ~ /^\[/ {print "ai." $2}' | sort -u)" || known=""

    if [ -z "$known" ]; then
        log "миграции: пустой граф $rev — проверку пропускаю"
        return 0
    fi

    newly="$(comm -13 <(printf '%s\n' "$MIGRATIONS_BEFORE") <(printf '%s\n' "$applied"))" || newly=""
    if [ -z "$newly" ]; then
        log "миграции: этот деплой не применял новых миграций — БД не впереди кода"
        return 0
    fi

    ahead="$(comm -23 <(printf '%s\n' "$newly") <(printf '%s\n' "$known"))" || ahead=""
    if [ -z "$ahead" ]; then
        log "миграции: все применённые этим деплоем миграции есть в графе $rev"
        return 0
    fi

    log "ВНИМАНИЕ: БД впереди откаченного кода $rev; этот деплой применил миграции, которых в нём нет:"
    printf '%s\n' "$ahead" | tee -a "$LOG_FILE"
    dlai_notify "⚠️ dl.ai: после отката на ${rev:0:12} в БД остались применённые миграции, которых нет в этом коде: $(printf '%s ' $ahead). Автоматически не откатываются."
}

# Baseline применённых миграций ДО этого релиза: по нему после отката
# считаем, какие миграции применил именно этот деплой (и не откатил откат).
MIGRATIONS_BEFORE=""
MIGRATIONS_BEFORE_OK=0
if MIGRATIONS_BEFORE="$(read_applied_migrations)"; then
    MIGRATIONS_BEFORE_OK=1
else
    log "миграции: baseline до деплоя недоступен — проверка «БД впереди кода» будет пропущена"
fi

build_rc=0
build_and_start "$DEPLOY_MODE" || build_rc=$?

health_rc=0
if [ "$build_rc" -eq 0 ]; then
    wait_health "$HEALTH_URL" "$HEALTH_TRIES" "$HEALTH_DELAY" || health_rc=$?
fi

if [ "$build_rc" -eq 0 ] && [ "$health_rc" -eq 0 ]; then
    log "Деплой успешен: $NEW_REV (режим $DEPLOY_MODE); health OK (контейнер healthy + хостовый curl)"
    # Не копим мусор: висячие образы и build cache сверх лимита (по умолчанию 3 ГБ).
    docker image prune -f >>"$LOG_FILE" 2>&1 || true
    docker builder prune -f --max-used-space="${DLAI_DEPLOY_BUILD_CACHE_KEEP:-3gb}" \
        >>"$LOG_FILE" 2>&1 || true
    exit 0
fi

# Контейнер жив, но хостовый чекер сломан. Это НЕ повод откатывать рабочий код.
if [ "$build_rc" -eq 0 ] && [ "$health_rc" -eq 21 ]; then
    log "ОШИБКА: контейнер web healthy, но хостовый health-чекер не проходит" \
        "(HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?})." \
        "Откат НЕ выполняю: сломана проверка/сеть, а не деплой."
    dlai_notify "⚠️ dl.ai: деплой ${NEW_REV:0:12} применён; контейнер healthy, но хостовый health-чекер не проходит (HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?}). Откат не выполнялся — проверьте no_proxy/прокси."
    exit 21
fi

if [ "$build_rc" -ne 0 ]; then
    log "Деплой не удался: стадия build/migrate/static (код $build_rc) — откат к $OLD_REV"
    dlai_notify "❌ dl.ai: деплой ${NEW_REV:0:12} не удался на стадии build/migrate/static (код $build_rc). Откатываюсь на ${OLD_REV:0:12}."
else
    log "Деплой не удался: health (код $health_rc) — откат к $OLD_REV"
    dlai_notify "❌ dl.ai: деплой ${NEW_REV:0:12} не прошёл health (код $health_rc). Откатываюсь на ${OLD_REV:0:12}."
fi

if ! git reset --hard "$OLD_REV" >>"$LOG_FILE" 2>&1; then
    log "ОШИБКА: git reset --hard $OLD_REV не удался — откат невозможен, нужен ручной разбор"
    dlai_notify "🚨 dl.ai: не удалось вернуть код на ${OLD_REV:0:12} (git reset --hard). Нужен ручной разбор."
    exit 31
fi

rbuild_rc=0
build_and_start "$DEPLOY_MODE" || rbuild_rc=$?

if [ "$rbuild_rc" -eq 0 ]; then
    warn_migrations_ahead "$OLD_REV"
fi

rhealth_rc=0
if [ "$rbuild_rc" -eq 0 ]; then
    wait_health "$HEALTH_URL" "$HEALTH_TRIES" "$HEALTH_DELAY" || rhealth_rc=$?
fi

if [ "$rbuild_rc" -eq 0 ] && [ "$rhealth_rc" -eq 0 ]; then
    log "Откат выполнен, health OK ($OLD_REV)." \
        "ВНИМАНИЕ: миграции БД автоматически не откатываются."
    dlai_notify "↩️ dl.ai: откат на ${OLD_REV:0:12} выполнен, health OK. Миграции БД автоматически не откатываются."
    exit 30
fi

if [ "$rbuild_rc" -eq 0 ] && [ "$rhealth_rc" -eq 21 ]; then
    log "ОШИБКА: после отката контейнер healthy, но хостовый чекер не проходит" \
        "(HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?})." \
        "Сервис, вероятно, работает; нужен разбор чекера (no_proxy/прокси)."
    dlai_notify "🚨 dl.ai: после отката на ${OLD_REV:0:12} контейнер healthy, но хостовый health-чекер не проходит. Сервис, вероятно, жив; чините чекер (no_proxy/прокси)."
    exit 31
fi

if [ "$rbuild_rc" -ne 0 ]; then
    log "ОШИБКА: откат не собрался/не запустился (код $rbuild_rc) — нужен ручной разбор"
    dlai_notify "🚨 dl.ai: откат на ${OLD_REV:0:12} не собрался/не запустился (код $rbuild_rc: build/migrate/static). Нужен ручной разбор."
else
    log "ОШИБКА: откат собрался, но health не прошёл (код $rhealth_rc) — нужен ручной разбор"
    dlai_notify "🚨 dl.ai: откат на ${OLD_REV:0:12} собрался, но health не прошёл (код $rhealth_rc). Нужен ручной разбор."
fi
exit 31
