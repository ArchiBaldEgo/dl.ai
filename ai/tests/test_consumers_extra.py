"""Дополнительные тесты для непокрытых ветвей ai/consumers.py.

Покрывает хелперы consumer'а, connect-ветки (4403/4404/строковый user/
external_account), receive (invalid JSON, clear_context, rate limit,
исключение хендлера), _handle_message (дефолты, вложения, think, контекст
и логи, ensure_task, кэш решённых задач, эталон для find_error, автосбор
FindErrorCase, пустой/ошибочный ответ) и _serve_cached_solution.
"""

# Mock-атрибуты на consumer — штатная тестовая идиома.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false, reportGeneralTypeIssues=false

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from ai.consumers import (
    AI_DISABLED_CLOSE_CODE,
    AI_WS_STATUS_MARKER,
    MyConsumer,
    ResponseFormatter,
    _with_status,
)
from ai.core.i18n import ws_text
from ai.models import AIRequestLog


def _fake_sync_to_async(func):
    async def _wrapper(*args, **kwargs):
        return func(*args, **kwargs)

    return _wrapper


def _fake_create_task(coro):
    try:
        coro.send(None)
    except StopIteration:
        pass
    return MagicMock()


@contextmanager
def _sync_immediately():
    with patch("ai.consumers.sync_to_async", new=_fake_sync_to_async):
        yield


class ResponseFormatterExtraTests(SimpleTestCase):
    def setUp(self):
        self.formatter = ResponseFormatter()

    def test_format_think_builds_think_wrapper(self):
        result = self.formatter.format_think("10:00:00", "мысль")
        self.assertEqual(
            result,
            "<" + "think>" + "10:00:00 мысль" + "</" + "think>",
        )

    def test_format_simple_success_default_and_custom_status(self):
        default = self.formatter.format_simple_success("10:00:00", "готово", "Russian")
        self.assertTrue(default.endswith(
            AI_WS_STATUS_MARKER.format(status="success")))
        self.assertIn("готово", default)
        error = self.formatter.format_simple_success(
            "10:00:00", "ошибка", "English", status="error")
        self.assertTrue(error.endswith(
            AI_WS_STATUS_MARKER.format(status="error")))
        self.assertIn("ошибка", error)

    def test_format_duration_seconds_and_minutes(self):
        self.assertEqual(
            self.formatter.format_duration(59.999, "English"),
            ws_text("English", "dur_sec", value="59.999"),
        )
        self.assertEqual(
            self.formatter.format_duration(60.0, "English"),
            ws_text("English", "dur_min_sec", minutes=1, seconds="0.000"),
        )
        self.assertEqual(
            self.formatter.format_duration(125.5, "Russian"),
            ws_text("Russian", "dur_min_sec", minutes=2, seconds="5.500"),
        )

    def test_format_user_processing_has_processing_marker(self):
        result = self.formatter.format_user_processing("10:00:00", "Привет", "Russian")
        self.assertIn("Привет", result)
        self.assertTrue(result.endswith(
            AI_WS_STATUS_MARKER.format(status="processing")))


