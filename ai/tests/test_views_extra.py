"""Дополнительные тесты для непокрытых ветвей ai/views.py.

Файл намеренно не трогает существующие тесты и production-код.
Покрывает: GitHub notify fallback/адресатов, Groq limits/probe/дебаунс,
set_password_view (вход/ошибки/fallback external id), ai_root_view и
_read_ai_state, _get_last_update_date edge-cases, _render_ai_page ветки,
get_task_info_view (валидация/сессия/re-fetch/чистка/перевод),
_translate_task_statement, get_task_solution_view, send_solution_view
(валидация/курс/имя файла/ошибки/логирование), get_solution_result_view
(ветки записи результата/сбора FindErrorCase), get_dl_test_data_view,
transcribe_audio и my_model_* malformed JSON/статусы сервиса.
"""

# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from ai.models import ExternalDLAccount
from ai.views import (
    _PR_OUTCOME_LABELS,
    _read_ai_state,
    _render_ai_page,
    _translate_task_statement,
    ai_root_view,
    chat_view,
    decide_task_view,
    find_error_view,
    get_dl_test_data_view,
    get_groq_limits_view,
    get_solution_result_view,
    get_task_info_view,
    get_task_solution_view,
    github_pr_notify_view,
    my_model_access_view,
    my_model_delete_view,
    my_model_save_view,
    send_solution_view,
    set_password_view,
    transcribe_audio,
)


class GitHubPrNotifyExtraTests(SimpleTestCase):
    """Непокрытые ветки github_pr_notify_view: fallback outcome, фильтр
    адресатов, не-dict/не-UTF8 JSON, санитизация заголовков."""

    def setUp(self):
        self.factory = RequestFactory()

    def _call(self, payload=None, *, recipients="ops@example.com",
              raw_body=None, author_label="Иван Иванов"):
        request = self.factory.post(
            "/ai/api/github/notify/",
            data=raw_body if raw_body is not None else json.dumps(payload or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer secret",
        )
        env = {
            "AI_GITHUB_PR_TOKEN": "secret",
            "GITHUB_PR_NOTIFY_EMAILS": recipients,
        }
        with patch.dict(os.environ, env), \
                patch("ai.views.author_label_for_login", return_value=author_label) as author_mock, \
                patch("ai.views.send_email_message_dl") as send_mock:
            response = github_pr_notify_view(request)
        return response, send_mock, author_mock

    def test_non_dict_and_non_utf8_json_are_rejected(self):
        for raw in ("[]", b"\xff\xfe"):
            with self.subTest(raw=raw):
                response, send_mock, _ = self._call(raw_body=raw)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.content)["error"], "invalid json")
                send_mock.assert_not_called()

    def test_outcome_fallback_by_conclusion(self):
        cases = (
            ({"conclusion": "success"}, "success", "Проверки пройдены, PR смержен"),
            ({"conclusion": "failure", "outcome": "mystery"},
             "tests_failed", "Тесты не пройдены"),
            ({}, "tests_failed", "Тесты не пройдены"),
        )
        for extra, expected_outcome, expected_label in cases:
            with self.subTest(extra=extra):
                payload = {"title": "Заголовок", **extra}
                response, send_mock, _ = self._call(payload=payload)
                self.assertEqual(response.status_code, 200)
                _, subject, body = send_mock.call_args.args
                icon, label = _PR_OUTCOME_LABELS[expected_outcome]
                self.assertEqual(label, expected_label)
                self.assertIn(f"{icon} {label}", subject)
                self.assertIn(f"Исход: {label} ({expected_outcome})", body)

    def test_recipients_are_filtered_and_deduplicated(self):
        response, send_mock, _ = self._call(
            payload={"title": "T", "author": "a"},
            recipients=" a@x.com, a@x.com , @bad, bad@, noat, b@y.com ",
        )
        self.assertEqual(response.status_code, 200)
        recipients, _, _ = send_mock.call_args.args
        self.assertEqual(recipients, ["a@x.com", "b@y.com"])

    def test_header_fields_are_single_line_and_optional_sections_omitted(self):
        response, send_mock, author_mock = self._call(
            payload={
                "title": "  Hello\n  World  ",
                "author": "nick\nname",
                "outcome": "wrong_pr",
                "conclusion": "failure",
                "reason": "  reason line1\nline2  ",
                "run_url": "https://run/\npath",
            },
            author_label="Петров Пётр",
        )
        self.assertEqual(response.status_code, 200)
        author_mock.assert_called_once_with("nick name")
        _, subject, body = send_mock.call_args.args
        self.assertIn("Hello World", subject)
        self.assertNotIn("\n", subject)
        self.assertIn("Автор: Петров Пётр", body)
        self.assertIn("Исход: Неправильный PR (wrong_pr)", body)
        self.assertIn("Причина: reason line1\nline2", body)
        self.assertIn("Лог: https://run/ path", body)
        self.assertIn("Проверки: не пройдены", body)

        response, send_mock, _ = self._call(payload={"title": "", "author": "",
                                                     "outcome": "success",
                                                     "conclusion": "success"},
                                            author_label="")
        self.assertEqual(response.status_code, 200)
        _, subject, body = send_mock.call_args.args
        self.assertEqual(subject, "[dl.ai] ✅ Проверки пройдены, PR смержен")
        self.assertNotIn("Автор:", body)
        self.assertNotIn("Причина:", body)
        self.assertNotIn("Лог:", body)
        self.assertNotIn("Последние строки лога:", body)

    def test_error_excerpt_keeps_only_tail(self):
        response, send_mock, _ = self._call(
            payload={"title": "T", "conclusion": "failure",
                     "error_excerpt": "START" + "x" * 5000},
        )
        self.assertEqual(response.status_code, 200)
        _, _, body = send_mock.call_args.args
        self.assertIn("Последние строки лога:", body)
        self.assertNotIn("START", body)
        self.assertIn("x" * 4000, body)


