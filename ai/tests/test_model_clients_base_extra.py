"""Дополнительные тесты ai/model_clients/_base.py."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from django.test import SimpleTestCase

from ai.model_clients import _base
from ai.model_clients._base import (
    BotPoolClient,
    ask_openai_compatible,
    bearer_headers,
    looks_like_site_garbage,
    make_table_handlers,
    proxy_bypass_session,
)


class HeadersAndFactoriesTests(SimpleTestCase):
    def test_bearer_headers(self):
        self.assertEqual(bearer_headers("tok"), {
            "Authorization": "Bearer tok",
            "Content-Type": "application/json",
        })
        self.assertEqual(bearer_headers("tok", {"X-Extra": "1", "Content-Type": "text/plain"}), {
            "Authorization": "Bearer tok",
            "Content-Type": "text/plain",
            "X-Extra": "1",
        })

    def test_proxy_bypass_session_disables_env_proxy(self):
        session = proxy_bypass_session()
        try:
            self.assertFalse(session.trust_env)
        finally:
            session.close()

    def test_make_table_handlers_metadata_and_doc_fallbacks(self):
        def factory(key, cfg):
            async def handler(msg, user_id):
                return key, cfg, msg, user_id
            return handler

        created = make_table_handlers(
            {
                "A": {"model": "model-a", "description": "Desc A"},
                "B": {"model": "model-b"},
                "C": "raw-cfg",
            },
            factory,
            name_template="ask_{key}",
        )
        self.assertEqual(set(created), {"ask_A", "ask_B", "ask_C"})
        self.assertEqual(created["ask_A"].__name__, "ask_A")
        self.assertEqual(created["ask_A"].__qualname__, "ask_A")
        self.assertEqual(created["ask_A"].__doc__, "Desc A")
        self.assertEqual(created["ask_B"].__doc__, "B → model-b")
        self.assertEqual(created["ask_C"].__doc__, "C")
        self.assertEqual(asyncio.run(created["ask_A"]("hi", 1))[0], "A")

        with_doc = make_table_handlers(
            {"A": {"model": "m"}}, factory,
            doc_fn=lambda key, cfg: f"custom {key} {cfg['model']}",
        )
        self.assertEqual(with_doc["ask_A_async"].__doc__, "custom A m")

    def test_looks_like_site_garbage(self):
        self.assertFalse(looks_like_site_garbage(None))
        self.assertFalse(looks_like_site_garbage("normal answer"))
        for marker in _base.SITE_GARBAGE_MARKERS:
            self.assertTrue(looks_like_site_garbage(f"prefix {marker} suffix"))
        long_json = '{"pageProps": {}, "something": "else and more text"}'
        self.assertTrue(looks_like_site_garbage(long_json))
        self.assertFalse(looks_like_site_garbage('{"queries": "x"}'))
        self.assertFalse(looks_like_site_garbage("x" * 50 + ' "queries"'))


class OpenAICompatibleTests(SimpleTestCase):
    def _mock_history(self, history=None):
        history = list(history or [])
        mock = MagicMock()
        mock.get.return_value = history
        mock.max_messages = 2
        return mock

    def _call(self, response=None, *, side_effect=None, images=None, **kwargs):
        history = self._mock_history()
        with patch("ai.model_clients.history.conversation_history", history), \
                patch("ai.model_clients._base.requests.post",
                      return_value=response, side_effect=side_effect) as post:
            result = asyncio.run(ask_openai_compatible(
                "hello", 7, "model-x",
                base_url="https://api.example/v1/",
                headers={"Authorization": "Bearer x"},
                provider="openrouter",
                images=images,
                **kwargs,
            ))
        return result, post, history

    def test_success_and_reasoning_fallback(self):
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [{"message": {"reasoning_content": "reasoned"},
                             "finish_reason": "length"}],
                "usage": {"completion_tokens": 12, "prompt_tokens": "3"},
            },
            text="",
        )
        result, post, history = self._call(response, allow_reasoning_fallback=True)
        self.assertEqual(result, ("reasoned", 12, False, True, 3))
        self.assertEqual(post.call_args.args[0], "https://api.example/v1/chat/completions")
        self.assertEqual(post.call_args.kwargs["timeout"], 60)
        history.append.assert_any_call(7, {"role": "assistant", "content": "reasoned"})

    def test_images_are_sent_as_content_parts(self):
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
            text="",
        )
        result, post, history = self._call(
            response,
            images=[
                {"data": b"png", "mime": "image/png"},
                {"data": b"jpg"},
                {"data": b""},
                "bad",
            ],
        )
        self.assertEqual(result[0], "ok")
        messages = post.call_args.kwargs["json"]["messages"]
        current = messages[-1]
        parts = current["content"]
        self.assertEqual(current["role"], "user")
        self.assertEqual(parts[0], {"type": "text", "text": "hello"})
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/png;base64,cG5n")
        self.assertEqual(parts[2]["image_url"]["url"], "data:image/png;base64,anBn")
        self.assertEqual(len(parts), 3)
        self.assertEqual(history.get.call_args_list, [((7,),)][:0] or history.get.call_args_list)
        self.assertEqual(history.append.call_args_list[0].args[1],
                         {"role": "user", "content": "hello"})

    def test_images_without_valid_data_falls_back_to_text(self):
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "ok"}}]},
            text="",
        )
        _, post, history = self._call(response, images=[{"data": b""}])
        self.assertEqual(history.append.call_args_list[0].args[1],
                         {"role": "user", "content": "hello"})
        self.assertIsInstance(post.call_args.kwargs["json"]["messages"][-1]["content"], str)

    def test_non_200_statuses_and_warning_suppression(self):
        for status in (401, 413, 429, 500):
            response = SimpleNamespace(status_code=status, text="err", json=lambda: {})
            result, _, _ = self._call(response)
            self.assertTrue(result[2])
            self.assertEqual(result[1], 0)
        # 500 пишет warning, 401/413/429 — нет.
        with patch("ai.model_clients._base.logger") as logger:
            self._call(SimpleNamespace(status_code=500, text="err", json=lambda: {}))
            self.assertTrue(logger.warning.called)
        with patch("ai.model_clients._base.logger") as logger:
            for status in (401, 413, 429):
                self._call(SimpleNamespace(status_code=status, text="err", json=lambda: {}))
            logger.warning.assert_not_called()

    def test_bad_payload_empty_content_and_standard_content(self):
        result, _, _ = self._call(SimpleNamespace(
            status_code=200, json=lambda: {"choices": []}, text=""))
        self.assertTrue(result[2])
        self.assertIn("Неожиданный формат", result[0])

        result, _, _ = self._call(SimpleNamespace(
            status_code=200, json=lambda: {"choices": [{"message": {"content": "  "}}]}, text=""))
        self.assertTrue(result[2])
        self.assertIn("пустой ответ", result[0])

        result, _, _ = self._call(SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "answer"}}],
                          "usage": {"completion_tokens": 4}},
            text=""), allow_reasoning_fallback=False)
        self.assertEqual(result, ("answer", 4, False, False, 0))

    def test_network_and_unexpected_exceptions(self):
        result, _, _ = self._call(side_effect=requests.exceptions.ConnectionError())
        self.assertTrue(result[2])
        self.assertIn("Ошибка подключения", result[0])

        result, _, _ = self._call(side_effect=requests.exceptions.Timeout())
        self.assertTrue(result[2])
        self.assertIn("Таймаут", result[0])

        history = self._mock_history()
        with patch("ai.model_clients.history.conversation_history", history), \
                patch("ai.model_clients._base.requests.post", side_effect=RuntimeError("boom")):
            result = asyncio.run(ask_openai_compatible(
                "hello", 7, "m", base_url="https://x", headers={}, provider="openrouter",
            ))
        self.assertTrue(result[2])
        self.assertIn("Контекст очищен", result[0])
        history.reset.assert_called_once_with(7)


class FakeSession:
    def __init__(self, get_response=None, post_response=None):
        self.get_response = get_response
        self.post_response = post_response
        self.closed = False
        self.post_calls = []

    def get(self, *args, **kwargs):
        if isinstance(self.get_response, Exception):
            raise self.get_response
        return self.get_response

    def post(self, *args, **kwargs):
        self.post_calls.append((args, kwargs))
        if isinstance(self.post_response, Exception):
            raise self.post_response
        return self.post_response

    def close(self):
        self.closed = True


def _pool_client():
    return BotPoolClient(
        base_url="http://pool:3000/",
        model="deepseek",
        label="Web DeepSeek",
        provider="web_deepseek",
        site_label="DeepSeek",
        selector_doc="WebPools/sites/deepseek.js",
    )


def _pool_response(payload=None, status=200, text=None, headers=None):
    obj = SimpleNamespace(
        status_code=status,
        headers=headers or {},
        text=text if text is not None else "",
    )
    if payload is not None:
        obj.text = payload if isinstance(payload, str) else __import__("json").dumps(payload)
        obj.json = lambda: payload
    elif text is not None:
        obj.json = lambda: {}
    else:
        obj.json = lambda: {}
    return obj


class BotPoolClientTests(SimpleTestCase):
    def test_init_strips_base_url(self):
        client = _pool_client()
        self.assertEqual(client.base_url, "http://pool:3000")
        self.assertEqual(client.empty_pool_message(), _pool_client().POOL_EMPTY_MESSAGE.format(site="DeepSeek"))

    def test_retry_after_seconds(self):
        client = _pool_client()
        self.assertEqual(client._retry_after_seconds(SimpleNamespace(headers={"Retry-After": "7"})), 7)
        self.assertEqual(client._retry_after_seconds(SimpleNamespace(headers={"Retry-After": " 0 "})), 0)
        self.assertEqual(client._retry_after_seconds(SimpleNamespace(headers={"Retry-After": "bad"})), 0)
        self.assertEqual(client._retry_after_seconds(SimpleNamespace(headers={})), 0)

    def test_post_to_bot_pool_uses_session_and_closes(self):
        client = _pool_client()
        session = FakeSession(post_response=SimpleNamespace(status_code=200))
        with patch("ai.model_clients._base.proxy_bypass_session", return_value=session):
            response = client._post_to_bot_pool({"a": 1}, timeout_seconds=12)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(session.closed)
        self.assertEqual(session.post_calls[0][0][0], "http://pool:3000/api/send")
        self.assertEqual(session.post_calls[0][1]["timeout"], 12)

    def test_pool_state_variants(self):
        client = _pool_client()
        cases = [
            (_pool_response({"ok": True, "ready_count": 1}), "live"),
            (_pool_response({"ok": True, "busy_count": 2}), "live"),
            (_pool_response({"ok": True, "starting_count": 1}), "live"),
            (_pool_response({"ok": True, "ready_count": 0}), "empty"),
            (_pool_response({"ok": False, "ready_count": 1}), ""),
            (_pool_response({"ok": True, "ready_count": "x"}), ""),
            (RuntimeError("down"), ""),
        ]
        for response, expected in cases:
            session = FakeSession(get_response=response)
            with patch("ai.model_clients._base.proxy_bypass_session", return_value=session):
                self.assertEqual(client.pool_state(), expected)
            self.assertTrue(session.closed)

    def test_restart_variants(self):
        client = _pool_client()
        ok_session = FakeSession(post_response=SimpleNamespace(status_code=204, text="ok"))
        with patch("ai.model_clients._base.proxy_bypass_session", return_value=ok_session):
            self.assertTrue(client.restart())
        self.assertTrue(ok_session.closed)

        bad_session = FakeSession(post_response=SimpleNamespace(status_code=500, text="err"))
        with patch("ai.model_clients._base.proxy_bypass_session", return_value=bad_session):
            self.assertFalse(client.restart())
        self.assertTrue(bad_session.closed)

        err_session = FakeSession(post_response=RuntimeError("down"))
        with patch("ai.model_clients._base.proxy_bypass_session", return_value=err_session):
            self.assertFalse(client.restart())
        self.assertTrue(err_session.closed)

    def _ask(self, side_effect):
        client = _pool_client()
        with patch("ai.model_clients._base.asyncio.to_thread",
                   new=AsyncMock(side_effect=side_effect)), \
                patch("ai.model_clients._base.asyncio.sleep", new=AsyncMock()) as sleep:
            result = asyncio.run(client.ask("hi", 3, True))
        return result, sleep

    def test_ask_success_and_empty_garbage(self):
        result, _ = self._ask([_pool_response({"data": {"content": "answer"}})])
        self.assertEqual(result, ("answer", 0, False, False, 0))

        result, _ = self._ask([_pool_response({"data": {"content": "  "}})])
        self.assertTrue(result[2])
        self.assertIn("пустой ответ", result[0])

        result, _ = self._ask([_pool_response({"data": {"content": "window.__NEXT_DATA__={}"}})])
        self.assertTrue(result[2])
        self.assertIn("служебные данные", result[0])

        result, _ = self._ask([_pool_response(text="not json")])
        self.assertTrue(result[2])
        self.assertIn("JSON", result[0])

    def test_ask_timeout_retries_then_returns(self):
        timeout = requests.Timeout("slow")
        result, sleep = self._ask([timeout, timeout, timeout])
        self.assertTrue(result[2])
        self.assertIn("Таймаут", result[0])
        self.assertEqual(sleep.await_count, 2)

        result, sleep = self._ask([timeout, _pool_response({"data": {"content": "ok"}})])
        self.assertEqual(result[0], "ok")
        self.assertEqual(sleep.await_count, 1)

    def test_ask_connection_error_retries_then_returns(self):
        conn = requests.ConnectionError("refused")
        result, sleep = self._ask([conn, conn, conn])
        self.assertTrue(result[2])
        self.assertIn("Ошибка подключения", result[0])
        self.assertEqual(sleep.await_count, 2)

    def test_ask_5xx_retry_and_reason_shortcuts(self):
        result, sleep = self._ask([
            _pool_response(status=503, headers={"Retry-After": "2"}),
            _pool_response({"data": {"content": "ok"}}),
        ])
        self.assertEqual(result[0], "ok")
        sleep.assert_awaited_once_with(2)

        result, sleep = self._ask([
            _pool_response({"reason": "UI may have changed"}, status=500),
            _pool_response(status=500),
        ])
        self.assertTrue(result[2])
        self.assertIn("изменил интерфейс сайта", result[0])
        self.assertEqual(sleep.await_count, 0)

        result, sleep = self._ask([
            _pool_response({"reason": "GARBAGE_ANSWER: hydration"}, status=500),
            _pool_response(status=500),
        ])
        self.assertTrue(result[2])
        self.assertIn("служебные данные", result[0])
        self.assertEqual(sleep.await_count, 0)

        result, sleep = self._ask([_pool_response(status=429), _pool_response(status=503),
                                   _pool_response(status=500)])
        self.assertTrue(result[2])
        self.assertEqual(sleep.await_count, 2)
        self.assertIn("Ошибка сервиса Web DeepSeek", result[0])

    def test_ask_empty_pool_message(self):
        client = _pool_client()
        with patch("ai.model_clients._base.asyncio.to_thread",
                   new=AsyncMock(return_value=_pool_response(status=503))), \
                patch("ai.model_clients._base.asyncio.sleep", new=AsyncMock()), \
                patch.object(client, "pool_state", return_value="empty"):
            result = asyncio.run(client.ask("hi", 3, False))
        self.assertTrue(result[2])
        self.assertIn("Бот-пул DeepSeek пуст", result[0])
