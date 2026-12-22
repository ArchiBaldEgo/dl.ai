# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import json
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, override_settings

from ai.integrations import dl_api_client as dl
from ai.integrations.dl_api_client import (
    DLApiUnavailable,
    DLServerError,
    _body_snippet,
    _decode_response_json,
    _dl_request,
    _get_dl_base_url,
    _repair_cp866_via_cp1251,
    build_dl_file_name,
    dl_error_response,
    dl_failed_test_number_from_comment,
    ensure_course_session,
    fetch_course_nodes,
    fetch_deltas,
    fetch_node_tasks,
    fetch_node_tree,
    fetch_task_failed_solutions,
    fetch_task_solution,
    fetch_user_education,
    fetch_user_names,
    flatten_node_tree,
    get_failed_tests_from_dl,
    get_solution_result_from_dl,
    get_solutions_from_dl,
    get_test_data_from_dl,
    send_solution_to_dl,
)

from .helpers import _fake_response


class _FakeContentResponse:
    def __init__(self, content, status_code=200, json_error=False):
        self.content = content
        self.status_code = status_code
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return json.loads(self.content.decode("utf-8"))


class DLApiExtraHelpersTests(SimpleTestCase):
    def test_dl_error_response_with_extra(self):
        resp = dl_error_response(DLServerError("boom"), extra={"field": "x"})
        self.assertEqual(resp.status_code, 502)
        body = json.loads(resp.content)
        self.assertEqual(body["field"], "x")
        self.assertIn("error", body)

    def test_get_dl_base_url_without_netloc(self):
        with override_settings(EXTERNAL_AUTH_API_URL="not-a-url"):
            self.assertEqual(_get_dl_base_url(), "https://dl.gsu.by")

    def test_dl_request_passes_proxies_when_disabled(self):
        with patch.dict("os.environ", {"EXTERNAL_AUTH_DISABLE_PROXY": "true"}, clear=False):
            with patch.object(dl.requests, "request", return_value=_fake_response(200, {})) as req:
                _dl_request("GET", "/x")
        self.assertEqual(req.call_args.kwargs["proxies"], {"http": None, "https": None})

    def test_dl_request_wraps_network_error(self):
        with patch.object(dl.requests, "request", side_effect=requests.ConnectionError("down")):
            with self.assertRaises(DLApiUnavailable):
                _dl_request("GET", "/x")

    def test_body_snippet_content_property_error(self):
        class BadResponse:
            @property
            def content(self):
                raise RuntimeError("oops")

        self.assertEqual(_body_snippet(BadResponse()), "")

    def test_body_snippet_empty_and_truncated(self):
        self.assertEqual(_body_snippet(_FakeContentResponse(b"")), " (пустой ответ)")
        long = _FakeContentResponse(b"a" * 400)
        snippet = _body_snippet(long, limit=10)
        self.assertEqual(snippet, ": " + "a" * 10 + "…")

    def test_decode_response_handles_non_utf8_and_mojibake(self):
        class Resp:
            status_code = 200
            content = '{"error": "Привет"}'.encode("cp1251")

        data = _decode_response_json(Resp())
        self.assertEqual(data, {"error": "Привет"})

    def test_decode_response_non_json_raises_with_snippet(self):
        class Resp:
            status_code = 200
            content = b"<html>bad</html>"

        with self.assertRaises(DLServerError) as ctx:
            _decode_response_json(Resp())
        self.assertIn("html", str(ctx.exception))

    def test_repair_unmapped_char_kept(self):
        self.assertEqual(_repair_cp866_via_cp1251("abc"), "abc")

    def test_build_file_name_invalid_extension(self):
        self.assertIsNone(build_dl_file_name("solution", ""))
        self.assertIsNone(build_dl_file_name("solution", "!!"))
        self.assertIsNone(build_dl_file_name("   ", "py"))

    def test_build_file_name_extension_too_long(self):
        self.assertIsNone(build_dl_file_name("solution", "x" * 210))

    def test_build_file_name_reserved_name(self):
        name = build_dl_file_name("CON", "py")
        self.assertTrue(name.startswith("CON_file"))
        self.assertTrue(name.endswith(".py"))


