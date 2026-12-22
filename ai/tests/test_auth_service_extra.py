"""Дополнительные тесты ai/services/auth.py.

Покрывают canUseAi/aiRestriction форматирование, WS-аутентификацию,
L1-кэш сессии в WS, resolve_external_account, identity для логов и
служебные хелперы.
"""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase, TestCase

from ai.auth.external import (
    ExternalAuthMisconfigured,
    ExternalAuthUnauthorized,
    ExternalAuthUnavailable,
)
from ai.models import AIAppSettings, ExternalDLAccount
from ai.services.auth import (
    WebSocketAuthService,
    ai_disabled_reason,
    ai_restriction_details,
    can_use_ai,
    format_ai_disabled_reason,
    get_user_identity_for_log,
    resolve_external_account,
    resolve_user_info_for_request,
    ws_ai_disabled_reason,
)


class _FakeSession(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.modified = False
        self.save_calls = 0

    def save(self):
        self.save_calls += 1


class CanUseAiPureTests(SimpleTestCase):
    def test_can_use_ai_bool_and_missing(self):
        self.assertTrue(can_use_ai(None))
        self.assertTrue(can_use_ai({}))
        self.assertTrue(can_use_ai({"userId": 1}))
        self.assertTrue(can_use_ai({"canUseAi": True}))
        self.assertFalse(can_use_ai({"canUseAi": False}))
        self.assertTrue(can_use_ai({"canUseAi": None}))

    def test_can_use_ai_numbers(self):
        self.assertFalse(can_use_ai({"canUseAi": 0}))
        self.assertFalse(can_use_ai({"canUseAi": 0.0}))
        self.assertTrue(can_use_ai({"canUseAi": 1}))
        self.assertTrue(can_use_ai({"canUseAi": 2}))
        self.assertTrue(can_use_ai({"canUseAi": -1}))
        self.assertTrue(can_use_ai({"canUseAi": 0.5}))

    def test_can_use_ai_string_forms(self):
        for value in ("false", "FALSE", "  False  ", "0", "no", "NO", "off", " OFF ", "нет", " НЕТ "):
            with self.subTest(value=value):
                self.assertFalse(can_use_ai({"canUseAi": value}))
        for value in ("true", "TRUE", "1", "yes", "on", "", "  ", "maybe"):
            with self.subTest(value=value):
                self.assertTrue(can_use_ai({"canUseAi": value}))

    def test_can_use_ai_other_types(self):
        self.assertTrue(can_use_ai({"canUseAi": []}))
        self.assertTrue(can_use_ai({"canUseAi": {"nested": True}}))

    def test_resolve_user_info_for_request_precedence(self):
        info = {"userId": "1"}
        self.assertEqual(
            resolve_user_info_for_request(SimpleNamespace(user_info=info)), info
        )

        session_info = {"userId": "2"}
        req = SimpleNamespace(
            user_info={},
            session=_FakeSession(external_user_info=session_info),
        )
        self.assertEqual(resolve_user_info_for_request(req), session_info)

        req = SimpleNamespace(
            user_info=None,
            session=_FakeSession(external_user_info="bad"),
        )
        self.assertIsNone(resolve_user_info_for_request(req))

        req = SimpleNamespace(
            user_info=None,
            session=_FakeSession(external_user_info={}),
        )
        self.assertIsNone(resolve_user_info_for_request(req))

        self.assertIsNone(resolve_user_info_for_request(SimpleNamespace()))
        self.assertIsNone(
            resolve_user_info_for_request(SimpleNamespace(user_info=None, session=_FakeSession()))
        )

    def test_ai_restriction_details_variants(self):
        self.assertEqual(ai_restriction_details(None), ("", ""))
        self.assertEqual(ai_restriction_details("not-dict"), ("", ""))
        self.assertEqual(ai_restriction_details({}), ("", ""))
        self.assertEqual(ai_restriction_details({"aiRestriction": "bad"}), ("", ""))
        self.assertEqual(ai_restriction_details({"aiRestriction": {}}), ("", ""))
        self.assertEqual(
            ai_restriction_details({
                "aiRestriction": {"code": "  CODE ", "message": "  Текст  "},
            }),
            ("CODE", "Текст"),
        )
        # Числовые значения приводятся к строке; 0 — falsy → пусто.
        self.assertEqual(
            ai_restriction_details({"aiRestriction": {"code": 123, "message": 0}}),
            ("123", ""),
        )

    def test_format_ai_disabled_reason_variants(self):
        self.assertIn("Обратитесь к преподавателю", format_ai_disabled_reason(None))
        self.assertIn("запрещено", format_ai_disabled_reason({"canUseAi": False}))

        self.assertEqual(
            format_ai_disabled_reason({"aiRestriction": {"message": "Сообщение"}}),
            "Сообщение.",
        )
        self.assertEqual(
            format_ai_disabled_reason({"aiRestriction": {"message": "Уже с точкой."}}),
            "Уже с точкой.",
        )
        self.assertEqual(
            format_ai_disabled_reason({"aiRestriction": {"message": "Восклицание!"}}),
            "Восклицание!",
        )
        self.assertEqual(
            format_ai_disabled_reason({"aiRestriction": {"message": "Вопрос?"}}),
            "Вопрос?",
        )
        self.assertEqual(
            format_ai_disabled_reason({"aiRestriction": {"code": "ONLY_CODE"}}),
            "Код причины: ONLY_CODE.",
        )
        self.assertEqual(
            format_ai_disabled_reason({
                "aiRestriction": {"code": "CODE", "message": "Текст"},
            }),
            "Текст. Код причины: CODE.",
        )
        # Пустой message с кодом — только строка кода.
        self.assertEqual(
            format_ai_disabled_reason({
                "aiRestriction": {"code": "CODE", "message": "   "},
            }),
            "Код причины: CODE.",
        )

    def test_ai_disabled_reason_request_variants(self):
        request = SimpleNamespace(user_info={"userId": "1", "canUseAi": True})
        self.assertIsNone(ai_disabled_reason(request))

        request = SimpleNamespace(user_info=None, session=_FakeSession())
        self.assertIsNone(ai_disabled_reason(request))

        request = SimpleNamespace(
            user_info={"userId": "1", "canUseAi": False, "aiRestriction": {
                "code": "CODE", "message": "Причина",
            }}
        )
        self.assertEqual(ai_disabled_reason(request), "Причина. Код причины: CODE.")

        request = SimpleNamespace(
            user_info=None,
            session=_FakeSession(external_user_info={"userId": "1", "canUseAi": False}),
        )
        reason = ai_disabled_reason(request)
        self.assertIn("запрещено", reason)
        self.assertNotIn("Код причины", reason)

    def test_ws_ai_disabled_reason_short_and_fallbacks(self):
        self.assertEqual(
            ws_ai_disabled_reason({
                "aiRestriction": {"code": "CODE", "message": "msg"},
            }),
            "CODE: msg",
        )
        self.assertEqual(
            ws_ai_disabled_reason({"aiRestriction": {"code": "CODE"}}),
            "Код причины: CODE.",
        )
        self.assertEqual(
            ws_ai_disabled_reason({"aiRestriction": {"message": "msg"}}),
            "msg.",
        )
        self.assertIn("запрещено", ws_ai_disabled_reason(None))
        self.assertIn("запрещено", ws_ai_disabled_reason({"canUseAi": False}))

    def test_ws_ai_disabled_reason_exact_limit_not_truncated(self):
        text = "C: " + "m" * 120
        self.assertEqual(len(text.encode("utf-8")), 123)
        self.assertEqual(
            ws_ai_disabled_reason({
                "aiRestriction": {"code": "C", "message": "m" * 120},
            }),
            text,
        )

    def test_ws_ai_disabled_reason_truncates_ascii(self):
        reason = ws_ai_disabled_reason({
            "aiRestriction": {"code": "CODE", "message": "x" * 200},
        })
        self.assertEqual(len(reason.encode("utf-8")), 123)
        self.assertTrue(reason.startswith("CODE: "))

    def test_ws_ai_disabled_reason_does_not_split_multibyte(self):
        reason = ws_ai_disabled_reason({
            "aiRestriction": {"message": "X" * 122 + "Ж"},
        })
        self.assertLessEqual(len(reason.encode("utf-8")), 123)
        self.assertEqual(reason, "X" * 122)

    def test_ws_ai_disabled_reason_rstrips_truncated_space(self):
        reason = ws_ai_disabled_reason({
            "aiRestriction": {"message": "a" * 122 + " b"},
        })
        self.assertEqual(reason, "a" * 122)
        self.assertLessEqual(len(reason.encode("utf-8")), 123)


class WebSocketAuthServiceTests(TestCase):
    def setUp(self):
        self.service = WebSocketAuthService()
        self.User = get_user_model()

    def test_init_reads_cookie_name_from_env(self):
        with patch.dict(os.environ, {"EXTERNAL_SESSION_COOKIE_NAME": "MY_SESSION"}):
            service = WebSocketAuthService()
        self.assertEqual(service.session_cookie_name, "MY_SESSION")

    def test_get_scope_user_variants(self):
        self.assertIsNone(self.service._get_scope_user({}))
        self.assertIsNone(self.service._get_scope_user({"user": None}))
        self.assertIsNone(self.service._get_scope_user({"user": AnonymousUser()}))
        self.assertIsNone(
            self.service._get_scope_user({"user": SimpleNamespace(is_authenticated=False)})
        )
        self.assertIsNone(
            self.service._get_scope_user({"user": SimpleNamespace(is_authenticated=True, is_active=False)})
        )
        active = SimpleNamespace(is_authenticated=True, is_active=True)
        self.assertIs(self.service._get_scope_user({"user": active}), active)
        # Без атрибута is_active считается активным.
        no_flag = SimpleNamespace(is_authenticated=True)
        self.assertIs(self.service._get_scope_user({"user": no_flag}), no_flag)

    def test_decode_and_get_session_id(self):
        self.assertEqual(self.service._decode_session_id("a%20b"), "a b")
        self.assertEqual(self.service._decode_session_id("a+b"), "a+b")
        self.assertEqual(self.service._decode_session_id("%D0%9F"), "П")

        self.assertIsNone(self.service.get_session_id({}))
        self.assertIsNone(self.service.get_session_id({"cookies": {}}))
        self.assertIsNone(self.service.get_session_id({"cookies": {"DLSID": ""}}))
        self.assertEqual(
            self.service.get_session_id({"cookies": {"DLSID": "sid%2F1"}}), "sid/1"
        )
        with patch.dict(os.environ, {"EXTERNAL_SESSION_COOKIE_NAME": "CUSTOM"}):
            service = WebSocketAuthService()
        self.assertEqual(
            service.get_session_id({"cookies": {"CUSTOM": "abc"}}), "abc"
        )
        self.assertIsNone(service.get_session_id({"cookies": {"DLSID": "abc"}}))

    def test_authenticate_uses_scope_user_and_app_enabled(self):
        user = self.User.objects.create_user(username="ws-user", password="x")
        scope = {"user": user, "user_info": {"userId": "42"}}
        consumer = SimpleNamespace(scope=scope)
        with patch(
            "ai.models.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=True),
        ):
            result = async_to_sync(self.service.authenticate)(consumer)
        self.assertEqual(result, (user, {"userId": "42"}))

    def test_authenticate_scope_user_app_disabled_returns_none(self):
        user = self.User.objects.create_user(username="ws-user-off", password="x")
        scope = {"user": user, "user_info": {"userId": "42"}}
        with patch(
            "ai.models.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=False),
        ):
            result = async_to_sync(self.service.authenticate)(SimpleNamespace(scope=scope))
        self.assertEqual(result, (None, None))

    def test_authenticate_scope_user_without_user_info(self):
        user = self.User.objects.create_user(username="ws-user-noinfo", password="x")
        with patch(
            "ai.models.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=True),
        ):
            result = async_to_sync(self.service.authenticate)(
                SimpleNamespace(scope={"user": user})
            )
        self.assertEqual(result, (user, None))

    def test_authenticate_without_user_or_cookie_returns_none(self):
        consumer = SimpleNamespace(scope={"user": AnonymousUser(), "cookies": {}})
        self.assertEqual(async_to_sync(self.service.authenticate)(consumer), (None, None))

    def test_authenticate_validates_cookie_and_returns_external_user(self):
        info = {"userId": "55", "login": "ext"}
        consumer = SimpleNamespace(scope={"user": None, "cookies": {"DLSID": "sid%201"}})
        with patch.object(
            self.service, "_resolve_user_info", new=AsyncMock(return_value=info)
        ) as resolve_mock, patch(
            "ai.models.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=True),
        ):
            result = async_to_sync(self.service.authenticate)(consumer)
        resolve_mock.assert_awaited_once_with(consumer.scope, "sid 1")
        self.assertEqual(result, ("55", info))

    def test_authenticate_external_user_app_disabled_returns_none(self):
        info = {"userId": "55"}
        consumer = SimpleNamespace(scope={"user": None, "cookies": {"DLSID": "sid"}})
        with patch.object(
            self.service, "_resolve_user_info", new=AsyncMock(return_value=info)
        ), patch(
            "ai.models.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=False),
        ):
            result = async_to_sync(self.service.authenticate)(consumer)
        self.assertEqual(result, (None, None))

    def test_authenticate_external_user_unresolved_returns_none(self):
        consumer = SimpleNamespace(scope={"user": None, "cookies": {"DLSID": "sid"}})
        with patch.object(
            self.service, "_resolve_user_info", new=AsyncMock(return_value=None)
        ), patch("ai.models.AIAppSettings.get_solo") as settings_mock:
            result = async_to_sync(self.service.authenticate)(consumer)
        self.assertEqual(result, (None, None))
        # Настройка приложения не читается, если user_info не получен.
        settings_mock.assert_not_called()

    def test_resolve_user_info_uses_matching_session_cache(self):
        cached = {"userId": "42"}
        session = _FakeSession(
            external_session_id="sid",
            external_user_info=cached,
        )
        scope = {"session": session}
        with patch("ai.services.auth.fetch_external_user_info") as fetch_mock:
            result = async_to_sync(self.service._resolve_user_info)(scope, "sid")
        self.assertEqual(result, cached)
        fetch_mock.assert_not_called()
        self.assertFalse(session.modified)
        self.assertEqual(session.save_calls, 0)

    def test_resolve_user_info_fetches_on_session_mismatch_and_saves(self):
        session = _FakeSession(
            external_session_id="other",
            external_user_info={"userId": "old"},
        )
        info = {"userId": "42"}
        scope = {"session": session}
        with patch("ai.services.auth.fetch_external_user_info", return_value=info) as fetch_mock:
            result = async_to_sync(self.service._resolve_user_info)(scope, "sid")
        self.assertEqual(result, info)
        fetch_mock.assert_called_once_with("sid")
        self.assertEqual(session["external_session_id"], "sid")
        self.assertEqual(session["external_user_info"], info)
        self.assertTrue(session.modified)
        self.assertEqual(session.save_calls, 1)

    def test_resolve_user_info_fetches_when_cached_value_invalid(self):
        for cached in ("bad", {}, None):
            with self.subTest(cached=cached):
                session = _FakeSession(
                    external_session_id="sid",
                    external_user_info=cached,
                )
                info = {"userId": "42"}
                with patch(
                    "ai.services.auth.fetch_external_user_info", return_value=info
                ) as fetch_mock:
                    result = async_to_sync(self.service._resolve_user_info)(
                        {"session": session}, "sid"
                    )
                self.assertEqual(result, info)
                fetch_mock.assert_called_once_with("sid")
                self.assertEqual(session.save_calls, 1)

    def test_resolve_user_info_without_session(self):
        info = {"userId": "42"}
        with patch("ai.services.auth.fetch_external_user_info", return_value=info) as fetch_mock:
            result = async_to_sync(self.service._resolve_user_info)({}, "sid")
        self.assertEqual(result, info)
        fetch_mock.assert_called_once_with("sid")

    def test_resolve_user_info_swallows_external_auth_errors(self):
        session = _FakeSession()
        for exc_cls in (
            ExternalAuthMisconfigured,
            ExternalAuthUnauthorized,
            ExternalAuthUnavailable,
        ):
            with self.subTest(exc=exc_cls.__name__):
                with patch(
                    "ai.services.auth.fetch_external_user_info",
                    side_effect=exc_cls("fail"),
                ):
                    result = async_to_sync(self.service._resolve_user_info)(
                        {"session": session}, "sid"
                    )
                self.assertIsNone(result)
                self.assertNotIn("external_session_id", session)
                self.assertEqual(session.save_calls, 0)

    def test_resolve_user_info_empty_payload_not_saved(self):
        session = _FakeSession()
        with patch("ai.services.auth.fetch_external_user_info", return_value={}):
            result = async_to_sync(self.service._resolve_user_info)(
                {"session": session}, "sid"
            )
        self.assertEqual(result, {})
        self.assertEqual(session.save_calls, 0)
        self.assertNotIn("external_session_id", session)

    def test_is_app_enabled_reads_solo_setting(self):
        AIAppSettings.objects.update_or_create(pk=1, defaults={"is_enabled": False})
        self.assertFalse(async_to_sync(self.service._is_app_enabled)())
        AIAppSettings.objects.update_or_create(pk=1, defaults={"is_enabled": True})
        self.assertTrue(async_to_sync(self.service._is_app_enabled)())

    def test_resolve_external_account_variants(self):
        user = self.User.objects.create_user(username="acc-user", password="x")
        account = ExternalDLAccount.objects.create(user=user, external_user_id="42")
        self.assertEqual(async_to_sync(resolve_external_account)(user), account)

        other = self.User.objects.create_user(username="no-acc-user", password="x")
        self.assertIsNone(async_to_sync(resolve_external_account)(other))

        self.assertIsNone(
            async_to_sync(resolve_external_account)(SimpleNamespace(username="bare"))
        )


class UserIdentityForLogExtraTests(TestCase):
    def setUp(self):
        self.User = get_user_model()

    def test_none_user_returns_defaults(self):
        self.assertEqual(
            get_user_identity_for_log(None, {"userId": "1"}),
            {
                "user": None,
                "username": "",
                "external_user_id": "",
                "user_full_name": "",
            },
        )

    def test_string_user_with_full_partial_and_empty_info(self):
        self.assertEqual(
            get_user_identity_for_log("ext-42", {"firstName": "Alice", "lastName": "Smith"}),
            {
                "user": None,
                "username": "ext-42",
                "external_user_id": "ext-42",
                "user_full_name": "Alice Smith",
            },
        )
        self.assertEqual(
            get_user_identity_for_log("ext-42", {"firstName": " Alice "})["user_full_name"],
            "Alice",
        )
        # Пустые имена → fallback на external id.
        self.assertEqual(
            get_user_identity_for_log("ext-42", {"firstName": " ", "lastName": ""})[
                "user_full_name"
            ],
            "ext-42",
        )
        # Нет user_info — имя не заполняется.
        self.assertEqual(
            get_user_identity_for_log("ext-42", None)["user_full_name"], ""
        )

    def test_authenticated_user_with_passed_account_uses_it(self):
        user = self.User.objects.create_user(
            username="local", password="x", first_name="Иван", last_name="Иванов"
        )
        account = SimpleNamespace(external_user_id="ext-passed")
        identity = get_user_identity_for_log(user, None, external_account=account)
        self.assertIs(identity["user"], user)
        self.assertEqual(identity["username"], "local")
        self.assertEqual(identity["external_user_id"], "ext-passed")
        self.assertEqual(identity["user_full_name"], "Иван Иванов")

    def test_authenticated_user_with_db_account(self):
        user = self.User.objects.create_user(username="local-db", password="x")
        ExternalDLAccount.objects.create(user=user, external_user_id="ext-db")
        identity = get_user_identity_for_log(user, None)
        self.assertEqual(identity["external_user_id"], "ext-db")
        # Нет first/last → fallback на username.
        self.assertEqual(identity["user_full_name"], "local-db")

    def test_authenticated_user_without_account_falls_back_to_username(self):
        user = self.User.objects.create_user(username="solo-user", password="x")
        identity = get_user_identity_for_log(user, {"userId": "ignored"})
        self.assertEqual(identity["external_user_id"], "solo-user")
        self.assertEqual(identity["username"], "solo-user")
        self.assertEqual(identity["user_full_name"], "solo-user")

    def test_authenticated_object_without_account_attribute_falls_back(self):
        user = SimpleNamespace(
            is_authenticated=True,
            username="bare-user",
            get_full_name=lambda: "",
            pk=1,
        )
        identity = get_user_identity_for_log(user, None)
        self.assertEqual(identity["external_user_id"], "bare-user")
        self.assertEqual(identity["user_full_name"], "bare-user")

    def test_unauthenticated_user_returns_defaults(self):
        for user in (
            AnonymousUser(),
            SimpleNamespace(is_authenticated=False, username="ghost"),
            SimpleNamespace(username="no-flag"),
        ):
            with self.subTest(user=user):
                self.assertEqual(
                    get_user_identity_for_log(user, {"firstName": "A", "lastName": "B"}),
                    {
                        "user": None,
                        "username": "",
                        "external_user_id": "",
                        "user_full_name": "",
                    },
                )
