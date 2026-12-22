"""Тесты ошибок/хелперов клиентов моделей: exceptions, groq, sambanova."""

import asyncio
import json
from itertools import count
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import requests
from django.test import SimpleTestCase

from ai.model_clients import exceptions as exc_mod
from ai.model_clients import groq, sambanova

_uid = count(990000)


def _mock_async_client(post_fn):
    """Вернуть (mock_cls, mock_client) для httpx.AsyncClient как async CM."""
    mock_client = MagicMock()
    mock_client.post = AsyncMock(side_effect=post_fn)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_cls = MagicMock(return_value=mock_client)
    return mock_cls, mock_client


class GroqFakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, text=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = httpx.Headers(headers or {})
        self.text = text if text is not None else json.dumps(self._body)

    def json(self):
        return self._body


# ---------------------------------------------------------------------------
# exceptions.py
# ---------------------------------------------------------------------------


class ClassifyNetworkErrorTests(SimpleTestCase):
    def test_name_resolution(self):
        self.assertEqual(
            exc_mod.classify_network_error(Exception("NameResolutionError: x")),
            "Отсутствует подключение к интернету.",
        )
        self.assertEqual(
            exc_mod.classify_network_error(Exception("Failed to resolve host")),
            "Отсутствует подключение к интернету.",
        )

    def test_max_retries(self):
        self.assertEqual(
            exc_mod.classify_network_error(Exception("Max retries exceeded with url")),
            "Отсутствует интернет-соединение.",
        )

    def test_generic(self):
        self.assertEqual(
            exc_mod.classify_network_error(Exception("something else")),
            "Ошибка подключения. Ваш контекст сохранен, попробуйте позже.",
        )


