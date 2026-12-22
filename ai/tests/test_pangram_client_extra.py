"""Дополнительные тесты Pangram-клиента: все ветки ошибок и баланса."""

import os
import time
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase

from ai.services import pangram_client as pangram
from ai.services.pangram_client import PangramError, _percent, _tokens, check_text, get_balance


def _response(payload=None, status=200):
    response = Mock(spec=requests.Response, status_code=status)
    response.json.return_value = payload
    return response


@patch.dict(os.environ, {"PANGRAM_API_KEY": "test-key"})
class PangramRequestBranchTests(SimpleTestCase):
    def test_expired_deadline_raises_504(self):
        with patch("ai.services.pangram_client.monotonic", return_value=10):
            with self.assertRaises(PangramError) as err:
                pangram._request("POST", "https://x", "key", deadline=10)
        self.assertEqual(err.exception.status, 504)
        self.assertIn("не завершил", str(err.exception))

    @patch("ai.services.pangram_client.requests.request", side_effect=requests.Timeout())
    def test_post_timeout_is_plain_error(self, _request):
        with self.assertRaises(PangramError) as err:
            pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
        self.assertNotIsInstance(err.exception, pangram._TemporaryPollError)
        self.assertEqual(err.exception.status, 504)

    @patch("ai.services.pangram_client.requests.request", side_effect=requests.Timeout())
    def test_get_timeout_is_temporary_poll_error(self, _request):
        with self.assertRaises(pangram._TemporaryPollError):
            pangram._request("GET", "https://x", "key", deadline=time.monotonic() + 100)

    @patch("ai.services.pangram_client.requests.request", side_effect=requests.ConnectionError())
    def test_connection_errors_post_and_get(self, _request):
        with self.assertRaises(PangramError) as post_err:
            pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
        self.assertEqual(post_err.exception.status, 502)
        self.assertNotIsInstance(post_err.exception, pangram._TemporaryPollError)
        with self.assertRaises(pangram._TemporaryPollError):
            pangram._request("GET", "https://x", "key", deadline=time.monotonic() + 100)

    @patch("ai.services.pangram_client.requests.request",
           side_effect=requests.RequestException("other"))
    def test_other_request_exception_is_502(self, _request):
        with self.assertRaises(PangramError) as err:
            pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
        self.assertEqual(err.exception.status, 502)

    @patch("ai.services.pangram_client.requests.request")
    def test_get_5xx_is_temporary(self, request):
        for status in (500, 502, 503, 504):
            request.return_value = _response(status=status)
            with self.assertRaises(pangram._TemporaryPollError):
                pangram._request("GET", "https://x", "key", deadline=time.monotonic() + 100)

    @patch("ai.services.pangram_client.requests.request")
    def test_error_status_mapping(self, request):
        expected = {
            400: 422, 401: 503, 402: 402, 403: 503, 422: 422, 429: 429, 418: 502,
        }
        for http_status, mapped in expected.items():
            request.return_value = _response(status=http_status)
            with self.assertRaises(PangramError) as err:
                pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
            self.assertEqual(err.exception.status, mapped)

    @patch("ai.services.pangram_client.requests.request")
    def test_invalid_json_and_non_dict_payload(self, request):
        request.return_value = _response()
        request.return_value.json.side_effect = ValueError("bad")
        with self.assertRaises(PangramError) as err:
            pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
        self.assertEqual(err.exception.status, 502)
        request.return_value = _response([1, 2])
        with self.assertRaises(PangramError) as err:
            pangram._request("POST", "https://x", "key", deadline=time.monotonic() + 100)
        self.assertEqual(err.exception.status, 502)

    @patch("ai.services.pangram_client.requests.request")
    def test_successful_request_returns_dict(self, request):
        request.return_value = _response({"ok": True})
        self.assertEqual(
            pangram._request("GET", "https://x", "key", deadline=time.monotonic() + 1000),
            {"ok": True},
        )

    def test_percent_validation(self):
        self.assertEqual(_percent({"fraction_ai": 0}, "fraction_ai"), 0)
        self.assertEqual(_percent({"fraction_ai": 1}, "fraction_ai"), 100.0)
        self.assertEqual(_percent({"fraction_ai": 0.12345}, "fraction_ai"), 12.3)
        for bad in (None, True, "0.5", -0.1, 1.1):
            with self.assertRaises(PangramError) as err:
                _percent({"fraction_ai": bad}, "fraction_ai")
            self.assertEqual(err.exception.status, 502)

    def test_tokens(self):
        self.assertIsNone(_tokens({}))
        self.assertIsNone(_tokens({"windows": "bad"}))
        self.assertIsNone(_tokens({"windows": []}))
        self.assertIsNone(_tokens({"windows": [{"token_length": 0}, {"token_length": "5"}]}))
        self.assertEqual(_tokens({"windows": [
            {"token_length": 10}, {"token_length": 5}, {"token_length": "x"},
            "not-a-dict", {"token_length": -1},
        ]}), 15)


