# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.cookie import CookieStorage
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, RequestFactory, TestCase, override_settings
import json
from datetime import datetime
import re
from django.http import HttpResponse
from django.db import ProgrammingError
from django.utils import timezone
from asgiref.sync import async_to_sync, sync_to_async
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
import os
from ai.admin import PromptAdmin
from ai.models import AIRequestLog, ArmPromptBinding, ExternalDLAccount, ProgrammingLanguage, Prompt, SharedPrompt, Task, Topic
from ai.services import ConversationHistory, MessageComposer, ModelCaller, get_user_identity_for_log
from ai.core.throttling import RateLimiter, rate_limited
from ai.views import chat_view, get_problem_data

from .helpers import (
    _PNG_BYTES,
    _StubRegistry,
    _WEBP_BYTES,
    _docx_zip,
    _ollama_like_handler,
    _text_only_handler,
    _xlsx_bytes,
)


class ChatViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        # Фейковый request.user без прав Django; проверка доступа к админке
        # ходит в БД за ключами групп — в SimpleTestCase это запрещено.
        patcher = patch("ai.views.can_access_admin", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        dev_patcher = patch("ai.views.is_prompt_developer_user", return_value=False)
        dev_patcher.start()
        self.addCleanup(dev_patcher.stop)

    def _chat_request(self, user=None):
        request = self.factory.get("/ai/chat/")
        request.user = user if user is not None else SimpleNamespace(
            is_authenticated=True, is_active=True, username="chat-user",
        )
        request.session = {}
        request.user_info = {"userId": "chat-user"}
        request.COOKIES = {"userId": "chat-user"}
        return request

    @patch("ai.views.AIAppSettings.get_solo", side_effect=ProgrammingError)
    @patch("ai.views.get_available_model_options", return_value=[])
    def test_chat_view_does_not_fail_when_ai_settings_table_missing(self, _mock_models, _mock_get_solo):
        request = self._chat_request()
        with patch("ai.views.render", return_value=HttpResponse("ok")):
            response = chat_view(request)
        self.assertEqual(response.status_code, 200)

    @patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=False))
    @patch("ai.views.get_available_model_options", return_value=[])
    def test_chat_view_returns_404_when_ai_app_disabled(self, _mock_models, _mock_get_solo):
        request = self._chat_request()
        response = chat_view(request)
        self.assertEqual(response.status_code, 404)

    def test_chat_view_requires_auth_or_uid(self):
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(is_authenticated=False)
        request.session = {}
        response = chat_view(request)
        self.assertEqual(response.status_code, 403)

    def test_chat_view_requires_matching_user_info(self):
        # No user_info at all → 403.
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, username="alice")
        request.session = {}
        request.user_info = None
        request.COOKIES = {}
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]):
            response = chat_view(request)
        self.assertEqual(response.status_code, 403)

    def test_chat_view_rejects_session_mismatch(self):
        # Authenticated Django session but no DLSID / DLID / uid at all
        # on the request → 403.
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, username="alice")
        request.session = {}
        request.user_info = None
        request.COOKIES = {}
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]):
            response = chat_view(request)
        self.assertEqual(response.status_code, 403)

class ChatViewSelfHealTests(SimpleTestCase):
    """When no model is available for the current window, the chat page kicks a
    non-blocking forced sweep so a freshly-fixed key/balance recovers without
    waiting for 04:00 MSK or a manual --force."""

    def setUp(self):
        self.factory = RequestFactory()
        # Фейковый request.user без прав Django; проверка доступа к админке
        # ходит в БД за ключами групп — в SimpleTestCase это запрещено.
        patcher = patch("ai.views.can_access_admin", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        dev_patcher = patch("ai.views.is_prompt_developer_user", return_value=False)
        dev_patcher.start()
        self.addCleanup(dev_patcher.stop)

    def _chat_request(self):
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(is_authenticated=True, is_active=True, username="u")
        request.session = {}
        request.user_info = {"userId": "u"}
        request.COOKIES = {"userId": "u"}
        return request

    def test_empty_models_triggers_async_refresh(self):
        request = self._chat_request()
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=[]), \
             patch("ai.views.trigger_model_health_refresh_async") as mock_trigger, \
             patch("ai.views.render", return_value=HttpResponse("ok")):
            response = chat_view(request)
        self.assertEqual(response.status_code, 200)
        mock_trigger.assert_called_once()

    def test_populated_models_does_not_trigger_refresh(self):
        request = self._chat_request()
        models = [{"key": "DeepSeek_V3_1", "title": "DeepSeek-V3.1", "capabilities": {}}]
        with patch("ai.views.AIAppSettings.get_solo", return_value=SimpleNamespace(is_enabled=True)), \
             patch("ai.views.get_available_model_options", return_value=models), \
             patch("ai.views.trigger_model_health_refresh_async") as mock_trigger, \
             patch("ai.views.render", return_value=HttpResponse("ok")):
            response = chat_view(request)
        self.assertEqual(response.status_code, 200)
        mock_trigger.assert_not_called()

class ConversationHistoryTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.history = ConversationHistory(max_messages=4)

    def test_get_returns_empty_list_for_unknown_user(self):
        self.assertEqual(self.history.get("user-1"), [])

    def test_add_exchange_appends_messages(self):
        self.history.append("user-1", {"role": "user", "content": "hello"})
        self.history.append("user-1", {"role": "assistant", "content": "hi"})
        self.assertEqual(
            self.history.get("user-1"),
            [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
            ],
        )

    def test_history_caps_at_max_messages(self):
        for user_msg, assistant_msg in (("a", "A"), ("b", "B"), ("c", "C")):
            self.history.append("user-1", {"role": "user", "content": user_msg})
            self.history.append("user-1", {"role": "assistant", "content": assistant_msg})
        # max_messages=4, so after three exchanges (6 messages) we keep the last 4:
        # [assistant A, user b, assistant B, user c, assistant C] -> capped to 4
        # -> [user b, assistant B, user c, assistant C]
        history = self.history.get("user-1")
        self.assertEqual(len(history), 4)
        self.assertEqual(history[0]["content"], "b")

    def test_reset_clears_history(self):
        self.history.append("user-1", {"role": "user", "content": "hello"})
        self.history.append("user-1", {"role": "assistant", "content": "hi"})
        self.history.reset("user-1")
        self.assertEqual(self.history.get("user-1"), [])

class MessageComposerTests(TestCase):
    def setUp(self):
        self.composer = MessageComposer()

    async def test_chat_mode_appends_prompt_when_provided(self):
        data = {
            "type": "1",
            "message": "hello",
            "preprompt": "shared_999",
            "language": "English",
        }
        with patch.object(
            self.composer.resolver,
            "resolve_text",
            new=AsyncMock(return_value="Think step by step."),
        ):
            message, mode = await self.composer.compose(data)
        self.assertEqual(message, "Preprompt: Think step by step.\n\nhello\n\nRespond only in English.")
        self.assertEqual(mode, AIRequestLog.MODE_CHAT)

    async def test_solve_mode_uses_default_message_when_no_shared_prompt(self):
        data = {
            "type": "2",
            "message": "sum numbers",
            "language": "English",
            "programming_language_name": "Python",
            "topic_name": "Loops",
        }
        with patch.object(
            self.composer.resolver,
            "resolve_text",
            new=AsyncMock(return_value=None),
        ):
            with patch("ai.services.message_composer.get_default_shared_prompt", new=AsyncMock(return_value=None)):
                message, mode = await self.composer.compose(data)
        self.assertIn("Python", message)
        self.assertIn("Loops", message)
        self.assertIn("sum numbers", message)
        self.assertEqual(mode, AIRequestLog.MODE_SOLVE)

    async def test_solve_mode_appends_language_requirements(self):
        """Курсовые приписки (массивы на 100 элементов, для i8086 — только
        инструкции 8086) доезжают и до чата: тот же источник, что и в ARM."""
        data = {
            "type": "2",
            "message": "sum numbers",
            "language": "Русский",
            "programming_language_name": "C-MPA (С-МПА)",
            "topic_name": "Массивы",
        }
        with patch.object(
            self.composer.resolver,
            "resolve_text",
            new=AsyncMock(return_value=None),
        ):
            with patch("ai.services.message_composer.get_default_shared_prompt", new=AsyncMock(return_value=None)):
                message, mode = await self.composer.compose(data)
        self.assertIn("100", message)
        self.assertIn("C-MPA language requirements", message)

class ProblemDataApiUiLanguageTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="api_user", password="test-pass")

    def _request(self, ui_language=""):
        params = {}
        if ui_language:
            params["ui_language"] = ui_language
        request = self.factory.get("/ai/api/problem-data/", data=params)
        request.user = self.user
        request.user_info = {"userId": self.user.username}
        request.COOKIES = {"userId": self.user.username}
        return request

    def test_problem_data_localizes_topic_and_prompt_names(self):
        pl = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(
            topic_name_ru="Русская тема",
            topic_name_en="English topic",
            programming_language=pl,
        )
        Prompt.objects.create(
            topic=topic,
            prompt_name_ru="Русский промпт",
            prompt_name_en="English prompt",
            prompt_text_ru="text",
        )

        response_en = get_problem_data(self._request("English"))
        data_en = json.loads(response_en.content)
        self.assertEqual(data_en["topics"][0]["name"], "English topic")
        self.assertEqual(data_en["prompts"][0]["name"], "English prompt")

        response_ru = get_problem_data(self._request("Русский"))
        data_ru = json.loads(response_ru.content)
        self.assertEqual(data_ru["topics"][0]["name"], "Русская тема")
        self.assertEqual(data_ru["prompts"][0]["name"], "Русский промпт")

    def test_prompt_name_falls_back_to_russian_when_en_missing(self):
        """When an admin has not filled prompt_name_en, the English UI must
        fall back to the Russian/base name (not disappear). This is the data
        situation behind 'preprompt names don't translate to English' — the
        localization pipeline is correct; the English names simply need to be
        entered in the admin (prompt_name_en field)."""
        pl = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(
            topic_name_ru="Base topic",
            topic_name_en="English topic",
            programming_language=pl,
        )
        Prompt.objects.create(
            topic=topic,
            prompt_name_ru="Русский оригинал",
            prompt_name_en="",  # no English translation entered
            prompt_text_ru="text",
        )

        data_en = json.loads(get_problem_data(self._request("English")).content)
        # English name missing -> falls back to the base (Russian) name.
        self.assertEqual(data_en["prompts"][0]["name"], "Русский оригинал")

