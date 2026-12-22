"""Небольшие HTTP-хелперы для AI-приложения."""

from urllib.parse import unquote

from django.http import HttpResponseForbidden, JsonResponse
from django.utils.html import escape
from django.views.csrf import csrf_failure

from ai.core.constants import CHECK_AI_ADMIN_PATH
from ai.auth.external import get_external_session_cookie_name

#: Текст для приложения: стоковая английская страница Django («CSRF verification
#: failed. Request aborted.») ничего не говорит нашему пользователю.
_CSRF_MESSAGE = (
    "Не удалось подтвердить отправку формы. Так бывает, если страница открыта "
    "давно или вы вошли заново в другой вкладке. Откройте страницу заново и "
    "повторите действие."
)


def _csrf_page(request, message: str) -> str:
    """Простая страница 403 с кнопкой «Открыть заново» (без Django-хелпа)."""
    path = escape(request.path_info or "/")
    return (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<title>403 — форма не отправлена</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:40px;max-width:720px}"
        "a.button{display:inline-block;margin-top:16px;padding:8px 16px;"
        "background:#417690;color:#fff;text-decoration:none;border-radius:4px}"
        "</style></head><body><h1>Форма не отправлена</h1>"
        f"<p>{escape(message)}</p>"
        f"<a class=\"button\" href=\"{path}\">Открыть страницу заново</a>"
        "</body></html>"
    )


def csrf_failure_view(request, reason=""):
    if request.path_info.startswith(CHECK_AI_ADMIN_PATH):
        message = "Не удалось подтвердить отправку формы. Откройте страницу заново и повторите проверку."
        if request.GET.get("format") == "json" or request.headers.get("Accept") == "application/json":
            return JsonResponse({"error": message}, status=403)
        return HttpResponseForbidden(message)
    if request.path_info.startswith("/ai/"):
        if request.GET.get("format") == "json" or request.headers.get("Accept") == "application/json":
            return JsonResponse({"error": _CSRF_MESSAGE}, status=403)
        return HttpResponseForbidden(_csrf_page(request, _CSRF_MESSAGE))
    return csrf_failure(request, reason=reason)


def safe_relative_url(candidate, fallback):
    """Возвращает относительный URL, если он безопасен, иначе fallback.

    Защита от open-redirect: принимает только пути, начинающиеся с '/'
    и не начинающиеся с '//' (протокол-относительный URL).
    """
    value = (candidate or "").strip()
    if value.startswith("/") and not value.startswith("//"):
        return value
    return fallback


def resolve_dl_session_id(request) -> str:
    """Извлечь session_id DLSID-сессии из кук запроса.

    Единственная точка чтения куки dl.gsu.by для DL API-прокси
    (имя куки — через ``get_external_session_cookie_name()``, значение
    проходит ``unquote`` так же, как в ``ExternalAuthMiddleware``).
    Возвращает "" если куки нет.
    """
    cookie_name = get_external_session_cookie_name()
    return unquote(request.COOKIES.get(cookie_name, "").strip())
