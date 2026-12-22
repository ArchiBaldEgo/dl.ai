# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import SimpleTestCase, RequestFactory, TestCase, override_settings
from pathlib import Path
import json
import time
from django.http import HttpResponse
from django.utils import timezone
from asgiref.sync import async_to_sync
from unittest.mock import patch
from types import SimpleNamespace
import os
from ai.admin import PromptAdmin
from ai.auth.middleware import ExternalAuthMiddleware
from ai.auth.account import get_or_create_user_from_external
from ai.models import AIAccessGroup, AIAppSettings, AIRequestLog, AIWizardSeen, ExternalDLAccount, GuestAccessAccount, Prompt, SharedPrompt, UpdateLog
from ai.views import chat_view, get_prompts, set_password_view

from .helpers import (
    _AdminViewRequestMixin,
    make_developer,
    make_prompt_developer,
)


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
class ExternalAuthMiddlewareTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # L2-кэш авторизации не должен протекать между тестами
        self.factory = RequestFactory()
        self.middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.user_model = get_user_model()

    def _add_session(self, request):
        SessionMiddleware(lambda req: None).process_request(request)

    def test_test_panel_login_no_longer_skips_external_auth(self):
        request = self.factory.get("/ai/test-panel/login/")
        self._add_session(request)

        response = self.middleware(request)

        # Middleware now treats /ai/test-panel/login/ as a regular path:
        # no DLSID, no user_info → 302 redirect to dl.gsu.by.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.gsu.by")

    def test_authenticated_user_without_dlsid_is_redirected(self):
        # A live Django session alone is NOT enough — the user must
        # also have a DLSID. Otherwise a stale session cookie from a
        # superuser would grant access under someone else's identity.
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = SimpleNamespace(is_authenticated=True, pk=1)

        response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.gsu.by")

    def test_session_is_rebound_when_dlsid_belongs_to_different_user(self):
        # Stale Django session belongs to pk=1 (e.g. a former superuser),
        # but the current DLSID authenticates user 42. Middleware must
        # rebind the session so the local user matches the external one.
        from django.contrib.auth.models import User
        from ai.models import ExternalDLAccount

        stale = User.objects.create_user(
            username="stale-superuser",
            password="x",
            is_superuser=True,
            is_staff=True,
        )
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = stale
        request.COOKIES["DLSID"] = "session-123"
        # Fresh user so the real provisioning path (not a mock) runs
        # end-to-end; базовую группу создаст сам провижининг.
        fresh = User.objects.create_user(username="alice", password="x")
        ExternalDLAccount.objects.create(user=fresh, external_user_id="42")

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": 42, "login": "alice", "firstName": "Alice"},
        ):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        # After middleware the request must be bound to the fresh user,
        # not the stale superuser.
        self.assertEqual(request.user.pk, fresh.pk)
        self.assertEqual(request.user.username, "alice")

    def test_cached_user_info_skips_external_call(self):
        # Even for admin paths the middleware now provisions a local user.
        from ai.models import ExternalDLAccount
        u = self.user_model.objects.create_user(username="user_42", password="x")
        ExternalDLAccount.objects.create(user=u, external_user_id="42")

        request = self.factory.get("/ai/admin/")
        self._add_session(request)
        request.COOKIES["DLSID"] = "session-123"
        request.session["external_session_id"] = "session-123"
        request.session["external_user_info"] = {"userId": "42"}
        # Свежий кэш (< TTL) — ревалидация DLSID не требуется.
        request.session["external_user_info_fetched_at"] = time.time()

        with patch("ai.auth.middleware.fetch_external_user_info") as fetch_user_info:
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        fetch_user_info.assert_not_called()
        self.assertEqual(request.user_info, {"userId": "42"})

    def test_stale_cached_user_info_revalidates_dlsid_in_background(self):
        # Кэш старше TTL → ревалидация DLSID запускается в ФОНЕ; запрос
        # отдаёт stale-кэш немедленно и не ждёт dl.gsu.by.
        from ai.models import ExternalDLAccount
        u = self.user_model.objects.create_user(username="user_42b", password="x")
        ExternalDLAccount.objects.create(user=u, external_user_id="42")

        request = self.factory.get("/ai/admin/")
        self._add_session(request)
        request.COOKIES["DLSID"] = "session-123"
        request.session["external_session_id"] = "session-123"
        request.session["external_user_info"] = {"userId": "42"}
        # Протухший кэш: fetched_at далеко в прошлом → (now - fetched_at) >= TTL.
        request.session["external_user_info_fetched_at"] = time.time() - 3600

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=AssertionError("request path must not call dl.gsu.by"),
        ) as fetch_user_info, patch.object(
            self.middleware, "_schedule_user_info_refresh"
        ) as schedule_refresh:
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        fetch_user_info.assert_not_called()
        schedule_refresh.assert_called_once_with("session-123")
        self.assertEqual(request.user_info, {"userId": "42"})

    def test_background_refresh_updates_l2_cache(self):
        from ai.auth.middleware import ExternalAuthMiddleware

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "42", "login": "alice"},
        ):
            self.middleware._refresh_user_info("session-123", "lock-key")

        cached, fetched_at = self.middleware._load_external_user_info("session-123")
        self.assertEqual(cached, {"userId": "42", "login": "alice"})
        self.assertGreater(fetched_at, 0)

    def test_background_unauthorized_sets_tombstone(self):
        from django.core.cache import cache
        from ai.auth.external import ExternalAuthUnauthorized

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            self.middleware._refresh_user_info("session-123", "lock-key")

        key = self.middleware._invalid_cache_key("session-123")
        self.assertTrue(cache.get(key))

    def test_unavailable_background_refresh_keeps_stale_cache(self):
        from ai.auth.external import ExternalAuthUnavailable

        self.middleware._cache_external_user_info("session-123", {"userId": "42"})
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("dl.gsu.by down"),
        ):
            self.middleware._refresh_user_info("session-123", "lock-key")

        cached, _ = self.middleware._load_external_user_info("session-123")
        self.assertEqual(cached, {"userId": "42"})

    def test_unavailable_external_api_returns_503_without_cache(self):
        # dl.gsu.by недоступен И кэша нет → 503 (некому предоставить доступ).
        from ai.auth.external import ExternalAuthUnavailable

        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.COOKIES["DLSID"] = "session-123"

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("dl.gsu.by down"),
        ):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 503)