class GroqLimitsExtraTests(SimpleTestCase):
    """get_groq_limits_view, _run_groq_probe, _maybe_kick_groq_probe."""

    def setUp(self):
        import ai.views as views_module
        views_module._groq_last_probe = 0.0
        self.factory = RequestFactory()

    def tearDown(self):
        import ai.views as views_module
        views_module._groq_last_probe = 0.0

    @override_settings(AI_ENABLE_GROQ=False)
    def test_disabled_limits_returns_empty_without_probe(self):
        request = self.factory.get("/ai/api/groq-limits/")
        with patch("ai.model_clients.groq.get_rate_limits") as get_limits, \
                patch("ai.views._maybe_kick_groq_probe") as kick:
            response = get_groq_limits_view(request)
        self.assertEqual(json.loads(response.content), {"limits": {}})
        get_limits.assert_not_called()
        kick.assert_not_called()

    @override_settings(AI_ENABLE_GROQ=True)
    def test_enabled_limits_returns_cache_without_kick(self):
        request = self.factory.get("/ai/api/groq-limits/")
        data = {"m": {"remaining_requests": 5}}
        with patch("ai.model_clients.groq.get_rate_limits", return_value=data), \
                patch("ai.views._maybe_kick_groq_probe") as kick:
            response = get_groq_limits_view(request)
        self.assertEqual(json.loads(response.content), {"limits": data})
        kick.assert_not_called()

    @override_settings(AI_ENABLE_GROQ=True)
    def test_enabled_empty_cache_kicks_probe(self):
        request = self.factory.get("/ai/api/groq-limits/")
        with patch("ai.model_clients.groq.get_rate_limits", return_value={}), \
                patch("ai.views._maybe_kick_groq_probe") as kick:
            response = get_groq_limits_view(request)
        self.assertEqual(json.loads(response.content), {"limits": {}})
        kick.assert_called_once()

    @override_settings(AI_ENABLE_GROQ=False)
    def test_run_probe_disabled_is_noop(self):
        probe = AsyncMock()
        with patch("ai.model_clients.groq.probe_rate_limits", probe):
            from ai.views import _run_groq_probe
            _run_groq_probe()
        probe.assert_not_awaited()

    @override_settings(AI_ENABLE_GROQ=True)
    def test_run_probe_runs_coroutine(self):
        probe = AsyncMock(return_value=None)
        with patch("ai.model_clients.groq.probe_rate_limits", probe):
            from ai.views import _run_groq_probe
            _run_groq_probe()
        probe.assert_awaited_once()

    @override_settings(AI_ENABLE_GROQ=True)
    def test_run_probe_logs_exception(self):
        probe = AsyncMock(side_effect=RuntimeError("groq down"))
        with patch("ai.model_clients.groq.probe_rate_limits", probe):
            from ai.views import _run_groq_probe
            with self.assertLogs("ai.views", level="ERROR") as logs:
                _run_groq_probe()
        self.assertIn("Background Groq rate-limit probe failed", "\n".join(logs.output))

    @override_settings(AI_ENABLE_GROQ=True)
    def test_maybe_kick_debounces_60_seconds(self):
        import ai.views as views_module

        threads = []

        def fake_thread(*args, **kwargs):
            thread = MagicMock()
            threads.append((thread, kwargs))
            return thread

        # 1st call: condition time=1000, assignment time=1000; 2nd: 1030;
        # 3rd: condition 1060, assignment 1060.
        with patch("ai.views.time.time", side_effect=[1000.0, 1000.0, 1030.0, 1060.0, 1060.0]), \
                patch("ai.views.threading.Thread", side_effect=fake_thread):
            views_module._maybe_kick_groq_probe()
            views_module._maybe_kick_groq_probe()
            views_module._maybe_kick_groq_probe()
        self.assertEqual(len(threads), 2)
        self.assertEqual(threads[0][1]["target"], views_module._run_groq_probe)
        self.assertTrue(threads[0][1]["daemon"])
        self.assertEqual(threads[1][0].start.call_count, 1)
        self.assertEqual(views_module._groq_last_probe, 1060.0)

    @override_settings(AI_ENABLE_GROQ=False)
    def test_maybe_kick_disabled_does_not_spawn(self):
        from ai.views import _maybe_kick_groq_probe
        with patch("ai.views.threading.Thread") as thread_cls:
            _maybe_kick_groq_probe()
        thread_cls.assert_not_called()


class SetPasswordExtraTests(TestCase):
    """Непокрытые ветки set_password_view: вход по существующему паролю,
    ошибки POST/GET, hidden-external-id fallback, safe next_url."""

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _request(self, method="get", path="/ai/admin/set-password/",
                 data=None, user_id="12345"):
        request = getattr(self.factory, method)(path, data=data or {})
        SessionMiddleware(lambda req: None).process_request(request)
        request.user = AnonymousUser()
        request.user_info = {"userId": user_id} if user_id is not None else {}
        return request

    def test_get_existing_password_logs_in_and_redirects(self):
        user = self.user_model.objects.create_user(
            username="sp-existing", password="strong-pass-123",
        )
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        request = self._request(
            path="/ai/admin/set-password/",
            data={"next": "/ai/admin/ai/topic/"},
        )
        response = set_password_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/ai/topic/")
        self.assertEqual(request.session[SESSION_KEY], str(user.pk))
        self.assertTrue(request.session["admin_fresh_auth"])

    def test_post_existing_password_logs_in_before_validating_new_passwords(self):
        user = self.user_model.objects.create_user(
            username="sp-existing-post", password="strong-pass-123",
        )
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        request = self._request(
            method="post", path="/ai/admin/set-password/",
            data={
                "new_password": "different-1",
                "new_password_confirm": "different-2",
            },
        )
        response = set_password_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/")
        user.refresh_from_db()
        self.assertTrue(user.check_password("strong-pass-123"))
        self.assertEqual(request.session[SESSION_KEY], str(user.pk))

    def test_blocked_inactive_with_usable_password_never_logs_in(self):
        user = self.user_model.objects.create_user(
            username="sp-blocked-pw", password="strong-pass-123", is_active=False,
        )
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        for method, path in (("get", "/ai/admin/set-password/"),
                             ("post", "/ai/admin/set-password/")):
            with self.subTest(method=method):
                with patch("ai.views.render",
                           return_value=HttpResponse("rendered")) as render_mock:
                    request = self._request(method=method, path=path, data={
                        "new_password": "new-strong-123",
                        "new_password_confirm": "new-strong-123",
                    })
                    response = set_password_view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(render_mock.call_args[0][2]["error_message"],
                                 "Учётная запись заблокирована.")
                self.assertNotIn(SESSION_KEY, request.session)

    def test_post_outside_admin_rejected_with_no_store(self):
        with patch("ai.views.render", return_value=HttpResponse("rendered")) as render_mock:
            request = self._request(
                method="post", path="/ai/set-password/",
                data={
                    "new_password": "strong-pass-123",
                    "new_password_confirm": "strong-pass-123",
                },
            )
            response = set_password_view(request)
        context = render_mock.call_args[0][2]
        self.assertEqual(
            context["error_message"],
            "Установка пароля вне админки больше не поддерживается.",
        )
        self.assertEqual(response["Cache-Control"],
                         "no-store, no-cache, must-revalidate, max-age=0")
        self.assertEqual(response["Pragma"], "no-cache")
        self.assertNotIn(SESSION_KEY, request.session)
        self.assertFalse(
            self.user_model.objects.filter(username="12345").exists()
        )

    def test_post_blocked_inactive_target_without_usable_password(self):
        user = self.user_model.objects.create_user(
            username="sp-blocked", is_active=False,
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        with patch("ai.views.render", return_value=HttpResponse("rendered")) as render_mock:
            request = self._request(
                method="post",
                data={
                    "new_password": "strong-pass-123",
                    "new_password_confirm": "strong-pass-123",
                },
            )
            response = set_password_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][2]["error_message"],
                         "Учётная запись заблокирована.")
        self.assertNotIn(SESSION_KEY, request.session)

    def test_post_password_mismatch_and_short_errors(self):
        user = self.user_model.objects.create_user(username="sp-errors")
        user.set_unusable_password()
        user.save(update_fields=["password"])
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        cases = (
            ({"new_password": "abcdefgh", "new_password_confirm": "abcdefgi"},
             "Пароли не совпадают."),
            ({"new_password": "short", "new_password_confirm": "short"},
             "Пароль должен быть не менее 8 символов."),
        )
        for data, expected_error in cases:
            with self.subTest(expected_error=expected_error), \
                    patch("ai.views.render",
                          return_value=HttpResponse("rendered")) as render_mock:
                request = self._request(method="post", data=data)
                response = set_password_view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(render_mock.call_args[0][2]["error_message"],
                                 expected_error)
                self.assertNotIn(SESSION_KEY, request.session)
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())

    def test_post_hidden_external_id_fallback_matches_user_info(self):
        request = self._request(
            method="post",
            data={
                "external_user_id": " 22222 ",
                "new_password": "strong-pass-123",
                "new_password_confirm": "strong-pass-123",
            },
            user_id="22222",
        )
        with patch("ai.views.get_external_user_id_from_request", return_value=""):
            response = set_password_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.user_model.objects.filter(username="22222").exists())
        self.assertEqual(request.session[SESSION_KEY],
                         str(self.user_model.objects.get(username="22222").pk))

    def test_hidden_external_id_mismatch_is_not_trusted(self):
        with patch("ai.views.render", return_value=HttpResponse("rendered")) as render_mock, \
                patch("ai.views.get_external_user_id_from_request", return_value=""):
            request = self._request(
                method="post",
                data={
                    "external_user_id": "99999",
                    "new_password": "strong-pass-123",
                    "new_password_confirm": "strong-pass-123",
                },
                user_id="22222",
            )
            response = set_password_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            render_mock.call_args[0][2]["error_message"],
            "Установка пароля вне админки больше не поддерживается.",
        )
        self.assertFalse(self.user_model.objects.filter(username="99999").exists())

    def test_get_next_url_rejects_external_redirect(self):
        user = self.user_model.objects.create_user(
            username="sp-next", password="strong-pass-123",
        )
        ExternalDLAccount.objects.create(user=user, external_user_id="12345")
        for next_url in ("https://evil.example/x", "//evil.example/x"):
            with self.subTest(next_url=next_url):
                request = self._request(
                    path="/ai/admin/set-password/",
                    data={"next": next_url},
                )
                response = set_password_view(request)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], "/ai/admin/")

    def test_get_without_existing_user_renders_form_context(self):
        with patch("ai.views.render", return_value=HttpResponse("rendered")) as render_mock:
            request = self._request(path="/ai/admin/set-password/", user_id="55555")
            response = set_password_view(request)
        context = render_mock.call_args[0][2]
        self.assertEqual(context["username"], "55555")
        self.assertEqual(context["error_message"], "")
        self.assertEqual(response["Pragma"], "no-cache")
        self.assertNotIn(SESSION_KEY, request.session)