class ProblemDataApiTests(TestCase):
    """Verify that get_problem_data returns correct data for selection."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="pd_user", password="test-pass")

    def _request(self, ui_language=""):
        params = {}
        if ui_language:
            params["ui_language"] = ui_language
        request = self.factory.get("/ai/api/problem-data/", data=params)
        request.user = self.user
        request.user_info = {"userId": self.user.username}
        request.COOKIES = {"userId": self.user.username}
        return request

    def test_problem_data_returns_languages(self):
        ProgrammingLanguage.objects.create(language_name="Python")
        ProgrammingLanguage.objects.create(language_name="C++")
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        lang_names = [l["language_name"] for l in data["languages"]]
        self.assertIn("Python", lang_names)
        self.assertIn("C++", lang_names)
        self.assertGreaterEqual(len(data["languages"]), 2)

    def test_problem_data_returns_topics_filtered_by_language(self):
        pl1 = ProgrammingLanguage.objects.create(language_name="Python")
        pl2 = ProgrammingLanguage.objects.create(language_name="C++")
        Topic.objects.create(topic_name_ru="Loops", programming_language=pl1)
        Topic.objects.create(topic_name_ru="Arrays", programming_language=pl1)
        Topic.objects.create(topic_name_ru="Pointers", programming_language=pl2)
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        self.assertEqual(len(data["topics"]), 3)
        # Check topics are linked to correct languages
        py_topics = [t for t in data["topics"] if t["programming_language"] == pl1.id]
        self.assertEqual(len(py_topics), 2)
        cpp_topics = [t for t in data["topics"] if t["programming_language"] == pl2.id]
        self.assertEqual(len(cpp_topics), 1)

    def test_problem_data_returns_prompts(self):
        pl = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(topic_name_ru="Loops", programming_language=pl)
        Prompt.objects.create(topic=topic, prompt_name_ru="Loop helper", prompt_text_ru="Help with loops")
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        self.assertGreaterEqual(len(data["prompts"]), 1)
        self.assertEqual(data["prompts"][0]["prompt_name"], "Loop helper")

    def test_problem_data_requires_auth(self):
        request = self.factory.get("/ai/api/problem-data/")
        request.user = AnonymousUser()
        request.user_info = None
        request.COOKIES = {}
        response = get_problem_data(request)
        self.assertEqual(response.status_code, 403)

    def test_problem_data_returns_shared_prompts(self):
        pl = ProgrammingLanguage.objects.create(language_name="Python")
        sp = SharedPrompt.objects.create(prompt_name_ru="Common prep", prompt_text_ru="Common text")
        sp.programming_languages.add(pl)
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        self.assertGreaterEqual(len(data["shared_prompts"]), 1)
        self.assertEqual(data["shared_prompts"][0]["prompt_name"], "Common prep")

    def test_problem_data_response_has_all_keys(self):
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        self.assertIn("languages", data)
        self.assertIn("topics", data)
        self.assertIn("prompts", data)
        self.assertIn("shared_prompts", data)

    def test_problem_data_prompts_carry_mode(self):
        """Каждый промпт в payload несёт mode (solve/find_error) — клиент
        фильтрует список по режиму страницы на фронте."""
        pl = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(topic_name_ru="Loops", programming_language=pl)
        Prompt.objects.create(
            topic=topic, prompt_name_ru="Solve it", prompt_text_ru="S",
            mode=Prompt.MODE_SOLVE,
        )
        Prompt.objects.create(
            topic=topic, prompt_name_ru="Find bug", prompt_text_ru="F",
            mode=Prompt.MODE_FIND_ERROR,
        )
        response = get_problem_data(self._request("Russian"))
        data = json.loads(response.content)
        modes = {p["prompt_name"]: p["mode"] for p in data["prompts"]}
        self.assertEqual(modes["Solve it"], "solve")
        self.assertEqual(modes["Find bug"], "find_error")

class FileUploadServiceTests(SimpleTestCase):
    """Загрузка файлов: типы, лимиты, извлечение текста, токены картинок."""

    @staticmethod
    def _blank_pdf(encrypt=None, open_action=False):
        import io
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        if open_action:
            writer._root_object[NameObject("/OpenAction")] = DictionaryObject()
        if encrypt:
            writer.encrypt(encrypt)
        buffer = io.BytesIO()
        writer.write(buffer)
        return buffer.getvalue()

    @staticmethod
    def _upload(name, data, content_type="application/octet-stream"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, data, content_type=content_type)

    def _assert_code(self, name, data, code):
        from ai.services.file_upload import FileValidationError, validate_file_upload

        with self.assertRaises(FileValidationError) as ctx:
            validate_file_upload(self._upload(name, data))
        self.assertEqual(ctx.exception.code, code)

    def test_text_utf8_bom_and_cp1251(self):
        from ai.services.file_upload import validate_file_upload

        info = validate_file_upload(
            self._upload("note.txt", "﻿Привет".encode("utf-8")),
        )
        self.assertEqual(info["kind"], "text")
        self.assertEqual(info["text"], "Привет")
        self.assertFalse(info["truncated"])

        info = validate_file_upload(
            self._upload("note.txt", "Привет".encode("cp1251")),
        )
        self.assertEqual(info["text"], "Привет")

    def test_text_is_sanitized_and_capped(self):
        from ai.services.file_upload import validate_file_upload

        payload = ("A" * 50) + "\r\n\r\n\r\n" + ("B" * 50)
        info = validate_file_upload(self._upload("a.py", payload.encode("utf-8")))
        self.assertEqual(info["text"], ("A" * 50) + "\n\n" + ("B" * 50))

        info = validate_file_upload(self._upload("long.txt", b"a" * 60001))
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["text"]), 60000)

    def test_binary_and_empty_text_rejected(self):
        self._assert_code("bin.txt", b"\x00\x01\x02\x03", "file_binary")
        self._assert_code("empty.txt", b"", "file_bad")
        self._assert_code("space.txt", b"  \r\n\t ", "file_no_text")

    def test_unsupported_extensions(self):
        for name in ("a.exe", "a.zip", "a.svg", "a.doc", "a.docm", "a.xls", "a.xlsm", "a.bin"):
            with self.subTest(name=name):
                self._assert_code(name, b"payload", "file_unsupported_type")

    def test_size_limit_new_and_legacy_keys(self):
        from django.test import override_settings

        from ai.services.file_upload import max_size_mb

        with override_settings(AI_FILE_MAX_SIZE_MB=0, AI_PDF_MAX_SIZE_MB=0):
            self.assertEqual(max_size_mb(), 10)
        with override_settings(AI_FILE_MAX_SIZE_MB=5):
            self.assertEqual(max_size_mb(), 5)
        with override_settings(AI_FILE_MAX_SIZE_MB=0, AI_PDF_MAX_SIZE_MB=7):
            self.assertEqual(max_size_mb(), 7)

        with override_settings(AI_FILE_MAX_SIZE_MB=1, AI_PDF_MAX_SIZE_MB=0):
            self._assert_code("big.txt", b"a" * (1024 * 1024 + 1), "file_too_large")
        with override_settings(AI_FILE_MAX_SIZE_MB=0, AI_PDF_MAX_SIZE_MB=1):
            self._assert_code("big.txt", b"a" * (1024 * 1024 + 1), "file_too_large")

    def test_pdf_regression(self):
        self._assert_code("doc.pdf", b"<html>hello</html>", "file_bad")
        self._assert_code("secret.pdf", self._blank_pdf(encrypt="pw"), "file_encrypted")
        self._assert_code("bad.pdf", self._blank_pdf(open_action=True), "file_active_content")
        self._assert_code("blank.pdf", self._blank_pdf(), "file_no_text")

    def test_docx_extraction_and_guards(self):
        from ai.services.file_upload import validate_file_upload

        info = validate_file_upload(self._upload("doc.docx", _docx_zip(("Первая", "Вторая"))))
        self.assertEqual(info["kind"], "docx")
        self.assertEqual(info["text"], "Первая\nВторая")

        self._assert_code(
            "macro.docx", _docx_zip(extra={"word/vbaProject.bin": b"x"}),
            "file_active_content",
        )
        self._assert_code(
            "doctype.docx", _docx_zip(document_xml=b"<!DOCTYPE x><word/>"),
            "file_active_content",
        )
        self._assert_code("notzip.docx", b"plain", "file_bad")
        self._assert_code("badxml.docx", _docx_zip(document_xml=b"<broken"), "file_bad")
        self._assert_code(
            "bomb.docx", _docx_zip(extra={"word/media/blob.bin": b"\x00" * (1024 * 1024)}),
            "file_bad",
        )

    def test_xlsx_extraction(self):
        from ai.services.file_upload import validate_file_upload

        info = validate_file_upload(self._upload("table.xlsx", _xlsx_bytes()))
        self.assertEqual(info["kind"], "xlsx")
        self.assertEqual(info["text"], "1\ta\n2\tb")
        self._assert_code("empty.xlsx", _xlsx_bytes(rows=()), "file_no_text")
        self._assert_code("bad.xlsx", b"not a zip", "file_bad")

    def test_images_and_magic(self):
        from ai.services.file_upload import validate_file_upload

        info = validate_file_upload(self._upload("pic.png", _PNG_BYTES))
        self.assertEqual(info["kind"], "image")
        self.assertEqual(info["mime"], "image/png")
        self.assertEqual(info["data"], _PNG_BYTES)

        info = validate_file_upload(
            self._upload("pic.webp", _WEBP_BYTES),
        )
        self.assertEqual(info["mime"], "image/webp")

        # magic решает тип: PNG-байты с расширением .jpg — отказ.
        self._assert_code("pic.jpg", _PNG_BYTES, "file_bad")
        self._assert_code("pic.png", b"not an image", "file_bad")
        self._assert_code("pic.svg", b"<svg/>", "file_unsupported_type")

    def test_sanitizes_filename_and_text(self):
        from ai.services.file_upload import sanitize_filename, sanitize_text

        self.assertEqual(sanitize_filename("../../etc/pass\x00wd.pdf"), "passwd.pdf")
        self.assertEqual(sanitize_text("A\x00B\r\n\r\n\r\nC  \nD"), "AB\n\nC\nD")

    def test_build_file_block_is_localized(self):
        from ai.services.file_upload import build_file_block

        pdf = {"kind": "pdf", "name": "lecture.pdf", "pages": 3, "text": "Hello\x00 world"}
        self.assertIn("Содержимое PDF-файла", build_file_block(pdf, "Russian"))
        self.assertIn("PDF file content", build_file_block(pdf, "English"))
        self.assertIn("Contenu du fichier PDF", build_file_block(pdf, "French"))
        self.assertEqual(
            build_file_block({"kind": "text", "name": "x.txt", "text": "  \x00  "}, "Russian"),
            "",
        )
        self.assertEqual(build_file_block({"kind": "exe", "text": "x"}), "")

        docx = {"kind": "docx", "name": "a.docx", "text": "DOCX TEXT"}
        self.assertTrue(build_file_block(docx, "Russian").startswith(
            "[Содержимое документа DOCX: a.docx]\nDOCX TEXT"
        ))
        truncated = {"kind": "text", "name": "a.txt", "text": "x", "truncated": True}
        self.assertIn("— обрезано]", build_file_block(truncated, "Russian"))

    def test_image_block_is_marker_only(self):
        from ai.services.file_upload import build_file_block

        block = build_file_block(
            {"kind": "image", "name": "pic.png", "mime": "image/png", "data": _PNG_BYTES},
            "Russian",
        )
        self.assertEqual(block, "[Изображение: pic.png]")
        self.assertNotIn("base64", block)

    def test_file_supports_vision_uses_registry(self):
        from ai.services.file_upload import file_supports_vision

        self.assertTrue(file_supports_vision("Ollama_Gemma_4_Cloud"))
        self.assertFalse(file_supports_vision("Ollama_DeepSeek_V4_Pro_Cloud"))
        self.assertFalse(file_supports_vision("does_not_exist"))
        self.assertFalse(file_supports_vision(""))
        # Личная модель без пользователя не резолвится.
        self.assertFalse(file_supports_vision("User_1"))

    def test_image_token_store_is_single_use_and_owner_bound(self):
        from ai.services.file_upload import store_image_token, take_image_token

        token = store_image_token("user:1", "pic.png", "image/png", _PNG_BYTES)
        self.assertTrue(token)
        # Чужой владелец не получает и НЕ сжигает токен.
        self.assertIsNone(take_image_token(token, "user:2"))
        stored = take_image_token(token, "user:1")
        self.assertEqual(stored["data"], _PNG_BYTES)
        self.assertEqual(stored["mime"], "image/png")
        self.assertIsNone(take_image_token(token, "user:1"))
        self.assertIsNone(take_image_token("", "user:1"))

    def test_image_token_store_failure_is_honest(self):
        from ai.services import file_upload

        with patch.object(file_upload.cache, "set", side_effect=RuntimeError("down")):
            with self.assertRaises(file_upload.FileValidationError) as ctx:
                file_upload.store_image_token("user:1", "pic.png", "image/png", _PNG_BYTES)
        self.assertEqual(ctx.exception.code, "file_store_unavailable")

    def test_attachment_payload_prefers_file_and_accepts_legacy_pdf(self):
        from ai.services.file_upload import attachment_payload

        self.assertEqual(
            attachment_payload({"file": {"kind": "text", "text": "x"}}),
            {"kind": "text", "text": "x"},
        )
        self.assertEqual(
            attachment_payload({"pdf": {"name": "a.pdf", "text": "x"}}),
            {"name": "a.pdf", "text": "x", "kind": "pdf"},
        )
        self.assertIsNone(attachment_payload({"message": "hi"}))
        self.assertIsNone(attachment_payload("nope"))

class FileComposerTests(TestCase):
    """Вложение добавляется к сообщению любого режима, не подменяя его."""

    class _Resolver:
        async def resolve_text(self, *args, **kwargs):
            return "SYSTEM"

    def _build(self, builder, data):
        import asyncio

        return asyncio.run(builder().build(data, self._Resolver()))

    def test_chat_file_after_message_before_preprompt(self):
        from ai.services.message_composer import ChatModeBuilder

        message = self._build(ChatModeBuilder, {
            "message": "Hi",
            "language": "English",
            "preprompt": "42",
            "file": {"kind": "pdf", "name": "doc.pdf", "pages": 1, "text": "PDF TEXT"},
        })
        self.assertTrue(message.startswith("Preprompt: SYSTEM"))
        self.assertIn("PDF file content", message)
        self.assertLess(message.index("Preprompt: SYSTEM"), message.index("PDF TEXT"))
        self.assertLess(message.index("PDF TEXT"), message.index("Hi"))

    def test_chat_legacy_pdf_key_still_composes(self):
        from ai.services.message_composer import ChatModeBuilder

        message = self._build(ChatModeBuilder, {
            "message": "Hi",
            "language": "English",
            "pdf": {"name": "doc.pdf", "pages": 1, "text": "PDF TEXT"},
        })
        self.assertIn("PDF TEXT", message)

    def test_chat_image_is_marker_only(self):
        from ai.services.message_composer import ChatModeBuilder

        message = self._build(ChatModeBuilder, {
            "message": "What is this?",
            "language": "English",
            "file": {"kind": "image", "name": "pic.png", "mime": "image/png"},
        })
        self.assertIn("[Image: pic.png]", message)
        self.assertNotIn("base64", message)

    def test_solve_and_find_error_include_file(self):
        from ai.services.message_composer import FindErrorModeBuilder, SolveModeBuilder

        solve = self._build(SolveModeBuilder, {
            "message": "Задача",
            "language": "Russian",
            "programming_language_name": "Python",
            "preprompt": "42",
            "file": {"kind": "docx", "name": "a.docx", "text": "FILE TEXT"},
        })
        self.assertIn("FILE TEXT", solve)
        self.assertLess(solve.index("Задача"), solve.index("FILE TEXT"))
        self.assertLess(solve.index("FILE TEXT"), solve.index("Preprompt: SYSTEM"))

        find_error = self._build(FindErrorModeBuilder, {
            "message": "Задача",
            "code": "print(1)",
            "language": "Russian",
            "programming_language_name": "Python",
            "file": {"kind": "xlsx", "name": "t.xlsx", "text": "FILE TEXT"},
        })
        self.assertIn("FILE TEXT", find_error)
        self.assertLess(find_error.index("print(1)"), find_error.index("FILE TEXT"))

    def test_find_error_includes_solved_reference(self):
        """«В чём ошибка?»: принятый (решённый) код подаётся как эталон."""
        from ai.services.message_composer import FindErrorModeBuilder

        message = self._build(FindErrorModeBuilder, {
            "message": "Задача",
            "code": "print(1)",
            "language": "Russian",
            "programming_language_name": "Python",
            "reference_code": "print(2)",
        })
        self.assertIn("correct implementation", message)
        self.assertIn("Correct program:", message)
        self.assertIn("print(2)", message)
        # Сначала ошибочный код, затем эталон.
        self.assertLess(message.index("print(1)"), message.index("print(2)"))

    def test_find_error_without_reference_uses_prompt_only(self):
        """Нет решённой задачи — эталонного блока нет, опираемся на промпт."""
        from ai.services.message_composer import FindErrorModeBuilder

        message = self._build(FindErrorModeBuilder, {
            "message": "Задача",
            "code": "print(1)",
            "language": "Russian",
            "programming_language_name": "Python",
        })
        self.assertNotIn("correct implementation", message)

    def test_empty_file_is_ignored(self):
        from ai.services.message_composer import ChatModeBuilder

        message = self._build(ChatModeBuilder, {
            "message": "Hi", "language": "English", "file": {"kind": "text", "text": ""},
        })
        self.assertEqual(message, "Hi")

class UploadFileViewTests(TestCase):
    """HTTP /ai/api/file/: валидация, vision-гейт картинок, токен вместо байтов."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="file-user", password="x")

    def _post(self, name, data, model="Ollama_DeepSeek_V4_Pro_Cloud",
              access=True, enabled=True):
        from django.core.files.uploadedfile import SimpleUploadedFile

        request = self.factory.post(
            "/ai/api/file/",
            data={"model": model, "file": SimpleUploadedFile(name, data)},
        )
        request.user = self.user
        request.session = {}
        with patch("ai.views._has_page_access", return_value=access), \
                patch("ai.views._is_ai_app_enabled", return_value=enabled):
            from ai.views import upload_file_view

            return upload_file_view(request)

    def test_denies_without_page_access(self):
        response = self._post("a.txt", b"hello", access=False)
        self.assertEqual(response.status_code, 403)

    def test_404_when_ai_disabled(self):
        response = self._post("a.txt", b"hello", enabled=False)
        self.assertEqual(response.status_code, 404)

    def test_text_file_works_for_text_only_model(self):
        response = self._post("notes.txt", "Привет".encode("utf-8"))
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["kind"], "text")
        self.assertEqual(payload["text"], "Привет")
        self.assertNotIn("data", payload)

    def test_image_requires_vision(self):
        response = self._post(
            "pic.png", _PNG_BYTES, model="Ollama_DeepSeek_V4_Pro_Cloud",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content)["code"], "file_requires_vision")

    def test_image_with_vision_returns_token_not_bytes(self):
        from ai.services.file_upload import attachment_owner, take_image_token

        response = self._post("pic.png", _PNG_BYTES, model="Ollama_Gemma_4_Cloud")
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["kind"], "image")
        self.assertTrue(payload["token"])
        self.assertNotIn("data", payload)
        self.assertNotIn("base64", response.content.decode())
        stored = take_image_token(payload["token"], attachment_owner(self.user))
        self.assertEqual(stored["data"], _PNG_BYTES)

    def test_invalid_file_returns_400(self):
        response = self._post("bad.exe", b"x")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["code"], "file_unsupported_type")

    def test_cache_failure_returns_503(self):
        from ai.services.file_upload import FileValidationError

        with patch(
            "ai.views.store_image_token",
            side_effect=FileValidationError("file_store_unavailable"),
        ):
            response = self._post("pic.png", _PNG_BYTES, model="Ollama_Gemma_4_Cloud")
        self.assertEqual(response.status_code, 503)

    def test_legacy_pdf_route_alias(self):
        from django.urls import reverse

        self.assertEqual(reverse("upload_file"), "/ai/api/file/")
        self.assertEqual(reverse("upload_pdf"), "/ai/api/pdf/")