class DevAuthBypassTests(TestCase):
    """AI_DEV_AUTH_BYPASS: fake-суперпользователь без DLSID, только при DEBUG.

    Инварианты bypass: request.user_info + session["external_user_info"]
    (WS-фолбэк), login + rotate CSRF, _ai_provisioned_user, usable password
    (иначе admin_view уводит на set-password). При DEBUG=False или без флага
    middleware ведёт себя как раньше (302).
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.user_model = get_user_model()
        # Базовое состояние — флаг выключен; отдельные тесты включают точечно.
        env = patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": ""})
        env.start()
        self.addCleanup(env.stop)

    def _add_session(self, request):
        SessionMiddleware(lambda req: None).process_request(request)

    @override_settings(DEBUG=True)
    def test_bypass_provisions_local_superuser_without_dlsid(self):
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        user = request._ai_provisioned_user
        self.assertTrue(user.is_authenticated)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)
        self.assertEqual(user.username, "dev_admin")
        self.assertTrue(user.has_usable_password())
        self.assertEqual(request.user_info["userId"], "999999")
        self.assertEqual(request.user.pk, user.pk)
        self.assertTrue(ExternalDLAccount.objects.filter(external_user_id="999999").exists())
        self.assertEqual(request.session["external_user_info"]["userId"], "999999")
        self.assertTrue(request.session["admin_fresh_auth"])

    @override_settings(DEBUG=True)
    def test_bypass_reuses_existing_user(self):
        # Два запроса с независимыми сессиями — один и тот же юзер,
        # дублей username нет, права сохраняются.
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            first = self.factory.get("/ai/chat/")
            self._add_session(first)
            first.user = AnonymousUser()
            self.middleware(first)

            second = self.factory.get("/ai/chat/")
            self._add_session(second)
            second.user = AnonymousUser()
            self.middleware(second)

        self.assertEqual(self.user_model.objects.filter(username="dev_admin").count(), 1)
        self.assertEqual(second._ai_provisioned_user.pk, first._ai_provisioned_user.pk)
        self.assertTrue(second._ai_provisioned_user.is_superuser)

    @override_settings(DEBUG=True)
    def test_bypass_promotes_existing_non_superuser(self):
        # Юзер dev_admin уже существовал (копия БД / прошлый прогон) со своим
        # ExternalDLAccount на 999999, но без прав — bypass повышает его
        # (промоут idempotent, не только при created=True).
        existed = self.user_model.objects.create_user(username="dev_admin", password="x")
        ExternalDLAccount.objects.create(user=existed, external_user_id="999999")
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            self.middleware(request)

        user = self.user_model.objects.get(username="dev_admin")
        self.assertEqual(request._ai_provisioned_user.pk, existed.pk)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)

    @override_settings(DEBUG=False)
    def test_bypass_inert_when_debug_false(self):
        # Prod-защита: любой флаг при DEBUG=False игнорируется — редирект как раньше.
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.gsu.by")
        self.assertEqual(ExternalDLAccount.objects.count(), 0)

    def test_bypass_inert_without_flag(self):
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()

        with override_settings(DEBUG=True):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(ExternalDLAccount.objects.count(), 0)

    @override_settings(DEBUG=True)
    def test_bypass_does_not_shadow_valid_dlsid_session(self):
        # Валидная DLSID-кука — обычный путь, bypass не мешает и
        # ничего не повышает в правах.
        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()
        request.COOKIES["DLSID"] = "session-123"

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            with patch(
                "ai.auth.middleware.fetch_external_user_info",
                return_value={"userId": "77", "login": "alice", "firstName": "Alice"},
            ):
                response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user_info["userId"], "77")
        self.assertFalse(request.user.is_superuser)
        self.assertFalse(ExternalDLAccount.objects.filter(external_user_id="999999").exists())

    @override_settings(DEBUG=True)
    def test_bypass_fallback_on_dlsid_unauthorized(self):
        from ai.auth.external import ExternalAuthUnauthorized

        request = self.factory.get("/ai/chat/")
        self._add_session(request)
        request.user = AnonymousUser()
        request.COOKIES["DLSID"] = "stale-session"

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            with patch(
                "ai.auth.middleware.fetch_external_user_info",
                side_effect=ExternalAuthUnauthorized("invalid DLSID"),
            ):
                response = self.middleware(request)

        # Протухшая DLSID не зацикливает на редиректе: bypass перелогинит
        # fake-пользователем, локальная сессия не сломана.
        self.assertEqual(response.status_code, 200)
        self.assertTrue(request.user.is_authenticated)
        self.assertEqual(request.user_info["userId"], "999999")

    @override_settings(DEBUG=True)
    def test_bypass_end_to_end_chat_and_admin(self):
        # Интеграционно, через реальный стек middleware: чат отвечает без
        # куки, админка не уводит на login/set-password/dl.gsu.by.
        # Триггер self-heal свипа глушим: он стартует поток с отдельным
        # соединением, которое коммитит AIModelHealthRun(window_date=сегодня)
        # в обход TestCase-rollback и ломает последующие ModelHealth-тесты.
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            with patch("ai.views.trigger_model_health_refresh_async"):
                chat = self.client.get("/ai/chat/")
                self.assertEqual(chat.status_code, 200)

                admin_page = self.client.get("/ai/admin/")
                self.assertEqual(admin_page.status_code, 200)
                self.assertNotEqual(admin_page.get("Location", ""), "/ai/admin/set-password/")
                self.assertNotIn("dl.gsu.by", admin_page.get("Location", ""))

    @override_settings(DEBUG=True)
    def test_bypass_does_not_affect_skipped_paths(self):
        # /health в skip-листе — провижининга нет, пользователь анонимный.
        request = self.factory.get("/health")
        self._add_session(request)
        request.user = AnonymousUser()

        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(request.user.is_authenticated)
        self.assertEqual(ExternalDLAccount.objects.count(), 0)

class GuestAccessTests(TestCase):
    """Гостевой вход без DLSID (AIAppSettings.guest_access_enabled).

    Инварианты: автоматический вход по HTML-переходу, одна учётка на браузер
    (cookie ai_guest_token), никакого DL-наследства в сессии, блокировка
    отдельного гостя и глобальное выключение.
    """

    def setUp(self):
        from ai.services.guest_access import GUEST_COOKIE_NAME, GUEST_SESSION_KEY

        self.factory = RequestFactory()
        self.middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.user_model = get_user_model()
        self.cookie_name = GUEST_COOKIE_NAME
        self.session_key = GUEST_SESSION_KEY
        env = patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": ""})
        env.start()
        self.addCleanup(env.stop)
        self._set_enabled(False)

    def _set_enabled(self, value):
        AIAppSettings.objects.update_or_create(
            pk=1, defaults={"guest_access_enabled": value}
        )

    def _add_session(self, request):
        SessionMiddleware(lambda req: None).process_request(request)

    def _guest_request(self, path="/ai/chat/", accept="text/html", **extra):
        request = self.factory.get(path, HTTP_ACCEPT=accept, **extra)
        self._add_session(request)
        request.user = AnonymousUser()
        return request

    def test_disabled_by_default_redirects_without_creating_guest(self):
        request = self._guest_request()
        response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.gsu.by")
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_enabled_creates_guest_and_logs_in(self):
        self._set_enabled(True)
        request = self._guest_request()
        response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        profile = GuestAccessAccount.objects.select_related("user").get()
        self.assertEqual(request.user.pk, profile.user_id)
        self.assertEqual(request.session.get(self.session_key), profile.user_id)
        self.assertEqual(response.cookies[self.cookie_name].value is not None, True)
        # Гость не должен унаследовать DL-identity.
        self.assertNotIn("external_session_id", request.session)
        self.assertNotIn("external_user_info", request.session)
        self.assertFalse(profile.user.is_staff)
        self.assertFalse(profile.user.is_superuser)
        self.assertFalse(profile.user.has_usable_password())

    def test_cookie_restores_same_guest_without_duplicate(self):
        self._set_enabled(True)
        first = self._guest_request()
        first_response = self.middleware(first)
        token = first_response.cookies[self.cookie_name].value
        profile = GuestAccessAccount.objects.get()

        second = self._guest_request(HTTP_COOKIE=f"{self.cookie_name}={token}")
        response = self.middleware(second)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 1)
        self.assertEqual(second.user.pk, profile.user_id)
        self.assertEqual(response.cookies[self.cookie_name].value, token)

    def test_stale_dl_session_keys_are_cleared_for_guest(self):
        self._set_enabled(True)
        request = self._guest_request()
        request.session["external_session_id"] = "stale-dlsid"
        request.session["external_user_info"] = {"userId": "42", "canUseAi": False}
        request.session["ai_provisioned_external_id"] = "42"
        request.session["ai_provisioned_user_pk"] = 999
        request.session["admin_fresh_auth"] = True

        self.middleware(request)

        for key in (
            "external_session_id",
            "external_user_info",
            "external_user_info_fetched_at",
            "ai_provisioned_external_id",
            "ai_provisioned_user_pk",
            "admin_fresh_auth",
        ):
            self.assertNotIn(key, request.session)
        self.assertEqual(request.session.get(self.session_key), request.user.pk)

    def test_invalid_dlsid_falls_back_to_guest_when_enabled(self):
        from ai.auth.external import ExternalAuthUnauthorized

        self._set_enabled(True)
        request = self._guest_request()
        request.COOKIES["DLSID"] = "stale-dlsid"

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        profile = GuestAccessAccount.objects.select_related("user").get()
        self.assertEqual(request.user.pk, profile.user_id)
        self.assertNotIn("external_session_id", request.session)
        self.assertNotIn("external_user_info", request.session)

    def test_invalid_dlsid_redirects_when_guest_disabled(self):
        from ai.auth.external import ExternalAuthUnauthorized

        request = self._guest_request()
        request.COOKIES["DLSID"] = "stale-dlsid"

        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_empty_user_info_is_treated_as_unauthorized(self):
        self._set_enabled(True)
        request = self._guest_request()
        request.COOKIES["DLSID"] = "anonymous-dlsid"

        # DL отвечает 200, но без userId — это всё равно «не авторизован».
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"login": "anonymous"},
        ):
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 1)

    def test_ignored_dlsid_skips_external_api(self):
        from ai.services.guest_access import remember_ignored_dlsid

        self._set_enabled(True)
        request = self._guest_request()
        request.COOKIES["DLSID"] = "stale-dlsid"
        remember_ignored_dlsid(request, "stale-dlsid")

        with patch("ai.auth.middleware.fetch_external_user_info") as mocked:
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        mocked.assert_not_called()
        self.assertEqual(GuestAccessAccount.objects.count(), 1)

    def test_non_html_request_does_not_create_guest(self):
        self._set_enabled(True)
        request = self._guest_request(accept="application/json")
        response = self.middleware(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_admin_path_does_not_create_guest(self):
        self._set_enabled(True)
        request = self._guest_request(path="/ai/admin/")
        response = self.middleware(request)

        # Optional-путь админки пропускается до собственной проверки права.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_blocked_guest_is_rejected_and_not_recreated(self):
        from ai.services.guest_access import block_guest

        self._set_enabled(True)
        first = self._guest_request()
        first_response = self.middleware(first)
        token = first_response.cookies[self.cookie_name].value
        profile = GuestAccessAccount.objects.select_related("user").get()

        block_guest(profile)
        second = self._guest_request(HTTP_COOKIE=f"{self.cookie_name}={token}")
        response = self.middleware(second)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 1)
        self.assertFalse(second.user.is_authenticated)
        self.assertNotIn(self.session_key, second.session)

    def test_disabling_access_logs_out_existing_guest(self):
        self._set_enabled(True)
        first = self._guest_request()
        self.middleware(first)
        profile = GuestAccessAccount.objects.select_related("user").get()

        self._set_enabled(False)
        second = self._guest_request()
        second.user = profile.user
        second.session[self.session_key] = profile.user_id
        second.session[SESSION_KEY] = profile.user_id

        response = self.middleware(second)

        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, second.session)
        self.assertNotIn(self.session_key, second.session)

    def test_page_access_allows_active_guest_only(self):
        from ai.views import _has_page_access

        self._set_enabled(True)
        request = self._guest_request()
        self.middleware(request)

        self.assertTrue(_has_page_access(request))
        request.user.is_active = False
        self.assertFalse(_has_page_access(request))

    def test_guest_denied_in_admin(self):
        from ai.admin.site import ai_admin_site

        self._set_enabled(True)
        request = self._guest_request(path="/ai/admin/")
        self.middleware(request)

        self.assertFalse(ai_admin_site.has_permission(request))

    def test_ws_auth_rejects_inactive_user(self):
        from ai.services.auth import WebSocketAuthService

        service = WebSocketAuthService()
        user = self.user_model.objects.create_user(username="guest_ws")
        self.assertIs(service._get_scope_user({"user": user}), user)
        user.is_active = False
        self.assertIsNone(service._get_scope_user({"user": user}))

class AdminExternalAuthTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _request(self, method="get", path="/ai/admin/", data=None, user_id="12345"):
        request = getattr(self.factory, method)(path, data=data or {})
        SessionMiddleware(lambda req: None).process_request(request)
        request.user = AnonymousUser()
        request.user_info = {"userId": user_id}
        return request

    def test_has_permission_rejects_anonymous(self):
        from ai.admin.site import ai_admin_site
        request = self._request()
        self.assertFalse(ai_admin_site.has_permission(request))

    def test_has_permission_rejects_session_user_mismatch(self):
        from ai.admin.site import ai_admin_site
        user = self.user_model.objects.create_user(
            username="other-user",
            password="initial-pass",
        )
        # Request has no user_info, no uid, no DLID cookie — i.e. the
        # DLSID chain is broken. has_permission must refuse, regardless
        # of the local session.
        request = self._request(user_id=None)
        request.user = user
        self.assertFalse(ai_admin_site.has_permission(request))

    def test_has_permission_rejects_stale_session_under_other_dlsid(self):
        # The local session is bound to user 99, but the DLSID chain
        # on the current request authenticates user 12345. This is
        # exactly the cross-account bug: a stale superuser session
        # must NOT grant access on someone else's DLSID.
        from ai.admin.site import ai_admin_site
        stale = self.user_model.objects.create_user(
            username="99",
            password="initial-pass",
            is_superuser=True,
            is_staff=True,
        )
        legit = self.user_model.objects.create_user(username="12345", password="initial-pass")
        make_prompt_developer(legit)
        request = self._request(user_id="12345")
        request.user = stale
        self.assertFalse(ai_admin_site.has_permission(request))

    def test_has_permission_accepts_matching_prompt_developer(self):
        from ai.admin.site import ai_admin_site
        from ai.models import ExternalDLAccount
        user = self.user_model.objects.create_user(
            username="12345",
            password="initial-pass",
        )
        make_prompt_developer(user)
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        request = self._request(user_id="12345")
        request.user = user
        self.assertTrue(ai_admin_site.has_permission(request))

    def test_get_admin_user_uses_external_account_not_username(self):
        """A username matching the external id must not win over ExternalDLAccount."""
        from ai.auth.backends import get_admin_user_by_external_id
        from ai.models import ExternalDLAccount

        # A colliding username with a password: the old lookup returned this
        # user and caused an admin <-> set-password redirect loop.
        self.user_model.objects.create_user(username="186638", password="pass-123")
        # The real user mapped by the external API.
        real_user = self.user_model.objects.create_user(username="real-186638")
        ExternalDLAccount.objects.create(user=real_user, external_user_id="186638")

        resolved = get_admin_user_by_external_id("186638")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.pk, real_user.pk)

    def test_new_external_user_sets_password_once_and_is_created(self):
        request = self._request(
            method="post",
            path="/ai/admin/set-password/",
            data={
                "next": "/ai/admin/",
                "new_password": "strong-pass-123",
                "new_password_confirm": "strong-pass-123",
            },
            user_id="67890",
        )

        response = set_password_view(request)

        user = self.user_model.objects.get(username="67890")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/")
        self.assertTrue(user.check_password("strong-pass-123"))
        self.assertEqual(request.session[SESSION_KEY], str(user.pk))

    def test_admin_external_users_are_assigned_users_group(self):
        request = self._request(
            method="post",
            path="/ai/admin/set-password/",
            data={
                "next": "/ai/admin/",
                "new_password": "strong-pass-123",
                "new_password_confirm": "strong-pass-123",
            },
            user_id="24680",
        )

        set_password_view(request)

        # Baseline новой аудитории — встроенная группа «Пользователи»
        # (без прав: входа в админку нет вовсе). Роли выдаёт суперюзер.
        from ai.core.constants import BUILTIN_GROUP_PROMPT_DEV, BUILTIN_GROUP_USERS
        from ai.models import AIAccessGroup

        users_group = AIAccessGroup.objects.get(name=BUILTIN_GROUP_USERS)
        user = self.user_model.objects.get(username="24680")
        self.assertTrue(user.ai_access_groups.filter(pk=users_group.pk).exists())
        self.assertFalse(
            user.ai_access_groups.filter(name=BUILTIN_GROUP_PROMPT_DEV).exists()
        )

    def test_set_password_denied_for_plain_user_without_admin_access(self):
        """Страница первого пароля — тоже админка: обычный «Пользователь»
        в неё не попадает (иначе установка пароля стала бы лазейкой)."""
        from ai.admin.site import ai_admin_site
        from ai.models import ExternalDLAccount

        user = self.user_model.objects.create_user(username="plain-12345", password="pass-123")
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        request = self._request(path="/ai/admin/set-password/", user_id="12345")
        request.user = user
        self.assertFalse(ai_admin_site.has_permission(request))

        make_prompt_developer(user)
        self.assertTrue(ai_admin_site.has_permission(request))

    def test_login_shows_no_access_page_for_plain_user(self):
        """DLSID валиден, но page.admin нет: вместо бесконечного цикла
        login → index → login — честная страница «Нет доступа» (403)."""
        from ai.admin.site import ai_admin_site
        from ai.models import ExternalDLAccount

        user = self.user_model.objects.create_user(username="plain-login", password="pass-123")
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        request = self._request(path="/ai/admin/login/", user_id="12345")
        request.user = user

        response = ai_admin_site.login(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("ai/admin_no_access.html", response.template_name)

        make_prompt_developer(user)
        response = ai_admin_site.login(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/")

    def test_mapped_external_user_without_password_sets_password_on_existing_user(self):
        user = self.user_model.objects.create_user(username="external-login")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        ExternalDLAccount.objects.create(
            user=user,
            external_user_id="13579",
            external_login="external-login",
        )
        request = self._request(
            method="post",
            path="/ai/admin/set-password/",
            data={
                "next": "/ai/admin/ai/prompt/add/",
                "new_password": "strong-pass-123",
                "new_password_confirm": "strong-pass-123",
            },
            user_id="13579",
        )

        response = set_password_view(request)
        user.refresh_from_db()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/ai/prompt/add/")
        self.assertTrue(user.check_password("strong-pass-123"))
        self.assertEqual(self.user_model.objects.filter(username="13579").count(), 0)

class UsersGroupProvisioningTests(TestCase):
    """Baseline новой аудитории — «Пользователи»: админки нет вовсе."""

    def setUp(self):
        self.user_model = get_user_model()

    @staticmethod
    def _payload(user_id="77001", login="student"):
        return {
            "userId": user_id,
            "login": login,
            "firstName": "Пётр",
            "lastName": "Петров",
        }

    def test_new_user_gets_only_users_group(self):
        from ai.admin.permissions import can_access_admin
        from ai.core.constants import BUILTIN_GROUP_PROMPT_DEV, BUILTIN_GROUP_USERS
        from ai.auth.account import get_or_create_user_from_external

        user, created = get_or_create_user_from_external(self._payload())
        self.assertTrue(created)
        self.assertEqual(
            list(user.ai_access_groups.values_list("name", flat=True)),
            [BUILTIN_GROUP_USERS],
        )
        self.assertFalse(user.ai_access_groups.filter(name=BUILTIN_GROUP_PROMPT_DEV).exists())
        self.assertFalse(can_access_admin(user))

    def test_relogin_does_not_restore_revoked_role(self):
        from ai.core.constants import BUILTIN_GROUP_USERS
        from ai.auth.account import get_or_create_user_from_external

        user, _ = get_or_create_user_from_external(self._payload())
        user.ai_access_groups.clear()
        get_or_create_user_from_external(self._payload())
        self.assertEqual(user.ai_access_groups.count(), 0)
        # Группа «Пользователи» существует и пуста по правам.
        users_group = user.ai_access_groups.model.objects.get(name=BUILTIN_GROUP_USERS)
        self.assertTrue(users_group.is_builtin)
        self.assertEqual(users_group.permissions.count(), 0)

    def test_add_user_to_builtin_group_defaults_to_users(self):
        from ai.admin.permissions import add_user_to_builtin_ai_group
        from ai.core.constants import BUILTIN_GROUP_USERS

        user = self.user_model.objects.create_user(username="default-group", password="x")
        group = add_user_to_builtin_ai_group(user)
        self.assertEqual(group.name, BUILTIN_GROUP_USERS)

class ExternalAccountStudentInfoTests(TestCase):
    """Email и блок education из get-user-info (docs/dl-rest-api.json) сохраняются
    в ExternalDLAccount: при создании и при повторном входе."""

    def setUp(self):
        self.user_model = get_user_model()

    @staticmethod
    def _payload(user_id="42", email="student@gsu.by", education=None):
        payload = {
            "userId": user_id,
            "login": f"user{user_id}",
            "firstName": "Иван",
            "lastName": "Иванов",
        }
        if email is not None:
            payload["email"] = email
        if education is not None:
            payload["education"] = education
        return payload

    def test_create_stores_email_and_education(self):
        user, created = get_or_create_user_from_external(self._payload(
            education={
                "form": "очная",
                "schoolId": "10",
                "schoolKind": "вуз",
                "schoolNo": "1234",
                "groupMaskId": "Г-2026-1",
                "formLetter": "Б",
            },
        ))
        self.assertTrue(created)
        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.dl_email, "student@gsu.by")
        self.assertEqual(account.education_form, "очная")
        self.assertEqual(account.education_school_id, "10")
        self.assertEqual(account.education_school_kind, "вуз")
        self.assertEqual(account.education_school_no, "1234")
        self.assertEqual(account.education_group_mask_id, "Г-2026-1")
        self.assertEqual(account.education_form_letter, "Б")

    def test_relogin_updates_student_info(self):
        get_or_create_user_from_external(self._payload(
            email="old@gsu.by",
            education={"form": "очная", "schoolNo": "1", "formLetter": "А"},
        ))
        get_or_create_user_from_external(self._payload(
            email="new@gsu.by",
            education={
                "form": "заочная",
                "schoolId": "10",
                "schoolKind": "вуз",
                "schoolNo": "1234",
                "groupMaskId": "Г-2027-2",
                "formLetter": "В",
            },
        ))

        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.dl_email, "new@gsu.by")
        self.assertEqual(account.education_form, "заочная")
        self.assertEqual(account.education_school_no, "1234")
        self.assertEqual(account.education_group_mask_id, "Г-2027-2")
        self.assertEqual(account.education_form_letter, "В")

    def test_relogin_empty_email_does_not_wipe_stored_value(self):
        # DL может не отдать email/education в каком-то ответе — пустое
        # значение из API не затирает то, что уже сохранено.
        get_or_create_user_from_external(self._payload(
            email="keep@gsu.by",
            education={"form": "очная", "schoolNo": "5"},
        ))
        get_or_create_user_from_external(self._payload(email=None, education=None))

        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.dl_email, "keep@gsu.by")
        self.assertEqual(account.education_form, "очная")
        self.assertEqual(account.education_school_no, "5")

    def test_missing_email_and_education_leave_blank_fields(self):
        get_or_create_user_from_external(self._payload(email=None, education=None))

        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.dl_email, "")
        self.assertEqual(account.education_form, "")
        self.assertEqual(account.education_school_id, "")
        self.assertEqual(account.education_school_kind, "")
        self.assertEqual(account.education_school_no, "")
        self.assertEqual(account.education_group_mask_id, "")
        self.assertEqual(account.education_form_letter, "")

    def test_non_dict_education_is_ignored(self):
        get_or_create_user_from_external(self._payload(education="мусор"))

        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.education_form, "")

class AdminPermissionsTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def test_prompt_developer_cannot_view_shared_prompt_module(self):
        from ai.admin.models import SharedPromptAdmin
        from django.contrib.admin.sites import AdminSite
        user = self.user_model.objects.create_user(username="alice", password="x")
        make_prompt_developer(user)
        request = self.factory.get("/ai/admin/ai/sharedprompt/")
        request.user = user
        admin = SharedPromptAdmin(SharedPrompt, AdminSite())
        self.assertFalse(admin.has_module_permission(request))

    def test_staff_user_can_view_shared_prompt_module(self):
        from ai.admin.models import SharedPromptAdmin
        from django.contrib.admin.sites import AdminSite
        user = self.user_model.objects.create_user(
            username="bob", password="x", is_staff=True,
        )
        request = self.factory.get("/ai/admin/ai/sharedprompt/")
        request.user = user
        admin = SharedPromptAdmin(SharedPrompt, AdminSite())
        self.assertTrue(admin.has_module_permission(request))

    def test_app_list_hides_staff_only_models_for_prompt_developer(self):
        from ai.admin.site import ai_admin_site
        from ai.admin.permissions import filter_app_list_for_user
        from ai.models import Prompt as PromptModel, SharedPrompt as SharedPromptModel
        from django.contrib.auth import get_user_model as get_user
        User = get_user()
        user = self.user_model.objects.create_user(username="carol", password="x")
        make_prompt_developer(user)
        request = self.factory.get("/ai/admin/")
        request.user = user
        request._ai_admin_registry = ai_admin_site._registry
        app_list = [
            {
                "app_label": "ai",
                "name": "AI",
                "app_url": "/ai/admin/ai/",
                "models": [
                    {"object_name": "Prompt", "name": "Prompt",
                     "admin_url": "/ai/admin/ai/prompt/", "add_url": "",
                     "view_only": False, "_model_cls": PromptModel},
                    {"object_name": "SharedPrompt", "name": "SharedPrompt",
                     "admin_url": "/ai/admin/ai/sharedprompt/", "add_url": "",
                     "view_only": False, "_model_cls": SharedPromptModel},
                ],
            },
            {
                "app_label": "auth",
                "name": "Auth",
                "app_url": "/ai/admin/auth/",
                "models": [
                    {"object_name": "User", "name": "User",
                     "admin_url": "/ai/admin/auth/user/", "add_url": "",
                     "view_only": False, "_model_cls": User},
                ],
            },
        ]
        filtered = filter_app_list_for_user(app_list, request)
        # Non-AI app (auth) without a custom link for this user must be dropped.
        labels = [app["app_label"] for app in filtered]
        self.assertNotIn("auth", labels)
        # The AI app must keep Prompt, drop SharedPrompt.
        ai_app = next(app for app in filtered if app["app_label"] == "ai")
        names = [m["object_name"] for m in ai_app["models"]]
        self.assertIn("Prompt", names)
        self.assertNotIn("SharedPrompt", names)

class PromptAdminAccessTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.prompt_admin = PromptAdmin(Prompt, AdminSite())
        user_model = get_user_model()

        self.staff_user = user_model.objects.create_user(
            username="staff_user",
            password="test-pass",
            is_staff=True,
        )
        self.prompt_developer = user_model.objects.create_user(
            username="prompt_dev",
            password="test-pass",
        )
        self.second_prompt_developer = user_model.objects.create_user(
            username="prompt_dev_second",
            password="test-pass",
        )
        self.other_prompt_developer = user_model.objects.create_user(
            username="prompt_dev_other",
            password="test-pass",
        )

        make_prompt_developer(self.prompt_developer)
        make_prompt_developer(self.second_prompt_developer)
        make_prompt_developer(self.other_prompt_developer)

        self.editable_prompt = Prompt.objects.create(
            prompt_name_ru="Editable prompt",
            prompt_text_ru="Editable prompt text",
            owner=self.prompt_developer,
        )
        self.readonly_prompt = Prompt.objects.create(
            prompt_name_ru="Readonly prompt",
            prompt_text_ru="Readonly prompt text",
            owner=self.other_prompt_developer,
        )
        self.legacy_assigned_prompt = Prompt.objects.create(
            prompt_name_ru="Legacy assigned prompt",
            prompt_text_ru="Legacy assigned prompt text",
        )
        self.editable_prompt.editors.add(self.prompt_developer)
        self.legacy_assigned_prompt.editors.add(self.prompt_developer)

    def _build_request(self, user, query_params=None):
        query_params = query_params or {}
        request = self.factory.get("/ai/admin/ai/prompt/", data=query_params)
        request.user = user
        request.user_info = {"userId": user.username}
        request.COOKIES = {"userId": user.username}
        return request

    def test_prompt_developer_can_edit_owned_or_assigned_prompt(self):
        request = self._build_request(self.prompt_developer)

        self.assertTrue(self.prompt_admin.has_change_permission(request, self.editable_prompt))
        self.assertTrue(self.prompt_admin.has_change_permission(request, self.legacy_assigned_prompt))
        self.assertFalse(self.prompt_admin.has_change_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_view_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_delete_permission(request, self.editable_prompt))
        self.assertFalse(self.prompt_admin.has_delete_permission(request, self.readonly_prompt))

    def test_prompt_developer_can_add_prompt_and_becomes_owner(self):
        request = self._build_request(self.prompt_developer)
        self.assertTrue(self.prompt_admin.has_add_permission(request))

        new_prompt = Prompt(prompt_name_ru="My prompt", prompt_text_ru="My prompt text")
        self.prompt_admin.save_model(request, new_prompt, form=None, change=False)
        new_prompt.refresh_from_db()

        self.assertEqual(new_prompt.owner_id, self.prompt_developer.id)
        self.assertTrue(new_prompt.editors.filter(pk=self.prompt_developer.pk).exists())

    def test_second_prompt_developer_can_add_and_own_prompt(self):
        request = self._build_request(self.second_prompt_developer)
        self.assertTrue(self.prompt_admin.has_add_permission(request))

        prompt = Prompt(prompt_name_ru="Second prompt", prompt_text_ru="Second prompt text")
        self.prompt_admin.save_model(request, prompt, form=None, change=False)
        prompt.refresh_from_db()

        self.assertEqual(prompt.owner_id, self.second_prompt_developer.id)
        self.assertTrue(prompt.editors.filter(pk=self.second_prompt_developer.pk).exists())

    def test_prompt_developer_fields_are_readonly_for_foreign_prompt(self):
        request = self._build_request(self.prompt_developer)

        readonly_fields = self.prompt_admin.get_readonly_fields(request, self.readonly_prompt)
        editable_fields = self.prompt_admin.get_readonly_fields(request, self.editable_prompt)

        # Владелец/редактор управляет составом редакторов, но не может
        # передать владение (owner меняет только суперюзер).
        self.assertEqual(editable_fields, ("owner",))
        self.assertEqual(
            readonly_fields,
            (
                "owner", "editors",
                "programming_language", "topic",
                "prompt_name_ru", "prompt_name_en", "prompt_name_fr",
                "shared_prompt", "prompt_text_override",
                "prompt_text_ru", "prompt_text_en", "prompt_text_fr",
            ),
        )

    def test_prompt_developer_queryset_shows_all_prompts(self):
        request = self._build_request(self.prompt_developer)
        prompt_ids = set(self.prompt_admin.get_queryset(request).values_list("id", flat=True))

        self.assertEqual(
            prompt_ids,
            {
                self.editable_prompt.id,
                self.readonly_prompt.id,
                self.legacy_assigned_prompt.id,
            },
        )

    def test_prompt_developer_queryset_can_filter_mine(self):
        request = self._build_request(self.prompt_developer, query_params={"mine": "1"})
        prompt_ids = set(self.prompt_admin.get_queryset(request).values_list("id", flat=True))

        self.assertEqual(prompt_ids, {self.editable_prompt.id, self.legacy_assigned_prompt.id})

    def test_staff_user_sees_only_own_prompts(self):
        request = self._build_request(self.staff_user)

        self.assertTrue(self.prompt_admin.has_add_permission(request))
        self.assertFalse(self.prompt_admin.has_change_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_view_permission(request, self.readonly_prompt))

    def test_get_prompts_api_returns_only_current_user_prompts(self):
        request = self._build_request(self.prompt_developer)
        response = get_prompts(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Editable prompt")
        self.assertContains(response, "Readonly prompt")
        self.assertContains(response, "Legacy assigned prompt")

    def test_superuser_queryset_shows_all_prompts(self):
        superuser = get_user_model().objects.create_superuser(
            username="super_user",
            password="test-pass",
        )
        own_prompt = Prompt.objects.create(
            prompt_name_ru="Superuser prompt",
            prompt_text_ru="Superuser prompt text",
            owner=superuser,
        )
        request = self._build_request(superuser)
        prompt_ids = set(self.prompt_admin.get_queryset(request).values_list("id", flat=True))

        self.assertEqual(
            prompt_ids,
            {
                self.editable_prompt.id,
                self.readonly_prompt.id,
                self.legacy_assigned_prompt.id,
                own_prompt.id,
            },
        )
        self.assertTrue(self.prompt_admin.has_view_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_change_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_change_permission(request, own_prompt))
        self.assertTrue(self.prompt_admin.has_delete_permission(request, self.readonly_prompt))
        self.assertTrue(self.prompt_admin.has_delete_permission(request, own_prompt))
        self.assertEqual(self.prompt_admin.get_readonly_fields(request, self.readonly_prompt), ())

    def test_superuser_queryset_can_filter_mine(self):
        superuser = get_user_model().objects.create_superuser(
            username="super_user_mine",
            password="test-pass",
        )
        own_prompt = Prompt.objects.create(
            prompt_name_ru="Superuser prompt mine",
            prompt_text_ru="Superuser prompt text",
            owner=superuser,
        )
        request = self._build_request(superuser, query_params={"mine": "1"})
        # «Мои» — намерение юзера, не ACL (2026-10-19: с baseline
        # «Видеть все промпты» фильтр mine должен работать у РОЛИ ЛЮБОГО
        # уровня, включая суперпользователя).
        prompt_ids = set(self.prompt_admin.get_queryset(request).values_list("id", flat=True))

        self.assertEqual(prompt_ids, {own_prompt.id})

class AccessDeniedReasonTests(TestCase):
    """403 объясняет ПРИЧИНУ отказа: JSON {"error": …} для API-эндпоинтов,
    текст — для страниц (безликое «Authentication required» не помогает
    пользователю понять, что случилось: сессия, отключённая учётка, DLSID)."""

    def setUp(self):
        self.factory = RequestFactory()

    def test_api_json_reason_for_anonymous(self):
        from django.contrib.auth.models import AnonymousUser
        from ai.views import get_languages
        request = self.factory.get("/ai/api/languages/")
        request.user = AnonymousUser()
        request.session = {}
        response = get_languages(request)
        self.assertEqual(response.status_code, 403)
        data = json.loads(response.content)
        self.assertIn("Доступ закрыт", data["error"])
        self.assertIn("сессии", data["error"])

    def test_api_json_reason_for_inactive_user(self):
        from ai.views import get_languages
        user = get_user_model().objects.create_user(
            username="deny-inactive", password="x", is_active=False,
        )
        request = self.factory.get("/ai/api/languages/")
        request.user = user
        request.session = {}
        response = get_languages(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("отключена", json.loads(response.content)["error"])

    def test_api_json_reason_for_missing_external_id(self):
        from ai.views import get_languages
        user = get_user_model().objects.create_user(
            username="deny-noext", password="x",
        )
        request = self.factory.get("/ai/api/languages/")
        request.user = user
        request.session = {}
        request.COOKIES = {}
        response = get_languages(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("DLSID", json.loads(response.content)["error"])

    def test_page_403_is_text_reason(self):
        from django.contrib.auth.models import AnonymousUser
        from ai.views import my_models_view
        request = self.factory.get("/ai/my-models/")
        request.user = AnonymousUser()
        request.session = {}
        response = my_models_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("Доступ закрыт", response.content.decode())

class AccessKeysCacheTests(TestCase):
    """Кэш ключей доступа (admin/permissions.py) — инвалидация и экономия.

    Кэш живёт на инстансе request.user (request-scoped) + общий django-cache
    на весь набор ключей суперюзера. Оба обязаны инвалидироваться при правке
    прав/состава групп, иначе отзыв права «залипает».
    """

    def setUp(self):
        from django.contrib.auth import get_user_model

        self.user = get_user_model().objects.create_user(
            username="cache-user", password="***")
        self.superuser = get_user_model().objects.create_superuser(
            username="cache-super", password="***", email="s@example.com")

    def test_repeated_calls_hit_db_once(self):
        """Два вызова подряд — одна выборка: кэш на инстансе user."""
        from ai.admin.permissions import user_access_keys

        with self.assertNumQueries(1):
            user_access_keys(self.user)
            user_access_keys(self.user)

    def test_view_as_cache_keyed_by_group(self):
        """Кэш ключуется (user.pk, view_as_group_pk): эмуляция не ломается."""
        from ai.admin.permissions import user_access_keys
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        perm_a, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.cache_a", defaults={"label": "А", "section": "page"})
        perm_b, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.cache_b", defaults={"label": "Б", "section": "page"})
        group_a = AIAccessGroup.objects.create(name="Кэш-А")
        group_b = AIAccessGroup.objects.create(name="Кэш-Б")
        group_a.permissions.add(perm_a)
        group_b.permissions.add(perm_b)
        group_a.users.add(self.user)
        group_b.users.add(self.user)

        setattr(self.user, "_ai_view_as_group_pk", group_a.pk)
        keys_a = user_access_keys(self.user)
        setattr(self.user, "_ai_view_as_group_pk", group_b.pk)
        keys_b = user_access_keys(self.user)
        self.assertIn("page.cache_a", keys_a)
        self.assertNotIn("page.cache_b", keys_a)
        self.assertIn("page.cache_b", keys_b)
        self.assertNotIn("page.cache_a", keys_b)

    def test_group_membership_change_invalidates_cache(self):
        """Добавление юзера в группу действует немедленно (без перелогина)."""
        from ai.admin.permissions import user_has_key
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        group = AIAccessGroup.objects.get(
            name="Разработчик")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.tokens", defaults={"label": "Токены", "section": "page"})
        group.permissions.add(perm)
        self.assertFalse(user_has_key(self.user, "page.tokens"))

        group.users.add(self.user)
        self.assertTrue(user_has_key(self.user, "page.tokens"))

        group.users.remove(self.user)
        self.assertFalse(user_has_key(self.user, "page.tokens"))

    def test_superuser_all_keys_refreshed_after_new_permission(self):
        """Новое право сразу видно суперюзеру (кэш сброшен сигналом)."""
        from ai.admin.permissions import user_access_keys
        from ai.models import AIAdminGroupPermission

        key = "page.cache_probe"
        self.assertNotIn(key, user_access_keys(self.superuser))
        AIAdminGroupPermission.objects.create(
            key=key, label="Проба", section=AIAdminGroupPermission.SECTION_PAGE)
        self.assertIn(key, user_access_keys(self.superuser))
        AIAdminGroupPermission.objects.filter(key=key).delete()
        self.assertNotIn(key, user_access_keys(self.superuser))

class CanUseAiGateTests(TestCase):
    """Флаг DL ``canUseAi`` (docs/dl-rest-api.json, UserInfo.canUseAi).

    Правило: флага нет — разрешено («неизвестно» ≠ «запрещено»); явный
    ``False`` — запрещено. Серверный гейт — 403 на страницах чата и закрытие
    WS с кодом 4404 (не молчаливый 4403 «не аутентифицирован»).
    """

    def test_can_use_ai_semantics(self):
        from ai.services.auth import can_use_ai
        # Флага нет / пустой payload / None — разрешено.
        self.assertTrue(can_use_ai(None))
        self.assertTrue(can_use_ai({}))
        self.assertTrue(can_use_ai({"canUseAi": None}))
        self.assertTrue(can_use_ai({"userId": 1}))
        # Явные значения.
        self.assertFalse(can_use_ai({"canUseAi": False}))
        self.assertTrue(can_use_ai({"canUseAi": True}))
        # Строковые формы (в кеше сессии значение может сохраниться строкой).
        self.assertFalse(can_use_ai({"canUseAi": "false"}))
        self.assertFalse(can_use_ai({"canUseAi": "0"}))
        self.assertFalse(can_use_ai({"canUseAi": "no"}))
        self.assertTrue(can_use_ai({"canUseAi": "true"}))

    def test_restriction_message_and_code_shown(self):
        """DL 1.4.5: UserInfo.aiRestriction несёт message и code отказа —
        оба выводятся пользователю (страница, JSON-эндпоинты)."""
        from ai.services.auth import format_ai_disabled_reason

        user_info = {
            "canUseAi": False,
            "aiRestriction": {
                "code": "COMPETITION_AI_DISABLED",
                "message": "Использование ИИ запрещено настройкой курса во время действующей контрольной.",
                "courseId": 1461,
                "eventType": "CONTROL_WORK",
            },
        }
        text = format_ai_disabled_reason(user_info)
        self.assertIn("настройкой курса во время действующей контрольной", text)
        self.assertIn("COMPETITION_AI_DISABLED", text)

    def test_restriction_absent_falls_back_to_generic_text(self):
        """Старый DL / dev без aiRestriction — прежняя формулировка, кода не
        выдумываем."""
        from ai.services.auth import format_ai_disabled_reason

        text = format_ai_disabled_reason({"canUseAi": False})
        self.assertIn("запрещено", text)
        self.assertNotIn("Код причины", text)

    def test_ws_close_reason_keeps_code_within_byte_limit(self):
        """WS close reason ≤123 байт: длинный русский текст DL обрезается, а
        КОД причины (латиница) остаётся первым — по нему фронт различает
        событие."""
        from ai.services.auth import ws_ai_disabled_reason

        user_info = {
            "canUseAi": False,
            "aiRestriction": {
                "code": "COMPETITION_AI_DISABLED",
                "message": "Длинное пояснение " * 20,
            },
        }
        reason = ws_ai_disabled_reason(user_info)
        self.assertLessEqual(len(reason.encode("utf-8")), 123)
        self.assertTrue(reason.startswith("COMPETITION_AI_DISABLED:"))

    def test_chat_page_returns_403_with_reason(self):
        """Страница чата при canUseAi=false → 403 с ТЕКСТОМ (не пустая)."""
        from ai.views import chat_view

        factory = RequestFactory()
        request = factory.get("/ai/chat/")
        request.user = get_user_model().objects.create_user(
            username="student-canuseai", password="***")
        request.session = {}
        request.user_info = {"userId": "student", "canUseAi": False}
        request.COOKIES = {"userId": "student"}
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]), \
             patch("ai.views.trigger_model_health_refresh_async"):
            response = chat_view(request)
        self.assertEqual(response.status_code, 403)
        body = response.content.decode()
        self.assertIn("запрещено", body)

    def test_chat_page_403_shows_dl_message_and_code(self):
        """Страница при отказе DL выводит ТЕКСТ и КОД из aiRestriction, а
        отказ не кэшируется (после снятия ограничения не висит старый 403)."""
        from ai.views import chat_view

        factory = RequestFactory()
        request = factory.get("/ai/chat/")
        request.user = get_user_model().objects.create_user(
            username="student-restriction", password="***")
        request.session = {}
        request.user_info = {
            "userId": "student",
            "canUseAi": False,
            "aiRestriction": {
                "code": "GLOBAL_AI_DISABLED",
                "message": "Использование ИИ запрещено глобальной настройкой.",
            },
        }
        request.COOKIES = {"userId": "student"}
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]), \
             patch("ai.views.trigger_model_health_refresh_async"):
            response = chat_view(request)
        self.assertEqual(response.status_code, 403)
        body = response.content.decode()
        self.assertIn("глобальной настройкой", body)
        self.assertIn("GLOBAL_AI_DISABLED", body)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_chat_page_allowed_without_flag(self):
        """Без флага страница открывается (гейт не блокирует)."""
        from ai.views import chat_view

        factory = RequestFactory()
        request = factory.get("/ai/chat/")
        request.user = get_user_model().objects.create_user(
            username="student-noflag", password="***")
        request.session = {}
        request.user_info = {"userId": "student"}
        request.COOKIES = {"userId": "student"}
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]), \
             patch("ai.views.trigger_model_health_refresh_async"), \
             patch("ai.views.render", return_value=HttpResponse("ok")):
            response = chat_view(request)
        self.assertEqual(response.status_code, 200)

    def test_consumer_closes_with_ai_disabled_code(self):
        """WS: canUseAi=false → закрытие с кодом 4404 (отдельным от 4403)."""
        from ai.consumers import AI_DISABLED_CLOSE_CODE, MyConsumer

        self.assertEqual(AI_DISABLED_CLOSE_CODE, 4404)

        consumer = MyConsumer()
        closed = {}

        async def fake_close(code=None, reason=None):
            closed["code"] = code
            closed["reason"] = reason

        consumer.close = fake_close
        consumer.user_info = {"userId": "1", "canUseAi": False}
        consumer.scope = {"session": {}}

        async def fake_authenticate(_consumer):
            return SimpleNamespace(pk=1), {"userId": "1", "canUseAi": False}

        consumer.auth_service.authenticate = fake_authenticate

        async def run():
            await consumer.connect()

        async_to_sync(run)()
        self.assertEqual(closed.get("code"), AI_DISABLED_CLOSE_CODE)
        self.assertIn("запрещ", closed.get("reason", ""))

    def test_consumer_allows_when_flag_absent(self):
        """Без флага WS подключается (accept вызывается)."""
        from ai.consumers import MyConsumer

        consumer = MyConsumer()
        accepted = {"value": False}

        async def fake_accept():
            accepted["value"] = True

        async def fake_close(code=None, reason=None):
            raise AssertionError(f"соединение закрыто: {code} {reason}")

        consumer.accept = fake_accept
        consumer.close = fake_close
        consumer.user_info = {"userId": "1"}
        consumer.scope = {"session": {}, "url_route": {"kwargs": {"client_id": "c1"}}}

        async def fake_authenticate(_consumer):
            return SimpleNamespace(pk=1), {"userId": "1"}

        consumer.auth_service.authenticate = fake_authenticate

        async def fake_resolve_account(_user):
            return None

        import ai.consumers as consumers_module
        with patch.object(consumers_module, "resolve_external_account", fake_resolve_account):
            async def run():
                await consumer.connect()

            async_to_sync(run)()
        self.assertTrue(accepted["value"])

class CanUseAiClientTests(SimpleTestCase):
    """Клиентская часть гейта: WS-код 4404 → внятное ТРЁХЯЗЫЧНОЕ сообщение."""

    def _js(self):
        from pathlib import Path

        base = Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "js"
        return {
            name: (base / name).read_text(encoding="utf-8")
            for name in ("ai-common.js", "find_error.js", "decide_task.js")
        }

    def test_localization_has_ai_disabled_in_three_languages(self):
        sources = self._js()
        common = sources["ai-common.js"]
        self.assertIn("aiDisabled:", common)
        # Три языка: RU/EN/FR — по одному ключу в каждой секции.
        self.assertEqual(common.count("aiDisabled:"), 3)
        for marker in ("В этом курсе использование ИИ запрещено",
                       "Using AI is not allowed in this course",
                       "L'utilisation de l'IA n'est pas autorisée"):
            self.assertIn(marker, common)

    def test_close_handlers_show_disabled_message(self):
        sources = self._js()
        # Обработчик 4404 ЖИВЁТ В ОДНОМ месте — общий initWebSocket в
        # ai-common.js (DRY); страницы лишь зовут initWebSocket().
        common = sources["ai-common.js"]
        self.assertIn("isAiDisabledClose(event)", common)
        # Событие передаётся, чтобы фронт дописал код причины из reason.
        self.assertIn("showAiDisabledMessage(event)", common)
        for name in ("find_error.js", "decide_task.js"):
            self.assertIn("initWebSocket(", sources[name], name)

    def test_disabled_close_code_matches_server(self):
        from ai.consumers import AI_DISABLED_CLOSE_CODE

        common = self._js()["ai-common.js"]
        self.assertIn(f"var AI_DISABLED_CLOSE_CODE = {AI_DISABLED_CLOSE_CODE};", common)

class CanUseAiHttpGateTests(TestCase):
    """Гейт DL «canUseAi» на HTTP-эндпоинтах отправки/опроса решения.

    Флаг запрета AI в курсе (docs/dl-rest-api.json, UserInfo.canUseAi) должен
    закрывать не только страницу чата и WS, но и отправку решения на
    проверку: код сгенерировать нельзя, проверять нечего.
    """

    def _request(self, path, body):
        factory = RequestFactory()
        request = factory.post(path, data=json.dumps(body),
                               content_type="application/json")
        request.user = get_user_model().objects.create_user(
            username="dl-gate-user", password="***")
        request.session = {}
        request.user_info = {"userId": "student", "canUseAi": False}
        request.COOKIES = {"userId": "student"}
        return request

    def test_send_solution_blocked_when_ai_disabled(self):
        from ai.views import send_solution_view

        request = self._request(
            "/ai/api/send-solution/",
            {"nodeId": 9101, "code": "program a;", "fileExtension": ".pas"},
        )
        response = send_solution_view(request)
        self.assertEqual(response.status_code, 403)
        payload = json.loads(response.content.decode())
        self.assertIn("запрещено", payload.get("error", ""))

    def test_send_solution_blocked_by_session_cache_flag(self):
        """Флаг в кеше сессии (external_user_info) — тоже блокирует."""
        from ai.views import send_solution_view

        factory = RequestFactory()
        request = factory.post(
            "/ai/api/send-solution/",
            data=json.dumps({"nodeId": 9101, "code": "x", "fileExtension": ".pas"}),
            content_type="application/json",
        )
        request.user = get_user_model().objects.create_user(
            username="dl-gate-user2", password="***")
        request.session = {"external_user_info": {"userId": "s", "canUseAi": False}}
        request.COOKIES = {"userId": "student"}
        response = send_solution_view(request)
        self.assertEqual(response.status_code, 403)

    def test_get_solution_result_blocked_when_ai_disabled(self):
        from ai.views import get_solution_result_view

        request = self._request("/ai/api/get-solution-result/", {"queueId": 5})
        response = get_solution_result_view(request)
        self.assertEqual(response.status_code, 403)

    def test_allowed_without_flag(self):
        """Без флага эндпоинты работают как раньше (гейт не блокирует)."""
        from ai.views import send_solution_view

        factory = RequestFactory()
        request = factory.post(
            "/ai/api/send-solution/",
            data=json.dumps({"nodeId": 9101, "code": "x", "fileExtension": ".pas"}),
            content_type="application/json",
        )
        request.user = get_user_model().objects.create_user(
            username="dl-gate-ok", password="***")
        request.session = {}
        request.user_info = {"userId": "student"}
        request.session = {"external_session_id": "SID-1"}
        request.COOKIES = {"userId": "student"}
        with patch("ai.integrations.dl_api_client.send_solution_to_dl",
                   return_value={"queueId": 7}) as send:
            response = send_solution_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(send.called)

    def test_ai_disabled_reason_single_source(self):
        """Текст отказа — один на странице, WS и HTTP (общий хелпер)."""
        from ai.services.auth import ai_disabled_reason

        factory = RequestFactory()
        request = factory.get("/ai/chat/")
        request.session = {}
        request.user_info = {"userId": "s", "canUseAi": False}
        reason = ai_disabled_reason(request)
        self.assertIsNotNone(reason)
        self.assertIn("запрещено", reason)
        # Тот же текст отдаёт и views-обёртка.
        from ai.views import _ai_disabled_reason

        self.assertEqual(_ai_disabled_reason(request), reason)

class MiddlewareProvisionTests(TestCase):
    """Быстрый путь провижининга: маркер сессии = тот же внешний пользователь
    → нет SELECT по ExternalDLAccount; другой userId → полный путь."""

    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.user = get_user_model().objects.create_user(
            username="prov-user", password="x",
        )

    def _request(self, external_id):
        request = self.factory.get("/ai/chat/")
        SessionMiddleware(lambda req: None).process_request(request)
        request.COOKIES["DLSID"] = "session-123"
        request.session["external_session_id"] = "session-123"
        request.session["external_user_info"] = {"userId": external_id}
        request.session["external_user_info_fetched_at"] = time.time()
        request.user = self.user
        return request

    def test_fresh_marker_skips_provisioning(self):
        request = self._request("42")
        request.session["ai_provisioned_external_id"] = "42"
        request.session["ai_provisioned_user_pk"] = self.user.pk

        with patch("ai.auth.middleware.get_or_create_user_from_external") as provision:
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        provision.assert_not_called()
        self.assertEqual(request.user_info, {"userId": "42"})
        self.assertEqual(request._ai_provisioned_user, self.user)

    def test_changed_external_id_falls_back_to_full_provisioning(self):
        request = self._request("42")
        # Маркер от ДРУГОГО внешнего пользователя — доверять нельзя.
        request.session["ai_provisioned_external_id"] = "7"
        request.session["ai_provisioned_user_pk"] = self.user.pk

        with patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(self.user, False),
        ) as provision:
            response = self.middleware(request)

        self.assertEqual(response.status_code, 200)
        provision.assert_called_once()
        # Маркер перезаписан подтверждённым пользователем.
        self.assertEqual(request.session["ai_provisioned_external_id"], "42")
        self.assertEqual(request.session["ai_provisioned_user_pk"], self.user.pk)

class DebugFlagTests(SimpleTestCase):
    """ai/core/debug.py: DEBUG=0 — это False, а не непустая строка "0"."""

    def test_falsy_values(self):
        from ai.core.debug import is_debug

        for value in ("0", "false", "FALSE", "no", "off", "", " 0 "):
            with self.subTest(value=value), override_settings():
                with patch.dict("os.environ", {"DEBUG": value}):
                    self.assertFalse(is_debug(), f"DEBUG={value!r} должен быть False")

    def test_truthy_values(self):
        from ai.core.debug import is_debug

        for value in ("1", "true", "TRUE", "yes", "on", " True "):
            with self.subTest(value=value):
                with patch.dict("os.environ", {"DEBUG": value}):
                    self.assertTrue(is_debug(), f"DEBUG={value!r} должен быть True")

    def test_not_debug_only_runs_in_prod(self):
        from ai.core.debug import debug_only, not_debug_only

        calls = []

        @not_debug_only
        def prod_fn():
            calls.append("prod")

        @debug_only
        def dev_fn():
            calls.append("dev")

        with patch.dict("os.environ", {"DEBUG": "0"}):
            prod_fn()
            dev_fn()
        self.assertEqual(calls, ["prod"])

    def test_decorators_skip_in_debug(self):
        from ai.core.debug import debug_only, not_debug_only

        calls = []

        @not_debug_only
        def prod_fn():
            calls.append("prod")

        @debug_only
        def dev_fn():
            calls.append("dev")

        with patch.dict("os.environ", {"DEBUG": "1"}):
            prod_fn()
            dev_fn()
        self.assertEqual(calls, ["dev"])

class KeyedPageAccessTests(_AdminViewRequestMixin, TestCase):
    """Ключи-«непоседы» (ТЗ 2026-10-19): «Тестовые данные», «Группы доступа»,
    док «Разработчик промптов» для не-pd, действия запуска/публикации —
    всё выдаётся через «Группы доступа», не только ролью."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _permission(self, key):
        from ai.models import AIAdminGroupPermission
        section = ("action" if key.startswith("action.") else
                   "docs" if key.startswith("docs.") else "page")
        row, _ = AIAdminGroupPermission.objects.get_or_create(
            key=key, defaults={"label": key, "section": section},
        )
        return row

    def _grant(self, username, keys):
        from django.contrib.auth import get_user_model
        from ai.models import AIAccessGroup
        rows = {k: self._permission(k) for k in keys}
        group = AIAccessGroup.objects.create(name=f"Ключи-{username}")
        group.permissions.add(*rows.values())
        user = get_user_model().objects.create_user(username=username, password="x")
        group.users.add(user)
        return user

    def _docs_view(self, user, slug):
        from unittest.mock import patch
        from ai.admin.docs import admin_docs_view
        request = self._admin_request(user, path=f"/ai/admin/docs/{slug}/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_docs_view(request, slug=slug)

    def test_test_data_page_by_key_only(self):
        """page.test_data: не-staff держатель ключа видит страницу; без ключа — 403."""
        from ai.admin.test_data import test_data_view
        user = self._grant("testdata-key", ["page.admin", "page.test_data"])
        request = self._admin_request(user, path="/ai/admin/test_data/")
        self.assertEqual(test_data_view(request).status_code, 200)

        user2 = self._grant("testdata-plain", ["page.admin"])
        request = self._admin_request(user2, path="/ai/admin/test_data/")
        self.assertEqual(test_data_view(request).status_code, 403)

    def test_access_groups_page_by_key_only(self):
        """page.groups: держатель видит страницу и сохраняет группу."""
        from ai.admin.access_groups import admin_access_groups_view, admin_access_group_save_view
        user = self._grant("groups-key", ["page.admin", "page.groups"])
        request = self._admin_request(user, path="/ai/admin/ai-groups/")
        self.assertEqual(admin_access_groups_view(request).status_code, 200)

        save = self._admin_request(
            user, method="post", path="/ai/admin/ai-groups/save/", data={
                "name": "Наблюдатели", "permissions": ["page.model_status"],
            })
        self.assertEqual(admin_access_group_save_view(save, 0).status_code, 200)
        from ai.models import AIAccessGroup
        self.assertTrue(
            AIAccessGroup.objects.filter(name="Наблюдатели").exists())

    def test_prompt_developer_doc_by_key_for_non_pd(self):
        """docs.prompt_developer: обычный вошедший (не pd) с ключом читает главу."""
        user = self._grant("docstester-key", ["page.admin", "docs.prompt_developer"])
        self.assertEqual(self._docs_view(user, "prompt-developer").status_code, 200)

        user2 = self._grant("docstester-plain", ["page.admin"])
        self.assertEqual(self._docs_view(user2, "prompt-developer").status_code, 403)

    def test_test_console_start_requires_run_action(self):
        """Просмотр консоли — по ключу страницы; запуск — только с
        action.test_console_run (суперюзер всегда может)."""
        from unittest.mock import patch
        from ai.admin.test_console import admin_test_console_view, admin_test_console_start_view
        user = self._grant("console-viewer", ["page.admin", "page.test_console"])
        request = self._admin_request(user, path="/ai/admin/test-console/")
        self.assertEqual(admin_test_console_view(request).status_code, 200)

        post = self._admin_request(
            user, method="post", path="/ai/admin/test-console/start/")
        self.assertEqual(admin_test_console_start_view(post).status_code, 403)

        runner = self._grant(
            "console-runner",
            ["page.admin", "page.test_console", "action.test_console_run"],
        )
        post = self._admin_request(
            runner, method="post", path="/ai/admin/test-console/start/",
            content_type=None,
        )
        with patch("ai.admin.test_console.start_test_run",
                   return_value=("mock-run-id", None)):
            response = admin_test_console_start_view(post)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["run_id"], "mock-run-id")

    def test_updates_publish_action_allows_non_super_save(self):
        """action.updates_publish: не-супер с ModelAdmin-ключом + действием
        правит запись UpdateLog; без действия — только просмотр."""
        from ai.admin.models import UpdateLogAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import UpdateLog

        updater = self._grant(
            "updates-editor",
            ["page.admin", "page.mgmt_update_log", "page.updates"],
        )
        request = self._admin_request(updater, path="/x/")
        admin = UpdateLogAdmin(UpdateLog, ai_admin_site)
        self.assertFalse(admin.has_change_permission(request, obj=None))

        updater2 = self._grant(
            "updates-publisher",
            ["page.admin", "page.mgmt_update_log", "page.updates",
             "action.updates_publish"],
        )
        request = self._admin_request(updater2, path="/x/")
        self.assertTrue(admin.has_change_permission(request, obj=None))

    def test_emails_page_by_key_only(self):
        """page.emails: держатель ключа видит справочник; без ключа — 403."""
        from ai.admin.emails import view as emails_view

        user = self._grant("emails-key", ["page.admin", "page.emails"])
        request = self._admin_request(user, path="/ai/admin/emails/")
        self.assertEqual(emails_view.view(request).status_code, 200)

        user2 = self._grant("emails-plain", ["page.admin"])
        request = self._admin_request(user2, path="/ai/admin/emails/")
        self.assertEqual(emails_view.view(request).status_code, 403)

        # «Посмотреть как…»: суперюзерский обход выключен, без ключа — 403.
        superuser = self.user_model.objects.create_superuser(
            username="emails-super", password="x", email="s@a.com",
        )
        request = self._admin_request(superuser, path="/ai/admin/emails/")
        self._enter_view_as(request, self._view_as_group("Эмуля-emails", ["page.admin"]))
        self.assertEqual(emails_view.view(request).status_code, 403)
        self._leave_view_as(superuser)

    def test_check_ai_page_by_key_only(self):
        """page.check_ai: держатель ключа видит форму; без ключа — 403."""
        from ai.admin.check_ai import admin_check_ai_view

        user = self._grant("checkai-key", ["page.admin", "page.check_ai"])
        request = self._admin_request(user, path="/ai/admin/check-ai/")
        self.assertEqual(admin_check_ai_view(request).status_code, 200)

        user2 = self._grant("checkai-plain", ["page.admin"])
        request = self._admin_request(user2, path="/ai/admin/check-ai/")
        self.assertEqual(admin_check_ai_view(request).status_code, 403)

        superuser = self.user_model.objects.create_superuser(
            username="checkai-super", password="x", email="s@a.com",
        )
        request = self._admin_request(superuser, path="/ai/admin/check-ai/")
        self._enter_view_as(request, self._view_as_group("Эмуля-checkai", ["page.admin"]))
        self.assertEqual(admin_check_ai_view(request).status_code, 403)
        self._leave_view_as(superuser)

    def test_emails_add_delete_and_malformed_pk(self):
        """Справочник: добавление, удаление по pk; мусорный pk — redirect, не 500."""
        from ai.admin.emails import view as emails_view
        from ai.models import UserToEmailDictionary

        user = self._grant("emails-crud", ["page.admin", "page.emails"])

        add = self._admin_request(
            user, method="post", path="/ai/admin/emails/",
            data={"user": "Иванов Иван", "email": "ivanov@example.com"},
        )
        self.assertEqual(emails_view.view(add).status_code, 302)
        row = UserToEmailDictionary.objects.get(user="Иванов Иван")

        delete = self._admin_request(
            user, method="post", path="/ai/admin/emails/",
            data={"action": "delete", "pk": row.pk},
        )
        self.assertEqual(emails_view.view(delete).status_code, 302)
        self.assertFalse(UserToEmailDictionary.objects.filter(pk=row.pk).exists())

        bad = self._admin_request(
            user, method="post", path="/ai/admin/emails/",
            data={"action": "delete", "pk": "abc"},
        )
        self.assertEqual(emails_view.view(bad).status_code, 302)

    def test_new_pages_have_permissions_without_service_group(self):
        """Ключи Emails/Check AI засижены для чекбоксов; группы «Check AI» нет."""
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        self.assertFalse(AIAccessGroup.objects.filter(name="Check AI").exists())
        self.assertTrue(
            AIAdminGroupPermission.objects.filter(key="page.emails").exists())
        check = AIAdminGroupPermission.objects.get(key="page.check_ai")
        self.assertEqual(check.label, "Проверка на ИИ-генерацию")
        self.assertEqual(check.section, AIAdminGroupPermission.SECTION_PAGE)

