import os
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase

from ai.services.pangram_client import PangramError, check_text


def _response(payload=None, status=200):
    response = Mock(spec=requests.Response, status_code=status)
    response.json.return_value = payload
    return response


@patch.dict(os.environ, {"PANGRAM_API_KEY": "test-pangram-key"})
class PangramRequestTests(SimpleTestCase):
    @patch("ai.services.pangram_client.sleep")
    @patch("ai.services.pangram_client.requests.request")
    def test_retries_status_after_temporary_errors_without_resubmitting(self, request, _sleep):
        request.side_effect = [
            _response({"task_id": "test-task"}),
            requests.ReadTimeout(),
            requests.ConnectionError(),
            _response(status=503),
            _response({
                "stage": "STAGE_SUCCESS", "fraction_ai": 0.7,
                "fraction_ai_assisted": 0, "fraction_human": 0.3,
            }),
        ]
        self.assertEqual(check_text("source text")["ai_percent"], 70)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["POST", "GET", "GET", "GET", "GET"])
        self.assertEqual(len({call.args[1] for call in request.call_args_list[1:]}), 1)
        self.assertEqual(request.call_args_list[0].kwargs["timeout"], 30)

    @patch("ai.services.pangram_client.requests.request", side_effect=requests.ReadTimeout())
    def test_submission_timeout_does_not_send_the_solution_again(self, request):
        with self.assertRaises(PangramError) as error:
            check_text("source text")
        self.assertEqual(error.exception.status, 504)
        request.assert_called_once()

    @patch("ai.services.pangram_client.sleep")
    @patch("ai.services.pangram_client.monotonic", side_effect=[0, 0, 0, 1, 2, 2, 3, 3])
    @patch("ai.services.pangram_client.requests.request")
    def test_retries_stop_at_the_original_deadline(self, request, _monotonic, pause):
        request.side_effect = [_response({"task_id": "test-task"}), requests.ReadTimeout(), requests.ReadTimeout()]
        with self.assertRaises(PangramError) as error:
            check_text("source text", wait_seconds=3)
        self.assertEqual(error.exception.status, 504)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["POST", "GET", "GET"])
        self.assertEqual(pause.call_count, 2)
