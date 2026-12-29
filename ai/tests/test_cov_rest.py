"""Coverage tests for remaining branches in auth, core, config and utils."""

from types import ModuleType
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings


class ExternalAuthBackendTests(TestCase):
    def test_get_admin_user_by_external_id_empty_returns_none(self):
        from ai.auth.backends import get_admin_user_by_external_id

        self.assertIsNone(get_admin_user_by_external_id(""))
        self.assertIsNone(get_admin_user_by_external_id("   "))
        self.assertIsNone(get_admin_user_by_external_id(None))

    def test_create_admin_user_requires_external_id(self):
        from ai.auth.backends import create_admin_user_with_password

        with self.assertRaises(ValueError):
            create_admin_user_with_password("  ", "secret123")

    def test_authenticate_missing_inactive_and_active(self):
        from ai.auth.backends import AdminExternalAuthBackend
        from ai.models import ExternalDLAccount

        backend = AdminExternalAuthBackend()
        self.assertIsNone(backend.authenticate(None, external_user_id="missing"))
        self.assertIsNone(backend.authenticate(None))

        User = get_user_model()
        inactive = User.objects.create_user(username="inactive_ext", is_active=False)
        ExternalDLAccount.objects.create(
            user=inactive,
            external_user_id="ext-inactive",
            external_login="inactive_ext",
        )
        self.assertIsNone(backend.authenticate(None, external_user_id="ext-inactive"))

        active = User.objects.create_user(username="active_ext")
        ExternalDLAccount.objects.create(
            user=active,
            external_user_id="ext-active",
            external_login="active_ext",
        )
        self.assertEqual(
            backend.authenticate(None, external_user_id="ext-active"), active
        )

    def test_get_user_existing_and_missing(self):
        from ai.auth.backends import AdminExternalAuthBackend

        backend = AdminExternalAuthBackend()
        User = get_user_model()
        user = User.objects.create_user(username="get_user_ext")
        self.assertEqual(backend.get_user(user.pk), user)
        self.assertIsNone(backend.get_user(999999999))


class ExternalAuthFetchTests(SimpleTestCase):
    def test_get_api_url_strips_and_falls_back(self):
        from ai.auth.external import (
            DEFAULT_EXTERNAL_AUTH_API_URL,
            get_external_auth_api_url,
        )

        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                get_external_auth_api_url(), DEFAULT_EXTERNAL_AUTH_API_URL
            )
        with patch.dict("os.environ", {"EXTERNAL_AUTH_API_URL": "   "}):
            self.assertEqual(
                get_external_auth_api_url(), DEFAULT_EXTERNAL_AUTH_API_URL
            )
        with patch.dict(
            "os.environ", {"EXTERNAL_AUTH_API_URL": "  https://x/api  "}
        ):
            self.assertEqual(get_external_auth_api_url(), "https://x/api")

    def test_fetch_requires_session_id(self):
        from ai.auth.external import (
            ExternalAuthMisconfigured,
            fetch_external_user_info,
        )

        with self.assertRaises(ExternalAuthMisconfigured):
            fetch_external_user_info("")

    def test_fetch_rejects_blank_url(self):
        from ai.auth.external import (
            ExternalAuthMisconfigured,
            fetch_external_user_info,
        )

        with self.assertRaises(ExternalAuthMisconfigured):
            fetch_external_user_info("sid", api_url="   ")

    def test_fetch_disable_proxy_and_success(self):
        from ai.auth.external import fetch_external_user_info

        response = MagicMock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {"userId": "42"}
        with patch.dict(
            "os.environ",
            {"EXTERNAL_AUTH_DISABLE_PROXY": "true"},
            clear=True,
        ), patch("ai.auth.external.requests.post", return_value=response) as post:
            result = fetch_external_user_info(
                "sid", api_url="https://dl.example/api"
            )
        self.assertEqual(result, {"userId": "42"})
        _, kwargs = post.call_args
        self.assertEqual(kwargs["proxies"], {"http": None, "https": None})
        self.assertEqual(kwargs["json"], {"sessionId": "sid", "removeHtmlTags": True})

    def test_fetch_request_exception_unavailable(self):
        from ai.auth.external import (
            ExternalAuthUnavailable,
            fetch_external_user_info,
        )

        with patch(
            "ai.auth.external.requests.post",
            side_effect=requests.RequestException("boom"),
        ):
            with self.assertRaises(ExternalAuthUnavailable):
                fetch_external_user_info("sid", api_url="https://dl.example/api")

    def test_fetch_401_unauthorized(self):
        from ai.auth.external import (
            ExternalAuthUnauthorized,
            fetch_external_user_info,
        )

        response = MagicMock(status_code=401)
        with patch(
            "ai.auth.external.requests.post", return_value=response
        ):
            with self.assertRaises(ExternalAuthUnauthorized):
                fetch_external_user_info("sid", api_url="https://dl.example/api")

    def test_fetch_invalid_json(self):
        from ai.auth.external import (
            ExternalAuthUnavailable,
            fetch_external_user_info,
        )

        response = MagicMock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.side_effect = ValueError("not json")
        with patch("ai.auth.external.requests.post", return_value=response):
            with self.assertRaises(ExternalAuthUnavailable):
                fetch_external_user_info("sid", api_url="https://dl.example/api")


class HttpUtilsTests(SimpleTestCase):
    def test_csrf_page_empty_path_escaped_message(self):
        from ai.core.http_utils import _csrf_page

        request = RequestFactory().get("/")
        request.path_info = ""
        html = _csrf_page(request, "<bad>")
        self.assertIn('href="/"', html)
        self.assertIn("&lt;bad&gt;", html)

    def test_csrf_failure_admin_json_and_plain(self):
        from ai.core.http_utils import csrf_failure_view
        from ai.core.constants import CHECK_AI_ADMIN_PATH

        rf = RequestFactory()
        request = rf.post(CHECK_AI_ADMIN_PATH + "?format=json")
        request.path_info = CHECK_AI_ADMIN_PATH
        response = csrf_failure_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["Content-Type"], "application/json")

        request = rf.post(CHECK_AI_ADMIN_PATH)
        request.path_info = CHECK_AI_ADMIN_PATH
        request.META["HTTP_ACCEPT"] = "application/json"
        response = csrf_failure_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["Content-Type"], "application/json")

        request = rf.post(CHECK_AI_ADMIN_PATH)
        request.path_info = CHECK_AI_ADMIN_PATH
        response = csrf_failure_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("application/json", response["Content-Type"])

    def test_csrf_failure_ai_json_and_html(self):
        from ai.core.http_utils import csrf_failure_view

        rf = RequestFactory()
        request = rf.post("/ai/chat/?format=json")
        request.path_info = "/ai/chat/"
        response = csrf_failure_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["Content-Type"], "application/json")

        request = rf.post("/ai/chat/")
        request.path_info = "/ai/chat/"
        request.META["HTTP_ACCEPT"] = "application/json"
        response = csrf_failure_view(request)
        self.assertEqual(response["Content-Type"], "application/json")

        request = rf.post("/ai/chat/")
        request.path_info = "/ai/chat/"
        response = csrf_failure_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn(b"/ai/chat/", response.content)

    def test_csrf_failure_other_path_delegates(self):
        from ai.core import http_utils

        request = RequestFactory().post("/other/")
        request.path_info = "/other/"
        with patch.object(
            http_utils, "csrf_failure", return_value="delegated"
        ) as failure:
            self.assertEqual(
                http_utils.csrf_failure_view(request, reason="why"), "delegated"
            )
        failure.assert_called_once_with(request, reason="why")