class BaselineMarkerTests(_AdminViewRequestMixin, TestCase):
    """Базовые права (BASELINE_ACCESS_KEYS) в карточках «Групп доступа»:
    чекбокс включён и заблокирован + пометка «база» — фактический доступ
    шире галочек группы, и это видно прямо в карточке."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def test_baseline_keys_rendered_checked_disabled(self):
        from ai.admin.access_groups import admin_access_groups_view
        superuser = self.user_model.objects.create_superuser(
            username="gc-super", password="x", email="a@t.com",
        )
        request = self._admin_request(superuser, path="/ai/admin/ai-groups/")
        response = admin_access_groups_view(request)
        response.render()
        html = response.content.decode()
        for key in ("page.logs", "page.prompt_admin_all"):
            self.assertIn(f'value="{key}"', html)
        self.assertIn('disabled class="ai-perm-baseline"', html)
        self.assertIn(">база</em>", html)

    def test_page_admin_is_first_in_pages_section(self):
        # «Вход в админку ИИ» — гейт входа: самый верх списка «Страницы»,
        # все остальные страницы — после него.
        from ai.admin.access_groups import admin_access_groups_view
        superuser = self.user_model.objects.create_superuser(
            username="gc-order", password="x", email="a@t.com",
        )
        request = self._admin_request(superuser, path="/ai/admin/ai-groups/")
        response = admin_access_groups_view(request)
        response.render()
        html = response.content.decode()
        self.assertLess(
            html.index('value="page.admin"'),
            min(
                html.index(f'value="{key}"')
                for key in ("page.arm_solve", "page.model_status", "page.tasks")
            ),
        )

class AIUserAccessGroupsAdminTests(_AdminViewRequestMixin, TestCase):
    """Выдача «Групп доступа» со страницы пользователя и DL-аккаунта
    (ТЗ 2026-10-20): поле ai_access_groups у RestrictedUserAdmin и
    user_ai_access_groups у ExternalDLAccountAdmin.

    Гейтинг — только get_form/get_fieldsets/save_model: держатель ключа
    page.mgmt_users/page.mgmt_accounts уже имеет полный change (миксин),
    поэтому редактировать группы там может СТРОГО суперюзер либо держатель
    page.groups (can_edit_access_groups); «Посмотреть как…» — readOnly.
    Стоковые Django-«Группы» из формы убраны всегда: система прав их не
    читает. Тесты зовут get_form/get_fieldsets напрямую (как в проде —
    ровно те же хуки)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.superuser = self.user_model.objects.create_user(
            username="ag-super", password="x", is_superuser=True, is_staff=True,
        )
        self.target = self.user_model.objects.create_user(
            username="ag-target", password="x",
        )
        self.account = ExternalDLAccount.objects.create(
            user=self.target, external_user_id="4242", external_login="target_dl",
        )

    # --- Хелперы ------------------------------------------------------------

    def _admin(self, model):
        from ai.admin import models as admin_models
        from django.contrib.admin.sites import AdminSite
        admin_cls = (
            admin_models.RestrictedUserAdmin if model is self.user_model
            else admin_models.ExternalDLAccountAdmin
        )
        return admin_cls(model, AdminSite())

    def _grant(self, user, keys):
        group = self._view_as_group(f"Г-{user.username}-{len(keys)}", keys)
        group.users.add(user)
        return group

    def _get_form(self, model, user, obj=None):
        request = self._admin_request(user, method="get")
        return self._admin(model).get_form(request, obj=obj)()

    def _fieldsets_field_names(self, model, user, obj=None):
        request = self._admin_request(user, method="get")
        return {
            field
            for _, opts in self._admin(model).get_fieldsets(request, obj=obj)
            for field in (opts.get("fields") or ())
        }

    # --- Страница пользователя ----------------------------------------------

    def test_superuser_sees_ai_groups_and_no_stock_groups(self):
        form = self._get_form(self.user_model, self.superuser, obj=self.target)
        self.assertIn("ai_access_groups", form.fields)
        self.assertNotIn("groups", form.fields)
        names = self._fieldsets_field_names(self.user_model, self.superuser, obj=self.target)
        self.assertIn("ai_access_groups", names)
        self.assertNotIn("groups", names)

    def test_page_groups_holder_can_edit(self):
        holder = self.user_model.objects.create_user(
            username="ag-holder", password="x", is_staff=True,
        )
        self._grant(holder, ["page.admin", "page.groups"])
        form = self._get_form(self.user_model, holder, obj=self.target)
        self.assertIn("ai_access_groups", form.fields)

    def test_mgmt_users_holder_readonly_display(self):
        """Держатель page.mgmt_users (без page.groups) править группы НЕ
        может: поля нет, а в филдсетах — readonly-строка состава; стоковых
        «Групп» нет и у него."""
        holder = self.user_model.objects.create_user(username="ag-mgmt", password="x")
        self._grant(holder, ["page.admin", "page.mgmt_users"])
        form = self._get_form(self.user_model, holder, obj=self.target)
        self.assertNotIn("ai_access_groups", form.fields)
        self.assertNotIn("groups", form.fields)
        names = self._fieldsets_field_names(self.user_model, holder, obj=self.target)
        self.assertIn("ai_access_groups_display", names)
        self.assertNotIn("ai_access_groups", names)

    def test_view_as_is_readonly(self):
        """Эмуляция честная: супер-обход отключён, page.groups у группы
        эмуляции НЕ даёт правки (can_edit False, как на самой странице
        «Группы доступа»). Включать эмуляцию может только суперюзер —
        иначе is_viewing_as_guest всегда False."""
        group = self._view_as_group("Эмуля-группы", ["page.admin", "page.groups"])
        request = self._admin_request(self.superuser, method="get")
        self._enter_view_as(request, group)
        form = self._admin(self.user_model).get_form(request, obj=self.target)()
        self.assertNotIn("ai_access_groups", form.fields)
        names = {
            field
            for _, opts in self._admin(self.user_model).get_fieldsets(request, obj=self.target)
            for field in (opts.get("fields") or ())
        }
        self.assertIn("ai_access_groups_display", names)

    def test_change_post_sets_groups_and_keys_apply_at_once(self):
        """POST со страницы юзера: состав AIAccessGroup меняется, права
        (user_has_key) действуют сразу — без повторного входа."""
        grant = self._view_as_group("Г-выдача", ["page.tasks"])
        from ai.admin.models import RestrictedUserAdmin
        from django.contrib.admin.sites import AdminSite
        model_admin = RestrictedUserAdmin(self.user_model, AdminSite())
        request = self._admin_request(self.superuser, method="post", path="/x/", data={
            "username": self.target.username,
            "is_active": "on",
            "date_joined_0": "2026-10-20",
            "date_joined_1": "12:30",
            "ai_access_groups": [grant.pk],
        })
        form = model_admin.get_form(request, obj=self.target)(
            data=request.POST, instance=self.target,
        )
        self.assertTrue(form.is_valid(), form.errors)
        model_admin.save_model(request, self.target, form, change=True)
        self.assertIn(self.target, grant.users.all())
        from ai.admin.permissions import user_has_key
        self.assertTrue(user_has_key(self.target, "page.tasks"))

    def test_save_model_sets_groups_but_not_for_hidden_field(self):
        """Защита от подделки POST: держателю page.mgmt_users поля нет —
        прошенный в body ai_access_groups игнорируется, состав живой."""
        holder = self.user_model.objects.create_user(username="ag-mgmt2", password="x")
        self._grant(holder, ["page.admin", "page.mgmt_users"])
        grant = self._view_as_group("Г-подделка", ["page.tasks"])
        from ai.admin.models import RestrictedUserAdmin
        from django.contrib.admin.sites import AdminSite
        model_admin = RestrictedUserAdmin(self.user_model, AdminSite())
        request = self._admin_request(holder, method="post", path="/x/", data={
            "username": self.target.username,
            "is_active": "on",
            "date_joined_0": "2026-10-20",
            "date_joined_1": "12:30",
            "ai_access_groups": [grant.pk],
        })
        form = model_admin.get_form(request, obj=self.target)(
            data=request.POST, instance=self.target,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("ai_access_groups", form.fields)
        model_admin.save_model(request, self.target, form, change=True)
        self.assertNotIn(self.target, grant.users.all())

    # --- Страница DL-аккаунта ------------------------------------------------

    def test_account_superuser_sees_and_sets_groups(self):
        form = self._get_form(ExternalDLAccount, self.superuser, obj=self.account)
        self.assertIn("user_ai_access_groups", form.fields)

        grant = self._view_as_group("Г-аккаунт", ["page.tasks"])
        from ai.admin.models import ExternalDLAccountAdmin
        from django.contrib.admin.sites import AdminSite
        model_admin = ExternalDLAccountAdmin(ExternalDLAccount, AdminSite())
        request = self._admin_request(self.superuser, method="post", path="/x/", data={
            "user": self.target.pk,
            "external_user_id": self.account.external_user_id,
            "external_login": self.account.external_login,
            "user_ai_access_groups": [grant.pk],
        })
        form = model_admin.get_form(request, obj=self.account)(
            data=request.POST, instance=self.account,
        )
        self.assertTrue(form.is_valid(), form.errors)
        model_admin.save_model(request, self.account, form, change=True)
        self.assertIn(self.target, grant.users.all())
        from ai.admin.permissions import user_has_key
        self.assertTrue(user_has_key(self.target, "page.tasks"))

    def test_account_mgmt_holder_sees_no_field(self):
        """page.mgmt_accounts без page.groups: блока групп нет вовсе."""
        holder = self.user_model.objects.create_user(
            username="ag-acct", password="x", is_staff=True,
        )
        self._grant(holder, ["page.admin", "page.mgmt_accounts"])
        form = self._get_form(ExternalDLAccount, holder, obj=self.account)
        self.assertNotIn("user_ai_access_groups", form.fields)

    def test_account_add_page_keeps_field_for_editor(self):
        """На add-странице (obj=None) у редактора поле есть: raw_id юзера
        заполняется при создании, save_model выдаст группы уже после
        save (в БД аккаунт без user невозможен — OneToOne NOT NULL)."""
        form = self._get_form(ExternalDLAccount, self.superuser)
        self.assertIn("user_ai_access_groups", form.fields)

    def test_account_form_initial_reflects_current_groups(self):
        grant = self._view_as_group("Г-initial", ["page.tasks"])
        grant.users.add(self.target)
        request = self._admin_request(self.superuser, method="get")
        form_cls = self._admin(ExternalDLAccount).get_form(request, obj=self.account)
        # initial ставится в __init__ по instance.user — инстанцируем с ним.
        form = form_cls(instance=self.account)
        self.assertEqual(
            list(form.fields["user_ai_access_groups"].initial), [grant]
        )

class AIAccessGroupsAdminTests(_AdminViewRequestMixin, TestCase):
    """Страница «Группы доступа» (/ai/admin/ai-groups/): только суперюзер
    (в эмуляции «Посмотреть как…» — тоже 403); CRUD групп, права чекбоксами (валидация ключей
    против БД), встроенные группы без переименования/удаления, построчный
    toggle состава. Сиды миграции 0060: ровно две встроенные группы с
    ЭТАЛОННЫМ набором ключей (set-равенство — состав правит суперюзер)."""

    def setUp(self):
        from django.contrib.sessions.middleware import SessionMiddleware

        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="groups_admin", password="x", email="t@a.com",
        )
        self.plain = get_user_model().objects.create_user(username="groups_plain", password="x")
        self.staff = get_user_model().objects.create_user(
            username="groups_staff", password="x", is_staff=True,
        )
        self._middleware = SessionMiddleware(lambda req: None)

    def _request(self, user, method="get", path="/x/", data=None):
        request = getattr(self.factory, method)(path, data=data or {})
        request.user = user
        self._middleware.process_request(request)
        return request

    def _view(self, request):
        from ai.admin.access_groups import admin_access_groups_view
        return admin_access_groups_view(request)

    def _save(self, user, group_id, data):
        from ai.admin.access_groups import admin_access_group_save_view
        request = self._request(user, "post", f"/x/{group_id}/save/", data=data)
        return admin_access_group_save_view(request, group_id)

    def _delete(self, user, group_id):
        from ai.admin.access_groups import admin_access_group_delete_view
        request = self._request(user, "post", f"/x/{group_id}/delete/")
        return admin_access_group_delete_view(request, group_id)

    def _toggle(self, user, group_id, target_user, action="add"):
        from ai.admin.access_groups import admin_access_group_member_toggle_view
        request = self._request(user, "post", f"/x/{group_id}/members/toggle/", data={
            "user_id": target_user.pk, "action": action,
        })
        return admin_access_group_member_toggle_view(request, group_id)

    # --- Доступ --------------------------------------------------------

    def test_page_requires_superuser(self):
        self.assertEqual(self._view(self._request(self.plain)).status_code, 403)
        self.assertEqual(self._view(self._request(self.staff)).status_code, 403)

        request = self._request(self.superuser)
        self._enter_view_as(
            request, self._view_as_group("Эмуля-безгрупп", ["page.admin"]),
        )
        self.assertEqual(self._view(request).status_code, 403)
        self._leave_view_as(self.superuser)

        resp = self._view(self._request(self.superuser))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Группы доступа")

    def test_nav_registry_entries_have_actions_slot(self):
        """Все записи _ai_tool_defs — 9-элементные: 9-й (actions) обязателен
        для потребителей вроде _dynamic_page_doc_permissions (Emails когда-то
        был 8-элементным и ронял всю страницу групп IndexError'ом)."""
        from ai.admin.site import ai_admin_site
        tools = ai_admin_site._ai_tool_defs(self._request(self.superuser))
        self.assertTrue(tools)
        for tool in tools:
            self.assertEqual(len(tool), 9, tool)

    def test_two_column_actions_card(self):
        """Две колонки прав (ТЗ 2026-10-20): слева — страницы без
        аккордеонов; справа — «Действия» АКТИВНЫХ страниц группы (в базе
        или в галочках), их вложенные чекбоксы сразу; неактивные страницы
        в правой колонке скрыты."""
        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name="Разработчик промптов")
        request = self._request(self.superuser, path="/x/?group=%d" % group.id)
        resp = self._view(request)
        self.assertEqual(resp.status_code, 200)
        html = resp.render().content.decode()

        # В левой колонке нет аккордеона-кнопки «Действия (n)».
        self.assertNotIn("data-ai-perm-toggle", html)
        # Правая колонка: заголовок секции и блоки активных страниц.
        self.assertIn("data-ai-actions-for", html)
        for key in ("page.prompt_admin", "page.logs", "page.tasks"):
            self.assertIn(f'data-ai-actions-for="{key}"', html)
        # Страница Журнал/Промпт — база (checked disabled), тоже с блоками.
        self.assertIn("ai-perm-baseline", html)

    def test_save_delete_toggle_require_superuser(self):
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.get(name="Разработчик")
        resp = self._save(self.plain, group.id, {"name": "Разработчик"})
        self.assertEqual(resp.status_code, 403)
        resp = self._delete(self.staff, group.id)
        self.assertEqual(resp.status_code, 403)
        resp = self._toggle(self.plain, group.id, self.plain)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(AIAccessGroup.objects.filter(pk=group.pk).exists())

    # --- Сиды builtin-групп (миграция 0060) -----------------------------

    def test_builtin_groups_seeded_with_exact_key_sets(self):
        from ai.core.constants import BUILTIN_GROUP_DEVELOPER, BUILTIN_GROUP_PROMPT_DEV
        from ai.models import AIAccessGroup

        pd = AIAccessGroup.objects.get(name=BUILTIN_GROUP_PROMPT_DEV)
        dev = AIAccessGroup.objects.get(name=BUILTIN_GROUP_DEVELOPER)
        self.assertTrue(pd.is_builtin)
        self.assertTrue(dev.is_builtin)
        self.assertEqual(
            {p.key for p in pd.permissions.all()},
            # миграция 0063: Таски и Состояние моделей выведены из
            # baseline — выдаются сидом самой группе.
            # 0067: «Мои AI-модели» — страница про СВОИ модели, доступна
            # всей базовой аудитории админки (как «Мой промпт»).
            {"page.admin", "page.arm_solve", "page.prompt_admin",
             "page.prompt_defaults", "page.logs_own",
             "page.model_status", "page.tasks", "page.user_models",
             # 0081: «Лаборатория промптов» (и база ошибочных программ).
             "page.prompt_lab"},
        )
        self.assertEqual(
            {p.key for p in dev.permissions.all()},
            # 0067: «Разработчик» дополнительно получает «Мои AI-модели»,
            # «Контроль токенов» и «Запросы по DL API».
            {"page.admin", "page.arm_solve", "page.model_status",
             "page.prompt_admin", "page.test_console",
             "page.tasks", "page.logs_own", "page.updates",
             "page.user_models", "page.tokens", "page.dl_api_requests",
             "page.prompt_lab", "docs.developer", "action.task_reorder",
             # 0116: «Бэкапы БД» — полные дампы только «Разработчику»
             # (и суперюзеру), «Разработчику промптов» — нет.
             "page.db_backups"},
        )
        # Базовые права (BASELINE_ACCESS_KEYS): seeds групп могли и не менять
        # — baseline выдаётся В КОДЕ любому с page.admin, а не сидами.
        from ai.admin.permissions import user_has_key, BASELINE_ACCESS_KEYS
        self.assertFalse(user_has_key(self.plain, "page.tasks"))  # нет page.admin — нет и baseline
        make_prompt_developer(pd_user := self.plain)
        self.assertTrue(user_has_key(pd_user, "page.admin"))
        # весь «Раздел ИИ» приходит baseline'ом, не сидами:
        # (с 2026-10-19 в baseline и «Видеть все промпты»)
        self.assertIn("page.prompt_admin_all", BASELINE_ACCESS_KEYS)
        # (2026-10-20: Таски и Состояние моделей из базы выведены —
        # PD получает их сидом встроенной группы, миграция 0063.)
        self.assertEqual(set(BASELINE_ACCESS_KEYS) & {"page.tasks"}, set())
        self.assertEqual(set(BASELINE_ACCESS_KEYS) & {"page.model_status"}, set())
        self.assertTrue(user_has_key(pd_user, "page.tasks"))
        self.assertTrue(user_has_key(pd_user, "page.model_status"))
        self.assertTrue(user_has_key(pd_user, "page.logs"))
        # действия по-прежнему НЕ baseline:
        self.assertFalse(user_has_key(pd_user, "action.task_create"))
        make_developer(dev_user := get_user_model().objects.create_user(
            username="groups_dev", password="x",
        ))
        self.assertTrue(user_has_key(dev_user, "page.tasks"))
        self.assertTrue(user_has_key(dev_user, "action.task_reorder"))
        self.assertFalse(user_has_key(dev_user, "action.task_create"))
        self.assertFalse(user_has_key(dev_user, "action.task_close"))

    def test_builtin_key_seed_powers_page_and_model_status(self):
        """Ключи действительно открывают can_access_*: «Разработчику» виден
        статус моделей, промпт-девелоперу — «Промпты по умолчанию»."""
        user = get_user_model().objects.create_user(username="keys_dev", password="x")
        make_developer(user)
        from ai.admin.permissions import user_has_key
        self.assertTrue(user_has_key(user, "page.model_status"))

        pd_user = get_user_model().objects.create_user(username="keys_pd", password="x")
        make_prompt_developer(pd_user)
        from ai.admin.permissions import can_access_prompt_defaults
        self.assertTrue(can_access_prompt_defaults(type("R", (), {"user": pd_user})()))

    def test_edit_others_key_opens_foreign_prompts(self):
        """page.prompt_admin.edit_others — «Перезаписывать чужие промпты»
        (вложенное действие «Моего промпта», ТЗ 2026-10-19): не-staff'у видны
        все промпты (queryset) и чужая запись открывается на правку; без
        ключа — только свои/редактируемые."""
        from ai.admin.models import PromptAdmin
        from ai.admin.permissions import user_has_key
        from ai.admin.site import ai_admin_site
        from ai.models import AIAccessGroup, Prompt

        resp = self._save(self.superuser, 0, {
            "name": "Редакторы чужого",
            "permissions": [
                "page.admin", "page.prompt_admin", "page.prompt_admin.edit_others",
            ],
        })
        self.assertEqual(resp.status_code, 200)
        group = AIAccessGroup.objects.get(name="Редакторы чужого")
        member = get_user_model().objects.create_user(
            username="prompt_editor", password="x",
        )
        group.users.add(member)
        self.assertTrue(user_has_key(member, "page.prompt_admin.edit_others"))

        foreign = Prompt.objects.create(
            prompt_name_ru="Чужой промпт",
            prompt_text_ru="Текст чужого промпта",
            owner=self.superuser,
        )
        # Ключ открывает ЛЮБЫЕ промпты и на просмотр, и на правку.
        # (Просмотр чужого в ModelAdmin-листинге открыт и БЕЗ ключа —
        # «Видеть все промпты» в baseline 2026-10-19.)
        request = RequestFactory().get("/")
        request.user = member
        admin = ai_admin_site._registry[Prompt]
        self.assertTrue(admin.has_change_permission(request, obj=foreign))

        # Без ключа (у «Разработчика промптов» только baseline) — чужое закрыто.
        pd_user = get_user_model().objects.create_user(
            username="prompt_editor2", password="x",
        )
        make_prompt_developer(pd_user)
        self.assertFalse(user_has_key(pd_user, "page.prompt_admin.edit_others"))
        # читает чужое (baseline «Видеть все промпты»), но править не может
        self.assertTrue(admin.has_view_permission(request, obj=foreign))
        request.user = pd_user
        self.assertFalse(admin.has_change_permission(request, obj=foreign))

    # --- CRUD -----------------------------------------------------------

    def test_create_group_and_assign_permissions(self):
        resp = self._save(self.superuser, 0, {
            "name": "Операторы ARM",
            "description": "Только пакеты",
            "permissions": ["page.arm_solve", "page.model_status", "page.admin"],
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)["ok"])

        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name="Операторы ARM")
        self.assertEqual(group.description, "Только пакеты")
        self.assertFalse(group.is_builtin)
        self.assertEqual(
            {p.key for p in group.permissions.all()},
            {"page.arm_solve", "page.model_status", "page.admin"},
        )
        from ai.admin.permissions import user_has_key
        # Ключ реально открывает доступ: кастомная группа — рабочий механизм.
        member = get_user_model().objects.create_user(username="arm_op", password="x")
        group.users.add(member)
        self.assertTrue(user_has_key(member, "page.arm_solve"))
        # baseline даёт page.prompt_defaults любому с page.admin (он в выдаче),
        # поэтому «нет доступа» проверяем на не-baseline ключе:
        self.assertFalse(user_has_key(member, "page.test_console"))
        self.assertTrue(user_has_key(member, "page.prompt_defaults"))

    def test_create_requires_name(self):
        resp = self._save(self.superuser, 0, {"name": "", "permissions": []})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(json.loads(resp.content)["ok"])

    def test_create_duplicate_name_rejected(self):
        resp = self._save(self.superuser, 0, {"name": "Разработчик", "permissions": []})
        self.assertEqual(resp.status_code, 400)

    def test_save_validates_permission_keys_against_db(self):
        resp = self._save(self.superuser, 0, {
            "name": "Кривые ключи", "permissions": ["page.admin", "nope.nope"],
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("nope.nope", json.loads(resp.content)["message"])

        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name="Кривые ключи")
        self.assertEqual(group.permissions.count(), 0)

    def test_save_group_replaces_permissions(self):
        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name="Разработчик")
        # Встроенной можно менять ПРАВА (не имя) — сузили до одной страницы.
        resp = self._save(self.superuser, group.id, {
            "name": "Разработчик", "description": "",
            "permissions": ["page.admin"],
        })
        self.assertEqual(resp.status_code, 200)
        group.refresh_from_db()
        self.assertEqual([p.key for p in group.permissions.all()], ["page.admin"])

    # --- Builtin-защита --------------------------------------------------

    def test_builtin_cannot_be_renamed(self):
        from ai.core.constants import BUILTIN_GROUP_DEVELOPER
        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name=BUILTIN_GROUP_DEVELOPER)
        resp = self._save(self.superuser, group.id, {
            "name": "Разрабы", "description": "", "permissions": ["page.admin"],
        })
        self.assertEqual(resp.status_code, 403)
        group.refresh_from_db()
        self.assertEqual(group.name, BUILTIN_GROUP_DEVELOPER)

    def test_builtin_can_be_deleted_and_recreates_empty(self):
        """Удаление встроенной разрешено (2026-10, решение владельца): права
        теряются, а при следующем добавлении участника get_or_create по имени
        пересоздаёт группу ПУСТОЙ."""
        from ai.core.constants import BUILTIN_GROUP_PROMPT_DEV
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.get(name=BUILTIN_GROUP_PROMPT_DEV)
        resp = self._delete(self.superuser, group.id)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(AIAccessGroup.objects.filter(pk=group.pk).exists())

        # Пересоздание пустой: у нового юзера ключей не прибавится.
        from ai.admin.permissions import add_user_to_builtin_ai_group, user_has_key
        recreated = add_user_to_builtin_ai_group(self.plain, BUILTIN_GROUP_PROMPT_DEV)
        self.assertEqual(recreated.name, BUILTIN_GROUP_PROMPT_DEV)
        self.assertTrue(recreated.is_builtin)
        self.assertEqual(recreated.permissions.count(), 0)
        self.assertFalse(user_has_key(self.plain, "page.arm_solve"))

    def test_regular_group_delete(self):
        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.create(name="Одноразовая")
        resp = self._delete(self.superuser, group.id)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(AIAccessGroup.objects.filter(pk=group.pk).exists())

    def test_regular_group_rename_persists(self):
        """У созданной группы меняется имя (2026-10: раньше имя обновлялось
        только при создании — ренейм был мёртвым кодом); права сохраняются."""
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.create(name="Старое имя")
        from ai.models import AIAdminGroupPermission
        group.permissions.add(
            *AIAdminGroupPermission.objects.filter(key="page.arm_solve")
        )
        resp = self._save(self.superuser, group.id, {
            "name": "Новое имя", "description": "переименована",
            "permissions": ["page.arm_solve"],
        })
        self.assertEqual(resp.status_code, 200)
        group.refresh_from_db()
        self.assertEqual(group.name, "Новое имя")
        self.assertEqual(group.description, "переименована")
        self.assertEqual([p.key for p in group.permissions.all()], ["page.arm_solve"])

    def test_regular_group_rename_to_duplicate_is_400(self):
        from ai.models import AIAccessGroup
        AIAccessGroup.objects.create(name="А", description="")
        target = AIAccessGroup.objects.create(name="Б", description="")
        resp = self._save(self.superuser, target.id, {"name": "А"})
        self.assertEqual(resp.status_code, 400)
        target.refresh_from_db()
        self.assertEqual(target.name, "Б")

    # --- Динамические секции (страницы/доки из нава) ---------------------

    def test_pages_section_follows_nav_registry(self):
        """«Страницы» — динамически из _ai_tool_defs: строка ключа, потерянная
        в БД, восстанавливается при рендере; page.admin (без URL) остаётся;
        устаревшая БД-строка не показывается. Вложенные действия страниц —
        аккордеоном."""
        from ai.models import AIAdminGroupPermission

        AIAdminGroupPermission.objects.filter(key="page.arm_solve").delete()
        AIAdminGroupPermission.objects.create(
            key="page.ghost", label="Призрак",
            section=AIAdminGroupPermission.SECTION_PAGE,
        )
        resp = self._view(self._request(self.superuser))
        resp.render()
        html = resp.content.decode()
        # Потерянная страница восстановлена из нава и видна (подпись нава).
        self.assertTrue(
            AIAdminGroupPermission.objects.filter(key="page.arm_solve").exists()
        )
        self.assertIn("Пакетное решение", html)
        # docs — тоже из нава (свежая подпись нава перетирает миграционную).
        self.assertIn("Документация для разработчика", html)
        # page.admin — гейт входа, страницы не имеет: остаётся.
        self.assertIn("page.admin", html)
        # Вложенные действия «Тасок» и «Моего промпта» — аккордеоном
        # (value-чекбоксы есть, страницы без действий кнопку не рисуют).
        self.assertIn('value="action.task_create"', html)
        self.assertIn('value="page.prompt_admin.edit_others"', html)
        self.assertIn('value="page.logs_all"', html)
        self.assertIn("Перезаписывать чужие промпты", html)
        # Ключи-страницы без ключа в коде (гейты без URL) в списке нет.
        self.assertNotIn("page.ghost", html)
        # Новые ключи-страницы и действия доступны в UI групп.
        self.assertIn('value="page.pinned_runs"', html)
        self.assertIn('value="page.test_data"', html)
        self.assertIn('value="page.groups"', html)
        self.assertIn('value="docs.prompt_developer"', html)
        self.assertIn('value="page.prompt_admin_all"', html)
        self.assertIn('value="action.test_console_run"', html)
        self.assertIn('value="action.updates_publish"', html)
        self.assertIn('value="page.mgmt_users"', html)
        # Emails и «Проверка на ИИ» — обычные чекбоксы страниц (выдаются
        # группами вручную; служебных групп для них нет).
        self.assertIn('value="page.emails"', html)
        self.assertIn('value="page.check_ai"', html)
        self.assertIn("Проверка на ИИ-генерацию", html)
        self.assertIn('value="page.mgmt_shared_prompt"', html)
        self.assertIn("Видеть все промпты", html)
        self.assertIn("Запускать прогоны", html)

    def test_member_search_endpoint(self):
        from ai.admin.access_groups import admin_access_group_member_search_view
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.get(name="Разработчик")
        request = self._request(
            self.superuser, "get", f"/x/{group.id}/members/search/", data={"q": "plain"}
        )
        resp = admin_access_group_member_search_view(request, group.id)
        self.assertEqual(resp.status_code, 200)
        names = [u["name"] for u in json.loads(resp.content)["users"]]
        self.assertIn("groups_plain", names)

        # Пустой q → пустой список; чужой доступ → 403; не группа → 404.
        request = self._request(
            self.superuser, "get", f"/x/{group.id}/members/search/", data={"q": ""}
        )
        self.assertEqual(admin_access_group_member_search_view(request, group.id).status_code, 200)
        request = self._request(
            self.plain, "get", f"/x/{group.id}/members/search/", data={"q": "x"}
        )
        self.assertEqual(admin_access_group_member_search_view(request, group.id).status_code, 403)
        request = self._request(
            self.superuser, "get", "/x/999999/members/search/", data={"q": "x"}
        )
        self.assertEqual(admin_access_group_member_search_view(request, 999999).status_code, 404)

    def test_delete_unknown_group_is_404(self):
        resp = self._delete(self.superuser, 999999)
        self.assertEqual(resp.status_code, 404)

    # --- Состав (member toggle) ------------------------------------------

    def test_member_toggle_add_then_remove(self):
        from ai.core.constants import BUILTIN_GROUP_DEVELOPER
        from ai.models import AIAccessGroup
        group = AIAccessGroup.objects.get(name=BUILTIN_GROUP_DEVELOPER)

        resp = self._toggle(self.superuser, group.id, self.plain, action="add")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(group.users.filter(pk=self.plain.pk).exists())
        from ai.admin.permissions import user_has_key
        # И ключ пришел сразу: выдача действует без перелогина.
        self.assertTrue(user_has_key(self.plain, "page.tasks"))

        resp = self._toggle(self.superuser, group.id, self.plain, action="remove")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(group.users.filter(pk=self.plain.pk).exists())
        self.assertFalse(user_has_key(self.plain, "page.tasks"))

    def test_member_toggle_unknown_user_or_group_is_404(self):
        from ai.admin.access_groups import admin_access_group_member_toggle_view
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.get(name="Разработчик промптов")
        # Несуществующая группа.
        resp = self._toggle(self.superuser, 999999, self.plain)
        self.assertEqual(resp.status_code, 404)

        # Несуществующий юзер (в POST идёт сырой user_id).
        request = self._request(self.superuser, "post", f"/x/{group.id}/members/toggle/", data={
            "user_id": 999999, "action": "add",
        })
        resp = admin_access_group_member_toggle_view(request, group.id)
        self.assertEqual(resp.status_code, 404)

