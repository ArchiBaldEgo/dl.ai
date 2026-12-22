#!/bin/bash
#
# health_check.sh — Мониторинг dl.ai проекта с авторекавери.
#
# Проверяет health каждые 60 секунд. Основной критерий — health самого
# контейнера web (docker inspect); хостовый curl — дополнительный сигнал.
# Если контейнер не healthy 3 раза подряд — перезапускает контейнеры и
# отправляет уведомление в Telegram.
#
# Отдельно различаются две ситуации:
#   * контейнер unhealthy/missing → это сервис, перезапускаем;
#   * контейнер healthy, но хостовый curl не проходит → это сломанный
#     чекер/прокси/no_proxy, НЕ перезапускаем (иначе — шторм рестартов,
#     как в инциденте 2026-12-14), только уведомляем.
#
# Запуск: nohup /home/vlad/v0.9/health_check.sh &>/dev/null &
#         (путь можно переопределить через DLAI_PROJECT_DIR)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${DLAI_PROJECT_DIR:-/home/vlad/v0.9}"
HEALTH_URL="${DLAI_HEALTH_URL:-http://localhost:8000/health}"
FAIL_THRESHOLD=3
POLL_INTERVAL=60
LOG_FILE="${DLAI_HEALTH_LOG:-$PROJECT_DIR/backups/health_check.log}"
COMPOSE=(docker compose --env-file "$PROJECT_DIR/.env")

mkdir -p "$(dirname "$LOG_FILE")"

log() {
    echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"
}

# shellcheck source=scripts/lib/health.sh
. "$SCRIPT_DIR/scripts/lib/health.sh"
# shellcheck source=scripts/lib/notify.sh
. "$SCRIPT_DIR/scripts/lib/notify.sh"

do_restart() {
    log "RESTART: starting emergency restart..."
    dlai_notify "🚨 dl.ai не отвечает на health-check. Перезапускаю проект..."

    cd "$PROJECT_DIR"
    "${COMPOSE[@]}" down >> "$LOG_FILE" 2>&1 || true
    "${COMPOSE[@]}" up -d --build >> "$LOG_FILE" 2>&1 || true

    # Ждём поднятия
    sleep 30

    # Миграции и статика
    "${COMPOSE[@]}" exec -T web python manage.py migrate >> "$LOG_FILE" 2>&1 || true
    "${COMPOSE[@]}" exec -T web python manage.py collectstatic --noinput >> "$LOG_FILE" 2>&1 || true

    # Проверяем здоровье: контейнеру после старта нужно до ~3 минут
    # (healthcheck start_period 180s), поэтому 24 попытки по 10 секунд.
    local rc=0
    wait_health "$HEALTH_URL" 24 10 || rc=$?

    if [ "$rc" -eq 0 ]; then
        log "RESTART: Success — project is healthy"
        dlai_notify "✅ dl.ai перезапущен и работает нормально."
    elif [ "$rc" -eq 21 ]; then
        log "RESTART: container healthy, но хостовый чекер не проходит (HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?})"
        dlai_notify "⚠️ dl.ai перезапущен, контейнер healthy, но хостовый health-чекер не проходит. Проверьте no_proxy/прокси; сервис, вероятно, работает."
    else
        log "RESTART: FAILED — still unhealthy after restart (код $rc)"
        dlai_notify "❌ dl.ai НЕ поднялся после перезапуска (код $rc). Нужен ручной заход."
    fi
}

log "health_check started — monitoring $HEALTH_URL every ${POLL_INTERVAL}s"

fail_count=0
host_fail_count=0

while true; do
    status="$(container_health web)"

    case "$status" in
        healthy)
            if host_health_probe "$HEALTH_URL"; then
                if [ "$fail_count" -gt 0 ] || [ "$host_fail_count" -gt 0 ]; then
                    log "Recovered after $fail_count failures / $host_fail_count host-check failures"
                fi
                fail_count=0
                host_fail_count=0
            else
                # Контейнер жив: перезапуск не поможет, сломан хостовый чекер.
                host_fail_count=$((host_fail_count + 1))
                fail_count=0
                log "HOST CHECK FAILED ($host_fail_count): container healthy, но curl не прошёл (HTTP ${HEALTH_HTTP_CODE:-?}, exit ${HEALTH_CURL_EXIT:-?}): ${HEALTH_BODY:-<пусто>}"
                if [ "$host_fail_count" -eq 1 ]; then
                    dlai_notify "⚠️ dl.ai: контейнер healthy, но хостовый health-чекер не проходит (HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?}). Перезапуск не выполняю — проверьте no_proxy/прокси."
                fi
            fi
            ;;
        starting)
            # Контейнер ещё стартует — это не отказ.
            log "Health check: container web starting — ждём"
            ;;
        *)
            host_fail_count=0
            fail_count=$((fail_count + 1))
            log "Health check FAILED ($fail_count/$FAIL_THRESHOLD): container web: $status"

            if [ "$fail_count" -ge "$FAIL_THRESHOLD" ]; then
                log "Threshold reached — triggering restart"
                do_restart
                fail_count=0
            fi
            ;;
    esac

    sleep "$POLL_INTERVAL"
done
