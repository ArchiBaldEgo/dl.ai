# Дополнительные тесты непокрытых ветвей ai/api/check_ai.py.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import json
from datetime import datetime, timezone as dt_timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from django.core.exceptions import (
    RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent,
)
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http.multipartparser import MultiPartParserError
from django.test import (
    Client, RequestFactory, SimpleTestCase, TestCase, override_settings,
)
from django.urls import reverse
from django.utils import timezone

from ai.api import check_ai
from ai.models import AICheckBatch, AICheckBatchFile, AIRequestLog
from ai.services.check_ai_archive import ArchiveReaderUnavailable, InvalidCheckArchive
from ai.services.similar_check import SIMILAR_WINDOW_MINUTES

Status = AICheckBatchFile.Status


def _json(response):
    return json.loads(response.content)


def _zip(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content in files:
            archive.writestr(path, content)
    return SimpleUploadedFile("solutions.zip", buffer.getvalue())


class _FakeFormErrors:
    def __init__(self, data):
        self._data = data

    def get_json_data(self):
        return self._data


class _FakeForm:
    def __init__(self, data):
        self.errors = _FakeFormErrors(data)


class CheckAiApiHelpersExtraTests(SimpleTestCase):
    def test_positive_int(self):
        self.assertEqual(check_ai._positive_int("42"), 42)
        self.assertEqual(check_ai._positive_int(7), 7)
        self.assertEqual(check_ai._positive_int(3.9), 3)
        for value in (None, "", "abc", 0, "-5", "0"):
            self.assertIsNone(check_ai._positive_int(value), value)

    def test_submitted_at_variants(self):
        self.assertIsNone(check_ai._submitted_at(None))
        self.assertIsNone(check_ai._submitted_at(""))
        with self.assertRaisesMessage(ValueError, "Некорректное submitted_at."):
            check_ai._submitted_at(True)
        seconds = datetime.fromtimestamp(1700000000, tz=dt_timezone.utc)
        self.assertEqual(check_ai._submitted_at(1700000000), seconds)
        self.assertEqual(check_ai._submitted_at(1700000000000), seconds)
        self.assertEqual(check_ai._submitted_at(" 1700000000 "), seconds)
        self.assertEqual(
            check_ai._submitted_at("2024-01-02T03:04:05Z"),
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc),
        )
        offset = check_ai._submitted_at("2024-01-02T03:04:05+03:00")
        self.assertEqual(offset.utcoffset().total_seconds(), 3 * 3600)
        naive = check_ai._submitted_at("2024-01-02T03:04:05")
        self.assertEqual(naive.tzinfo, dt_timezone.utc)
        with self.assertRaisesMessage(ValueError, "Некорректное submitted_at."):
            check_ai._submitted_at("not-a-date")

    def test_similar_context_variants(self):
        self.assertIsNone(check_ai._similar_context({
            "task_node_id": None, "user_id": "", "submitted_at": None,
        }))
        self.assertIsNone(check_ai._similar_context({
            "task_node_id": "abc", "user_id": "  ", "submitted_at": "",
        }))
        context = check_ai._similar_context({
            "task_node_id": "42", "user_id": "u" * 150,
        })
        self.assertEqual(context, {
            "task_node_id": 42, "user_id": "u" * 100,
            "submitted_at": None,
            "window_minutes": SIMILAR_WINDOW_MINUTES,
        })
        context = check_ai._similar_context({
            "user_id": 123, "submitted_at": 1700000000, "window_minutes": 30,
        })
        self.assertEqual(context["user_id"], "123")
        self.assertEqual(context["submitted_at"],
                         datetime.fromtimestamp(1700000000, tz=dt_timezone.utc))
        self.assertEqual(context["window_minutes"], 30)
        context = check_ai._similar_context({
            "user_id": 1, "window_minutes": 99999,
        })
        self.assertEqual(context["window_minutes"], 24 * 60)
        self.assertEqual(
            check_ai._similar_context({"user_id": 1, "window_minutes": 0})[
                "window_minutes"
            ],
            SIMILAR_WINDOW_MINUTES,
        )
        with self.assertRaisesMessage(ValueError, "Некорректное submitted_at."):
            check_ai._similar_context({"user_id": 1, "submitted_at": True})

    def test_form_error_status_and_payload(self):
        response = check_ai._form_error("77", _FakeForm({
            "text": [{"code": "required", "message": "bad"}],
        }))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_json(response), {
            "solution_id": "77",
            "errors": {"text": [{"code": "required", "message": "bad"}]},
        })

        errors = {
            "text": [{"code": "required", "message": "bad"}],
            "__all__": [
                {"code": "input_too_large", "message": "Слишком большой текст."},
            ],
        }
        response = check_ai._form_error("77", _FakeForm(errors))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(_json(response), {
            "solution_id": "77", "errors": errors,
            "error": "Слишком большой текст.",
        })

    def test_solution_id_variants(self):
        for bad in (None, True, 1.5, [], {}):
            solution_id, response = check_ai._solution_id({"solution_id": bad})
            self.assertIsNone(solution_id, bad)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(_json(response)["error"], "Укажите solution_id из DL.")
        for bad in ("", "   ", "x" * 101, "12\n34"):
            solution_id, response = check_ai._solution_id({"solution_id": bad})
            self.assertIsNone(solution_id, bad)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(_json(response)["error"], "Некорректный solution_id.")
        self.assertEqual(check_ai._solution_id({"solution_id": 765}), ("765", None))
        self.assertEqual(check_ai._solution_id({"solution_id": " 765 "}), ("765", None))
        self.assertEqual(check_ai._solution_id({"solution_id": "x" * 100}),
                         ("x" * 100, None))

    def test_solution_payload_json_errors_and_size_limit(self):
        factory = RequestFactory()
        request = factory.post(
            "/api/", data="not-json", content_type="application/json",
        )
        data, files, response = check_ai._solution_payload(request)
        self.assertIsNone(data)
        self.assertIsNone(files)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_json(response)["error"], "Не удалось прочитать JSON.")

        request = factory.post(
            "/api/", data=json.dumps([1, 2]), content_type="application/json",
        )
        _, _, response = check_ai._solution_payload(request, require_text=False)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_json(response)["error"],
                         "Передайте текст решения в поле text.")

        request = factory.post(
            "/api/", data=json.dumps({"solution_id": "1"}),
            content_type="application/json",
        )
        _, _, response = check_ai._solution_payload(request)
        self.assertEqual(response.status_code, 400)

        request = factory.post(
            "/api/", data=json.dumps({"solution_id": "1"}),
            content_type="application/json",
        )
        data, files, response = check_ai._solution_payload(
            request, require_text=False,
        )
        self.assertIsNone(response)
        self.assertIsNone(files)
        self.assertEqual(data["solution_id"], "1")

        request = factory.post(
            "/api/", data=json.dumps({"text": "long enough"}),
            content_type="application/json",
        )
        with patch.object(check_ai, "_MAX_SINGLE_JSON_BODY_BYTES", 5):
            with self.assertRaises(RequestDataTooBig):
                check_ai._solution_payload(request)

    def test_solution_payload_multipart_and_content_type(self):
        factory = RequestFactory()
        f1 = SimpleUploadedFile("a.cpp", b"int a;")
        f2 = SimpleUploadedFile("b.cpp", b"int b;")
        request = factory.post("/api/", {"solution_id": "1"})
        data, files, response = check_ai._solution_payload(request)
        self.assertIsNone(response)
        self.assertEqual(data["solution_id"], "1")
        self.assertFalse(files)

        request = factory.post("/api/", {"file": f1})
        data, files, response = check_ai._solution_payload(request)
        self.assertIsNone(response)
        self.assertEqual(list(files), ["file"])
        self.assertEqual(files["file"].read(), b"int a;")

        request = factory.post("/api/", {"file": [f1, f2]})
        _, _, response = check_ai._solution_payload(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_json(response)["error"],
                         "Передайте только один файл решения.")

        request = factory.post("/api/", {"other": f1})
        _, _, response = check_ai._solution_payload(request)
        self.assertEqual(response.status_code, 400)

        request = factory.post("/api/", data="plain", content_type="text/plain")
        _, _, response = check_ai._solution_payload(request)
        self.assertEqual(response.status_code, 415)
        self.assertEqual(_json(response)["error"],
                         "Используйте JSON или multipart/form-data.")

    def test_apply_batch_context_branches(self):
        def item(path, status=Status.QUEUED):
            return SimpleNamespace(relative_path=path, status=status, result={})

        self.assertIsNone(check_ai._apply_batch_context([item("a.cpp")], None))
        items = [item("a.cpp")]
        with self.assertRaises(ValueError):
            check_ai._apply_batch_context(items, "not-json")
        with self.assertRaisesMessage(
            ValueError, "file_context должен содержать контекст каждого файла архива.",
        ):
            check_ai._apply_batch_context(items, json.dumps({"b.cpp": {"user_id": 1}}))
        with self.assertRaisesMessage(
            ValueError, "file_context должен содержать контекст каждого файла архива.",
        ):
            check_ai._apply_batch_context(items, json.dumps([{"a.cpp": {}}]))
        with self.assertRaisesMessage(ValueError, "Некорректный контекст файла."):
            check_ai._apply_batch_context(
                items, json.dumps({"a.cpp": "not-a-dict"}),
            )
        with self.assertRaisesMessage(
            ValueError, "В контексте файла нет задания, автора или времени сдачи.",
        ):
            check_ai._apply_batch_context(
                items, json.dumps({"a.cpp": {"unrelated": 1}}),
            )

        queued = item("a.cpp")
        not_queued = item("b.cpp", Status.ERROR)
        raw = json.dumps({
            "a.cpp": {
                "user_id": "u", "task_node_id": "42",
                "submitted_at": 1700000000, "window_minutes": 30,
            },
            "b.cpp": {"user_id": "v"},
        })
        check_ai._apply_batch_context([queued, not_queued], raw)
        self.assertEqual(queued.result["_dl_context"], {
            "task_node_id": 42, "user_id": "u",
            "submitted_at": datetime.fromtimestamp(
                1700000000, tz=dt_timezone.utc).isoformat(),
            "window_minutes": 30,
        })
        self.assertNotIn("_dl_context", not_queued.result)

        no_time = item("c.cpp")
        check_ai._apply_batch_context(
            [no_time], json.dumps({"c.cpp": {"user_id": "w"}}),
        )
        self.assertIsNone(no_time.result["_dl_context"]["submitted_at"])

    @override_settings(DL_CHECK_AI_TOKEN="tok")
    def test_dl_api_auth_and_request_errors(self):
        factory = RequestFactory()

        @check_ai._dl_api
        def ok_view(request, value=0):
            return check_ai.JsonResponse({"value": value})

        with override_settings(DL_CHECK_AI_TOKEN=""):
            response = ok_view(factory.post("/"))
        self.assertEqual(response.status_code, 503)

        response = ok_view(factory.post("/"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")

        for header in ("Basic tok", "Bearer wrong", "Bearer"):
            request = factory.post("/", HTTP_AUTHORIZATION=header)
            self.assertEqual(ok_view(request).status_code, 401, header)

        request = factory.post("/", HTTP_AUTHORIZATION="bearer tok")
        response = ok_view(request, value=5)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_json(response), {"value": 5})

        def raising_view(request, exc):
            raise exc()

        for exc, status in (
            (RequestDataTooBig, 413),
            (MultiPartParserError, 400),
            (TooManyFieldsSent, 400),
            (TooManyFilesSent, 400),
        ):
            response = check_ai._dl_api(raising_view)(
                factory.post("/", HTTP_AUTHORIZATION="Bearer tok"), exc,
            )
            self.assertEqual(response.status_code, status, exc)


@override_settings(DL_CHECK_AI_TOKEN="test-dl-check-ai")
class CheckAiApiEndpointsExtraTests(TestCase):
    def setUp(self):
        AICheckBatch.objects.all().delete()
        AIRequestLog.objects.all().delete()
        self.client = Client(enforce_csrf_checks=True)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer test-dl-check-ai"}

    def _single_batch(self, source_text="", kind=AICheckBatch.Kind.SINGLE):
        batch = AICheckBatch.objects.create(
            kind=kind, checker_name="DL", api_id=uuid4(), name="test",
        )
        if source_text is not None:
            batch.files.create(
                relative_path="main.cpp", source_text=source_text,
                checked_at=timezone.now(), status=Status.DONE,
            )
        return batch

    def test_stored_solution_text_branches(self):
        self.assertIsNone(check_ai._stored_solution_text(999999))
        batch_kind = self._single_batch("code", kind=AICheckBatch.Kind.BATCH)
        self.assertIsNone(check_ai._stored_solution_text(batch_kind.pk))
        no_files = self._single_batch(source_text=None)
        self.assertIsNone(check_ai._stored_solution_text(no_files.pk))
        blank = self._single_batch("   ")
        self.assertIsNone(check_ai._stored_solution_text(blank.pk))
        valid = self._single_batch(" int main(){} \n")
        self.assertEqual(check_ai._stored_solution_text(valid.pk),
                         " int main(){} \n")

    def test_single_check_validation_errors_and_run_error(self):
        url = reverse("dl_check_ai_single")
        response = self.client.post(
            url, data="not-json", content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Не удалось прочитать JSON.")

        response = self.client.post(
            url, json.dumps({"solution_id": "1"}),
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"],
                         "Передайте текст решения в поле text.")

        response = self.client.post(
            url, {"text": "hello"}, content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Укажите solution_id из DL.")

        response = self.client.post(
            url, {"solution_id": " ", "text": "hello"},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Некорректный solution_id.")

        response = self.client.post(
            url, {"solution_id": "1", "text": ""},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("__all__", response.json()["errors"])

        response = self.client.post(
            url, {"solution_id": "1", "text": "hello", "submitted_at": True},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Некорректное submitted_at.")

        with patch("ai.api.check_ai.run_single_check",
                   return_value=(Mock(pk=9), None, "Pangram недоступен", 503)):
            response = self.client.post(
                url, {"solution_id": "2", "text": "int main(){}"},
                content_type="application/json", **self.auth,
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {
            "solution_id": "2", "check_id": 9, "error": "Pangram недоступен",
        })

    def test_similar_check_error_branches(self):
        url = reverse("dl_check_ai_similar")
        response = self.client.post(
            url, data="not-json", content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            url, {"solution_id": True, "text": "x"},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Укажите solution_id из DL.")

        response = self.client.post(
            url, {"solution_id": "1", "check_id": 0},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Некорректный check_id.")

        batch_kind = self._single_batch("code", kind=AICheckBatch.Kind.BATCH)
        response = self.client.post(
            url, {"solution_id": "1", "check_id": batch_kind.pk,
                  "task_node_id": 42},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "Проверка не найдена.")

        blank = self._single_batch("   ")
        response = self.client.post(
            url, {"solution_id": "1", "check_id": blank.pk, "task_node_id": 42},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 404)

        stored = self._single_batch("int main(){}")
        response = self.client.post(
            url, {"solution_id": "1", "check_id": stored.pk},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("task_node_id", response.json()["error"])

        response = self.client.post(
            url, {"solution_id": "1", "text": ""},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("errors", response.json())

        response = self.client.post(
            url, {"solution_id": "1", "text": "hello",
                  "submitted_at": True},
            content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Некорректное submitted_at.")

    def test_similar_check_no_matches_and_default_window(self):
        url = reverse("dl_check_ai_similar")
        with patch("ai.api.check_ai.find_matches", return_value=[]) as find:
            response = self.client.post(
                url, {
                    "solution_id": "1", "text": "int main(){}",
                    "task_node_id": 42,
                },
                content_type="application/json", **self.auth,
            )
        find.assert_called_once()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["similar_confirmed"])
        self.assertEqual(body["matches"], [])
        self.assertEqual(body["window_minutes"], SIMILAR_WINDOW_MINUTES)
        self.assertTrue(body["checked_at"])

    def test_submit_batch_form_archive_and_reader_errors(self):
        url = reverse("dl_check_ai_batch")

        response = self.client.post(
            url, data=json.dumps({}), content_type="application/json", **self.auth,
        )
        self.assertEqual(response.status_code, 415)
        self.assertIn("multipart/form-data", response.json()["error"])

        response = self.client.post(
            url, {"request_id": "not-a-uuid"}, **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]
        self.assertIn("request_id", errors)
        self.assertNotIn("submission_id", errors)

        response = self.client.post(
            url, {"request_id": str(uuid4())}, **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"],
                         "Передайте ровно один архив в поле archive.")

        response = self.client.post(url, {
            "archive": _zip([("main.cpp", b"int main(){}")]),
            "extra": SimpleUploadedFile("extra.txt", b"x"),
        }, **self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"],
                         "Передайте ровно один архив в поле archive.")

        with patch.object(check_ai, "MAX_BATCH_MIB", 0):
            response = self.client.post(url, {
                "archive": _zip([("main.cpp", b"int main(){}")]),
            }, **self.auth)
        self.assertEqual(response.status_code, 413)
        self.assertIn("0 МиБ", response.json()["error"])

        for exc, status in (
            (InvalidCheckArchive("bad archive"), 400),
            (ArchiveReaderUnavailable("no reader"), 503),
        ):
            with patch.object(check_ai, "batch_items_from_archive",
                              side_effect=exc):
                response = self.client.post(url, {
                    "archive": _zip([("main.cpp", b"int main(){}")]),
                }, **self.auth)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()["error"], str(exc))

        with patch.object(check_ai, "batch_items_from_archive",
                          return_value=([], 1)):
            response = self.client.post(url, {
                "archive": _zip([("main.cpp", b"int main(){}")]),
            }, **self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"],
                         "В архиве нет файлов решений.")

        response = self.client.post(url, {
            "archive": _zip([("main.cpp", b"int main(){}")]),
            "file_context": "not-json",
        }, **self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Некорректный file_context", response.json()["error"])

    def test_submit_batch_existing_request_id_returns_accepted(self):
        request_id = uuid4()
        existing = AICheckBatch.objects.create(
            api_id=request_id, checker_name="DL", name="existing",
        )
        response = self.client.post(
            reverse("dl_check_ai_batch"), {"request_id": str(request_id)},
            **self.auth,
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers["Retry-After"], "3")
        self.assertEqual(response.headers["Location"],
                         reverse("dl_check_ai_batch_status", args=[existing.api_id]))
        self.assertEqual(response.json()["batch_id"], str(request_id))

    def test_batch_status_and_results_processing_and_not_found(self):
        missing_id = uuid4()
        for name, url in (
            ("status", reverse("dl_check_ai_batch_status", args=[missing_id])),
            ("results", reverse("dl_check_ai_batch_results", args=[missing_id])),
        ):
            response = self.client.get(url, **self.auth)
            self.assertEqual(response.status_code, 404, name)
            self.assertEqual(response.json()["error"], "Пакет DL не найден.")

        batch = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        batch.files.create(
            relative_path="main.cpp", status=Status.QUEUED,
            source_text="int main(){}",
        )
        status_response = self.client.get(
            reverse("dl_check_ai_batch_status", args=[batch.api_id]),
            **self.auth,
        )
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(status_response.json()["status"], "processing")
        self.assertEqual(status_response.json()["total"], 1)
        self.assertEqual(status_response.json()["finished"], 0)

        results_response = self.client.get(
            reverse("dl_check_ai_batch_results", args=[batch.api_id]),
            **self.auth,
        )
        self.assertEqual(results_response.status_code, 409)
        self.assertEqual(results_response.headers["Retry-After"], "3")
        self.assertEqual(results_response.json()["error"],
                         "Пакет ещё проверяется.")
        self.assertEqual(results_response.json()["status"], "processing")

        empty = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        state = check_ai._batch_state(empty)
        self.assertEqual(state["status"], "done")
        self.assertEqual((state["total"], state["finished"], state["failed"]),
                         (0, 0, 0))

    def test_batch_details_branches(self):
        now = timezone.now()
        batch = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        batch.files.create(
            relative_path="a_error.cpp", status=Status.ERROR, error="boom",
            checked_at=now, result={"ignored": 1},
        )
        batch.files.create(
            relative_path="b_error_empty.cpp", status=Status.ERROR, error="",
            checked_at=now,
        )
        batch.files.create(
            relative_path="c_running.cpp", status=Status.RUNNING,
            checked_at=now, error="", result={"ai_percent": 1},
        )
        batch.files.create(
            relative_path="d_done.cpp", status=Status.DONE, checked_at=now,
            result={
                "ai_percent": 10.0, "short_input": False,
                "similar_confirmed": True, "similar_percent": 99.0,
                "similar_kind": "copy", "similar_author": "A",
                "similar_sent_at": "t", "similar_delta_seconds": -5,
                "human_percent": 90.0, "ai_assisted_percent": 1.0,
            },
        )
        url = reverse("dl_check_ai_batch_results", args=[batch.api_id])
        response = self.client.get(url, {"format": "details"}, **self.auth)
        self.assertEqual(response.status_code, 200)
        files = response.json()["files"]
        self.assertEqual([f["path"] for f in files], [
            "a_error.cpp", "b_error_empty.cpp", "c_running.cpp", "d_done.cpp",
        ])
        self.assertEqual(files[0]["error"], "boom")
        self.assertIsNone(files[0]["result"])
        self.assertEqual(files[1]["error"], "Не удалось проверить файл.")
        self.assertIsNone(files[1]["result"])
        self.assertIsNone(files[2]["error"])
        self.assertIsNone(files[2]["result"])
        self.assertIsNone(files[3]["error"])
        self.assertEqual(files[3]["result"], {
            "ai_percent": 10.0, "short_input": False,
            "similar_confirmed": True, "similar_percent": 99.0,
            "similar_kind": "copy", "similar_author": "A",
            "similar_sent_at": "t", "similar_delta_seconds": -5,
        })
        self.assertNotIn("human_percent", files[3]["result"])
        self.assertNotIn("ai_assisted_percent", files[3]["result"])

    def test_results_json_variants(self):
        batch = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        batch.files.create(
            relative_path="a/solution (UID=123, QID=456).CPP",
            status=Status.DONE, checked_at=timezone.now(),
            result={"ai_percent": 20.0, "short_input": False,
                    "similar_confirmed": False},
        )
        batch.files.create(
            relative_path="b/plain.cpp", status=Status.ERROR,
            checked_at=timezone.now(),
        )
        batch.files.create(
            relative_path="c/sol (uid=1,qid=2).cpp", status=Status.DONE,
            checked_at=timezone.now(),
            result={"short_input": True, "similar_confirmed": False,
                    "ai_percent": 90.0},
        )
        batch.files.create(
            relative_path="d/sol (uid=1,qid=2).cpp", status=Status.DONE,
            checked_at=timezone.now(),
            result={"short_input": True, "similar_confirmed": True},
        )
        response = check_ai._results_json(batch)
        self.assertEqual(json.loads(response.content), [
            {"id": "uid=123,qid=456", "status": "done",
             "percent_ai": 20.0, "similar_confirmed": False},
            {"id": "b", "status": "error", "percent_ai": None,
             "similar_confirmed": False},
            {"id": "c/sol (uid=1,qid=2).cpp",
             "status": "insufficient_data", "percent_ai": 90.0,
             "similar_confirmed": False},
            {"id": "d/sol (uid=1,qid=2).cpp", "status": "done",
             "percent_ai": None, "similar_confirmed": True},
        ])

    def test_result_archive_contents_and_filenames(self):
        now = timezone.now()
        batch = AICheckBatch.objects.create(api_id=uuid4(), checker_name="DL")
        done = batch.files.create(
            relative_path="dir/solution (uid=1,qid=77).cpp",
            status=Status.DONE, checked_at=now,
            source_text="secret source", result={"ai_percent": 50.0},
            error="", duration_seconds=1.5,
        )
        error = batch.files.create(
            relative_path="other.cpp", status=Status.ERROR, checked_at=now,
            source_text="ignored", error="bad file", duration_seconds=None,
        )
        state = check_ai._batch_state(batch)
        response = check_ai._result_archive(batch, state)
        self.assertIn('filename="check-ai-task-77.zip"',
                      response.headers["Content-Disposition"])
        payload = b"".join(response.streaming_content)
        with ZipFile(BytesIO(payload)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["batch_id"], str(batch.api_id))
            self.assertEqual(manifest["total"], 2)
            self.assertEqual(len(manifest["files"]), 2)
            done_json = json.loads(archive.read(f"results/{done.pk}.json"))
            self.assertEqual(done_json["result"], {"ai_percent": 50.0})
            self.assertIsNone(done_json["error"])
            self.assertEqual(done_json["duration_seconds"], 1.5)
            self.assertNotIn("source_text", done_json)
            error_json = json.loads(archive.read(f"results/{error.pk}.json"))
            self.assertIsNone(error_json["result"])
            self.assertEqual(error_json["error"], "bad file")
            self.assertIsNone(error_json["duration_seconds"])

        batch.files.all().delete()
        batch.files.create(
            relative_path="a (uid=1,qid=2).cpp", status=Status.DONE,
            checked_at=now, result={},
        )
        batch.files.create(
            relative_path="b (uid=1,qid=3).cpp", status=Status.DONE,
            checked_at=now, result={},
        )
        response = check_ai._result_archive(batch, check_ai._batch_state(batch))
        self.assertIn(f'filename="check-ai-{batch.api_id}.zip"',
                      response.headers["Content-Disposition"])
        list(response.streaming_content)

        batch.files.all().delete()
        batch.files.create(
            relative_path="plain/main.cpp", status=Status.DONE,
            checked_at=now, result={},
        )
        response = check_ai._result_archive(batch, check_ai._batch_state(batch))
        self.assertIn(f'filename="check-ai-{batch.api_id}.zip"',
                      response.headers["Content-Disposition"])
        list(response.streaming_content)