class EachContextSuperUserFlagTests(TestCase):
    """each_context отдаёт is_super_user: предупреждение «не покидайте
    страницу» в тестовой консоли — только для не-суперпользователей
    (меню «мои процессы» в шапке видно всем и показывает только свои
    прогоны)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="ctx_admin", password="x", email="a@t.com",
        )
        self.normal_user = get_user_model().objects.create_user(username="ctx_user", password="x")

    def _each_context(self, user):
        from ai.admin.site import ai_admin_site
        request = self.factory.get("/ai/admin/")
        request.user = user
        request.session = {}
        return ai_admin_site.each_context(request)

    def test_is_super_user_flag(self):
        self.assertTrue(self._each_context(self.superuser)["is_super_user"])
        self.assertFalse(self._each_context(self.normal_user)["is_super_user"])

class RestrictedUserEditorsInlineTests(TestCase):
    """Выдача прав на чужие промпты со страницы пользователя."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.admin = get_user_model().objects.create_user(
            username="inline-super", password="x", is_superuser=True, is_staff=True,
        )
        self.staff = get_user_model().objects.create_user(username="inline-staff", password="x", is_staff=True)

    def test_inline_only_for_superuser(self):
        from ai.admin.models import PromptEditorshipInline, RestrictedUserAdmin
        from django.contrib.admin.sites import AdminSite
        model_admin = RestrictedUserAdmin(self.user_model, AdminSite())
        request = self.factory.get("/ai/admin/auth/user/")
        request.user = self.admin
        inlines = model_admin.get_inlines(request, obj=self.staff)
        self.assertIn(PromptEditorshipInline, inlines)
        request.user = self.staff
        inlines = model_admin.get_inlines(request, obj=self.staff)
        self.assertNotIn(PromptEditorshipInline, inlines)

    def test_through_model_links_editor(self):
        prompt = Prompt.objects.create(prompt_name_ru="t", prompt_text_ru="текст")
        editor = self.user_model.objects.create_user(username="inline-editor", password="x")
        Prompt.editors.through.objects.create(prompt=prompt, user=editor)
        self.assertIn(editor, prompt.editors.all())
        self.assertIn(prompt, editor.editable_prompts.all())

    def test_through_model_not_registered_in_admin_site(self):
        from ai.admin.site import ai_admin_site
        from ai.models import Prompt
        self.assertNotIn(
            Prompt.editors.through,
            {model for model, _ in ai_admin_site._registry.items()},
        )

