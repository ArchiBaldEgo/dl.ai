"""Страница статуса AI-моделей в админке."""

from .site import ai_admin_site
from django.http import HttpResponseForbidden, HttpResponseNotAllowed, JsonResponse
from django.template.response import TemplateResponse
from django.utils import timezone

from ai.core.constants import MOSCOW_TZ
from ..model_clients.registry import IMPLEMENTED_CAPABILITIES
from ai.services.model_health import (
    get_available_model_options,
    get_health_window_date,
    get_model_status_rows,
    get_refresh_progress,
    is_model_health_refresh_running,
    trigger_model_health_refresh_async,
)
from .permissions import can_access_model_status

# Три состояния бейджа способности модели (НЕ зависит от доступности модели —
# она показана отдельной колонкой «Состояние»):
#   cap-on              — способность есть у модели И реализована в приложении
#                         (зелёный);
#   cap-on cap-unimplemented — способность есть у модели, но в приложении НЕ
#                         реализована (зелёный зачёркнутый);
#   cap-off             — у модели способности нет (серый зачёркнутый).
# Логика одна и та же для серверного рендера и для JS-обновления таблицы:
# считается здесь и отдаётся готовыми классами (cap_classes).
_CAPABILITY_KEYS = ("text", "vision", "reasoning")
# Состояние бейджа → (CSS-классы, подсказка). «Зелёный зачёркнутый» — это
# зелёный бейдж (cap-on) с классом зачёркивания (cap-unimplemented).
_CAP_BADGES = {
    "on": ("cap-on", "Есть у модели и реализовано в приложении"),
    "unimplemented": ("cap-on cap-unimplemented", "Есть у модели, но в приложении не реализовано"),
    "off": ("cap-off", "У модели нет"),
}


def _capability_badge(has_capability: bool, implemented: bool) -> dict:
    if not has_capability:
        state = "off"
    elif implemented:
        state = "on"
    else:
        state = "unimplemented"
    css_class, title = _CAP_BADGES[state]
    return {"class": css_class, "title": title}


def _with_capability_badges(rows):
    """Дополнить строки состояния готовыми классами бейджей способностей."""
    enriched = []
    for row in rows:
        caps = row.get("capabilities") or {}
        enriched.append({
            **row,
            "cap_classes": {
                key: _capability_badge(
                    bool(caps.get(key)), bool(IMPLEMENTED_CAPABILITIES.get(key))
                )
                for key in _CAPABILITY_KEYS
            },
        })
    return enriched


def _serialize_model_status_rows_for_api(rows):
    serialized = []
    for row in rows:
        checked_at = row.get("checked_at")
        checked_at_msk = ""
        if checked_at:
            checked_at_msk = timezone.localtime(checked_at, MOSCOW_TZ).strftime("%d.%m.%Y %H:%M:%S")
        window_date = row.get("window_date")
        serialized.append({
            "key": row.get("key") or "",
            "title": row.get("title") or "",
            "capabilities": row.get("capabilities") or {"text": True, "vision": False, "reasoning": False},
            "cap_classes": row.get("cap_classes") or {},
            "is_active": bool(row.get("is_active")),
            "status_label": row.get("status_label") or "",
            "window_date": window_date.isoformat() if window_date else "",
            "checked_at_msk": checked_at_msk,
            "is_current_window": bool(row.get("is_current_window")),
            "last_http_code": row.get("last_http_code") if row.get("last_http_code") is not None else None,
            "last_http_code_label": row.get("last_http_code_label") or "",
            "billing": row.get("billing") or "",
            "billing_label": row.get("billing_label") or "",
        })
    return serialized


def admin_model_status_view(request):
    if not can_access_model_status(request):
        return HttpResponseForbidden("Access denied")

    refresh_message = ""
    refresh_error = ""

    if request.method == "POST" and request.POST.get("action") == "refresh_models":
        try:
            if trigger_model_health_refresh_async():
                refresh_message = "Обновление моделей запущено в фоне. Окно 04:00 МСК не изменяется."
            else:
                refresh_message = "Обновление уже выполняется. Дождитесь завершения."
        except Exception as exc:
            refresh_error = f"Не удалось запустить обновление моделей: {exc}"

    context = {
        **ai_admin_site.each_context(request),
        "title": "AI: Состояние моделей",
        "health_window_date": get_health_window_date().strftime("%d.%m.%Y"),
        "model_status_rows": _with_capability_badges(get_model_status_rows()),
        "refresh_message": refresh_message,
        "refresh_error": refresh_error,
        "refresh_in_progress": is_model_health_refresh_running(),
        "arm_model_status_refresh_url": "/ai/admin/arm/models/refresh/",
        "arm_model_status_state_url": "/ai/admin/arm/models/state/",
    }
    return TemplateResponse(request, "admin/ai/model_status.html", context)


def admin_model_status_state_view(request):
    if not can_access_model_status(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    rows = _with_capability_badges(get_model_status_rows())
    progress = get_refresh_progress()
    return JsonResponse({
        "ok": True,
        "health_window_date": get_health_window_date().strftime("%d.%m.%Y"),
        "refresh_in_progress": is_model_health_refresh_running(),
        # Прогресс sweep'а для бара обновления (N / M · %).
        "refresh_progress": {
            "status": progress.get("status", ""),
            "completed": int(progress.get("completed") or 0),
            "total": int(progress.get("total") or 0),
            "current": progress.get("current", ""),
        },
        "model_status_rows": _serialize_model_status_rows_for_api(rows),
    })


def admin_model_status_refresh_view(request):
    if not can_access_model_status(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    try:
        started = trigger_model_health_refresh_async()
    except Exception as exc:
        return JsonResponse(
            {"ok": False, "message": f"Не удалось запустить обновление моделей: {exc}"},
            status=500,
        )

    if started:
        message = "Обновление моделей запущено в фоне. Окно 04:00 МСК не изменяется."
    else:
        message = "Обновление уже выполняется. Дождитесь завершения."

    return JsonResponse({
        "ok": True,
        "message": message,
        "refresh_in_progress": is_model_health_refresh_running(),
    })