class ConsumerHelperExtraTests(SimpleTestCase):
    def setUp(self):
        self.consumer = MyConsumer()
        self.consumer.scope = {}

    def test_extract_user_id_branches(self):
        c = self.consumer
        self.assertEqual(c._extract_user_id("ext-str", {}, None), "ext-str")
        self.assertEqual(
            c._extract_user_id(
                SimpleNamespace(pk=1, username="u"),
                {},
                SimpleNamespace(external_user_id="EXT-42"),
            ),
            "EXT-42",
        )
        self.assertEqual(
            c._extract_user_id(SimpleNamespace(pk=7, username="u"), {}, None),
            "7",
        )
        self.assertEqual(
            c._extract_user_id(SimpleNamespace(pk=None, username="uname"), {}, None),
            "uname",
        )
        self.assertEqual(
            c._extract_user_id(SimpleNamespace(pk=0, username=""), {}, None),
            "",
        )

    def test_cookie_ui_language_valid_and_invalid(self):
        cases = (
            ({"cookies": {"ai_state": json.dumps({"lang": "English"})}}, "English"),
            ({"cookies": {}}, ""),
            ({}, ""),
            ({"cookies": {"ai_state": ""}}, ""),
            ({"cookies": {"ai_state": "not-json"}}, ""),
            ({"cookies": {"ai_state": "[]"}}, ""),
            ({"cookies": {"ai_state": "42"}}, ""),
            ({"cookies": {"ai_state": "null"}}, ""),
        )
        for scope, expected in cases:
            with self.subTest(scope=scope):
                self.consumer.scope = scope
                self.assertEqual(self.consumer._cookie_ui_language(), expected)

    def test_parse_node_id_branches(self):
        parse = MyConsumer._parse_node_id
        self.assertEqual(parse(" 42 "), 42)
        self.assertEqual(parse(42), 42)
        self.assertIsNone(parse("0"))
        self.assertIsNone(parse("-3"))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("   "))
        self.assertIsNone(parse(None))
        self.assertIsNone(parse("abc"))
        self.assertIsNone(parse("12.5"))

    def test_resolve_course_id_invalid_and_session_fallback(self):
        c = self.consumer
        c.user_info = {"courseID": "abc"}
        c.scope = {"session": {"external_user_info": {"courseID": " 77 "}}}
        self.assertEqual(c._resolve_course_id(), 77)
        c.scope = {"session": {"external_user_info": {"courseID": "bad"}}}
        self.assertIsNone(c._resolve_course_id())
        c.scope = {"session": None}
        self.assertIsNone(c._resolve_course_id())

    def test_ai_disabled_info_sources_and_can_use_ai(self):
        c = self.consumer
        c.user_info = {"canUseAi": False, "aiRestriction": {"message": "no"}}
        c.scope = {}
        self.assertIs(c._ai_disabled_info(), c.user_info)
        self.assertFalse(c._can_use_ai())

        c.user_info = {"canUseAi": True}
        session_info = {"canUseAi": "false"}
        c.scope = {"session": {"external_user_info": session_info}}
        self.assertIs(c._ai_disabled_info(), session_info)

        c.scope = {"session": {}}
        self.assertIsNone(c._ai_disabled_info())
        self.assertTrue(c._can_use_ai())

    def test_resolve_prompt_id_for_log(self):
        c = self.consumer
        resolver = MagicMock()
        c.prompt_resolver = resolver
        resolver.parse_shared_prompt_id.return_value = None
        self.assertIsNone(c._resolve_prompt_id_for_log(None))
        self.assertIsNone(c._resolve_prompt_id_for_log(""))
        self.assertEqual(c._resolve_prompt_id_for_log("42"), 42)
        self.assertIsNone(c._resolve_prompt_id_for_log("abc"))
        resolver.parse_shared_prompt_id.return_value = 9
        self.assertEqual(c._resolve_prompt_id_for_log("shared_9"), 9)

    def test_check_rate_limit(self):
        c = self.consumer
        c.user_id = ""
        self.assertTrue(c._check_rate_limit())
        c.user_id = "U1"
        with patch("ai.consumers.rate_limiter.is_allowed_ws",
                   return_value=False) as allowed:
            self.assertFalse(c._check_rate_limit())
        allowed.assert_called_once_with("U1")
        with patch("ai.consumers.rate_limiter.is_allowed_ws",
                   return_value=True):
            self.assertTrue(c._check_rate_limit())

    def test_get_identity_for_log_delegates(self):
        c = self.consumer
        c.user = SimpleNamespace(pk=1)
        c.user_info = {"userId": "1"}
        c.external_account = SimpleNamespace(external_user_id="1")
        expected = {"username": "u"}
        with patch("ai.consumers.get_user_identity_for_log",
                   return_value=expected) as helper:
            self.assertEqual(c._get_identity_for_log(), expected)
        helper.assert_called_once_with(c.user, c.user_info, c.external_account)