class RootAndHelpersExtraTests(SimpleTestCase):
    """_read_ai_state, ai_root_view, _has_page_access, _get_last_update_date."""

    def setUp(self):
        self.factory = RequestFactory()

    def test_read_ai_state_handles_missing_malformed_and_non_dict(self):
        for cookie in (None, "", "not-json", "[]", "42", '"text"'):
            with self.subTest(cookie=cookie):
                request = SimpleNamespace(COOKIES={} if cookie is None else
                                          {"ai_state": cookie})
                self.assertEqual(_read_ai_state(request), {})
        request = SimpleNamespace(COOKIES={"ai_state": json.dumps(
            {"tab": "solve", "lang": "English"})})
        self.assertEqual(_read_ai_state(request),
                         {"tab": "solve", "lang": "English"})

    def test_ai_root_view_denied_for_anonymous(self):
        request = self.factory.get("/ai/")
        request.user = AnonymousUser()
        request.session = {}
        request.COOKIES = {}
        response = ai_root_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("Доступ закрыт", response.content.decode())
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_ai_root_view_redirects_by_saved_tab(self):
        cases = (
            ({"tab": "solve"}, "/ai/solve-problem/"),
            ({"tab": "find_error"}, "/ai/find-error/"),
            ({"tab": "chat"}, "/ai/chat/"),
            ({"tab": "unknown"}, "/ai/chat/"),
            ({"tab": "<script>"}, "/ai/chat/"),
            (None, "/ai/chat/"),
        )
        for state, expected in cases:
            with self.subTest(state=state):
                request = self.factory.get("/ai/")
                request.user = SimpleNamespace(
                    is_authenticated=True, is_active=True, pk=1, username="root-user",
                )
                request.session = {}
                request.user_info = {"userId": "1"}
                cookies = {"userId": "1"}
                if state is not None:
                    cookies["ai_state"] = json.dumps(state)
                request.COOKIES = cookies
                response = ai_root_view(request)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], expected)

    def test_ai_root_view_tolerates_malformed_cookie(self):
        request = self.factory.get("/ai/")
        request.user = SimpleNamespace(
            is_authenticated=True, is_active=True, pk=1, username="root-user",
        )
        request.session = {}
        request.user_info = {"userId": "1"}
        request.COOKIES = {"userId": "1", "ai_state": "not-json"}
        response = ai_root_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/chat/")

    def test_has_page_access_guest_and_dev_bypass_branches(self):
        from ai.views import _has_page_access
        user = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        request = SimpleNamespace(
            user=user, session={}, COOKIES={}, user_info=None,
        )
        with patch("ai.views.is_guest_request", return_value=True):
            self.assertTrue(_has_page_access(request))
        with patch("ai.views.is_guest_request", return_value=False), \
                patch("ai.views._dev_bypass_enabled", return_value=True):
            self.assertTrue(_has_page_access(request))
        with patch("ai.views.is_guest_request", return_value=False), \
                patch("ai.views._dev_bypass_enabled", return_value=False), \
                patch("ai.views.get_external_user_id_from_request", return_value=""):
            self.assertFalse(_has_page_access(request))

    def test_get_last_update_date_falsey_cached_and_error(self):
        from ai.views import _get_last_update_date
        cache.clear()
        cache.set("ai_last_update_date", "", 300)
        self.assertIsNone(_get_last_update_date())

        cache.clear()
        with patch("ai.models.UpdateLog") as update_log:
            update_log.objects.first.side_effect = RuntimeError("db down")
            self.assertIsNone(_get_last_update_date())

    def test_render_ai_page_invalid_saved_language_and_context(self):
        models = [{"key": "M", "title": "Model", "capabilities": {}}]
        request = self.factory.get("/ai/solve-problem/")
        request.user = SimpleNamespace(
            is_authenticated=True, is_active=True, pk=1, username="u",
        )
        request.session = {"external_session_id": "EXT"}
        request.user_info = {"userId": "u"}
        request.COOKIES = {
            "userId": "u",
            "ai_state": json.dumps({"progLng": "not-a-number", "lang": "English"}),
        }
        with patch("ai.views._has_page_access", return_value=True), \
                patch("ai.views.AIAppSettings.get_solo",
                      return_value=SimpleNamespace(is_enabled=True)), \
                patch("ai.views._ai_disabled_reason", return_value=None), \
                patch("ai.views.get_available_model_options", return_value=models), \
                patch("ai.views._build_model_selector",
                      return_value=([{"key": "M"}], "M")) as selector, \
                patch("ai.views.user_model_options_page",
                      return_value={"own": ["own"], "shared": ["shared"],
                                    "public": ["public"]}), \
                patch("ai.views._user_wizard_payload",
                      return_value={"scope": "solve"}) as wizard, \
                patch("ai.views._get_last_update_date", return_value="2026-01-01"), \
                patch("ai.views.can_access_admin", return_value=True), \
                patch("ai.views.render",
                      return_value=HttpResponse("ok")) as render_mock:
            response = _render_ai_page(
                request, "ai/decide-task.html",
                extra_context={"node_id": "77"},
                wizard_scope="solve", active_page="solve",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-cache")
        selector.assert_called_once_with(models, None)
        wizard.assert_called_once_with(request, "solve")
        context = render_mock.call_args[0][2]
        self.assertEqual(context["default_model_key"], "M")
        self.assertEqual(context["external_session_id"], "EXT")
        self.assertEqual(context["saved_lang"], "English")
        self.assertEqual(context["node_id"], "77")
        self.assertEqual(context["active_page"], "solve")
        self.assertTrue(context["can_access_admin"])
        self.assertEqual(context["ai_wizard"], {"scope": "solve"})
        self.assertEqual(context["user_models_options"], ["own"])
        self.assertEqual(context["shared_user_models"], ["shared"])
        self.assertEqual(context["public_user_models"], ["public"])
        self.assertEqual(context["last_update_date"], "2026-01-01")

    def test_render_ai_page_empty_models_skips_selector_and_logs_trigger_error(self):
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(
            is_authenticated=True, is_active=True, pk=1, username="u",
        )
        request.session = {}
        request.user_info = {"userId": "u"}
        request.COOKIES = {"userId": "u"}
        with patch("ai.views._has_page_access", return_value=True), \
                patch("ai.views.AIAppSettings.get_solo",
                      return_value=SimpleNamespace(is_enabled=True)), \
                patch("ai.views._ai_disabled_reason", return_value=None), \
                patch("ai.views.get_available_model_options", return_value=[]), \
                patch("ai.views.trigger_model_health_refresh_async",
                      side_effect=RuntimeError("boom")) as trigger, \
                patch("ai.views._build_model_selector") as selector, \
                patch("ai.views.user_model_options_page",
                      return_value={"own": [], "shared": [], "public": []}), \
                patch("ai.views._get_last_update_date", return_value=None), \
                patch("ai.views.can_access_admin", return_value=False), \
                patch("ai.views.render",
                      return_value=HttpResponse("ok")) as render_mock:
            with self.assertLogs("ai.views", level="ERROR") as logs:
                response = _render_ai_page(request, "ai/chat.html")
        self.assertEqual(response.status_code, 200)
        trigger.assert_called_once()
        selector.assert_not_called()
        self.assertEqual(render_mock.call_args[0][2]["default_model_key"], "")
        self.assertIn("Failed to trigger model health self-heal refresh",
                      "\n".join(logs.output))

    def test_page_views_forward_nid_and_scope(self):
        # chat_view/decide_task_view/find_error_view — только проверяем
        # аргументы _render_ai_page (рендер/доступ подменены).
        for view, path, template, scope, page in (
            (chat_view, "/ai/chat/?nid=5", "ai/chat.html", "chat", "chat"),
            (decide_task_view, "/ai/solve-problem/?nid=5",
             "ai/decide-task.html", "solve", "solve"),
            (find_error_view, "/ai/find-error/?nid=5",
             "ai/find-error.html", "find_error", "find_error"),
        ):
            with self.subTest(view=view.__name__):
                request = self.factory.get(path)
                with patch("ai.views._render_ai_page",
                           return_value=HttpResponse("ok")) as render_page:
                    view(request)
                args, kwargs = render_page.call_args
                self.assertEqual(args[0], request)
                self.assertEqual(args[1], template)
                self.assertEqual(kwargs["extra_context"]["node_id"], "5")
                self.assertEqual(kwargs["wizard_scope"], scope)
                self.assertEqual(kwargs["active_page"], page)


class MyModelViewExtraTests(SimpleTestCase):
    """my_model_*: malformed JSON, не-dict и коды сервиса."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        self.patch = patch("ai.views._has_page_access", return_value=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _post(self, view, body):
        request = self.factory.post(
            "/ai/my-models/", data=body, content_type="application/json",
        )
        request.user = self.user
        request.session = {}
        return view(request)

    def test_save_invalid_json_and_non_dict(self):
        for body in ("not-json", "[]", '"text"'):
            with self.subTest(body=body):
                response = self._post(my_model_save_view, body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.content)["message"],
                                 "Некорректный запрос")

    def test_save_service_status_mapping(self):
        cases = (
            ((False, "Модель не найдена", None), 404),
            ((False, "Ошибка валидации", None), 400),
            ((True, "", 12), 200),
        )
        for result, expected_status in cases:
            with self.subTest(result=result):
                with patch("ai.views.save_user_model", return_value=result):
                    response = self._post(my_model_save_view, "{}")
                self.assertEqual(response.status_code, expected_status)
                payload = json.loads(response.content)
                if expected_status == 200:
                    self.assertEqual(payload, {"ok": True, "id": 12})
                else:
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["message"], result[1])

    def test_delete_invalid_json_and_service_status_mapping(self):
        response = self._post(my_model_delete_view, "not-json")
        self.assertEqual(response.status_code, 400)
        cases = (
            ((False, "Модель не найдена"), 404),
            ((False, "Нельзя удалить"), 400),
            ((True, ""), 200),
        )
        for result, expected_status in cases:
            with self.subTest(result=result):
                with patch("ai.views.delete_user_model", return_value=result):
                    response = self._post(my_model_delete_view, '{"id": 1}')
                self.assertEqual(response.status_code, expected_status)

    def test_access_invalid_json_non_dict_and_service_status_mapping(self):
        for body in ("not-json", "[]"):
            with self.subTest(body=body):
                response = self._post(my_model_access_view, body)
                self.assertEqual(response.status_code, 400)
        cases = (
            ((False, "Модель не найдена"), 404),
            ((False, "Нет прав"), 400),
            ((True, ""), 200),
        )
        for result, expected_status in cases:
            with self.subTest(result=result):
                with patch("ai.views.set_user_model_access",
                           return_value=result) as service:
                    response = self._post(my_model_access_view,
                                          '{"id": 1, "is_public": true}')
                self.assertEqual(response.status_code, expected_status)
                service.assert_called_once()


class TaskInfoExtraTests(TestCase):
    """get_task_info_view: валидация, сессия, re-fetch, чистка, перевод."""

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="taskinfo-extra", password="x", email="t@example.com",
        )

    def _request(self, params=None, user_info=None, session=None):
        request = self.factory.get("/ai/api/task-info/", params or {})
        request.user = self.user
        request.session = session if session is not None else {}
        request.user_info = user_info or {"userId": "taskinfo", "courseID": 1450}
        return get_task_info_view(request)

    def test_requires_access(self):
        request = self.factory.get("/ai/api/task-info/", {"nodeId": "1"})
        request.user = AnonymousUser()
        request.session = {}
        response = get_task_info_view(request)
        self.assertEqual(response.status_code, 403)

    def test_bad_node_id_returns_400(self):
        for value in ("", "abc", None):
            params = {} if value is None else {"nodeId": value}
            with self.subTest(value=value):
                response = self._request(params)
                self.assertEqual(response.status_code, 400)

    @patch("ai.views.fetch_task_info")
    def test_remove_html_false_variants(self, mock_fetch):
        mock_fetch.return_value = {"statement": "ok"}
        for flag in ("false", "0", ""):
            with self.subTest(flag=flag):
                mock_fetch.reset_mock()
                response = self._request({"nodeId": "10", "removeHtmlTags": flag})
                self.assertEqual(response.status_code, 200)
                self.assertIs(mock_fetch.call_args.kwargs["remove_html_tags"], False)

    @patch("ai.views.fetch_task_info")
    def test_session_selection_and_invalid_session(self, mock_fetch):
        mock_fetch.return_value = {"statement": "ok"}
        # query wins & strips
        self._request({"nodeId": "10", "sessionId": "  SID-Q  "})
        self.assertEqual(mock_fetch.call_args.kwargs["session_id"], "SID-Q")
        # request session fallback
        self._request({"nodeId": "10"}, session={"external_session_id": "SESS"})
        self.assertEqual(mock_fetch.call_args.kwargs["session_id"], "SESS")
        # cookie resolver fallback
        with patch("ai.views.resolve_dl_session_id", return_value="COOKIE"):
            self._request({"nodeId": "10"})
        self.assertEqual(mock_fetch.call_args.kwargs["session_id"], "COOKIE")
        # invalid characters rejected before fetch
        mock_fetch.reset_mock()
        for bad in ("a/b", "a\\b", "a\nb", "a b"):
            with self.subTest(bad=bad):
                response = self._request({"nodeId": "10", "sessionId": bad})
                self.assertEqual(response.status_code, 400)
        mock_fetch.assert_not_called()

    @patch("ai.views.fetch_task_info")
    def test_dl_error_mapping(self, mock_fetch):
        from ai.integrations.dl_api_client import (
            DLApiUnavailable, DLForbiddenError, DLServerError,
            DLTaskNotFoundError, DLUnauthorizedError,
        )
        cases = (
            (DLUnauthorizedError(), 401),
            (DLForbiddenError(), 403),
            (DLTaskNotFoundError(), 404),
            (DLApiUnavailable(), 503),
            (DLServerError(), 502),
        )
        for exc, expected in cases:
            with self.subTest(exc=type(exc).__name__):
                mock_fetch.side_effect = exc
                if expected in (401, 403):
                    response = self._request({"nodeId": "10"})
                else:
                    with self.assertLogs("ai.integrations.dl_api_client",
                                         level="WARNING"):
                        response = self._request({"nodeId": "10"})
                self.assertEqual(response.status_code, expected)

    @patch("ai.views.fetch_task_info")
    def test_refetch_without_strip_when_empty_and_strip_server_side(self, mock_fetch):
        mock_fetch.side_effect = [
            {"statement": "   ", "currentStatement": ""},
            {"statement": "<p>Hello</p>", "currentStatement": ""},
        ]
        response = self._request({"nodeId": "10", "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["statement"], "Hello")
        self.assertEqual(mock_fetch.call_count, 2)
        self.assertIsNone(mock_fetch.call_args_list[1].kwargs["remove_html_tags"])
        self.assertEqual(mock_fetch.call_args_list[1].kwargs["course_id"], 1450)

    @patch("ai.views.fetch_task_info")
    def test_refetch_skipped_when_remove_html_false(self, mock_fetch):
        mock_fetch.return_value = {"statement": "", "currentStatement": ""}
        response = self._request({
            "nodeId": "10", "removeHtmlTags": "false", "sessionId": "SID",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_fetch.call_count, 1)

    @patch("ai.views.fetch_task_info")
    def test_refetch_returns_nothing_or_raises_keeps_empty(self, mock_fetch):
        from ai.integrations.dl_api_client import DLServerError
        mock_fetch.side_effect = [
            {"statement": "", "currentStatement": ""},
            {"statement": "   ", "currentStatement": ""},
        ]
        response = self._request({"nodeId": "10", "sessionId": "SID"})
        self.assertEqual(json.loads(response.content)["statement"].strip(), "")

        mock_fetch.side_effect = [
            {"statement": "", "currentStatement": ""},
            DLServerError(),
        ]
        response = self._request({"nodeId": "10", "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["statement"].strip(), "")

    @patch("ai.views.fetch_task_info")
    def test_trailing_solution_button_and_nbsp_cleaned(self, mock_fetch):
        mock_fetch.return_value = {
            "statement": "Hello\u00a0Подсмотреть решение  Подсмотреть решение ",
            "currentStatement": "X Подсмотреть решение",
        }
        response = self._request({
            "nodeId": "10", "removeHtmlTags": "false", "sessionId": "SID",
        })
        data = json.loads(response.content)
        self.assertEqual(data["statement"], "Hello")
        self.assertEqual(data["currentStatement"], "X")

    @patch("ai.views.fetch_task_info")
    def test_translation_for_english_and_french_fallback(self, mock_fetch):
        mock_fetch.return_value = {"statement": "Привет", "currentStatement": ""}
        with patch("ai.views._translate_task_statement",
                   return_value="Hello") as translate:
            response = self._request({
                "nodeId": "10", "sessionId": "SID", "ui_language": "English",
            })
        translate.assert_called_once_with(10, "Привет", "en")
        self.assertEqual(json.loads(response.content)["statement"], "Hello")

        mock_fetch.return_value = {"statement": "", "currentStatement": "Привет"}
        with patch("ai.views._translate_task_statement",
                   return_value="Bonjour") as translate:
            response = self._request({
                "nodeId": "10", "sessionId": "SID", "ui_language": "French",
            })
        translate.assert_called_once_with(10, "Привет", "fr")
        self.assertEqual(json.loads(response.content)["statement"], "Bonjour")

    @patch("ai.views.fetch_task_info")
    def test_russian_ui_language_does_not_translate(self, mock_fetch):
        mock_fetch.return_value = {"statement": "Привет", "currentStatement": ""}
        with patch("ai.views._translate_task_statement") as translate:
            response = self._request({
                "nodeId": "10", "sessionId": "SID", "ui_language": "Русский",
            })
        translate.assert_not_called()
        self.assertEqual(json.loads(response.content)["statement"], "Привет")


class TranslateTaskStatementTests(SimpleTestCase):
    """_translate_task_statement: cache hit, empty fallback not cached."""

    def setUp(self):
        cache.clear()

    def test_translates_and_caches(self):
        with patch("ai.services.auto_translate.translate_text",
                   return_value="TRANSLATED") as translate:
            first = _translate_task_statement(9, "Исходный текст", "en")
            second = _translate_task_statement(9, "Исходный текст", "en")
        self.assertEqual(first, "TRANSLATED")
        self.assertEqual(second, "TRANSLATED")
        translate.assert_called_once_with("Исходный текст", "en")

    def test_empty_translation_returns_original_without_cache(self):
        with patch("ai.services.auto_translate.translate_text", return_value=""):
            self.assertEqual(_translate_task_statement(10, "Оригинал", "fr"),
                             "Оригинал")
        with patch("ai.services.auto_translate.translate_text",
                   return_value="Позже") as translate:
            self.assertEqual(_translate_task_statement(10, "Оригинал", "fr"),
                             "Позже")
        translate.assert_called_once()


class TaskSolutionViewExtraTests(TestCase):
    """get_task_solution_view: валидация, сессии, ошибки DL, успех."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="solution-extra", password="x", email="s@example.com",
        )

    def _post(self, body=None, raw=None, session=None, user=None):
        request = self.factory.post(
            "/ai/api/task-solution/",
            data=raw if raw is not None else json.dumps(body or {}),
            content_type="application/json",
        )
        request.user = user or self.user
        request.session = session if session is not None else {}
        request.user_info = {"userId": "solution-extra"}
        return get_task_solution_view(request)

    def test_method_and_access_guards(self):
        get_request = self.factory.get("/ai/api/task-solution/")
        get_request.user = self.user
        get_request.session = {}
        get_request.user_info = {"userId": "solution-extra"}
        self.assertEqual(get_task_solution_view(get_request).status_code, 405)

        anon_request = self.factory.post(
            "/ai/api/task-solution/", data="{}", content_type="application/json",
        )
        anon_request.user = AnonymousUser()
        anon_request.session = {}
        self.assertEqual(get_task_solution_view(anon_request).status_code, 403)

    def test_invalid_json_and_required_fields(self):
        self.assertEqual(self._post(raw="not-json").status_code, 400)
        cases = (
            ({"fileExtension": ".pas", "sessionId": "S"},
             "taskId обязателен и должен быть числом"),
            ({"taskId": "abc", "fileExtension": ".pas", "sessionId": "S"},
             "taskId обязателен и должен быть числом"),
            ({"taskId": 1, "sessionId": "S"}, "fileExtension обязателен"),
            ({"taskId": 1, "fileExtension": "  ", "sessionId": "S"},
             "fileExtension обязателен"),
            ({"taskId": 1, "fileExtension": ".pas"}, "sessionId обязателен"),
        )
        for body, expected_error in cases:
            with self.subTest(body=body):
                response = self._post(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.content)["error"],
                                 expected_error)

    @patch("ai.views.fetch_task_solution")
    def test_session_fallbacks_and_success(self, mock_fetch):
        mock_fetch.return_value = {"content": "program a;"}
        # body session wins and is stripped
        response = self._post({
            "taskId": 5, "fileExtension": ".pas", "sessionId": "  BODY  ",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"content": "program a;"})
        self.assertEqual(mock_fetch.call_args.args, ("BODY", 5, ".pas"))

        # request session fallback
        self._post({"taskId": 5, "fileExtension": ".pas"},
                   session={"external_session_id": "SESS"})
        self.assertEqual(mock_fetch.call_args.args[0], "SESS")

        # cookie resolver fallback
        with patch("ai.views.resolve_dl_session_id", return_value="COOKIE"):
            self._post({"taskId": 5, "fileExtension": ".pas"})
        self.assertEqual(mock_fetch.call_args.args[0], "COOKIE")

    @patch("ai.views.fetch_task_solution")
    def test_dl_errors_mapped(self, mock_fetch):
        from ai.integrations.dl_api_client import (
            DLApiUnavailable, DLForbiddenError, DLServerError,
            DLTaskNotFoundError, DLUnauthorizedError,
        )
        for exc, expected in (
            (DLUnauthorizedError(), 401), (DLForbiddenError(), 403),
            (DLTaskNotFoundError(), 404), (DLApiUnavailable(), 503),
            (DLServerError(), 502),
        ):
            with self.subTest(exc=type(exc).__name__):
                mock_fetch.side_effect = exc
                if expected in (401, 403):
                    response = self._post({
                        "taskId": 5, "fileExtension": ".pas", "sessionId": "S",
                    })
                else:
                    with self.assertLogs("ai.integrations.dl_api_client",
                                         level="WARNING"):
                        response = self._post({
                            "taskId": 5, "fileExtension": ".pas", "sessionId": "S",
                        })
                self.assertEqual(response.status_code, expected)