class LogsDeveloperAccessTests(TestCase):
    """prompt_developer (non-staff): журнал запросов открыт только со своими
    записями — список фильтруется по user, чужие detail/xlsx дают 403,
    удаление запрещено."""

    def setUp(self):
        self.factory = RequestFactory()
        self.developer = get_user_model().objects.create_user(
            username="log_dev", password="x",
        )
        make_prompt_developer(self.developer)
        self.superuser = get_user_model().objects.create_superuser(
            username="log_admin", password="x", email="l@t.com",
        )
        self.own_log = AIRequestLog.objects.create(
            user=self.developer, source="chat", mode="chat", message="own",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.foreign_log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="foreign",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_logs_scope_is_own_user(self):
        from ai.admin.permissions import logs_scope_is_own_user
        self.assertTrue(logs_scope_is_own_user(self.developer))
        self.assertFalse(logs_scope_is_own_user(self.superuser))

    def test_list_shows_only_own_logs(self):
        from ai.admin.request_logs import admin_request_logs_view
        request = self.factory.get("/ai/admin/ai/request_logs/")
        request.user = self.developer
        request.session = {}
        response = admin_request_logs_view(request)
        self.assertEqual(response.status_code, 200)
        page_logs = list(response.context_data["page_obj"].object_list)
        self.assertIn(self.own_log, page_logs)
        self.assertNotIn(self.foreign_log, page_logs)

    def test_foreign_detail_forbidden(self):
        from ai.admin.request_logs import admin_request_log_detail_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.foreign_log.id}/")
        request.user = self.developer
        request.session = {}
        response = admin_request_log_detail_view(request, self.foreign_log.id)
        self.assertEqual(response.status_code, 403)

    def test_own_detail_allowed(self):
        from ai.admin.request_logs import admin_request_log_detail_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.own_log.id}/")
        request.user = self.developer
        request.session = {}
        response = admin_request_log_detail_view(request, self.own_log.id)
        self.assertEqual(response.status_code, 200)

    def test_delete_permission_denied_for_developer(self):
        from ai.admin.request_logs import AIRequestLogAdmin
        from ai.admin.site import ai_admin_site
        model_admin = AIRequestLogAdmin(AIRequestLog, ai_admin_site)
        request = self.factory.get("/ai/admin/")
        request.user = self.developer
        self.assertFalse(model_admin.has_delete_permission(request))
        # changelist ModelAdmin'а разработчику недоступен (non-staff).
        self.assertFalse(model_admin.has_module_permission(request))