class ConsumerAttachmentTests(TestCase):
    """WS: гейты вложений, токен → images, эхо/лог без байтов."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ws-file-user", password="x")

    def _consumer(self):
        from ai.consumers import MyConsumer

        consumer = MyConsumer()
        consumer.scope = {"session": {}}
        consumer.user = self.user
        consumer.user_info = {}
        consumer.user_id = "ws-file-user"
        consumer.client_id = "cid"
        consumer.send = AsyncMock()
        consumer.composer = MagicMock()
        consumer.composer.compose = AsyncMock(return_value=("COMPOSED", "chat"))
        consumer.prompt_resolver = MagicMock()
        consumer.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=(None, None, None),
        )
        consumer.prompt_resolver.resolve_model_names = AsyncMock(
            return_value=(None, None),
        )
        consumer.formatter = MagicMock()
        # Эхо «Вы: …» формируется ДО вызова модели; подменяем на сам display_message.
        consumer.formatter.format_user_processing.side_effect = (
            lambda start_str, display_message, language: display_message
        )
        consumer.formatter.format_duration.return_value = "1s"
        consumer.formatter.format_success.return_value = "OK"
        consumer.formatter.format_simple_success.return_value = "ERR"
        consumer.log_writer = MagicMock()
        consumer.log_writer.create = AsyncMock(return_value=object())
        consumer.log_writer.update_success = AsyncMock()
        consumer.log_writer.update_error = AsyncMock()
        consumer._get_identity_for_log = MagicMock(return_value={
            "user": self.user,
            "username": "ws-file-user",
            "external_user_id": "1",
            "user_full_name": "U",
        })
        consumer.caller = MagicMock()
        consumer.caller.call = AsyncMock(return_value=SimpleNamespace(
            is_error=False, response_text="ANSWER", tokens=5,
            model_title="T", prompt_tokens=2,
        ))
        return consumer

    @staticmethod
    def _run(consumer, data):
        async_to_sync(consumer._handle_message)(data)

    @staticmethod
    def _sent(consumer):
        return [call.kwargs.get("text_data", "") for call in consumer.send.await_args_list]

    def test_unknown_kind_rejected(self):
        consumer = self._consumer()
        self._run(consumer, {
            "type": "1", "value": "Ollama_Gemma_4_Cloud",
            "file": {"kind": "zip", "name": "a.zip"},
        })
        self.assertIn("не поддерживается", "\n".join(self._sent(consumer)))
        consumer.caller.call.assert_not_awaited()

    def test_inline_image_bytes_rejected(self):
        consumer = self._consumer()
        self._run(consumer, {
            "type": "1", "value": "Ollama_Gemma_4_Cloud",
            "file": {"kind": "image", "name": "pic.png", "token": "t", "data": _PNG_BYTES},
        })
        self.assertIn("Не удалось прочитать файл", "\n".join(self._sent(consumer)))
        consumer.caller.call.assert_not_awaited()

    def test_image_requires_vision(self):
        consumer = self._consumer()
        self._run(consumer, {
            "type": "1", "value": "Ollama_DeepSeek_V4_Pro_Cloud",
            "file": {"kind": "image", "name": "pic.png", "token": "t"},
        })
        self.assertIn("со зрением", "\n".join(self._sent(consumer)))
        consumer.caller.call.assert_not_awaited()

    def test_expired_image_token_rejected(self):
        consumer = self._consumer()
        self._run(consumer, {
            "type": "1", "value": "Ollama_Gemma_4_Cloud",
            "file": {"kind": "image", "name": "pic.png", "token": "missing"},
        })
        self.assertIn("Вложение устарело", "\n".join(self._sent(consumer)))
        consumer.caller.call.assert_not_awaited()

    def test_image_token_flows_to_caller_without_ws_bytes(self):
        from ai.services.file_upload import attachment_owner, store_image_token

        token = store_image_token(
            attachment_owner(self.user), "pic.png", "image/png", _PNG_BYTES,
        )
        consumer = self._consumer()
        data = {
            "type": "1", "value": "Ollama_Gemma_4_Cloud", "message": "Что тут?",
            "file": {"kind": "image", "name": "pic.png", "token": token},
        }
        self._run(consumer, data)

        compose_data = consumer.composer.compose.await_args.args[0]
        self.assertEqual(compose_data["file"]["kind"], "image")
        self.assertNotIn("data", compose_data["file"])
        self.assertNotIn("token", compose_data["file"])

        call_kwargs = consumer.caller.call.await_args.kwargs
        self.assertEqual(call_kwargs["images"], [{"mime": "image/png", "data": _PNG_BYTES}])
        log_message = consumer.log_writer.create.await_args.kwargs["message"]
        self.assertNotIn("base64", log_message)
        sent = "\n".join(self._sent(consumer))
        self.assertNotIn("base64", sent)
        self.assertIn("📎 pic.png", sent)

    def test_legacy_pdf_normalized_and_composed(self):
        consumer = self._consumer()
        data = {
            "type": "1", "value": "Ollama_DeepSeek_V4_Pro_Cloud", "message": "Read it",
            "pdf": {"name": "doc.pdf", "pages": 2, "text": "PDF TEXT"},
        }
        self._run(consumer, data)

        self.assertNotIn("pdf", data)
        self.assertEqual(data["file"]["kind"], "pdf")
        compose_data = consumer.composer.compose.await_args.args[0]
        self.assertEqual(compose_data["file"]["text"], "PDF TEXT")
        sent = "\n".join(self._sent(consumer))
        self.assertIn("📎 doc.pdf", sent)
        self.assertNotIn("PDF TEXT", sent)
        self.assertEqual(
            consumer.log_writer.create.await_args.kwargs["message"], "COMPOSED",
        )
        self.assertIsNone(consumer.caller.call.await_args.kwargs["images"])

    def test_text_attachment_available_to_text_only_model(self):
        consumer = self._consumer()
        self._run(consumer, {
            "type": "3", "value": "Ollama_DeepSeek_V4_Pro_Cloud",
            "message": "Find the error", "code": "print(1)",
            "file": {"kind": "text", "name": "a.py", "text": "CODE"},
        })
        call_kwargs = consumer.caller.call.await_args.kwargs
        self.assertIsNone(call_kwargs["images"])
        compose_data = consumer.composer.compose.await_args.args[0]
        self.assertEqual(compose_data["file"]["kind"], "text")

class ProviderImagePayloadTests(SimpleTestCase):
    """Multimodal-проводка: Ollama images, OpenRouter content parts, без base64 в истории."""

    def test_ollama_message_carries_raw_image_bytes(self):
        from ai.model_clients import ollama

        captured = {}

        class _Chunk:
            message = SimpleNamespace(content="ok", thinking="")
            done_reason = "stop"
            eval_count = 1
            prompt_eval_count = 1

        class _Client:
            def chat(self, **kwargs):
                captured.update(kwargs)
                return iter([_Chunk()])

        images = [{"mime": "image/png", "data": _PNG_BYTES}]
        with patch.object(ollama, "_get_client", return_value=_Client()):
            ollama._stream_once("m", "hi", 0.7, 100, images=images)
        self.assertEqual(captured["messages"][0]["images"], [_PNG_BYTES])

    def test_openrouter_uses_data_url_but_history_stays_text(self):
        import base64
        import asyncio

        from ai.model_clients import _base, openrouter
        from ai.model_clients.history import conversation_history

        captured = {}

        class _Response:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 1, "prompt_tokens": 1},
                }

        def _fake_post(url, json=None, headers=None, proxies=None, timeout=None):
            captured["payload"] = json
            return _Response()

        user_id = "img-test-openrouter"
        conversation_history.reset(user_id)
        images = [{"mime": "image/png", "data": _PNG_BYTES}]
        # В main OpenRouter делегирует в _base.ask_openai_compatible, поэтому
        # патчим HTTP-вызов общего OpenAI-совместимого клиента.
        with patch.object(_base.requests, "post", side_effect=_fake_post):
            asyncio.run(openrouter._ask_openrouter("hi", user_id, "m", images=images))

        current = captured["payload"]["messages"][-1]["content"]
        self.assertIsInstance(current, list)
        self.assertEqual(current[0], {"type": "text", "text": "hi"})
        expected = "data:image/png;base64," + base64.b64encode(_PNG_BYTES).decode("ascii")
        self.assertEqual(current[1]["image_url"]["url"], expected)

        history = conversation_history.get(user_id)
        self.assertEqual(history[0], {"role": "user", "content": "hi"})
        self.assertNotIn("base64", json.dumps(history))
        conversation_history.reset(user_id)

class ModelCallerImageGateTests(SimpleTestCase):
    """Защита в глубину: images не уходят text-only провайдеру."""

    def test_text_only_provider_rejects_images(self):
        from ai.services.model_caller import ModelCaller

        caller = ModelCaller(_StubRegistry(_text_only_handler))
        result = async_to_sync(caller.call)(
            "hi", "c", "Stub", language="Russian",
            images=[{"mime": "image/png", "data": _PNG_BYTES}],
        )
        self.assertTrue(result.is_error)
        self.assertIn("со зрением", result.response_text)

    def test_image_provider_receives_images(self):
        from ai.services.model_caller import ModelCaller

        caller = ModelCaller(_StubRegistry(_ollama_like_handler))
        images = [{"mime": "image/png", "data": _PNG_BYTES}]
        result = async_to_sync(caller.call)("hi", "c", "Stub", images=images)
        self.assertFalse(result.is_error)
        self.assertEqual(_ollama_like_handler.seen, images)

    def test_text_only_call_without_images_still_works(self):
        from ai.services.model_caller import ModelCaller

        caller = ModelCaller(_StubRegistry(_text_only_handler))
        result = async_to_sync(caller.call)("hi", "c", "Stub")
        self.assertFalse(result.is_error)

    def test_supports_images_whitelist(self):
        from ai.model_clients import supports_images

        self.assertFalse(supports_images(_text_only_handler))
        self.assertTrue(supports_images(_ollama_like_handler))

class TopPanelIncludeTests(SimpleTestCase):
    """Шапка — единый partial; активный пункт режима берётся из active_page."""

    @staticmethod
    def _render(active_page, **extra):
        from django.template.loader import render_to_string

        context = {
            "active_page": active_page,
            "saved_lang": "Russian",
            "t": {},
            "available_models": [],
            "user_models_options": [],
            "shared_user_models": [],
            "public_user_models": [],
            "last_update_date": None,
        }
        context.update(extra)
        return render_to_string("ai/_top_panel.html", context)

    def test_active_page_marks_only_its_mode(self):
        import re

        def selected(panel, link):
            # Разметка может переносить строку между data-link и selected —
            # проверяем whitespace-независимо.
            return re.search(
                re.escape(f'data-link="{link}"') + r'\s+selected', panel,
            ) is not None

        chat = self._render("chat")
        self.assertTrue(selected(chat, "/ai/chat/"))
        self.assertFalse(selected(chat, "/ai/solve-problem/"))
        self.assertTrue(selected(self._render("solve"), "/ai/solve-problem/"))
        self.assertTrue(selected(self._render("find_error"), "/ai/find-error/"))
        panel = self._render("my_models")
        self.assertFalse(selected(panel, "/ai/chat/"))
        self.assertFalse(selected(panel, "/ai/solve-problem/"))
        self.assertFalse(selected(panel, "/ai/find-error/"))

    def test_model_option_carries_vision_flag_for_client_gate(self):
        from ai.model_clients import registry

        model = {
            "key": "Ollama_Gemma_4_Cloud",
            "title": "Ollama Gemma 4",
            "capabilities": registry.capabilities("Ollama_Gemma_4_Cloud"),
        }
        panel = self._render(
            "chat",
            available_models=[model],
            default_model_key=model["key"],
        )
        self.assertIn('id="selectLang"', panel)
        self.assertIn('id="selectType"', panel)
        self.assertIn('data-vision="1"', panel)
        self.assertNotIn('id="selectModelSort"', panel)
        # Каталог — плоский: групп «Часто используемые»/«Все модели»/
        # «Экспериментальные» в селекторе нет.
        self.assertNotIn('data-ai-group="favorites"', panel)
        self.assertNotIn('data-ai-group="all"', panel)
        self.assertNotIn('data-ai-group="experimental"', panel)

    def test_user_model_option_uses_supports_vision(self):
        panel = self._render(
            "chat",
            user_models_options=[{"key": "User_1", "title": "Mine", "supports_vision": True}],
        )
        self.assertIn('data-vision="1"', panel)

class AttachmentMarkupTests(TestCase):
    """Единая разметка вложения на всех трёх клиентских страницах.

    Кнопка «📎 Файл» видна всегда (не только vision-моделям): документы
    принимает любая модель. Картинки отсекает клиентский/серверный
    vision-гейт, а не скрытие контрола.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="attach-markup-user", password="x",
        )

    def _render(self, view, url):
        request = self.factory.get(url)
        request.user = self.user
        request.session = {}
        request.user_info = {"userId": "attach-markup-user"}
        request.COOKIES = {"userId": "attach-markup-user"}
        with patch(
            "ai.views.AIAppSettings.get_solo",
            return_value=SimpleNamespace(is_enabled=True),
        ), patch("ai.views.get_available_model_options", return_value=[]):
            response = view(request)
        self.assertEqual(response.status_code, 200)
        return response.content.decode("utf-8")

    def _assert_attachment_markup(self, html):
        self.assertIn('id="fileAttach"', html)
        self.assertIn('id="fileInput"', html)
        self.assertIn('id="fileAttachBtn"', html)
        self.assertIn('id="fileAttachStatus"', html)
        # Обёртка не скрыта: контрол доступен при любой модели.
        wrapper = re.search(r'<div class="file-attach" id="fileAttach"[^>]*>', html)
        self.assertIsNotNone(wrapper)
        self.assertNotIn("hidden", wrapper.group(0))
        self.assertRegex(html, r'data-max-mb="\d+"')
        for ext in (".pdf", ".docx", ".xlsx", ".png", ".webp", ".py", ".txt"):
            self.assertIn(ext, html)
        # PDF-only UI не должен вернуться.
        self.assertNotIn('id="pdfAttach"', html)
        self.assertNotIn('id="pdfInput"', html)

    def test_chat_page_has_universal_attachment(self):
        self._assert_attachment_markup(self._render(chat_view, "/ai/chat/"))

    def test_solve_page_has_universal_attachment(self):
        from ai.views import decide_task_view

        self._assert_attachment_markup(self._render(decide_task_view, "/ai/solve-problem/"))

    def test_find_error_page_has_universal_attachment(self):
        from ai.views import find_error_view

        self._assert_attachment_markup(self._render(find_error_view, "/ai/find-error/"))

