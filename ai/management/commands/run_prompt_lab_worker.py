"""Worker-контейнер для прогонов «В чём ошибка?».

Web-процесс ставит задание в Redis-очередь и сразу отдаёт UI run_id.
Этот процесс берёт задания по одному и выполняет существующий
последовательный конвейер ``_run_sequential`` (detect → fix → DL), поэтому
Daphne не занят долгими прогонами.

Запуск в compose: сервис ``prompt-lab-worker``.
"""

from __future__ import annotations

import logging
import signal
import threading
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from ai.services.job_queue import (
    ack,
    mark_worker_alive,
    requeue_processing,
    reserve,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Выполнять задания лаборатории промптов из Redis-очереди."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once", action="store_true",
            help="Взять максимум одно задание и выйти (для отладки).",
        )

    def handle(self, *args, **options):
        stop = {"flag": False}

        def _stop(signum, frame):  # noqa: ARG001
            stop["flag"] = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        def _heartbeat():
            while not stop["flag"]:
                mark_worker_alive()
                time.sleep(30)

        mark_worker_alive()
        threading.Thread(
            target=_heartbeat, name="prompt-lab-worker-heartbeat", daemon=True,
        ).start()

        requeued = requeue_processing()
        if requeued:
            logger.warning("Prompt lab worker: восстановлено заданий: %s", requeued)
        self.stdout.write(self.style.SUCCESS("Prompt lab worker запущен."))

        while not stop["flag"]:
            close_old_connections()
            item = reserve(timeout=5)
            if item is None:
                if options["once"]:
                    break
                continue
            raw, payload = item
            run_id = payload.get("run_id") or "?"
            try:
                from django.utils import timezone

                from ai.models import PromptLabRun

                # Задание могло пролежать в очереди: сразу отмечаем heartbeat,
                # чтобы web не счёл прогон потерянным до начала работы.
                PromptLabRun.objects.filter(run_id=run_id).update(
                    heartbeat_at=timezone.now(),
                )
                from ai.runners.prompt_lab_runner import _run_sequential

                _run_sequential(
                    run_pk=payload["run_pk"],
                    run_id=payload["run_id"],
                    case_ids=payload.get("case_ids") or [],
                    model_keys=payload.get("model_keys") or [],
                    prompt_id=payload.get("prompt_id") or "",
                    session_id=payload.get("session_id") or "",
                )
            except Exception as exc:  # noqa: BLE001 — worker не должен падать
                logger.exception("Prompt lab worker: задание %s упало", run_id)
                try:
                    from django.utils import timezone

                    from ai.models import PromptLabRun

                    PromptLabRun.objects.filter(
                        run_id=run_id, status=PromptLabRun.STATUS_RUNNING,
                    ).update(
                        status=PromptLabRun.STATUS_FAILED,
                        finished_at=timezone.now(),
                        error_message=str(exc)[:2000],
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("Prompt lab worker: не удалось пометить run failed")
            finally:
                ack(raw)
                close_old_connections()
            if options["once"]:
                break

        self.stdout.write(self.style.SUCCESS("Prompt lab worker остановлен."))
