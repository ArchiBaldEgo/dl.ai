"""Worker-контейнер для очереди пакетной проверки исходников (Pangram).

Раньше очередь крутилась daemon-потоком в web (``ai/apps.py``). Теперь web
только принимает задачи, а этот процесс берёт их из БД. Очередь защищена
PostgreSQL advisory lock, поэтому безопасно запускать несколько worker’ов.
"""

from __future__ import annotations

import logging
import signal
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from ai.services.check_ai_queue import process_next_file

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Выполнять очередь пакетной проверки исходников на ИИ."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Обработать максимум один файл.")

    def handle(self, *args, **options):
        stop = {"flag": False}

        def _stop(signum, frame):  # noqa: ARG001
            stop["flag"] = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        self.stdout.write(self.style.SUCCESS("Check-AI worker запущен."))

        while not stop["flag"]:
            close_old_connections()
            try:
                processed = process_next_file()
            except Exception:  # noqa: BLE001 — worker не должен падать
                logger.exception("Check-AI worker: ошибка обработки очереди")
                connection.close()
                processed = False
                time.sleep(10)
            if options["once"]:
                break
            if not processed:
                time.sleep(2)

        self.stdout.write(self.style.SUCCESS("Check-AI worker остановлен."))