class SendSolutionExtraTests(TestCase):
    """send_solution_view: валидация, авто-курс, имя файла, ошибки, лог."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="send-extra", password="x", email="e@example.com",
        )

    def _post(self, body=None, raw=None, session=None):
        request = self.factory.post(
            "/ai/api/send-solution/",
            data=raw if raw is not None else json.dumps(body or {}),
            content_type="application/json",
        )
        request.user = self.user
        request.session = session if session is not None else {}
        request.user_info = {"userId": "send-extra"}
        return send_solution_view(request)

    def _base_body(self, **kwargs):
        body = {
            "sessionId": "SID", "nodeId": 100, "code": "program a;",
            "courseId": 1450, "fileExtension": ".pas",
        }
        body.update(kwargs)
        return body

    def test_invalid_json_and_validation_errors(self):
        self.assertEqual(self._post(raw="not-json").status_code, 400)
        cases = (
            ({"sessionId": "SID", "code": "x", "fileExtension": ".pas"},
             "nodeId обязателен и должен быть числом"),
            ({"sessionId": "SID", "nodeId": "abc", "code": "x",
              "fileExtension": ".pas"},
             "nodeId обязателен и должен быть числом"),
            ({"sessionId": "SID", "nodeId": 1, "code": "  ",
              "fileExtension": ".pas"}, "code обязателен"),
            ({"sessionId": "SID", "nodeId": 1, "code": "x",
              "courseId": "abc", "fileExtension": ".pas"},
             "courseId должен быть числом"),
            ({"sessionId": "SID", "nodeId": 1, "code": "x"}, None),
            ({"nodeId": 1, "code": "x", "fileExtension": ".pas"}, None),
        )
        for body, expected_error in cases:
            with self.subTest(body=body):
                response = self._post(body)
                self.assertEqual(response.status_code, 400)
                if expected_error is not None:
                    self.assertEqual(json.loads(response.content)["error"],
                                     expected_error)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    @patch("ai.services.solution_cache.record_submission")
    @patch("ai.services.solution_cache._update_tree_path")
    def test_invalid_prog_language_id_ignored_and_logged_recorded(
        self, _tree, record_mock, send_mock,
    ):
        send_mock.return_value = {"queueId": 7, "message": "ok"}
        response = self._post(self._base_body(
            progLanguageId="not-an-int", progLanguageName="Pascal",
            delta="d" * 300,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.args[3], ".pas")
        self.assertEqual(len(send_mock.call_args.kwargs["delta"]), 255)
        kwargs = record_mock.call_args.kwargs
        self.assertIsNone(kwargs["programming_language_id"])
        self.assertEqual(kwargs["file_extension"], ".pas")
        self.assertEqual(kwargs["course_id"], 1450)
        self.assertEqual(kwargs["queue_id"], 7)
        from ai.models import AIRequestLog
        log = AIRequestLog.objects.filter(
            source=AIRequestLog.SOURCE_HTTP, mode=AIRequestLog.MODE_TESTING,
            task_node_id=100,
        ).latest("id")
        self.assertEqual(log.message, "program a;")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    @patch("ai.services.solution_cache.record_submission")
    @patch("ai.services.solution_cache._update_tree_path")
    def test_course_id_resolved_from_active_session(self, _tree, _record, send_mock):
        send_mock.return_value = {"queueId": 8, "message": "ok"}
        body = self._base_body()
        body.pop("courseId")
        with patch("ai.admin.arm._resolve_active_course_id_for_session",
                   return_value=(2222, None)):
            response = self._post(body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.kwargs["course_id"], 2222)

        with patch("ai.admin.arm._resolve_active_course_id_for_session",
                   return_value=(None, "нет курса")):
            response = self._post(body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.kwargs["course_id"], 0)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    @patch("ai.services.solution_cache.record_submission")
    @patch("ai.services.solution_cache._update_tree_path")
    def test_file_name_uses_registry_title_for_model_key(
        self, _tree, _record, send_mock,
    ):
        send_mock.return_value = {"queueId": 9, "message": "ok"}
        with patch("ai.model_clients.registry.registry.get",
                   return_value={"title": "Registry Model"}):
            response = self._post(self._base_body(modelKey="Some_Model_Key"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.kwargs["file_name"],
                         "Registry_Model_100.pas")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    @patch("ai.services.solution_cache.record_submission")
    @patch("ai.services.solution_cache._update_tree_path")
    def test_file_name_defaults_to_dlai_when_no_model(
        self, _tree, _record, send_mock,
    ):
        send_mock.return_value = {"queueId": 10, "message": "ok"}
        with patch("ai.services.solution_cache.last_solve_model",
                   return_value=("", "")):
            response = self._post(self._base_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.kwargs["file_name"],
                         "dlai_100.pas")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_dl_send_errors_mapped(self, send_mock):
        from ai.integrations.dl_api_client import (
            DLApiUnavailable, DLServerError, DLUnauthorizedError,
        )
        for exc, expected in (
            (DLUnauthorizedError(), 401),
            (DLApiUnavailable(), 503),
            (DLServerError(), 502),
        ):
            with self.subTest(exc=type(exc).__name__):
                send_mock.side_effect = exc
                if expected == 401:
                    response = self._post(self._base_body())
                else:
                    with self.assertLogs("ai.integrations.dl_api_client",
                                         level="WARNING"):
                        response = self._post(self._base_body())
                self.assertEqual(response.status_code, expected)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_statistics_failure_does_not_break_response(self, send_mock):
        send_mock.return_value = {"queueId": 11, "message": "ok"}
        with patch("ai.views.get_user_identity_for_log",
                   side_effect=RuntimeError("identity boom")):
            with self.assertLogs("ai.views", level="ERROR") as logs:
                response = self._post(self._base_body())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["queueId"], 11)
        self.assertIn("Failed to record solution submission for node 100",
                      "\n".join(logs.output))


class SolutionResultExtraTests(TestCase):
    """get_solution_result_view: сессия, finished=false, сбор FindErrorCase,
    проглатывание ошибок учёта, ошибки DL."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="result-extra", password="x", email="r@example.com",
        )

    def _post(self, body=None, raw=None, session=None):
        request = self.factory.post(
            "/ai/api/get-solution-result/",
            data=raw if raw is not None else json.dumps(body or {}),
            content_type="application/json",
        )
        request.user = self.user
        request.session = session if session is not None else {}
        request.user_info = {"userId": "result-extra"}
        return get_solution_result_view(request)

    def test_invalid_json_and_required_fields(self):
        self.assertEqual(self._post(raw="not-json").status_code, 400)
        cases = (
            ({"sessionId": "SID"}, "queueId обязателен и должен быть числом"),
            ({"queueId": "abc", "sessionId": "SID"},
             "queueId обязателен и должен быть числом"),
            ({"queueId": 42}, "sessionId обязателен"),
        )
        for body, expected_error in cases:
            with self.subTest(body=body):
                response = self._post(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.content)["error"],
                                 expected_error)

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_session_fallback_from_request_session(self, poll):
        poll.return_value = {"isFinished": False}
        response = self._post({"queueId": 42}, session={"external_session_id": "SESS"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(poll.call_args.args, ("SESS", 42))

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_unfinished_does_not_record_result(self, poll):
        poll.return_value = {"isFinished": False, "comment": ""}
        with patch("ai.services.solution_cache.record_result") as record:
            response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        record.assert_not_called()

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_finished_without_cache_solution_does_not_collect(self, poll):
        poll.return_value = {"isFinished": True, "comment": "failed"}
        with patch("ai.services.solution_cache.record_result",
                   return_value=(None, None, False)), \
                patch("ai.services.find_error_collector.collect_from_task_solution") as collect:
            response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        collect.assert_not_called()

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_solved_does_not_fetch_failed_tests(self, poll):
        poll.return_value = {"isFinished": True,
                             "comment": "Все тесты успешно пройдены"}
        solution = SimpleNamespace(course_id=1450)
        with patch("ai.services.solution_cache.record_result",
                   return_value=(solution, "solved", True)), \
                patch("ai.services.dl_test_data.fetch_failed_test_data") as fetch_tests, \
                patch("ai.services.find_error_collector.collect_from_task_solution") as collect:
            response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        fetch_tests.assert_not_called()
        collect.assert_not_called()

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_failed_collects_find_error_case_with_tests(self, poll):
        poll.return_value = {"isFinished": True, "comment": "не пройден 1-й тест"}
        solution = SimpleNamespace(course_id=1450)
        tests = [{"test_number": 1, "input": "1", "expected_output": "2"}]
        with patch("ai.services.solution_cache.record_result",
                   return_value=(solution, "failed", False)) as record, \
                patch("ai.services.dl_test_data.fetch_failed_test_data",
                      return_value=tests) as fetch_tests, \
                patch("ai.services.find_error_collector.collect_from_task_solution") as collect:
            response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        record.assert_called_once_with(42, "не пройден 1-й тест")
        fetch_tests.assert_called_once_with("SID", 42, "не пройден 1-й тест")
        kwargs = collect.call_args.kwargs
        self.assertIs(collect.call_args.args[0], solution)
        self.assertEqual(kwargs["course_id"], 1450)
        self.assertEqual(json.loads(kwargs["dl_test_data"]), tests)

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_failed_test_data_fetch_error_is_logged_and_empty(self, poll):
        poll.return_value = {"isFinished": True, "comment": "не пройден"}
        solution = SimpleNamespace(course_id=1)
        with patch("ai.services.solution_cache.record_result",
                   return_value=(solution, "failed", False)), \
                patch("ai.services.dl_test_data.fetch_failed_test_data",
                      side_effect=RuntimeError("dl test data down")), \
                patch("ai.services.find_error_collector.collect_from_task_solution") as collect:
            with self.assertLogs("ai.views", level="ERROR") as logs:
                response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        collect.assert_called_once()
        self.assertEqual(collect.call_args.kwargs["dl_test_data"], "")
        self.assertIn("Не удалось получить данные теста DL (queue 42)",
                      "\n".join(logs.output))

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_collect_failure_is_logged(self, poll):
        poll.return_value = {"isFinished": True, "comment": "не пройден"}
        solution = SimpleNamespace(course_id=1)
        with patch("ai.services.solution_cache.record_result",
                   return_value=(solution, "failed", False)), \
                patch("ai.services.dl_test_data.fetch_failed_test_data",
                      return_value=[]), \
                patch("ai.services.find_error_collector.collect_from_task_solution",
                      side_effect=RuntimeError("collect boom")):
            with self.assertLogs("ai.views", level="ERROR") as logs:
                response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Не удалось сохранить FindErrorCase (solve_dl, queue 42)",
                      "\n".join(logs.output))

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_record_result_failure_is_logged(self, poll):
        poll.return_value = {"isFinished": True, "comment": "failed"}
        with patch("ai.services.solution_cache.record_result",
                   side_effect=RuntimeError("record boom")):
            with self.assertLogs("ai.views", level="ERROR") as logs:
                response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Failed to record solution result for queue 42",
                      "\n".join(logs.output))

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_dl_poll_errors_mapped(self, poll):
        from ai.integrations.dl_api_client import (
            DLApiUnavailable, DLServerError, DLTaskNotFoundError,
            DLUnauthorizedError,
        )
        for exc, expected in (
            (DLUnauthorizedError(), 401), (DLTaskNotFoundError(), 404),
            (DLApiUnavailable(), 503), (DLServerError(), 502),
        ):
            with self.subTest(exc=type(exc).__name__):
                poll.side_effect = exc
                if expected == 401:
                    response = self._post({"queueId": 42, "sessionId": "SID"})
                else:
                    with self.assertLogs("ai.integrations.dl_api_client",
                                         level="WARNING"):
                        response = self._post({"queueId": 42,
                                               "sessionId": "SID"})
                self.assertEqual(response.status_code, expected)


