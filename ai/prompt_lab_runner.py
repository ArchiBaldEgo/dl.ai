"""Раннер лаборатории промптов режима «В чём ошибка?».

Лаборатория прогоняет production-сборку сообщения (``MessageComposer``,
``type=3``) по базе ошибочных программ и считает детерминированные метрики по
служебной строке ``КОДЫ:`` (``ai/grading.py``). Дополнительные ступени:
фиксер (правит код по списку детектора) и DL-тест исправленного кода.

Модель потоков: ОДИН последовательный worker на прогон (задача → программа →
модель), как пакетное решение «Реши задачу». Пауза проверяется на границах
шагов, отмена — там же и в поллинге DL. ``PromptLabRun``/``PromptLabResult`` —
источник правды; ``_LAB_JOBS`` — только live-прогресс.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import uuid

from django.db import close_old_connections, transaction
from django.utils import timezone

from .arm_runner import (
    _clean_model_text,
    _extract_model_response,
    _extract_prompt_tokens,
    _is_model_error,
    _test_solution_on_dl,
)
from .dl_api_client import (
    DLUnauthorizedError,
    dl_failure_reason_from_comment,
    dl_verdict_from_comment,
)
from .grading import aggregate_error_code_metrics, compare_error_codes, parse_error_codes
from .models import (
    AIRequestLog,
    FindErrorCase,
    FindErrorCaseGroup,
    Prompt,
    PromptLabResult,
    PromptLabRun,
)
from .model_clients.history import ConversationHistory
from .model_health import get_runtime_model_handlers, is_arm_solve_model
from .services.auth import get_user_identity_for_log
from .services.dl_test_data import fetch_failed_test_data
from .services.find_error_catalog import build_eval_suffix
from .services.find_error_repair import (
    _code_fence,
    build_repair_message,
    detector_error_text,
    extract_fixed_code,
    is_noop,
    labels_error_text,
)
from .services.message_composer import MessageComposer
from asgiref.sync import async_to_sync

logger = logging.getLogger(__name__)

PROMPT_LAB_MAX_CASES = 200
PROMPT_LAB_MAX_MODELS = 5
_MODEL_MAX_ATTEMPTS = 2
_ORPHAN_GRACE_SECONDS = 60
# Worker обновляет heartbeat на каждой ячейке/шаге; тяжёлый DL-поллинг может
# занимать минуты, поэтому запас больше, чем у inline-потока.
_WORKER_ORPHAN_GRACE_SECONDS = 900
_PAUSE_POLL_SECONDS = 0.5
_CODES_LINE_RE = re.compile(r"^\s*коды\s*:", re.IGNORECASE | re.MULTILINE)
_RAW_CODE_TOKEN_RE = re.compile(r"\d+")

_LAB_JOBS: dict[str, dict] = {}
_LAB_LOCK = threading.Lock()
_HISTORY = ConversationHistory()
_UI_LANGUAGE_NAMES = {
    "ru": "Russian",
    "en": "English",
    "fr": "Français",
    "Russian": "Russian",
    "English": "English",
    "Français": "Français",
}


class PromptLabError(ValueError):
    """Некорректные параметры запуска (вью превращает в 400 JSON)."""


def _ui_language_name(value: str) -> str:
    return _UI_LANGUAGE_NAMES.get((value or "ru").strip(), "Russian")


def _update_job(run_id: str, **kwargs):
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is None:
            return
        job.update(kwargs)
        job["updated_at_ts"] = time.time()


def _bump_job(run_id: str, *, model_key: str, error: bool = False):
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is None:
            return
        job["done"] = job.get("done", 0) + 1
        if error:
            job["errors"] = job.get("errors", 0) + 1
        model = job.get("models", {}).get(model_key)
        if model is not None:
            model["done"] = model.get("done", 0) + 1
            if error:
                model["errors"] = model.get("errors", 0) + 1
        job["updated_at_ts"] = time.time()


def _db_run_status(run_id: str) -> str:
    """Статус прогона из БД — для worker-процесса без локального ``_LAB_JOBS``."""
    return (
        PromptLabRun.objects.filter(run_id=run_id)
        .values_list("status", flat=True)
        .first()
        or ""
    )


def _is_cancel_requested(run_id: str) -> bool:
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            return bool(job.get("cancel"))
    return _db_run_status(run_id) == PromptLabRun.STATUS_CANCELLED


def _is_pause_requested(run_id: str) -> bool:
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            return bool(job.get("pause"))
    return _db_run_status(run_id) == PromptLabRun.STATUS_PAUSED


def _should_stop(run_id: str) -> bool:
    """Остановиться совсем: cancel или прерванный DL-этап."""
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            return bool(job.get("cancel") or job.get("dl_abort"))
    return _db_run_status(run_id) == PromptLabRun.STATUS_CANCELLED


def _wait_if_paused(run_id: str) -> bool:
    """Ждать снятия паузы; True — можно продолжать, False — отмена."""
    last_beat = 0.0
    while _is_pause_requested(run_id) and not _is_cancel_requested(run_id):
        now = time.monotonic()
        if now - last_beat > 30:
            PromptLabRun.objects.filter(run_id=run_id).update(heartbeat_at=timezone.now())
            last_beat = now
        time.sleep(_PAUSE_POLL_SECONDS)
    return not _is_cancel_requested(run_id)


def _set_db_status(run_id: str, status: str):
    PromptLabRun.objects.filter(run_id=run_id, status__in=(
        PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED,
    )).update(status=status)


def _save_progress(run_id: str, *, done=None, total=None, case_ref=None, model_key=None):
    values = {}
    if done is not None:
        values["queue_done"] = done
    if total is not None:
        values["queue_total"] = total
    if case_ref is not None:
        values["current_case_ref"] = case_ref
    if model_key is not None:
        values["current_model_key"] = model_key
    if values:
        values["heartbeat_at"] = timezone.now()
        PromptLabRun.objects.filter(
            run_id=run_id,
            status__in=(PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED),
        ).update(**values)


def _resolve_models(model_keys) -> list[dict]:
    handlers = get_runtime_model_handlers()
    models = []
    for key in model_keys or ():
        key = str(key or "").strip()
        if not key or not is_arm_solve_model(key):
            continue
        entry = handlers.get(key)
        if entry is None:
            continue
        models.append({"key": key, "title": entry["title"], "handler": entry["handler"]})
    if not models:
        raise PromptLabError("Не выбрано ни одной доступной модели.")
    if len(models) > PROMPT_LAB_MAX_MODELS:
        raise PromptLabError(
            f"За один прогон можно выбрать не более {PROMPT_LAB_MAX_MODELS} моделей."
        )
    return models


def _resolve_fixer(fixer_mode: str, fixer_model_key: str, detector_models):
    """Модель фиксера: (mode, model_dict | None).

    ``same_model`` — берём модель детектора ячейки; ``fixed_model`` — ровно
    одна выбранная модель; ``oracle`` — модель детектора (или фиксированная,
    если указана), но на вход фиксеру идут эталонные метки.
    """
    mode = (fixer_mode or PromptLabRun.FIXER_SAME).strip()
    if mode not in dict(PromptLabRun.FIXER_MODE_CHOICES):
        raise PromptLabError("Неизвестный режим фиксера.")
    if mode == PromptLabRun.FIXER_ORACLE:
        if fixer_model_key:
            models = _resolve_models([fixer_model_key])
            return mode, models[0]
        return mode, None
    if mode == PromptLabRun.FIXER_FIXED:
        models = _resolve_models([fixer_model_key])
        if len(models) != 1:
            raise PromptLabError("Выберите одну модель фиксера.")
        return mode, models[0]
    return mode, None


def _session_fingerprint(session_id: str) -> str:
    return hashlib.sha256((session_id or "").encode("utf-8")).hexdigest() if session_id else ""


def run_scope_names(run: PromptLabRun) -> tuple[str, str]:
    """(язык, тема) прогона: снимок полей, иначе — из групп его кейсов.

    Нужно и странице «Процессы», и журналу запросов: старые прогоны до
    появления полей-снимков восстанавливаются по case_ids.
    """
    languages = [run.language_name] if run.language_name else []
    topics = [run.topic_name] if run.topic_name else []
    if (not languages or not topics) and run.case_ids:
        groups = list(
            FindErrorCaseGroup.objects
            .filter(cases__pk__in=run.case_ids)
            .select_related("programming_language")
            .distinct()
        )
        if not languages:
            languages = sorted({
                group.programming_language.language_name
                for group in groups if group.programming_language_id
            })
        if not topics:
            topics = sorted({
                (group.topic_name or "").strip()
                for group in groups if (group.topic_name or "").strip()
            })
    return ", ".join(languages) or "—", ", ".join(topics) or "Без темы"


def _raw_unknown_codes(raw_text: str) -> list[int]:
    """Числа из последней строки КОДЫ, которых нет в каталоге."""
    from .services.find_error_catalog import valid_error_codes

    allowed = valid_error_codes()
    matches = list(re.finditer(r"^\s*коды\s*:\s*(.+?)\s*$", raw_text or "", re.IGNORECASE | re.MULTILINE))
    if not matches:
        return []
    raw = matches[-1].group(1)
    return sorted({
        int(token) for token in _RAW_CODE_TOKEN_RE.findall(raw)
        if int(token) not in allowed
    })


def _resolve_prompt(prompt_id):
    """(prompt_obj | None, prompt_name, prompt_text, base_text, snapshot_id).

    ``prompt_id`` пустой/None — только общий промпт режима. Строка
    ``shared_<pk>`` допустима: так же работает production-резолвер.
    """
    from .models import SharedPrompt

    base = SharedPrompt.objects.filter(mode="find_error").first()
    base_text = (base.prompt_text_ru if base is not None else "") or ""
    if prompt_id in (None, "", 0, "0"):
        return None, "", "", base_text, None
    text_id = str(prompt_id)
    if text_id.startswith("shared_"):
        try:
            shared = SharedPrompt.objects.get(pk=int(text_id.split("_", 1)[1]))
        except (ValueError, SharedPrompt.DoesNotExist):
            raise PromptLabError("Общий промпт не найден.") from None
        if shared.mode and shared.mode != "find_error":
            raise PromptLabError("Общий промпт относится к другому режиму.")
        return None, str(shared), shared.prompt_text_ru or "", base_text, None
    try:
        prompt = Prompt.objects.get(pk=int(prompt_id))
    except (ValueError, TypeError, Prompt.DoesNotExist):
        raise PromptLabError("Промпт не найден.") from None
    if prompt.mode and prompt.mode != "find_error":
        raise PromptLabError("Промпт относится к другому режиму (нужен find_error).")
    return prompt, str(prompt), prompt.prompt_text_ru or "", base_text, prompt.pk


def start_prompt_lab_run(
    *,
    user,
    case_ids,
    model_keys,
    prompt_id=None,
    ui_language="ru",
    include_eval_suffix=True,
    run_params=None,
    pipeline=PromptLabRun.PIPELINE_DETECT,
    fixer_mode=PromptLabRun.FIXER_SAME,
    fixer_model_key="",
    max_repair_attempts=1,
    reference_mode=PromptLabRun.REFERENCE_AUTO,
    session_id="",
    source_kind="manual",
    import_batch=None,
    executor="auto",
    run_name="",
) -> PromptLabRun:
    """Проверить параметры, создать прогон и запустить последовательный worker."""
    ids = []
    for value in case_ids or ():
        try:
            pk = int(value)
        except (TypeError, ValueError):
            continue
        if pk not in ids:
            ids.append(pk)
    if not ids:
        raise PromptLabError("Не выбрано ни одного кейса.")
    if len(ids) > PROMPT_LAB_MAX_CASES:
        raise PromptLabError(
            f"За один прогон можно взять не более {PROMPT_LAB_MAX_CASES} кейсов."
        )
    cases_qs = (
        FindErrorCase.objects.filter(pk__in=ids)
        .exclude(status=FindErrorCase.STATUS_DISABLED)
        .select_related("group", "group__programming_language")
        .prefetch_related("labels")
    )
    if reference_mode == PromptLabRun.REFERENCE_REQUIRE:
        cases_qs = cases_qs.exclude(group__reference_code="")
    cases = list(cases_qs)
    if not cases:
        raise PromptLabError("Выбранные кейсы не найдены или отключены.")
    order = {pk: index for index, pk in enumerate(ids)}
    cases.sort(key=lambda case: order.get(case.pk, 0))

    if pipeline not in dict(PromptLabRun.PIPELINE_CHOICES):
        raise PromptLabError("Неизвестный режим прогона.")
    if reference_mode not in dict(PromptLabRun.REFERENCE_MODE_CHOICES):
        raise PromptLabError("Неизвестный режим правильной программы.")
    if pipeline != PromptLabRun.PIPELINE_DETECT and not 0 < int(max_repair_attempts or 0) <= 3:
        raise PromptLabError("Число попыток исправления должно быть от 1 до 3.")

    models = _resolve_models(model_keys)
    if pipeline == PromptLabRun.PIPELINE_DETECT:
        fixer_mode, fixer_model = PromptLabRun.FIXER_SAME, None
    else:
        fixer_mode, fixer_model = _resolve_fixer(fixer_mode, fixer_model_key, models)
    prompt, prompt_name, prompt_text, base_text, prompt_snapshot_id = _resolve_prompt(prompt_id)

    if pipeline != PromptLabRun.PIPELINE_DETECT:
        from .services.find_error_repair import load_repair_prompt

        # Язык прогона определяется кейсами (страница фильтрует их по языку).
        fixer_extension = (cases[0].group.file_extension or ".mpc").strip().lower()
        fixer_prompt_text = load_repair_prompt(fixer_extension)
    else:
        fixer_prompt_text = ""

    # Исполнитель: worker-контейнер (если включён env) или поток web.
    requested_executor = (executor or "auto").strip().lower()
    if requested_executor not in ("auto", "inline", "worker"):
        requested_executor = "auto"
    if requested_executor == "auto":
        worker_enabled = (
            os.getenv("AI_PROMPT_LAB_WORKER", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if worker_enabled:
            from .services.job_queue import worker_alive

            # Нет живого worker (не запущен/упал) — не оставляем run в очереди.
            requested_executor = "worker" if worker_alive() else "inline"
        else:
            requested_executor = "inline"

    languages = sorted({
        case.group.programming_language.language_name
        for case in cases
        if case.group.programming_language_id
    })
    topics = sorted({
        (case.group.topic_name or "").strip()
        for case in cases
        if (case.group.topic_name or "").strip()
    })

    run = PromptLabRun.objects.create(
        run_id=uuid.uuid4().hex,
        run_name=(run_name or "").strip()[:255],
        language_name=", ".join(languages)[:255],
        topic_name=", ".join(topics)[:255],
        user=user if getattr(user, "is_authenticated", False) else None,
        status=PromptLabRun.STATUS_RUNNING,
        prompt=prompt,
        prompt_id_snapshot=prompt_snapshot_id,
        prompt_name=prompt_name,
        prompt_text=prompt_text,
        base_prompt_text=base_text,
        model_keys=[model["key"] for model in models],
        model_titles=[model["title"] for model in models],
        case_ids=[case.pk for case in cases],
        case_count=len(cases),
        ui_language=_ui_language_name(ui_language),
        include_eval_suffix=bool(include_eval_suffix),
        run_params=run_params or {},
        pipeline=pipeline,
        fixer_mode=fixer_mode,
        fixer_model_key=(
            fixer_model["key"] if fixer_model
            else (fixer_model_key if pipeline != PromptLabRun.PIPELINE_DETECT else "")
        ),
        fixer_model_title=(fixer_model["title"] if fixer_model else ""),
        fixer_prompt_text=fixer_prompt_text,
        max_repair_attempts=int(max_repair_attempts or 1),
        reference_mode=reference_mode,
        source_kind=source_kind or "manual",
        import_batch=import_batch,
        dl_session_fingerprint=_session_fingerprint(session_id),
        queue_total=len(cases) * len(models),
        executor=(
            PromptLabRun.EXECUTOR_WORKER if requested_executor == "worker"
            else PromptLabRun.EXECUTOR_INLINE
        ),
        heartbeat_at=timezone.now(),
    )
    _start_run_log(run)
    payload = {
        "run_pk": run.pk,
        "run_id": run.run_id,
        "case_ids": [case.pk for case in cases],
        "model_keys": [model["key"] for model in models],
        "prompt_id": str(prompt_id or ""),
        "session_id": session_id,
    }
    if run.executor == PromptLabRun.EXECUTOR_WORKER:
        from .services.job_queue import enqueue

        if enqueue(payload):
            return run
        # Redis недоступен — не оставляем прогон вечно running.
        run.executor = PromptLabRun.EXECUTOR_INLINE
        run.save(update_fields=["executor", "updated_at"])

    with _LAB_LOCK:
        _LAB_JOBS[run.run_id] = {
            "run_id": run.run_id,
            "status": "running",
            "total": len(cases) * len(models),
            "done": 0,
            "errors": 0,
            "cancel": False,
            "pause": False,
            "dl_abort": False,
            "started_ts": time.time(),
            "updated_at_ts": time.time(),
            "models": {
                model["key"]: {
                    "title": model["title"],
                    "done": 0,
                    "errors": 0,
                    "total": len(cases),
                }
                for model in models
            },
        }
    thread = threading.Thread(
        target=_run_sequential,
        args=(
            run.pk, run.run_id, payload["case_ids"],
            payload["model_keys"], payload["prompt_id"], session_id,
        ),
        name=f"prompt-lab-{run.run_id[:8]}",
        daemon=True,
    )
    thread.start()
    return run


def _run_sequential(run_pk, run_id, case_ids, model_keys, prompt_id, session_id):
    """Один worker: задача → программа → модель, строго по одному шагу.

    Как пакетное решение «Реши задачу»: никаких потоков по моделям. Пауза
    проверяется на границах ячеек/шагов, отмена — там же и в поллинге DL.
    """
    close_old_connections()
    try:
        run = PromptLabRun.objects.select_related("prompt").get(pk=run_pk)
        if run.status == PromptLabRun.STATUS_CANCELLED:
            _finalize_run(run_pk, run_id, PromptLabRun.STATUS_CANCELLED)
            return
        if run.status == PromptLabRun.STATUS_COMPLETED:
            return
        try:
            models = _resolve_models(model_keys)
            fixer_mode, fixer_model = _resolve_fixer(
                run.fixer_mode, run.fixer_model_key, models,
            )
        except PromptLabError as exc:
            _finalize_run(run_pk, run_id, PromptLabRun.STATUS_FAILED, error_message=str(exc))
            return

        cases = list(
            FindErrorCase.objects.filter(pk__in=case_ids)
            .exclude(status=FindErrorCase.STATUS_DISABLED)
            .select_related("group", "group__programming_language")
            .prefetch_related("labels")
        )
        order = {pk: index for index, pk in enumerate(case_ids)}
        cases.sort(key=lambda case: order.get(case.pk, 0))

        total = len(cases) * len(models)
        done = errors = 0
        _update_job(run_id, total=total)
        _save_progress(run_id, done=0, total=total)

        for case in cases:
            for model in models:
                if not _wait_if_paused(run_id):
                    break
                if _is_cancel_requested(run_id):
                    break
                _update_job(run_id, current_case_ref=case.source_ref, current_model_key=model["key"])
                _save_progress(run_id, case_ref=case.source_ref, model_key=model["key"])
                try:
                    _run_cell(
                        run=run, run_id=run_id, case=case, model=model,
                        models=models, fixer_mode=fixer_mode, fixer_model=fixer_model,
                        prompt_id=prompt_id, session_id=session_id,
                    )
                except Exception as exc:  # noqa: BLE001 — одна ячейка не роняет прогон
                    logger.exception(
                        "Prompt lab: model %s case %s failed", model["key"], case.pk,
                    )
                    errors += 1
                    try:
                        _save_result(
                            run, case, model, status=PromptLabResult.STATUS_ERROR,
                            error_message=str(exc)[:2000],
                            labels_status=case.labels_status,
                            metrics_status=(
                                "scored" if case.labels_status != "unknown" else "unscored"
                            ),
                            baseline_status=case.baseline_status,
                        )
                    except Exception:  # noqa: BLE001 — сохранение ошибки best-effort
                        logger.exception("Prompt lab: failed to persist cell error")
                    _bump_job(run_id, model_key=model["key"], error=True)
                else:
                    _bump_job(run_id, model_key=model["key"])
                done += 1
                _save_progress(run_id, done=done)
                _update_job(run_id, done=done, errors=errors)
            if _is_cancel_requested(run_id):
                break

        if _is_cancel_requested(run_id):
            _finalize_run(run_pk, run_id, PromptLabRun.STATUS_CANCELLED)
        else:
            _finalize_run(run_pk, run_id, PromptLabRun.STATUS_COMPLETED)
    finally:
        close_old_connections()


def _compose_case_message(
    case, ui_language, prompt_id, include_eval_suffix,
    *, reference_mode=PromptLabRun.REFERENCE_AUTO,
):
    group = case.group
    language_name = _ui_language_name(ui_language)
    prog_language_name = (
        group.programming_language.language_name if group.programming_language_id else ""
    )
    data = {
        "type": 3,
        "message": group.statement or "",
        "code": case.code or "",
        "language": language_name,
        "programming_language_name": prog_language_name,
        "topic_name": group.topic_name or "",
        "preprompt": prompt_id or "",
    }
    message, _mode = async_to_sync(MessageComposer().compose)(data)
    reference_code = (group.reference_code or "").strip()
    reference_used = bool(
        reference_code and reference_mode != PromptLabRun.REFERENCE_IGNORE
    )
    if reference_used:
        fence = _code_fence(group.file_extension or ".mpc")
        message = (
            f"{message}\n\n"
            "Ниже — правильная реализация этой же задачи. Используй её только "
            "как ориентир по смыслу/алгоритму; не копируй её и не считай "
            "различия в стиле ошибками. Ошибки ищи в ошибочной программе выше.\n\n"
            f"Правильная программа:\n```{fence}\n"
            f"{reference_code.rstrip()}\n```"
        )
    if include_eval_suffix:
        message = f"{message}\n\n{build_eval_suffix()}"
    return message, reference_used


def _call_model(handler, message, client_id):
    """До двух попыток; возвращает (response, final_exception)."""
    last_exc = None
    for attempt in range(_MODEL_MAX_ATTEMPTS):
        try:
            response = async_to_sync(handler)(message, client_id)
            last_exc = None
        except Exception as exc:  # noqa: BLE001 — сбой провайдера, не прогона
            response = None
            last_exc = exc
        if last_exc is None and not _is_model_error(response):
            return response, None
        if attempt + 1 < _MODEL_MAX_ATTEMPTS:
            time.sleep(0.5)
    return None, last_exc or RuntimeError("Модель вернула ошибку.")


def _start_run_log(run):
    """Одна запись журнала на прогон — как у «Пакетного решения» (ARM).

    Пер-ячеечные тексты/токены живут в ``PromptLabResult``; журналу нужна
    шапка прогона для нативного интерфейса и статистики. ``lab_run_id``
    связывает строку журнала с PromptLabRun (режим — Пакетный поиск ошибок).
    """
    identity = get_user_identity_for_log(run.user, None)
    AIRequestLog.objects.create(
        user=identity["user"],
        username=identity["username"],
        external_user_id=identity["external_user_id"],
        user_full_name=identity["user_full_name"],
        client_id=f"lab-{run.run_id}",
        source=AIRequestLog.SOURCE_ARM,
        mode=AIRequestLog.MODE_FIND_ERROR_BATCH,
        sent_at=run.started_at or timezone.now(),
        model_names=list(run.model_titles or []),
        message=f"Prompt lab run {run.run_id}",
        lab_run_id=run.run_id,
        status=AIRequestLog.STATUS_ERROR,  # до завершения прогона — «в работе»
        prompt_id=run.prompt_id_snapshot,
        prompt_name=run.prompt_name or "",
    )


def _finish_run_log(run, status, error_message=""):
    """Синхронизировать запись журнала с финальным состоянием прогона.

    Best-effort: сбой журнала не должен ронять финализацию самого прогона.
    """
    try:
        from django.db.models import Sum

        totals = run.results.aggregate(
            tokens=Sum("tokens"), tokens_prompt=Sum("tokens_prompt"),
        )
        finished_at = run.finished_at or timezone.now()
        AIRequestLog.objects.filter(lab_run_id=run.run_id).update(
            received_at=finished_at,
            duration_seconds=(
                (finished_at - run.started_at).total_seconds()
                if run.started_at else None
            ),
            tokens=totals.get("tokens") or 0,
            tokens_prompt=totals.get("tokens_prompt") or 0,
            model_names=list(run.model_titles or []),
            status=(
                AIRequestLog.STATUS_SUCCESS
                if status == PromptLabRun.STATUS_COMPLETED
                else AIRequestLog.STATUS_ERROR
            ),
            error_message=error_message[:2000],
        )
    except Exception:  # noqa: BLE001 — журнал не должен ломать прогон
        logger.exception("Prompt lab: failed to finalize AIRequestLog")


def _run_cell(*, run, run_id, case, model, models, fixer_mode, fixer_model,
              prompt_id, session_id):
    """Одна ячейка: detect → (fix) → (DL), с сохранением в БД после каждого шага."""
    client_id = f"lab-{run_id}-{model['key']}-{case.pk}"
    labels = list(case.labels.all())
    labels_known = case.labels_status != "unknown"
    expected = sorted(label.code for label in labels) if labels_known else []
    result_fields = {
        "labels_status": "known" if labels_known else "unknown",
        "metrics_status": "scored" if labels_known else "unscored",
        "baseline_status": case.baseline_status,
        "oracle": fixer_mode == PromptLabRun.FIXER_ORACLE,
    }
    message = ""
    cleaned = ""
    started_monotonic = time.monotonic()
    try:
        # Предполётная проверка: исходная программа должна действительно не
        # проходить DL. Иначе это не ошибочная программа, и тратить вызовы
        # моделей на неё бессмысленно. Всегда отправляем именно исходный
        # (неправильный) код; вердикт из прошлых прогонов не используем.
        # Один раз на кейс в ТЕКУЩЕМ прогоне (иначе повторим для каждой модели).
        baseline_fresh = (
            case.baseline_checked_at is not None
            and run.started_at is not None
            and case.baseline_checked_at >= run.started_at
        )
        if session_id and case.group.dl_node_id and not baseline_fresh:
            _ensure_baseline(case, session_id, run_id)
        result_fields["baseline_status"] = case.baseline_status
        if case.baseline_status == "passed":
            result_fields.update({
                "metrics_status": PromptLabResult.METRICS_INVALID,
                "fix_status": PromptLabResult.FIX_STATUS_SKIPPED,
                "dl_status": PromptLabResult.DL_STATUS_SKIPPED,
                "dl_comment": (
                    "Исходная программа проходит DL — не является ошибочной. "
                    "Модель не вызывалась."
                ),
            })
            _save_result(
                run, case, model, status=PromptLabResult.STATUS_OK,
                message="", duration=0.0, **result_fields,
            )
            return
        if _is_cancel_requested(run_id):
            return

        message, reference_used = _compose_case_message(
            case, run.ui_language, prompt_id, run.include_eval_suffix,
            reference_mode=run.reference_mode,
        )
        result_fields.update({
            "reference_used": reference_used,
            "reference_source": (case.group.reference_source or "") if reference_used else "",
        })
        response, exc = _call_model(model["handler"], message, client_id)
        duration = round(time.monotonic() - started_monotonic, 2)
        if exc is not None:
            error_message = str(exc)[:2000]
            _save_result(
                run, case, model, status=PromptLabResult.STATUS_ERROR,
                message=message, error_message=error_message,
                duration=duration, **result_fields,
            )
            return

        raw_text, tokens = _extract_model_response(response)
        prompt_tokens = _extract_prompt_tokens(response)
        cleaned = _clean_model_text(raw_text)
        parsed = parse_error_codes(cleaned)
        format_ok = bool(_CODES_LINE_RE.search(cleaned or ""))
        unknown_codes = _raw_unknown_codes(cleaned)
        comparison = compare_error_codes(parsed, expected) if labels_known else None
        result_fields.update({
            "format_ok": format_ok,
            "unknown_codes": unknown_codes,
            "parsed_codes": parsed,
            "expected_codes": expected,
        })
        if comparison is not None:
            result_fields.update({
                "matched_codes": comparison["matched"],
                "missed_codes": comparison["missed"],
                "extra_codes": comparison["extra"],
                "exact_match": comparison["exact"],
                "precision": comparison["precision"],
                "recall": comparison["recall"],
                "f1": comparison["f1"],
            })

        # --- fix ---
        if run.pipeline != PromptLabRun.PIPELINE_DETECT:
            result_fields.update(_run_repair_stage(
                run=run, run_id=run_id, case=case, model=model,
                fixer_mode=fixer_mode, fixer_model=fixer_model,
                parsed=parsed, labels=labels, labels_known=labels_known,
                detector_raw=cleaned,
            ))

        # --- DL ---
        if run.pipeline == PromptLabRun.PIPELINE_DETECT_REPAIR_TEST:
            result_fields.update(_run_dl_stage(
                run=run, run_id=run_id, case=case, session_id=session_id,
                parsed=parsed, labels=labels, labels_known=labels_known,
                fixer_model=fixer_model or model,
                detector_raw=cleaned,
                fixed_code=(result_fields.get("fixed_code") or ""),
            ))

        _save_result(
            run, case, model, status=PromptLabResult.STATUS_OK,
            message=message, raw_response=cleaned,
            duration=duration, tokens=tokens, prompt_tokens=prompt_tokens,
            **result_fields,
        )
    finally:
        try:
            _HISTORY.reset(client_id)
        except Exception:  # noqa: BLE001 — кэш истории не критичен
            pass


def _run_repair_stage(*, run, run_id, case, model, fixer_mode, fixer_model,
                      parsed, labels, labels_known, detector_raw):
    """Исправление по списку детектора (или эталонным меткам в oracle)."""
    fields = {
        "fix_status": PromptLabResult.FIX_STATUS_SKIPPED,
        "fixer_model_key": (fixer_model or model)["key"],
        "fixer_model_title": (fixer_model or model)["title"],
        "fix_attempts": 0,
    }
    if fixer_mode == PromptLabRun.FIXER_ORACLE:
        if not labels_known:
            fields["fix_error"] = "Нет разметки — oracle-режим недоступен."
            return fields
        errors_text = labels_error_text(labels)
        if not labels:
            fields["fix_status"] = PromptLabResult.FIX_STATUS_NO_ERRORS
            return fields
    else:
        if not parsed:
            fields["fix_status"] = PromptLabResult.FIX_STATUS_NO_ERRORS
            return fields
        errors_text = detector_error_text(detector_raw, parsed)

    fixer = fixer_model or model
    client_id = f"lab-fix-{run_id}-{fixer['key']}-{case.pk}"
    started = time.monotonic()
    message = build_repair_message(
        statement=case.group.statement or "",
        code=case.code or "",
        errors_text=errors_text,
        file_extension=case.group.file_extension or ".mpc",
        language_name=(
            case.group.programming_language.language_name
            if case.group.programming_language_id else ""
        ),
    )
    try:
        response, exc = _call_model(fixer["handler"], message, client_id)
    finally:
        try:
            _HISTORY.reset(client_id)
        except Exception:  # noqa: BLE001
            pass
    fields["fix_duration_seconds"] = round(time.monotonic() - started, 2)
    if exc is not None:
        fields["fix_status"] = PromptLabResult.FIX_STATUS_ERROR
        fields["fix_error"] = str(exc)[:2000]
        return fields
    raw_text, tokens = _extract_model_response(response)
    fields["fix_tokens"] = tokens
    fixed = extract_fixed_code(_clean_model_text(raw_text), case.group.file_extension or ".mpc")
    if not fixed:
        fields["fix_status"] = PromptLabResult.FIX_STATUS_ERROR
        fields["fix_error"] = "Фиксер не вернул код."
        return fields
    fields["fixed_code"] = fixed
    fields["fix_attempts"] = 1
    fields["fix_status"] = (
        PromptLabResult.FIX_STATUS_NO_OP if is_noop(case.code, fixed)
        else PromptLabResult.FIX_STATUS_OK
    )
    return fields


def _feedback_text(tests) -> str:
    parts = []
    for entry in tests or ():
        number = entry.get("test_number") or "?"
        parts.append(f"Тест {number}:")
        if entry.get("input"):
            parts.append("Вход:\n" + str(entry["input"])[:2000])
        if entry.get("expected_output"):
            parts.append("Ожидалось:\n" + str(entry["expected_output"])[:2000])
    return "\n".join(parts)


def _run_dl_stage(*, run, run_id, case, session_id, parsed, labels, labels_known,
                  fixer_model, detector_raw, fixed_code=""):
    """Baseline + тестирование исправленного кода с повторами."""
    fields = {"dl_status": PromptLabResult.DL_STATUS_NOT_RUN}
    if _should_stop(run_id):
        fields["dl_status"] = PromptLabResult.DL_STATUS_NOT_RUN
        return fields
    if not session_id:
        fields["dl_status"] = PromptLabResult.DL_STATUS_UNAUTHORIZED
        fields["dl_comment"] = "Нет DLSID — DL-тест пропущен."
        return fields
    group = case.group
    if not group.dl_node_id:
        fields["dl_status"] = PromptLabResult.DL_STATUS_ERROR
        fields["dl_comment"] = "У группы нет dl_node_id."
        return fields

    # Baseline исходной программы — один раз на кейс.
    if case.baseline_status == "unknown":
        _ensure_baseline(case, session_id, run_id)
    fields["baseline_status"] = case.baseline_status
    if case.baseline_status == "passed":
        fields["dl_status"] = PromptLabResult.DL_STATUS_SKIPPED
        fields["dl_comment"] = "Исходная программа уже проходит DL — repair не требуется."
        return fields
    if case.baseline_status != "failed":
        fields["dl_status"] = PromptLabResult.DL_STATUS_ERROR
        fields["dl_comment"] = "Baseline не получен — DL-тест исправления пропущен."
        return fields

    fixed = fixed_code or ""
    if not fixed:
        fields["dl_status"] = PromptLabResult.DL_STATUS_NOT_RUN
        return fields
    if is_noop(case.code, fixed):
        fields["dl_status"] = PromptLabResult.DL_STATUS_SKIPPED
        fields["dl_comment"] = "Фиксер не изменил код — повторный DL-тест не нужен."
        return fields

    attempts = max(1, int(run.max_repair_attempts or 1))
    last = {}
    code = fixed
    for attempt in range(1, attempts + 1):
        if _should_stop(run_id):
            break
        last = _test_solution_on_dl(
            session_id,
            group.dl_node_id,
            code,
            group.file_extension or ".mpc",
            course_id=group.dl_course_id or 0,
            task_id=group.dl_task_id or 0,
            cancel_check=lambda: _should_stop(run_id),
            max_polls=20,
            poll_interval=2.0,
        )
        verdict = last.get("verdict")
        comment = last.get("comment") or last.get("submit_error") or ""
        if last.get("unauthorized"):
            fields["dl_status"] = PromptLabResult.DL_STATUS_UNAUTHORIZED
            fields["dl_comment"] = comment[:4000]
            _mark_dl_abort(run_id, comment)
            return fields
        if last.get("cancelled"):
            fields["dl_status"] = PromptLabResult.DL_STATUS_NOT_RUN
            return fields
        if verdict == "solved":
            fields.update({
                "dl_status": PromptLabResult.DL_STATUS_PASSED,
                "dl_comment": comment[:4000],
                "dl_queue_id": last.get("queue_id") or None,
                "dl_attempts": attempt,
                "dl_failure_reason": "",
            })
            return fields
        if last.get("submit_error", "").startswith("timeout"):
            fields["dl_status"] = PromptLabResult.DL_STATUS_TIMEOUT
        elif last.get("submit_error") and not last.get("queue_id"):
            fields["dl_status"] = PromptLabResult.DL_STATUS_ERROR
        else:
            fields["dl_status"] = PromptLabResult.DL_STATUS_FAILED
        fields.update({
            "dl_comment": comment[:4000],
            "dl_queue_id": last.get("queue_id") or None,
            "dl_attempts": attempt,
            "dl_failure_reason": dl_failure_reason_from_comment(comment),
        })
        if attempt >= attempts:
            break
        # Повтор: фиксер получает DL-комментарий и данные проваленного теста,
        # но тот же список ошибок детектора (или эталон в oracle).
        tests = (
            fetch_failed_test_data(session_id, last.get("queue_id"), comment)
            if last.get("queue_id") else []
        )
        fields["dl_tests"] = tests
        errors_text = (
            labels_error_text(labels) if run.fixer_mode == PromptLabRun.FIXER_ORACLE
            else detector_error_text(detector_raw, parsed)
        )
        retry_message = build_repair_message(
            statement=group.statement or "",
            code=code,
            errors_text=errors_text,
            dl_feedback=(comment + "\n\n" + _feedback_text(tests)).strip(),
            file_extension=group.file_extension or ".mpc",
            language_name=(
                group.programming_language.language_name
                if group.programming_language_id else ""
            ),
        )
        client_id = f"lab-fix-retry-{run_id}-{fixer_model['key']}-{case.pk}"
        try:
            response, exc = _call_model(fixer_model["handler"], retry_message, client_id)
        finally:
            try:
                _HISTORY.reset(client_id)
            except Exception:  # noqa: BLE001
                pass
        if exc is not None:
            break
        raw_text, _tokens = _extract_model_response(response)
        new_code = extract_fixed_code(
            _clean_model_text(raw_text), group.file_extension or ".mpc",
        )
        if not new_code or is_noop(code, new_code):
            break
        code = new_code
        fields["fixed_code"] = code
    return fields


def _ensure_baseline(case, session_id, run_id):
    """Проверить исходную программу в DL и сохранить результат на кейсе."""
    group = case.group
    try:
        data = _test_solution_on_dl(
            session_id,
            group.dl_node_id,
            case.code,
            group.file_extension or ".mpc",
            course_id=group.dl_course_id or 0,
            task_id=group.dl_task_id or 0,
            cancel_check=lambda: _should_stop(run_id),
            max_polls=20,
            poll_interval=2.0,
        )
    except Exception as exc:  # noqa: BLE001 — baseline не должен ронять ячейку
        logger.exception("Prompt lab: baseline failed for case %s", case.pk)
        case.baseline_status = "error"
        case.baseline_comment = str(exc)[:2000]
        case.save(update_fields=["baseline_status", "baseline_comment", "updated_at"])
        return
    comment = data.get("comment") or data.get("submit_error") or ""
    if data.get("unauthorized"):
        status = "error"
    elif data.get("verdict") == "solved":
        status = "passed"
    elif data.get("verdict") == "failed":
        status = "failed"
    else:
        status = "error"
    case.baseline_status = status
    case.baseline_reason = dl_failure_reason_from_comment(comment) if status == "failed" else ""
    case.baseline_comment = comment[:4000]
    case.baseline_queue_id = data.get("queue_id") or None
    case.baseline_checked_at = timezone.now()
    case.is_behavioral = status == "failed"
    case.save(update_fields=[
        "baseline_status", "baseline_reason", "baseline_comment",
        "baseline_queue_id", "baseline_checked_at", "is_behavioral", "updated_at",
    ])


def _mark_dl_abort(run_id, message):
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            job["dl_abort"] = True
    PromptLabRun.objects.filter(run_id=run_id).update(
        dl_error=(message or "DL-сессия истекла")[:4000],
    )


def _save_result(run, case, model, *, status, message="", raw_response="",
                 error_message="", comparison=None, duration=0.0,
                 tokens=0, prompt_tokens=0, **extra):
    values = {
        "case_ref": case.source_ref,
        "case_name": case.name,
        "group_name": case.group.name,
        "model_title": model["title"],
        "sent_at": timezone.now(),
        "status": status,
        "error_message": error_message,
        "message": message,
        "raw_response": raw_response,
        "duration_seconds": duration,
        "tokens": tokens,
        "tokens_prompt": prompt_tokens,
        "fixer_model_key": (extra.get("fixer_model_key") or ""),
        "fixer_model_title": (extra.get("fixer_model_title") or ""),
        # Значения по умолчанию, чтобы повторный прогон не оставлял старые
        # поля от предыдущей попытки (update_or_create не обнуляет их сам).
        "labels_status": "known",
        "metrics_status": "scored",
        "format_ok": False,
        "unknown_codes": [],
        "parsed_codes": [],
        "expected_codes": [],
        "matched_codes": [],
        "missed_codes": [],
        "extra_codes": [],
        "exact_match": False,
        "precision": None,
        "recall": None,
        "f1": None,
        "reference_used": False,
        "reference_source": "",
        "fix_status": PromptLabResult.FIX_STATUS_SKIPPED,
        "fix_error": "",
        "fixed_code": "",
        "fix_attempts": 0,
        "fix_duration_seconds": 0.0,
        "fix_tokens": 0,
        "baseline_status": "unknown",
        "dl_status": PromptLabResult.DL_STATUS_NOT_RUN,
        "dl_comment": "",
        "dl_failure_reason": "",
        "dl_queue_id": None,
        "dl_tests": [],
        "dl_attempts": 0,
        "oracle": False,
    }
    if comparison is not None:
        values.update({
            "parsed_codes": comparison["parsed"],
            "expected_codes": comparison["expected"],
            "matched_codes": comparison["matched"],
            "missed_codes": comparison["missed"],
            "extra_codes": comparison["extra"],
            "exact_match": comparison["exact"],
            "precision": comparison["precision"],
            "recall": comparison["recall"],
            "f1": comparison["f1"],
        })
    # Дополнительные поля конвейера (fix/dl/reference/labels). Список
    # фиксирован моделью — лишние ключи не должны попадать в update_or_create.
    allowed = {
        "labels_status", "metrics_status", "format_ok", "unknown_codes",
        "reference_used", "reference_source", "fix_status", "fix_error",
        "fixed_code", "fix_attempts", "fix_duration_seconds", "fix_tokens",
        "baseline_status", "dl_status", "dl_comment", "dl_failure_reason",
        "dl_queue_id", "dl_tests", "dl_attempts", "oracle",
        "parsed_codes", "expected_codes", "matched_codes", "missed_codes",
        "extra_codes", "exact_match", "precision", "recall", "f1",
    }
    values.update({key: value for key, value in extra.items() if key in allowed})
    with transaction.atomic():
        PromptLabResult.objects.update_or_create(
            run=run, model_key=model["key"], case=case, defaults=values,
        )


def _detection_row(result):
    if result.status != PromptLabResult.STATUS_OK:
        return None
    if result.metrics_status != "scored":
        return None
    return {
        "parsed_codes": result.parsed_codes,
        "expected_codes": result.expected_codes,
    }


def _repair_metrics(results):
    """Pass@1/Pass@N/compile/no-op только по поведенческим кейсам."""
    applicable = attempted = pass1 = pass_any = compile_errors = noops = 0
    for result in results:
        if result.oracle:
            continue
        if result.baseline_status == "passed":
            continue
        if result.baseline_status != "failed":
            continue
        applicable += 1
        if result.fix_status == PromptLabResult.FIX_STATUS_NO_OP:
            noops += 1
        if result.dl_status in (
            PromptLabResult.DL_STATUS_PASSED,
            PromptLabResult.DL_STATUS_FAILED,
            PromptLabResult.DL_STATUS_ERROR,
            PromptLabResult.DL_STATUS_TIMEOUT,
        ):
            attempted += 1
        if result.dl_status == PromptLabResult.DL_STATUS_PASSED:
            pass_any += 1
            if (result.dl_attempts or 0) <= 1:
                pass1 += 1
        if result.dl_failure_reason == "compile_error":
            compile_errors += 1
    return {
        "applicable": applicable,
        "attempted": attempted,
        "passed_first": pass1,
        "passed_any": pass_any,
        "pass_at_1": (pass1 / applicable) if applicable else None,
        "pass_at_n": (pass_any / applicable) if applicable else None,
        "compile_errors": compile_errors,
        "no_op": noops,
    }


def _oracle_metrics(results):
    oracle = [result for result in results if result.oracle]
    applicable = [r for r in oracle if r.baseline_status == "failed"]
    passed = sum(1 for r in applicable if r.dl_status == PromptLabResult.DL_STATUS_PASSED)
    return {
        "results": len(oracle),
        "applicable": len(applicable),
        "passed": passed,
        "pass_rate": (passed / len(applicable)) if applicable else None,
    }


def _build_report(run: PromptLabRun) -> dict:
    results = list(run.results.select_related("case").order_by("case_ref", "model_key"))
    per_model = {}
    all_rows = []
    with_reference = []
    prompt_only = []
    per_group = {}
    unscored = 0
    invalid = 0
    for result in results:
        bucket = per_model.setdefault(result.model_key, {
            "model_key": result.model_key,
            "model_title": result.model_title,
            "rows": [],
            "errors": 0,
            "unscored": 0,
            "invalid": 0,
            "duration": 0.0,
            "duration_count": 0,
            "tokens": 0,
            "tokens_prompt": 0,
            "results": [],
            # Частота кодов в ответах модели — считается и БЕЗ разметки
            # (DL-импорт): «какие ошибки модель называет».
            "detected": {},
        })
        bucket["results"].append(result)
        if result.status != PromptLabResult.STATUS_OK:
            bucket["errors"] += 1
            continue
        if result.metrics_status == PromptLabResult.METRICS_INVALID:
            # Исходная программа прошла DL — в метрики детектора не входит.
            bucket["invalid"] += 1
            invalid += 1
            continue
        for code in result.parsed_codes or ():
            bucket["detected"][code] = bucket["detected"].get(code, 0) + 1
        row = _detection_row(result)
        if row is None:
            bucket["unscored"] += 1
            unscored += 1
        else:
            bucket["rows"].append(row)
            all_rows.append(row)
            (with_reference if result.reference_used else prompt_only).append(row)
            group_bucket = per_group.setdefault(result.group_name or "—", [])
            group_bucket.append(row)
        bucket["duration"] += result.duration_seconds or 0.0
        bucket["duration_count"] += 1
        bucket["tokens"] += result.tokens or 0
        bucket["tokens_prompt"] += result.tokens_prompt or 0

    models_report = []
    for bucket in per_model.values():
        metrics = aggregate_error_code_metrics(bucket["rows"])
        # Отдельно «всего пар» (включая кейсы без разметки) и «с разметкой»
        # (len(bucket["rows"])). Для DL-импорта разметки нет — detection-метрики
        # не считаются, и 1.0/0.0 из aggregate_error_code_metrics([]) нельзя
        # показывать как реальную точность/полноту.
        if not metrics["cases"]:
            metrics.update({
                "precision": None,
                "recall": None,
                "f1": None,
                "exact_rate": None,
                "exact": None,
            })
        metrics.update({
            "model_key": bucket["model_key"],
            "model_title": bucket["model_title"],
            "total_cases": len(bucket["results"]),
            "errors": bucket["errors"],
            "unscored": bucket["unscored"],
            "invalid": bucket["invalid"],
            "avg_duration": (
                bucket["duration"] / bucket["duration_count"]
                if bucket["duration_count"] else 0.0
            ),
            "tokens": bucket["tokens"],
            "tokens_prompt": bucket["tokens_prompt"],
            # {код: сколько ответов модели его назвали} — не зависит от
            # разметки, поэтому полезно и на DL-импорте без меток.
            "detected_codes": {
                str(code): count
                for code, count in sorted(bucket["detected"].items())
            },
            "repair": _repair_metrics(bucket["results"]),
        })
        models_report.append(metrics)
    models_report.sort(key=lambda item: (item["model_title"] or "").lower())

    overall = aggregate_error_code_metrics(all_rows)
    if not overall["cases"]:
        overall.update({
            "precision": None, "recall": None, "f1": None,
            "exact_rate": None, "exact": None,
        })
    overall.update({
        "total_cases": len(results),
        "unscored": unscored,
        "invalid": invalid,
        "scored": len(all_rows),
        "repair": _repair_metrics(results),
        "oracle": _oracle_metrics(results),
        "reference": {
            "with_reference": aggregate_error_code_metrics(with_reference),
            "prompt_only": aggregate_error_code_metrics(prompt_only),
        },
        "groups": {
            name: aggregate_error_code_metrics(rows)
            for name, rows in per_group.items()
        },
    })
    return {
        "models": models_report,
        "overall": overall,
        "results": len(results),
        "errors": sum(item["errors"] for item in models_report),
    }


def _finalize_run(run_pk, run_id, status, error_message=""):
    close_old_connections()
    try:
        run = PromptLabRun.objects.get(pk=run_pk)
        report = _build_report(run)
        PromptLabRun.objects.filter(pk=run_pk).update(
            status=status,
            finished_at=timezone.now(),
            report=report,
            error_message=error_message,
        )
        run.refresh_from_db()
        _finish_run_log(run, status, error_message)
        _update_job(run_id, status=status, error_message=error_message)
        with _LAB_LOCK:
            _LAB_JOBS.pop(run_id, None)
    finally:
        close_old_connections()


def cancel_prompt_lab_run(run_id, user=None) -> bool:
    """Попросить прогон остановиться; True — прогон найден и активен."""
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            job["cancel"] = True
    run = PromptLabRun.objects.filter(run_id=run_id).first()
    if run is None:
        return False
    if run.status not in (PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED):
        return False
    if job is None:
        if run.executor == PromptLabRun.EXECUTOR_WORKER:
            # Worker увидит cancelled в БД и завершит прогон сам; не финализируем
            # здесь, иначе web оборвёт отчёт раньше времени.
            PromptLabRun.objects.filter(pk=run.pk).update(
                status=PromptLabRun.STATUS_CANCELLED,
            )
            return True
        # Процесс уже потерян — финализируем сами, иначе прогон висел бы вечно.
        _finalize_run(run.pk, run_id, PromptLabRun.STATUS_CANCELLED)
    return True


def pause_prompt_lab_run(run_id) -> bool:
    """Поставить прогон на паузу (worker засыпает на границе шага)."""
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            job["pause"] = True
            job["status"] = PromptLabRun.STATUS_PAUSED
    updated = PromptLabRun.objects.filter(
        run_id=run_id, status=PromptLabRun.STATUS_RUNNING,
    ).update(status=PromptLabRun.STATUS_PAUSED)
    return bool(updated) or job is not None


def resume_prompt_lab_run(run_id) -> bool:
    """Снять паузу; True — прогон был на паузе и продолжен."""
    with _LAB_LOCK:
        job = _LAB_JOBS.get(run_id)
        if job is not None:
            job["pause"] = False
            job["status"] = PromptLabRun.STATUS_RUNNING
    updated = PromptLabRun.objects.filter(
        run_id=run_id, status=PromptLabRun.STATUS_PAUSED,
    ).update(status=PromptLabRun.STATUS_RUNNING)
    return bool(updated) or job is not None


def get_prompt_lab_snapshot(run_id, light=True, compute_report=False):
    """Снапшот прогона для поллинга; ``None`` — прогон не найден.

    ``compute_report`` — посчитать отчёт по ТЕКУЩИМ результатам идущего
    прогона (для развёртки журнала по клику; страница лаборатории поллит
    каждые 2 с и остаётся на дешёвом ``run.report``).
    """
    run = PromptLabRun.objects.filter(run_id=run_id).first()
    if run is None:
        return None
    if run.status in (PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED):
        with _LAB_LOCK:
            has_live_job = run_id in _LAB_JOBS
            live_job = dict(_LAB_JOBS.get(run_id) or {})
        is_worker = run.executor == PromptLabRun.EXECUTOR_WORKER
        beat = run.heartbeat_at or run.started_at
        age = (timezone.now() - beat).total_seconds()
        grace = _WORKER_ORPHAN_GRACE_SECONDS if is_worker else _ORPHAN_GRACE_SECONDS
        # Worker на паузе может не обновлять heartbeat минутами — не считаем
        # его потерянным; пользователь снимет паузу или отменит прогон.
        skip_orphan = is_worker and run.status == PromptLabRun.STATUS_PAUSED
        if not has_live_job and not skip_orphan and age > grace:
            close_old_connections()
            try:
                report = _build_report(run)
                PromptLabRun.objects.filter(pk=run.pk).update(
                    status=PromptLabRun.STATUS_FAILED,
                    finished_at=timezone.now(),
                    error_message="Процесс потерян (перезапуск сервера?).",
                    report=report,
                )
                run.refresh_from_db()
                _finish_run_log(run, PromptLabRun.STATUS_FAILED, run.error_message)
            finally:
                close_old_connections()
        if is_worker and not live_job:
            # Live-прогресс worker-прогона читаем из БД.
            live_job = {
                "status": run.status,
                "done": run.queue_done,
                "total": run.queue_total,
                "current_case_ref": run.current_case_ref,
                "current_model_key": run.current_model_key,
            }
    else:
        live_job = {}

    report = run.report or {}
    # Совместимость со старыми прогонами: их сохранённый отчёт считался до
    # честных detection-метрик (precision=1.0 без разметки) и без total_cases.
    # Один раз пересобираем и сохраняем — дальше snapshot снова дешёвый.
    saved_models = report.get("models") or []
    if (
        run.status not in (PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED)
        and saved_models
        and any(
            not isinstance(model, dict) or "total_cases" not in model
            for model in saved_models
        )
    ):
        report = _build_report(run)
        PromptLabRun.objects.filter(pk=run.pk).update(report=report)
    if compute_report and run.status in (
        PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED,
    ):
        # Промежуточные цифры честно помечаем (как batch-снапшот ARM).
        report = _build_report(run)
        report["interim"] = True

    results = run.results.select_related("case").order_by("case_ref", "model_key")
    items = []
    for result in results:
        item = {
            "id": result.pk,
            "case_ref": result.case_ref,
            "case_name": result.case_name,
            "group_name": result.group_name,
            "model_key": result.model_key,
            "model_title": result.model_title,
            "sent_at": result.sent_at.isoformat() if result.sent_at else "",
            "status": result.status,
            "status_display": result.get_status_display(),
            "error_message": result.error_message,
            "parsed_codes": result.parsed_codes,
            "expected_codes": result.expected_codes,
            "matched_codes": result.matched_codes,
            "missed_codes": result.missed_codes,
            "extra_codes": result.extra_codes,
            "exact_match": result.exact_match,
            "precision": result.precision,
            "recall": result.recall,
            "f1": result.f1,
            "duration_seconds": result.duration_seconds,
            "tokens": result.tokens,
            "tokens_prompt": result.tokens_prompt,
            "labels_status": result.labels_status,
            "metrics_status": result.metrics_status,
            "format_ok": result.format_ok,
            "unknown_codes": result.unknown_codes,
            "reference_used": result.reference_used,
            "reference_source": result.reference_source,
            "fixer_model_key": result.fixer_model_key,
            "fixer_model_title": result.fixer_model_title,
            "fix_status": result.fix_status,
            "fix_status_display": result.get_fix_status_display(),
            "fix_error": result.fix_error,
            "fix_attempts": result.fix_attempts,
            "fix_duration_seconds": result.fix_duration_seconds,
            "fix_tokens": result.fix_tokens,
            "baseline_status": result.baseline_status,
            "dl_status": result.dl_status,
            "dl_status_display": result.get_dl_status_display(),
            "dl_comment": result.dl_comment,
            "dl_failure_reason": result.dl_failure_reason,
            "dl_queue_id": result.dl_queue_id,
            "dl_attempts": result.dl_attempts,
            "oracle": result.oracle,
        }
        if not light:
            item["message"] = result.message
            item["raw_response"] = result.raw_response
            item["fixed_code"] = result.fixed_code
            item["dl_tests"] = result.dl_tests
        items.append(item)

    return {
        "run_id": run.run_id,
        "run_name": run.run_name,
        "status": run.status,
        "status_display": run.get_status_display(),
        "language_name": run.language_name,
        "topic_name": run.topic_name,
        "prompt_name": run.prompt_name,
        "prompt_id": run.prompt_id_snapshot,
        "model_keys": run.model_keys,
        "model_titles": run.model_titles,
        "case_count": run.case_count,
        "include_eval_suffix": run.include_eval_suffix,
        "pipeline": run.pipeline,
        "pipeline_display": run.get_pipeline_display(),
        "fixer_mode": run.fixer_mode,
        "fixer_mode_display": run.get_fixer_mode_display(),
        "fixer_model_key": run.fixer_model_key,
        "fixer_model_title": run.fixer_model_title,
        "reference_mode": run.reference_mode,
        "reference_mode_display": run.get_reference_mode_display(),
        "source_kind": run.source_kind,
        "executor": run.executor,
        "max_repair_attempts": run.max_repair_attempts,
        "queue_total": run.queue_total,
        "queue_done": run.queue_done,
        "current_case_ref": run.current_case_ref,
        "current_model_key": run.current_model_key,
        "dl_error": run.dl_error,
        "started_at": run.started_at.isoformat() if run.started_at else "",
        "finished_at": run.finished_at.isoformat() if run.finished_at else "",
        "error_message": run.error_message,
        "report": report,
        "progress": live_job,
        "results": items,
    }
