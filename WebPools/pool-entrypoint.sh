#!/usr/bin/env bash
# Общий entrypoint бот-пулов.
#
# В локальной сборке Chromium в образ не скачивается (нет прокси), поэтому
# при наличии хостового кэша копируем его в /opt/puppeteer-runtime. В prod
# Chromium уже лежит в образе — копирование не выполняется.
set -e

if [ ! -e /opt/puppeteer-runtime/chrome ] && [ -d /host-puppeteer-cache/chrome ]; then
    mkdir -p /opt/puppeteer-runtime
    cp -r /host-puppeteer-cache/. /opt/puppeteer-runtime/
fi

exec "$@"
