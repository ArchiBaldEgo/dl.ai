"""JSON-эндпоинты двухшагового выбора задач/программ.

Страница «Пакетный поиск ошибок» сначала выбирает задачи, затем программы.
Вьюхи только разбирают запрос и сериализуют ответ; вся работа с DL/архивом/БД
живёт в ``ai/services/find_error_selection.py``.
"""

from __future__ import annotations

import json

from django.http import HttpResponseForbidden, HttpResponseNotAllowed, JsonResponse

from ..models import FindErrorCaseGroup
from ..services.find_error_import import FindErrorImportError
from ..services.find_error_selection import (
    FindErrorSelectionError,
    fetch_dl_programs,
    import_selected_archive_programs,
    import_selected_archive_tasks,
    import_selected_dl_programs,
    import_selected_dl_tasks,
    inspect_archive,
    search_programs,
    search_tasks,
)
from .permissions import can_access_prompt_lab


def _deny():
    return HttpResponseForbidden("Access denied")


def _json_body(request):
    try:
        payload = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _session_id(request, payload):
    from ai.core.http_utils import resolve_dl_session_id

    return (
        str(payload.get("session_id") or "").strip()
        or request.session.get("external_session_id", "").strip()
        or resolve_dl_session_id(request)
    )


def _error(exc, status=400):
    return JsonResponse({"ok": False, "error": str(exc)}, status=status)


def _list(value):
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def admin_lab_tasks_dl_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = import_selected_dl_tasks(
            user=request.user,
            session_id=_session_id(request, payload),
            course_id=int(payload.get("course_id") or 0),
            node_ids=_list(payload.get("node_ids")),
            language_id=payload.get("language_id") or None,
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_tasks_archive_inspect_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    try:
        result = inspect_archive(
            uploaded_file=request.FILES.get("archive"),
            user=request.user,
            mode="tasks",
            dataset_key=(request.POST.get("dataset_key") or "").strip(),
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_tasks_archive_import_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = import_selected_archive_tasks(
            token=str(payload.get("token") or ""),
            user=request.user,
            paths=_list(payload.get("paths")),
            language_id=payload.get("language_id") or None,
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_tasks_db_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = search_tasks(
            language_id=payload.get("language_id") or None,
            dataset=(payload.get("dataset") or "").strip(),
            query=(payload.get("query") or "").strip(),
            has_statement=bool(payload.get("has_statement")),
            has_reference=bool(payload.get("has_reference")),
        )
    except (FindErrorSelectionError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_programs_dl_fetch_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = fetch_dl_programs(
            session_id=_session_id(request, payload),
            group_ids=_list(payload.get("group_ids")),
            extension=(payload.get("extension") or "").strip(),
            limit_per_task=max(0, int(payload.get("limit_per_task") or 0)),
        )
    except (FindErrorSelectionError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_programs_dl_import_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = import_selected_dl_programs(
            user=request.user,
            session_id=_session_id(request, payload),
            selected=payload.get("programs") or [],
            language_id=payload.get("language_id") or None,
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_programs_archive_inspect_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    raw_ids = request.POST.get("group_ids") or "[]"
    try:
        group_ids = json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
    except (TypeError, ValueError):
        group_ids = []
    groups = list(
        FindErrorCaseGroup.objects
        .filter(pk__in=_list(group_ids))
        .select_related("programming_language")
    )
    try:
        result = inspect_archive(
            uploaded_file=request.FILES.get("archive"),
            user=request.user,
            mode="programs",
            extension=(request.POST.get("extension") or "").strip(),
            dataset_key=(request.POST.get("dataset_key") or "").strip(),
            groups=groups,
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_programs_archive_import_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = import_selected_archive_programs(
            token=str(payload.get("token") or ""),
            user=request.user,
            selections=payload.get("selections") or [],
            language_id=payload.get("language_id") or None,
        )
    except (FindErrorSelectionError, FindErrorImportError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})


def admin_lab_programs_db_view(request):
    if not can_access_prompt_lab(request):
        return _deny()
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    payload = _json_body(request)
    try:
        result = search_programs(
            group_ids=_list(payload.get("group_ids")),
            language_id=payload.get("language_id") or None,
            status=(payload.get("status") or "").strip(),
            labels_status=(payload.get("labels_status") or "").strip(),
            baseline_status=(payload.get("baseline_status") or "").strip(),
            code=payload.get("code") or None,
            query=(payload.get("query") or "").strip(),
        )
    except (FindErrorSelectionError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"ok": True, **result})