class AdminFreshAuthRedirectTests(_AdminViewRequestMixin, TestCase):
    """admin_view не зацикливает login ↔ страницы админки.

    Регресс: маркер ``admin_fresh_auth`` ставился только «Разработчику
    промптов»/staff. Член группы «Разработчик» (``page.admin`` без PD-роли)
    и суперюзер в режиме «Посмотреть как…» попадали в петлю
    ``/ai/admin/`` → ``/ai/admin/login/?next=…`` → ``/ai/admin/``
    (next рос каждый переход, браузер — «циклическое перенаправление»).
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _wrapped(self):
        from django.http import HttpResponse
        from ai.admin.site import ai_admin_site
        return ai_admin_site.admin_view(lambda request: HttpResponse("ok"))

    def _request_without_marker(self, user, path="/ai/admin/"):
        request = self._admin_request(user, path=path)
        request.session.pop("admin_fresh_auth", None)
        return request

    def test_page_admin_only_user_gets_marker_and_no_loop(self):
        from unittest.mock import patch
        user = self.user_model.objects.create_user(username="loop-dev", password="x")
        group = self._view_as_group("Петля-разработчик", ["page.admin"])
        group.users.add(user)
        request = self._request_without_marker(user)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = self._wrapped()(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(request.session.get("admin_fresh_auth"))

    def test_superuser_in_view_as_does_not_loop(self):
        from unittest.mock import patch
        superuser = self.user_model.objects.create_user(
            username="loop-super", password="x", is_superuser=True, is_staff=True,
        )
        group = self._view_as_group("Петля-эмуляция", ["page.admin"])
        request = self._request_without_marker(superuser)
        self._enter_view_as(request, group)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = self._wrapped()(request)
        # В эмуляции super-обход выключен, но page.admin у группы есть —
        # маркер ставится и рендера страницы не миновать.
        self.assertEqual(response.status_code, 200)

    def test_login_page_never_redirects_to_itself(self):
        from unittest.mock import patch
        # Пользователь без прав вовсе: маркер не поставить, но и петли быть
        # не должно — login-вью сама покажет «Нет доступа».
        user = self.user_model.objects.create_user(username="loop-none", password="x")
        request = self._request_without_marker(user, path="/ai/admin/login/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = self._wrapped()(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("login/?next", response.headers.get("Location", ""))

class ViewAsViewTests(_AdminViewRequestMixin, TestCase):
    """Окно выбора группы «Посмотреть как…» (ai/admin/guest_mode.py):
    GET-список (только группы с page.admin) и POST-переключатель."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _superuser(self, username="viewas-super"):
        return self.user_model.objects.create_user(
            username=username, password="x", is_superuser=True, is_staff=True,
        )

    def _select(self, user, group_id):
        """POST-переключатель; возвращает (response, request) — сессия живёт
        на запросе (в проде гоняется кукой)."""
        from unittest.mock import patch
        from ai.admin.guest_mode import admin_view_as_select_view
        request = self._admin_request(
            user, method="post", path="/ai/admin/view-as/select/",
            data={"group_id": str(group_id)},
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_select_view(request)
        return response, request

    def test_groups_view_lists_only_admin_groups(self):
        from unittest.mock import patch
        from ai.admin.guest_mode import (
            SESSION_KEY,
            admin_view_as_groups_view,
            admin_view_as_select_view,
        )
        superuser = self._superuser()
        admin_group = self._view_as_group("Эмуля-вход", ["page.admin"])
        no_admin_group = self._view_as_group("Эмуля-безвыхода", ["page.model_status"])
        request = self._admin_request(superuser, path="/ai/admin/view-as/groups/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_groups_view(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        names = {g["name"]: g for g in data["groups"]}
        self.assertIn(admin_group.name, names)
        self.assertNotIn(no_admin_group.name, names,
                         "группа без page.admin не входит в админку — смотреть нечего")
        self.assertFalse(names[admin_group.name]["current"])

        # Выбор группы: сессия живёт на запросе; следующий запрос в проде
        # находит её по кукам — в тесте подсунули то же хранилище.
        select_request = self._admin_request(
            superuser, method="post", path="/ai/admin/view-as/select/",
            data={"group_id": str(admin_group.id)},
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_select_view(select_request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(SESSION_KEY, select_request.session)
        # Прямой вызов view (вне admin_view) НЕТ url_name-исключения —
        # select проставил stash на юзера; снимаем, чтобы групп-листинг
        # видел реального супера.
        self._leave_view_as(superuser)
        list_request = self._admin_request(superuser, path="/ai/admin/view-as/groups/")
        list_request.session = select_request.session
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_groups_view(list_request)
        data = json.loads(response.content)
        self.assertTrue(next(g for g in data["groups"] if g["id"] == admin_group.id)["current"])

    def test_select_enables_and_disable(self):
        from ai.admin.guest_mode import SESSION_KEY
        superuser = self._superuser()
        group = self._view_as_group("Эмуля-два", ["page.admin", "page.model_status"])
        response, request = self._select(superuser, group.id)
        self.assertEqual(response.status_code, 200)
        self.assertIn(SESSION_KEY, request.session)
        self.assertEqual(request.session[SESSION_KEY], group.pk)
        response, request = self._select(superuser, 0)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, request.session)

    def test_select_unknown_group_404(self):
        response, _ = self._select(self._superuser(username="viewas-404"), 999999)
        self.assertEqual(response.status_code, 404)

    def test_get_method_forbidden(self):
        from unittest.mock import patch
        from ai.admin.guest_mode import admin_view_as_select_view
        request = self._admin_request(
            self._superuser(), method="get", path="/ai/admin/view-as/select/",
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_select_view(request)
        self.assertEqual(response.status_code, 405)

    def test_non_superuser_forbidden(self):
        from unittest.mock import patch
        from ai.admin.guest_mode import admin_view_as_select_view
        user = self.user_model.objects.create_user(
            username="viewas-staff", password="x", is_staff=True,
        )
        request = self._admin_request(
            user, method="post", path="/ai/admin/view-as/select/",
            data={"group_id": "0"},
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_view_as_select_view(request)
        self.assertEqual(response.status_code, 403)

    def test_honest_checks_fail_for_viewed_group_user(self):
        """Изнутри эмуляции is_superuser_user/is_staff_or_superuser → False."""
        from ai.admin.permissions import is_staff_or_superuser, is_superuser_user
        superuser = self._superuser()
        group = self._view_as_group("Эмуля-три", ["page.admin"])
        request = self._admin_request(superuser, path="/ai/admin/")
        self._enter_view_as(request, group)
        self.assertFalse(is_staff_or_superuser(request.user))
        self.assertFalse(is_superuser_user(request.user))
        # Ключи честные: только группа (+baseline при page.admin).
        from ai.admin.permissions import user_access_keys
        self.assertIn("page.admin", user_access_keys(request.user))
        self.assertIn("page.arm_solve", user_access_keys(request.user),
                      "baseline выдаётся в эмуляции тоже")
        self.assertNotIn("page.model_status", user_access_keys(request.user))
        superuser2 = self._superuser(username="viewas-super-two")
        request = self._admin_request(superuser2, path="/ai/admin/")
        from ai.admin.permissions import user_access_keys as _uak
        # superuser2 БЕЗ эмуляции: полный набор ключей супер-ветки —
        # это не противоречит честности, stash здесь уже снят.

    def test_role_membership_resolved_from_stash_group(self):
        """Ролевые проверки в эмуляции смотрят ВЫБРАННУЮ группу, а не
        реальныеmembership'ы юзера: супер в группе «PD-Эмуля» — не pd;
        кто угодно в эмуляции «Разработчик промптов» — pd."""
        from ai.admin.permissions import is_prompt_developer_user
        from ai.models import AIAccessGroup
        user = self.user_model.objects.create_user(
            username="viewas-role", password="x", is_superuser=True, is_staff=True,
        )
        make_prompt_developer(user)
        other = self._view_as_group("Эмуля-role-другая", ["page.admin"])
        request = self._admin_request(user, path="/ai/admin/")
        self._enter_view_as(request, other)
        self.assertFalse(is_prompt_developer_user(request.user),
                         "реальное членство в эмуляции игнорируется")
        builtin_pd = AIAccessGroup.objects.get_or_create(
            name="Разработчик промптов", defaults={"is_builtin": True},
        )[0]
        request = self._admin_request(user, path="/ai/admin/")
        self._enter_view_as(request, builtin_pd)
        self.assertTrue(is_prompt_developer_user(request.user),
                        "в эмуляции роль = выбранная группа, своё членство неважно")

    def test_view_as_group_name_flag_hides_superuser_tools(self):
        """Реальные группы юзера игнорируются: супер с ключом page.updates
        из личной группы в эмуляции «Разработчик промптов» Обновлений не видит."""
        from ai.admin.permissions import can_access_updates
        group = self._view_as_group("Эмуля-PD-два", ["page.admin"])
        superuser2 = self.user_model.objects.create_user(
            username="viewas-mixed", password="x", is_superuser=True, is_staff=True,
        )
        personal = self._view_as_group("Личная-архив", ["page.updates"])
        superuser2.ai_access_groups.add(personal)
        before = list(superuser2.ai_access_groups.all())
        request = self._admin_request(superuser2, path="/ai/admin/")
        self._enter_view_as(request, group)
        self.assertFalse(can_access_updates(request),
                         "в эмуляции ключи только группы — личная page.updates не в счёт")
        self.assertEqual(before, list(superuser2.ai_access_groups.all()),
                         "реальные группы не тронуты")

class ViewAsContextTests(_AdminViewRequestMixin, TestCase):
    """each_context в честной эмуляции «Посмотреть как…»: доступ РОВНО
    по ключам эмулируемой группы (+baseline при page.admin), супер-обход
    отключён; тур онбординга при этом не показывается."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _context(self, user, group=None):
        from unittest.mock import patch
        from ai.admin.site import ai_admin_site
        request = self._admin_request(user, path="/ai/admin/")
        if group is not None:
            self._enter_view_as(request, group)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return ai_admin_site.each_context(request)

    def _superuser(self):
        return self.user_model.objects.create_user(
            username="ctx-super", password="x", is_superuser=True, is_staff=True,
        )

    def _doc_tool_names(self, context):
        doc_app = next(
            (app for app in context["available_apps"] if app["app_label"] == "ai-docs"),
            None,
        )
        return [m["name"] for m in doc_app["models"]] if doc_app else []

    def test_normal_superuser_context(self):
        context = self._context(self._superuser())
        self.assertFalse(context["is_viewing_as_guest"])
        self.assertTrue(context["real_super_user"])
        self.assertFalse(context["view_as_group_name"])
        self.assertTrue(context["show_model_status_link"])
        self.assertTrue(context["show_test_console_link"])
        self.assertEqual(
            self._doc_tool_names(context),
            ["Разработчик промптов", "Препромпт «В чём ошибка»", "Разработчик", "Суперюзер"],
        )

    def test_view_as_group_shows_only_group_pages(self):
        """Группа с page.admin + модельным статусом: только её страницы и
        baseline; остальное (консоль/обновления) скрыто честно."""
        from ai.admin.guest_mode import SESSION_KEY
        group = self._view_as_group(
            "Эмуля-наблюдатель", ["page.admin", "page.model_status"],
        )
        user = self.user_model.objects.create_user(
            username="ctx-viewas", password="x", is_superuser=True, is_staff=True,
        )
        context = self._context(user, group=group)
        self.assertTrue(context["is_viewing_as_guest"])
        self.assertIn("Эмуля-наблюдатель", context["view_as_group_name"])
        self.assertIn("как группу", context["user_role_label"])
        self.assertTrue(context["show_model_status_link"],
                        "у группы ключ есть — пункт виден ЧЕСТНО")
        self.assertFalse(context["show_test_console_link"])
        self.assertFalse(context["show_updates_link"])
        # baseline НЕ отменяется у группы с page.admin: пакетное решение видно.
        self.assertTrue(context["show_arm_link"])
        wizard = context["ai_wizard"]
        self.assertFalse(wizard["show"],
                         "в эмуляции тур не показывается (не двигает состояние реального юзера)")

    def test_view_as_group_baseline_only(self):
        """Группа только с page.admin: видны baseline-страницы, но не ключи."""
        group = self._view_as_group("Эмуля-минимум", ["page.admin"])
        user = self.user_model.objects.create_user(
            username="ctx-viewas2", password="x", is_superuser=True, is_staff=True,
        )
        context = self._context(user, group=group)
        self.assertTrue(context["show_arm_link"])
        self.assertTrue(context["show_prompt_link"])
        self.assertTrue(context["show_logs_link"])
        self.assertFalse(context["show_model_status_link"])
        self.assertFalse(self._doc_tool_names(context))

    def test_prompt_developer_no_docs_without_key(self):
        # Решение владельца 2026-10-20: документация НЕ идёт с ролью —
        # выдаётся ключом docs.prompt_developer в «Группах доступа».
        user = self.user_model.objects.create_user(username="ctx-pd", password="x")
        make_prompt_developer(user)
        context = self._context(user)
        self.assertFalse(context["is_viewing_as_guest"])
        self.assertFalse(self._doc_tool_names(context))

class AdminNavToolGroupTests(TestCase):
    """Левое меню (each_context → available_apps + наш оверрайд
    admin/app_list.html): первым идёт закреплённый пункт «Настройка
    ИИ-приложения» (ai-pinned, без заголовка), затем группы инструментов
    (Промпты → ARM → Диагностика → Система), каждый с иконкой и подсказкой;
    реальные приложения («Раздел ИИ») рендерятся той же единой разметкой
    .ai-nav-group с иконками; дубликаты ModelAdmin-строк в инструменты не
    добавляются."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="nav_admin", password="x", email="n@t.com",
        )

    def _each_context(self, user):
        from ai.admin.site import ai_admin_site
        request = self.factory.get("/ai/admin/")
        request.user = user
        request.session = {}
        return ai_admin_site.each_context(request)

    def test_tool_groups_present_and_ordered(self):
        ctx = self._each_context(self.superuser)
        tools = [
            app for app in ctx["available_apps"]
            if app["app_label"].startswith("ai-tools")
            or app["app_label"] == "ai-pinned"
        ]
        self.assertEqual(
            [a["name"] for a in tools],
            ["Закреплено", "Промпты", "ARM", "Диагностика", "Система"],
        )

    def test_tool_models_carry_icon_and_hint(self):
        ctx = self._each_context(self.superuser)
        arm = next(a for a in ctx["available_apps"] if a["name"] == "ARM")
        solve = next(m for m in arm["models"] if m["object_name"] == "AiArmSolve")
        self.assertTrue(solve["icon"])
        self.assertTrue(solve["hint"])

    def test_no_duplicate_modeladmin_rows_in_tools(self):
        """Инструменты не дублируют реальные ModelAdmin-строки: «Промпты»
        живут в группе «Раздел ИИ»; «Настройка ИИ-приложения» закреплена
        отдельным пунктом и из «Раздела ИИ» убрана — дубля нет нигде."""
        ctx = self._each_context(self.superuser)
        tool_object_names = {
            m["object_name"]
            for app in ctx["available_apps"]
            if app["app_label"].startswith("ai-tools")
            or app["app_label"] == "ai-pinned"
            for m in app["models"]
        }
        self.assertNotIn("Prompt", tool_object_names)
        self.assertIn("AiAppSettings", tool_object_names)
        ai_app = next(a for a in ctx["available_apps"] if a["app_label"] == "ai")
        self.assertNotIn(
            "AIAppSettings", [m["object_name"] for m in ai_app["models"]],
        )

    def test_app_list_override_renders_groups_before_real_apps(self):
        """Наш оверрайд admin/app_list.html рендерит группы инструментов выше
        реальных приложений, ЕДИНОЙ разметкой .ai-nav-group с иконками;
        Поиск ошибки скрыт."""
        from django.template.loader import render_to_string
        ctx = self._each_context(self.superuser)
        request = self.factory.get("/ai/admin/")
        request.user = self.superuser
        request.session = {}
        html = render_to_string("admin/app_list.html", {
            "app_list": ctx["available_apps"],
            "request": request,
            "show_changelinks": False,
        })
        self.assertIn("ai-nav-group", html)
        self.assertIn('class="ai-nav-icon"', html)
        # Инструменты идут раньше реальных приложений («Раздел ИИ»).
        self.assertLess(html.find("Пакетное решение"), html.find("Раздел ИИ"))
        self.assertNotIn("Поиск ошибки (ARM)", html)

    def test_real_apps_render_in_unified_style(self):
        """«Раздел ИИ» рендерится той же разметкой, что и группы инструментов:
        div.ai-nav-group + строки .ai-nav-item с иконками и «+» добавления,
        без стоковых таблиц (th[scope=row] больше нет — их фильтровал только
        штатный nav_sidebar.js)."""
        from django.template.loader import render_to_string
        ctx = self._each_context(self.superuser)
        request = self.factory.get("/ai/admin/")
        request.user = self.superuser
        request.session = {}
        html = render_to_string("admin/app_list.html", {
            "app_list": ctx["available_apps"],
            "request": request,
            "show_changelinks": False,
        })
        self.assertIn('ai-nav-group app-ai', html)
        self.assertIn('model-aiappsettings', html)
        self.assertIn('model-prompt', html)
        self.assertIn('class="ai-nav-add"', html)
        self.assertNotIn('th scope="row"', html)

    def test_tools_first_in_available_apps(self):
        """available_apps: сначала все инжектированные группы инструментов
        (ai-pinned / ai-docs / ai-tools-*), затем реальные приложения —
        порядок задаётся в each_context."""
        ctx = self._each_context(self.superuser)

        def is_tool(label):
            return label == "ai-pinned" or label.startswith("ai-tools")

        labels = [a["app_label"] for a in ctx["available_apps"]]
        self.assertTrue(labels)
        first_real = next(
            i for i, label in enumerate(labels) if not label.startswith("ai-")
        )
        self.assertTrue(all(l.startswith("ai-") for l in labels[:first_real]))
        self.assertFalse(any(l.startswith("ai-") for l in labels[first_real:]))

    def test_real_model_rows_get_icons(self):
        """Строки реальных моделей украшаются иконками (_REAL_MODEL_ICONS) —
        «Раздел ИИ» в том же иконизированном стиле, что и инструменты.
        «Настройка ИИ-приложения» (AIAppSettings) в «Раздел ИИ» не входит:
        она закреплена первым пунктом навигации (группа ai-pinned)."""
        ctx = self._each_context(self.superuser)
        ai_app = next(
            a for a in ctx["available_apps"] if a["app_label"] == "ai"
        )
        icons = {m["object_name"]: m.get("icon") for m in ai_app["models"]}
        self.assertNotIn("AIAppSettings", icons)
        self.assertEqual(icons.get("Prompt"), "✎")
        self.assertTrue(icons.get("ExternalDLAccount"))
        pinned = next(
            a for a in ctx["available_apps"] if a["app_label"] == "ai-pinned"
        )
        self.assertEqual(pinned["models"][0]["object_name"], "AiAppSettings")
        self.assertEqual(pinned["models"][0]["icon"], "⚙")

class OnboardingServiceTests(TestCase):
    """ai/services/onboarding.py: контракт флага «wizard просмотрено»."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="wz-user", password="x")

    def test_scope_validation(self):
        from ai.services.onboarding import scope_name_valid
        self.assertTrue(scope_name_valid("chat"))
        self.assertTrue(scope_name_valid("admin_arm_solve"))
        # Тур главного экрана админки разделён по правам: свои scope'ы на
        # каждый уровень, объединённого «admin» больше нет.
        self.assertTrue(scope_name_valid("admin_pd"))
        self.assertTrue(scope_name_valid("admin_staff"))
        self.assertTrue(scope_name_valid("admin_super"))
        # Главные страницы админки — свой тур у каждой (контент страницы).
        for page_scope in (
            "admin_my_prompt", "admin_prompt_defaults", "admin_logs",
            "admin_pinned_runs", "admin_aiappsettings", "admin_updates",
            "admin_test_console", "admin_tasksolution",
            "admin_test_data", "admin_model_status", "admin_tasks",
        ):
            self.assertTrue(scope_name_valid(page_scope))
        # Клиентская страница «Мои AI-модели» — свой тур по шапке и панели.
        self.assertTrue(scope_name_valid("my_models"))
        self.assertFalse(scope_name_valid("admin"))
        self.assertFalse(scope_name_valid("nope"))
        self.assertFalse(scope_name_valid(None))

    def test_no_row_means_show(self):
        from ai.services.onboarding import should_show_wizard
        self.assertTrue(should_show_wizard(self.user, "chat"))

    def test_record_then_nag_disappears(self):
        from ai.services.onboarding import record_wizard_seen, should_show_wizard, WIZARD_VERSION
        record_wizard_seen(self.user, "chat")
        self.assertFalse(should_show_wizard(self.user, "chat"))
        row = AIWizardSeen.objects.get(user=self.user, scope="chat")
        self.assertEqual(row.version, WIZARD_VERSION)

    def test_record_is_idempotent_single_row(self):
        from ai.services.onboarding import record_wizard_seen
        record_wizard_seen(self.user, "chat")
        record_wizard_seen(self.user, "chat")
        self.assertEqual(AIWizardSeen.objects.filter(user=self.user).count(), 1)

    def test_deleting_mark_restarts_the_tour(self):
        """Удаление строки в AIWizardSeenAdmin — способ перезапустить тур
        конкретному пользователю на конкретной странице."""
        from ai.services.onboarding import record_wizard_seen, should_show_wizard
        record_wizard_seen(self.user, "chat")
        self.assertFalse(should_show_wizard(self.user, "chat"))
        AIWizardSeen.objects.filter(user=self.user, scope="chat").delete()
        self.assertTrue(should_show_wizard(self.user, "chat"))

    def test_unknown_scope_is_not_recorded(self):
        from ai.services.onboarding import record_wizard_seen
        record_wizard_seen(self.user, "nope")
        record_wizard_seen(self.user, None)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_version_bump_resurrects_the_tour(self):
        from ai.services import onboarding as onboarding_service
        record_wizard_seen = onboarding_service.record_wizard_seen
        should_show_wizard = onboarding_service.should_show_wizard
        record_wizard_seen(self.user, "chat")  # пишет текущий WIZARD_VERSION
        self.assertFalse(should_show_wizard(self.user, "chat"))
        with patch(
            "ai.services.onboarding.WIZARD_VERSION",
            onboarding_service.WIZARD_VERSION + 1,
        ):
            # Содержимое тура обновилось → все видят его заново один раз.
            self.assertTrue(should_show_wizard(self.user, "chat"))
            record_wizard_seen(self.user, "chat")
            self.assertFalse(should_show_wizard(self.user, "chat"))
        # Записанная версия выше актуальной (откат константы) — не показываем.
        self.assertFalse(should_show_wizard(self.user, "chat"))

    def test_anonymous_user_is_never_shown_and_never_recorded(self):
        from ai.services.onboarding import record_wizard_seen, should_show_wizard
        anonymous = SimpleNamespace(is_authenticated=False)
        self.assertFalse(should_show_wizard(anonymous, "chat"))
        record_wizard_seen(anonymous, "chat")
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_user_basics_seen_other_user_scope(self):
        """Шаги-«общие» закрываются отметкой ЛЮБОЙ другой юзер-страницы."""
        from ai.services.onboarding import record_wizard_seen, user_basics_seen
        self.assertFalse(user_basics_seen(self.user, "solve"))
        record_wizard_seen(self.user, "chat")
        self.assertTrue(user_basics_seen(self.user, "solve"))
        self.assertTrue(user_basics_seen(self.user, "find_error"))

    def test_user_basics_seen_same_scope_does_not_count(self):
        """Свой scope «общих» не закрывает — тур текущей страницы ещё не пройден."""
        from ai.services.onboarding import record_wizard_seen, user_basics_seen
        record_wizard_seen(self.user, "solve")
        self.assertFalse(user_basics_seen(self.user, "solve"))

    def test_user_basics_seen_ignores_admin_scopes_and_excludes_wrong_scope(self):
        """Админские отметки и не-юзерский exclude — не «общие»."""
        from ai.services.onboarding import record_wizard_seen, user_basics_seen
        record_wizard_seen(self.user, "admin_pd")
        self.assertFalse(user_basics_seen(self.user, "solve"))
        self.assertFalse(user_basics_seen(self.user, "admin_pd"))
        self.assertFalse(user_basics_seen(None, "solve"))

    def test_user_basics_seen_requires_current_version(self):
        """Закрыть «общие» может отметка ТОЛЬКО текущей версии: после бампа
        туры обновились, и их общая часть ещё не показывалась (строка старой
        версии не выпадала бы общие шаги молча)."""
        from ai.services import onboarding as onboarding_service
        from ai.services.onboarding import user_basics_seen

        row = AIWizardSeen.objects.create(user=self.user, scope="chat", version=1)
        self.assertGreater(onboarding_service.WIZARD_VERSION, 1)
        self.assertFalse(user_basics_seen(self.user, "solve"))
        row.version = onboarding_service.WIZARD_VERSION
        row.save(update_fields=["version"])
        self.assertTrue(user_basics_seen(self.user, "solve"))

class WizardSeenUserEndpointTests(TestCase):
    """POST /ai/api/wizard-seen/ (пользовательские страницы, ai-wizard.js)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="wz-http-user", password="x")

    def _post(self, body, user=None):
        from ai.views import wizard_seen_view

        request = self.factory.post(
            "/ai/api/wizard-seen/", data=body, content_type="application/json",
        )
        request.user = user if user is not None else self.user
        request.session = {}
        request.user_info = {"userId": "wz-http-user"}
        request.COOKIES = {"userId": "wz-http-user"}
        return wizard_seen_view(request)

    def test_requires_auth(self):
        stranger = SimpleNamespace(is_authenticated=False, is_active=True)
        response = self._post(json.dumps({"scope": "chat"}), user=stranger)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_get_is_405(self):
        from ai.views import wizard_seen_view

        request = self.factory.get("/ai/api/wizard-seen/")
        request.user = self.user
        request.session = {}
        request.user_info = {"userId": "wz-http-user"}
        request.COOKIES = {"userId": "wz-http-user"}
        self.assertEqual(wizard_seen_view(request).status_code, 405)

    def test_unknown_scope_is_400(self):
        # Валидатор scope общий для обоих эндпоинтов (ai/services/onboarding.py);
        # «admin» с v2 им больше не валидный (разделён на ролевые), поэтому тест
        # на явно неизвестное имя.
        response = self._post(json.dumps({"scope": "nope"}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_broken_json_is_400(self):
        response = self._post(b"{not json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_valid_post_marks_seen_once(self):
        response = self._post(json.dumps({"scope": "chat"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"ok": True})
        self.assertEqual(
            AIWizardSeen.objects.get(user=self.user, scope="chat").scope, "chat",
        )
        # Повторный POST не плодит строк.
        self._post(json.dumps({"scope": "chat"}))
        self.assertEqual(
            AIWizardSeen.objects.filter(user=self.user, scope="chat").count(), 1,
        )

class WizardSeenAdminEndpointTests(_AdminViewRequestMixin, TestCase):
    """POST /ai/admin/wizard/seen/ (админка; admin_view-гейты)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _pd_user(self):
        user = self.user_model.objects.create_user(username="wz-pd", password="x")
        make_prompt_developer(user)
        return user

    def _post(self, user, body, method="post", path="/ai/admin/wizard/seen/"):
        from unittest.mock import patch as _patch
        from ai.admin.onboarding import admin_wizard_seen_view

        request = self._admin_request(
            user, method=method, path=path, data=body,
            content_type="application/json" if body else None,
        )
        with _patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_wizard_seen_view(request)

    def test_anonymous_is_denied(self):
        # «admin» больше не валидный scope (разделён по правам), поэтому — «chat».
        response = self._post(AnonymousUser(), '{"scope": "chat"}')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_get_is_405(self):
        response = self._post(self._pd_user(), "", method="get")
        self.assertEqual(response.status_code, 405)

    def test_unknown_scope_is_400(self):
        response = self._post(self._pd_user(), '{"scope": "nope"}')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_valid_post_marks_seen(self):
        pd_user = self._pd_user()
        response = self._post(pd_user, '{"scope": "admin_arm_solve"}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"ok": True})
        self.assertTrue(
            AIWizardSeen.objects.filter(user=pd_user, scope="admin_arm_solve").exists(),
        )

    def test_plain_user_without_roles_is_403(self):
        stranger = self.user_model.objects.create_user(username="wz-nobody", password="x")
        response = self._post(stranger, '{"scope": "admin_pd"}')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIWizardSeen.objects.count(), 0)

    def test_view_as_mode_post_is_ok_but_not_recorded(self):
        from ai.admin.onboarding import admin_wizard_seen_view

        superuser = self.user_model.objects.create_user(
            username="wz-super", password="x", is_superuser=True,
        )
        request = self._admin_request(
            superuser, method="post", path="/ai/admin/wizard/seen/",
            data='{"scope": "admin_super"}', content_type="application/json",
        )
        self._enter_view_as(
            request, self._view_as_group("Эмуля-wz", ["page.admin"]),
        )
        response = admin_wizard_seen_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"ok": True})
        self.assertEqual(AIWizardSeen.objects.count(), 0)

class WizardUserPageContextTests(TestCase):
    """Рендер страниц юзеров: конфиг тура в json_script + линки wizard-ассетов."""

    def _render(self, view, url, user=None):
        request = self.factory.get(url)
        request.user = user if user is not None else self.user
        request.session = {}
        request.user_info = {"userId": "wz-context-user"}
        request.COOKIES = {"userId": "wz-context-user"}
        # CSRF_COOKIE не задаём: get_token(request) сам сгенерирует свежий
        # токен (свой алфавит маскировки — произвольная строка не годится).
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]):
            response = view(request)
        return response.content.decode("utf-8")

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(
            username="wz-context-user", password="x",
        )
        self.plain_user = self.user_model.objects.create_user(
            username="wz-context-plain", password="x",
        )
        self.staff_user = self.user_model.objects.create_user(
            username="wz-context-staff", password="x", is_staff=True,
        )
        self.super_user = self.user_model.objects.create_user(
            username="wz-context-super", password="x", is_superuser=True,
        )
        self.prompt_dev_user = self.user_model.objects.create_user(
            username="wz-context-pd", password="x",
        )
        make_prompt_developer(self.prompt_dev_user)

    def test_chat_page_contains_wizard_config_and_assets(self):
        html = self._render(chat_view, "/ai/chat/")
        self.assertIn('id="ai-wizard-config"', html)
        self.assertIn('"scope": "chat"', html)
        self.assertIn("/ai/assets/admin/js/ai-wizard.js", html)
        self.assertIn("/ai/assets/admin/css/ai-wizard.css", html)
        self.assertIn("aiDocsTourBtn", html)

    def test_solve_page_wizard_scope(self):
        from ai.views import decide_task_view

        html = self._render(decide_task_view, "/ai/solve-problem/")
        self.assertIn('"scope": "solve"', html)

    def test_find_error_page_wizard_scope(self):
        from ai.views import find_error_view

        html = self._render(find_error_view, "/ai/find-error/")
        self.assertIn('"scope": "find_error"', html)

    def test_seen_tour_renders_show_false(self):
        from ai.services.onboarding import record_wizard_seen

        record_wizard_seen(self.user, "chat")
        html = self._render(chat_view, "/ai/chat/", user=self.user)
        self.assertIn('"show": false', html)

    def test_payload_carries_role_for_engine_steps(self):
        """Роль в конфиге: ролевые шаги движка («Админ-Панель» —
        prompt_dev/staff/super)."""
        from ai.views import decide_task_view, find_error_view

        html = self._render(chat_view, "/ai/chat/", user=self.plain_user)
        self.assertIn('"role": ""', html)
        html = self._render(chat_view, "/ai/chat/", user=self.prompt_dev_user)
        self.assertIn('"role": "prompt_dev"', html)
        html = self._render(chat_view, "/ai/chat/", user=self.staff_user)
        self.assertIn('"role": "staff"', html)
        html = self._render(chat_view, "/ai/chat/", user=self.super_user)
        self.assertIn('"role": "super"', html)
        html = self._render(decide_task_view, "/ai/solve-problem/", user=self.plain_user)
        self.assertIn('"role": ""', html)
        html = self._render(find_error_view, "/ai/find-error/", user=self.staff_user)
        self.assertIn('"role": "staff"', html)

    def test_payload_carries_basics_seen(self):
        """basics_seen в payload: тур другой юзер-страницы закрыл «общие» шаги
        (семантика — в OnboardingServiceTests.user_basics_seen)."""
        from ai.services.onboarding import record_wizard_seen

        html = self._render(chat_view, "/ai/chat/", user=self.plain_user)
        self.assertIn('"basics_seen": false', html)
        record_wizard_seen(self.plain_user, "solve")
        html = self._render(chat_view, "/ai/chat/", user=self.plain_user)
        self.assertIn('"basics_seen": true', html)
        # Админские отметки юзер-«общие» не закрывают.
        plain2 = self.user_model.objects.create_user(
            username="wz-context-plain2", password="***",
        )
        record_wizard_seen(plain2, "admin_pd")
        html = self._render(chat_view, "/ai/chat/", user=plain2)
        self.assertIn('"basics_seen": false', html)

    def test_task_prefill_node_id_on_all_three_pages(self):
        """Префилл условия задачи со страницы DL: ?nid=… прокидывается в шаблон
        на всех трёх страницах (data-node-id), а window.AI_TASK_NODE_ID ставит
        общий загрузчик в ai-common.js (initAiTaskNodeId).

        Раньше «Реши задачу» держало nid, а «Чат с DLAI» и «В чём ошибка?»
        игнорировали его вовсе — текст задачи никогда не подставлялся.

        Инлайн-скрипт с window.AI_TASK_NODE_ID в шаблонах больше НЕ живёт
        (правило «JS — в файлах»): значение приходит из data-node-id поля
        страницы, которое заполняет initAiTaskNodeId на DOMContentLoaded.
        """
        from ai.views import decide_task_view, find_error_view

        for view, url in (
            (chat_view, "/ai/chat/"),
            (decide_task_view, "/ai/solve-problem/"),
            (find_error_view, "/ai/find-error/"),
        ):
            with self.subTest(url=url):
                html = self._render(view, f"{url}?nid=2607154")
                self.assertIn('data-node-id="2607154"', html)
                # Страница подключает общий ai-common.js — там и ставится nid.
                self.assertIn("/ai/assets/admin/js/ai-common.js", html)
        # Без nid — пустое значение, страница живёт как раньше.
        html = self._render(chat_view, "/ai/chat/")
        self.assertIn('data-node-id=""', html)

    def test_task_prefill_static_loader_markers(self):
        """Общий лоадер условия в ai-common и его вызов на find-error/chat:
        маркеры кода для регресс-безопасности (версии статики в шаблонах
        иногда откатываются мержами — маркеры ловят откат)."""
        import ai
        from pathlib import Path
        base = Path(ai.__file__).parent.parent / "static/admin/js"
        common = (base / "ai-common.js").read_text(encoding="utf-8")
        self.assertIn("async function aiLoadTaskFromUrl", common)
        fe = (base / "find_error.js").read_text(encoding="utf-8")
        self.assertIn("aiLoadTaskFromUrl(document.getElementById('taskText')", fe)
        # «В чём ошибка?» передаёт nodeId — по нему сервер подмешивает
        # эталон (принятое решение), если задача решена.
        self.assertIn("nodeId: window.AI_TASK_NODE_ID", fe)
        ct = (base / "chat_template.js").read_text(encoding="utf-8")
        # Чат передаёт textarea переменной messageText (не getElementById на
        # месте) — маркер проверяет сам вызов общего лоадера.
        self.assertIn("aiLoadTaskFromUrl(messageText", ct)

class AIWizardSeenAdminPermissionTests(_AdminViewRequestMixin, TestCase):
    """Листинг «кто видел wizard» (AIWizardSeenAdmin): просмотр — только
    суперюзер; удаление строки — способ перезапустить тур пользователю."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _admin_instance(self):
        from ai.admin.models import AIWizardSeenAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIWizardSeen as Model

        return AIWizardSeenAdmin(Model, ai_admin_site)

    def test_superuser_permissions_granted(self):
        superuser = self.user_model.objects.create_user(
            username="wz-list-super", password="x", is_superuser=True,
        )
        request = self._admin_request(superuser)
        model_admin = self._admin_instance()
        self.assertTrue(model_admin.has_module_permission(request))
        self.assertTrue(model_admin.has_view_permission(request))
        self.assertTrue(model_admin.has_delete_permission(request))
        # add/change по смыслу бессмысленны (строки создаются движком), но
        # права не зажаты сильнее общего супер-гейта.
        self.assertTrue(model_admin.has_change_permission(request))

    def test_prompt_developer_permissions_denied(self):
        pd_user = self.user_model.objects.create_user(username="wz-list-pd", password="x")
        make_prompt_developer(pd_user)
        request = self._admin_request(pd_user)
        model_admin = self._admin_instance()
        self.assertFalse(model_admin.has_module_permission(request))
        self.assertFalse(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))

    def test_staff_permissions_denied(self):
        staff_user = self.user_model.objects.create_user(
            username="wz-list-staff", password="x", is_staff=True,
        )
        request = self._admin_request(staff_user)
        model_admin = self._admin_instance()
        self.assertFalse(model_admin.has_view_permission(request))

class WizardAdminContextTests(_AdminViewRequestMixin, TestCase):
    """each_context: ai_wizard — scope по пути, роль, гостевой режим, отметка."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _context(self, user, path="/ai/admin/", view_as_group=None):
        from ai.admin.site import ai_admin_site

        request = self._admin_request(user, path=path)
        if view_as_group is not None:
            self._enter_view_as(request, view_as_group)
        return ai_admin_site.each_context(request)["ai_wizard"]

    def test_dashboard_scope_by_role(self):
        """Тур ГЛАВНОГО ЭКРАНА разделён по правам: свой scope на каждый уровень."""
        superuser = self.user_model.objects.create_user(
            username="wz-ctx-super", password="x", is_superuser=True,
        )
        ctx = self._context(superuser)
        self.assertEqual(ctx["scope"], "admin_super")
        self.assertEqual(ctx["role"], "super")
        self.assertTrue(ctx["show"])

        staff_user = self.user_model.objects.create_user(
            username="wz-ctx-staff", password="x", is_staff=True,
        )
        ctx = self._context(staff_user)
        self.assertEqual(ctx["scope"], "admin_staff")
        self.assertEqual(ctx["role"], "staff")
        self.assertTrue(ctx["show"])

        pd_user = self.user_model.objects.create_user(username="wz-ctx-pd", password="x")
        make_prompt_developer(pd_user)
        ctx = self._context(pd_user)
        self.assertEqual(ctx["scope"], "admin_pd")
        self.assertEqual(ctx["role"], "pd")
        self.assertTrue(ctx["show"])

    def test_arm_solve_and_model_status_scopes(self):
        """Большие страницы — общие туры, без деления по правам."""
        user = self.user_model.objects.create_user(username="wz-ctx-super", password="x", is_superuser=True)
        self.assertEqual(self._context(user, path="/ai/admin/arm/solve/")["scope"], "admin_arm_solve")
        self.assertEqual(self._context(user, path="/ai/admin/arm/models/")["scope"], "admin_model_status")

    def test_test_data_scope(self):
        """У генератора тестовых записей свой тур (контент страницы)."""
        user = self.user_model.objects.create_user(username="wz-ctx-td", password="x", is_superuser=True)
        ctx = self._context(user, path="/ai/admin/test_data/")
        self.assertEqual(ctx["scope"], "admin_test_data")
        self.assertTrue(ctx["show"])

    def test_pd_role_and_staff_role(self):
        pd_user = self.user_model.objects.create_user(username="wz-ctx-pd2", password="x")
        make_prompt_developer(pd_user)
        staff_user = self.user_model.objects.create_user(
            username="wz-ctx-staff2", password="x", is_staff=True,
        )
        self.assertEqual(self._context(pd_user)["role"], "pd")
        self.assertEqual(self._context(staff_user)["role"], "staff")

    def test_guest_mode_suppresses_show(self):
        superuser = self.user_model.objects.create_user(
            username="wz-ctx-guest", password="x", is_superuser=True,
        )
        viewas = self._view_as_group("Эмуля-wzctx", ["page.admin"])
        superuser2 = self.user_model.objects.create_user(
            username="wz-ctx-viewas", password="x", is_superuser=True, is_staff=True,
        )
        ctx = self._context(superuser2, view_as_group=viewas)
        self.assertFalse(ctx["show"])

    def test_seen_scope_is_suppressed(self):
        """Закрытый ролевой тур не повторяется; «большие страницы» — свой тур."""
        from ai.services.onboarding import record_wizard_seen

        user = self.user_model.objects.create_user(username="wz-ctx-seen", password="x", is_superuser=True)
        record_wizard_seen(user, "admin_super")
        self.assertFalse(self._context(user)["show"])
        self.assertTrue(self._context(user, path="/ai/admin/arm/solve/")["show"])

    def test_role_upgrade_runs_unseen_role_tour(self):
        """Повышение роли: pd-тур пройден → staff-тур показывается; после него
        — и super-тур (ролевые scope'ы независимы)."""
        from ai.services.onboarding import record_wizard_seen, should_show_wizard

        user = self.user_model.objects.create_user(
            username="wz-ctx-promo", password="x", is_staff=True,
        )
        record_wizard_seen(user, "admin_pd")
        self.assertFalse(should_show_wizard(user, "admin_pd"))
        self.assertTrue(should_show_wizard(user, "admin_staff"))
        record_wizard_seen(user, "admin_staff")
        self.assertTrue(should_show_wizard(user, "admin_super"))

    def test_role_downgrade_does_not_replay_seen_tour(self):
        """Понижение роли: пройденные младшие туры не переигрываются заново."""
        from ai.services.onboarding import record_wizard_seen

        user = self.user_model.objects.create_user(
            username="wz-ctx-demoted", password="x", is_staff=True,
        )
        record_wizard_seen(user, "admin_pd")
        record_wizard_seen(user, "admin_staff")
        user.is_staff = False
        user.save(update_fields=["is_staff"])
        ctx = self._context(user)  # теперь «pd»
        self.assertEqual(ctx["scope"], "admin_pd")
        self.assertFalse(ctx["show"])

    def test_page_scopes_by_path(self):
        """Главные страницы админки — свой тур (контент страницы, без хрома:
        бар и меню расписывает главный экран)."""
        user = self.user_model.objects.create_user(
            username="wz-ctx-pages", password="x", is_superuser=True,
        )
        expectations = (
            ("/ai/admin/ai/request_logs/", "admin_logs"),
            ("/ai/admin/ai/request_logs/123/", "admin_logs"),
            ("/ai/admin/pinned-runs/", "admin_pinned_runs"),
            ("/ai/admin/ai/tasksolution/", "admin_tasksolution"),
            ("/ai/admin/ai/aiappsettings/", "admin_aiappsettings"),
            ("/ai/admin/ai/aiappsettings/1/change/", "admin_aiappsettings"),
            ("/ai/admin/updates/", "admin_updates"),
            ("/ai/admin/prompt-defaults/", "admin_prompt_defaults"),
            ("/ai/admin/test-console/", "admin_test_console"),
            ("/ai/admin/prompts/my/", "admin_my_prompt"),
        )
        for path, expected_scope in expectations:
            self.assertEqual(
                self._context(user, path=path)["scope"], expected_scope,
                msg=path,
            )

    def test_stock_changelist_paths_have_no_autostart(self):
        """Стоковые таблицы/доки: автостарта нет — главный экран уже расписал
        бар и все разделы; повторять его на каждой таблице нельзя. Ролевой
        scope в payload остаётся (data-фоллбэк для ручного запуска)."""
        user = self.user_model.objects.create_user(
            username="wz-ctx-stock", password="x", is_superuser=True,
        )
        for path in ("/ai/admin/ai/topic/", "/ai/admin/docs/developer/", "/ai/admin/login/"):
            ctx = self._context(user, path=path)
            self.assertFalse(ctx["show"], msg=path)
            self.assertEqual(ctx["scope"], "admin_super", msg=path)

class WizardAssetAccessTests(TestCase):
    """asset_view отдаёт новый JS/CSS wizard'а (форма AssetViewAccessTests)."""

    def setUp(self):
        self.factory = RequestFactory()

    def _get(self, asset_path, cookies=None, user=None):
        from ai.views import asset_view

        request = self.factory.get(f"/ai/assets/{asset_path}")
        if cookies:
            request.COOKIES = cookies
        if user is not None:
            request.user = user
        return asset_view(request, asset_path)

    def test_wizard_js_served_with_user_id_cookie(self):
        user = get_user_model().objects.create_user(username="wz-asset", password="x")
        response = self._get(
            "admin/js/ai-wizard.js",
            cookies={"userId": "wz-asset"},
            user=user,
        )
        self.assertEqual(response.status_code, 200)

    def test_wizard_css_served_with_user_id_cookie(self):
        user = get_user_model().objects.create_user(username="wz-asset", password="x")
        response = self._get(
            "admin/css/ai-wizard.css",
            cookies={"userId": "wz-asset"},
            user=user,
        )
        self.assertEqual(response.status_code, 200)

    def test_assets_require_external_id(self):
        user = get_user_model().objects.create_user(username="wz-asset", password="x")
        self.assertEqual(
            self._get("admin/js/ai-wizard.js", user=user).status_code, 403,
        )

class DashboardWizardRestartLinkTests(TestCase):
    """Кнопка повторного показа тура на дашборде админки."""

    def test_dashboard_contains_restart_button(self):
        from django.template.loader import render_to_string

        html = render_to_string(
            "admin/ai/index.html",
            {
                "user_dl_id": "42",
                "user_display_name": "Иван Иванов",
                "user_role_label": "Суперпользователь",
                "user": SimpleNamespace(),
                "available_apps": [],
            },
        )
        self.assertIn("data-ai-wizard-restart", html)

class WizardSeenNavTests(_AdminViewRequestMixin, TestCase):
    """Ключ page.mgmt_wizard_seen открывает листинг «Пройденные онбординги»
    в левом наве («Раздел ИИ»), как и любой другой mgmt-ключ."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _context(self, user):
        from unittest.mock import patch
        from ai.admin.site import ai_admin_site
        request = self._admin_request(user, path="/ai/admin/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return ai_admin_site.each_context(request)

    def _grant(self, username, keys):
        from ai.models import AIAccessGroup, AIAdminGroupPermission
        user = self.user_model.objects.create_user(username=username, password="x")
        group = AIAccessGroup.objects.create(name=f"Ключи-{username}")
        for key in keys:
            section = "action" if key.startswith("action.") else "page"
            perm, _ = AIAdminGroupPermission.objects.get_or_create(
                key=key, defaults={"label": key, "section": section},
            )
            group.permissions.add(perm)
        group.users.add(user)
        return user

    def test_wizard_seen_visible_with_key(self):
        user = self._grant(
            "nav-wizard", ["page.admin", "page.mgmt_wizard_seen"],
        )
        context = self._context(user)
        names = {
            model["object_name"]
            for app in context["available_apps"]
            for model in app.get("models", [])
        }
        self.assertIn("AIWizardSeen", names)

    def test_wizard_seen_hidden_without_key(self):
        user = self.user_model.objects.create_user(username="nav-nokey", password="x")
        context = self._context(user)
        names = {
            model["object_name"]
            for app in context["available_apps"]
            for model in app.get("models", [])
        }
        self.assertNotIn("AIWizardSeen", names)

    def test_wizard_seen_superuser_sees(self):
        user = self.user_model.objects.create_user(
            username="nav-super", password="x", is_superuser=True, is_staff=True,
        )
        context = self._context(user)
        names = {
            model["object_name"]
            for app in context["available_apps"]
            for model in app.get("models", [])
        }
        self.assertIn("AIWizardSeen", names)
