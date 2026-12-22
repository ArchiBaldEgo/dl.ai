"""Дополнительные тесты ai/auth/middleware.py.

Покрывают ветки, не затронутые test_auth.py: хелперы нормализации путей,
конфигурацию из env, SWR L1/L2 кэш и tombstone, фоновую ревалидацию,
ветки ошибок внешнего API, CsrfSessionFallbackMiddleware и гостевые ветки.
"""

import hashlib
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpResponse
from django.middleware import csrf
from django.test import RequestFactory, TestCase, override_settings
from django.contrib.sessions.middleware import SessionMiddleware

from ai.auth.external import (
    ExternalAuthMisconfigured,
    ExternalAuthUnauthorized,
    ExternalAuthUnavailable,
)
from ai.auth.middleware import (
    CsrfSessionFallbackMiddleware,
    ExternalAuthMiddleware,
    _dev_bypass_enabled,
    _dev_bypass_user_info,
    _is_admin_path,
    _is_optional_auth_path,
    _normalize_path,
)
from ai.models import ExternalDLAccount, GuestAccessAccount


class _FakeSession(dict):
    """Минимальная замена SessionStore для юнит-тестов хелперов."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.modified = False


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
class MiddlewareHelpersTests(TestCase):
    def setUp(self):
        cache.clear()
        env = patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("EXTERNAL_AUTH_REDIRECT_URL", None)

    def test_is_admin_path_variants(self):
        self.assertTrue(_is_admin_path("/ai/admin"))
        self.assertTrue(_is_admin_path("/ai/admin/"))
        self.assertTrue(_is_admin_path("/ai/admin/login/"))
        self.assertFalse(_is_admin_path("/ai/administrator"))
        self.assertFalse(_is_admin_path(None))
        self.assertFalse(_is_admin_path("/"))

    def test_normalize_path_variants(self):
        self.assertEqual(_normalize_path(None), "/")
        self.assertEqual(_normalize_path(""), "/")
        self.assertEqual(_normalize_path("/ai/chat/"), "/ai/chat")
        self.assertEqual(_normalize_path("/ai/chat///"), "/ai/chat")
        self.assertEqual(_normalize_path("/"), "/")

    def test_optional_auth_path_only_admin(self):
        self.assertTrue(_is_optional_auth_path("/ai/admin/login"))
        self.assertTrue(_is_optional_auth_path("/ai/admin/"))
        self.assertFalse(_is_optional_auth_path("/ai/chat/"))
        self.assertFalse(_is_optional_auth_path("/"))

    def test_dev_bypass_requires_debug_and_truthy_env(self):
        with override_settings(DEBUG=True):
            for value in ("1", "true", "YES", " y ", "on"):
                with self.subTest(value=value):
                    with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": value}):
                        self.assertTrue(_dev_bypass_enabled())
            for value in ("", "0", "false", "off", "no"):
                with self.subTest(value=value):
                    with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": value}):
                        self.assertFalse(_dev_bypass_enabled())
        with override_settings(DEBUG=False), patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            self.assertFalse(_dev_bypass_enabled())

    def test_dev_bypass_user_info_defaults_and_env_overrides(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_DEV_AUTH_USERID", None)
            os.environ.pop("AI_DEV_AUTH_LOGIN", None)
            info = _dev_bypass_user_info()
        self.assertEqual(info["userId"], "999999")
        self.assertEqual(info["login"], "dev_admin")
        self.assertEqual(info["firstName"], "Dev")
        self.assertEqual(info["lastName"], "Admin")

        with patch.dict(os.environ, {"AI_DEV_AUTH_USERID": "123", "AI_DEV_AUTH_LOGIN": "tester"}):
            info = _dev_bypass_user_info()
        self.assertEqual(info["userId"], "123")
        self.assertEqual(info["login"], "tester")

    def test_build_skip_paths_defaults_extra_normalization_and_dedupe(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        paths = middleware._build_skip_paths("/health, /custom/, /custom, /ai/extra/")
        self.assertIn("/health", paths)
        self.assertIn("/custom", paths)
        self.assertIn("/ai/extra", paths)
        self.assertEqual(paths.count("/health"), 1)
        self.assertEqual(paths.count("/custom"), 1)
        # Default skip paths preserved.
        self.assertIn("/ai/api/check-ai", paths)

    @override_settings()
    def test_init_parses_env_settings_and_invalid_ttls(self):
        with patch.dict(os.environ, {
            "AI_AUTH_CACHE_TTL": "not-a-number",
            "AI_AUTH_STALE_TTL": "",
            "EXTERNAL_AUTH_REDIRECT_URL": "https://login.example/",
            "EXTERNAL_AUTH_SKIP_PATHS": "/foo, /bar/",
            "EXTERNAL_SESSION_COOKIE_NAME": "MYDLSID",
        }):
            middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(middleware.auth_cache_ttl, 60)
        self.assertEqual(middleware.auth_stale_ttl, 86400)
        self.assertEqual(middleware.redirect_url, "https://login.example/")
        self.assertEqual(middleware.session_cookie_name, "MYDLSID")
        self.assertIn("/foo", middleware.skip_paths)
        self.assertIn("/bar", middleware.skip_paths)

    def test_init_parses_valid_zero_ttl(self):
        with patch.dict(os.environ, {"AI_AUTH_CACHE_TTL": "0", "AI_AUTH_STALE_TTL": "5"}):
            middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(middleware.auth_cache_ttl, 0)
        self.assertEqual(middleware.auth_stale_ttl, 5)

    def test_is_skipped_path_matches_exact_and_prefix_only(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertTrue(middleware._is_skipped_path("/health"))
        self.assertTrue(middleware._is_skipped_path("/health/"))
        self.assertTrue(middleware._is_skipped_path("/ai/assets/app.js"))
        self.assertTrue(middleware._is_skipped_path("/ai/api/check-ai/"))
        # "/healthcheck" не должно матчиться по префиксу "/health".
        self.assertFalse(middleware._is_skipped_path("/healthcheck"))
        self.assertFalse(middleware._is_skipped_path("/ai/chat/"))

    def test_is_guest_candidate_path(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertTrue(middleware._is_guest_candidate_path("/ai"))
        self.assertTrue(middleware._is_guest_candidate_path("/ai/"))
        self.assertTrue(middleware._is_guest_candidate_path("/ai/chat/"))
        self.assertFalse(middleware._is_guest_candidate_path("/ai/admin"))
        self.assertFalse(middleware._is_guest_candidate_path("/ai/admin/"))
        self.assertFalse(middleware._is_guest_candidate_path("/ai/admin/login/"))
        self.assertFalse(middleware._is_guest_candidate_path("/health"))
        self.assertFalse(middleware._is_guest_candidate_path("/"))

    def test_should_create_guest_requires_get_html(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        factory = RequestFactory()
        self.assertTrue(
            middleware._should_create_guest(factory.get("/ai/", HTTP_ACCEPT="text/html"))
        )
        self.assertTrue(
            middleware._should_create_guest(
                factory.get("/ai/", HTTP_ACCEPT="TEXT/HTML, application/xhtml+xml")
            )
        )
        self.assertFalse(
            middleware._should_create_guest(factory.get("/ai/", HTTP_ACCEPT="application/json"))
        )
        self.assertFalse(middleware._should_create_guest(factory.get("/ai/")))
        self.assertFalse(
            middleware._should_create_guest(factory.post("/ai/", HTTP_ACCEPT="text/html"))
        )

    def test_cache_key_helpers_hash_dlsid(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        digest = hashlib.sha256(b"secret-dlsid").hexdigest()
        self.assertEqual(middleware._cache_digest("secret-dlsid"), digest)
        self.assertEqual(middleware._cache_digest(None), hashlib.sha256(b"").hexdigest())
        self.assertEqual(middleware._user_cache_key("secret-dlsid"), f"ai_auth_user:{digest}")
        self.assertEqual(middleware._refresh_lock_key("secret-dlsid"), f"ai_auth_refresh:{digest}")
        self.assertEqual(middleware._invalid_cache_key("secret-dlsid"), f"ai_auth_invalid:{digest}")
        # Сырой DLSID не попадает в ключи.
        self.assertNotIn("secret-dlsid", middleware._user_cache_key("secret-dlsid"))

    def test_get_cached_user_info_edge_cases(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertIsNone(middleware._get_cached_user_info(SimpleNamespace(), "sid"))

        req = SimpleNamespace(session=_FakeSession(external_session_id="other",
                                                    external_user_info={"userId": "1"}))
        self.assertIsNone(middleware._get_cached_user_info(req, "sid"))

        req = SimpleNamespace(session=_FakeSession(external_session_id="sid",
                                                    external_user_info="not-a-dict"))
        self.assertIsNone(middleware._get_cached_user_info(req, "sid"))

        req = SimpleNamespace(session=_FakeSession(external_session_id="sid",
                                                    external_user_info={}))
        self.assertIsNone(middleware._get_cached_user_info(req, "sid"))

        req = SimpleNamespace(session=_FakeSession(external_session_id="sid",
                                                    external_user_info={"userId": "1"}))
        self.assertEqual(middleware._get_cached_user_info(req, "sid"), {"userId": "1"})

    def test_session_provision_is_fresh_branches(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        info = {"userId": 42}
        authed = SimpleNamespace(is_authenticated=True, pk=7)

        self.assertFalse(middleware._session_provision_is_fresh(SimpleNamespace(), info))

        req = SimpleNamespace(session=_FakeSession(), user=None)
        self.assertFalse(middleware._session_provision_is_fresh(req, info))

        req = SimpleNamespace(session=_FakeSession(), user=SimpleNamespace(is_authenticated=False, pk=7))
        self.assertFalse(middleware._session_provision_is_fresh(req, info))

        req = SimpleNamespace(session=_FakeSession(), user=SimpleNamespace(is_authenticated=True, pk=None))
        self.assertFalse(middleware._session_provision_is_fresh(req, info))

        for bad_info in ({}, {"userId": ""}, {"userId": None}, {"userId": "None"}, None):
            req = SimpleNamespace(session=_FakeSession(), user=authed)
            self.assertFalse(middleware._session_provision_is_fresh(req, bad_info))

        req = SimpleNamespace(session=_FakeSession(), user=authed)
        self.assertFalse(middleware._session_provision_is_fresh(req, info))

        req = SimpleNamespace(
            session=_FakeSession(ai_provisioned_external_id="42", ai_provisioned_user_pk=7),
            user=authed,
        )
        self.assertTrue(middleware._session_provision_is_fresh(req, info))

        req = SimpleNamespace(
            session=_FakeSession(ai_provisioned_external_id="42", ai_provisioned_user_pk=8),
            user=authed,
        )
        self.assertFalse(middleware._session_provision_is_fresh(req, info))

    def test_attach_cached_user_info_variants(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        req = SimpleNamespace()
        middleware._attach_cached_user_info(req)
        self.assertFalse(hasattr(req, "user_info"))

        req = SimpleNamespace(session=_FakeSession(external_user_info="bad"))
        middleware._attach_cached_user_info(req)
        self.assertFalse(hasattr(req, "user_info"))

        req = SimpleNamespace(session=_FakeSession(external_user_info={"userId": "5"}))
        middleware._attach_cached_user_info(req)
        self.assertEqual(req.user_info, {"userId": "5"})

    def test_cached_fetched_at_variants(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(middleware._cached_fetched_at(SimpleNamespace()), 0.0)
        self.assertEqual(
            middleware._cached_fetched_at(SimpleNamespace(session=_FakeSession())), 0.0
        )
        self.assertEqual(
            middleware._cached_fetched_at(
                SimpleNamespace(session=_FakeSession(external_user_info_fetched_at="oops"))
            ),
            0.0,
        )
        self.assertEqual(
            middleware._cached_fetched_at(
                SimpleNamespace(session=_FakeSession(external_user_info_fetched_at=None))
            ),
            0.0,
        )
        self.assertEqual(
            middleware._cached_fetched_at(
                SimpleNamespace(session=_FakeSession(external_user_info_fetched_at="12.5"))
            ),
            12.5,
        )

    def test_store_cached_user_info_sets_modified_only_on_change(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        middleware._store_cached_user_info(SimpleNamespace(), "sid", {"userId": "1"})

        session = _FakeSession()
        req = SimpleNamespace(session=session)
        middleware._store_cached_user_info(req, "sid", {"userId": "1"}, fetched_at=100)
        self.assertTrue(session.modified)
        self.assertEqual(session["external_session_id"], "sid")
        self.assertEqual(session["external_user_info"], {"userId": "1"})
        self.assertEqual(session["external_user_info_fetched_at"], 100.0)

        session.modified = False
        middleware._store_cached_user_info(req, "sid", {"userId": "1"}, fetched_at=100)
        self.assertFalse(session.modified)

        session.modified = False
        middleware._store_cached_user_info(req, "sid", {"userId": "2"}, fetched_at=100)
        self.assertTrue(session.modified)

    def test_cache_external_user_info_swallows_cache_errors(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.logger") as logger_mock, \
                patch("ai.auth.middleware.cache.set", side_effect=RuntimeError("boom")):
            middleware._cache_external_user_info("sid", {"userId": "1"})
        logger_mock.warning.assert_called_once()

    def test_load_external_user_info_edge_cases(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        key = middleware._user_cache_key("sid")

        cache.set(key, "not-a-dict")
        self.assertEqual(middleware._load_external_user_info("sid"), (None, 0.0))

        cache.set(key, {"user_info": "bad", "fetched_at": 1})
        self.assertEqual(middleware._load_external_user_info("sid"), (None, 0.0))

        cache.set(key, {"user_info": {}, "fetched_at": 1})
        self.assertEqual(middleware._load_external_user_info("sid"), (None, 0.0))

        cache.set(key, {"user_info": {"userId": "1"}, "fetched_at": "bad"})
        self.assertEqual(middleware._load_external_user_info("sid"), ({"userId": "1"}, 0.0))

        cache.set(key, {"user_info": {"userId": "1"}, "fetched_at": "5.5"})
        self.assertEqual(middleware._load_external_user_info("sid"), ({"userId": "1"}, 5.5))

        with patch("ai.auth.middleware.cache.get", side_effect=RuntimeError("down")), \
                patch("ai.auth.middleware.logger") as logger_mock:
            self.assertEqual(middleware._load_external_user_info("sid"), (None, 0.0))
        logger_mock.warning.assert_called_once()

    def test_read_cached_user_info_prefers_newer_l2_and_syncs_session(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        session = _FakeSession(
            external_session_id="sid",
            external_user_info={"userId": "old"},
            external_user_info_fetched_at=100.0,
        )
        middleware._cache_external_user_info("sid", {"userId": "new"}, fetched_at=200.0)
        info, at = middleware._read_cached_user_info(SimpleNamespace(session=session), "sid")
        self.assertEqual(info, {"userId": "new"})
        self.assertEqual(at, 200.0)
        self.assertEqual(session["external_user_info"], {"userId": "new"})
        self.assertEqual(session["external_user_info_fetched_at"], 200.0)

    def test_read_cached_user_info_prefers_newer_session(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        session = _FakeSession(
            external_session_id="sid",
            external_user_info={"userId": "session"},
            external_user_info_fetched_at=300.0,
        )
        middleware._cache_external_user_info("sid", {"userId": "l2"}, fetched_at=100.0)
        info, at = middleware._read_cached_user_info(SimpleNamespace(session=session), "sid")
        self.assertEqual(info, {"userId": "session"})
        self.assertEqual(at, 300.0)

    def test_read_cached_user_info_l2_only_populates_session(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        session = _FakeSession()
        middleware._cache_external_user_info("sid", {"userId": "l2"}, fetched_at=50.0)
        info, at = middleware._read_cached_user_info(SimpleNamespace(session=session), "sid")
        self.assertEqual(info, {"userId": "l2"})
        self.assertEqual(at, 50.0)
        self.assertEqual(session["external_session_id"], "sid")
        self.assertEqual(session["external_user_info"], {"userId": "l2"})

    def test_read_cached_user_info_without_session(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(
            middleware._read_cached_user_info(SimpleNamespace(), "sid"), (None, 0.0)
        )

    def test_is_marked_invalid_handles_cache_error(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        self.assertFalse(middleware._is_marked_invalid("sid"))
        cache.set(middleware._invalid_cache_key("sid"), 1)
        self.assertTrue(middleware._is_marked_invalid("sid"))
        with patch("ai.auth.middleware.cache.get", side_effect=RuntimeError("down")):
            self.assertFalse(middleware._is_marked_invalid("sid"))

    def test_schedule_refresh_ignores_empty_session_id(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.cache.add") as add_mock:
            middleware._schedule_user_info_refresh("")
        add_mock.assert_not_called()

    def test_schedule_refresh_skips_when_lock_taken(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.cache.add", return_value=False), \
                patch("ai.auth.middleware.threading.Thread") as thread_cls:
            middleware._schedule_user_info_refresh("sid")
        thread_cls.assert_not_called()

    def test_schedule_refresh_starts_daemon_thread(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.cache.add", return_value=True), \
                patch("ai.auth.middleware.threading.Thread") as thread_cls:
            middleware._schedule_user_info_refresh("sid")
        thread_cls.assert_called_once()
        args, kwargs = thread_cls.call_args
        self.assertEqual(kwargs["name"], "ai-auth-refresh")
        self.assertTrue(kwargs["daemon"])
        self.assertEqual(kwargs["args"], ("sid", middleware._refresh_lock_key("sid")))
        thread_cls.return_value.start.assert_called_once()

    def test_schedule_refresh_deletes_lock_on_schedule_failure(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        lock_key = middleware._refresh_lock_key("sid")
        with patch("ai.auth.middleware.cache.add", return_value=True), \
                patch("ai.auth.middleware.threading.Thread", side_effect=RuntimeError("no thread")), \
                patch("ai.auth.middleware.cache.delete") as delete_mock, \
                patch("ai.auth.middleware.logger") as logger_mock:
            middleware._schedule_user_info_refresh("sid")
        delete_mock.assert_called_once_with(lock_key)
        logger_mock.warning.assert_called_once()

    def test_schedule_refresh_swallows_delete_failure(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.cache.add", side_effect=RuntimeError("cache down")), \
                patch("ai.auth.middleware.cache.delete", side_effect=RuntimeError("also down")), \
                patch("ai.auth.middleware.logger"):
            middleware._schedule_user_info_refresh("sid")

    def test_refresh_user_info_clears_tombstone_on_success(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        cache.set(middleware._invalid_cache_key("sid"), 1)
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "42"},
        ):
            middleware._refresh_user_info("sid", "lock-key")
        self.assertIsNone(cache.get(middleware._invalid_cache_key("sid")))
        cached, _ = middleware._load_external_user_info("sid")
        self.assertEqual(cached, {"userId": "42"})
        self.assertIsNone(cache.get("lock-key"))

    def test_refresh_user_info_ignores_empty_result(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch("ai.auth.middleware.fetch_external_user_info", return_value={}), \
                patch("ai.auth.middleware.cache.delete") as delete_mock:
            middleware._refresh_user_info("sid", "lock-key")
        cached, _ = middleware._load_external_user_info("sid")
        self.assertIsNone(cached)
        delete_mock.assert_called_with("lock-key")

    def test_refresh_user_info_misconfigured_logs_and_cleans_lock(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthMisconfigured("bad url"),
        ), patch("ai.auth.middleware.logger") as logger_mock, \
                patch("ai.auth.middleware.cache.delete") as delete_mock:
            middleware._refresh_user_info("sid", "lock-key")
        logger_mock.error.assert_called_once()
        delete_mock.assert_called_with("lock-key")

    def test_refresh_user_info_generic_exception_logs(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=RuntimeError("unexpected"),
        ), patch("ai.auth.middleware.logger") as logger_mock:
            middleware._refresh_user_info("sid", "lock-key")
        logger_mock.exception.assert_called_once()

    def test_refresh_user_info_unavailable_logs_warning(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("down"),
        ), patch("ai.auth.middleware.logger") as logger_mock:
            middleware._refresh_user_info("sid", "lock-key")
        logger_mock.warning.assert_called_once()

    def test_refresh_user_info_tombstone_set_failure_and_cleanup_failures_swallowed(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ), patch("ai.auth.middleware.cache.set", side_effect=RuntimeError("set down")), \
                patch("ai.auth.middleware.cache.delete", side_effect=RuntimeError("del down")), \
                patch("ai.auth.middleware.close_old_connections", side_effect=RuntimeError("db")):
            middleware._refresh_user_info("sid", "lock-key")

    def test_redirect_or_optional_branches(self):
        middleware = ExternalAuthMiddleware(lambda r: HttpResponse("ok"))
        factory = RequestFactory()
        optional = middleware._redirect_or_optional(factory.get("/ai/admin/login/"), "/ai/admin/login")
        self.assertEqual(optional.status_code, 200)
        regular = middleware._redirect_or_optional(factory.get("/ai/chat/"), "/ai/chat")
        self.assertEqual(regular.status_code, 302)
        self.assertEqual(regular["Location"], "https://dl.gsu.by")


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
class CsrfSessionFallbackMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @staticmethod
    def _request(cookies=None, session=None, with_session=True):
        request = SimpleNamespace(COOKIES=cookies or {})
        if with_session:
            request.session = session if session is not None else _FakeSession()
        return request

    def test_disabled_use_sessions_does_not_touch_session(self):
        with override_settings(CSRF_USE_SESSIONS=False, CSRF_COOKIE_NAME="csrftoken"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({"csrftoken": "tok"})
        response = middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(csrf.CSRF_SESSION_KEY, request.session)
        self.assertFalse(request.session.modified)

    def test_primary_cookie_restored_into_session(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="csrftoken"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({"csrftoken": "tok-primary"})
        middleware(request)
        self.assertEqual(request.session[csrf.CSRF_SESSION_KEY], "tok-primary")
        self.assertTrue(request.session.modified)

    def test_fallback_cookie_used_when_primary_name_custom(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="custom_csrf"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(middleware.fallback_cookie_names, ["csrftoken"])
        request = self._request({"csrftoken": "tok-fallback"})
        middleware(request)
        self.assertEqual(request.session[csrf.CSRF_SESSION_KEY], "tok-fallback")
        self.assertTrue(request.session.modified)

    def test_primary_cookie_preferred_over_fallback(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="custom_csrf"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({"custom_csrf": "tok-primary", "csrftoken": "tok-fallback"})
        middleware(request)
        self.assertEqual(request.session[csrf.CSRF_SESSION_KEY], "tok-primary")

    def test_existing_session_token_is_not_overwritten(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="csrftoken"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        session = _FakeSession({csrf.CSRF_SESSION_KEY: "existing"})
        request = self._request({"csrftoken": "new"}, session=session)
        middleware(request)
        self.assertEqual(session[csrf.CSRF_SESSION_KEY], "existing")
        self.assertFalse(session.modified)

    def test_request_without_session_passes_through(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="csrftoken"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({"csrftoken": "tok"}, with_session=False)
        response = middleware(request)
        self.assertEqual(response.status_code, 200)

    def test_no_cookies_does_nothing(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="custom_csrf"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({})
        middleware(request)
        self.assertNotIn(csrf.CSRF_SESSION_KEY, request.session)
        self.assertFalse(request.session.modified)

    def test_empty_cookie_value_ignored(self):
        with override_settings(CSRF_USE_SESSIONS=True, CSRF_COOKIE_NAME="csrftoken"):
            middleware = CsrfSessionFallbackMiddleware(lambda r: HttpResponse("ok"))
        request = self._request({"csrftoken": ""})
        middleware(request)
        self.assertNotIn(csrf.CSRF_SESSION_KEY, request.session)


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
class ExternalAuthMiddlewareFlowExtrasTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.user_model = get_user_model()
        env = patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("EXTERNAL_AUTH_REDIRECT_URL", None)

    def _add_session(self, request):
        SessionMiddleware(lambda req: None).process_request(request)

    def _req(self, path="/ai/chat/", accept="text/html", method="get", **extra):
        if method == "post":
            request = self.factory.post(path, HTTP_ACCEPT=accept, **extra)
        else:
            request = self.factory.get(path, HTTP_ACCEPT=accept, **extra)
        self._add_session(request)
        request.user = AnonymousUser()
        return request

    def _make_user(self, username="u1", ext_id="42", **account_extra):
        user = self.user_model.objects.create_user(username=username, password="x")
        ExternalDLAccount.objects.create(user=user, external_user_id=ext_id, **account_extra)
        return user

    def test_skipped_path_returns_response_without_auth(self):
        request = self.factory.get("/ai/assets/app.js")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_custom_env_skip_path_and_custom_cookie(self):
        with patch.dict(os.environ, {
            "EXTERNAL_AUTH_SKIP_PATHS": "/custom",
            "EXTERNAL_SESSION_COOKIE_NAME": "MYDLSID",
        }):
            middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.assertEqual(middleware.session_cookie_name, "MYDLSID")
        # Custom skip path bypasses auth entirely.
        skipped = self.factory.get("/custom/endpoint")
        self.assertEqual(middleware(skipped).status_code, 200)

        user = self._make_user()
        request = self._req()
        request.user = user
        request.COOKIES["MYDLSID"] = "sid-custom"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"},
        ) as fetch_mock, patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = middleware(request)
        self.assertEqual(response.status_code, 200)
        fetch_mock.assert_called_once_with("sid-custom", api_url=middleware.api_url)

    def test_custom_redirect_url_used(self):
        with patch.dict(os.environ, {"EXTERNAL_AUTH_REDIRECT_URL": "https://login.example/"}):
            middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        request = self.factory.get("/other/path")
        response = middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://login.example/")

    def test_empty_redirect_url_falls_back_to_dl_default(self):
        with patch.dict(os.environ, {"EXTERNAL_AUTH_REDIRECT_URL": ""}):
            middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        self.assertEqual(middleware.redirect_url, "https://dl.gsu.by")

    def test_missing_dlsid_optional_admin_path_continues(self):
        request = self._req("/ai/admin/login/")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_missing_dlsid_guest_enabled_non_candidate_path_redirects(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/other/path")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_missing_dlsid_guest_enabled_admin_path_continues(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/ai/admin/")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_missing_dlsid_guest_enabled_non_html_post_redirects(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/ai/chat/", method="post")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_guest_disabled_with_authenticated_non_guest_redirects(self):
        user = self.user_model.objects.create_user(username="dl-user", password="x")
        request = self._req()
        request.user = user
        response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_guest_restored_from_session_without_cookie(self):
        from ai.models import AIAppSettings
        from ai.services.guest_access import GUEST_SESSION_KEY
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        first = self._req()
        first_response = self.middleware(first)
        token = first_response.cookies["ai_guest_token"].value
        profile = GuestAccessAccount.objects.select_related("user").get()

        second = self._req()
        second.user = profile.user
        second.session[GUEST_SESSION_KEY] = profile.user_id
        response = self.middleware(second)
        self.assertEqual(response.status_code, 200)
        # Токен не перевыставляется: гость восстановлен по сессии, не по cookie.
        self.assertNotIn("ai_guest_token", response.cookies)
        self.assertEqual(GuestAccessAccount.objects.count(), 1)
        self.assertTrue(token)

    def test_guest_profile_with_inactive_user_is_rejected(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        first = self._req()
        first_response = self.middleware(first)
        token = first_response.cookies["ai_guest_token"].value
        profile = GuestAccessAccount.objects.select_related("user").get()
        # Пользователь деактивирован в обход block_guest (blocked_at=None).
        self.user_model.objects.filter(pk=profile.user_id).update(is_active=False)

        second = self._req(HTTP_COOKIE=f"ai_guest_token={token}")
        response = self.middleware(second)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(second.user.is_authenticated)

    def test_ignored_dlsid_not_used_when_guest_disabled(self):
        from ai.services.guest_access import remember_ignored_dlsid
        request = self._req()
        request.COOKIES["DLSID"] = "stale-dlsid"
        remember_ignored_dlsid(request, "stale-dlsid")
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("still invalid"),
        ) as fetch_mock:
            response = self.middleware(request)
        fetch_mock.assert_called_once()
        self.assertEqual(response.status_code, 302)

    def test_ignored_dlsid_on_admin_path_bypasses_guest_branch(self):
        from ai.models import AIAppSettings
        from ai.services.guest_access import remember_ignored_dlsid
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/ai/admin/")
        request.COOKIES["DLSID"] = "stale-dlsid"
        remember_ignored_dlsid(request, "stale-dlsid")
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("invalid"),
        ) as fetch_mock:
            response = self.middleware(request)
        fetch_mock.assert_called_once()
        # Optional admin path продолжает без гостя.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_dlsid_is_url_decoded(self):
        user = self._make_user()
        request = self._req()
        request.user = user
        request.COOKIES["DLSID"] = "session%2D123"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"},
        ) as fetch_mock, patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        fetch_mock.assert_called_once_with("session-123", api_url=self.middleware.api_url)
        self.assertEqual(request.session["external_session_id"], "session-123")
        self.assertEqual(
            cache.get(self.middleware._user_cache_key("session-123"))["user_info"]["userId"],
            "42",
        )

    def test_cache_miss_fetches_and_populates_l1_l2(self):
        user = self._make_user()
        request = self._req()
        request.user = user
        request.COOKIES["DLSID"] = "sid-1"
        info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        cache.set(self.middleware._invalid_cache_key("sid-1"), 1)
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.session["external_session_id"], "sid-1")
        self.assertEqual(request.session["external_user_info"], info)
        self.assertGreater(request.session["external_user_info_fetched_at"], 0)
        cached, fetched_at = self.middleware._load_external_user_info("sid-1")
        self.assertEqual(cached, info)
        self.assertGreater(fetched_at, 0)
        # Успешный fetch снимает tombstone.
        self.assertIsNone(cache.get(self.middleware._invalid_cache_key("sid-1")))

    def test_tombstone_forces_blocking_fetch_ignoring_cache(self):
        user = self._make_user()
        request = self._req()
        request.user = user
        request.COOKIES["DLSID"] = "sid-tomb"
        request.session["external_session_id"] = "sid-tomb"
        request.session["external_user_info"] = {"userId": "42"}
        request.session["external_user_info_fetched_at"] = time.time()
        cache.set(self.middleware._invalid_cache_key("sid-tomb"), 1)

        new_info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=new_info
        ) as fetch_mock, patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        fetch_mock.assert_called_once()
        self.assertEqual(request.user_info, new_info)
        self.assertIsNone(cache.get(self.middleware._invalid_cache_key("sid-tomb")))

    def test_tombstone_and_unauthorized_keeps_tombstone(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-tomb2"
        cache.set(self.middleware._invalid_cache_key("sid-tomb2"), 1)
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(cache.get(self.middleware._invalid_cache_key("sid-tomb2")))

    def test_zero_cache_ttl_schedules_refresh_even_for_fresh_cache(self):
        with patch.dict(os.environ, {"AI_AUTH_CACHE_TTL": "0"}):
            middleware = ExternalAuthMiddleware(lambda req: HttpResponse("ok"))
        user = self._make_user()
        request = self._req()
        request.COOKIES["DLSID"] = "sid-zero"
        request.session["external_session_id"] = "sid-zero"
        request.session["external_user_info"] = {"userId": "42"}
        request.session["external_user_info_fetched_at"] = time.time()
        request.session["ai_provisioned_external_id"] = "42"
        request.session["ai_provisioned_user_pk"] = user.pk
        request.user = user
        with patch.object(middleware, "_schedule_user_info_refresh") as schedule_mock, \
                patch("ai.auth.middleware.fetch_external_user_info") as fetch_mock:
            response = middleware(request)
        self.assertEqual(response.status_code, 200)
        fetch_mock.assert_not_called()
        schedule_mock.assert_called_once_with("sid-zero")

    def test_empty_user_id_in_fetched_payload_is_unauthorized(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-empty"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "   ", "login": "anon"},
        ), patch("ai.auth.middleware.get_or_create_user_from_external") as provision_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        provision_mock.assert_not_called()
        self.assertTrue(cache.get(self.middleware._invalid_cache_key("sid-empty")))

    def test_unauthorized_deletes_l2_cache_and_sets_tombstone(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-unauth"
        self.middleware._cache_external_user_info("sid-unauth", {"userId": "42"})
        # Tombstone заставляет пойти блокирующим путём мимо L2-кэша.
        cache.set(self.middleware._invalid_cache_key("sid-unauth"), 1)
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        cached, _ = self.middleware._load_external_user_info("sid-unauth")
        self.assertIsNone(cached)
        self.assertTrue(cache.get(self.middleware._invalid_cache_key("sid-unauth")))

    def test_unauthorized_authenticated_user_logged_out_when_guest_disabled(self):
        user = self.user_model.objects.create_user(username="dl-auth", password="x")
        request = self._req()
        request.user = user
        request.session[SESSION_KEY] = str(user.pk)
        request.COOKIES["DLSID"] = "sid-old"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, request.session)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_unauthorized_logs_out_non_guest_and_creates_guest(self):
        from ai.models import AIAppSettings
        from ai.services.guest_access import dlsid_is_ignored, is_guest_request
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        user = self.user_model.objects.create_user(username="dl-auth2", password="x")
        request = self._req()
        request.user = user
        request.session[SESSION_KEY] = str(user.pk)
        request.COOKIES["DLSID"] = "sid-stale"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        profile = GuestAccessAccount.objects.select_related("user").get()
        self.assertEqual(request.user.pk, profile.user_id)
        self.assertNotEqual(request.user.pk, user.pk)
        self.assertTrue(is_guest_request(request))
        self.assertTrue(dlsid_is_ignored(request, "sid-stale"))

    def test_unauthorized_existing_guest_keeps_guest_and_remembers_ignored(self):
        from ai.models import AIAppSettings
        from ai.services.guest_access import (
            GUEST_SESSION_KEY,
            dlsid_is_ignored,
            is_guest_request,
        )
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        first = self._req()
        self.middleware(first)
        profile = GuestAccessAccount.objects.select_related("user").get()

        second = self._req()
        second.user = profile.user
        second.session[GUEST_SESSION_KEY] = profile.user_id
        second.session[SESSION_KEY] = str(profile.user_id)
        second.COOKIES["DLSID"] = "sid-stale-guest"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(second.user.pk, profile.user_id)
        self.assertTrue(is_guest_request(second))
        self.assertTrue(dlsid_is_ignored(second, "sid-stale-guest"))
        self.assertEqual(GuestAccessAccount.objects.count(), 1)

    def test_unauthorized_admin_path_optional_not_guest(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/ai/admin/")
        request.COOKIES["DLSID"] = "sid-stale-admin"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_unauthorized_outside_ai_path_redirects(self):
        from ai.models import AIAppSettings
        AIAppSettings.objects.update_or_create(pk=1, defaults={"guest_access_enabled": True})
        request = self._req("/elsewhere/")
        request.COOKIES["DLSID"] = "sid-stale-outside"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnauthorized("revoked"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GuestAccessAccount.objects.count(), 0)

    def test_misconfigured_returns_500_for_regular_path(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-misconfig"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthMisconfigured("bad url"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content), {"error": "Authentication service misconfigured"})

    def test_misconfigured_optional_admin_path_continues(self):
        request = self._req("/ai/admin/login/")
        request.COOKIES["DLSID"] = "sid-misconfig"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthMisconfigured("bad url"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)

    @override_settings(DEBUG=True)
    def test_misconfigured_dev_bypass_fallback(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-misconfig"
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}), patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthMisconfigured("bad url"),
        ), patch.object(
            self.middleware, "_process_dev_bypass", return_value=HttpResponse("bypass")
        ) as bypass_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"bypass")
        bypass_mock.assert_called_once()

    def test_unavailable_ignores_stale_cache_when_tombstoned(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-stale-tomb"
        stale_info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        self.middleware._cache_external_user_info("sid-stale-tomb", stale_info)
        cache.set(self.middleware._invalid_cache_key("sid-stale-tomb"), 1)
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("down"),
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
        ) as provision:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 503)
        provision.assert_not_called()

    def test_unavailable_uses_stale_cache(self):
        user = self._make_user()
        request = self._req()
        request.user = user
        request.COOKIES["DLSID"] = "sid-stale-down"
        stale_info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        self.middleware._cache_external_user_info("sid-stale-down", stale_info)
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("down"),
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user_info, stale_info)
        self.assertEqual(request.user, user)

    @override_settings(DEBUG=True)
    def test_unavailable_dev_bypass_fallback(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-down-bypass"
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}), patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("down"),
        ), patch.object(
            self.middleware, "_process_dev_bypass", return_value=HttpResponse("bypass")
        ) as bypass_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        bypass_mock.assert_called_once()

    def test_unavailable_optional_admin_path_continues(self):
        request = self._req("/ai/admin/login/")
        request.COOKIES["DLSID"] = "sid-down-optional"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            side_effect=ExternalAuthUnavailable("down"),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)

    def test_provisioning_failure_returns_500_json(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-provision-fail"
        with patch(
            "ai.auth.middleware.fetch_external_user_info",
            return_value={"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"},
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            side_effect=RuntimeError("db exploded"),
        ), patch("ai.auth.middleware.logger") as logger_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content), {"error": "User provisioning failed"})
        logger_mock.exception.assert_called_once()

    def test_provision_returning_none_continues_without_user(self):
        request = self._req()
        request.COOKIES["DLSID"] = "sid-provision-none"
        info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(None, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user_info, info)
        self.assertFalse(hasattr(request, "_ai_provisioned_user"))

    def test_provision_same_authenticated_user_skips_login_and_rotate(self):
        user = self._make_user()
        request = self._req()
        request.user = user
        request.session[SESSION_KEY] = str(user.pk)
        request.COOKIES["DLSID"] = "sid-same-user"
        info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ) as provision_mock, patch("ai.auth.middleware.login") as login_mock, \
                patch("ai.auth.middleware.csrf.rotate_token") as rotate_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        provision_mock.assert_called_once()
        login_mock.assert_not_called()
        rotate_mock.assert_not_called()
        self.assertNotIn("admin_fresh_auth", request.session)
        self.assertEqual(request.session["ai_provisioned_external_id"], "42")
        self.assertEqual(request.session["ai_provisioned_user_pk"], user.pk)
        self.assertEqual(request._ai_provisioned_user, user)

    def test_provision_different_user_rebinds_and_rotates_csrf(self):
        old_user = self.user_model.objects.create_user(username="old-u", password="x")
        new_user = self._make_user(username="new-u", ext_id="77")
        request = self._req()
        request.user = old_user
        request.session[SESSION_KEY] = str(old_user.pk)
        request.COOKIES["DLSID"] = "sid-new-user"
        info = {"userId": "77", "login": "new-u", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(new_user, False),
        ), patch("ai.auth.middleware.csrf.rotate_token") as rotate_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user.pk, new_user.pk)
        self.assertTrue(request.session["admin_fresh_auth"])
        rotate_mock.assert_called_once_with(request)

    def test_provision_created_logs_new_user(self):
        user = self._make_user(username="fresh-log", ext_id="88")
        request = self._req()
        request.user = user
        request.COOKIES["DLSID"] = "sid-created"
        info = {"userId": "88", "login": "fresh-log", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, True),
        ), patch("ai.auth.middleware.logger") as logger_mock:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        logger_mock.info.assert_called_once()
        self.assertIn("New user provisioned", logger_mock.info.call_args.args[0])

    def test_provision_clears_guest_session_markers(self):
        from ai.services.guest_access import (
            GUEST_IGNORED_DLSID_SESSION_KEY,
            GUEST_LAST_SEEN_SESSION_KEY,
            GUEST_SESSION_KEY,
        )
        user = self._make_user()
        request = self._req()
        request.user = user
        request.session[GUEST_SESSION_KEY] = 123
        request.session[GUEST_LAST_SEEN_SESSION_KEY] = 456
        request.session[GUEST_IGNORED_DLSID_SESSION_KEY] = "deadbeef"
        request.COOKIES["DLSID"] = "sid-from-guest"
        info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(GUEST_SESSION_KEY, request.session)
        self.assertNotIn(GUEST_LAST_SEEN_SESSION_KEY, request.session)
        self.assertNotIn(GUEST_IGNORED_DLSID_SESSION_KEY, request.session)

    def test_provision_without_session_attr_does_not_crash_for_none_user(self):
        request = self.factory.get("/ai/chat/")
        request.COOKIES["DLSID"] = "sid-no-session"
        info = {"userId": "42", "login": "u1", "firstName": "A", "lastName": "B"}
        with patch(
            "ai.auth.middleware.fetch_external_user_info", return_value=info
        ), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(None, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)

    @override_settings(DEBUG=True)
    def test_dev_bypass_existing_superuser_with_password_no_promote(self):
        superuser = self.user_model.objects.create_superuser(
            username="dev_admin", password="usable-pass"
        )
        ExternalDLAccount.objects.create(user=superuser, external_user_id="999999")
        request = self._req()
        request.user = AnonymousUser()
        with patch.dict(os.environ, {
            "AI_DEV_AUTH_BYPASS": "1",
            "AI_DEV_AUTH_LOGIN": "dev_admin",
            "AI_DEV_AUTH_USERID": "999999",
        }), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(superuser, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request._ai_provisioned_user.pk, superuser.pk)
        superuser.refresh_from_db()
        self.assertTrue(superuser.is_superuser)
        self.assertTrue(superuser.is_staff)
        self.assertTrue(superuser.check_password("usable-pass"))

    @override_settings(DEBUG=True)
    def test_dev_bypass_with_none_user(self):
        request = self._req()
        request.user = AnonymousUser()
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(None, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user_info["userId"], "999999")

    @override_settings(DEBUG=True)
    def test_dev_bypass_sets_password_for_unusable_existing_user(self):
        user = self.user_model.objects.create_user(username="dev_nopass")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        ExternalDLAccount.objects.create(user=user, external_user_id="999999")
        request = self._req()
        request.user = AnonymousUser()
        with patch.dict(os.environ, {
            "AI_DEV_AUTH_BYPASS": "1",
            "AI_DEV_AUTH_LOGIN": "dev_nopass",
            "AI_DEV_AUTH_USERID": "999999",
            "AI_DEV_AUTH_PASSWORD": "bypass-secret",
        }), patch(
            "ai.auth.middleware.get_or_create_user_from_external",
            return_value=(user, False),
        ):
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.check_password("bypass-secret"))