class DLTestDataExtraTests(TestCase):
    """get_dl_test_data_view: malformed JSON, не-dict, AI-disabled, session."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="dltest-extra", password="x", email="d@example.com",
        )

    def _post(self, body=None, raw=None, session=None, user_info=None):
        request = self.factory.post(
            "/ai/api/dl-test-data/",
            data=raw if raw is not None else json.dumps(body or {}),
            content_type="application/json",
        )
        request.user = self.user
        request.session = session if session is not None else {}
        request.user_info = user_info or {"userId": "dltest-extra"}
        return get_dl_test_data_view(request)

    def test_invalid_json_and_non_dict(self):
        for raw in ("not-json", "[]", '"text"'):
            with self.subTest(raw=raw):
                response = self._post(raw=raw)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", json.loads(response.content))

    def test_ai_disabled_returns_403(self):
        response = self._post(
            {"queueId": 42, "sessionId": "SID"},
            user_info={"userId": "student", "canUseAi": False},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("запрещено", json.loads(response.content)["error"])

    @patch("ai.services.dl_test_data.fetch_failed_test_data")
    def test_session_fallback_from_request_session(self, fetch_tests):
        fetch_tests.return_value = []
        response = self._post(
            {"queueId": 42},
            session={"external_session_id": "SESS"},
        )
        self.assertEqual(response.status_code, 200)
        fetch_tests.assert_called_once_with("SESS", 42, "")


class TranscribeAudioExtraTests(TestCase):
    """transcribe_audio: доступ, валидация файла, успех/ошибки распознавания."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.admin = self.user_model.objects.create_superuser(
            username="transcribe-admin", password="x", email="tr@example.com",
        )
        self.plain = self.user_model.objects.create_user(
            username="transcribe-plain", password="x",
        )

    def _post(self, *, user=None, audio=None, data=None, method="post"):
        request = getattr(self.factory, method)("/ai/api/transcribe/",
                                                data=data or {})
        request.user = user or self.admin
        if audio is not None:
            request.FILES["audio"] = audio
        return transcribe_audio(request)

    @contextmanager
    def _fake_audio(self, *, recognize_result="hello",
                    recognize_error=None, from_file_error=None):
        import speech_recognition as sr
        with patch("pydub.AudioSegment") as seg, \
                patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="/bin/ffmpeg"), \
                patch.object(sr, "Recognizer") as recognizer_cls, \
                patch.object(sr, "AudioFile"):
            if from_file_error is not None:
                seg.from_file.side_effect = from_file_error
            else:
                seg.from_file.return_value = MagicMock()
            recognizer = recognizer_cls.return_value
            recognizer.record.return_value = "AUDIO_DATA"
            if recognize_error is not None:
                recognizer.recognize_google.side_effect = recognize_error
            else:
                recognizer.recognize_google.return_value = recognize_result
            yield seg, recognizer

    def test_access_and_method_guards(self):
        request = self.factory.post("/ai/api/transcribe/")
        request.user = self.plain
        response = transcribe_audio(request)
        self.assertEqual(response.status_code, 403)

        response = self._post(method="get")
        self.assertEqual(response.status_code, 405)

    def test_missing_file_returns_success_false(self):
        response = self._post(data={"language": "Russian"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content),
                         {"success": False, "error": "No audio file provided"})

    @override_settings(AI_TRANSCRIBE_MAX_SIZE_MB=0)
    def test_oversized_file_rejected(self):
        audio = SimpleUploadedFile("a.webm", b"123", content_type="audio/webm")
        response = self._post(audio=audio)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertIn("Audio file too large", payload["error"])

    def test_unsupported_content_type_and_extension_rejected(self):
        audio = SimpleUploadedFile("a.webm", b"123", content_type="text/plain")
        response = self._post(audio=audio)
        self.assertIn("Unsupported audio format", json.loads(response.content)["error"])

        audio = SimpleUploadedFile("a.txt", b"123",
                                   content_type="application/octet-stream")
        response = self._post(audio=audio)
        self.assertIn("Unsupported file extension", json.loads(response.content)["error"])

    def test_success_recognizes_and_maps_language(self):
        cases = (
            ("Russian", "ru-RU"),
            ("English", "en-US"),
            ("French", "fr-FR"),
            ("Other", "en-US"),
        )
        for language, expected_code in cases:
            with self.subTest(language=language):
                audio = SimpleUploadedFile("a.webm", b"123",
                                           content_type="audio/webm")
                with self._fake_audio(recognize_result="текст") as (_, recognizer):
                    response = self._post(audio=audio,
                                          data={"language": language})
                payload = json.loads(response.content)
                self.assertTrue(payload["success"])
                self.assertEqual(payload["text"], "текст")
                recognizer.recognize_google.assert_called_once_with(
                    "AUDIO_DATA", language=expected_code,
                )

    def test_unknown_value_and_request_errors(self):
        import speech_recognition as sr

        class _Unknown(Exception):
            pass

        audio = SimpleUploadedFile("a.webm", b"123", content_type="audio/webm")
        with patch.object(sr, "UnknownValueError", _Unknown), \
                self._fake_audio(recognize_error=_Unknown()):
            response = self._post(audio=audio)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error"], "Не удалось разобрать речь")

        audio = SimpleUploadedFile("a.webm", b"123", content_type="audio/webm")
        with self._fake_audio(recognize_error=sr.RequestError("network down")):
            response = self._post(audio=audio)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertIn("Ошибка сервиса распознавания", payload["error"])
        self.assertIn("network down", payload["error"])

    def test_conversion_error_returns_json_and_cleans_temp_file(self):
        audio = SimpleUploadedFile("a.webm", b"123", content_type="audio/webm")
        with patch("ai.views.os.unlink", wraps=os.unlink) as unlink_mock, \
                self._fake_audio(from_file_error=RuntimeError("ffmpeg boom")):
            response = self._post(audio=audio)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertIn("ffmpeg boom", payload["error"])
        # tempfile при первой инициализации пробует os.unlink в gettempdir —
        # считаем только удаление нашего загруженного .webm.
        unlinked = [
            call.args[0] for call in unlink_mock.call_args_list
            if call.args and str(call.args[0]).endswith(".webm")
        ]
        self.assertEqual(len(unlinked), 1)
        self.assertFalse(os.path.exists(unlinked[0]))

    def test_generic_recognition_error_returned(self):
        audio = SimpleUploadedFile("a.webm", b"123", content_type="audio/webm")
        with self._fake_audio(recognize_error=RuntimeError("recognizer boom")):
            response = self._post(audio=audio)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertIn("recognizer boom", payload["error"])