class ClientStringsTests(SimpleTestCase):
    """client_strings(): словарь первого рендера для трёх языков."""

    def test_all_languages_have_same_keys(self):
        from ai.core.i18n import _CLIENT_STRINGS
        key_sets = [set(table) for table in _CLIENT_STRINGS.values()]
        self.assertEqual(key_sets[0], key_sets[1], "ключи client_strings расходятся ru/en")
        self.assertEqual(key_sets[1], key_sets[2], "ключи client_strings расходятся en/fr")

    def test_language_values(self):
        from ai.core.i18n import client_strings
        self.assertEqual(client_strings("Русский")["send"], "Отправить")
        self.assertEqual(client_strings("English")["send"], "Send")
        self.assertEqual(client_strings("Français")["send"], "Envoyer")

    def test_unknown_language_falls_back_to_russian(self):
        from ai.core.i18n import client_strings
        self.assertEqual(client_strings(""), client_strings("Русский"))
        self.assertEqual(client_strings("Klingon"), client_strings("Русский"))

class WsTextTests(SimpleTestCase):
    """ws_text(): локализованные серверные тексты WS-протокола."""

    def test_langs_have_same_keys(self):
        from ai.core.i18n import _WS_STRINGS
        key_sets = [set(table) for table in _WS_STRINGS.values()]
        self.assertEqual(key_sets[0], key_sets[1], "ключи ws_text расходятся ru/en")
        self.assertEqual(key_sets[1], key_sets[2], "ключи ws_text расходятся en/fr")

    def test_placeholder_formatting(self):
        from ai.core.i18n import ws_text
        self.assertEqual(
            ws_text("English", "model_not_found", model_key="Web_DeepSeek"),
            "Model Web_DeepSeek not found. Please use the available models.",
        )
        self.assertEqual(
            ws_text("Français", "processing", message="Bonjour"),
            "Traitement de votre requête. Vous : Bonjour",
        )

    def test_russian_default_and_cleared(self):
        from ai.core.i18n import ws_text
        # Пустой язык → русский; формулировки RU сниффятся фронтендом.
        self.assertEqual(ws_text("", "cleared"), "Контекст очищен")
        self.assertIn("Запрос успешно обработан", ws_text("Русский", "success_head"))

    def test_unknown_key_returns_key(self):
        from ai.core.i18n import ws_text
        self.assertEqual(ws_text("English", "no_such_key"), "no_such_key")

class HumanizeErrorLanguageTests(SimpleTestCase):
    """humanize_model_error(language=...): локализация friendly-текстов."""

    def test_pattern_matched_localized(self):
        from ai.model_clients.exceptions import humanize_model_error
        ru, _ = humanize_model_error("Код 429: превышен лимит", language="Русский")
        en, _ = humanize_model_error("Код 429: превышен лимит", language="English")
        fr, _ = humanize_model_error("Код 429: превышен лимит", language="Français")
        self.assertIn("429", ru)
        self.assertIn("429", en)
        self.assertIn("429", fr)
        self.assertNotEqual(en, ru)
        self.assertNotEqual(fr, ru)

    def test_detail_label_localized(self):
        from ai.model_clients.exceptions import humanize_model_error
        _, detailed_en = humanize_model_error(
            "Error 401: unauthorized", include_detail=True, language="English")
        self.assertIn("Technical detail", detailed_en)
        _, detailed_ru = humanize_model_error(
            "Error 401: unauthorized", include_detail=True, language="Русский")
        self.assertIn("Техническая деталь", detailed_ru)

    def test_default_language_is_russian(self):
        from ai.model_clients.exceptions import humanize_model_error
        no_lang, _ = humanize_model_error("Код 429: превышен лимит")
        ru, _ = humanize_model_error("Код 429: превышен лимит")
        self.assertEqual(no_lang, ru)

    def test_long_text_passthrough_untouched(self):
        from ai.model_clients.exceptions import humanize_model_error
        raw = "x" * 400
        text, _ = humanize_model_error(raw)
        self.assertEqual(text, raw)

class WsStatusMarkerTests(SimpleTestCase):
    """Структурированный статус терминальных WS-сообщений (протокол фронтенда)."""

    def test_with_status_appends_marker(self):
        from ai.consumers import _with_status
        payload = _with_status("Контекст очищен", "cleared")
        self.assertTrue(payload.endswith("\n[[ai-status:cleared]]"))
        self.assertTrue(payload.startswith("Контекст очищен"))

    def test_format_success_carries_success_and_language(self):
        from ai.consumers import ResponseFormatter
        payload = ResponseFormatter().format_success(
            "12:00:00", "Model A", "1.000 сек", "answer", 5, "English")
        self.assertTrue(payload.endswith("[[ai-status:success]]"))
        self.assertIn("Model:", payload)
        self.assertIn("Tokens spent: 5", payload)

    def test_processing_marker(self):
        from ai.consumers import ResponseFormatter
        payload = ResponseFormatter().format_user_processing("12:00:00", "Hi", "English")
        self.assertTrue(payload.endswith("[[ai-status:processing]]"))
        self.assertIn("Processing your request. You: Hi", payload)

    def test_error_status_on_simple_success(self):
        from ai.consumers import ResponseFormatter
        payload = ResponseFormatter().format_simple_success(
            "12:00:00", "boom", "English", status="error")
        self.assertTrue(payload.endswith("[[ai-status:error]]"))

    def test_format_duration_localized(self):
        from ai.consumers import ResponseFormatter
        f = ResponseFormatter()
        self.assertIn("s", f.format_duration(30.5, "English"))
        self.assertIn("сек", f.format_duration(30.5, "Русский"))
        self.assertIn("мин", f.format_duration(120.0, "Русский"))
        self.assertIn("min", f.format_duration(120.0, "English"))