class DLUserInfoExtraTests(SimpleTestCase):
    def test_fetch_user_names_empty_id(self):
        self.assertEqual(fetch_user_names(0), {"first_name": "", "last_name": ""})

    def test_fetch_user_names_unavailable(self):
        with patch.object(dl, "_dl_request", side_effect=DLApiUnavailable("x")):
            self.assertEqual(fetch_user_names(1)["first_name"], "")

    def test_fetch_user_names_bad_status_and_bad_json(self):
        with patch.object(dl, "_dl_request", return_value=_FakeContentResponse(b"{}", 500)):
            self.assertEqual(fetch_user_names(1), {"first_name": "", "last_name": ""})
        with patch.object(dl, "_dl_request", return_value=_FakeContentResponse(b"", 200, json_error=True)):
            self.assertEqual(fetch_user_names(1), {"first_name": "", "last_name": ""})

    def test_fetch_user_names_success_strips(self):
        resp = _FakeContentResponse(json.dumps({"firstName": " Иван ", "lastName": "Петров"}).encode())
        with patch.object(dl, "_dl_request", return_value=resp):
            self.assertEqual(fetch_user_names(5), {"first_name": "Иван", "last_name": "Петров"})

    def test_fetch_user_education_empty_id(self):
        self.assertEqual(fetch_user_education(0)["form"], "")

    def test_fetch_user_education_failures(self):
        with patch.object(dl, "_dl_request", side_effect=DLApiUnavailable("x")):
            self.assertEqual(fetch_user_education(1)["form"], "")
        with patch.object(dl, "_dl_request", return_value=_FakeContentResponse(b"{}", 404)):
            self.assertEqual(fetch_user_education(1)["form"], "")
        with patch.object(dl, "_dl_request", return_value=_FakeContentResponse(b"", 200, json_error=True)):
            self.assertEqual(fetch_user_education(1)["form"], "")

    def test_fetch_user_education_non_dict_education(self):
        resp = _FakeContentResponse(json.dumps({"education": "oops"}).encode())
        with patch.object(dl, "_dl_request", return_value=resp):
            self.assertEqual(fetch_user_education(1)["form"], "")

    def test_fetch_user_education_success(self):
        payload = {"education": {"form": 5, "schoolName": " Школа ", "missing": "x"}}
        resp = _FakeContentResponse(json.dumps(payload).encode())
        with patch.object(dl, "_dl_request", return_value=resp):
            result = fetch_user_education(1)
        self.assertEqual(result["form"], "5")
        self.assertEqual(result["schoolName"], "Школа")


