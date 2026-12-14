#!/usr/bin/env bash
#
# notify.sh — best-effort Telegram-алерты деплоя/мониторинга.
#
# Подключается через `source`; сам по себе не запускается.
# Секреты берутся из окружения или из backup.env (chmod 600, вне git),
# как в scripts/backup_runner.sh. Если секретов нет — молча выходим:
# деплой не должен падать из-за недоступного уведомления.

dlai_notify() {
    local text="$1" env_file token chat
    env_file="${DLAI_TG_ENV_FILE:-${PROJECT_DIR:-/home/archi/dlai}/backup.env}"

    token="${TG_BOT_TOKEN:-}"
    chat="${TG_CHAT_ID:-}"
    if [ -z "$token" ] && [ -r "$env_file" ]; then
        token="$(sed -n 's/^TG_BOT_TOKEN=//p' "$env_file" 2>/dev/null | head -n1 | tr -d '"')"
    fi
    if [ -z "$chat" ] && [ -r "$env_file" ]; then
        chat="$(sed -n 's/^TG_CHAT_ID=//p' "$env_file" 2>/dev/null | head -n1 | tr -d '"')"
    fi

    [ -n "$token" ] && [ -n "$chat" ] || return 0

    # api.telegram.org доступен с этого хоста только через прокси: здесь
    # --noproxy НЕЛЬЗЯ (в отличие от localhost-health в scripts/lib/health.sh).
    curl -sS --max-time 15 -X POST \
        "https://api.telegram.org/bot${token}/sendMessage" \
        --data-urlencode "chat_id=${chat}" \
        --data-urlencode "text=${text}" >/dev/null 2>&1 || true

    return 0
}