class BaseChatTemplateLocalizationTests(SimpleTestCase):
    """base_chat.html рендерится во всех трёх языках из t = client_strings()."""

    def _render(self, lang, can_access_admin=True):
        import datetime
        from django.template.loader import render_to_string
        from ai.core.i18n import client_strings
        request = self.factory.get("/ai/chat/")
        context = {
            "request": request,
            "t": client_strings(lang),
            "can_access_admin": can_access_admin,
            "available_models": [
                {"key": "X_1", "title": "X 1"},
                {"key": "OR_X", "title": "X Open"},
            ],
            "default_model_key": "X_1",
            "saved_lang": lang,
            "last_update_date": timezone.make_aware(datetime.datetime(2026, 10, 13)),
            "ai_wizard": None,
        }
        return render_to_string("ai/base_chat.html", context)

    def setUp(self):
        self.factory = RequestFactory()

    def test_default_russian(self):
        html = self._render("Русский")
        self.assertIn("Отправить", html)
        # Каталог — плоский список: заголовков групп нет, все модели видны.
        self.assertIn('value="X_1"', html)
        self.assertIn('value="OR_X"', html)
        self.assertNotIn('data-ai-group="favorites"', html)
        self.assertNotIn('data-ai-group="all"', html)
        self.assertNotIn('data-ai-group="experimental"', html)
        self.assertIn("Админ-Панель", html)
        # Верхняя панель: «Мои модели» — всем, админка — по правам.
        self.assertIn('id="myModelsTopBtn"', html)
        self.assertIn('id="adminPanelTopBtn"', html)
        self.assertNotIn('class="sidebar"', html)
        self.assertNotIn("toggle-button", html)

    def test_plain_user_has_no_admin_panel_link(self):
        html = self._render("Русский", can_access_admin=False)
        self.assertIn('id="myModelsTopBtn"', html)
        self.assertIn("Мои AI-модели", html)
        self.assertNotIn('id="adminPanelTopBtn"', html)
        self.assertNotIn("Админ-Панель", html)

    def test_english_render(self):
        html = self._render("English")
        self.assertIn(">Send<", html)
        self.assertIn("Admin Panel", html)
        self.assertIn('value="OR_X"', html)
        self.assertNotIn('data-ai-group="experimental"', html)

    def test_french_render(self):
        html = self._render("Français")
        self.assertIn("Envoyer", html)
        self.assertIn('value="X_1"', html)
        self.assertIn("Panneau Admin", html)

    def test_browser_check_loads_before_common_js(self):
        """Предупреждение об устаревшем браузере обязано грузиться ДО
        ai-common.js: старый движок бросает SyntaxError на его синтаксисе и
        не выполняет ни одного скрипта страницы — проверка внутри
        ai-common.js не запустилась бы вовсе."""
        html = self._render("Русский")
        # Ищем именно теги <script src=…>: имена файлов упоминаются и в
        # комментарии-пояснении выше тега.
        browser = html.index('src="/ai/assets/admin/js/ai-browser-check.js')
        common = html.index('src="/ai/assets/admin/js/ai-common.js')
        self.assertLess(browser, common)

class MpaMultiWindowExtractionTests(SimpleTestCase):
    """Multi-window экстрактор С-МПА (лог #2606801, «выкусывания навсегда»):
    модель пишет СПЛОШНУЮ простыню рассуждения без фенсов и внутри неё
    ПОЛНОСТЬЮ проговаривает программу (иногда несколько раз). Конвейер
    должен вернуть финальную программу, а не «Не удалось извлечь код»."""

    def _c(self, text, ext=".mpc"):
        from ai.runners.arm_runner import _extract_code_from_response
        return _extract_code_from_response(text, file_extension=ext)

    def _wall(self, prog, repeat=2):
        """Простыня размышлений: программа внутри прозы, repeat раз."""
        wall = "We need to answer only code.\n" + prog
        for _ in range(repeat - 1):
            wall += "\nLet me re-verify. The final answer program is:\n" + prog
        return wall

    def test_program_extracted_from_prose_wall(self):
        """Проза-простыня без фенсов вокруг программы → извлекается программа,
        проза не тянетя и не склеивает две программы в одного кандидата."""
        prog = (
            "int __in __bits(16) a;\nint __in __bits(16) b;\n"
            "int __out __bits(16) y;\nvoid main() {\n"
            "  if (a > b) { { y = a; } } else { { y = b; } }\n}"
        )
        got = self._c(self._wall(prog), ext=".mpc")
        self.assertEqual(got, prog)

    def test_duplicate_program_between_windows_not_rejected(self):
        """Модель описывает программу дважды в разных местах текста: дубли
        МЕЖДУ окнами — норма (каждое окно закрывается на своём балансе скобок,
        а не растягивается до последней скобки файла)."""
        prog = (
            "int __in __bits(8) x;\nint __out __bits(8) z;\n"
            "void main() {\nz = x;\n}"
        )
        got = self._c(self._wall(prog, repeat=2), ext=".mpc")
        self.assertEqual(got, prog)

    def test_unbalanced_prose_window_dropped(self):
        """Фрагмент с `{` без закрытия внутри прозы отбрасывается СВОИМ окном:
        полная программа рядом всё равно извлекается."""
        small = "int __in __bits(8) x;\nint __out __bits(8) z;\nvoid main() {\nz = x;\n}"
        wall = (
            "Intro prose includes a broken fragment:\n"
            "void main() {\ny = something and then more prose never closes it\n"
            "Now the correct program:\n" + small + "\nDone."
        )
        self.assertEqual(self._c(wall, ext=".mpc"), small)

    def test_global_bits_declarations_are_kept(self):
        """Глобальные `unsigned __bits(3) x0;` — якоря-объявления: раньше они
        не распознавались, окно извлечения начиналось с `void main`, и
        глобальные переменные ТЕРЯЛИСЬ (кейс «выкусывания» у cmpa: в файл
        уходил голый main, а глобалы оставались в ответе модели)."""
        prog = (
            "unsigned __bits(3) x0;\n"
            "unsigned __bits(3) x1;\n"
            "unsigned __bits(3) y10;\n"
            "void main() {\n"
            "  y10 = x0 + x1;\n"
            "}"
        )
        wall = "Решение задачи:\n" + prog + "\nГотово."
        got = self._c(wall, ext=".mpc")
        self.assertIn("unsigned __bits(3) x0;", got)
        self.assertIn("unsigned __bits(3) y10;", got)
        self.assertIn("void main", got)

    def test_global_array_declarations_are_kept(self):
        """Глобальные МАССИВЫ на 100 элементов (`unsigned __bits(8) x[10];`)
        тоже якоря-объявления: окно начинается с них, а не с `void main`, —
        иначе в файл уходил голый main, а DL падал «Undefined variable x»
        (кейс «выкусывания на cmpa», задача #2606894)."""
        prog = (
            "unsigned __bits(8) x[100];\n"
            "unsigned __bits(8) y[100];\n"
            "unsigned __bits(16) d;\n"
            "\n"
            "void main() {\n"
            "  unsigned __bits(8) a, b;\n"
            "  int __bits(8) i;\n"
            "  for (i = 0; i < 100; i++) {\n"
            "    a = x[i];\n"
            "    b = y[i];\n"
            "    d = a + b;\n"
            "  }\n"
            "}"
        )
        got = self._c("Решение задачи:\n" + prog + "\nГотово.", ext=".mpc")
        self.assertIn("unsigned __bits(8) x[100];", got)
        self.assertIn("unsigned __bits(8) y[100];", got)
        self.assertIn("unsigned __bits(16) d;", got)
        self.assertIn("void main", got)
        self.assertEqual(got, prog)

    def test_plain_c_globals_above_ports_are_kept(self):
        """Обычные C-объявления БЕЗ портов выше деклараций `__out`
        (`char A[100];` — входной массив) не якоря: окно начиналось с
        `int __out __bits(16) res;`, и объявления ВЫШЕ него выпадали из кода
        («Undefined variable A» в DL; кейс «Реши задачу», C-МПА, фенс ```c,
        где массив стоит первой строкой)."""
        prog = (
            "char A[100];\n"
            "int __out __bits(16) res;\n"
            "\n"
            "void main() {\n"
            "  int i = 0;\n"
            "  if (A[0] == '#') {\n"
            "    res = 0;\n"
            "  }\n"
            "}"
        )
        fenced = "The code looks good. No comments, clean code.\n\n```c\n" + prog + "\n```\n"
        self.assertEqual(self._c(fenced, ext=".mpc"), prog)

    def test_local_declarations_are_not_anchors(self):
        """Локальные `int __bits(…)` внутри функции — НЕ якоря окна: раньше
        окно стартовало с `int __bits(8) i;` внутри fact(), и в код уходил
        хвост функции без портов и заголовка. Плюс одноимённые локальные
        `int __bits(16) f;` в fact() и main() — нормальный C, а не склейка
        двух программ: проверка дублей теперь только на файловом уровне."""
        prog = (
            "int __in __bits(16) x;\n"
            "int __in __bits(16) y;\n"
            "int __in __bits(8) a;\n"
            "int __in __bits(8) b;\n"
            "int __out __bits(16) R;\n"
            "\n"
            "int fact(int n) {\n"
            "    int __bits(16) f;\n"
            "    int __bits(8) i;\n"
            "    f = 1;\n"
            "    i = 1;\n"
            "    while (i <= n) {\n"
            "        f = f * i;\n"
            "        i = i + 1;\n"
            "    }\n"
            "    return f;\n"
            "}\n"
            "\n"
            "int main() {\n"
            "    int __bits(16) denom;\n"
            "    int __bits(16) f;\n"
            "    denom = a - b;\n"
            "    if (denom != 0) {\n"
            "        f = fact(x);\n"
            "        R = f + y / denom;\n"
            "    }\n"
            "}"
        )
        fenced = "```c\n" + prog + "\n```\n"
        self.assertEqual(self._c(fenced, ext=".mpc"), prog)

    def test_plain_globals_kept_across_blank_lines(self):
        """Подъём к глобальным объявлениям пересекает пустые строки и
        несколько объявлений подряд (`const int N` + массив + порт)."""
        prog = (
            "const int N = 10;\n"
            "\n"
            "char A[100];\n"
            "int __out __bits(16) res;\n"
            "void main() {\n"
            "  res = N;\n"
            "}"
        )
        self.assertEqual(self._c("Решение:\n" + prog + "\nГотово.", ext=".mpc"), prog)

    def test_pseudo_c_port_declarations_are_anchors(self):
        """Псевдо-C диалект портов («unsigned char __in __bits(8) N1;» — тип
        В НАЧАЛЕ строки) тоже является якорем-объявлением: регулярка матчила
        только старый DL-каркас «int N1 __in __bits(8);», окно снимали по main
        и порты выпадали — «Undefined variable N1» на DL (лог queue 15211904).
        Обычный `unsigned char n;` (без __in/__out/__bits) якорем НЕ станет."""
        prog = (
            "unsigned char __in __bits(8) N1;\n"
            "unsigned char __out __bits(8) R;\n"
            "void main() {\n"
            "  unsigned char n;\n"
            "  n = N1;\n"
            "  R = n;\n"
            "}"
        )
        wall = "Here is the solution program:\n" + prog + "\nHope this helps."
        self.assertEqual(self._c(wall, ext=".mpc"), prog)

    def test_window_closes_at_first_balanced_main(self):
        """Окно закрывается на ПЕРВОМ балансе скобок: два main подряд дают
        отдельных кандидатов («от анкера до конца файла» больше не существует)."""
        text = (
            "int __in __bits(8) x;\nvoid main() {\nx = 1;\n}\n"
            "Now reconsider: rewrite it again.\n"
            "void main() {\nx = 2;\n}\n"
        )
        # У decl+main-окна 4 строки против 3 у main-окон — выигрывает decl+main1.
        self.assertEqual(
            self._c(text, ext=".mpc"),
            "int __in __bits(8) x;\nvoid main() {\nx = 1;\n}",
        )

    def test_relaxed_keeps_prose_inside_window(self):
        """Relaxed-тир (прямые вызовы code_carver): строгий режим срезает прозу
        ВНУТРИ кандидата, relaxed сохраняет кандидата как есть."""
        from ai.services.code_carver import extract_mpa_c
        wall = "We need to answer only code.\n" + (
            "int __in __bits(8) x;\nint __out __bits(8) z;\nvoid main() {\n"
            "Here the model reasons at length in plain English and only later "
            "arrives at the assignment for the output bit.\n"
            "z = x;\n}"
        )
        strict = extract_mpa_c(wall)
        relaxed = extract_mpa_c(wall, relaxed=True)
        self.assertIn("z = x;", strict)
        self.assertNotIn("Here the model", strict)
        self.assertIn("z = x;", relaxed)
        self.assertIn("Here the model", relaxed)

    def test_gate_blocks_markerless_prose(self):
        """Гейт has_language_marker в _extract_code_from_response — единственный,
        relaxing не снимает его: без структурных маркеров (нет ни decl
        `__bits`, ни `void main()`) простыня → пусто."""
        self.assertEqual(self._c("We need to answer only code. No program here."), "")
        self.assertEqual(
            self._c("Sure. Here we go. Let me write it. Yes I will. Very short."), ""
        )

    def test_asm_program_extracted_from_prose_wall(self):
        """То же для i8086: программа-концевик внутри прозы возвращается целиком."""
        asm = "jmp begin\nbegin:\nmov ax, 1\nout 1\nEnds:\njmp Ends ;$E"
        self.assertEqual(self._c(self._wall(asm), ext=".i86"), asm)

    def test_helper_functions_before_main_are_kept(self):
        """Хелперы (abs_val/sign) ДО main — часть программы: окно от
        якоря-объявления закрывается на закрытии main, а НЕ на первой
        сбалансированной функции (иначе в code пишется голый main и DL
        падает «Undefined variable …», лог случая задачи №470/16126)."""
        prog = (
            "int __in __bits(16) a;\nint __in __bits(16) b;\n"
            "int __in __bits(8) c;\nint __in __bits(8) d;\n"
            "int __out __bits(16) RES;\n"
            "\n"
            "int abs_val(int x) {\n    return (x < 0) ? -x : x;\n}\n"
            "\n"
            "void main() {\n"
            "    if (c > 0) {\n        RES = abs_val(a) + d;\n"
            "    } else {\n        RES = abs_val(b);\n    }\n"
            "}"
        )
        # Голый ответ модели (без оградок и прозы): declи + хелпер + main целиком.
        self.assertEqual(self._c(prog), prog)
        # И внутри простыни размышлений.
        self.assertEqual(self._c(self._wall(prog)), prog)

    def test_helper_fenced_code_kept(self):
        """То же через закрытую оградку: структурник работает по тексту фенса
        тем же окном — хелперы не теряются."""
        prog = (
            "int __in __bits(8) x;\nint __out __bits(8) z;\n"
            "int dbl(int v) {\n    return v + v;\n}\n"
            "void main() {\nz = dbl(x);\n}"
        )
        self.assertEqual(
            self._c("Ответ:\n```mpc\n" + prog + "\n```\nГотово."),
            prog,
        )

