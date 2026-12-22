"""Страница «Пакетный поиск ошибок» и её JSON/CSV-эндпоинты.

Вью только проверяют права и сериализуют; запуск/прогресс/метрики живут в
``ai/runners/prompt_lab_runner.py``. Страница рендерит форму (промпт, модели, кейсы)
и читает статус поллингом. URL — ``/ai/admin/arm/find-error/`` (рядом с
«Пакетным решением»); старый ``/ai/admin/prompts/lab/`` оставлен алиасом.
"""

from __future__ import annotations

import csv
import io
import json

from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed, JsonResponse
from django.template.response import TemplateResponse

from ai.core.i18n import get_localized_name
from ai.services.model_health import get_arm_solve_model_options
from ..models import FindErrorCase, FindErrorCaseGroup, Prompt, PromptLabResult, PromptLabRun
from ai.runners.prompt_lab_runner import (
    PromptLabError,
    cancel_prompt_lab_run,
    get_prompt_lab_snapshot,
    pause_prompt_lab_run,
    resume_prompt_lab_run,
    run_scope_names,
    start_prompt_lab_run,
)
from ..services.dl_course_tree import DlCourseTreeError, load_course_tree
from ..services.find_error_catalog import get_error_catalog
from ..services.task_registry import solve_language_options
from .permissions import can_access_logs, can_access_prompt_lab
from .site import ai_admin_site


def _deny():
    return HttpResponseForbidden("Access denied")


def _prompt_options():
    options = [{"id": "", "label": "По умолчанию (только общий препромпт режима)"}]
    prompts = (
        Prompt.objects.filter(mode="find_error")
        .select_related("programming_language", "topic")
        .order_by("prompt_name_ru", "pk")
    )
    for prompt in prompts:
        parts = [get_localized_name(prompt, "", "prompt_name") or f"Промпт #{prompt.pk}"]
        if prompt.programming_language_id:
            parts.append(prompt.programming_language.language_name)
        if prompt.topic_id:
            parts.append(get_localized_name(prompt.topic, "", "topic_name"))
        options.append({"id": prompt.pk, "label": " — ".join(parts)})
    return options


def _session_id(request, payload=None):
    """DLSID: явный в payload → сессия → DLSID-протокол (единая точка)."""
    from ai.core.http_utils import resolve_dl_session_id

    payload = payload or {}
    return (
        str(payload.get("session_id") or "").strip()
        or request.session.get("external_session_id", "").strip()
        or resolve_dl_session_id(request)
    )


def _run_payload(run):
    language_name, topic_name = run_scope_names(run)
    return {
        "run_id": run.run_id,
        "run_name": run.run_name or f"Поиск ошибок: {run.prompt_name or 'по умолчанию'}",
        "status": run.status,
        "prompt_name": run.prompt_name or "По умолчанию",
        "language_name": language_name,
        "topic_name": topic_name,
        "model_titles": run.model_titles or [],
        "case_count": run.case_count,
        "status_display": run.get_status_display(),
        "started_at": run.started_at.strftime("%d.%m.%Y %H:%M") if run.started_at else "",
        "finished_at": run.finished_at.strftime("%d.%m.%Y %H:%M") if run.finished_at else "",
    }


def admin_prompt_lab_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    baseline_field = FindErrorCase._meta.get_field("baseline_status")
    labels_field = FindErrorCase._meta.get_field("labels_status")
    context = {
        **ai_admin_site.each_context(request),
        "title": "AI: Пакетный поиск ошибок",
        "prompt_options": _prompt_options(),
        "model_options": get_arm_solve_model_options(),
        "language_options": solve_language_options(),
        "dataset_options": list(
            FindErrorCaseGroup.objects
            .values_list("dataset", flat=True)
            .distinct()
            .order_by("dataset")
        ),
        "status_choices": FindErrorCase.STATUS_CHOICES,
        "labels_status_choices": labels_field.choices,
        "baseline_status_choices": baseline_field.choices,
        "recent_runs": [_run_payload(run) for run in PromptLabRun.objects.all()[:15]],
        # Подписи кодов ошибок для таблицы «Коды ошибок по моделям» —
        # единственный источник (services/find_error_catalog).
        "error_catalog": get_error_catalog(),
        "tree_url": "/ai/admin/prompts/lab/tree/",
        "tasks_dl_url": "/ai/admin/prompts/lab/tasks/dl/",
        "tasks_archive_inspect_url": "/ai/admin/prompts/lab/tasks/archive/inspect/",
        "tasks_archive_import_url": "/ai/admin/prompts/lab/tasks/archive/import/",
        "tasks_db_url": "/ai/admin/prompts/lab/tasks/db/",
        "programs_dl_fetch_url": "/ai/admin/prompts/lab/programs/dl/fetch/",
        "programs_dl_import_url": "/ai/admin/prompts/lab/programs/dl/import/",
        "programs_archive_inspect_url": "/ai/admin/prompts/lab/programs/archive/inspect/",
        "programs_archive_import_url": "/ai/admin/prompts/lab/programs/archive/import/",
        "programs_db_url": "/ai/admin/prompts/lab/programs/db/",
        "start_url": "/ai/admin/prompts/lab/start/",
        "status_url": "/ai/admin/prompts/lab/status/",
        "cancel_url": "/ai/admin/prompts/lab/cancel/",
        "pause_url": "/ai/admin/prompts/lab/pause/",
        "resume_url": "/ai/admin/prompts/lab/resume/",
        "body_url": "/ai/admin/prompts/lab/result/",
        "export_url": "/ai/admin/prompts/lab/export/",
    }
    return TemplateResponse(request, "admin/ai/prompt_lab.html", context)


