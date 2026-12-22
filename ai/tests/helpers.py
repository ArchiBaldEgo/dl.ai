"""Общие хелперы и миксины тестов (выделены из ai/tests.py)."""
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.middleware import SessionMiddleware
import json
import requests
from ai.models import AIAccessGroup


def make_prompt_developer(user):
    """Зачисляет юзера во встроенную группу доступа «Разработчик промптов».

    Прежний способ — Django-Group `prompt_developer` — удалён: все проверки
    прав резолвят ключи AIAccessGroup (см. ai/admin/permissions.py).
    """
    from ai.admin.permissions import add_user_to_builtin_ai_group
    from ai.core.constants import BUILTIN_GROUP_PROMPT_DEV
    return add_user_to_builtin_ai_group(user, BUILTIN_GROUP_PROMPT_DEV)

def make_developer(user):
    """Зачисляет юзера во встроенную группу «Разработчик» (page.tasks и пр.)."""
    from ai.admin.permissions import add_user_to_builtin_ai_group
    from ai.core.constants import BUILTIN_GROUP_DEVELOPER
    return add_user_to_builtin_ai_group(user, BUILTIN_GROUP_DEVELOPER)

def make_ai_group_member(user, group_name):
    """Зачисляет юзера в произвольную группу доступа (обычно создана тестом)."""
    from ai.models import AIAccessGroup
    group, _ = AIAccessGroup.objects.get_or_create(name=group_name)
    user.ai_access_groups.add(group)
    return group

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

_WEBP_BYTES = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 8

def _docx_zip(paragraphs=("Hello DOCX",), extra=None, document_xml=None):
    """Минимальный DOCX (zip с ``word/document.xml``) для тестов."""
    import zipfile
    from io import BytesIO

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        if document_xml is None:
            body = "".join(
                f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs
            )
            document_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                'wordprocessingml/2006/main">'
                f"<w:body>{body}</w:body></w:document>"
            )
        archive.writestr("word/document.xml", document_xml)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()

def _xlsx_bytes(rows=((1, "a"), (2, "b"))):
    """Минимальный XLSX через openpyxl."""
    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(list(row))
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()

async def _text_only_handler(message, client_id, **kwargs):
    return ("ok", 0, False, False, 0)

async def _ollama_like_handler(message, client_id, *, images=None):
    _ollama_like_handler.seen = images
    return ("ok", 0, False, False, 0)

_ollama_like_handler.__module__ = "ai.model_clients.ollama"

class _StubRegistry:
    def __init__(self, handler):
        self._handler = handler

    def get(self, key):
        return {"handler": self._handler} if key == "Stub" else None

    def keys(self):
        return ["Stub"]

    def handler(self, key):
        return self._handler if key == "Stub" else None

    def title(self, key):
        return "Stub title"

    def title_to_key(self):
        return {}

class UpdateLogAdminViewMixin:
    """Request-заготовки для тестов страницы «Обновления» (ai/admin/updates.py)."""

    def _make_request(self, user=None, params=None):
        request = self.factory.get("/ai/admin/updates/", data=params or {})
        request.user = user or self.superuser
        request.user_info = {"userId": getattr(user, "username", "test")}
        request.COOKIES = {"userId": getattr(user, "username", "test")}
        request.session = {"admin_fresh_auth": True}
        return request

    def _call_view(self, request):
        """Call admin_updates_view bypassing admin_view decorator checks."""
        from ai.admin.updates import admin_updates_view
        # The view is wrapped by admin_view which checks DLSID auth.
        # We need to bypass that for testing — call the inner function directly.
        import ai.admin.site as site_module
        original_admin_view = site_module.ai_admin_site.admin_view

        # Temporarily replace admin_view with a passthrough
        def passthrough_admin_view(view, cacheable=False):
            return view
        site_module.ai_admin_site.admin_view = passthrough_admin_view

        # Re-import to get the unwrapped view
        import importlib
        import ai.admin.updates as updates_module
        importlib.reload(updates_module)
        response = updates_module.admin_updates_view(request)

        # Restore
        site_module.ai_admin_site.admin_view = original_admin_view
        return response

    def _call_unwrapped(self, view_name, request, *args, **kwargs):
        """Вызвать view из ai.admin.updates в обход admin_view (как _call_view)."""
        import importlib
        import ai.admin.site as site_module

        original_admin_view = site_module.ai_admin_site.admin_view
        site_module.ai_admin_site.admin_view = (
            lambda view, cacheable=False: view
        )
        try:
            import ai.admin.updates as updates_module
            importlib.reload(updates_module)
            return getattr(updates_module, view_name)(request, *args, **kwargs)
        finally:
            site_module.ai_admin_site.admin_view = original_admin_view
            importlib.reload(updates_module)

def async_to_sync_runner(coro):
    import asyncio
    return asyncio.run(coro)

class _AdminViewRequestMixin:
    """Request с сессией, провижненным пользователем и admin_fresh_auth —
    чтобы @ai_admin_site.admin_view пропустил запрос (патчится внешний id)."""

    def _admin_request(self, user, method="get", path="/ai/admin/", data=None, content_type=None):
        from django.contrib.messages.middleware import MessageMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware

        # content_type="application/json" — когда data сырой JSON-текст
        # (encode_multipart понимает только словари).
        if content_type is not None:
            request = getattr(self.factory, method)(
                path, data=data or {}, content_type=content_type,
            )
        else:
            request = getattr(self.factory, method)(path, data=data or {})
        SessionMiddleware(lambda req: None).process_request(request)
        MessageMiddleware(lambda req: None).process_request(request)
        request.user = user
        request._ai_provisioned_user = user
        request.session["admin_fresh_auth"] = True
        # admin_view оборачивает вью в csrf_protect — для RequestFactory
        # (без CsrfViewMiddleware) это всегда 403. Документированный способ
        # отключить проверку в тестах — атрибут _dont_enforce_csrf_checks.
        request._dont_enforce_csrf_checks = True
        return request

    def _view_as_group(self, name, keys):
        """Группа доступа с набором ключей (для честной эмуляции «Посмотреть как…»)."""
        from ai.models import AIAccessGroup, AIAdminGroupPermission
        group = AIAccessGroup.objects.create(name=name)
        for key in keys:
            perm, _ = AIAdminGroupPermission.objects.get_or_create(
                key=key,
                defaults={"label": key, "section": key.split(".")[0]},
            )
            group.permissions.add(perm)
        return group

    def _enter_view_as(self, request, group):
        """Включить честную эмуляцию: сессия + stash на request.user
        (admin_view проставляет stash в проде — в тесте зовём вручную)."""
        from ai.admin.guest_mode import SESSION_KEY, apply_view_as_user
        request.session[SESSION_KEY] = group.pk
        apply_view_as_user(request)

    def _leave_view_as(self, user):
        """Снять stash с ИНСТАНСА юзера: в тестах юзер переиспользуется между
        запросами (в проде Django пересоздаёт request.user на каждый запрос),
        и эмуляция иначе «прилипла» бы к следующим проверкам того же объекта."""
        from ai.admin.guest_mode import VIEW_AS_ATTR
        if hasattr(user, VIEW_AS_ATTR):
            delattr(user, VIEW_AS_ATTR)

def _fake_translate_chunk(counter):
    """Мок _translate_chunk: считает вызовы, возвращает «[lang]текст»."""
    def fake(chunk, google_lang):
        counter.append(1)
        return f"[{google_lang}]{chunk}"
    return fake

def _fake_response(status_code, payload):
    """Подделка requests.Response для тестов клиента DL."""
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response