class IsNetworkErrorTests(SimpleTestCase):
    def test_phrases(self):
        for phrase in (
            "NameResolutionError",
            "Failed to resolve",
            "Max retries exceeded",
            "HTTPSConnectionPool",
            "Name or service not known",
            "ConnectionError",
            "timeout",
            "Timeout",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(exc_mod.is_network_error(Exception(f"boom {phrase} boom")))

    def test_type_name_connection_error(self):
        class ConnectionError(Exception):
            pass

        self.assertTrue(exc_mod.is_network_error(ConnectionError("weird message")))

    def test_false_for_unrelated(self):
        self.assertFalse(exc_mod.is_network_error(ValueError("bad value")))
        # capital-C phrase in the message matches; lowercase does not
        self.assertTrue(exc_mod.is_network_error(ValueError("ConnectionError")))
        self.assertFalse(exc_mod.is_network_error(ValueError("connectionerror")))


class IsMissingChoicesErrorTests(SimpleTestCase):
    def test_true_for_keyerror_with_choices(self):
        self.assertTrue(exc_mod.is_missing_choices_error(KeyError("'choices'")))
        self.assertTrue(exc_mod.is_missing_choices_error(KeyError("choices")))

    def test_false_for_other_keyerror_or_type(self):
        self.assertFalse(exc_mod.is_missing_choices_error(KeyError("'other'")))
        self.assertFalse(exc_mod.is_missing_choices_error(ValueError("'choices'")))


class SafeParseResponseTests(SimpleTestCase):
    def test_empty(self):
        self.assertEqual(exc_mod.safe_parse_response(""), (None, "Пустой ответ от сервера."))

    def test_bad_json(self):
        obj, err = exc_mod.safe_parse_response("{not json")
        self.assertIsNone(obj)
        self.assertTrue(err.startswith("Что-то пошло не так с обработкой JSON: "))

    def test_good_json(self):
        self.assertEqual(exc_mod.safe_parse_response('{"a": 1}'), ({"a": 1}, ""))


class ExtractChoiceContentTests(SimpleTestCase):
    def test_empty_shapes(self):
        self.assertEqual(exc_mod.extract_choice_content({}), "")
        self.assertEqual(exc_mod.extract_choice_content({"choices": []}), "")
        self.assertEqual(exc_mod.extract_choice_content({"choices": [{"message": {}}]}), "")
        self.assertEqual(
            exc_mod.extract_choice_content({"choices": [{"message": {"content": ""}}]}), "",
        )

    def test_content(self):
        self.assertEqual(
            exc_mod.extract_choice_content({"choices": [{"message": {"content": "hello"}}]}),
            "hello",
        )

    def test_reasoning_content_fallback(self):
        self.assertEqual(
            exc_mod.extract_choice_content(
                {"choices": [{"message": {"content": "", "reasoning_content": "rc"}}]}
            ),
            "rc",
        )

    def test_reasoning_fallback(self):
        self.assertEqual(
            exc_mod.extract_choice_content(
                {"choices": [{"message": {"reasoning": "r"}}]}
            ),
            "r",
        )

    def test_content_takes_priority(self):
        self.assertEqual(
            exc_mod.extract_choice_content(
                {"choices": [{"message": {"content": "c", "reasoning": "r"}}]}
            ),
            "c",
        )


class ExtractApiErrorTextTests(SimpleTestCase):
    def test_rate_limit(self):
        self.assertEqual(
            exc_mod.extract_api_error_text("Rate limit exceeded"),
            "Превышен лимит запросов. Попробуйте позже.",
        )
        self.assertEqual(
            exc_mod.extract_api_error_text("Превышен лимит запросов"),
            "Превышен лимит запросов. Попробуйте позже.",
        )

    def test_5xx(self):
        self.assertEqual(
            exc_mod.extract_api_error_text("500"),
            "Ошибка сервера API. Попробуйте позже.",
        )
        self.assertEqual(
            exc_mod.extract_api_error_text("503"),
            "Ошибка сервера API. Попробуйте позже.",
        )
        self.assertEqual(
            exc_mod.extract_api_error_text("http 502"),
            "Ошибка сервера API. Попробуйте позже.",
        )

    def test_402(self):
        self.assertIn("закончились кредиты", exc_mod.extract_api_error_text("402"))

    def test_default(self):
        self.assertEqual(exc_mod.extract_api_error_text("400"), "Ошибка API (код 400).")
        self.assertEqual(exc_mod.extract_api_error_text("418"), "Ошибка API (код 418).")


class MapHttpErrorTests(SimpleTestCase):
    def test_200_returns_none_for_all_providers(self):
        for provider in (
            "openrouter", "groq", "web_deepseek", "web_kimi", "ollama", "unknown",
        ):
            with self.subTest(provider=provider):
                self.assertIsNone(exc_mod.map_http_error(200, provider))

    def test_400(self):
        self.assertEqual(exc_mod.map_http_error(400, "web_deepseek"), "Неправильный запрос")
        self.assertEqual(exc_mod.map_http_error(400, "web_kimi"), "Неправильный запрос")
        self.assertEqual(
            exc_mod.map_http_error(400, "openrouter"),
            "Ошибка OpenRouter API (код 400).",
        )
        self.assertEqual(exc_mod.map_http_error(400, "unknown"), "Ошибка API (код 400).")

    def test_401(self):
        self.assertEqual(
            exc_mod.map_http_error(401, "web_deepseek"),
            "Бот не авторизован. Проверьте логин/пароль",
        )
        self.assertEqual(
            exc_mod.map_http_error(401, "web_kimi"),
            "Бот не авторизован. Проверьте логин/пароль",
        )
        self.assertIn("OPENROUTER_API_KEY", exc_mod.map_http_error(401, "openrouter"))
        self.assertIn("GROQ_TOKEN", exc_mod.map_http_error(401, "groq"))
        self.assertEqual(
            exc_mod.map_http_error(401, "ollama"), "Ошибка API (код 401).",
        )
        self.assertEqual(
            exc_mod.map_http_error(401, "unknown"), "Ошибка API (код 401).",
        )

    def test_413(self):
        for provider in ("openrouter", "groq"):
            with self.subTest(provider=provider):
                self.assertEqual(
                    exc_mod.map_http_error(413, provider), exc_mod._TOO_MANY_TOKENS,
                )
        self.assertEqual(
            exc_mod.map_http_error(413, "web_deepseek"),
            "Ошибка сервиса Web DeepSeek (код 413).",
        )

    def test_429(self):
        self.assertEqual(exc_mod.map_http_error(429, "web_deepseek"), "Все боты заняты")
        self.assertEqual(exc_mod.map_http_error(429, "web_kimi"), "Все боты заняты")
        self.assertIn("OpenRouter", exc_mod.map_http_error(429, "openrouter"))
        self.assertIn("Groq", exc_mod.map_http_error(429, "groq"))
        self.assertIn("Ollama Cloud перегружен", exc_mod.map_http_error(429, "ollama"))
        self.assertEqual(
            exc_mod.map_http_error(429, "unknown"), "Ошибка API (код 429).",
        )

    def test_5xx(self):
        for status in (503, 504):
            for provider in ("web_deepseek", "web_kimi"):
                with self.subTest(status=status, provider=provider):
                    self.assertEqual(
                        exc_mod.map_http_error(status, provider),
                        "Бот инициализируется слишком долго. Попробуйте позже.",
                    )
        self.assertEqual(
            exc_mod.map_http_error(503, "openrouter"),
            "Ошибка OpenRouter API (код 503).",
        )
        self.assertEqual(
            exc_mod.map_http_error(503, "groq"),
            "Ошибка Groq API (код 503).",
        )
        self.assertEqual(
            exc_mod.map_http_error(500, "web_deepseek"),
            "Ошибка сервиса Web DeepSeek (код 500).",
        )

    def test_other_and_generic_fallbacks(self):
        cases = {
            "openrouter": "Ошибка OpenRouter API (код 418).",
            "groq": "Ошибка Groq API (код 418).",
            "web_deepseek": "Ошибка сервиса Web DeepSeek (код 418).",
            "web_kimi": "Ошибка сервиса Web Kimi (код 418).",
            "ollama": "Ошибка API (код 418).",
            "unknown": "Ошибка API (код 418).",
        }
        for provider, expected in cases.items():
            with self.subTest(provider=provider):
                self.assertEqual(exc_mod.map_http_error(418, provider), expected)


class HumanizeModelErrorTests(SimpleTestCase):
    def test_empty_three_languages(self):
        for language, fragment in (
            ("", "Модель вернула пустой ответ"),
            ("Русский", "Модель вернула пустой ответ"),
            ("English", "The model returned an empty response"),
            ("Français", "Le modèle a renvoyé une réponse vide"),
        ):
            with self.subTest(language=language):
                friendly, detailed = exc_mod.humanize_model_error("   ", language=language)
                self.assertIn(fragment, friendly)
                self.assertEqual(friendly, detailed)
                # None raw text too
                f2, d2 = exc_mod.humanize_model_error(None, language=language)
                self.assertEqual((f2, d2), (friendly, friendly))

    def test_long_natural_response_passthrough(self):
        raw = "A" * 351
        self.assertEqual(exc_mod.humanize_model_error(raw), (raw, raw))
        # Exactly 350 chars is not "long"; unmatched short text also passes through
        raw350 = "A" * 350
        self.assertEqual(exc_mod.humanize_model_error(raw350), (raw350, raw350))

    def test_long_response_starting_with_error_prefix_is_still_classified(self):
        raw = "Error 500: " + "x" * 400
        friendly, _ = exc_mod.humanize_model_error(raw)
        self.assertEqual(friendly, exc_mod._MODEL_ERROR_TR["unavailable_5xx"]["ru"])

    def test_every_pattern_slug_ru(self):
        triggers = {
            "bad_request": "ошибка код 400",
            "unauthorized": "unauthorized",
            "credits": "закончились кредиты",
            "forbidden": "доступ запрещён",
            "not_found": "not found",
            "rate_limit": "rate limit",
            "timeout": "timeout",
            "unavailable_5xx": "status 503",
            "connection": "connectionerror",
        }
        for slug, raw in triggers.items():
            with self.subTest(slug=slug):
                expected = exc_mod._MODEL_ERROR_TR[slug]["ru"]
                friendly, detailed = exc_mod.humanize_model_error(raw)
                self.assertEqual(friendly, expected)
                self.assertEqual(detailed, expected)
                f2, d2 = exc_mod.humanize_model_error(raw, include_detail=True)
                self.assertEqual(f2, expected)
                self.assertTrue(d2.startswith(expected))
                self.assertIn("Техническая деталь: " + raw, d2)

    def test_pattern_markers(self):
        # a marker from each pattern tuple maps to the same slug
        for marker, slug in (
            ("неправильный запрос", "bad_request"),
            ("bad request", "bad_request"),
            ("код 401", "unauthorized"),
            ("не авториз", "unauthorized"),
            ("код 402", "credits"),
            ("payment required", "credits"),
            ("код 403", "forbidden"),
            ("forbidden", "forbidden"),
            ("код 404", "not_found"),
            ("не найден", "not_found"),
            ("код 429", "rate_limit"),
            ("все боты заняты", "rate_limit"),
            ("таймаут", "timeout"),
            ("timed out", "timeout"),
            ("код 500", "unavailable_5xx"),
            ("bad gateway", "unavailable_5xx"),
            ("временно недоступ", "unavailable_5xx"),
            ("отсутствует интернет", "connection"),
            ("failed to resolve", "connection"),
            ("не удалось подключ", "connection"),
        ):
            with self.subTest(marker=marker):
                friendly, detailed = exc_mod.humanize_model_error(marker, include_detail=True)
                self.assertEqual(friendly, exc_mod._MODEL_ERROR_TR[slug]["ru"])
                self.assertIn(marker, detailed)

    def test_languages_for_pattern_and_detail_label(self):
        raw = "код 429"
        for language, fragment, label in (
            ("Русский", "429", "Техническая деталь"),
            ("English", "429", "Technical detail"),
            ("Français", "429", "Détail technique"),
        ):
            with self.subTest(language=language):
                friendly, detailed = exc_mod.humanize_model_error(
                    raw, include_detail=True, language=language,
                )
                self.assertEqual(friendly, exc_mod._MODEL_ERROR_TR["rate_limit"][
                    exc_mod._ui_suffix(language)
                ])
                self.assertIn(fragment, friendly)
                self.assertIn(f"{label}: {raw}", detailed)

        self.assertEqual(
            exc_mod.humanize_model_error("", language="English")[0],
            exc_mod._MODEL_ERROR_TR["empty_raw"]["en"],
        )
        self.assertEqual(
            exc_mod.humanize_model_error("", language="Français")[0],
            exc_mod._MODEL_ERROR_TR["empty_raw"]["fr"],
        )

    def test_api_generic(self):
        raw = "Ошибка API (код 418)."
        friendly, detailed = exc_mod.humanize_model_error(raw)
        self.assertEqual(friendly, exc_mod._MODEL_ERROR_TR["api_generic"]["ru"])
        self.assertEqual(detailed, friendly)

        friendly, detailed = exc_mod.humanize_model_error(raw, include_detail=True)
        self.assertEqual(friendly, exc_mod._MODEL_ERROR_TR["api_generic"]["ru"])
        self.assertIn("Техническая деталь: " + raw, detailed)

        # second branch marker "api (код"
        raw2 = "upstream api (код 999) failed"
        f2, d2 = exc_mod.humanize_model_error(raw2, include_detail=True, language="English")
        self.assertEqual(f2, exc_mod._MODEL_ERROR_TR["api_generic"]["en"])
        self.assertIn("Technical detail: " + raw2, d2)

        f3, d3 = exc_mod.humanize_model_error(raw2, include_detail=True, language="Français")
        self.assertIn("Détail technique: " + raw2, d3)
        self.assertEqual(f3, exc_mod._MODEL_ERROR_TR["api_generic"]["fr"])

    def test_unmatched_short_text_passthrough(self):
        self.assertEqual(
            exc_mod.humanize_model_error("something odd"),
            ("something odd", "something odd"),
        )
        self.assertEqual(
            exc_mod.humanize_model_error("  padded  "),
            ("padded", "padded"),
        )


# ---------------------------------------------------------------------------
# groq.py
# ---------------------------------------------------------------------------


class GroqRateLimitCacheTests(SimpleTestCase):
    def test_get_rate_limits_returns_copy(self):
        payload = {"M1": {"remaining_tokens": 5}}
        with patch.dict(groq._rate_limit_cache, {"M1": payload}, clear=True):
            result = groq.get_rate_limits()
            self.assertEqual(result, {"M1": payload})
            result["M2"] = {"x": 1}
            del result["M1"]
            self.assertEqual(groq._rate_limit_cache, {"M1": payload})

    def test_update_rate_limit_cache_full(self):
        headers = httpx.Headers({
            "x-ratelimit-remaining-tokens": "100",
            "x-ratelimit-limit-tokens": "6000",
            "x-ratelimit-remaining-requests": "29",
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-reset-tokens": "1m0s",
            "x-ratelimit-reset-requests": "2s",
        })
        with patch.dict(groq._rate_limit_cache, {}, clear=True), \
                patch.object(groq.time, "time", return_value=1234.5):
            groq._update_rate_limit_cache("M1", headers)
            self.assertEqual(
                groq._rate_limit_cache["M1"],
                {
                    "remaining_tokens": 100,
                    "limit_tokens": 6000,
                    "remaining_requests": 29,
                    "limit_requests": 30,
                    "reset_tokens": "1m0s",
                    "reset_requests": "2s",
                    "updated_at": 1234.5,
                },
            )

    def test_update_rate_limit_cache_missing_headers_defaults(self):
        with patch.dict(groq._rate_limit_cache, {}, clear=True), \
                patch.object(groq.time, "time", return_value=1.0):
            groq._update_rate_limit_cache("M2", httpx.Headers({}))
            data = groq._rate_limit_cache["M2"]
        self.assertEqual(data["remaining_tokens"], 0)
        self.assertEqual(data["limit_tokens"], 0)
        self.assertEqual(data["remaining_requests"], 0)
        self.assertEqual(data["limit_requests"], 0)
        self.assertEqual(data["reset_tokens"], "")
        self.assertEqual(data["reset_requests"], "")

    def test_update_rate_limit_cache_empty_string_values(self):
        headers = httpx.Headers({
            "x-ratelimit-remaining-tokens": "",
            "x-ratelimit-limit-tokens": "0",
        })
        with patch.dict(groq._rate_limit_cache, {}, clear=True):
            groq._update_rate_limit_cache("M3", headers)
            self.assertEqual(groq._rate_limit_cache["M3"]["remaining_tokens"], 0)
            self.assertEqual(groq._rate_limit_cache["M3"]["limit_tokens"], 0)


class GroqConfigHelperTests(SimpleTestCase):
    def test_get_headers(self):
        with patch.object(groq, "GROQ_TOKEN", "secret"):
            self.assertEqual(
                groq._get_headers(),
                {
                    "Authorization": "Bearer secret",
                    "Content-Type": "application/json",
                },
            )

    def test_get_proxy(self):
        with patch.object(groq, "proxies", None):
            self.assertIsNone(groq._get_proxy())
        with patch.object(groq, "proxies", {}):
            self.assertIsNone(groq._get_proxy())
        with patch.object(groq, "proxies", {"https": "https://proxy"}):
            self.assertIsNone(groq._get_proxy())
        with patch.object(groq, "proxies", {"http": "http://proxy", "https": "https://proxy"}):
            self.assertEqual(groq._get_proxy(), "http://proxy")


class GroqAskTests(SimpleTestCase):
    def setUp(self):
        self._cache_patch = patch.dict(groq._rate_limit_cache, {}, clear=True)
        self._cache_patch.start()
        self.addCleanup(self._cache_patch.stop)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_no_token_returns_error_without_http(self):
        with patch.object(groq, "GROQ_TOKEN", ""), \
                patch("ai.model_clients.groq.httpx.AsyncClient") as mock_cls:
            result = self._run(groq._ask_groq("model", "hi", 1))
        self.assertEqual(
            result,
            ("Groq API токен не настроен. Добавьте GROQ_TOKEN в .env", 0, True, False, 0),
        )
        mock_cls.assert_not_called()

    def test_success_content_tokens_finish_reason(self):
        body = {
            "choices": [{
                "message": {"content": "hello"},
                "finish_reason": "length",
            }],
            "usage": {"completion_tokens": 12, "prompt_tokens": 5, "total_tokens": 17},
        }
        captured = {}

        async def fake_post(url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            return GroqFakeResponse(body=body, headers={
                "x-ratelimit-remaining-tokens": "5900",
                "x-ratelimit-limit-tokens": "6000",
                "x-ratelimit-remaining-requests": "29",
                "x-ratelimit-limit-requests": "30",
            })

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch.object(groq, "proxies", {"http": "http://p"}), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = self._run(
                groq._ask_groq("groq-model", "hi", 1, model_key="Groq_Llama_3_1_8B")
            )

        self.assertEqual(result, ("hello", 12, False, True, 5))
        self.assertEqual(captured["url"], f"{groq.GROQ_BASE_URL}/chat/completions")
        payload = captured["kwargs"]["json"]
        self.assertEqual(payload["model"], "groq-model")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(payload["max_tokens"], 2048)
        self.assertEqual(captured["kwargs"]["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(captured["kwargs"]["timeout"], 120.0)
        mock_cls.assert_called_once_with(
            proxy="http://p", timeout=120.0, trust_env=False,
        )
        self.assertEqual(groq._rate_limit_cache["Groq_Llama_3_1_8B"]["remaining_tokens"], 5900)
        self.assertEqual(groq._rate_limit_cache["Groq_Llama_3_1_8B"]["limit_requests"], 30)

    def test_default_max_tokens_without_known_key(self):
        captured = {}

        async def fake_post(url, **kwargs):
            captured["kwargs"] = kwargs
            return GroqFakeResponse(body={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 1, "prompt_tokens": 2},
            })

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = self._run(groq._ask_groq("m", "hi", 1))
        self.assertEqual(result, ("ok", 1, False, False, 2))
        self.assertEqual(captured["kwargs"]["json"]["max_tokens"], 4096)

    def test_success_missing_usage_defaults_to_zero(self):
        async def fake_post(url, **kwargs):
            return GroqFakeResponse(body={
                "choices": [{"message": {"content": "ok"}}],
            })

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = self._run(groq._ask_groq("m", "hi", 1, model_key="UnknownKey"))
        self.assertEqual(result, ("ok", 0, False, False, 0))

    def test_empty_content_error(self):
        async def fake_post(url, **kwargs):
            return GroqFakeResponse(body={
                "choices": [{"message": {"content": "   "}}],
                "usage": {"completion_tokens": 0},
            })

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls), \
                patch.object(groq.logger, "warning") as log_warn:
            result = self._run(groq._ask_groq("groq-model", "hi", 1))
        content, tokens, is_error, cut, prompt = result
        self.assertTrue(is_error)
        self.assertEqual(tokens, 0)
        self.assertFalse(cut)
        self.assertEqual(prompt, 0)
        self.assertIn("groq-model", content)
        self.assertIn("пустой ответ", content.lower())
        log_warn.assert_called_once()

    def test_non_200_statuses_suppress_warning_for_401_413_429(self):
        for status, expected in (
            (401, "Groq API ключ недействителен. Проверьте GROQ_TOKEN."),
            (413, exc_mod._TOO_MANY_TOKENS),
            (429, "Превышен лимит запросов Groq. Попробуйте позже."),
        ):
            with self.subTest(status=status):
                async def fake_post(url, **kwargs):
                    return GroqFakeResponse(status_code=status, text="err body")

                mock_cls, _ = _mock_async_client(fake_post)
                with patch.object(groq, "GROQ_TOKEN", "tok"), \
                        patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls), \
                        patch.object(groq.logger, "warning") as log_warn:
                    result = self._run(groq._ask_groq("m", "hi", 1))
                self.assertEqual(result, (expected, 0, True, False, 0))
                log_warn.assert_not_called()

    def test_non_200_other_statuses_warn_and_return_mapped_error(self):
        async def fake_post(url, **kwargs):
            return GroqFakeResponse(status_code=500, text="x" * 600)

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls), \
                patch.object(groq.logger, "warning") as log_warn:
            result = self._run(groq._ask_groq("m", "hi", 1))
        self.assertEqual(result, ("Ошибка Groq API (код 500).", 0, True, False, 0))
        log_warn.assert_called_once()
        # body is truncated to 500 chars in the warning
        self.assertEqual(len(log_warn.call_args[0][2]), 500)

    def test_non_200_does_not_skip_cache_update_when_model_key(self):
        async def fake_post(url, **kwargs):
            return GroqFakeResponse(
                status_code=429,
                headers={"x-ratelimit-remaining-tokens": "0",
                         "x-ratelimit-limit-tokens": "6000"},
                text="rate limited",
            )

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = self._run(groq._ask_groq("m", "hi", 1, model_key="Groq_Llama_3_1_8B"))
        self.assertTrue(result[2])
        self.assertEqual(groq._rate_limit_cache["Groq_Llama_3_1_8B"]["remaining_tokens"], 0)

    def test_timeout_exception(self):
        async def fake_post(url, **kwargs):
            raise httpx.TimeoutException("timed out")

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = self._run(groq._ask_groq("m", "hi", 1))
        self.assertEqual(
            result,
            ("Таймаут при подключении к Groq API. Попробуйте позже.", 0, True, False, 0),
        )

    def test_generic_exception_logged(self):
        async def fake_post(url, **kwargs):
            raise RuntimeError("boom")

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls), \
                patch.object(groq.logger, "exception") as log_exc:
            result = self._run(groq._ask_groq("m", "hi", 1))
        self.assertEqual(result, ("Ошибка Groq API: boom", 0, True, False, 0))
        log_exc.assert_called_once()

    def test_unknown_model_key_does_not_update_cache(self):
        body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 1, "prompt_tokens": 1},
        }

        async def fake_post(url, **kwargs):
            return GroqFakeResponse(body=body)

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            self._run(groq._ask_groq("m", "hi", 1, model_key=""))
        self.assertEqual(groq._rate_limit_cache, {})