def _json_body(request):
    try:
        payload = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def admin_prompt_lab_load_tree_view(request):
    """Дерево задач курса DL для выбора источника импорта (AJAX POST)."""
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        course_id = int(payload.get("course_id") or request.POST.get("course_id") or 0)
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "message": "Некорректный id курса DL."}, status=400)
    try:
        tree = load_course_tree(
            session_id=_session_id(request, payload), course_id=course_id,
        )
    except DlCourseTreeError as exc:
        return JsonResponse(
            {"ok": False, "message": exc.display_message},
            status=exc.status_code,
        )
    return JsonResponse({"ok": True, **tree})


def admin_prompt_lab_start_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    session_id = _session_id(request, payload)
    try:
        run = start_prompt_lab_run(
            user=request.user,
            case_ids=payload.get("case_ids") or [],
            model_keys=payload.get("model_keys") or [],
            prompt_id=payload.get("prompt_id") or None,
            run_name=payload.get("run_name") or "",
            # Язык интерфейса в форме больше не выбирается: прогон и ответ
            # модели всегда на русском. Строка КОДЫ нужна для метрик —
            # добавляется всегда, без чекбокса. Конвейер со страницы всегда
            # полный: detect → repair → DL-тест.
            ui_language="ru",
            include_eval_suffix=True,
            pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST,
            fixer_mode=payload.get("fixer_mode") or "same_model",
            fixer_model_key=payload.get("fixer_model_key") or "",
            max_repair_attempts=payload.get("max_repair_attempts") or 1,
            reference_mode=payload.get("reference_mode") or "auto",
            session_id=session_id,
            run_params={
                "source": "prompt_lab_page",
                "has_dl_session": bool(session_id),
            },
        )
    except PromptLabError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "run_id": run.run_id})


def admin_prompt_lab_status_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    run_id = (request.GET.get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "error": "Не указан run_id."}, status=400)
    snapshot = get_prompt_lab_snapshot(run_id, light=True)
    if snapshot is None:
        return JsonResponse({"ok": False, "error": "Прогон не найден."}, status=404)
    return JsonResponse({"ok": True, "snapshot": snapshot})