class ChatThinkToggleStaticTests(TestCase):
    """Кнопка Think (переключатель рассуждений для Ollama-моделей):
    общая шапка base_chat.html — одна кнопка на все три страницы чата;
    механика в ai-common.js (видимость по ключу Ollama_*, состояние в
    ai_state, триязычная подпись); WS-конверты страниц шлют think, когда
    кнопка видима (undefined у не-Ollama — JSON.stringify поле опустит)."""

    def _read(self, *parts):
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_button_in_shared_header(self):
        """Кнопка в общей шапке (_top_panel.html) — по ней достаются все 3 страницы."""
        base = self._read("ai", "templates", "ai", "base_chat.html")
        src = self._read("ai", "templates", "ai", "_top_panel.html")
        # Шапка подключается базовым шаблоном, а не дублируется в нём.
        self.assertIn('{% include "ai/_top_panel.html" %}', base)
        self.assertIn('id="thinkToggleBtn"', src)
        self.assertIn('class="think-toggle"', src)
        self.assertIn("hidden", src)

    def test_ai_common_mechanics(self):
        js = self._read("static", "admin", "js", "ai-common.js")
        self.assertIn("function getThinkOn", js)
        self.assertIn("function refreshThinkToggleVisibility", js)
        self.assertIn("function updateThinkToggleLabel", js)
        self.assertIn("function initThinkToggle", js)
        self.assertIn("function aiThinkEnabled", js)
        self.assertIn("indexOf('Ollama_')", js)
        self.assertIn("setAiState({ think: getThinkOn() ? 0 : 1 });", js)
        # Хук инициализации в initSelectionPersistence (после restoreSelections).
        self.assertIn("initThinkToggle();", js)
        # Подпись на смене языка UI (applySharedUiLanguageTexts).
        self.assertIn("updateThinkToggleLabel();", js)
        # Chip короткий («Think»), состояние — в aria-pressed/title; локализация
        # подсказки триязычная.
        self.assertIn("aria-pressed", js)
        for key in ("thinkLabel:", "thinkOnTitle:", "thinkOffTitle:"):
            self.assertEqual(js.count(key), 3)

    def test_envelopes_send_think(self):
        """Конверты трёх страниц идут с think: aiThinkEnabled() — у chat type=1,
        solve type=2 и find_error type=3 по два места отправки."""
        self.assertEqual(
            self._read("static", "admin", "js", "chat_template.js").count("think: aiThinkEnabled()"), 2)
        self.assertEqual(
            self._read("static", "admin", "js", "decide_task.js").count("think: aiThinkEnabled(),"), 2)
        self.assertEqual(
            self._read("static", "admin", "js", "find_error.js").count("think: aiThinkEnabled(),"), 2)

    def test_css_state_styling(self):
        css = self._read("static", "admin", "css", "ai_theme.css")
        self.assertIn(".think-toggle {", css)
        self.assertIn(".think-toggle.ai-think-on {", css)
        # author-display перебивает UA-стиль [hidden] — guard обязателен,
        # иначе кнопка светится и на не-Ollama моделях.
        self.assertIn(".think-toggle[hidden] {", css)

    def test_wizard_chat_tour_think_step(self):
        """Чат-тур: шаг кнопки Think — ПОСЛЕ выбора модели и ДО режима
        (по требованию владельца), с skipIfHidden: кнопка скрыта на
        не-Ollama моделях, шаг пропускается мгновенно (контракт «скрыта
        сейчас = шаг не для этого состояния»), а не ждать и падать.
        Шага сортировки моделей больше нет. en/fr-переводы шага на месте
        (триязычный клиент)."""
        js = self._read("static", "admin", "js", "ai-wizard.js")
        chat = js[js.index("        chat: ["): js.index("        solve: [")]
        self.assertIn('sel: "#thinkToggleBtn"', chat)
        self.assertLess(
            chat.index('sel: "#model-select-button", rank: 11'), chat.index('sel: "#thinkToggleBtn"'))
        self.assertLess(
            chat.index('sel: "#thinkToggleBtn"'), chat.index('sel: "#selectType"'))
        self.assertNotIn("#selectModelSort", chat)
        step_at = js.index('sel: "#thinkToggleBtn", rank: 12')
        self.assertIn("skipIfHidden: true", js[step_at: step_at + 300])
        # Движок: мгновенный пропуск скрытой цели по флагу шага.
        self.assertIn("step.skipIfHidden", js)
        self.assertIn('"#thinkToggleBtn": { title: "The Think button"', js)
        self.assertIn('"#thinkToggleBtn": { title: "Le bouton Think"', js)

class SolveMessageTests(TestCase):
    """_build_solve_message: без привязки — базовая инструкция без текста
    промпта; с prompt_id (pk привязки) — текст промпта присутствует;
    условие задачи гарантированно входит в сообщение."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="sol", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=self.lang)
        self.prompt = Prompt.objects.create(
            prompt_name_ru="С особым стилем", prompt_text_ru="ПИШИ КАПСОМ: {message}",
            topic=self.topic, owner=self.user,
        )

    def _message(self, prompt_id=None):
        from ai.runners.arm_runner import _build_solve_message
        return _build_solve_message(
            "Найти максимум в массиве", "Pascal", "Массивы",
            prompt_id=prompt_id,
        )

    def test_no_binding_means_no_preprompt(self):
        message = self._message()
        self.assertIn("Solve the programming problem", message)
        self.assertNotIn("ПИШИ КАПСОМ", message)
        self.assertIn("Найти максимум в массиве", message)

    def test_binding_prompt_id_includes_prompt_text(self):
        message = self._message(prompt_id=self.prompt.id)
        self.assertIn("ПИШИ КАПСОМ", message)
        # Плейсхолдер {message} подставлен условием задачи.
        self.assertIn("Найти максимум в массиве", message)

    def test_task_statement_always_included(self):
        # Промпт без {message}: условие дописывается явно (гарантия полного входа).
        self.prompt.prompt_text_ru = "Стиль без плейсхолдера"
        self.prompt.save()
        message = self._message(prompt_id=self.prompt.id)
        self.assertIn("Task statement:", message)
        self.assertIn("Найти максимум в массиве", message)

    def test_preloaded_prompt_object_matches_db_path_without_queries(self):
        # Снимок batch-прогона передаёт уже загруженный Prompt: текст тот же,
        # что и у DB-пути, но без запроса на каждую задачу.
        from ai.runners.arm_runner import _build_solve_message

        db_message = self._message(prompt_id=self.prompt.id)
        with self.assertNumQueries(0):
            preloaded = _build_solve_message(
                "Найти максимум в массиве", "Pascal", "Массивы",
                prompt_id=self.prompt.id, prompt=self.prompt,
            )
        self.assertEqual(preloaded, db_message)

    def test_cache_prefix_stops_before_task_statement(self):
        # Общий префикс задач темы — текст ДО условия задачи: именно он
        # кэшируется провайдером, хвост сообщения — нет.
        from ai.runners.arm_runner import _solve_cache_prefix

        prefix = _solve_cache_prefix(
            "Pascal", "Массивы", "Русский", self.prompt.id,
        )
        self.assertEqual(prefix, "ПИШИ КАПСОМ: ")

        # С предзагруженным объектом — без запросов.
        with self.assertNumQueries(0):
            preloaded = _solve_cache_prefix(
                "Pascal", "Массивы", "Русский", self.prompt.id,
                prompt=self.prompt,
            )
        self.assertEqual(preloaded, prefix)

    def test_cache_prefix_covers_whole_prompt_without_placeholder(self):
        # Нет {message} → условие дописывается после промпта; в префикс
        # попадает весь текст промпта вместе с заголовком условия.
        from ai.runners.arm_runner import _solve_cache_prefix

        self.prompt.prompt_text_ru = "Стиль без плейсхолдера"
        self.prompt.save()
        prefix = _solve_cache_prefix(
            "Pascal", "Массивы", "Русский", self.prompt.id,
        )
        self.assertIn("Стиль без плейсхолдера", prefix)
        self.assertIn("Task statement:", prefix)

    def test_no_comments_instruction_appended_always(self):
        # Требование «без комментариев» приписывается к ЛЮБОМУ сообщению
        # пакетного решения — и с привязкой, и без неё.
        self.assertIn("Do not add any comments", self._message())
        message = self._message(prompt_id=self.prompt.id)
        self.assertIn("Do not add any comments", message)
        self.assertIn("ПИШИ КАПСОМ", message)

    def test_no_ramble_instruction_appended_always(self):
        # Запрет рассуждений: chain-of-thought flash-моделей сжигает бюджет
        # генерации до кода — приписка тоже ко ВСЕМ solve-сообщениям.
        self.assertIn("Do not narrate", self._message())
        self.assertIn("Do not narrate", self._message(prompt_id=self.prompt.id))

    def test_fence_instruction_appended_always(self):
        # Контракт формата «ровно один ```-блок в самом конце» — последняя
        # строка КАЖДОГО solve-сообщения (извлечение берёт последний блок).
        for message in (self._message(), self._message(prompt_id=self.prompt.id)):
            self.assertIn("EXACTLY ONE code block", message)
            self.assertIn("at the very end", message)

class PromptModeTests(TestCase):
    """Prompt.mode: режим «Реши задачу»/«В чём ошибка» — дефолт, массовые
    действия админки, страховка композитора, ARM-фильтры."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="pm_user", password="x")
        self.superuser = get_user_model().objects.create_superuser(
            username="pm_admin", password="x", email="pm@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=self.lang)
        self.solve_prompt = Prompt.objects.create(
            prompt_name_ru="Solve prep", prompt_text_ru="РЕШАЙ ПО ШАГАМ",
            topic=self.topic, owner=self.user,
        )
        self.find_error_prompt = Prompt.objects.create(
            prompt_name_ru="Find bug prep", prompt_text_ru="НАЙДИ ОШИБКУ",
            topic=self.topic, owner=self.user,
            mode=Prompt.MODE_FIND_ERROR,
        )

    def test_prompt_mode_default_is_solve(self):
        """Промпт без явного режима — «Реши задачу» (дефолт поля)."""
        p = Prompt.objects.create(prompt_name_ru="No mode", prompt_text_ru="T")
        self.assertEqual(p.mode, Prompt.MODE_SOLVE)

    # --- Композитор: чужой preprompt не применяется ---

    async def _compose(self, type_key, prompt_id):
        composer = MessageComposer()
        data = {
            "type": type_key,
            "message": "Условие задачи",
            "code": "begin end." if type_key == "3" else "",
            "language": "Русский",
            "preprompt": prompt_id,
        }
        return await composer.compose(data)

    async def test_solve_builder_ignores_find_error_prompt(self):
        message, log_mode = await self._compose("2", self.find_error_prompt.id)
        self.assertEqual(log_mode, "solve")
        self.assertNotIn("НАЙДИ ОШИБКУ", message)
        self.assertNotIn("Preprompt:", message)

    async def test_find_error_builder_ignores_solve_prompt(self):
        message, log_mode = await self._compose("3", self.solve_prompt.id)
        self.assertEqual(log_mode, "find_error")
        self.assertNotIn("Preprompt:", message)

    async def test_matching_mode_prompt_is_applied(self):
        message, log_mode = await self._compose("2", self.solve_prompt.id)
        self.assertEqual(log_mode, "solve")
        self.assertIn("Preprompt: РЕШАЙ ПО ШАГАМ", message)

    async def test_shared_prompt_preprompt_works_in_both_modes(self):
        """Общие промпты ('shared_<pk>') не фильтруются по режиму."""
        sp = await sync_to_async(SharedPrompt.objects.create)(
            prompt_name_ru="Common", prompt_text_ru="ОБЩИЙ ТЕКСТ",
        )
        message, _ = await self._compose("2", f"shared_{sp.id}")
        self.assertIn("Preprompt: ОБЩИЙ ТЕКСТ", message)
        message, _ = await self._compose("3", f"shared_{sp.id}")
        self.assertIn("Preprompt: ОБЩИЙ ТЕКСТ", message)

    # --- ARM solve: только solve-промпты ---

    def _arm_request(self, user, url="/ai/admin/arm/solve/"):
        request = self.factory.get(url)
        request.user = user
        request.session = {}
        return request

    def test_arm_solve_prompt_options_only_solve(self):
        from ai.admin.arm import admin_arm_solve_view
        response = admin_arm_solve_view(self._arm_request(self.superuser))
        options = response.context_data["prompt_options"]
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["id"], self.solve_prompt.id)

    def test_arm_solve_start_rejects_find_error_prompt(self):
        from ai.admin.arm import admin_arm_solve_start_view
        request = self.factory.post(
            "/ai/admin/arm/solve/start/",
            data=json.dumps({
                "prompt_id": str(self.find_error_prompt.id),
                "models": ["FakeModel"], "model_keys": ["FakeModel"],
                "file_extension": ".pas",
            }),
            content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_start_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("не относится к режиму", json.loads(response.content)["message"])

    def test_resolve_batch_prompt_rejects_find_error_binding(self):
        """Привязка с промптом чужого режима не подставляется в пакетное решение."""
        from ai.runners.arm_runner import _resolve_batch_prompt
        from ai.models import Task
        task = Task.objects.create(name="T1", node_id=1, topic=self.topic)
        ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=self.find_error_prompt,
        )
        self.assertIsNone(_resolve_batch_prompt(task, self.lang.id, {}))

    # --- «Промпты по умолчанию»: промпт обязан совпадать режимом ---

    def test_prompt_defaults_save_rejects_mode_mismatch(self):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view
        request = self.factory.post(
            "/ai/admin/prompt-defaults/",
            data={
                "action": "save",
                "language_id": str(self.lang.id),
                "topic_id": str(self.topic.id),
                "mode": "solve",
                "prompt_id": str(self.find_error_prompt.id),
            },
        )
        request.user = self.superuser
        response = admin_prompt_defaults_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("не относится к выбранному режиму", json.loads(response.content)["error"])

    # --- Админка: массовое назначение режима ---

    def test_admin_bulk_set_mode_actions(self):
        from ai.admin.models import PromptAdmin
        admin = PromptAdmin(Prompt, AdminSite())
        request = self.factory.get("/ai/admin/")
        request.user = self.superuser
        # message_user требует хранилище сообщений, которого у RequestFactory нет.
        request._messages = CookieStorage(request)
        queryset = Prompt.objects.filter(pk=self.solve_prompt.pk)
        admin.set_mode_find_error(request, queryset)
        self.solve_prompt.refresh_from_db()
        self.assertEqual(self.solve_prompt.mode, Prompt.MODE_FIND_ERROR)
        admin.set_mode_solve(request, queryset)
        self.solve_prompt.refresh_from_db()
        self.assertEqual(self.solve_prompt.mode, Prompt.MODE_SOLVE)

    # --- «Пакетный поиск ошибок»: канонический URL рядом с /arm/solve/ ---

    def test_arm_find_error_urls(self):
        from django.urls import reverse
        from django.urls.exceptions import NoReverseMatch

        self.assertTrue(reverse("ai_arm_find_error").endswith("/ai/admin/arm/find-error/"))
        # Старые подстраницы удалённого ARM-скрипта не возвращаются.
        for name in ("ai_arm_find_error_start", "ai_arm_find_error_status"):
            with self.assertRaises(NoReverseMatch):
                reverse(name)

    def test_arm_find_error_page_present(self):
        from ai.admin.urls import get_ai_admin_urls

        patterns = [str(p.pattern) for p in get_ai_admin_urls()]
        self.assertTrue(any("arm/find-error/" in p for p in patterns))
        self.assertFalse(any("find-error/start" in p or "find-error/status" in p for p in patterns))

class AIRequestLogModelTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="log_user",
            password="test-pass",
            first_name="Log",
            last_name="User",
        )

    def test_create_log_from_websocket(self):
        log = AIRequestLog.objects.create(
            user=self.user,
            username=self.user.username,
            external_user_id="42",
            user_full_name=self.user.get_full_name(),
            client_id="client-1",
            source=AIRequestLog.SOURCE_WEBSOCKET,
            mode=AIRequestLog.MODE_CHAT,
            sent_at=timezone.now(),
            model_names=["DeepSeek-R1"],
            message="hello",
            programming_language_id=1,
            programming_language_name="Python",
            topic_id=2,
            topic_name="Loops",
            prompt_id=3,
            prompt_name="Helper",
        )
        log.refresh_from_db()
        self.assertEqual(log.user_full_name, "Log User")
        self.assertEqual(log.model_names, ["DeepSeek-R1"])
        # Миграция 0029: дефолт статуса — error. Запись лога создаётся в момент
        # отправки запроса (LogWriter.create) без status и считается ошибкой,
        # пока update_success не закроет её успехом при непустом ответе модели.
        # Здесь create() без update_* — статус остаётся дефолтным (error).
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertEqual(log.mode, AIRequestLog.MODE_CHAT)
        self.assertEqual(log.get_mode_display(), "Чат")
        self.assertEqual(log.programming_language_name, "Python")
        self.assertEqual(log.topic_name, "Loops")
        self.assertEqual(log.prompt_name, "Helper")

class UserIdentityForLogTests(TestCase):
    def test_extracts_external_id_from_user_with_account(self):
        user = get_user_model().objects.create_user(
            username="local",
            password="test-pass",
            first_name="First",
            last_name="Last",
        )
        ExternalDLAccount.objects.create(user=user, external_user_id="ext-42", external_login="local")
        identity = get_user_identity_for_log(user, None)
        self.assertEqual(identity["external_user_id"], "ext-42")
        self.assertEqual(identity["user_full_name"], "First Last")

    def test_extracts_from_external_info_string(self):
        identity = get_user_identity_for_log("ext-42", {"firstName": "Alice", "lastName": "Smith"})
        self.assertEqual(identity["external_user_id"], "ext-42")
        self.assertEqual(identity["user_full_name"], "Alice Smith")

class ModelCallerTests(SimpleTestCase):
    async def test_returns_error_for_unknown_model(self):
        result = await ModelCaller().call("hi", "client", "Unknown_Model")
        self.assertTrue(result.is_error)
        self.assertIn("не найдена", result.response_text)

    async def test_returns_success_for_known_model(self):
        registry_mock = MagicMock()
        registry_mock.get.return_value = True
        registry_mock.handler.return_value = AsyncMock(return_value=("answer", 42))
        registry_mock.title.return_value = "Test Model"

        result = await ModelCaller(registry_mock).call("hi", "client", "Known")
        self.assertFalse(result.is_error)
        self.assertEqual(result.response_text, "answer")
        self.assertEqual(result.tokens, 42)
        self.assertEqual(result.model_title, "Test Model")

    async def test_propagates_is_error_from_client_3tuple(self):
        # Clients signal a 200-OK-but-error body (rate limit, «все боты
        # заняты», parse failure, …) via a 3rd tuple element. ModelCaller must
        # propagate it so the consumer routes to update_error — replacing the
        # old text-marker heuristic that mis-flagged legit answers discussing
        # «ошибка». A 2-tuple (no 3rd element) stays is_error=False (back-compat).
        registry_mock = MagicMock()
        registry_mock.get.return_value = True
        registry_mock.handler.return_value = AsyncMock(
            return_value=("Все боты заняты", 0, True)
        )
        registry_mock.title.return_value = "Web DeepSeek"

        result = await ModelCaller(registry_mock).call("hi", "client", "Known")
        self.assertTrue(result.is_error)
        self.assertEqual(result.response_text, "Все боты заняты")
        self.assertEqual(result.tokens, 0)

    async def test_passes_think_switch_to_thinking_provider(self):
        # Кнопка Think (Ollama): think=true/false уходит в хендлер kwarg'ом —
        # только у провайдера с API-переключателем (supports_think=True).
        registry_mock = MagicMock()
        registry_mock.get.return_value = True
        handler = AsyncMock(return_value=("ответ", 5, False))
        registry_mock.handler.return_value = handler
        registry_mock.title.return_value = "Ollama Model"

        with patch("ai.services.model_caller.supports_think", return_value=True):
            await ModelCaller(registry_mock).call("hi", "client", "Ollama_X", think=False)
        handler.assert_awaited_with("hi", "client", think=False)

        with patch("ai.services.model_caller.supports_think", return_value=True):
            await ModelCaller(registry_mock).call("hi", "client", "Ollama_X", think=True)
        handler.assert_awaited_with("hi", "client", think=True)

    async def test_think_ignored_for_providers_without_switch_and_on_default(self):
        # Провайдер без переключателя (web-пулы, OpenRouter) и think=None
        # (кнопка скрыта/поле не пришло) — вызов БЕЗ kwarg: поле think в запрос
        # к такому провайдеру недоступно, None — поведение модели по умолчанию.
        registry_mock = MagicMock()
        registry_mock.get.return_value = True
        handler = AsyncMock(return_value=("ответ", 5, False))
        registry_mock.handler.return_value = handler
        registry_mock.title.return_value = "Web Pool"

        # think=False у не-ollama провайдера → kwarg не проходит.
        with patch("ai.services.model_caller.supports_think", return_value=False):
            await ModelCaller(registry_mock).call("hi", "client", "Web_X", think=False)
        handler.assert_awaited_with("hi", "client")

        # think=None у ollama → тоже вызов без kwarg (дефолт модели).
        with patch("ai.services.model_caller.supports_think", return_value=True):
            await ModelCaller(registry_mock).call("hi", "client", "Ollama_X", think=None)
        handler.assert_awaited_with("hi", "client")

class ModelKeyResolutionTests(SimpleTestCase):
    """Резолв-цепочка имени модели (model_caller._resolve_model_key): точный
    ключ → legacy-алиас → нормализованный ключ/title. Куки ai_state старых
    пользователей хранят переименованные ключи (живут 1 год) и title'ы —
    всё это должно сводиться к актуальному ключу, а не к ошибке «не найдена»."""

    def _resolve(self, value):
        from ai.model_clients import registry
        from ai.services.model_caller import _resolve_model_key
        return _resolve_model_key(registry, value)

    def test_exact_key_wins(self):
        self.assertEqual(self._resolve("Web_DeepSeek"), "Web_DeepSeek")

    def test_case_and_separator_variants(self):
        for variant in ("web deepseek", "Web-DeepSeek", "WEB_DEEPSEEK", "web_deepseek"):
            self.assertEqual(self._resolve(variant), "Web_DeepSeek", variant)

    def test_default_key_variant(self):
        from ai.model_clients.registry import DEFAULT_MODEL_KEY
        self.assertEqual(self._resolve("ollama gemma 4 cloud"), DEFAULT_MODEL_KEY)

    def test_title_with_mixed_case(self):
        # «Web Deepseek» — реальный ввод пользователя (без большой S) — title.
        self.assertEqual(self._resolve("Web Deepseek"), "Web_DeepSeek")

    def test_unknown_returns_empty(self):
        self.assertEqual(self._resolve("Nonexistent_Model_Xyz"), "")
        self.assertEqual(self._resolve(""), "")

    async def test_call_error_echoes_raw_input(self):
        """При полном промахе текст ошибки называет ТО, что пришло (диагностика)."""
        result = await ModelCaller().call("hi", "client", "Garbage_Name")
        self.assertTrue(result.is_error)
        self.assertIn("Garbage_Name", result.response_text)