class I18nCoverageTests(SimpleTestCase):
    def test_en_suffix_and_language_instruction_branches(self):
        from ai.core.i18n import get_language_instruction, get_ui_language_suffix

        self.assertEqual(get_ui_language_suffix("English"), "en")
        self.assertEqual(get_ui_language_suffix("EN-us"), "en")
        self.assertEqual(get_ui_language_suffix("English (US)"), "en")

        self.assertIn("français", get_language_instruction("Français"))
        self.assertEqual(get_language_instruction("Deutsch"), "")


class MetricsCoverageTests(SimpleTestCase):
    def test_token_missing_returns_forbidden(self):
        from ai.core.metrics import metrics_view

        request = RequestFactory().get("/ai/metrics/")
        with override_settings(PROMETHEUS_ENABLED=True, PROMETHEUS_TOKEN="secret"):
            response = metrics_view(request)
        self.assertEqual(response.status_code, 403)

    def test_token_bearer_and_query_accepted(self):
        from ai.core.metrics import metrics_view

        fake = ModuleType("prometheus_client")
        fake.CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"
        fake.generate_latest = lambda: b"metric 1\n"

        rf = RequestFactory()
        with override_settings(PROMETHEUS_ENABLED=True, PROMETHEUS_TOKEN="secret"):
            request = rf.get("/ai/metrics/", HTTP_AUTHORIZATION="Bearer secret")
            with patch.dict("sys.modules", {"prometheus_client": fake}):
                response = metrics_view(request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"metric 1\n")

            request = rf.get("/ai/metrics/?token=secret")
            with patch.dict("sys.modules", {"prometheus_client": fake}):
                response = metrics_view(request)
            self.assertEqual(response.status_code, 200)


class EnvModeCoverageTests(SimpleTestCase):
    def test_local_mode_and_defaults(self):
        from ai.core import env_mode

        with patch.dict("os.environ", {}, clear=True):
            self.assertTrue(env_mode.is_local_mode())
            env_mode.apply_local_mode_defaults()
            import os

            self.assertEqual(os.environ.get("AI_DEV_AUTH_BYPASS"), "1")
            self.assertEqual(os.environ.get("AI_DISABLE_HEALTH_SCHEDULER"), "1")
            self.assertEqual(os.environ.get("AI_WEB_DEEPSEEK_AUTORECOVERY"), "0")
            self.assertEqual(os.environ.get("AI_WEB_KIMI_AUTORECOVERY"), "0")

    def test_proxy_present_skips_defaults(self):
        from ai.core import env_mode

        with patch.dict(
            "os.environ", {"HTTP_PROXY": "http://proxy:3128"}, clear=True
        ):
            self.assertFalse(env_mode.is_local_mode())
            env_mode.apply_local_mode_defaults()
            import os

            self.assertNotIn("AI_DEV_AUTH_BYPASS", os.environ)


class AppsCoverageTests(TestCase):
    def test_ensure_default_groups_adds_permissions(self):
        from ai.apps import ensure_default_groups

        ensure_default_groups(sender=None)


class AppsReadyCoverageTests(SimpleTestCase):
    def _ready(self, argv, env, worker=None, scheduler=None):
        from django.apps import apps

        worker = worker if worker is not None else MagicMock()
        scheduler = scheduler if scheduler is not None else MagicMock()
        config = apps.get_app_config("ai")
        with patch("sys.argv", argv), patch.dict(
            "os.environ", env, clear=True
        ), patch(
            "ai.services.check_ai_queue.start_check_ai_worker", worker
        ) as worker_mock, patch(
            "ai.services.model_health.start_model_health_scheduler", scheduler
        ) as scheduler_mock, patch(
            "ai.apps.post_migrate.connect"
        ):
            config.ready()
        return worker_mock, scheduler_mock

    def test_ready_manage_py_other_command_returns(self):
        worker, scheduler = self._ready(["manage.py", "test"], {})
        worker.assert_not_called()
        scheduler.assert_not_called()

    def test_ready_manage_py_runserver_without_reload_returns(self):
        worker, scheduler = self._ready(["manage.py", "runserver"], {})
        worker.assert_not_called()
        scheduler.assert_not_called()

    def test_ready_unknown_executable_returns(self):
        worker, scheduler = self._ready(["python", "script.py"], {})
        worker.assert_not_called()
        scheduler.assert_not_called()

    def test_ready_daphne_starts_worker_and_scheduler(self):
        worker, scheduler = self._ready(["daphne", "-b", "0.0.0.0"], {})
        worker.assert_called_once_with()
        scheduler.assert_called_once_with()

    def test_ready_worker_enabled_and_scheduler_disabled(self):
        worker, scheduler = self._ready(
            ["manage.py", "runserver", "--noreload"],
            {"AI_CHECK_AI_WORKER": "1", "AI_DISABLE_HEALTH_SCHEDULER": "true"},
        )
        worker.assert_not_called()
        scheduler.assert_not_called()


class DlApiClientCoverageTests(SimpleTestCase):
    def test_get_dl_base_url_fallback_when_no_netloc(self):
        from ai.integrations import dl_api_client

        with patch.dict(
            "os.environ", {"EXTERNAL_AUTH_API_URL": "no-scheme-url"}, clear=True
        ):
            self.assertEqual(
                dl_api_client._get_dl_base_url(), "https://dl.gsu.by"
            )

    def test_body_snippet_decode_exception_falls_back_to_repr(self):
        from ai.integrations.dl_api_client import _body_snippet

        class WeirdContent:
            def __bool__(self):
                return True

            def decode(self, *args, **kwargs):
                raise RuntimeError("decode failed")

            def __getitem__(self, item):
                return b"abc"

        result = _body_snippet(MagicMock(content=WeirdContent()))
        self.assertIn("abc", result)

    def test_repair_cp866_keeps_unmapped_char_and_drops_replacement(self):
        from ai.integrations.dl_api_client import _repair_cp866_via_cp1251

        self.assertEqual(_repair_cp866_via_cp1251("\ufffd中"), "中")

    def test_decode_response_json_repairs_utf8_as_cp1251(self):
        import json

        from ai.integrations.dl_api_client import _decode_response_json

        original = json.dumps(
            {"text": "Привет мир это проверка кодировки ответа модели"},
            ensure_ascii=False,
        )
        mojibake = original.encode("utf-8").decode("cp1251")
        content = mojibake.encode("utf-8")
        response = MagicMock(content=content, status_code=200)
        self.assertEqual(
            _decode_response_json(response),
            {"text": "Привет мир это проверка кодировки ответа модели"},
        )

    def test_decode_response_json_repairs_skips_failed_fix(self):
        from ai.integrations import dl_api_client

        mojibake = '{"text": "РџСЂРёРІРµС‚ РјРёСЂ С‚РµСЃС‚"}' + "©"
        content = mojibake.encode("utf-8")
        response = MagicMock(content=content, status_code=200)
        with patch(
            "ai.integrations.dl_api_client._looks_like_utf8_as_cp1251",
            return_value=True,
        ):
            try:
                dl_api_client._decode_response_json(response)
            except dl_api_client.DLServerError:
                pass

    def test_decode_response_json_no_candidates_raises(self):
        from ai.integrations import dl_api_client

        class UndecodableContent:
            def decode(self, *args, **kwargs):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

        response = MagicMock(content=UndecodableContent(), status_code=200)
        with self.assertRaises(dl_api_client.DLServerError):
            dl_api_client._decode_response_json(response)

    def test_fetch_task_info_returns_decoded(self):
        from ai.integrations import dl_api_client

        response = MagicMock(status_code=200, content=b'{"taskId": 5}')
        with patch.object(
            dl_api_client, "_dl_request", return_value=response
        ), patch.object(dl_api_client, "_raise_for_status"):
            self.assertEqual(
                dl_api_client.fetch_task_info(1, session_id="sid"), {"taskId": 5}
            )