def admin_prompt_lab_result_body_view(request, result_id):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if not can_access_prompt_lab(request):
        # Развёртка журнала/избранного открывается с правами журнала:
        # показываем детали только для доступной пользователю записи.
        if not can_access_logs(request):
            return _deny()
        from ..models import AIRequestLog
        from .request_logs import _scope_logs_qs

        result = (
            PromptLabResult.objects.filter(pk=result_id)
            .select_related("run", "case").first()
        )
        if result is None:
            return JsonResponse({"ok": False, "error": "Результат не найден."}, status=404)
        log = AIRequestLog.objects.filter(lab_run_id=result.run.run_id).first()
        if log is None or _scope_logs_qs(
            AIRequestLog.objects.filter(pk=log.pk), request.user,
        ).first() is None:
            return _deny()
    result = PromptLabResult.objects.filter(pk=result_id).select_related("run", "case").first()
    if result is None:
        return JsonResponse({"ok": False, "error": "Результат не найден."}, status=404)
    return JsonResponse({
        "ok": True,
        "result": {
            "id": result.pk,
            "run_id": result.run.run_id,
            "case_ref": result.case_ref,
            "case_name": result.case_name,
            "group_name": result.group_name,
            "model_title": result.model_title,
            "status": result.status,
            "status_display": result.get_status_display(),
            "error_message": result.error_message,
            "expected_codes": result.expected_codes,
            "parsed_codes": result.parsed_codes,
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
            "message": result.message,
            "raw_response": result.raw_response,
            "original_code": result.case.code if result.case_id else "",
            "labels_status": result.labels_status,
            "metrics_status": result.metrics_status,
            "format_ok": result.format_ok,
            "unknown_codes": result.unknown_codes,
            "reference_used": result.reference_used,
            "reference_source": result.reference_source,
            "fixer_model_title": result.fixer_model_title,
            "fix_status": result.fix_status,
            "fix_status_display": result.get_fix_status_display(),
            "fix_error": result.fix_error,
            "fixed_code": result.fixed_code,
            "fix_attempts": result.fix_attempts,
            "fix_duration_seconds": result.fix_duration_seconds,
            "baseline_status": result.baseline_status,
            "dl_status": result.dl_status,
            "dl_status_display": result.get_dl_status_display(),
            "dl_comment": result.dl_comment,
            "dl_failure_reason": result.dl_failure_reason,
            "dl_queue_id": result.dl_queue_id,
            "dl_tests": result.dl_tests,
            "dl_attempts": result.dl_attempts,
            "oracle": result.oracle,
        },
    })


def admin_prompt_lab_cancel_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    run_id = (_json_body(request).get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "error": "Не указан run_id."}, status=400)
    if not cancel_prompt_lab_run(run_id, user=request.user):
        return JsonResponse(
            {"ok": False, "error": "Прогон не найден или уже завершён."}, status=404,
        )
    return JsonResponse({"ok": True})


def admin_prompt_lab_pause_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    run_id = (_json_body(request).get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "error": "Не указан run_id."}, status=400)
    if not pause_prompt_lab_run(run_id):
        return JsonResponse(
            {"ok": False, "error": "Прогон не найден или уже не выполняется."}, status=404,
        )
    return JsonResponse({"ok": True})


def admin_prompt_lab_resume_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    run_id = (_json_body(request).get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "error": "Не указан run_id."}, status=400)
    if not resume_prompt_lab_run(run_id):
        return JsonResponse(
            {"ok": False, "error": "Прогон не найден или не стоит на паузе."}, status=404,
        )
    return JsonResponse({"ok": True})


def admin_prompt_lab_export_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    run_id = (request.GET.get("run_id") or "").strip()
    run = PromptLabRun.objects.filter(run_id=run_id).first()
    if run is None:
        return JsonResponse({"ok": False, "error": "Прогон не найден."}, status=404)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow([
        "Модель", "Группа", "Кейс", "Правильная программа", "Разметка",
        "Ожидаемые коды", "Найденные коды", "Совпало", "Пропущено", "Лишние",
        "Совпали коды", "Точность", "Полнота", "F1", "Статус", "Ошибка",
        "Кто исправлял", "Статус исправления", "Исходный код до правки", "Проверка DL",
        "Причина DL", "Попыток DL", "Комментарий DL",
        "Длительность, с", "Токены", "Токены промпта",
    ])
    for result in run.results.order_by("group_name", "case_ref", "model_key"):
        writer.writerow([
            result.model_title or result.model_key,
            result.group_name,
            result.case_name or result.case_ref,
            result.reference_source if result.reference_used else "",
            result.labels_status,
            ", ".join(str(code) for code in result.expected_codes),
            ", ".join(str(code) for code in result.parsed_codes),
            ", ".join(str(code) for code in result.matched_codes),
            ", ".join(str(code) for code in result.missed_codes),
            ", ".join(str(code) for code in result.extra_codes),
            "да" if result.exact_match else "нет",
            "" if result.precision is None else f"{result.precision:.3f}",
            "" if result.recall is None else f"{result.recall:.3f}",
            "" if result.f1 is None else f"{result.f1:.3f}",
            result.get_status_display(),
            result.error_message,
            result.fixer_model_title or result.fixer_model_key,
            result.get_fix_status_display(),
            result.get_baseline_status_display(),
            result.get_dl_status_display(),
            result.dl_failure_reason,
            result.dl_attempts,
            result.dl_comment,
            f"{result.duration_seconds:.2f}",
            result.tokens,
            result.tokens_prompt,
        ])
    response = HttpResponse(
        "﻿" + buffer.getvalue(), content_type="text/csv; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="prompt-lab-{run.run_id}.csv"'
    return response
