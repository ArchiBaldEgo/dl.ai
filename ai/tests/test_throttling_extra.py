"""Дополнительные тесты ai/core/throttling.py (_extra)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from ai.core import throttling
from ai.core.throttling import (
    DEFAULT_HTTP_LIMIT,
    DEFAULT_POLL_LIMIT,
    DEFAULT_WINDOW,
    DEFAULT_WS_LIMIT,
    RATE_LIMIT_MESSAGE,
    RateLimitMiddleware,
    RateLimiter,
    _get_limits,
    _identity_key,
    _is_ajax_request,
    _is_poll_request,
    _rate_limit_response,
    get_request_user_id,
    rate_limited,
)


class ThrottlingHelpersTests(SimpleTestCase):
    def test_poll_request_paths_and_methods(self):
        rf = RequestFactory()
        self.assertTrue(_is_poll_request(rf.get("/ai/admin/arm/models/state/")))
        self.assertFalse(_is_poll_request(rf.post("/ai/admin/arm/models/state/")))
        self.assertTrue(_is_poll_request(rf.post("/ai/api/get-solution-result/")))
        self.assertFalse(_is_poll_request(rf.get("/ai/api/get-solution-result/")))
        self.assertFalse(_is_poll_request(rf.post("/ai/api/send-solution/")))

    def test_get_limits_defaults_and_overrides(self):
        with patch("ai.core.throttling.settings", SimpleNamespace()):
            self.assertEqual(
                _get_limits(),
                (DEFAULT_WS_LIMIT, DEFAULT_HTTP_LIMIT, DEFAULT_WINDOW),
            )
        with patch(
            "ai.core.throttling.settings",
            SimpleNamespace(
                AI_WS_RATE_LIMIT=5,
                AI_HTTP_RATE_LIMIT=6,
                AI_RATE_LIMIT_WINDOW=7,
            ),
        ):
            self.assertEqual(_get_limits(), (5, 6, 7))

    def test_lazy_limit_properties_and_overrides(self):
        with patch(
            "ai.core.throttling.settings",
            SimpleNamespace(
                AI_WS_RATE_LIMIT=11,
                AI_HTTP_RATE_LIMIT=22,
                AI_RATE_LIMIT_WINDOW=33,
            ),
        ):
            limiter = RateLimiter()
            self.assertEqual(limiter.ws_limit, 11)
            self.assertEqual(limiter.http_limit, 22)
            self.assertEqual(limiter.window_seconds, 33)
            # Значение закэшировано в экземпляре.
            self.assertEqual(limiter.ws_limit, 11)
            self.assertEqual(limiter.poll_limit, DEFAULT_POLL_LIMIT)

        with override_settings(AI_HTTP_POLL_RATE_LIMIT=44):
            self.assertEqual(RateLimiter().poll_limit, 44)

        explicit = RateLimiter(ws_limit=1, http_limit=2,
                               window_seconds=3, poll_limit=4)
        self.assertEqual(
            (explicit.ws_limit, explicit.http_limit,
             explicit.window_seconds, explicit.poll_limit),
            (1, 2, 3, 4),
        )

    def test_identity_key_format(self):
        self.assertEqual(_identity_key("http", "42"), "ai:ratelimit:http:42")

    def test_check_empty_user_short_circuits(self):
        limiter = RateLimiter(ws_limit=1, http_limit=1, window_seconds=60)
        with patch("ai.core.throttling.cache") as cache_mock:
            self.assertTrue(limiter._check("http", "", 1))
        cache_mock.incr.assert_not_called()
        cache_mock.add.assert_not_called()

    def test_check_first_request_sets_ttl_and_limit_zero_blocks(self):
        limiter = RateLimiter(window_seconds=60)
        with patch("ai.core.throttling.cache") as cache_mock:
            cache_mock.incr.return_value = 1
            self.assertTrue(limiter._check("http", "u1", 10))
            cache_mock.incr.assert_called_once_with("ai:ratelimit:http:u1")
            cache_mock.set.assert_called_once_with(
                "ai:ratelimit:http:u1", 1, timeout=60,
            )

        with patch("ai.core.throttling.cache") as cache_mock:
            cache_mock.incr.return_value = 1
            self.assertFalse(limiter._check("http", "u1", 0))

    def test_check_value_error_uses_atomic_add(self):
        limiter = RateLimiter(window_seconds=30)
        with patch("ai.core.throttling.cache") as cache_mock:
            cache_mock.incr.side_effect = ValueError("missing")
            self.assertTrue(limiter._check("ws", "u2", 5))
        cache_mock.add.assert_called_once_with(
            "ai:ratelimit:ws:u2", 1, timeout=30,
        )

    def test_check_cache_exception_fails_open_and_logs(self):
        limiter = RateLimiter(window_seconds=30)
        with patch("ai.core.throttling.cache") as cache_mock, \
                patch("ai.core.throttling.logger") as logger:
            cache_mock.incr.side_effect = RuntimeError("redis down")
            self.assertTrue(limiter._check("http", "u3", 5))
        logger.exception.assert_called_once()

    def test_is_allowed_methods_use_their_prefixes_and_limits(self):
        limiter = RateLimiter(ws_limit=1, http_limit=2, poll_limit=3)
        with patch.object(limiter, "_check", return_value=True) as check:
            self.assertTrue(limiter.is_allowed_ws("u"))
            self.assertTrue(limiter.is_allowed_http("u"))
            self.assertTrue(limiter.is_allowed_poll("u"))
        self.assertEqual(
            [call.args for call in check.call_args_list],
            [("ws", "u", 1), ("http", "u", 2), ("poll", "u", 3)],
        )

    def test_get_request_user_id_variants(self):
        rf = RequestFactory()
        request = rf.get("/ai/")
        request.user = SimpleNamespace(
            is_authenticated=True, pk=10,
            external_dl_account=SimpleNamespace(external_user_id=99),
        )
        self.assertEqual(get_request_user_id(request), "99")

        # Нет external_dl_account — AttributeError, fallback на pk.
        request.user = SimpleNamespace(is_authenticated=True, pk=11)
        self.assertEqual(get_request_user_id(request), "11")

        request.user = SimpleNamespace(is_authenticated=False)
        request.user_info = {"userId": 123}
        self.assertEqual(get_request_user_id(request), "123")

        request.user_info = {}
        self.assertEqual(get_request_user_id(request), "")

        request.user_info = ["not", "dict"]
        self.assertEqual(get_request_user_id(request), "")

        bare = rf.get("/ai/")
        self.assertEqual(get_request_user_id(bare), "")

    def test_is_ajax_request_variants(self):
        rf = RequestFactory()
        self.assertTrue(_is_ajax_request(
            rf.get("/x", HTTP_ACCEPT="application/JSON, text/html"),
        ))
        self.assertTrue(_is_ajax_request(
            rf.get("/x", HTTP_X_REQUESTED_WITH="XMLHttpRequest"),
        ))
        self.assertTrue(_is_ajax_request(
            rf.get("/x", HTTP_SEC_FETCH_MODE="cors"),
        ))
        self.assertTrue(_is_ajax_request(rf.get("/ai/api/problem-data/")))
        self.assertFalse(_is_ajax_request(rf.get("/ai/other/")))
        self.assertFalse(_is_ajax_request(
            rf.get("/ai/other/", HTTP_SEC_FETCH_MODE="navigate"),
        ))

    def test_rate_limit_response_json_and_plain(self):
        rf = RequestFactory()
        json_response = _rate_limit_response(
            rf.get("/x", HTTP_ACCEPT="application/json"),
        )
        self.assertEqual(json_response.status_code, 429)
        self.assertEqual(
            json.loads(json_response.content), {"error": RATE_LIMIT_MESSAGE},
        )
        plain = _rate_limit_response(rf.get("/x"))
        self.assertEqual(plain.status_code, 429)
        self.assertEqual(plain.content.decode(), RATE_LIMIT_MESSAGE)

    def test_rate_limited_no_user_allowed_and_blocked(self):
        rf = RequestFactory()
        calls = []

        @rate_limited
        def view(request):
            calls.append(request.path)
            return HttpResponse("ok")

        # Без пользователя — view вызывается, лимитер не трогаем.
        with patch("ai.core.throttling.rate_limiter") as limiter:
            response = view(rf.get("/ai/x/"))
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_http.assert_not_called()

        authenticated = rf.get("/ai/x/", HTTP_ACCEPT="application/json")
        authenticated.user = SimpleNamespace(is_authenticated=True, pk=5)
        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_http.return_value = True
            response = view(authenticated)
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_http.assert_called_once_with("5")

        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_http.return_value = False
            response = view(authenticated)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(json.loads(response.content), {"error": RATE_LIMIT_MESSAGE})
        self.assertEqual(calls, ["/ai/x/", "/ai/x/"])


class RateLimitMiddlewareExtraTests(SimpleTestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.calls = []

        def get_response(request):
            self.calls.append(request.path)
            return HttpResponse("ok")

        self.middleware = RateLimitMiddleware(get_response)
        self.middleware.enabled = True

    def _auth(self, path="/ai/api/x/", method="get", **headers):
        if method == "post":
            request = self.rf.post(path, **headers)
        else:
            request = self.rf.get(path, **headers)
        request.user = SimpleNamespace(is_authenticated=True, pk=7)
        return request

    def test_disabled_non_ai_static_and_admin_are_skipped(self):
        self.middleware.enabled = False
        with patch("ai.core.throttling.rate_limiter") as limiter:
            response = self.middleware(self._auth())
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_http.assert_not_called()

        self.middleware.enabled = True
        for path in (
            "/other/", "/ai/assets/app.js", "/ai/static/app.css",
            "/ai/admin/", "/ai/admin/arm/models/state/",
        ):
            with self.subTest(path=path), \
                    patch("ai.core.throttling.rate_limiter") as limiter:
                response = self.middleware(self._auth(path))
                self.assertEqual(response.status_code, 200)
            limiter.is_allowed_http.assert_not_called()
            limiter.is_allowed_poll.assert_not_called()
        self.assertEqual(len(self.calls), 6)

    def test_init_reads_enabled_setting(self):
        with override_settings(AI_RATE_LIMIT_ENABLED=False):
            middleware = RateLimitMiddleware(lambda request: HttpResponse("ok"))
        self.assertFalse(middleware.enabled)

        with patch("ai.core.throttling.settings", SimpleNamespace()):
            middleware = RateLimitMiddleware(lambda request: HttpResponse("ok"))
        self.assertTrue(middleware.enabled)

    def test_no_user_skips_limiter(self):
        request = self.rf.get("/ai/api/x/")
        with patch("ai.core.throttling.rate_limiter") as limiter:
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_http.assert_not_called()
        limiter.is_allowed_poll.assert_not_called()

    def test_poll_allowed_and_blocked_for_post_poll_path(self):
        request = self._auth(
            "/ai/api/get-solution-result/", method="post",
            HTTP_ACCEPT="application/json",
        )
        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_poll.return_value = True
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_poll.assert_called_once_with("7")
        limiter.is_allowed_http.assert_not_called()

        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_poll.return_value = False
            response = self.middleware(request)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(json.loads(response.content), {"error": RATE_LIMIT_MESSAGE})

    def test_http_allowed_and_blocked(self):
        request = self._auth("/ai/page/", method="post")
        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_http.return_value = True
            response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        limiter.is_allowed_http.assert_called_once_with("7")
        limiter.is_allowed_poll.assert_not_called()

        with patch("ai.core.throttling.rate_limiter") as limiter:
            limiter.is_allowed_http.return_value = False
            response = self.middleware(request)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.content.decode(), RATE_LIMIT_MESSAGE)
        self.assertEqual(len(self.calls), 1)

    def test_global_rate_limiter_exists(self):
        self.assertIsInstance(throttling.rate_limiter, RateLimiter)