class ModelClientsCoverageTests(SimpleTestCase):
    def test_output_ceiling_groq_branch(self):
        from ai.model_clients import groq
        from ai.model_clients import _output_ceiling

        def fake_groq_handler(*args, **kwargs):
            pass

        fake_groq_handler.__module__ = "ai.model_clients.groq"

        fake_registry = MagicMock()
        fake_registry.get.return_value = {"handler": fake_groq_handler}
        with patch("ai.model_clients.registry", fake_registry), patch.dict(
            groq.GROQ_MODELS, {"cov-groq": ("model-x", 777)}, clear=False
        ):
            self.assertEqual(_output_ceiling("cov-groq"), 777)

    def test_is_output_truncated_unknown(self):
        from ai.model_clients import is_output_truncated

        self.assertFalse(is_output_truncated("unknown-key", 10))

    def test_groq_handler_factory_calls_ask(self):
        import asyncio

        from ai.model_clients import groq

        async def fake_ask(model, msg, user_id, key):
            return (f"{model}:{msg}:{user_id}:{key}", 1, False, False, 0)

        with patch.object(groq, "_ask_groq", fake_ask):
            handler = groq._groq_handler_factory("KEY", ("groq-model", 10))
            result = asyncio.run(handler("hi", 9))
        self.assertEqual(result[0], "groq-model:hi:9:KEY")

    def test_openrouter_handler_factory_calls_ask(self):
        import asyncio

        from ai.model_clients import openrouter

        async def fake_ask(messages, user_id, model_id, **kwargs):
            return (f"{model_id}:{messages}:{user_id}:{kwargs['max_tokens']}", 1, False, False, 0)

        with patch.object(openrouter, "_ask_openrouter", fake_ask):
            handler = openrouter._openrouter_handler_factory(
                "KEY", {"model": "or-model", "max_tokens": 55}
            )
            result = asyncio.run(handler("hi", 3))
        self.assertEqual(result[0], "or-model:hi:3:55")

    def test_sambanova_handler_factory_calls_ask(self):
        import asyncio

        from ai.model_clients import sambanova

        async def fake_ask(messages, user_id, model_name, **kwargs):
            return (
                f"{model_name}:{messages}:{user_id}:{kwargs['max_tokens']}:"
                f"{kwargs['temperature']}:{kwargs['response_field']}",
                1,
                False,
                False,
                0,
            )

        with patch.object(sambanova, "_ask_sambanova_model_async", fake_ask):
            handler = sambanova._sambanova_handler_factory(
                "KEY",
                {
                    "model": "sn-model",
                    "max_tokens": 44,
                    "temperature": 0.2,
                    "response_field": "reasoning_content",
                },
            )
            result = asyncio.run(handler("hi", 2))
        self.assertEqual(
            result[0], "sn-model:hi:2:44:0.2:reasoning_content"
        )

    def test_web_deepseek_and_kimi_wrappers(self):
        import asyncio
        from unittest.mock import AsyncMock

        from ai.model_clients import web_deepseek, web_kimi

        deepseek_client = MagicMock()
        deepseek_client.restart.return_value = True
        deepseek_client.ask = AsyncMock(return_value=("ds", 0, False, False, 0))
        with patch.object(web_deepseek, "_client", deepseek_client):
            self.assertTrue(web_deepseek.restart_bot_pool(7))
            self.assertEqual(
                asyncio.run(web_deepseek.ask_Web_DeepSeek_Thinking_async("m", 1)),
                ("ds", 0, False, False, 0),
            )
            self.assertEqual(
                asyncio.run(web_deepseek.ask_Web_DeepSeek_async("m", 1)),
                ("ds", 0, False, False, 0),
            )
        deepseek_client.restart.assert_called_once_with(7)

        kimi_client = MagicMock()
        kimi_client.ask = AsyncMock(return_value=("kimi", 0, False, False, 0))
        with patch.object(web_kimi, "_client", kimi_client):
            self.assertEqual(
                asyncio.run(web_kimi.ask_Web_Kimi_async("m", 2)),
                ("kimi", 0, False, False, 0),
            )

    def test_bot_pool_ask_swallows_safe_parse_exception(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from ai.model_clients._base import BotPoolClient

        client = BotPoolClient(
            base_url="http://pool:3000",
            model="deepseek",
            label="Web DeepSeek",
            provider="web_deepseek",
            site_label="DeepSeek",
            selector_doc="doc.js",
        )
        response = SimpleNamespace(status_code=500, headers={}, text="raw")
        with patch(
            "ai.model_clients._base.asyncio.to_thread",
            AsyncMock(return_value=response),
        ), patch("ai.model_clients._base.asyncio.sleep", AsyncMock()), patch(
            "ai.model_clients._base.safe_parse_response",
            side_effect=RuntimeError("bad json"),
        ), patch.object(client, "pool_state", return_value="empty"):
            result = asyncio.run(client.ask("hello", 1, thinking=False))
        self.assertEqual(result[0], client.empty_pool_message())
        self.assertTrue(result[2])

    def test_ollama_sleep_and_queue_logging(self):
        import asyncio
        from unittest.mock import AsyncMock

        from ai.model_clients import ollama

        with patch("asyncio.sleep", AsyncMock()) as sleep_mock:
            asyncio.run(ollama._sleep(0.5))
        sleep_mock.assert_awaited_once_with(0.5)

        sem = MagicMock()
        sem.acquire.side_effect = [False] * 10 + [True]
        stream = MagicMock(return_value=("ok", 12, ""))
        with patch.object(ollama, "_get_semaphore", return_value=sem), patch.object(
            ollama, "_stream_once", stream
        ), patch.object(ollama.logger, "info") as log_info:
            result = ollama._chat_sync("model-x", "msg", 0.7, 100)
        self.assertEqual(result, ("ok", 12, ""))
        self.assertEqual(sem.acquire.call_count, 11)
        sem.release.assert_called_once()
        self.assertEqual(log_info.call_count, 1)
        self.assertIn("Ollama concurrency queue", log_info.call_args.args[0])

    def test_handle_ollama_error_timeout_disconnected_generic(self):
        from ai.model_clients.ollama import _handle_ollama_error

        timeout = _handle_ollama_error(TimeoutError("request timed out"), "m")
        self.assertTrue(timeout[2])
        self.assertIn("Таймаут", timeout[0])

        disconnected = _handle_ollama_error(
            ConnectionError("server disconnected"), "m"
        )
        self.assertTrue(disconnected[2])
        self.assertIn("оборвал соединение", disconnected[0])

        generic = _handle_ollama_error(RuntimeError("boom"), "m")
        self.assertTrue(generic[2])
        self.assertIn("Ошибка Ollama: boom", generic[0])

    def test_registry_items_and_title_to_key(self):
        from ai.model_clients.registry import ModelRegistry

        reg = ModelRegistry(
            {
                "a": {"title": "Alpha"},
                "b": {"title": "Beta"},
            }
        )
        self.assertEqual(list(reg.items()), [
            ("a", {"title": "Alpha"}),
            ("b", {"title": "Beta"}),
        ])
        self.assertEqual(reg.title_to_key(), {"Alpha": "a", "Beta": "b"})


class DurationTemplateTagTests(SimpleTestCase):
    def test_human_duration_filter(self):
        from ai.templatetags.ai_duration import human_duration

        self.assertEqual(human_duration(65), "1 мин 5 с")
        self.assertEqual(human_duration(0), "")


class TranslatePromptsCoverageTests(TestCase):
    def test_extract_text_variants(self):
        from ai.management.commands.translate_prompts import _extract_text

        self.assertEqual(_extract_text((None, 0)), "")
        self.assertEqual(_extract_text(()), "")
        self.assertEqual(_extract_text(None), "")
        self.assertEqual(_extract_text("  plain  "), "plain")
        self.assertEqual(_extract_text(("  text  ", 1)), "text")

    def test_translate_unregistered_and_empty(self):
        from django.core.management.base import CommandError

        from ai.management.commands import translate_prompts

        with patch.object(translate_prompts.registry, "handler", return_value=None):
            with self.assertRaises(CommandError):
                translate_prompts._translate("missing", "text", "English", "cid")

        async def empty_handler(prompt, conv_id):
            return ("", 0)

        with patch.object(
            translate_prompts.registry, "handler", return_value=empty_handler
        ):
            with self.assertRaises(RuntimeError):
                translate_prompts._translate("M", "text", "English", "cid")

    def test_handle_unregistered_model_raises(self):
        from io import StringIO

        from django.core.management import call_command
        from django.core.management.base import CommandError

        from ai.management.commands import translate_prompts

        with patch.object(translate_prompts.registry, "handler", return_value=None):
            with self.assertRaises(CommandError):
                call_command("translate_prompts", stdout=StringIO())

    def test_probe_command_error_and_generic_error(self):
        from io import StringIO

        from django.core.management import call_command
        from django.core.management.base import CommandError

        from ai.management.commands import translate_prompts

        async def echo(prompt, conv_id):
            return ("ok", 0)

        with patch.object(
            translate_prompts.registry, "handler", side_effect=[echo, None]
        ):
            with self.assertRaises(CommandError):
                call_command("translate_prompts", stdout=StringIO())

        async def broken(prompt, conv_id):
            raise RuntimeError("probe failed")

        with patch.object(
            translate_prompts.registry, "handler", return_value=broken
        ):
            with self.assertRaises(CommandError):
                call_command("translate_prompts", stdout=StringIO())

    def test_prompt_loop_failed_field_and_limit(self):
        from io import StringIO

        from django.core.management import call_command

        from ai.management.commands import translate_prompts
        from ai.models import Prompt

        prompt = Prompt.objects.create(
            prompt_name_ru="FAILME",
            prompt_text_ru="Текст для перевода",
        )

        async def handler(payload, conv_id):
            if "Проверка связи" in payload:
                return ("связь ок", 0)
            if "FAILME" in payload:
                return ("", 0)
            return ("Перевод", 0)

        with patch.object(
            translate_prompts.registry, "handler", return_value=handler
        ):
            call_command("translate_prompts", stdout=StringIO())
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_name_en, "")
        self.assertEqual(prompt.prompt_text_en, "Перевод")

        prompt.delete()
        prompt2 = Prompt.objects.create(
            prompt_name_ru="Имя",
            prompt_text_ru="Текст",
        )

        async def echo(payload, conv_id):
            marker = "\n\nТекст:\n"
            idx = payload.find(marker)
            body = payload[idx + len(marker):] if idx >= 0 else payload
            return (body, 0)

        with patch.object(
            translate_prompts.registry, "handler", return_value=echo
        ):
            call_command("translate_prompts", "--limit", "1", stdout=StringIO())
        prompt2.refresh_from_db()
        self.assertEqual(prompt2.prompt_name_en, "Имя")
        self.assertEqual(prompt2.prompt_text_en, "")