class ConsumerConnectExtraTests(SimpleTestCase):
    def _consumer(self):
        c = MyConsumer()
        c.scope = {
            "url_route": {"kwargs": {"client_id": "C1"}},
            "session": {},
        }
        c.base_send = AsyncMock()
        c.auth_service.authenticate = AsyncMock()
        return c

    @staticmethod
    def _sent(c):
        return [call.args[0] for call in c.base_send.await_args_list]

    def test_connect_without_user_closes_4403(self):
        c = self._consumer()
        c.auth_service.authenticate.return_value = (None, None)
        with patch("ai.consumers.conversation_history.reset") as reset, \
                patch("ai.consumers.resolve_external_account", new=AsyncMock()) as ext:
            async_to_sync(c.connect)()
        self.assertEqual(self._sent(c), [{"type": "websocket.close", "code": 4403}])
        reset.assert_not_called()
        ext.assert_not_awaited()

    def test_connect_with_string_user_skips_external_account(self):
        c = self._consumer()
        c.auth_service.authenticate.return_value = ("EXT-STR", {})
        with patch("ai.consumers.conversation_history.reset") as reset, \
                patch("ai.consumers.resolve_external_account", new=AsyncMock()) as ext:
            async_to_sync(c.connect)()
        self.assertEqual(self._sent(c),
                         [{"type": "websocket.accept", "subprotocol": None}])
        self.assertEqual(c.user_id, "EXT-STR")
        self.assertIsNone(c.external_account)
        self.assertEqual(c.client_id, "C1")
        ext.assert_not_awaited()
        reset.assert_called_once_with("C1")

    def test_connect_with_object_user_resolves_external_account(self):
        c = self._consumer()
        user = SimpleNamespace(pk=1, username="u", is_active=True)
        account = SimpleNamespace(external_user_id="EXT-77")
        c.auth_service.authenticate.return_value = (user, {})
        with patch("ai.consumers.conversation_history.reset") as reset, \
                patch("ai.consumers.resolve_external_account",
                      new=AsyncMock(return_value=account)) as ext:
            async_to_sync(c.connect)()
        self.assertEqual(self._sent(c),
                         [{"type": "websocket.accept", "subprotocol": None}])
        self.assertEqual(c.user_id, "EXT-77")
        self.assertIs(c.external_account, account)
        ext.assert_awaited_once_with(user)
        reset.assert_called_once_with("C1")

    def test_connect_session_disabled_closes_4404(self):
        c = self._consumer()
        user = SimpleNamespace(pk=1, username="u", is_active=True)
        info = {"canUseAi": False, "aiRestriction": {
            "code": "COURSE_OFF", "message": "Нельзя",
        }}
        c.auth_service.authenticate.return_value = (user, {})
        c.scope["session"] = {"external_user_info": info}
        with patch("ai.consumers.conversation_history.reset") as reset, \
                patch("ai.consumers.resolve_external_account", new=AsyncMock()) as ext:
            async_to_sync(c.connect)()
        sent = self._sent(c)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "websocket.close")
        self.assertEqual(sent[0]["code"], AI_DISABLED_CLOSE_CODE)
        self.assertIn("Нельзя", sent[0]["reason"])
        self.assertIn("COURSE_OFF", sent[0]["reason"])
        reset.assert_not_called()
        ext.assert_not_awaited()