class JsonBodyGuardsExtraTests(TestCase):
    """Не-dict JSON-тела и нестроковый sessionId не роняют DL/my-model view."""

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="json-guard", password="x",
        )

    def _post(self, path, raw):
        request = self.factory.post(
            path, data=raw, content_type="application/json",
        )
        request.user = self.user
        request.session = {}
        return request

    def test_non_dict_json_returns_400(self):
        from unittest.mock import patch as _patch
        from ai import views as views_mod

        cases = (
            (my_model_delete_view, "/ai/api/my-models/delete/"),
            (get_task_solution_view, "/ai/api/get-task-solution/"),
            (send_solution_view, "/ai/api/send-solution/"),
            (get_solution_result_view, "/ai/api/get-solution-result/"),
        )
        with _patch("ai.views._has_page_access", return_value=True), \
                _patch("ai.views._ai_disabled_reason", return_value=""):
            for view, path in cases:
                with self.subTest(view=view.__name__):
                    response = view(self._post(path, "[]"))
                    self.assertEqual(response.status_code, 400)

    def test_non_string_session_id_is_ignored(self):
        with patch("ai.views._has_page_access", return_value=True), \
                patch("ai.views.dl_error_response",
                      return_value=HttpResponse("dl-error", status=400)), \
                patch("ai.integrations.dl_api_client.fetch_task_solution",
                      side_effect=ValueError("no session")) as fetch, \
                patch("ai.views.resolve_dl_session_id", return_value=""):
            request = self._post(
                "/ai/api/get-task-solution/",
                json.dumps({
                    "taskId": 1, "fileExtension": ".py", "sessionId": 123,
                }),
            )
            response = get_task_solution_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("sessionId", json.loads(response.content)["error"])
        fetch.assert_not_called()