class ModelClientRegistryTests(SimpleTestCase):
    def test_registry_contains_expected_models(self):
        from ai.model_clients import registry

        # Default (always-on) providers: Web DeepSeek pool.
        for key in ("Web_DeepSeek", "Web_DeepSeek_Thinking"):
            self.assertIsNotNone(registry.get(key), f"Missing registry entry for {key}")
            self.assertTrue(callable(registry.handler(key)))

    def test_sambanova_models_complete(self):
        # SambaNova is gated behind AI_ENABLE_SAMBANOVA (off by default at import
        # time), so the global registry won't contain it — verify the builder
        # function returns all 10 declared models via a local registry instance.
        from ai.model_clients.registry import _sambanova_models, ModelRegistry

        samba = ModelRegistry(_sambanova_models())
        expected = {
            "DeepSeek_R1_Distill_Llama_70B", "DeepSeek_V3_1", "DeepSeek_V3_1_cb",
            "DeepSeek_V3_2", "Llama_4_Maverick_17B_128E_Instruct",
            "Meta_Llama_3_3_70B_Instruct", "MiniMax_M2_5", "MiniMax_M2_7",
            "Gemma_3_12b_it", "Gpt_oss_120b",
        }
        self.assertEqual(set(samba.keys()), expected)
        for key in expected:
            self.assertIsNotNone(samba.get(key), f"Missing sambanova entry for {key}")
            self.assertTrue(callable(samba.handler(key)))

    def test_model_caller_resolves_backward_compatible_aliases(self):
        # Legacy aliases live in ModelCaller._resolve_legacy_alias, NOT in the
        # registry (see CLAUDE.md: «legacy aliases resolved in ModelCaller»).
        from ai.services.model_caller import _resolve_legacy_alias

        self.assertEqual(_resolve_legacy_alias("DeepSeek_R1"), "DeepSeek_R1_Distill_Llama_70B")
        self.assertEqual(_resolve_legacy_alias("Meta_Llama_3_1_70B_Instruct"), "Meta_Llama_3_3_70B_Instruct")
        self.assertEqual(_resolve_legacy_alias("Mixtral_8x22b"), "Llama_4_Maverick_17B_128E_Instruct")

class ModelCapabilitiesTests(SimpleTestCase):
    """ТЗ B: registry.capabilities shape and per-model annotations."""

    def test_reasoning_models_are_marked_reasoning(self):
        from ai.model_clients import registry
        from ai.model_clients.registry import _sambanova_models, ModelRegistry

        # Web_DeepSeek_Thinking is in the default (always-on) registry.
        self.assertTrue(registry.capabilities("Web_DeepSeek_Thinking")["reasoning"])
        # SambaNova reasoning model — via a local registry (gated globally).
        samba = ModelRegistry(_sambanova_models())
        caps = samba.capabilities("DeepSeek_R1_Distill_Llama_70B")
        self.assertTrue(caps["reasoning"], "DeepSeek_R1_Distill_Llama_70B should be reasoning")
        self.assertTrue(caps["text"])
        self.assertFalse(caps["vision"])

    def test_plain_text_models_are_not_reasoning(self):
        from ai.model_clients import registry

        caps = registry.capabilities("DeepSeek_V3_1")
        self.assertFalse(caps["reasoning"])
        self.assertTrue(caps["text"])
        self.assertFalse(caps["vision"])

    def test_unknown_key_gets_conservative_default(self):
        from ai.model_clients import registry

        caps = registry.capabilities("does_not_exist")
        self.assertEqual(caps, {"text": True, "vision": False, "reasoning": False})

    def test_every_entry_exposes_three_boolean_capabilities(self):
        from ai.model_clients import registry

        for key in registry.keys():
            caps = registry.capabilities(key)
            self.assertEqual(set(caps.keys()), {"text", "vision", "reasoning"})
            for value in caps.values():
                self.assertIsInstance(value, bool)

class RateLimiterTests(SimpleTestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.limit = 2
        self.limiter = RateLimiter(ws_limit=self.limit, http_limit=self.limit, window_seconds=60)

    def test_allows_requests_under_limit(self):
        self.assertTrue(self.limiter.is_allowed_ws("user-1"))
        self.assertTrue(self.limiter.is_allowed_ws("user-1"))

    def test_blocks_requests_over_limit(self):
        self.limiter.is_allowed_ws("user-1")
        self.limiter.is_allowed_ws("user-1")
        self.assertFalse(self.limiter.is_allowed_ws("user-1"))

    def test_limits_are_isolated_by_user(self):
        self.limiter.is_allowed_ws("user-1")
        self.limiter.is_allowed_ws("user-1")
        self.assertTrue(self.limiter.is_allowed_ws("user-2"))

    def test_rate_limited_decorator_returns_429_when_over_limit(self):
        request = RequestFactory().get("/ai/api/prompts/")
        request.user = SimpleNamespace(is_authenticated=True, pk=1)
        request.user_info = {"userId": "1"}
        request.headers = {"Accept": "application/json"}

        custom_limiter = RateLimiter(ws_limit=2, http_limit=2, window_seconds=60)

        @rate_limited
        def sample_view(request):
            return HttpResponse("ok")

        with patch("ai.core.throttling.rate_limiter", custom_limiter):
            sample_view(request)
            sample_view(request)
            response = sample_view(request)
        self.assertEqual(response.status_code, 429)

    def test_poll_counter_is_separate_from_http_counter(self):
        from django.core.cache import cache
        from ai.core.throttling import RateLimiter

        cache.clear()
        # http_limit=2, poll_limit=5 — poll requests must not consume the
        # action budget and get their own (higher) bound.
        limiter = RateLimiter(ws_limit=2, http_limit=2, window_seconds=60, poll_limit=5)
        # Saturate the poll counter beyond the http limit.
        for _ in range(3):
            self.assertTrue(limiter.is_allowed_poll("user-1"))
        # The http (action) counter is untouched: still 2 actions allowed.
        self.assertTrue(limiter.is_allowed_http("user-1"))
        self.assertTrue(limiter.is_allowed_http("user-1"))
        self.assertFalse(limiter.is_allowed_http("user-1"))

    def test_poll_request_path_detected(self):
        from ai.core.throttling import _is_poll_request

        def mk(method, path):
            req = RequestFactory().get(path) if method == "GET" else RequestFactory().post(path)
            req.method = method
            return req

        self.assertTrue(_is_poll_request(mk("GET", "/ai/admin/arm/models/state/")))
        # Non-poll paths and non-GET methods are not poll requests.
        self.assertFalse(_is_poll_request(mk("GET", "/ai/api/problem-data/")))
        self.assertFalse(_is_poll_request(mk("POST", "/ai/admin/arm/models/state/")))

class RateLimitMiddlewarePollTests(SimpleTestCase):
    """The middleware must route read-only polling endpoints through the
    separate poll counter so background polling never 429s real actions."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def _request(self, path, method="GET"):
        request = RequestFactory().get(path) if method == "GET" else RequestFactory().post(path)
        request.method = method
        request.user = SimpleNamespace(is_authenticated=True, pk=1)
        request.user_info = {"userId": "1"}
        request.COOKIES = {"userId": "1"}
        request.headers = {"Accept": "application/json"}
        return request

    def test_poll_requests_do_not_consume_http_action_budget(self):
        from ai.core.throttling import RateLimitMiddleware, RateLimiter

        custom_limiter = RateLimiter(ws_limit=2, http_limit=2, window_seconds=60, poll_limit=10)
        calls = {"n": 0}

        def get_response(request):
            calls["n"] += 1
            return HttpResponse("ok")

        middleware = RateLimitMiddleware(get_response)
        middleware.enabled = True
        with patch("ai.core.throttling.rate_limiter", custom_limiter):
            # 5 poll requests — all pass (poll_limit=10) and don't touch http.
            for _ in range(5):
                self.assertEqual(middleware(self._request("/ai/admin/arm/models/state/")).status_code, 200)
            # Action budget (http_limit=2) is still fully available.
            self.assertEqual(middleware(self._request("/ai/api/problem-data/")).status_code, 200)
            self.assertEqual(middleware(self._request("/ai/api/problem-data/")).status_code, 200)
            # 3rd action now 429s — proves polls did not consume it.
            self.assertEqual(middleware(self._request("/ai/api/problem-data/")).status_code, 429)
        self.assertEqual(calls["n"], 7)

class SolutionPollRateLimitTests(SimpleTestCase):
    """Поллинг результата DL-тестирования (POST /ai/api/get-solution-result/,
    ~1 раз в 3 с) идёт в отдельный poll-лимитер, а не в action-бюджет
    пользователя; сама отправка (send-solution) остаётся обычным действием."""

    def test_get_solution_result_is_poll(self):
        from ai.core.throttling import _is_poll_request
        request = RequestFactory().post("/ai/api/get-solution-result/")
        self.assertTrue(_is_poll_request(request))

    def test_send_solution_is_not_poll(self):
        from ai.core.throttling import _is_poll_request
        request = RequestFactory().post("/ai/api/send-solution/")
        self.assertFalse(_is_poll_request(request))

    def test_get_poll_still_requires_get_method(self):
        from ai.core.throttling import _is_poll_request
        # POST по GET-пути из _POLL_PATHS — не poll (регрессия на новую ветку).
        request = RequestFactory().post("/ai/admin/arm/models/state/")
        self.assertFalse(_is_poll_request(request))

class FormActionShadowingTests(SimpleTestCase):
    """Именованные поля формы затеняют DOM-свойства: в pdForm лежит
    <input name="action">, поэтому ``form.action`` возвращал сам инпут, и
    POST уходил на ``/ai/admin/prompt-defaults/[object HTMLInputElement]``
    (404 в access-логах), а parseJsonResponse показывала «Сессия истекла…».
    Все AJAX-отправки обязаны читать адрес формы через
    ``form.getAttribute('action')`` — атрибут затенением не страдает."""

    def test_prompt_defaults_post_url_uses_get_attribute(self):
        from django.conf import settings
        import os
        # JS страницы вынесен в static (шаблон — только разметка).
        js_path = os.path.join(
            settings.BASE_DIR, "static", "admin", "ai", "prompt_defaults", "index.js",
        )
        with open(js_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("form.getAttribute('action')", src)
        self.assertNotIn("fetch(form.action", src)

    def test_request_logs_rerun_url_uses_get_attribute(self):
        """Журнал разрезан (2026-10): rerun-форма и её JS живут в партиале
        admin/ai/_ai_batch_detail.html + статическом index.js — маркер
        проверяем там."""
        from django.template.loader import get_template
        from django.conf import settings

        src = get_template("admin/ai/_ai_batch_detail.html").template.source
        self.assertIn("ai-batch-rerun-form", src)
        self.assertNotIn("fetch(form.action", src)
        js_path = os.path.join(
            settings.BASE_DIR, "static", "admin", "ai", "request_logs", "index.js",
        )
        with open(js_path, encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("rerunForm.getAttribute('action')", js)
        self.assertNotIn("fetch(form.action", js)

class TemplateInlineCommentTests(SimpleTestCase):
    """Регрессия: однострочные комментарии {# … #} в шаблонах НЕ могут
    переносить строки — Django рендерит их содержимое как текст прямо
    на странице (реальный кейс с чипами фильтров). Многострочный текст
    оформляем тегом {% comment %}…{% endcomment %}."""

    def test_no_multiline_inline_comments(self):
        import glob
        import os
        # Шаблоны лежат в ai/templates (раньше путь считался как <repo>/templates
        # — его не существует, glob был пуст и тест проходил ничего не проверяя).
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
        offenders = []
        for path in glob.glob(os.path.join(base, "**", "*.html"), recursive=True):
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    if "{#" in line and "#}" not in line:
                        offenders.append(f"{os.path.relpath(path, base)}:{lineno}")
        self.assertEqual(offenders, [])

class DurationFormatTests(SimpleTestCase):
    """format_human_duration: нули старших разрядов опускаются, None/0 → ""."""

    def test_boundaries(self):
        from ai.templatetags.ai_duration import format_human_duration
        self.assertEqual(format_human_duration(4462), "1 ч 14 мин")
        self.assertEqual(format_human_duration(3630), "1 ч 0 мин")
        self.assertEqual(format_human_duration(3660), "1 ч 1 мин")
        self.assertEqual(format_human_duration(63), "1 мин 3 с")
        self.assertEqual(format_human_duration(60), "1 мин")
        self.assertEqual(format_human_duration(30), "30 с")
        self.assertEqual(format_human_duration(7.3), "7 с")
        self.assertEqual(format_human_duration(None), "")
        self.assertEqual(format_human_duration(0), "")