class PangramBalanceTests(SimpleTestCase):
    @patch.dict(os.environ, {"PANGRAM_API_KEY": ""})
    def test_get_balance_without_key(self):
        with self.assertRaises(PangramError) as err:
            get_balance()
        self.assertEqual(err.exception.status, 503)

    @patch.dict(os.environ, {"PANGRAM_API_KEY": "key"})
    @patch("ai.services.pangram_client.requests.get",
           side_effect=requests.ConnectionError())
    def test_get_balance_request_error(self, _get):
        with self.assertRaises(PangramError) as err:
            get_balance()
        self.assertEqual(err.exception.status, 502)

    @patch.dict(os.environ, {"PANGRAM_API_KEY": "key"})
    @patch("ai.services.pangram_client.requests.get")
    def test_get_balance_status_mapping(self, get):
        for status, expected in ((401, 503), (429, 429), (503, 503), (500, 502), (418, 502)):
            get.return_value = _response(status=status)
            with self.assertRaises(PangramError) as err:
                get_balance()
            self.assertEqual(err.exception.status, expected)

    @patch.dict(os.environ, {"PANGRAM_API_KEY": "key"})
    @patch("ai.services.pangram_client.requests.get")
    def test_get_balance_invalid_payload(self, get):
        get.return_value = _response()
        get.return_value.json.side_effect = ValueError("bad")
        with self.assertRaises(PangramError):
            get_balance()
        get.return_value = _response(["not", "dict"])
        with self.assertRaises(PangramError):
            get_balance()

    @patch.dict(os.environ, {"PANGRAM_API_KEY": "key"})
    @patch("ai.services.pangram_client.requests.get")
    def test_get_balance_success(self, get):
        get.return_value = _response({"available_balance_usd": 12.5})
        self.assertEqual(get_balance(timeout=5), 12.5)
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["timeout"], 5)


@patch.dict(os.environ, {"PANGRAM_API_KEY": "key"})
class PangramCheckTextBranchTests(SimpleTestCase):
    @patch.dict(os.environ, {"PANGRAM_API_KEY": ""})
    def test_check_text_without_key(self):
        with self.assertRaises(PangramError) as err:
            check_text("text")
        self.assertEqual(err.exception.status, 503)

    @patch("ai.services.pangram_client.requests.request")
    def test_missing_task_id(self, request):
        for payload in ({}, {"task_id": ""}, {"task_id": 123}):
            request.return_value = _response(payload)
            with self.assertRaises(PangramError) as err:
                check_text("text")
            self.assertEqual(err.exception.status, 502)

    @patch("ai.services.pangram_client.sleep")
    @patch("ai.services.pangram_client.requests.request")
    def test_failed_and_invalid_stages(self, request, _sleep):
        request.return_value = _response({"task_id": "t1"})
        # STAGE_FAILED
        request.side_effect = None
        request.return_value = _response({"task_id": "t1"})
        with patch("ai.services.pangram_client._request", side_effect=[
            {"task_id": "t1"}, {"stage": "STAGE_FAILED"},
        ]):
            with self.assertRaises(PangramError) as err:
                check_text("text")
        self.assertEqual(err.exception.status, 422)

        for stage in (None, "", 123):
            with patch("ai.services.pangram_client._request", side_effect=[
                {"task_id": "t1"}, {"stage": stage},
            ]):
                with self.assertRaises(PangramError) as err:
                    check_text("text")
                self.assertEqual(err.exception.status, 502)

    @patch("ai.services.pangram_client.sleep")
    def test_success_result_fields(self, _sleep):
        with patch("ai.services.pangram_client._request", side_effect=[
            {"task_id": "task/with space"},
            {
                "stage": "STAGE_SUCCESS",
                "prediction_short": "AI",
                "version": "4.0",
                "fraction_ai": 0.5,
                "fraction_ai_assisted": 0.25,
                "fraction_human": 0.25,
                "windows": [{"token_length": 7}],
            },
        ]) as request:
            result = check_text("text")
        self.assertEqual(result, {
            "prediction": "AI",
            "model_version": "4.0",
            "ai_percent": 50.0,
            "ai_assisted_percent": 25.0,
            "human_percent": 25.0,
            "tokens": 7,
        })
        self.assertIn("task%2Fwith%20space", request.call_args_list[1].args[1])

    @patch("ai.services.pangram_client.sleep")
    def test_success_with_invalid_percent_raises(self, _sleep):
        with patch("ai.services.pangram_client._request", side_effect=[
            {"task_id": "t1"},
            {"stage": "STAGE_SUCCESS", "fraction_ai": 2},
        ]):
            with self.assertRaises(PangramError) as err:
                check_text("text")
        self.assertEqual(err.exception.status, 502)

    @patch("ai.services.pangram_client.sleep")
    @patch("ai.services.pangram_client.monotonic")
    def test_temporary_poll_error_loops_until_success(self, monotonic, sleep):
        monotonic.side_effect = [0, 0, 1, 1, 1, 1]
        with patch("ai.services.pangram_client._request", side_effect=[
            {"task_id": "t1"},
            pangram._TemporaryPollError(502, "temp"),
            {"stage": "STAGE_SUCCESS", "fraction_ai": 0,
             "fraction_ai_assisted": 0, "fraction_human": 1},
        ]):
            result = check_text("text", wait_seconds=10)
        self.assertEqual(result["ai_percent"], 0)
        sleep.assert_called_once()