class ConsumerReceiveExtraTests(SimpleTestCase):
    def _consumer(self, language="English"):
        c = MyConsumer()
        c.client_id = "C1"
        c.user_id = "U1"
        c.scope = {"cookies": {"ai_state": json.dumps({"lang": language})}}
        c.send = AsyncMock()
        c._handle_message = AsyncMock()
        return c

    @staticmethod
    def _sent(c):
        return [call.kwargs["text_data"] for call in c.send.await_args_list]

    def test_invalid_json_replies_with_error_status(self):
        c = self._consumer()
        async_to_sync(c.receive)("not-json")
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "invalid_json"), "error")],
        )
        c._handle_message.assert_not_awaited()

    def test_clear_context_resets_history_and_language(self):
        c = self._consumer()
        c.old_language = "Russian"
        with patch("ai.consumers.conversation_history.reset") as reset:
            async_to_sync(c.receive)(json.dumps({"action": "clear_context"}))
        reset.assert_called_once_with("C1")
        self.assertIsNone(c.old_language)
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "cleared"), "cleared")],
        )
        c._handle_message.assert_not_awaited()

    def test_rate_limit_replies_with_limit_status(self):
        c = self._consumer()
        c._check_rate_limit = MagicMock(return_value=False)
        async_to_sync(c.receive)(json.dumps({"message": "hi"}))
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "rate_limit"), "limit")],
        )
        c._handle_message.assert_not_awaited()

    def test_allowed_message_delegates_to_handler(self):
        c = self._consumer()
        c._check_rate_limit = MagicMock(return_value=True)
        data = {"type": "1", "message": "hi"}
        async_to_sync(c.receive)(json.dumps(data))
        c._handle_message.assert_awaited_once_with(data)
        c._check_rate_limit.assert_called_once()
        self.assertEqual(c.send.await_args_list, [])

    def test_handler_exception_logs_and_replies_friendly_error(self):
        c = self._consumer()
        c._check_rate_limit = MagicMock(return_value=True)
        c._handle_message.side_effect = RuntimeError("boom")
        with patch("ai.consumers.humanize_model_error",
                   return_value=("FRIENDLY", "detail")) as humanize:
            with self.assertLogs("ai.consumers", level="ERROR") as logs:
                async_to_sync(c.receive)(json.dumps({"message": "hi"}))
        humanize.assert_called_once_with(
            "boom", include_detail=False, language="English",
        )
        self.assertEqual(
            self._sent(c),
            [_with_status(
                ws_text("English", "something_wrong", friendly="FRIENDLY"),
                "error",
            )],
        )
        self.assertIn("Unexpected error handling WebSocket message",
                      "\n".join(logs.output))


class ConsumerHandleMessageExtraTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=1, username="u", is_active=True)

    def _consumer(self):
        consumer = MyConsumer()
        consumer.scope = {"session": {}}
        consumer.user = self.user
        consumer.user_info = {}
        consumer.user_id = "u"
        consumer.client_id = "cid"
        consumer.send = AsyncMock()
        consumer.auth_service = MagicMock()
        consumer.auth_service.get_session_id.return_value = "SID"
        consumer.composer = MagicMock()
        consumer.composer.compose = AsyncMock(return_value=("COMPOSED", "chat"))
        consumer.prompt_resolver = MagicMock()
        consumer.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=(None, None, None),
        )
        consumer.prompt_resolver.resolve_model_names = AsyncMock(return_value=(None, None))
        consumer.prompt_resolver.parse_shared_prompt_id = MagicMock(return_value=None)
        consumer.formatter = MagicMock()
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
            "username": "u",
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
        return [call.kwargs.get("text_data", "")
                for call in consumer.send.await_args_list]

    def test_defaults_flow_through_compose_log_and_caller(self):
        c = self._consumer()
        self._run(c, {})
        c.prompt_resolver.resolve_context_names.assert_awaited_once_with(
            None, None, None, "Russian",
        )
        compose_data, old_language = c.composer.compose.await_args.args
        self.assertIsNone(old_language)
        self.assertIsNone(compose_data["topic_name"])
        self.assertEqual(compose_data["programming_language_name"], "")
        self.assertEqual(c.old_language, "Russian")

        processing_args = c.formatter.format_user_processing.call_args.args
        self.assertEqual(processing_args[1], "COMPOSED")
        self.assertEqual(processing_args[2], "Russian")

        log_kwargs = c.log_writer.create.await_args.kwargs
        self.assertEqual(log_kwargs["client_id"], "cid")
        self.assertEqual(log_kwargs["source"], "websocket")
        self.assertEqual(log_kwargs["mode"], "chat")
        self.assertEqual(log_kwargs["model_names"], ["DeepSeek_R1"])
        self.assertEqual(log_kwargs["message"], "COMPOSED")
        self.assertIsNone(log_kwargs["programming_language_id"])
        self.assertIsNone(log_kwargs["programming_language_name"])
        self.assertIsNone(log_kwargs["topic_id"])
        self.assertIsNone(log_kwargs["topic_name"])
        self.assertIsNone(log_kwargs["prompt_id"])
        self.assertIsNone(log_kwargs["prompt_name"])
        self.assertIsNone(log_kwargs["task_node_id"])
        self.assertEqual(log_kwargs["task_name"], "")

        call_args, call_kwargs = c.caller.call.await_args.args, c.caller.call.await_args.kwargs
        self.assertEqual(call_args, ("COMPOSED", "cid", "DeepSeek_R1"))
        self.assertEqual(call_kwargs["language"], "Russian")
        self.assertIsNone(call_kwargs["think"])
        self.assertIs(call_kwargs["user"], self.user)
        self.assertIsNone(call_kwargs["images"])

        update_args = c.log_writer.update_success.await_args.args
        self.assertEqual(update_args[1], "ANSWER")
        self.assertEqual(update_args[2], 5)
        self.assertEqual(update_args[3], "T")
        self.assertEqual(c.log_writer.update_success.await_args.kwargs["prompt_tokens"], 2)
        c.log_writer.update_error.assert_not_awaited()

        success_args = c.formatter.format_success.call_args.args
        self.assertEqual(success_args[1:], ("T", "1s", "ANSWER", 5, "Russian"))
        self.assertEqual(self._sent(c), ["COMPOSED", "OK"])

    def test_previous_language_is_passed_and_updated(self):
        c = self._consumer()
        c.old_language = "English"
        self._run(c, {"message": "hi", "language": "French"})
        self.assertEqual(c.composer.compose.await_args.args[1], "English")
        self.assertEqual(c.old_language, "French")

    def test_legacy_pdf_non_dict_rejected(self):
        c = self._consumer()
        self._run(c, {"pdf": "not-a-dict", "language": "English"})
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "file_bad"), "error")],
        )
        c.composer.compose.assert_not_awaited()
        c.caller.call.assert_not_awaited()

    def test_attachment_non_dict_rejected(self):
        c = self._consumer()
        self._run(c, {"file": ["bad"], "language": "English"})
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "file_unsupported_type"), "error")],
        )
        c.caller.call.assert_not_awaited()

    def test_empty_text_attachment_rejected(self):
        c = self._consumer()
        self._run(c, {
            "language": "English",
            "file": {"kind": "text", "name": "a.txt", "text": "   "},
        })
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "file_bad"), "error")],
        )
        c.caller.call.assert_not_awaited()

    def test_image_without_token_rejected(self):
        c = self._consumer()
        self._run(c, {
            "language": "English",
            "file": {"kind": "image", "name": "p.png", "token": ""},
        })
        self.assertEqual(
            self._sent(c),
            [_with_status(ws_text("English", "file_bad"), "error")],
        )
        c.caller.call.assert_not_awaited()

    def test_attachment_without_user_message_shows_only_file(self):
        c = self._consumer()
        data = {
            "message": "   ",
            "file": {"kind": "text", "name": "a/../b.py", "text": "CODE"},
        }
        self._run(c, data)
        display_message = c.formatter.format_user_processing.call_args.args[1]
        self.assertTrue(display_message.startswith("📎 "))
        self.assertNotIn("\n", display_message)
        self.assertNotIn("CODE", display_message)
        self.assertEqual(
            c.composer.compose.await_args.args[0]["file"]["text"], "CODE",
        )

    def test_think_only_booleans_are_forwarded(self):
        cases = (
            ({}, None),
            ({"think": True}, True),
            ({"think": False}, False),
            ({"think": "yes"}, None),
            ({"think": 1}, None),
            ({"think": 0}, None),
        )
        for extra, expected in cases:
            with self.subTest(extra=extra):
                c = self._consumer()
                self._run(c, {"message": "hi", **extra})
                self.assertIs(c.caller.call.await_args.kwargs["think"], expected)

    def test_type1_ignores_language_and_topic_but_keeps_prompt(self):
        c = self._consumer()
        self._run(c, {
            "type": "1", "message": "m", "progLng": "5", "topic": "7",
            "preprompt": "42",
        })
        c.prompt_resolver.resolve_context_names.assert_awaited_once_with(
            None, None, "42", "Russian",
        )
        log_kwargs = c.log_writer.create.await_args.kwargs
        self.assertIsNone(log_kwargs["programming_language_id"])
        self.assertIsNone(log_kwargs["topic_id"])
        self.assertEqual(log_kwargs["prompt_id"], 42)

    def test_type2_resolves_context_names_and_shared_prompt(self):
        c = self._consumer()
        c.prompt_resolver.parse_shared_prompt_id.return_value = 9
        c.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=("Pascal", "Arrays", "PromptName"),
        )
        c.prompt_resolver.resolve_model_names = AsyncMock(return_value=(None, None))
        self._run(c, {
            "type": "2", "message": "m", "progLng": "5", "topic": "7",
            "preprompt": "shared_9",
        })
        c.prompt_resolver.resolve_context_names.assert_awaited_once_with(
            5, 7, "shared_9", "Russian",
        )
        c.prompt_resolver.parse_shared_prompt_id.assert_called_once_with("shared_9")
        compose_data = c.composer.compose.await_args.args[0]
        self.assertEqual(compose_data["topic_name"], "Arrays")
        self.assertEqual(compose_data["programming_language_name"], "Pascal")
        log_kwargs = c.log_writer.create.await_args.kwargs
        self.assertEqual(log_kwargs["programming_language_id"], 5)
        self.assertEqual(log_kwargs["programming_language_name"], "Pascal")
        self.assertEqual(log_kwargs["topic_id"], 7)
        self.assertEqual(log_kwargs["topic_name"], "Arrays")
        self.assertEqual(log_kwargs["prompt_id"], 9)
        self.assertEqual(log_kwargs["prompt_name"], "PromptName")

    def test_node_id_schedules_ensure_task_with_ids_and_course(self):
        c = self._consumer()
        c.user_info = {"courseID": "1450"}
        with _sync_immediately(), \
                patch("ai.consumers.asyncio.create_task", new=_fake_create_task), \
                patch("ai.consumers.ensure_task") as ensure, \
                patch("ai.consumers.find_passed_solution", return_value=None) as cached:
            self._run(c, {
                "type": "2", "message": "m", "progLng": "5",
                "topic": "7", "nodeId": "100",
            })
        ensure.assert_called_once_with(
            100, programming_language_id=5, topic_id=7,
            session_id="SID", course_id=1450,
        )
        cached.assert_called_once_with(100, 5)
        c.composer.compose.assert_awaited_once()
        c.caller.call.assert_awaited_once()

    def test_node_id_without_type2_schedules_ensure_task_without_ids(self):
        c = self._consumer()
        with _sync_immediately(), \
                patch("ai.consumers.asyncio.create_task", new=_fake_create_task), \
                patch("ai.consumers.ensure_task") as ensure, \
                patch("ai.consumers.find_passed_solution") as cached:
            self._run(c, {"type": "1", "message": "m", "nodeId": "101"})
        ensure.assert_called_once_with(
            101, programming_language_id=None, topic_id=None,
            session_id="SID", course_id=None,
        )
        cached.assert_not_called()

    def test_cached_solution_short_circuits_model_call(self):
        c = self._consumer()
        c.scope = {
            "session": {},
            "cookies": {"ai_state": json.dumps({"lang": "English"})},
        }
        solution = SimpleNamespace(
            code="SAVED_CODE", model_key="M1", model_title="Model One",
            programming_language_id=5, task_node_id=100,
        )
        with _sync_immediately(), \
                patch("ai.consumers.asyncio.create_task", new=_fake_create_task), \
                patch("ai.consumers.ensure_task"), \
                patch("ai.consumers.find_passed_solution",
                      return_value=solution) as cached, \
                patch("ai.consumers.mark_cache_used") as mark_used:
            self._run(c, {
                "type": "2", "message": "m", "progLng": "5",
                "nodeId": "100",
            })
        cached.assert_called_once_with(100, 5)
        c.composer.compose.assert_not_awaited()
        c.caller.call.assert_not_awaited()
        c.prompt_resolver.resolve_context_names.assert_not_awaited()

        processing_args = c.formatter.format_user_processing.call_args.args
        self.assertEqual(processing_args[1], ws_text("English", "cached_processing"))
        self.assertEqual(processing_args[2], "English")
        log_kwargs = c.log_writer.create.await_args.kwargs
        self.assertEqual(log_kwargs["mode"], AIRequestLog.MODE_SOLVE)
        self.assertEqual(log_kwargs["model_names"], ["M1"])
        self.assertEqual(log_kwargs["task_node_id"], 100)
        self.assertEqual(log_kwargs["programming_language_id"], 5)
        update_args = c.log_writer.update_success.await_args.args
        self.assertEqual(update_args[1:4], (
            ws_text("English", "cached_note", code="SAVED_CODE")
            + "\n" + ws_text("English", "cached_log_note"),
            0, "Model One",
        ))
        success_args = c.formatter.format_success.call_args.args
        self.assertEqual(success_args[1], ws_text("English", "cached_title"))
        self.assertEqual(success_args[3], ws_text("English", "cached_note", code="SAVED_CODE"))
        self.assertEqual(success_args[4], 0)
        self.assertEqual(success_args[5], "English")
        c.formatter.format_duration.assert_called_once()
        self.assertEqual(len(c.formatter.format_duration.call_args.args), 2)
        self.assertEqual(c.formatter.format_duration.call_args.args[1], "English")
        mark_used.assert_called_once_with(solution)

    def test_serve_cached_solution_empty_model_fields_fall_back(self):
        c = self._consumer()
        solution = SimpleNamespace(
            code="X", model_key="", model_title="",
            programming_language_id=None, task_node_id=123,
        )
        with _sync_immediately(), patch("ai.consumers.mark_cache_used") as mark_used:
            async_to_sync(c._serve_cached_solution)(solution)
        self.assertEqual(c.log_writer.create.await_args.kwargs["model_names"], [])
        self.assertEqual(
            c.log_writer.update_success.await_args.args[3],
            ws_text("", "cached_title"),
        )
        mark_used.assert_called_once_with(solution)

    def test_type3_passes_passed_solution_as_reference_code(self):
        for code, expected_present in (("REF CODE", True), ("   ", False)):
            with self.subTest(code=code):
                c = self._consumer()
                with _sync_immediately(), \
                        patch("ai.consumers.asyncio.create_task", new=_fake_create_task), \
                        patch("ai.consumers.ensure_task"), \
                        patch("ai.consumers.find_passed_solution",
                              return_value=SimpleNamespace(code=code)) as cached:
                    self._run(c, {
                        "type": "3", "message": "check", "progLng": "5",
                        "nodeId": "100",
                    })
                cached.assert_called_once_with(100, 5)
                compose_data = c.composer.compose.await_args.args[0]
                if expected_present:
                    self.assertEqual(compose_data["reference_code"], "REF CODE")
                else:
                    self.assertNotIn("reference_code", compose_data)

    def test_find_error_collector_receives_parsed_payload(self):
        c = self._consumer()
        c.composer.compose = AsyncMock(return_value=("COMPOSED", "find_error"))
        c.prompt_resolver.resolve_context_names = AsyncMock(
            return_value=("Pascal", "Topic", "Prompt"),
        )
        c.prompt_resolver.resolve_model_names = AsyncMock(return_value=(None, None))
        c.caller.call = AsyncMock(return_value=SimpleNamespace(
            is_error=False, response_text="E1 broken", tokens=5,
            model_title="Model T", prompt_tokens=2,
        ))
        data = {
            "type": "3", "message": "check this", "code": "bad code",
            "language": "Russian",
        }
        with _sync_immediately(), \
                patch("ai.services.grading.parse_error_codes",
                      return_value=["E1"]) as parse_codes, \
                patch("ai.services.find_error_collector.collect_from_find_error") as collect:
            self._run(c, data)
        parse_codes.assert_called_once_with("E1 broken")
        collect.assert_called_once_with(
            code="bad code",
            statement="check this",
            user=self.user,
            node_id=None,
            course_id=None,
            programming_language=None,
            topic_name="Topic",
            model_key="DeepSeek_R1",
            model_title="Model T",
            ai_response="E1 broken",
            parsed_codes=["E1"],
        )
        self.assertEqual(self._sent(c), ["COMPOSED", "OK"])

    def test_find_error_collector_failure_is_logged(self):
        c = self._consumer()
        c.composer.compose = AsyncMock(return_value=("COMPOSED", "find_error"))
        with _sync_immediately(), \
                patch("ai.services.grading.parse_error_codes", return_value=["E1"]), \
                patch("ai.services.find_error_collector.collect_from_find_error",
                      side_effect=RuntimeError("collector boom")):
            with self.assertLogs("ai.consumers", level="ERROR") as logs:
                self._run(c, {"type": "3", "message": "m", "code": "c"})
        self.assertIn("Не удалось сохранить FindErrorCase (find_error)",
                      "\n".join(logs.output))
        self.assertEqual(self._sent(c), ["COMPOSED", "OK"])

    def test_empty_model_response_becomes_error(self):
        c = self._consumer()
        result = SimpleNamespace(
            is_error=False, response_text="   ", tokens=5,
            model_title="T", prompt_tokens=2,
        )
        c.caller.call = AsyncMock(return_value=result)
        self._run(c, {"language": "English", "message": "hi"})
        expected = ws_text("English", "empty_response")
        self.assertTrue(result.is_error)
        self.assertEqual(result.error_message, expected)
        self.assertEqual(result.response_text, expected)
        self.assertFalse(c.log_writer.update_success.await_count)
        error_args = c.log_writer.update_error.await_args.args
        self.assertEqual(error_args[1:3], (expected, expected))
        simple_args = c.formatter.format_simple_success.call_args.args
        self.assertEqual(simple_args[1], expected)
        self.assertEqual(simple_args[2], "English")
        self.assertEqual(
            c.formatter.format_simple_success.call_args.kwargs["status"], "error",
        )
        self.assertEqual(self._sent(c), ["COMPOSED", "ERR"])

    def test_error_result_skips_find_error_collector(self):
        c = self._consumer()
        c.composer.compose = AsyncMock(return_value=("COMPOSED", "find_error"))
        c.caller.call = AsyncMock(return_value=SimpleNamespace(
            is_error=True, response_text="ERR TEXT", error_message="ERR DETAIL",
            tokens=0, model_title="T", prompt_tokens=0,
        ))
        with patch("ai.services.grading.parse_error_codes") as parse_codes:
            self._run(c, {"type": "3", "message": "m", "code": "c"})
        c.log_writer.update_error.assert_awaited_once()
        err_args = c.log_writer.update_error.await_args.args
        self.assertEqual(err_args[1:3], ("ERR TEXT", "ERR DETAIL"))
        c.log_writer.update_success.assert_not_awaited()
        c.formatter.format_success.assert_not_called()
        self.assertEqual(
            c.formatter.format_simple_success.call_args.kwargs["status"], "error",
        )
        parse_codes.assert_not_called()
        self.assertEqual(self._sent(c), ["COMPOSED", "ERR"])