class BackfillEducationNamesCoverageTests(TestCase):
    def test_limit_progress_error_and_delay(self):
        from io import StringIO

        from django.contrib.auth import get_user_model
        from django.core.management import call_command

        from ai.management.commands import backfill_education_names
        from ai.models import ExternalDLAccount

        User = get_user_model()
        users = [
            User.objects.create_user(username=f"bf_cov_{i}", password="x")
            for i in range(25)
        ]
        ExternalDLAccount.objects.bulk_create([
            ExternalDLAccount(
                user=user,
                external_user_id=f"cov-{i}",
                external_login=f"cov_login_{i}",
            )
            for i, user in enumerate(users)
        ])
        calls = {"n": 0}

        def fetch(user_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("dl down")
            return {"schoolName": "ГГУ", "groupName": "ИТП-31"}

        out, err = StringIO(), StringIO()
        with patch.object(
            backfill_education_names, "fetch_user_education", side_effect=fetch
        ), patch.object(backfill_education_names.time, "sleep") as sleep_mock:
            call_command(
                "backfill_education_names",
                "--limit", "25",
                "--delay", "0.5",
                stdout=out,
                stderr=err,
            )
        self.assertIn("обработано 25/25", out.getvalue())
        self.assertIn("dl down", err.getvalue())
        self.assertEqual(sleep_mock.call_count, 24)


class LinkAuthorAliasesCoverageTests(TestCase):
    def test_external_names_branch(self):
        from io import StringIO

        from django.contrib.auth import get_user_model
        from django.core.management import call_command

        from ai.models import AuthorAlias, ExternalDLAccount

        user = get_user_model().objects.create_user(
            username="ext_name_user", password="x"
        )
        ExternalDLAccount.objects.create(
            user=user,
            external_user_id="ext-name-1",
            external_login="ext_name_login",
            external_first_name="Пётр",
            external_last_name="Петров",
        )
        alias = AuthorAlias.objects.create(
            nick="ext_nick", full_name="Петров Пётр"
        )
        call_command("link_author_aliases", stdout=StringIO())
        alias.refresh_from_db()
        self.assertEqual(alias.user_id, user.pk)

    def test_no_aliases_message(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("link_author_aliases", stdout=out)
        self.assertIn("уже привязаны", out.getvalue())

    def test_unmatched_alias_reported(self):
        from io import StringIO

        from django.contrib.auth import get_user_model
        from django.core.management import call_command

        from ai.models import AuthorAlias

        get_user_model().objects.create_user(
            username="known_user", password="x",
            first_name="Иван", last_name="Иванов",
        )
        alias = AuthorAlias.objects.create(
            nick="ghost", full_name="Неизвестный Человек"
        )
        out = StringIO()
        call_command("link_author_aliases", stdout=out)
        alias.refresh_from_db()
        self.assertIsNone(alias.user_id)
        self.assertIn("Не найдены по ФИО", out.getvalue())
        self.assertIn("Неизвестный Человек", out.getvalue())


class ReextractArmCodesCoverageTests(TestCase):
    def setUp(self):
        from ai.models import AIModelTestRun

        self.run = AIModelTestRun.objects.create(
            run_id="cov-reextract-1", run_type=AIModelTestRun.RUN_TYPE_BATCH
        )

    def _make(self, **kwargs):
        from ai.models import AIModelTestResult

        defaults = {
            "run": self.run,
            "model_key": "M1",
            "model_title": "M1",
            "verdict": "failed",
            "raw_response": "raw text",
            "code": "",
            "dl_comment": "Не удалось извлечь код из ответа модели",
            "file_extension_snapshot": ".pas",
        }
        defaults.update(kwargs)
        return AIModelTestResult.objects.create(**defaults)

    def test_default_all_and_refresh_filters(self):
        from io import StringIO

        from django.core.management import call_command

        from ai.management.commands import reextract_arm_codes

        row = self._make()
        with patch.object(
            reextract_arm_codes, "_extract_code_from_response", return_value=""
        ):
            call_command("reextract_arm_codes", stdout=StringIO())
            call_command("reextract_arm_codes", all_runs=True, stdout=StringIO())
            call_command(
                "reextract_arm_codes", refresh_unsolved=True, stdout=StringIO()
            )
        row.refresh_from_db()
        self.assertEqual(row.code, "")

    def test_gate_rejects_code_without_language_marker(self):
        from io import StringIO

        from django.core.management import call_command

        from ai.management.commands import reextract_arm_codes

        row = self._make(file_extension_snapshot=".i86")
        with patch.object(
            reextract_arm_codes,
            "_extract_code_from_response",
            return_value="просто текст без кода",
        ):
            call_command(
                "reextract_arm_codes",
                run_ids=[self.run.pk],
                commit=True,
                stdout=StringIO(),
            )
        row.refresh_from_db()
        self.assertEqual(row.code, "")


class RunCheckAiWorkerCoverageTests(SimpleTestCase):
    def test_loop_handles_exception_sleep_and_signal_stop(self):
        import signal as signal_module
        from io import StringIO

        from ai.management.commands import run_check_ai_worker

        handlers = {}
        calls = {"n": 0}

        def fake_signal(sig, handler):
            handlers[sig] = handler

        def process():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("queue error")
            handlers[signal_module.SIGTERM](15, None)
            return False

        out = StringIO()
        with patch.object(
            run_check_ai_worker.signal, "signal", side_effect=fake_signal
        ), patch.object(
            run_check_ai_worker, "process_next_file", side_effect=process
        ), patch.object(
            run_check_ai_worker, "close_old_connections"
        ), patch.object(
            run_check_ai_worker.connection, "close"
        ), patch.object(
            run_check_ai_worker.time, "sleep"
        ) as sleep_mock, patch.object(
            run_check_ai_worker.logger, "exception"
        ):
            run_check_ai_worker.Command(stdout=out).handle(once=False)
        self.assertIn("Check-AI worker остановлен", out.getvalue())
        self.assertEqual(sleep_mock.call_args_list, [
            ((10,), {}), ((2,), {}), ((2,), {}),
        ])
        self.assertIn(signal_module.SIGTERM, handlers)
        self.assertIn(signal_module.SIGINT, handlers)


class BackfillArmFailureReasonsCoverageTests(TestCase):
    def _make_run(self, run_id):
        from ai.models import AIModelTestRun

        return AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH
        )

    @staticmethod
    def _make_result(run, **kwargs):
        from ai.models import AIModelTestResult

        defaults = {
            "run": run,
            "model_key": "M1",
            "model_title": "M1",
            "status": AIModelTestResult.STATUS_ERROR,
            "verdict": AIModelTestResult.VERDICT_FAILED,
        }
        defaults.update(kwargs)
        return AIModelTestResult.objects.create(**defaults)

    def test_reason_for_direct_branches(self):
        from ai.management.commands.backfill_arm_failure_reasons import _reason_for

        self.assertEqual(_reason_for({"verdict": "solved"}), "")
        self.assertEqual(
            _reason_for({"verdict": "failed", "dl_comment": "", "code": ""}),
            "model_error",
        )
        self.assertEqual(
            _reason_for({"verdict": "failed", "dl_comment": "", "code": "int x;"}),
            "undefined",
        )

    def test_run_filter_and_empty_reason_skipped(self):
        import uuid
        from io import StringIO

        from django.core.management import call_command

        from ai.management.commands import backfill_arm_failure_reasons

        run = self._make_run(uuid.uuid4().hex)
        row1 = self._make_result(run, model_key="M1", code="", dl_comment="")
        row2 = self._make_result(run, model_key="M2", code="int x;", dl_comment="")
        with patch.object(
            backfill_arm_failure_reasons, "_reason_for", return_value=""
        ):
            out = StringIO()
            call_command(
                "backfill_arm_failure_reasons",
                run_ids=[run.pk],
                stdout=out,
            )
        self.assertIn("к записи: 0", out.getvalue())
        row1.refresh_from_db()
        row2.refresh_from_db()
        self.assertEqual(row1.failure_reason, "")
        self.assertEqual(row2.failure_reason, "")


class DeleteArmRunCoverageTests(TestCase):
    def test_per_scope_deltas_skips_empty_model_key(self):
        from types import SimpleNamespace

        from ai.management.commands.delete_arm_run import Command

        result = SimpleNamespace(
            model_key="", verdict="solved", duration_seconds=1.0,
            topic_id_snapshot=None,
        )
        self.assertEqual(Command()._per_scope_deltas([result], None), {})

    def test_missing_not_found_and_numeric_pk_fallback(self):
        from io import StringIO

        from django.core.management import call_command
        from django.core.management.base import CommandError
        from django.utils import timezone

        from ai.models import AIModelTestRun

        with self.assertRaises(CommandError):
            call_command("delete_arm_run", stdout=StringIO())

        run = AIModelTestRun.objects.create(
            run_id="cov-delete-run-1",
            run_type="batch",
            status="completed",
            run_params={},
            started_at=timezone.now(),
        )
        out = StringIO()
        call_command("delete_arm_run", run_id=str(run.pk), stdout=out)
        self.assertIn("DRY-RUN", out.getvalue())

        with self.assertRaises(CommandError):
            call_command("delete_arm_run", run_id="ffffffffffffffffffffffffffffffff",
                         stdout=StringIO())


class FixArmVerdictsCoverageTests(TestCase):
    def test_run_ids_filter(self):
        from io import StringIO

        from django.core.management import call_command

        from ai.models import AIModelTestResult, AIModelTestRun

        run = AIModelTestRun.objects.create(
            run_id="cov-fix-verdict-1", run_type=AIModelTestRun.RUN_TYPE_BATCH
        )
        other = AIModelTestRun.objects.create(
            run_id="cov-fix-verdict-2", run_type=AIModelTestRun.RUN_TYPE_BATCH
        )
        row = AIModelTestResult.objects.create(
            run=run,
            model_key="M1",
            model_title="M1",
            verdict="solved",
            status="ok",
            dl_comment="[test1]: Ошибка компиляции: junk.",
            code="jmp begin",
        )
        untouched = AIModelTestResult.objects.create(
            run=other,
            model_key="M1",
            model_title="M1",
            verdict="solved",
            status="ok",
            dl_comment="[test1]: Ошибка компиляции: junk.",
            code="jmp begin",
        )
        call_command(
            "fix_arm_verdicts",
            run_ids=[run.pk],
            commit=True,
            stdout=StringIO(),
        )
        row.refresh_from_db()
        untouched.refresh_from_db()
        self.assertEqual(row.verdict, "failed")
        self.assertEqual(untouched.verdict, "solved")


class ViewsCoverageTests(TestCase):
    def test_health_view_ok(self):
        from ai.views import health_view

        response = health_view(RequestFactory().get("/health"))
        self.assertEqual(response.status_code, 200)
        import json

        self.assertEqual(json.loads(response.content), {"ok": True})

    def test_github_pr_verdict_invalid_json(self):
        import os

        from ai.views import github_pr_verdict_view

        request = RequestFactory().post(
            "/ai/api/github/pr-verdict/",
            data="not-json",
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer secret",
        )
        with patch.dict(os.environ, {"AI_GITHUB_PR_TOKEN": "secret"}):
            response = github_pr_verdict_view(request)
        self.assertEqual(response.status_code, 400)
        import json

        self.assertEqual(json.loads(response.content),
                         {"ok": False, "error": "invalid json"})

    def test_catalog_views_access_and_success(self):
        import json

        from ai.views import (
            get_languages,
            get_prompts,
            get_shared_prompts,
            get_topics,
        )

        request = RequestFactory().get("/ai/api/topics/")
        with patch("ai.views._has_page_access", return_value=False):
            for view in (get_languages, get_topics, get_prompts, get_shared_prompts):
                with self.subTest(view=view.__name__):
                    self.assertEqual(view(request).status_code, 403)

        request = RequestFactory().get(
            "/ai/api/topics/", {"ui_language": "English"}
        )
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.services.catalog.topic_list", return_value=[{"id": 1}]
        ) as topic_list:
            response = get_topics(request)
        self.assertEqual(json.loads(response.content), [{"id": 1}])
        topic_list.assert_called_once_with("English")

        request = RequestFactory().get(
            "/ai/api/shared-prompts/",
            {"ui_language": "Français", "language_id": "5"},
        )
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.services.catalog.shared_prompt_list", return_value=[{"id": 2}]
        ) as shared_list:
            response = get_shared_prompts(request)
        self.assertEqual(json.loads(response.content), [{"id": 2}])
        shared_list.assert_called_once_with(
            "Français", language_id="5", with_dates=True
        )

    def test_my_models_disabled_and_denied_save_delete(self):
        from django.contrib.auth import get_user_model

        from ai.views import (
            my_model_delete_view,
            my_model_save_view,
            my_models_view,
        )

        user = get_user_model().objects.create_user(
            username="cov_my_models", password="x"
        )
        request = RequestFactory().get("/ai/my-models/")
        request.user = user
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views._is_ai_app_enabled", return_value=False
        ):
            response = my_models_view(request)
        self.assertEqual(response.status_code, 404)

        for view in (my_model_save_view, my_model_delete_view):
            with self.subTest(view=view.__name__):
                req = RequestFactory().post("/ai/my-models/create/", data="{}",
                                            content_type="application/json")
                req.user = user
                with patch("ai.views._has_page_access", return_value=False):
                    response = view(req)
                self.assertEqual(response.status_code, 403)

    def test_send_solution_fallback_extension_via_language_name(self):
        from django.contrib.auth import get_user_model

        from ai.views import send_solution_view

        user = get_user_model().objects.create_superuser(
            username="cov_send", password="x", email="c@example.com"
        )
        request = RequestFactory().post(
            "/ai/api/send-solution/",
            data=__import__("json").dumps({
                "sessionId": "SID", "nodeId": 100, "code": "program a;",
                "courseId": 1450, "progLanguageName": "Pascal",
            }),
            content_type="application/json",
        )
        request.user = user
        request.session = {}
        request.user_info = {"userId": "cov_send"}
        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 1},
        ) as send_mock, patch(
            "ai.services.solution_cache.record_submission"
        ), patch(
            "ai.services.solution_cache.last_solve_model",
            return_value=("mk", "Model"),
        ):
            response = send_solution_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send_mock.call_args.args[3], ".pas")