class DLTasksAndSolutionsExtraTests(SimpleTestCase):
    def test_fetch_task_solution_success(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"code": "x"})) as req:
            result = fetch_task_solution("sid", 10, "py")
        self.assertEqual(result, {"code": "x"})
        self.assertEqual(req.call_args.kwargs["json"], {
            "sessionId": "sid", "taskId": 10, "fileExtension": "py",
        })

    def test_get_solution_result_success(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"isFinished": True})):
            self.assertEqual(get_solution_result_from_dl("sid", 3)["isFinished"], True)

    def test_send_solution_wraps_server_error_with_context(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(500, {"error": "boom"})):
            with self.assertRaises(DLServerError) as ctx:
                send_solution_to_dl("sid", 1, "print(1)", "py", course_id=2, file_name="sol")
        self.assertIn("nodeId=1", str(ctx.exception))
        self.assertIn("courseId=2", str(ctx.exception))

    def test_send_solution_success_with_delta(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"queueId": 9})) as req:
            result = send_solution_to_dl(
                "sid", 1, "code", "py", course_id=2, file_name="sol", delta=" 5 ",
            )
        self.assertEqual(result["queueId"], 9)
        payload = req.call_args.kwargs["json"]
        self.assertEqual(payload["delta"], "5")
        self.assertEqual(payload["fileName"], "sol.py")

    def test_fetch_deltas_bad_deltas_payload(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"deltas": "nope"})):
            self.assertEqual(fetch_deltas(), [])

    def test_fetch_deltas_skips_bad_items(self):
        payload = {"deltas": [
            "str",
            {"id": "bad", "name": "x"},
            {"id": 3, "name": "delta", "displayName": "D", "isWorking": True},
        ]}
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, payload)):
            result = fetch_deltas()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], 3)

    def test_ensure_course_session_zero_args(self):
        self.assertFalse(ensure_course_session("sid", 0, 0))

    def test_ensure_course_session_response_codes_and_exception(self):
        with patch.object(dl.requests, "get", return_value=MagicMock(status_code=200)) as get:
            self.assertTrue(ensure_course_session("sid", 1, 2))
        self.assertEqual(get.call_args.kwargs["cookies"], {"DLSID": "sid"})

        with patch.object(dl.requests, "get", return_value=MagicMock(status_code=302)):
            self.assertFalse(ensure_course_session("sid", 1, 2))

        with patch.object(dl.requests, "get", side_effect=RuntimeError("x")):
            self.assertFalse(ensure_course_session("sid", 1, 2))

    def test_ensure_course_session_passes_proxies(self):
        with patch.dict("os.environ", {"EXTERNAL_AUTH_DISABLE_PROXY": "1"}, clear=False):
            with patch.object(dl.requests, "get", return_value=MagicMock(status_code=200)) as get:
                self.assertTrue(ensure_course_session("sid", 1, 2))
        self.assertIn("proxies", get.call_args.kwargs)

    def test_fetch_task_failed_solutions_success_filters(self):
        payload = {"solutions": [{"a": 1}, "bad"]}
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, payload)) as req:
            result = fetch_task_failed_solutions("sid", 5, course_id=7)
        self.assertEqual(result, [{"a": 1}])
        self.assertEqual(req.call_args.kwargs["json"]["courseId"], 7)

    def test_fetch_task_failed_solutions_without_course_and_failure(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"solutions": "x"})) as req:
            self.assertEqual(fetch_task_failed_solutions("sid", 5), [])
        self.assertNotIn("courseId", req.call_args.kwargs["json"])

        with patch.object(dl, "_dl_request", side_effect=RuntimeError("x")):
            self.assertEqual(fetch_task_failed_solutions("sid", 5), [])

    def test_get_failed_tests_malformed(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tests": "x"})):
            self.assertEqual(get_failed_tests_from_dl("sid", 1), [])

    def test_get_test_data_non_dict_and_exception(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, [1, 2])):
            self.assertEqual(get_test_data_from_dl("sid", 1, 2), {})
        with patch.object(dl, "_dl_request", side_effect=RuntimeError("x")):
            self.assertEqual(get_test_data_from_dl("sid", 1, 2), {})

    def test_get_test_data_success_normalizes(self):
        payload = {"input": "1\r\n2", "expectedOutput": "3\r\n4"}
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, payload)):
            result = get_test_data_from_dl("sid", 1, 2)
        self.assertEqual(result, {"input": "1\n2", "expected_output": "3\n4"})

    def test_failed_test_number_from_list(self):
        self.assertEqual(dl_failed_test_number_from_comment("Не пройдены тесты: 12, 3-5"), 12)
        self.assertEqual(dl_failed_test_number_from_comment("ничего"), 0)

    def test_get_solutions_with_dates(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"solutions": []})) as req:
            get_solutions_from_dl(
                "sid", 1, 2, extension="py",
                start_date="2026-01-01", end_date="2026-01-02", timeout=5,
            )
        payload = req.call_args.kwargs["json"]
        self.assertEqual(payload["startDate"], "2026-01-01")
        self.assertEqual(payload["endDate"], "2026-01-02")
        self.assertEqual(payload["extension"], "py")
        self.assertEqual(req.call_args.kwargs["timeout"], 5)

    def test_fetch_course_nodes_node_tasks_node_tree(self):
        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tasksRootId": 1})):
            self.assertEqual(fetch_course_nodes("sid", 4)["tasksRootId"], 1)

        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tasks": []})) as req:
            fetch_node_tasks("sid", 2, course_id=3)
        self.assertEqual(req.call_args.kwargs["json"]["courseId"], 3)

        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tasks": []})) as req:
            fetch_node_tasks("sid", 2)
        self.assertNotIn("courseId", req.call_args.kwargs["json"])

        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tree": []})) as req:
            fetch_node_tree("sid", 2, course_id=3)
        self.assertEqual(req.call_args.kwargs["json"]["courseId"], 3)

        with patch.object(dl, "_dl_request", return_value=_fake_response(200, {"tree": []})) as req:
            fetch_node_tree("sid", 2)
        self.assertNotIn("courseId", req.call_args.kwargs["json"])

    def test_flatten_node_tree_variants(self):
        tree = [
            {"nodeId": 1, "name": "Folder", "isFolder": True, "children": [
                {"nodeId": 2, "name": "Task"},
                "bad",
            ]},
            {"nodeId": 3, "name": "Top"},
        ]
        self.assertEqual(
            flatten_node_tree({"tree": tree}),
            [{"nodeId": 2, "name": "Task"}, {"nodeId": 3, "name": "Top"}],
        )
        self.assertEqual(flatten_node_tree([]), [])
        self.assertEqual(flatten_node_tree("oops"), [])
