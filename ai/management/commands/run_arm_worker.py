"""Worker-контейнер для batch-прогонов ARM («Реши задачу»).

Web-процесс ставит задание в Redis-очередь ``arm`` и отдаёт UI run_id.
Этот процесс резолвит модели, создаёт локальный live-job и выполняет
существующий ``_run_batch_job_worker``. Прогресс/пауза/отмена читаются из
БД, поэтому web может поллить статус без доступа к памяти worker’а.

Запуск в compose: сервис ``arm-worker``.
"""

from __future__ import annotations

import logging
import signal
import threading
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from ai.services.job_queue import ack, mark_worker_alive, requeue_processing, reserve

logger = logging.getLogger(__name__)
QUEUE = "arm"


class Command(BaseCommand):
    help = "Выполнять batch-прогоны ARM из Redis-очереди."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Взять одно задание и выйти.")

    def _ordered_models(self, model_keys):
        from ai.services.model_health import get_runtime_model_handlers, is_arm_solve_model

        handlers = get_runtime_model_handlers()
        models = []
        for key in model_keys or ():
            key = str(key or "").strip()
            if not key or key not in handlers or not is_arm_solve_model(key):
                continue
            models.append({
                "key": key,
                "title": handlers[key]["title"],
                "handler": handlers[key]["handler"],
            })
        return models

    def _execute(self, payload):
        from ai.runners.arm_runner import (
            _jobs,
            _jobs_lock,
            _make_batch_job,
            _run_batch_job_worker,
            _update_job,
        )
        from ai.models import AIModelTestRun

        run_id = payload["run_id"]
        models = self._ordered_models(payload.get("model_keys"))
        if not models:
            AIModelTestRun.objects.filter(run_id=run_id).update(
                status=AIModelTestRun.STATUS_FAILED,
                error_message="Нет доступных моделей для solve.",
            )
            return
        run_params = payload.get("run_params") or {}
        job = _make_batch_job(
            run_id=run_id,
            user_id=payload.get("user_id"),
            run_type=payload.get("run_type") or AIModelTestRun.RUN_TYPE_BATCH,
            prompt_attempts=payload.get("prompt_attempts") or 0,
            ordered_models=models,
            total_pairs=len(payload.get("node_ids") or ()) * len(models),
            run_name=payload.get("run_name") or "",
            topic_id=payload.get("topic_id"),
            topic_name=payload.get("topic_name") or "",
            run_params=run_params,
            now_ts=time.time(),
            executor=AIModelTestRun.EXECUTOR_WORKER,
        )
        with _jobs_lock:
            _jobs[run_id] = job
        _update_job(
            run_id,
            total_pairs=job["total_pairs"],
            current_model_key=models[0]["key"],
            current_model_title=models[0]["title"],
        )
        kwargs = {
            key: value for key, value in payload.items()
            if key not in ("run_id", "node_ids", "model_keys", "user_id", "session_id")
        }
        try:
            _run_batch_job_worker(
                run_id,
                payload.get("node_ids") or [],
                models,
                payload.get("user_id"),
                payload.get("session_id") or "",
                **kwargs,
            )
        finally:
            with _jobs_lock:
                _jobs.pop(run_id, None)

    def handle(self, *args, **options):
        stop = {"flag": False}

        def _stop(signum, frame):  # noqa: ARG001
            stop["flag"] = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        def _heartbeat():
            while not stop["flag"]:
                mark_worker_alive(QUEUE)
                time.sleep(30)

        mark_worker_alive(QUEUE)
        threading.Thread(target=_heartbeat, name="arm-worker-heartbeat", daemon=True).start()

        requeued = requeue_processing(QUEUE)
        if requeued:
            logger.warning("ARM worker: восстановлено заданий: %s", requeued)
        # Прогоны, потерянные при прошлом рестарте (нет ни в Redis, ни heartbeat),
        # помечаем failed сразу, не дожидаясь, пока пользователь откроет страницу.
        from ai.runners.arm_runner import reap_lost_worker_runs

        reaped = reap_lost_worker_runs(QUEUE)
        if reaped:
            logger.warning("ARM worker: помечено потерянных прогонов: %s", reaped)
        self.stdout.write(self.style.SUCCESS("ARM worker запущен."))

        while not stop["flag"]:
            close_old_connections()
            item = reserve(timeout=5, queue=QUEUE)
            if item is None:
                if options["once"]:
                    break
                continue
            raw, payload = item
            run_id = payload.get("run_id") or "?"
            try:
                from django.utils import timezone

                from ai.models import AIModelTestRun

                AIModelTestRun.objects.filter(run_id=run_id).update(
                    heartbeat_at=timezone.now(),
                )
                self._execute(payload)
            except Exception as exc:  # noqa: BLE001 — worker не должен падать
                logger.exception("ARM worker: задание %s упало", run_id)
                try:
                    from django.utils import timezone

                    from ai.models import AIModelTestRun

                    AIModelTestRun.objects.filter(
                        run_id=run_id, status=AIModelTestRun.STATUS_RUNNING,
                    ).update(
                        status=AIModelTestRun.STATUS_FAILED,
                        finished_at=timezone.now(),
                        error_message=str(exc)[:2000],
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("ARM worker: не удалось пометить run failed")
            finally:
                ack(raw, QUEUE)
                close_old_connections()
            if options["once"]:
                break

        self.stdout.write(self.style.SUCCESS("ARM worker остановлен."))