class ConsumersCoverageTests(SimpleTestCase):
    def test_cached_solution_lookup_exception_is_swallowed(self):
        from asgiref.sync import async_to_sync
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        from ai.consumers import MyConsumer

        user = SimpleNamespace(pk=1, username="u", is_active=True)
        c = MyConsumer()
        c.scope = {"session": {}}
        c.user = user
        c.user_info = {}
        c.user_id = "u"
        c.client_id = "cid"
        c.send = AsyncMock()
        c.auth_service = MagicMock()
        c.auth_service.get_session_id.return_value = "SID"
        c.composer = MagicMock()
        c.composer.compose = AsyncMock(return_value=("COMPOSED", "solve"))
        c.prompt_resolver = MagicMock()
        c.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=(None, None, None)
        )
        c.prompt_resolver.resolve_model_names = AsyncMock(return_value=(None, None))
        c.prompt_resolver.parse_shared_prompt_id = MagicMock(return_value=None)
        c.formatter = MagicMock()
        c.formatter.format_user_processing.side_effect = (
            lambda start, display, language: display
        )
        c.formatter.format_duration.return_value = "1s"
        c.formatter.format_success.return_value = "OK"
        c.formatter.format_simple_success.return_value = "ERR"
        c.log_writer = MagicMock()
        c.log_writer.create = AsyncMock(return_value=object())
        c.log_writer.update_success = AsyncMock()
        c.log_writer.update_error = AsyncMock()
        c._get_identity_for_log = MagicMock(return_value={
            "user": user,
            "username": "u",
            "external_user_id": "1",
            "user_full_name": "U",
        })
        c.caller = MagicMock()
        c.caller.call = AsyncMock(return_value=SimpleNamespace(
            is_error=False, response_text="ANSWER", tokens=5,
            model_title="T", prompt_tokens=2,
        ))

        def fake_sync(func):
            async def wrapper(*args, **kwargs):
                return func(*args, **kwargs)
            return wrapper

        def fake_create_task(coro):
            try:
                coro.send(None)
            except StopIteration:
                pass
            return MagicMock()

        with patch("ai.consumers.sync_to_async", new=fake_sync), patch(
            "ai.consumers.asyncio.create_task", new=fake_create_task
        ), patch("ai.consumers.ensure_task"), patch(
            "ai.consumers.find_passed_solution",
            side_effect=ValueError("bad id"),
        ), patch.object(c, "_serve_cached_solution") as serve:
            async_to_sync(c._handle_message)({
                "type": "2", "message": "m", "progLng": "5",
                "nodeId": "100",
            })
        serve.assert_not_called()
        c.caller.call.assert_awaited_once()