class GroqProbeRateLimitsTests(SimpleTestCase):
    def setUp(self):
        self._cache_patch = patch.dict(groq._rate_limit_cache, {}, clear=True)
        self._cache_patch.start()
        self.addCleanup(self._cache_patch.stop)

    def test_no_token_returns_empty_without_client(self):
        with patch.object(groq, "GROQ_TOKEN", ""), \
                patch("ai.model_clients.groq.httpx.AsyncClient") as mock_cls:
            result = asyncio.run(groq.probe_rate_limits())
        self.assertEqual(result, {})
        mock_cls.assert_not_called()

    def test_success_and_per_model_exception(self):
        models = {
            "M1": ("groq-1", 4096),
            "M2": ("groq-2", 4096),
            "M3": ("groq-3", 4096),
        }
        seen_urls = []

        async def fake_post(url, **kwargs):
            payload = kwargs["json"]
            seen_urls.append(payload["model"])
            if payload["model"] == "groq-2":
                raise RuntimeError("probe failed for 2")
            return GroqFakeResponse(headers={
                "x-ratelimit-remaining-tokens": "10",
                "x-ratelimit-limit-tokens": "100",
                "x-ratelimit-remaining-requests": "1",
                "x-ratelimit-limit-requests": "2",
            })

        mock_cls, mock_client = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch.object(groq, "GROQ_MODELS", models), \
                patch.object(groq, "proxies", None), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls), \
                patch.object(groq.logger, "warning") as log_warn:
            result = asyncio.run(groq.probe_rate_limits())

        self.assertEqual(set(result.keys()), {"M1", "M3"})
        self.assertEqual(result["M1"]["remaining_tokens"], 10)
        self.assertEqual(result["M3"]["limit_requests"], 2)
        self.assertEqual(result["M1"], groq._rate_limit_cache["M1"])
        self.assertEqual(seen_urls, ["groq-1", "groq-2", "groq-3"])
        mock_cls.assert_called_once_with(proxy=None, timeout=30.0, trust_env=False)
        # max_tokens=1, message "1" for each probe
        post_calls = mock_client.post.call_args_list
        self.assertEqual(len(post_calls), 3)
        self.assertEqual(post_calls[0].kwargs["json"]["max_tokens"], 1)
        self.assertEqual(
            post_calls[0].kwargs["json"]["messages"],
            [{"role": "user", "content": "1"}],
        )
        self.assertEqual(post_calls[0].kwargs["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(post_calls[0].kwargs["timeout"], 30.0)
        log_warn.assert_called_once()
        self.assertIn("probe failed for 2", str(log_warn.call_args[0]))

    def test_probe_uses_proxy(self):
        models = {"M1": ("groq-1", 4096)}

        async def fake_post(url, **kwargs):
            return GroqFakeResponse(headers={})

        mock_cls, _ = _mock_async_client(fake_post)
        with patch.object(groq, "GROQ_TOKEN", "tok"), \
                patch.object(groq, "GROQ_MODELS", models), \
                patch.object(groq, "proxies", {"http": "http://proxy"}), \
                patch("ai.model_clients.groq.httpx.AsyncClient", mock_cls):
            result = asyncio.run(groq.probe_rate_limits())
        self.assertIn("M1", result)
        mock_cls.assert_called_once_with(proxy="http://proxy", timeout=30.0, trust_env=False)


# ---------------------------------------------------------------------------
# sambanova.py
# ---------------------------------------------------------------------------


class SambaFakeResponse:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def _samba_history_patch(history_obj=None):
    """Патч conversation_history в sambanova: возвращает MagicMock."""
    mock = MagicMock()
    mock.get.return_value = []
    return patch.object(sambanova, "conversation_history", mock)


class SambaLogResponseTests(SimpleTestCase):
    def test_debug_disabled_does_nothing(self):
        logger = MagicMock()
        logger.isEnabledFor.return_value = False
        with patch.object(sambanova, "logger", logger):
            sambanova._log_response(SambaFakeResponse(200, "short text"))
        logger.isEnabledFor.assert_called_once_with(10)
        logger.debug.assert_not_called()

    def test_short_200_logged_in_full(self):
        logger = MagicMock()
        logger.isEnabledFor.return_value = True
        with patch.object(sambanova, "logger", logger):
            sambanova._log_response(SambaFakeResponse(200, "short text"))
        self.assertEqual(
            logger.debug.call_args_list,
            [
                (("Response Status: %s", 200), {}),
                (("Response Content: %s", "short text"), {}),
            ],
        )

    def test_long_200_truncated(self):
        logger = MagicMock()
        logger.isEnabledFor.return_value = True
        text = "x" * 100
        with patch.object(sambanova, "logger", logger):
            sambanova._log_response(SambaFakeResponse(200, text), max_len=10)
        self.assertEqual(
            logger.debug.call_args_list[1],
            ((("Response Content (truncated): %s...", "x" * 10)), {}),
        )

    def test_non_200_truncated_even_if_short(self):
        logger = MagicMock()
        logger.isEnabledFor.return_value = True
        with patch.object(sambanova, "logger", logger):
            sambanova._log_response(SambaFakeResponse(500, "error"), max_len=10)
        self.assertEqual(
            logger.debug.call_args_list,
            [
                (("Response Status: %s", 500), {}),
                (("Response Content (truncated): %s...", "error"), {}),
            ],
        )


class SambaAskTests(SimpleTestCase):
    def setUp(self):
        self.user_id = next(_uid)

    def _run(self, coro):
        return asyncio.run(coro)

    def _ok_body(self, content="42", completion=3, prompt=7):
        return json.dumps({
            "choices": [{"message": {"content": content}}],
            "usage": {"completion_tokens": completion, "prompt_tokens": prompt},
        })

    def test_success_returns_content_tokens_prompt_and_updates_history(self):
        response = SambaFakeResponse(200, self._ok_body("42", 3, 7))
        with patch("ai.model_clients.sambanova.requests.post", return_value=response) as post, \
                patch.object(sambanova, "SC_TOKEN", "sc-tok"), \
                patch.object(sambanova, "proxies", {"http": "http://p"}):
            result = self._run(
                sambanova._ask_sambanova_model_async(
                    "hi", self.user_id, "Model", max_tokens=8, temperature=0.5,
                )
            )

        self.assertEqual(result, ("42", 3, False, False, 7))
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], sambanova.SAMBANOVA_API_URL)
        self.assertEqual(kwargs["json"]["model"], "Model")
        self.assertEqual(kwargs["json"]["max_tokens"], 8)
        self.assertEqual(kwargs["json"]["temperature"], 0.5)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sc-tok")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
        self.assertEqual(kwargs["proxies"], {"http": "http://p"})
        self.assertEqual(kwargs["timeout"], 30.0)
        history_msgs = kwargs["json"]["messages"]
        self.assertEqual(history_msgs[-1], {"role": "user", "content": "hi"})
        # assistant response is appended to history
        self.assertEqual(
            sambanova.conversation_history.get(self.user_id)[-1],
            {"role": "assistant", "content": "42"},
        )

    def test_temperature_none_omitted_from_payload(self):
        captured = {}

        def fake_post(url, **kwargs):
            captured.update(kwargs)
            return SambaFakeResponse(200, self._ok_body("ok"))

        with patch("ai.model_clients.sambanova.requests.post", side_effect=fake_post):
            self._run(sambanova._ask_sambanova_model_async("hi", self.user_id, "Model"))
        self.assertNotIn("temperature", captured["json"])
        self.assertEqual(captured["timeout"], 30.0)

    def test_reasoning_response_field(self):
        body = json.dumps({
            "choices": [{"message": {"reasoning": "think"}}],
            "usage": {"completion_tokens": 4, "prompt_tokens": 2},
        })
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)):
            result = self._run(
                sambanova._ask_sambanova_model_async(
                    "hi", self.user_id, "Model", response_field="reasoning",
                )
            )
        self.assertEqual(result, ("think", 4, False, False, 2))

    def test_reasoning_response_field_prefers_content(self):
        body = json.dumps({
            "choices": [{"message": {"content": "answer", "reasoning": "think"}}],
            "usage": {"completion_tokens": 4, "prompt_tokens": 2},
        })
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)):
            result = self._run(
                sambanova._ask_sambanova_model_async(
                    "hi", self.user_id, "Model", response_field="reasoning",
                )
            )
        self.assertEqual(result[0], "answer")

    def test_content_fallback_reasoning_content_via_extract(self):
        body = json.dumps({
            "choices": [{"message": {"content": "", "reasoning_content": "rc"}}],
            "usage": {"completion_tokens": 4, "prompt_tokens": 0},
        })
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result, ("rc", 4, False, False, 0))

    def test_missing_or_empty_choices_returns_unexpected_format(self):
        for body in (
            json.dumps({"usage": {}}),
            json.dumps({"choices": []}),
            json.dumps({"choices": None}),
        ):
            with self.subTest(body=body):
                with patch("ai.model_clients.sambanova.requests.post",
                           return_value=SambaFakeResponse(200, body)), \
                        patch.object(sambanova.logger, "warning") as log_warn:
                    result = self._run(
                        sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
                    )
                self.assertEqual(
                    result, ("Неожиданный формат ответа от сервера.", 0, True, False, 0),
                )
                log_warn.assert_called_once()

    def test_keyerror_missing_choices_returns_server_error(self):
        body = json.dumps({"choices": [{"message": {}}], "usage": {}})
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)), \
                patch.object(sambanova, "extract_choice_content",
                             side_effect=KeyError("'choices'")):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result, ("Ошибка в ответе от сервера AI.", 0, True, False, 0))

    def test_keyerror_other_is_reraised(self):
        body = json.dumps({"choices": [{"message": {}}], "usage": {}})
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)), \
                patch.object(sambanova, "extract_choice_content",
                             side_effect=KeyError("'unrelated'")):
            with self.assertRaises(KeyError):
                self._run(
                    sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
                )

    def test_non_200_statuses(self):
        cases = {
            500: "Ошибка сервера API. Попробуйте позже.",
            503: "Ошибка сервера API. Попробуйте позже.",
            402: ("Ошибка API (код 402): закончились кредиты у провайдера "
                  "модели. Пополните баланс, чтобы продолжить."),
            400: "Ошибка API (код 400).",
            429: "Ошибка API (код 429).",
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                with patch("ai.model_clients.sambanova.requests.post",
                           return_value=SambaFakeResponse(status, "body")):
                    result = self._run(
                        sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
                    )
                self.assertEqual(result, (expected, 0, True, False, 0))

    def test_json_parse_error_and_empty_text(self):
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, "{bad json")):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        content, tokens, is_error, cut, prompt = result
        self.assertTrue(is_error)
        self.assertEqual((tokens, cut, prompt), (0, False, 0))
        self.assertTrue(content.startswith("Что-то пошло не так с обработкой JSON: "))

        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, "")):
            result2 = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result2, ("Пустой ответ от сервера.", 0, True, False, 0))

    def test_empty_content_returns_error_5tuple(self):
        for content in ("", "   ", None):
            with self.subTest(content=content):
                body = json.dumps({
                    "choices": [{"message": {"content": content}}],
                    "usage": {"completion_tokens": 0},
                })
                with patch("ai.model_clients.sambanova.requests.post",
                           return_value=SambaFakeResponse(200, body)), \
                        patch.object(sambanova.logger, "warning") as log_warn:
                    result = self._run(
                        sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
                    )
                self.assertTrue(result[2])
                self.assertEqual(result[1], 0)
                self.assertEqual(result[3:], (False, 0))
                self.assertIn("пустой ответ", result[0].lower())
                log_warn.assert_called_once()

    def test_async_timeout_error(self):
        with patch("asyncio.to_thread", side_effect=asyncio.TimeoutError()), \
                patch.object(sambanova.logger, "warning") as log_warn:
            result = self._run(
                sambanova._ask_sambanova_model_async(
                    "hi", self.user_id, "Model", timeout=12.5,
                )
            )
        self.assertTrue(result[2])
        self.assertIn("12.5", result[0])
        self.assertIn("Таймаут", result[0])
        log_warn.assert_called_once()

    def test_connection_error_classified(self):
        with patch("ai.model_clients.sambanova.requests.post",
                   side_effect=requests.exceptions.ConnectionError(
                       "NameResolutionError: failed")), \
                patch.object(sambanova.logger, "warning"):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result, ("Отсутствует подключение к интернету.", 0, True, False, 0),
        )

        with patch("ai.model_clients.sambanova.requests.post",
                   side_effect=requests.exceptions.ConnectionError("other")), \
                patch.object(sambanova.logger, "warning"):
            result2 = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result2,
            ("Ошибка подключения. Ваш контекст сохранен, попробуйте позже.",
             0, True, False, 0),
        )

    def test_requests_timeout(self):
        with patch("ai.model_clients.sambanova.requests.post",
                   side_effect=requests.exceptions.Timeout("slow")), \
                patch.object(sambanova.logger, "warning"):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result,
            ("Таймаут при подключении к серверу. Попробуйте позже.",
             0, True, False, 0),
        )

    def test_request_exception(self):
        with patch("ai.model_clients.sambanova.requests.post",
                   side_effect=requests.exceptions.RequestException("bad")), \
                patch.object(sambanova.logger, "warning"):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result,
            ("Ошибка при подключении к серверу API.", 0, True, False, 0),
        )

    def test_generic_exception_that_is_network_error(self):
        err = ValueError("Failed to resolve host")
        with patch("ai.model_clients.sambanova.requests.post", side_effect=err), \
                patch.object(sambanova.logger, "exception"), \
                _samba_history_patch() as history:
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result,
            ("Ошибка подключения. Ваш контекст сохранен, попробуйте позже.",
             0, True, False, 0),
        )
        history.reset.assert_not_called()

    def test_generic_exception_that_is_missing_choices(self):
        err = ValueError("weird")
        with patch("ai.model_clients.sambanova.requests.post", side_effect=err), \
                patch.object(sambanova, "is_missing_choices_error", return_value=True), \
                patch.object(sambanova.logger, "exception"), \
                _samba_history_patch() as history:
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result, ("Ошибка в ответе от сервера AI.", 0, True, False, 0))
        history.reset.assert_not_called()

    def test_generic_exception_resets_context(self):
        err = ValueError("totally unexpected")
        with patch("ai.model_clients.sambanova.requests.post", side_effect=err), \
                patch.object(sambanova.logger, "exception"), \
                _samba_history_patch() as history:
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(
            result,
            ("Что-то пошло не так. Контекст очищен, введите новый запрос.",
             0, True, False, 0),
        )
        history.reset.assert_called_once_with(self.user_id)

    def test_token_and_prompt_tokens_missing_usage(self):
        body = json.dumps({"choices": [{"message": {"content": "x"}}]})
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result, ("x", 0, False, False, 0))

    def test_token_and_prompt_tokens_null_completion_and_string_prompt(self):
        body = json.dumps({
            "choices": [{"message": {"content": "x"}}],
            "usage": {"completion_tokens": None, "prompt_tokens": "5"},
        })
        with patch("ai.model_clients.sambanova.requests.post",
                   return_value=SambaFakeResponse(200, body)):
            result = self._run(
                sambanova._ask_sambanova_model_async("hi", self.user_id, "Model")
            )
        self.assertEqual(result, ("x", None, False, False, 5))
