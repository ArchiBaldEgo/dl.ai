#!/usr/bin/env bash
#
# health.sh — общие проверки здоровья для deploy.sh / scripts/health_check.sh.
#
# Подключается через `source`; сам по себе не запускается.
#
# Зачем отдельная библиотека:
#   * health-проверка обязана обходить HTTP_PROXY (--noproxy): в systemd
#     /etc/environment задаёт прокси без no_proxy, и curl к 127.0.0.1:8000
#     уходил в корпоративный прокси, получал 400 и «health не поднимался»
#     (инцидент 2026-12-14: 6 часов откатов и пересоздания контейнеров);
#   * основной критерий — health самого контейнера (docker inspect), а не
#     хостовый curl: он выполняется в правильном netns/окружении;
#   * один код проверки = один набор тестов (scripts/tests/test_deploy_scripts.sh).

# Вызывающий скрипт может определить свой log() до source; иначе — в stdout.
if ! declare -F log >/dev/null 2>&1; then
    log() { printf '[health] %s\n' "$*"; }
fi

# host_health_probe URL — GET с обходом прокси.
# Заполняет HEALTH_HTTP_CODE, HEALTH_CURL_EXIT, HEALTH_BODY.
# Возвращает 0, только если HTTP 200.
host_health_probe() {
    local url="$1" tmp code rc
    tmp="$(mktemp)"
    code="$(curl --noproxy '*' -sS --max-time 10 -o "$tmp" -w '%{http_code}' "$url" \
        2>>"${LOG_FILE:-/dev/null}")" && rc=0 || rc=$?
    HEALTH_HTTP_CODE="$code"
    HEALTH_CURL_EXIT="$rc"
    HEALTH_BODY="$(head -c 200 "$tmp" 2>/dev/null | tr '\r\n' '  ')"
    rm -f "$tmp"
    [ "$rc" -eq 0 ] && [ "$code" = "200" ]
}

# container_health [SERVICE] — статус health из Docker:
# healthy / unhealthy / starting / missing / unknown.
# Использует глобальный массив COMPOSE (docker compose --env-file ...).
container_health() {
    local service="${1:-web}" cid status
    cid="$("${COMPOSE[@]}" ps -q "$service" 2>/dev/null | head -n1)" || cid=""
    if [ -z "$cid" ]; then
        printf 'missing'
        return 0
    fi
    status="$(docker inspect --format \
        '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
        "$cid" 2>/dev/null)" || status="unknown"
    printf '%s' "${status:-unknown}"
}

# wait_health URL TRIES DELAY
# Ждёт, пока контейнер web станет healthy, затем проверяет хостовый URL.
# Коды: 0  — всё хорошо;
#      20  — контейнер не стал healthy (проблема деплоя);
#      21  — контейнер healthy, но хостовый curl стабильно не проходит
#            (проблема чекера/прокси/сети, НЕ деплоя).
wait_health() {
    local url="$1" tries="$2" delay="$3"
    local i status host_fail_streak=0

    for ((i = 1; i <= tries; i++)); do
        status="$(container_health web)"

        if [ "$status" = "healthy" ]; then
            if host_health_probe "$url"; then
                if [ "$host_fail_streak" -gt 0 ]; then
                    log "health: хостовый curl восстановился после $host_fail_streak неудач"
                fi
                return 0
            fi

            host_fail_streak=$((host_fail_streak + 1))
            if (( i == 1 || i % 12 == 0 || host_fail_streak == 3 )); then
                log "health: контейнер web healthy, но хостовый curl не прошёл" \
                    "(HTTP ${HEALTH_HTTP_CODE:-?}, curl exit ${HEALTH_CURL_EXIT:-?};" \
                    "попытка $i/$tries): ${HEALTH_BODY:-<пусто>}"
            fi
            if [ "$host_fail_streak" -ge 3 ]; then
                log "health: контейнер healthy, хостовый чекер стабильно не проходит —" \
                    "это сломанный чекер/сеть, а не деплой"
                return 21
            fi
        else
            host_fail_streak=0
            if (( i == 1 || i % 12 == 0 )); then
                log "health: контейнер web: $status (попытка $i/$tries)"
            fi
        fi

        sleep "$delay"
    done

    return 20
}