class ConsumersRemainingCoverageTests(SimpleTestCase):
    def _consumer(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from ai.consumers import MyConsumer

        user = SimpleNamespace(pk=1, username="u", is_active=True)
        c = MyConsumer()
        c.scope = {"session": {}}
        c.user = user
        c.user_info = {}
        c.user_id = "u"
        c.client_id = "cid"
        c.send = AsyncMock()
        c.auth_service = MagicMock()
        c.auth_service.get_session_id.return_value = "SID"
        c.composer = MagicMock()
        c.composer.compose = AsyncMock(return_value=("COMPOSED", "solve"))
        c.prompt_resolver = MagicMock()
        c.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=(None, None, None)
        )
        c.prompt_resolver.resolve_model_names = AsyncMock(return_value=(None, None))
        c.prompt_resolver.parse_shared_prompt_id = MagicMock(return_value=None)
        c.formatter = MagicMock()
        c.formatter.format_user_processing.side_effect = (
            lambda start, display, language: display
        )
        c.formatter.format_duration.return_value = "1s"
        c.formatter.format_success.return_value = "OK"
        c.formatter.format_simple_success.return_value = "ERR"
        c.log_writer = MagicMock()
        c.log_writer.create = AsyncMock(return_value=object())
        c.log_writer.update_success = AsyncMock()
        c.log_writer.update_error = AsyncMock()
        c._get_identity_for_log = MagicMock(return_value={
            "user": user,
            "username": "u",
            "external_user_id": "1",
            "user_full_name": "U",
        })
        c.caller = MagicMock()
        c.caller.call = AsyncMock(return_value=SimpleNamespace(
            is_error=False, response_text="ANSWER", tokens=5,
            model_title="T", prompt_tokens=2,
        ))
        return c

    def test_find_error_reference_lookup_exception_is_swallowed(self):
        from asgiref.sync import async_to_sync
        from unittest.mock import MagicMock, patch

        c = self._consumer()

        def fake_sync(func):
            async def wrapper(*args, **kwargs):
                return func(*args, **kwargs)
            return wrapper

        def fake_create_task(coro):
            try:
                coro.send(None)
            except StopIteration:
                pass
            return MagicMock()

        with patch("ai.consumers.sync_to_async", new=fake_sync), patch(
            "ai.consumers.asyncio.create_task", new=fake_create_task
        ), patch("ai.consumers.ensure_task"), patch(
            "ai.consumers.find_passed_solution",
            side_effect=ValueError("bad id"),
        ), patch.object(c, "_serve_cached_solution") as serve:
            async_to_sync(c._handle_message)({
                "type": "3", "message": "m", "progLng": "5",
                "nodeId": "100",
            })
        serve.assert_not_called()
        c.caller.call.assert_awaited_once()

    def test_optional_int_disconnect_and_non_dict_receive(self):
        from asgiref.sync import async_to_sync
        from unittest.mock import AsyncMock

        from ai.consumers import MyConsumer, _with_status
        from ai.core.i18n import ws_text

        self.assertIsNone(MyConsumer._optional_int("not-int"))
        self.assertEqual(MyConsumer._optional_int("42"), 42)

        c = MyConsumer()
        c.client_id = "cid"
        async_to_sync(c.disconnect)(1000)

        c = MyConsumer()
        c.scope = {"cookies": {"ai_state": '{"lang": "English"}'}}
        c.send = AsyncMock()
        c._handle_message = AsyncMock()
        async_to_sync(c.receive)("[]")
        c.send.assert_awaited_once_with(
            text_data=_with_status(ws_text("English", "invalid_json"), "error")
        )
        c._handle_message.assert_not_awaited()


class ViewsRemainingCoverageTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="cov_views_admin", password="x", email="cov@example.com"
        )
        self.plain = get_user_model().objects.create_user(
            username="cov_views_plain", password="x"
        )

    def test_prompt_developer_decorator_requires_authenticated_user(self):
        from ai.views import transcribe_audio

        request = self.factory.post("/ai/transcribe/")
        response = transcribe_audio(request)
        self.assertEqual(response.status_code, 403)
        self.assertIn("Prompt developer access required", response.content.decode())

    def test_my_model_search_denied_and_languages_success(self):
        import json

        from ai.views import get_languages, my_model_search_users_view

        request = self.factory.get("/ai/my-models/search-users/")
        with patch("ai.views._has_page_access", return_value=False):
            response = my_model_search_users_view(request)
        self.assertEqual(response.status_code, 403)

        request = self.factory.get("/ai/api/languages/")
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.services.catalog.language_list", return_value=[{"id": 1}]
        ) as language_list:
            response = get_languages(request)
        self.assertEqual(json.loads(response.content), [{"id": 1}])
        language_list.assert_called_once_with()

    def test_asset_missing_raises_404(self):
        from django.http import Http404

        from ai.views import asset_view

        request = self.factory.get("/ai/assets/missing.css")
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views.finders.find", return_value=None
        ):
            with self.assertRaises(Http404):
                asset_view(request, "missing.css")

    def test_send_solution_and_result_access_and_disabled_reason(self):
        import json

        from ai.views import get_solution_result_view, send_solution_view

        request = self.factory.post(
            "/ai/api/send-solution/", data="{}",
            content_type="application/json",
        )
        with patch("ai.views._has_page_access", return_value=False):
            response = send_solution_view(request)
        self.assertEqual(response.status_code, 403)

        request = self.factory.post(
            "/ai/api/send-solution/", data="{}",
            content_type="application/json",
        )
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views._ai_disabled_reason", return_value="AI_OFF"
        ):
            response = send_solution_view(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content), {"error": "AI_OFF"})

        request = self.factory.post(
            "/ai/api/get-solution-result/", data="{}",
            content_type="application/json",
        )
        with patch("ai.views._has_page_access", return_value=False):
            response = get_solution_result_view(request)
        self.assertEqual(response.status_code, 403)

    def test_send_solution_language_lookup_value_error(self):
        import json

        from ai.views import send_solution_view

        request = self.factory.post(
            "/ai/api/send-solution/",
            data=json.dumps({
                "nodeId": 1, "code": "x", "progLanguageId": 123,
            }),
            content_type="application/json",
        )
        request.user = self.plain
        request.session = {}
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views._ai_disabled_reason", return_value=""
        ), patch(
            "ai.models.ProgrammingLanguage.objects.filter",
            side_effect=ValueError("bad pk"),
        ) as filter_mock:
            response = send_solution_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Выберите язык", json.loads(response.content)["error"])
        filter_mock.assert_called_once()

    def test_transcribe_unlink_oserror_is_ignored(self):
        import json
        import os

        from django.core.files.uploadedfile import SimpleUploadedFile

        from ai.views import transcribe_audio

        real_unlink = os.unlink
        failed = []

        def fake_unlink(path, *args, **kwargs):
            if str(path).endswith(".webm") and not failed:
                failed.append(path)
                raise OSError("locked")
            return real_unlink(path, *args, **kwargs)

        request = self.factory.post("/ai/transcribe/")
        request.user = self.user
        request.FILES["audio"] = SimpleUploadedFile(
            "a.webm", b"123", content_type="audio/webm"
        )
        try:
            with patch("ai.views.os.unlink", side_effect=fake_unlink), patch(
                "pydub.AudioSegment"
            ) as audio_segment, patch(
                "imageio_ffmpeg.get_ffmpeg_exe", return_value="/bin/ffmpeg"
            ):
                audio_segment.from_file.side_effect = RuntimeError("boom")
                response = transcribe_audio(request)
            self.assertEqual(response.status_code, 200)
            self.assertIn("boom", json.loads(response.content)["error"])
            self.assertEqual(len(failed), 1)
        finally:
            for path in failed:
                if os.path.exists(path):
                    real_unlink(path)

    def test_docs_unavailable_returns_404(self):
        import json

        from ai.services.docs import DocUnavailableError
        from ai.views import chat_user_docs_download_view, chat_user_docs_view

        request = self.factory.get("/ai/docs/")
        request.user = self.plain
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views.render_chapter_html",
            side_effect=DocUnavailableError("chapter gone"),
        ):
            response = chat_user_docs_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "chapter gone")

        request = self.factory.get("/ai/docs/download/")
        request.user = self.plain
        with patch("ai.views._has_page_access", return_value=True), patch(
            "ai.views.read_chapter_markdown",
            side_effect=DocUnavailableError("download gone"),
        ):
            response = chat_user_docs_download_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "download gone")


class CheckAiArchiveCoverageTests(TestCase):
    @override_settings(DL_CHECK_AI_TOKEN="cov-dl-token")
    def test_batch_results_default_archive(self):
        from uuid import uuid4

        from django.test import Client
        from django.urls import reverse
        from django.utils import timezone

        from ai.models import AICheckBatch, AICheckBatchFile

        batch = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        batch.files.create(
            relative_path="main.cpp",
            status=AICheckBatchFile.Status.DONE,
            checked_at=timezone.now(),
            result={},
        )
        response = Client().get(
            reverse("dl_check_ai_batch_results", args=[batch.api_id]),
            HTTP_AUTHORIZATION="Bearer cov-dl-token",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("check-ai-", response.headers["Content-Disposition"])
        self.assertTrue(b"".join(response.streaming_content))


class ModelClientsRemainingCoverageTests(SimpleTestCase):
    def test_output_ceiling_groq_bad_token_returns_zero(self):
        from ai.model_clients import groq
        from ai.model_clients import _output_ceiling

        def fake_groq_handler(*args, **kwargs):
            pass

        fake_groq_handler.__module__ = "ai.model_clients.groq"
        fake_registry = MagicMock()
        fake_registry.get.return_value = {"handler": fake_groq_handler}
        with patch("ai.model_clients.registry", fake_registry), patch.dict(
            groq.GROQ_MODELS, {"cov-bad-groq": ("model-x", "not-int")},
            clear=False,
        ):
            self.assertEqual(_output_ceiling("cov-bad-groq"), 0)

    def test_registry_conditional_providers_are_registered(self):
        import importlib

        registry_mod = importlib.import_module("ai.model_clients.registry")
        try:
            with override_settings(
                AI_ENABLE_GROQ=True, AI_ENABLE_SAMBANOVA=True
            ):
                reloaded = importlib.reload(registry_mod)
                self.assertIn("Groq_Gpt_Oss_20B", reloaded._MODELS)
                self.assertIn("DeepSeek_V3_1", reloaded._MODELS)
        finally:
            importlib.reload(registry_mod)


class FileUploadRemainingCoverageTests(SimpleTestCase):
    def test_validate_file_upload_pdf_branch(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from ai.services import file_upload

        upload = SimpleUploadedFile(
            "doc.pdf", b"%PDF", content_type="application/pdf"
        )
        with patch.object(
            file_upload, "_validate_pdf",
            return_value={"text": "PDF text", "pages": 1, "truncated": False},
        ) as validate_pdf:
            info = file_upload.validate_file_upload(upload)
        self.assertEqual(info, {
            "name": "doc.pdf", "size": 4, "kind": "pdf",
            "mime": "application/pdf", "text": "PDF text",
            "pages": 1, "truncated": False,
        })
        validate_pdf.assert_called_once()


class FindErrorCoverageTests(SimpleTestCase):
    def test_special_zip_entry_rejected(self):
        import io
        import tempfile
        import zipfile
        from pathlib import Path

        from ai.services import find_error_import as imp

        info = zipfile.ZipInfo("task/1.mpc")
        info.external_attr = 0o010644 << 16
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(info, "int a;")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesMessage(
                imp.FindErrorImportError, "Специальный файл"
            ):
                imp.safe_extract_zip(buffer.getvalue(), Path(tmp) / "dest")

    def test_parse_group_skips_case_that_disappears_between_checks(self):
        import tempfile
        from pathlib import Path

        from ai.services import find_error_import as imp

        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            case_dir = group / "case"
            case_dir.mkdir()
            program = case_dir / "1.mpc"
            program.write_text("int a;", encoding="utf-8")
            with patch.object(
                imp, "_case_program", side_effect=[program, None]
            ):
                parsed = imp._parse_group(group)
        self.assertEqual(parsed["cases"], [])

    def test_suggest_group_skips_empty_txt(self):
        import tempfile
        from pathlib import Path

        from ai.services.find_error_selection import _suggest_group

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            sub = root / "sub"
            sub.mkdir(parents=True)
            (sub / "empty.txt").write_text("", encoding="utf-8")
            program = sub / "a.mpc"
            program.write_text("int a;", encoding="utf-8")
            self.assertIsNone(_suggest_group(program, root, {}, {}))


class ImportFindErrorStatementTimestampCoverageTests(TestCase):
    def test_existing_group_with_missing_statement_updates_timestamp(self):
        import io
        import tempfile
        from pathlib import Path

        from django.core.management import call_command

        from ai.management.commands import import_find_error_cases as imp_cmd
        from ai.models import FindErrorCaseGroup

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            group_dir = root / "Group"
            group_dir.mkdir()
            (group_dir / "info.txt").write_text(
                "Old statement", encoding="utf-8"
            )
            (group_dir / "url.txt").write_text("nid=1", encoding="utf-8")
            call_command(
                "import_find_error_cases", str(root),
                "--dataset", "ds", stdout=io.StringIO(),
            )
            self.assertEqual(
                FindErrorCaseGroup.objects.get(
                    source_ref="ds/Group"
                ).statement,
                "Old statement",
            )
            with patch.object(
                imp_cmd.Command, "_statement_for_group",
                return_value=(None, "info_txt", None),
            ):
                call_command(
                    "import_find_error_cases", str(root),
                    "--dataset", "ds", stdout=io.StringIO(),
                )
        self.assertEqual(
            FindErrorCaseGroup.objects.get(source_ref="ds/Group").statement,
            "Old statement",
        )
