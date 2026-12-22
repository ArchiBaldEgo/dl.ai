# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import SimpleTestCase, RequestFactory, TestCase, TransactionTestCase
from pathlib import Path
import json
import time
import uuid
from django.utils import timezone
from unittest.mock import MagicMock, patch
from ai.models import AIRequestLog, ProgrammingLanguage, Task, TaskSolution, Topic
from ai.integrations.dl_api_client import _decode_response_json

from .helpers import (
    _AdminViewRequestMixin,
    _fake_response,
)


class DLApiClientEncodingTests(SimpleTestCase):
    """Unit tests for DL API response decoding and mojibake repair."""

    def _decode(self, text: str, encoding: str = "utf-8") -> dict:
        class FakeResponse:
            content = text.encode(encoding)

        return _decode_response_json(FakeResponse())

    def test_repairs_cp866_bytes_presented_as_cp1251(self):
        garbled = (
            "XXVII Љ®¬­¤­л© зҐ¬ЇЁ®­­в иЄ®«м­­ЁЄ®ў "
            "‘­Єв-ЏҐўҐаЎгаЈ Ї® Їа®Ја¬¬Ёа®ў­Ё®"
        )
        payload = json.dumps({"statement": garbled}, ensure_ascii=False)
        result = self._decode(payload)
        repaired = result["statement"]

        self.assertNotEqual(repaired, garbled)
        cyrillic = sum(1 for c in repaired if "Ѐ" <= c <= "ӿ")
        self.assertGreater(cyrillic, 30)
        self.assertIn("XXVII", repaired)
        self.assertTrue(repaired.startswith("XXVII "))

    def test_does_not_corrupt_valid_utf8_cyrillic(self):
        normal = (
            "XXVII Командный чемпионат школьников "
            "Санкт-Петербург по программированию"
        )
        payload = json.dumps({"statement": normal}, ensure_ascii=False)
        result = self._decode(payload)
        self.assertEqual(result["statement"], normal)

    def test_leaves_ascii_text_unchanged(self):
        payload = json.dumps({"statement": "Hello, world!"}, ensure_ascii=False)
        result = self._decode(payload)
        self.assertEqual(result["statement"], "Hello, world!")

    def test_preserves_utf8_nbsp_spaces_in_english_statement(self):
        """English statements that use non-breaking spaces (U+00A0) for spacing
        must not be turned into the '┬а' mojibake.

        nbsp is UTF-8 bytes [0xC2, 0xA0]; the cp1251 candidate decodes those as
        Cyrillic В + nbsp and used to win scoring (В gets the +2 Cyrillic
        bonus), after which the CP866 repair converted В+nbsp into '┬а'.
        """
        statement = "International\xa0Olympiad\xa0in\xa0Informatics"
        payload = json.dumps({"statement": statement}, ensure_ascii=False)
        result = self._decode(payload)
        self.assertNotIn("┬а", result["statement"])
        self.assertNotIn("В\xa0", result["statement"])
        self.assertIn("International", result["statement"])
        self.assertIn("Olympiad", result["statement"])

    def test_repairs_mixed_cp866_payload_with_replacement_chars(self):
        """A payload with U+FFFD mixed with cp1251 codepoints must not crash.

        Some PDF-derived responses contain Unicode replacement characters
        alongside the CP866-via-cp1251 mojibake. The repair must drop the
        replacement chars and still recover readable Cyrillic.
        """
        # "Привет мир!" as CP866 bytes interpreted as cp1251 codepoints,
        # plus a trailing U+FFFD.
        garbled = "ЏаЁўҐв ¬Ёа!" + chr(0xFFFD)
        payload = json.dumps({"statement": garbled}, ensure_ascii=False)
        result = self._decode(payload)
        # The result should contain Cyrillic and no replacement characters.
        self.assertNotIn(chr(0xFFFD), result["statement"])
        self.assertIn("Привет", result["statement"])
        self.assertIn("мир", result["statement"])

    def test_repairs_real_curl_captured_payload(self):
        """The captured /restapi/get-task-info payload decodes correctly."""
        curl_path = Path(__file__).resolve().parent.parent.parent / "curl.txt"
        if not curl_path.exists():
            self.skipTest("curl.txt fixture not found")

        raw = curl_path.read_bytes()
        # The first line of the file is the JSON response.
        json_bytes = raw.split(b"\n")[0]

        class FakeResponse:
            content = json_bytes

        result = _decode_response_json(FakeResponse())
        self.assertEqual(result["taskId"], 221905)
        self.assertEqual(result["name"], "Прибытие короля")
        self.assertIn(
            "XXVII Командный чемпионат школьников Санкт-Петербурга",
            result["statement"],
        )
        # The statement is long and should contain plenty of Cyrillic.
        cyrillic = sum(1 for c in result["statement"] if "Ѐ" <= c <= "ӿ")
        self.assertGreater(cyrillic, 1000)

    def test_non_json_response_error_includes_status_and_snippet(self):
        """When DL returns a 2xx with a non-JSON body (HTML error page, empty
        body, login redirect, …), the error must carry the HTTP status and a
        body snippet so the operator can diagnose it — not a bare «некорректный
        JSON»."""
        from ai.integrations.dl_api_client import DLServerError, _decode_response_json

        class FakeResponse:
            status_code = 200
            content = b"<!DOCTYPE html><html><body>413 Request Entity Too Large</body></html>"

        with self.assertRaises(DLServerError) as cm:
            _decode_response_json(FakeResponse())
        msg = str(cm.exception)
        self.assertIn("код 200", msg)
        self.assertIn("413 Request Entity Too Large", msg)

    def test_non_json_empty_response_error_notes_empty_body(self):
        from ai.integrations.dl_api_client import DLServerError, _decode_response_json

        class FakeResponse:
            status_code = 200
            content = b""

        with self.assertRaises(DLServerError) as cm:
            _decode_response_json(FakeResponse())
        self.assertIn("пустой ответ", str(cm.exception))

    def test_raise_for_status_handles_generic_4xx_with_body(self):
        """Unmapped 4xx (400/405/413/422) must raise a typed error with the body
        snippet instead of falling through to JSON parsing of an HTML page."""
        from ai.integrations.dl_api_client import _raise_for_status, DLServerError

        class FakeResponse:
            status_code = 413
            content = b"<html>nginx 413 Too Large</html>"

        with self.assertRaises(DLServerError) as cm:
            _raise_for_status(FakeResponse())
        msg = str(cm.exception)
        self.assertIn("413", msg)
        self.assertIn("nginx 413 Too Large", msg)

    def test_raise_for_status_still_maps_known_statuses(self):
        from ai.integrations.dl_api_client import (
            _raise_for_status,
            DLUnauthorizedError,
            DLForbiddenError,
            DLTaskNotFoundError,
            DLServerError,
        )

        class R:
            def __init__(self, code, body=b""):
                self.status_code = code
                self.content = body

        self.assertRaises(DLUnauthorizedError, _raise_for_status, R(401))
        self.assertRaises(DLForbiddenError, _raise_for_status, R(403))
        self.assertRaises(DLTaskNotFoundError, _raise_for_status, R(404))
        self.assertRaises(DLServerError, _raise_for_status, R(500))
        # 200 — no raise.
        _raise_for_status(R(200))

class DLApiClientErrorLoggingTests(SimpleTestCase):
    """dl_error_response отдаёт наружу обезличенный JSON ("Server error"),
    а причина (код DL и сниппет тела) раньше терялась — диагностика апстрима
    сводилась к голому «Bad Gateway». Теперь причина пишется в лог
    (кроме штатных 401/403 — протухшая пользовательская сессия)."""

    def test_error_response_logs_cause(self):
        import logging as _logging
        from ai.integrations.dl_api_client import DLServerError, dl_error_response
        exc = DLServerError("DL API вернул ошибку (код 400)Bad Request")
        with self.assertLogs("ai.integrations.dl_api_client", level=_logging.WARNING) as captured:
            response = dl_error_response(exc)
        self.assertEqual(response.status_code, 502)
        joined = "\n".join(captured.output)
        self.assertIn("HTTP 502", joined)
        self.assertIn("код 400", joined)

    def test_auth_errors_not_logged_as_warnings(self):
        from ai.integrations.dl_api_client import DLUnauthorizedError, dl_error_response
        with self.assertNoLogs("ai.integrations.dl_api_client", level="WARNING"):
            dl_error_response(DLUnauthorizedError())

    def test_consumer_resolves_course_id_from_session(self):
        """Консьюмер берёт courseID из user_info WS-аутентификации, а при её
        отсутствии — из кеша external_user_info в Django-сессии (scope)."""
        from ai.consumers import MyConsumer
        consumer = MyConsumer()
        consumer.scope = {}
        consumer.user_info = {"courseID": 1450}
        self.assertEqual(consumer._resolve_course_id(), 1450)

        consumer.user_info = None
        consumer.scope = {
            "session": {"external_user_info": {"courseID": 777}},
        }
        self.assertEqual(consumer._resolve_course_id(), 777)

        consumer.user_info = None
        consumer.scope = {}
        self.assertIsNone(consumer._resolve_course_id())

class DLCommentVerdictTests(SimpleTestCase):
    """Batch-solve ARM: вердикт по завершённому DL-комментарию.

    Раньше success-маркеры были голыми подстроками («ок»/«ok»): комментарий
    «Ошибка компиляции в строке 5» содержит «ок» (в «строке») и ложно
    помечал проваленную DL-проверку как solved.
    """

    def _verdict(self, comment):
        from ai.runners.arm_runner import _verdict_from_dl_comment
        return _verdict_from_dl_comment(comment)

    def test_success_comments_are_solved(self):
        for comment in ("Все тесты пройдены успешно", "ОК", "ok", "Accepted",
                        "Тесты успешно пройдены", "Correct"):
            self.assertEqual(self._verdict(comment), "solved", comment)

    def test_compile_error_with_ok_substring_is_failed(self):
        # «в строке» содержит подстроку «ок» — провальный маркер приоритетен.
        self.assertEqual(
            self._verdict("Ошибка компиляции в строке 5: expected ';'"),
            "failed",
        )

    def test_wrong_answer_comments_are_failed(self):
        for comment in (
            "Неправильный ответ на тесте 2",
            "Неверный вывод программы",
            "Не все тесты пройдены",
            "Вывод не совпадает с ожидаемым",
            "Задача не прошла проверку",
            "Wrong answer on test 3",
            "Runtime error: token limit exceeded",
            "Solution rejected",
        ):
            self.assertEqual(self._verdict(comment), "failed", comment)

    def test_standalone_ok_word_boundaries(self):
        # «ок»/«ok» как отдельное слово — solved; внутри «строке»/«token» — нет.
        self.assertEqual(self._verdict("Всё ок"), "solved")
        self.assertEqual(self._verdict("token"), "failed")

    def test_empty_comment_is_failed(self):
        self.assertEqual(self._verdict(""), "failed")
        self.assertEqual(self._verdict(None), "failed")

class SendSolutionCourseIdTests(SimpleTestCase):
    """``send_solution_to_dl`` должна передавать обязательное по контракту REST
    API поле ``courseId`` в JSON-теле. Без него dl.gsu.by отдаёт 400 Bad Request
    (ручная отправка через веб-форму работает, т.к. курс уже в URL страницы)."""

    def test_body_includes_course_id_field(self):
        from ai.integrations import dl_api_client

        captured = {}

        class FakeResponse:
            status_code = 200
            content = b'{"queueId": 42, "message": "ok"}'

        def fake_dl_request(method, path, **kwargs):
            captured["method"] = method
            captured["path"] = path
            captured["json"] = kwargs.get("json")
            return FakeResponse()

        with patch("ai.integrations.dl_api_client._dl_request", fake_dl_request):
            data = dl_api_client.send_solution_to_dl(
                "SID-1", 2606747, "program a;", ".mpc", course_id=1450,
            )

        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["path"], "/restapi/send-solution")
        body = captured["json"]
        self.assertIsNotNone(body)
        self.assertEqual(body["sessionId"], "SID-1")
        self.assertEqual(body["nodeId"], 2606747)
        self.assertEqual(body["code"], "program a;")
        self.assertEqual(body["fileExtension"], ".mpc")
        # Ключевое требование контракта: courseId присутствует в теле.
        self.assertEqual(body["courseId"], 1450)
        self.assertEqual(data, {"queueId": 42, "message": "ok"})

    def test_default_course_id_is_zero(self):
        from ai.integrations import dl_api_client

        captured = {}

        class FakeResponse:
            status_code = 200
            content = b'{"queueId": 1, "message": "ok"}'

        def fake_dl_request(method, path, **kwargs):
            captured["json"] = kwargs.get("json")
            return FakeResponse()

        with patch("ai.integrations.dl_api_client._dl_request", fake_dl_request):
            dl_api_client.send_solution_to_dl("SID", 100, "code", ".cpp")

        # Обратная совместимость: без явного course_id поле всё равно есть (=0).
        self.assertEqual(captured["json"]["courseId"], 0)

    def test_body_has_no_undocumented_filename_fields(self):
        """Контракт send-solution — строго задокументированные поля: имя файла
        решения DL генерирует сама (api_solution_*), «экспериментальные»
        fileName/solutionFileName из тела убраны (прогоны с ними отдавали 400)."""
        from ai.integrations import dl_api_client

        captured = {}

        class FakeResponse:
            status_code = 200
            content = b'{"queueId": 42, "message": "ok"}'

        def fake_dl_request(method, path, **kwargs):
            captured["json"] = kwargs.get("json")
            return FakeResponse()

        with patch("ai.integrations.dl_api_client._dl_request", fake_dl_request):
            dl_api_client.send_solution_to_dl("SID", 9101, "program a;", ".pas")
        self.assertEqual(
            set(captured["json"]),
            {"sessionId", "nodeId", "code", "fileExtension", "courseId"},
        )

    def test_payload_context_includes_course_id(self):
        from ai.integrations.dl_api_client import _send_solution_payload_context

        ctx = _send_solution_payload_context(2606747, "code...", ".mpc", 1450)
        self.assertIn("nodeId=2606747", ctx)
        self.assertIn("courseId=1450", ctx)
        self.assertIn("fileExtension='.mpc'", ctx)

class DLUnauthorizedHandlingTests(TransactionTestCase):
    """«Ошибка DL: send-solution: Не авторизован» (HTTP 401) — отдельный
    случай: без пробы taskId, без опроса результата, с понятной причиной."""

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(
            username="dl401-user", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Тема 401", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=9321, task_id=9421, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def test_send_401_skips_fallback_probe_and_polling(self):
        from ai.runners import arm_runner
        from ai.integrations.dl_api_client import DLUnauthorizedError
        sends = []

        def fake_send(session_id, node_id, code, ext, **kw):
            sends.append(node_id)
            raise DLUnauthorizedError()

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", side_effect=fake_send), \
                patch("ai.integrations.dl_api_client.get_solution_result_from_dl") as poll:
            result = arm_runner._test_solution_on_dl(
                "DLSID", 9321, "code", ".pas", task_id=9421,
            )
        self.assertTrue(result["unauthorized"])
        self.assertIn("Не авторизован", result["submit_error"])
        # Проба taskId вместо nodeId НЕ делается (отказ не про id)...
        self.assertEqual(len(sends), 1)
        # ...и опрос результата не запускается.
        poll.assert_not_called()

    def test_pair_failure_reason_dl_unauthorized(self):
        """Пара, отклонённая DL по 401 → причина «Ошибка DL: не авторизован»."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        async def handler(messages, conv_id):
            return ("program p; begin writeln(1); end.", 7, False, False, 0)

        dl_result = {
            "verdict": None, "comment": "", "submit_error": "send-solution: Не авторизован",
            "queue_id": 0, "delta_id": 0, "delta_name": "", "code_sent": "code",
            "cancelled": False, "unauthorized": True,
        }
        run_id = "dl401-" + uuid.uuid4().hex[:8]
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": 1,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "", "current_model_title": "",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None, "log_lines": [],
            "created_at_ts": time.time(), "updated_at_ts": time.time(),
        }
        try:
            with patch.object(arm_runner, "_test_solution_on_dl", return_value=dl_result):
                arm_runner._run_batch_job_worker(
                    run_id, [self.task.node_id],
                    [{"key": "M1", "title": "Model 1", "handler": handler}],
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="M1")
        self.assertEqual(row.failure_reason, "dl_unauthorized")
        self.assertEqual(row.verdict, "failed")
        self.assertIn("Не авторизован", row.dl_error)
        # В тексте ошибки — подсказка, что делать.
        self.assertIn("DLSID", row.dl_error)
        # В сводке прогона — подсказка для оператора.
        report = run.report or {}
        self.assertTrue(any("Не авторизован" in (h or "") for h in (report.get("hints") or [])))

    def test_dl_path_folder_is_second_to_last_segment(self):
        from ai.services.task_registry import dl_path_folder
        self.assertEqual(
            dl_path_folder("Программирование [Ассемблер i8086, C-MPA]\\Одномерные массивы\\Сумма цифр числа"),
            "Одномерные массивы",
        )
        self.assertEqual(dl_path_folder(""), "")
        self.assertEqual(dl_path_folder("Одна папка"), "")

class TaskInfoCourseIdTests(TestCase):
    """REST API dl.gsu.by стал требовать courseId в GET /restapi/get-task-info:
    без него возвращается 400 Bad Request, который _raise_for_status маппит в
    DLServerError → наш 502 («Bad Gateway», 2026-09-14, nodeId=2606747).
    get_task_info_view обязан передавать course_id: явный параметр запроса
    имеет приоритет, иначе courseID текущего курса из validated user_info
    (кладёт ExternalAuthMiddleware на каждый запрос)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="ti_admin", password="***", email="ti@t.com",
        )

    def _request(self, path="/ai/api/task-info/", user_info=None, **params):
        from ai.views import get_task_info_view
        request = self.factory.get(path, params)
        request.user = self.superuser
        request.session = {}
        if user_info is not None:
            request.user_info = user_info
        return get_task_info_view(request)

    @patch("ai.views.fetch_task_info")
    def test_course_id_taken_from_user_info(self, mock_fetch):
        mock_fetch.return_value = {"name": "t", "taskId": 1, "statement": "s"}
        response = self._request(user_info={"userId": 186638, "courseID": 1450}, nodeId="2606747")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_fetch.call_args.kwargs.get("course_id"), 1450)

    @patch("ai.views.fetch_task_info")
    def test_explicit_course_id_param_wins(self, mock_fetch):
        mock_fetch.return_value = {"name": "t", "taskId": 1, "statement": "s"}
        # userId в user_info обязателен: иначе _has_page_access вернёт 403.
        self._request(user_info={"userId": 186638, "courseID": 1450}, nodeId="2606747", courseId="999")
        self.assertEqual(mock_fetch.call_args.kwargs.get("course_id"), 999)

    @patch("ai.views.fetch_task_info")
    def test_no_course_id_passes_none(self, mock_fetch):
        """user_info без courseID (или вовсе без user_info) → course_id=None:
        запрос уходит как раньше (и упадёт с 400 уже на стороне DL — но
        приложение теперь честно передаёт курс, когда он известен)."""
        mock_fetch.return_value = {"name": "t", "taskId": 1, "statement": "s"}
        self._request(user_info={"userId": 186638}, nodeId="2606747")
        self.assertIsNone(mock_fetch.call_args.kwargs.get("course_id"))

    @patch("ai.views.fetch_task_info")
    def test_bad_course_id_param_falls_back_to_user_info(self, mock_fetch):
        mock_fetch.return_value = {"name": "t", "taskId": 1, "statement": "s"}
        self._request(user_info={"userId": 186638, "courseID": 1450}, nodeId="2606747", courseId="abc")
        self.assertEqual(mock_fetch.call_args.kwargs.get("course_id"), 1450)

class SendSolutionViewTests(TestCase):
    """send_solution_view / get_solution_result_view — URL-прокси к DL REST
    для кнопки «Тестирование» страницы «Реши задачу» (/ai/api/send-solution/,
    /ai/api/get-solution-result/ в DjangoTest/urls.py). fileExtension можно не
    передавать: расширение резолвится серверно из языка программирования через
    _guess_extension (единый источник соответствия язык→расширение)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="ss_admin", password="***", email="ss@t.com",
        )

    def _post_send(self, body, user_info=None):
        from ai.views import send_solution_view
        request = self.factory.post(
            "/ai/api/send-solution/", data=json.dumps(body),
            content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        # _has_page_access требует внешний id (userId cookie / user_info).
        request.COOKIES = {"userId": self.superuser.username}
        if user_info is not None:
            request.user_info = user_info
        return send_solution_view(request)

    def _post_result(self, body, user_info=None):
        from ai.views import get_solution_result_view
        request = self.factory.post(
            "/ai/api/get-solution-result/", data=json.dumps(body),
            content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        # _has_page_access требует внешний id (userId cookie / user_info).
        request.COOKIES = {"userId": self.superuser.username}
        if user_info is not None:
            request.user_info = user_info
        return get_solution_result_view(request)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_extension_resolved_from_language_name(self, mock_send):
        """progLanguageName без fileExtension → расширение через _guess_extension
        («Ассемблер i8086» → «.i86»), payload уходит в DL с ним."""
        mock_send.return_value = {"queueId": 42, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "mov ax, 1",
            "courseId": 1450, "progLanguageName": "Ассемблер i8086",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["queueId"], 42)
        self.assertEqual(mock_send.call_args.args[3], ".i86")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_extension_resolved_from_language_id(self, mock_send):
        ProgrammingLanguage.objects.create(language_name="C-MPA (С-МПА)")
        lang = ProgrammingLanguage.objects.get(language_name="C-MPA (С-МПА)")
        mock_send.return_value = {"queueId": 7, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "int main(){}",
            "courseId": 1450, "progLanguageId": lang.id,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_send.call_args.args[3], ".mpc")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_file_name_signed_with_model_and_task(self, mock_send):
        """Имя файла в DL — ``<модель>_<задача>.<ext>`` (модель из тела)."""
        mock_send.return_value = {"queueId": 1, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "x", "courseId": 1450,
            "progLanguageName": "Pascal", "modelTitle": "Gemma 4 (Ollama)",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mock_send.call_args.kwargs.get("file_name"),
            "Gemma_4_Ollama_100.pas",
        )

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_file_name_uses_task_id_of_local_task(self, mock_send):
        """Если узел известен ARM (локальная Task), в имени файла — taskId,
        а не nodeId: это тот же идентификатор, что в пакетном решении."""
        from ai.models import Task
        Task.objects.create(node_id=100, task_id=777, name="T")
        mock_send.return_value = {"queueId": 1, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "x", "courseId": 1450,
            "progLanguageName": "Pascal", "modelTitle": "Gemma 4 (Ollama)",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mock_send.call_args.kwargs.get("file_name"),
            "Gemma_4_Ollama_777.pas",
        )

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_explicit_file_name_wins(self, mock_send):
        mock_send.return_value = {"queueId": 1, "message": "ok"}
        self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "x", "courseId": 1450,
            "progLanguageName": "Pascal", "fileName": "my_solution",
        })
        self.assertEqual(
            mock_send.call_args.kwargs.get("file_name"), "my_solution",
        )

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_file_name_falls_back_to_last_solve_model(self, mock_send):
        """Без modelTitle/modelKey — модель последней генерации для узла."""
        mock_send.return_value = {"queueId": 1, "message": "ok"}
        with patch(
            "ai.services.solution_cache.last_solve_model",
            return_value=("Gemma_4", "Gemma 4"),
        ):
            self._post_send({
                "sessionId": "SID", "nodeId": 100, "code": "x",
                "courseId": 1450, "progLanguageName": "Pascal",
            })
        self.assertEqual(
            mock_send.call_args.kwargs.get("file_name"), "Gemma_4_100.pas",
        )

    def test_no_extension_and_no_language_returns_400(self):
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "x", "courseId": 1450,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", json.loads(response.content))

    def test_missing_node_id_returns_400(self):
        response = self._post_send({
            "sessionId": "SID", "code": "x", "courseId": 1450,
            "progLanguageName": "Pascal",
        })
        self.assertEqual(response.status_code, 400)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_dl_error_mapped_to_json_response(self, mock_send):
        from ai.integrations.dl_api_client import DLUnauthorizedError
        mock_send.side_effect = DLUnauthorizedError()
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "x", "courseId": 1450,
            "progLanguageName": "Pascal",
        })
        self.assertEqual(response.status_code, 401)

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_result_proxied(self, mock_poll):
        mock_poll.return_value = {"isFinished": True, "comment": "Все тесты успешно пройдены"}
        response = self._post_result({"sessionId": "SID", "queueId": 42})
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["isFinished"])
        self.assertEqual(data["comment"], "Все тесты успешно пройдены")
        self.assertEqual(mock_poll.call_args.args[1], 42)

    def test_result_missing_queue_id_returns_400(self):
        response = self._post_result({"sessionId": "SID"})
        self.assertEqual(response.status_code, 400)

    def test_urls_wired(self):
        """Маршруты /ai/api/send-solution/ и /ai/api/get-solution-result/
        подключены в DjangoTest/urls.py (до этого вьюхи были мертвы)."""
        from django.urls import reverse
        self.assertEqual(reverse("send_solution"), "/ai/api/send-solution/")
        self.assertEqual(reverse("get_solution_result"), "/ai/api/get-solution-result/")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_prog_language_id_persisted_with_language_name(self, mock_send):
        """Фронтенд шлёт И progLanguageId, И progLanguageName — ID должен
        записаться в TaskSolution.programming_language_id, иначе
        find_passed_solution(node, lang_id) никогда не найдёт запись и кэш
        решённых задач не сработает (модель вызывается повторно)."""
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        mock_send.return_value = {"queueId": 42, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "begin end.",
            "courseId": 1450, "progLanguageId": lang.id,
            "progLanguageName": "Pascal",
        })
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=100)
        self.assertEqual(solution.programming_language_id, lang.id)
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_PENDING)
        self.assertEqual(solution.queue_id, 42)

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_prog_language_id_persisted_with_explicit_file_extension(self, mock_send):
        """ID языка пишется в кэш и при явном fileExtension (парсинг ID
        вынесен из-под if not file_extension)."""
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        mock_send.return_value = {"queueId": 43, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 101, "code": "begin end.",
            "courseId": 1450, "fileExtension": ".pas", "progLanguageId": lang.id,
        })
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=101)
        self.assertEqual(solution.programming_language_id, lang.id)

    @patch("ai.integrations.dl_api_client.fetch_task_info")
    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_tree_path_persisted_from_task_info(self, mock_send, mock_info):
        """Приписка в дереве задач: tree_path пишется best-effort из
        get-task-info (поле path) после записи кэша — приписка появляется
        в списке «Решённые задачи» (шаблон tasksolution_changelist)."""
        mock_send.return_value = {"queueId": 44, "message": "ok"}
        mock_info.return_value = {
            "taskId": 111, "name": "Сумма",
            "path": "Программирование\\Линейные\\Сумма",
        }
        response = self._post_send({
            "sessionId": "SID", "nodeId": 102, "code": "begin end.",
            "courseId": 1450, "fileExtension": ".pas",
        })
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=102)
        self.assertEqual(solution.tree_path, "Программирование\\Линейные\\Сумма")
        kwargs = mock_info.call_args.kwargs
        self.assertEqual(kwargs.get("session_id"), "SID")
        self.assertEqual(kwargs.get("course_id"), 1450)

    @patch("ai.integrations.dl_api_client.fetch_task_info")
    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_tree_path_fetch_failure_does_not_break_submission(self, mock_send, mock_info):
        """Сбой get-task-info (путь в дереве) не ломает отправку решения и
        запись кэша — приписка best-effort, повторное решение допишет путь."""
        mock_send.return_value = {"queueId": 45, "message": "ok"}
        mock_info.side_effect = Exception("DL down")
        response = self._post_send({
            "sessionId": "SID", "nodeId": 103, "code": "begin end.",
            "courseId": 1450, "fileExtension": ".pas",
        })
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=103)
        self.assertEqual(solution.tree_path, "")

    @patch("ai.integrations.dl_api_client.send_solution_to_dl")
    def test_topic_and_prompt_persisted_from_last_solve_log(self, mock_send):
        """Тема/промпт берутся из журнала последней успешной генерации
        решения (mode=solve); запись выдачи из кэша (CACHE_SERVE_LOG_MESSAGE)
        контекстом не считается и существующие значения не затирает."""
        from ai.services import CACHE_SERVE_LOG_MESSAGE
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(topic_name_ru="Циклы")
        AIRequestLog.objects.create(
            source=AIRequestLog.SOURCE_WEBSOCKET, mode=AIRequestLog.MODE_SOLVE,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            model_names=["m1"], task_node_id=100,
            topic_id=topic.id, topic_name="Циклы",
            prompt_id=5, prompt_name="Реши по шагам",
        )
        # Более поздняя запись выдачи из кэша — не должна стать «последней генерацией».
        AIRequestLog.objects.create(
            source=AIRequestLog.SOURCE_WEBSOCKET, mode=AIRequestLog.MODE_SOLVE,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            model_names=["m1"], task_node_id=100,
            message=CACHE_SERVE_LOG_MESSAGE,
        )
        mock_send.return_value = {"queueId": 44, "message": "ok"}
        response = self._post_send({
            "sessionId": "SID", "nodeId": 100, "code": "begin end.",
            "courseId": 1450, "progLanguageId": lang.id, "progLanguageName": "Pascal",
        })
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=100)
        self.assertEqual(solution.topic_id, topic.id)
        self.assertEqual(solution.topic_name, "Циклы")
        self.assertEqual(solution.prompt_id, 5)
        self.assertEqual(solution.prompt_name, "Реши по шагам")

    @patch("ai.integrations.dl_api_client.get_solution_result_from_dl")
    def test_result_records_verdict_in_cache(self, mock_poll):
        """Финальный вердикт DL закрывает кэш: passed, queue_id очищен,
        комментарий записан — только после этого сработает выдача из кэша."""
        TaskSolution.objects.create(
            task_node_id=100, programming_language_id=7, code="begin end.",
            queue_id=42, verdict=TaskSolution.VERDICT_PENDING,
        )
        mock_poll.return_value = {"isFinished": True, "comment": "Все тесты успешно пройдены"}
        response = self._post_result({"sessionId": "SID", "queueId": 42})
        self.assertEqual(response.status_code, 200)
        solution = TaskSolution.objects.get(task_node_id=100)
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_PASSED)
        self.assertIsNone(solution.queue_id)
        self.assertEqual(solution.dl_comment, "Все тесты успешно пройдены")

class DlTestDataNormalizationTests(SimpleTestCase):
    """CRLF из DL (``"1\\r\\n2\\r\\n"``) нормализуется на границе клиента,
    при упаковке (обрезка не оставляет висящий ``\\r``) и при чтении старых
    строк БД — литерал ``\\r`` не должен доходить до UI."""

    @staticmethod
    def _response(payload):
        response = MagicMock()
        response.status_code = 200
        response.content = json.dumps(payload).encode("utf-8")
        return response

    def test_get_test_data_normalizes_crlf(self):
        from ai.integrations.dl_api_client import get_test_data_from_dl

        with patch("ai.integrations.dl_api_client._dl_request",
                   return_value=self._response(
                       {"input": "1\r\n2\r\n", "expectedOutput": "YES\r\n1 5"})):
            data = get_test_data_from_dl("DLSID", 15230210, 1)
        self.assertEqual(data["input"], "1\n2\n")
        self.assertEqual(data["expected_output"], "YES\n1 5")

    def test_get_test_data_normalizes_lone_cr(self):
        from ai.integrations.dl_api_client import get_test_data_from_dl

        with patch("ai.integrations.dl_api_client._dl_request",
                   return_value=self._response(
                       {"input": "a\rb", "expectedOutput": "c\rd"})):
            data = get_test_data_from_dl("DLSID", 1, 1)
        self.assertEqual(data["input"], "a\nb")
        self.assertEqual(data["expected_output"], "c\nd")

    def test_pack_truncation_does_not_leave_cr(self):
        from ai.services.dl_test_data import TEST_DATA_CHARS_MAX, pack_test_data

        raw = ("x" * (TEST_DATA_CHARS_MAX - 1)) + "\r\n" + "y" * 10
        entry = pack_test_data(1, {"input": raw, "expected_output": "ok\r\n"})
        self.assertTrue(entry["input_truncated"])
        self.assertEqual(len(entry["input"]), TEST_DATA_CHARS_MAX)
        self.assertNotIn("\r", entry["input"])
        self.assertEqual(entry["expected_output"], "ok\n")

    def test_parse_normalizes_legacy_rows(self):
        from ai.services.dl_test_data import parse_dl_test_data

        legacy = [{"test_number": 2, "input": "1\r\n2\r\n",
                   "expected_output": "3\r\n"}]
        parsed = parse_dl_test_data(json.dumps(legacy))
        self.assertEqual(parsed[0]["input"], "1\n2\n")
        self.assertEqual(parsed[0]["expected_output"], "3\n")

class DLTestDataEndpointTests(TestCase):
    """POST /ai/api/dl-test-data/ — входные/выходные данные проваленного
    теста для страницы «Реши задачу». Решённое решение не ходит в DL."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="dl_data_user", password="***", email="dd@t.com",
        )

    def _post(self, body, user_info=None):
        from ai.views import get_dl_test_data_view

        request = self.factory.post(
            "/ai/api/dl-test-data/", data=json.dumps(body),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {}
        request.COOKIES = {"userId": self.user.username}
        if user_info is not None:
            request.user_info = user_info
        return get_dl_test_data_view(request)

    def test_url_wired(self):
        from django.urls import reverse

        self.assertEqual(reverse("get_dl_test_data"), "/ai/api/dl-test-data/")

    def test_path_not_in_post_poll_paths(self):
        from ai.core.throttling import _POST_POLL_PATHS

        self.assertNotIn("/ai/api/dl-test-data/", _POST_POLL_PATHS)

    def test_forbidden_without_page_access(self):
        from ai.views import get_dl_test_data_view

        request = self.factory.post(
            "/ai/api/dl-test-data/", data=json.dumps({"queueId": 42}),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {}
        request.COOKIES = {}
        response = get_dl_test_data_view(request)
        self.assertEqual(response.status_code, 403)

    def test_invalid_queue_id_returns_400(self):
        response = self._post({"queueId": "abc", "sessionId": "SID"})
        self.assertEqual(response.status_code, 400)

    def test_missing_session_returns_400(self):
        response = self._post({"queueId": 42})
        self.assertEqual(response.status_code, 400)

    @patch("ai.integrations.dl_api_client.get_failed_tests_from_dl")
    @patch("ai.integrations.dl_api_client.get_test_data_from_dl")
    def test_solved_comment_skips_dl(self, mock_data, mock_failed):
        response = self._post({
            "queueId": 42, "sessionId": "SID",
            "comment": "Все тесты успешно пройдены",
        })
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertTrue(data["solved"])
        self.assertEqual(data["tests"], [])
        mock_failed.assert_not_called()
        mock_data.assert_not_called()

    @patch("ai.integrations.dl_api_client.get_failed_tests_from_dl")
    @patch("ai.integrations.dl_api_client.get_test_data_from_dl")
    def test_failed_test_returns_normalized_data(self, mock_data, mock_failed):
        mock_failed.return_value = [{"testNumber": 2, "canGetData": True}]
        mock_data.return_value = {"input": "1\r\n2\r\n",
                                  "expected_output": "YES\r\n1 5"}
        response = self._post({
            "queueId": 42, "sessionId": "SID", "comment": "не пройден 2-й тест",
        })
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertFalse(data["solved"])
        self.assertEqual(len(data["tests"]), 1)
        self.assertEqual(data["tests"][0]["test_number"], 2)
        self.assertEqual(data["tests"][0]["input"], "1\n2\n")
        self.assertEqual(data["tests"][0]["expected_output"], "YES\n1 5")

    @patch("ai.integrations.dl_api_client.get_failed_tests_from_dl", side_effect=RuntimeError("boom"))
    def test_dl_error_is_swallowed(self, mock_failed):
        response = self._post({"queueId": 42, "sessionId": "SID"})
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertFalse(data["solved"])
        self.assertEqual(data["tests"], [])

class DlFileNameContractTests(TestCase):
    """Имя временного файла решения по контракту DL v1.4.2.

    ``SendSolutionRequest.fileName``: ``^[A-Za-z0-9_-]+\\.[A-Za-z0-9]+$``,
    ≤ 200 символов, расширение ТОЧНО как в ``fileExtension``.
    """

    def test_valid_name_kept(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertEqual(
            build_dl_file_name("Deepseek-4-1-flash_12345", ".mpc"),
            "Deepseek-4-1-flash_12345.mpc",
        )

    def test_extension_taken_from_file_extension(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertEqual(build_dl_file_name("solution", ".pas"), "solution.pas")
        # Без точки в расширении — добавляем.
        self.assertEqual(build_dl_file_name("solution", "cpp"), "solution.cpp")

    def test_non_latin_and_spaces_replaced(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        name = build_dl_file_name("Моё решение 1", ".cpp")
        self.assertIsNotNone(name)
        self.assertRegex(name, r"^[A-Za-z0-9_-]+\.[A-Za-z0-9]+$")
        self.assertNotIn(" ", name)

    def test_cyrillic_is_transliterated_readably(self):
        """Русское имя → читаемое латинское (не «_» и не пустое)."""
        from ai.integrations.dl_api_client import build_dl_file_name

        name = build_dl_file_name("Проверка новых задач", ".pas")
        self.assertEqual(name, "Proverka_novyh_zadach.pas")

    def test_repeated_separators_collapsed(self):
        """«Gemma 4 (Ollama)_100» → «Gemma_4_Ollama_100» (без «__»)."""
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertEqual(
            build_dl_file_name("Gemma 4 (Ollama)_100", ".pas"),
            "Gemma_4_Ollama_100.pas",
        )

    def test_existing_extension_in_base_is_replaced(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertEqual(build_dl_file_name("sol.cpp", ".pas"), "sol.pas")

    def test_dot_in_model_title_keeps_version_and_task_id(self):
        """Точка в названии модели не должна съедать версию и taskId."""
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertEqual(
            build_dl_file_name("Ollama DeepSeek 4.1 Flash_2606918", ".mpc"),
            "Ollama_DeepSeek_4_1_Flash_2606918.mpc",
        )

    def test_reserved_windows_name_escaped(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        name = build_dl_file_name("CON", ".txt")
        self.assertIsNotNone(name)
        self.assertNotEqual(name.split(".")[0].upper(), "CON")

    def test_empty_base_returns_none(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertIsNone(build_dl_file_name("", ".cpp"))
        self.assertIsNone(build_dl_file_name("   ", ".cpp"))
        self.assertIsNone(build_dl_file_name("///", ".cpp"))

    def test_long_name_truncated_to_limit(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        name = build_dl_file_name("a" * 500, ".cpp")
        self.assertIsNotNone(name)
        self.assertLessEqual(len(name), 200)
        self.assertTrue(name.endswith(".cpp"))

    def test_bad_extension_returns_none(self):
        from ai.integrations.dl_api_client import build_dl_file_name

        self.assertIsNone(build_dl_file_name("sol", ""))
        self.assertIsNone(build_dl_file_name("sol", ".c++"))

    def test_send_solution_sends_file_name(self):
        from ai.integrations.dl_api_client import send_solution_to_dl

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {"queueId": 3})
            send_solution_to_dl("SID", 100, "code", ".cpp", course_id=5,
                                file_name="my_solution")
        payload = request.call_args.kwargs["json"]
        self.assertEqual(payload.get("fileName"), "my_solution.cpp")
        self.assertEqual(payload.get("courseId"), 5)

    def test_send_solution_omits_invalid_file_name(self):
        """Невалидное имя → поле не отправляется (DL назовёт файл сам)."""
        from ai.integrations.dl_api_client import send_solution_to_dl

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {"queueId": 3})
            send_solution_to_dl("SID", 100, "code", ".cpp", course_id=5,
                                file_name="")
        payload = request.call_args.kwargs["json"]
        self.assertNotIn("fileName", payload)

    def test_send_solution_sends_delta(self):
        from ai.integrations.dl_api_client import send_solution_to_dl

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {"queueId": 3})
            send_solution_to_dl("SID", 100, "code", ".cpp", course_id=5,
                                delta="48")
        payload = request.call_args.kwargs["json"]
        self.assertEqual(payload.get("delta"), "48")

    def test_send_solution_omits_empty_delta(self):
        from ai.integrations.dl_api_client import send_solution_to_dl

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {"queueId": 3})
            send_solution_to_dl("SID", 100, "code", ".cpp", course_id=5)
        payload = request.call_args.kwargs["json"]
        self.assertNotIn("delta", payload)

class FetchDeltasTests(TestCase):
    """Список тестирующих машин (Дельт) — GET /restapi/get-deltas."""

    def test_parses_deltas(self):
        from ai.integrations.dl_api_client import fetch_deltas

        payload = {"deltas": [
            {"id": 16, "name": "DelTA_NONE", "displayName": "DelTA никакая",
             "isWorking": False},
            {"id": 48, "name": "DelTA4_NIT0_W10_x64",
             "displayName": "DelTA4 at NIT0 Win10 x64", "isWorking": True},
        ]}
        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, payload)
            deltas = fetch_deltas()
        self.assertEqual(len(deltas), 2)
        self.assertEqual(deltas[0]["id"], 16)
        self.assertEqual(deltas[1]["display_name"], "DelTA4 at NIT0 Win10 x64")
        self.assertTrue(deltas[1]["is_working"])

    def test_network_error_returns_empty_list(self):
        """Список машин — справочный: его недоступность не ломает страницу."""
        from ai.integrations.dl_api_client import fetch_deltas

        from ai.integrations.dl_api_client import DLApiUnavailable

        with patch("ai.integrations.dl_api_client._dl_request",
                   side_effect=DLApiUnavailable("нет сети")):
            self.assertEqual(fetch_deltas(), [])

    def test_malformed_entries_skipped(self):
        from ai.integrations.dl_api_client import fetch_deltas

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(
                200, {"deltas": [{"id": "не число"}, "строка", {"id": 5}]})
            deltas = fetch_deltas()
        self.assertEqual([d["id"] for d in deltas], [5])

class DLApiRequestsTests(_AdminViewRequestMixin, TestCase):
    """Страница «Запросы по DL API»: вкладки «актуально/неактуально»."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(
            username="dl-api-admin", password="x", is_staff=True,
        )
        from ai.models import AIDLApiRequest
        self.pending = AIDLApiRequest.objects.create(
            description="Нужен API к задачам",
            user=self.user,
            user_full_name="Петров Пётр",
            username="dl-api-admin",
        )
        self.done = AIDLApiRequest.objects.create(
            description="Уже сделано",
            user=self.user,
            status=AIDLApiRequest.STATUS_DONE,
        )

    def _get(self, path):
        from ai.admin.dl_api_requests import admin_dl_api_requests_view
        request = self._admin_request(self.user, path=path)
        return admin_dl_api_requests_view(request)

    def test_tabs_split_pending_and_done(self):
        from ai.models import AIDLApiRequest
        pending = self._get("/ai/admin/dl-api-requests/?tab=pending")
        done = self._get("/ai/admin/dl-api-requests/?tab=done")
        pending_ids = [row["id"] for row in pending.context_data["rows"]]
        done_ids = [row["id"] for row in done.context_data["rows"]]
        self.assertIn(self.pending.pk, pending_ids)
        self.assertNotIn(self.done.pk, pending_ids)
        self.assertIn(self.done.pk, done_ids)

    def test_row_has_description_who_and_when(self):
        response = self._get("/ai/admin/dl-api-requests/?tab=pending")
        row = response.context_data["rows"][0]
        self.assertEqual(row["description"], "Нужен API к задачам")
        self.assertEqual(row["who"], "Петров Пётр")
        self.assertTrue(row["created_label"])

    def test_mark_done_moves_row_between_tabs(self):
        import json as _json
        from ai.admin.dl_api_requests import admin_dl_api_request_update_view
        request = self._admin_request(
            self.user, method="post", path="/ai/admin/dl-api-requests/update/",
            data=_json.dumps({"id": self.pending.pk, "status": "done", "comment": "создано"}),
            content_type="application/json",
        )
        response = admin_dl_api_request_update_view(request, self.pending.pk) if False else admin_dl_api_request_update_view(request)
        self.assertEqual(response.status_code, 200)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, "done")
        self.assertIsNotNone(self.pending.resolved_at)
        self.assertEqual(self.pending.resolved_by_id, self.user.pk)

class DLApiRequestCreateTests(_AdminViewRequestMixin, TestCase):
    """Создание заявки на API к DL: форма в админке (POST JSON)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(
            username="dl-api-creator", password="x", is_staff=True,
        )

    def _post(self, payload, user=None):
        import json as _json
        from ai.admin.dl_api_requests import admin_dl_api_request_create_view
        request = self._admin_request(
            user or self.user, method="post", path="/ai/admin/dl-api-requests/create/",
            data=_json.dumps(payload), content_type="application/json",
        )
        return admin_dl_api_request_create_view(request)

    def test_create_makes_pending_request(self):
        import json as _json
        from ai.models import AIDLApiRequest
        response = self._post({"description": "Нужен API к списку задач"})
        self.assertEqual(response.status_code, 200)
        payload = _json.loads(response.content)
        self.assertTrue(payload["ok"])
        item = AIDLApiRequest.objects.get(pk=payload["id"])
        self.assertEqual(item.description, "Нужен API к списку задач")
        self.assertEqual(item.status, AIDLApiRequest.STATUS_PENDING)
        self.assertEqual(item.user_id, self.user.pk)
        self.assertEqual(item.username, "dl-api-creator")

    def test_create_requires_description(self):
        import json as _json
        from ai.models import AIDLApiRequest
        before = AIDLApiRequest.objects.count()
        response = self._post({"description": "   "})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(_json.loads(response.content)["ok"])
        self.assertEqual(AIDLApiRequest.objects.count(), before)

    def test_create_without_permission_is_forbidden(self):
        """Без прав на страницу (page.dl_api_requests) — 403, заявка не создана."""
        from ai.models import AIDLApiRequest
        before = AIDLApiRequest.objects.count()
        outsider = self.user_model.objects.create_user(username="outsider", password="x")
        response = self._post({"description": "Хочу API"}, user=outsider)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIDLApiRequest.objects.count(), before)

    def test_create_page_has_form(self):
        """На странице есть форма создания заявки (описание + кнопка)."""
        from django.template.loader import get_template
        src = get_template("admin/ai/dl_api_requests.html").template.source
        self.assertIn('id="ai-dlapi-create-form"', src)
        self.assertIn('id="ai-dlapi-description"', src)
        self.assertIn("ai-dlapi-create-submit", src)
        self.assertIn('data-create-url="/ai/admin/dl-api-requests/create/"', src)

class TaskLanguageStatusTests(_AdminViewRequestMixin, TestCase):
    """Флаги решённости задач по языку: сервис, прогон по DL и ARM-эндпоинты."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="tl_admin", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")

    def test_statuses_for_nodes_defaults_to_not_attempted(self):
        from ai.models import TaskLanguageStatus
        from ai.services.task_language_status import statuses_for_nodes

        TaskLanguageStatus.objects.create(
            course_id=1450, node_id=101,
            programming_language_id=self.lang.id,
            status=TaskLanguageStatus.STATUS_SOLVED,
        )
        TaskLanguageStatus.objects.create(
            course_id=1450, node_id=102,
            programming_language_id=self.lang.id,
            status=TaskLanguageStatus.STATUS_ATTEMPTED,
        )
        statuses = statuses_for_nodes(
            course_id=1450, programming_language_id=self.lang.id,
            node_ids=[101, 102, 103],
        )
        self.assertEqual(statuses, {101: 1, 102: 2, 103: 0})

    def test_refresh_statuses_classifies_and_upserts(self):
        from ai.models import TaskLanguageStatus
        from ai.services.task_language_status import refresh_statuses

        solutions = {
            101: [{"isCorrect": True}],
            102: [{"isCorrect": False}, {"isCorrect": False}],
            103: [],
        }
        calls = []

        def fake_get(session_id, course_id, node_id, **kwargs):
            calls.append((node_id, kwargs.get("extension")))
            return {"solutions": solutions[node_id]}

        with patch(
            "ai.services.task_language_status.get_solutions_from_dl",
            side_effect=fake_get,
        ):
            result = refresh_statuses(
                session_id="DLSID-TEST", course_id=1450,
                programming_language_id=self.lang.id,
                node_ids=[101, 102, 103],
            )

        self.assertEqual(result["statuses"], {101: 1, 102: 2, 103: 0})
        self.assertEqual(result["summary"], {"solved": 1, "attempted": 1, "none": 1})
        self.assertEqual(result["extension"], "mpc")
        self.assertTrue(result["refreshed_at"])
        # /get-solutions ждёт расширение БЕЗ точки — единый маппинг языков.
        self.assertTrue(calls)
        self.assertTrue(all(ext == "mpc" for _node, ext in calls))

        row = TaskLanguageStatus.objects.get(
            course_id=1450, node_id=102,
            programming_language_id=self.lang.id,
        )
        self.assertEqual(row.status, TaskLanguageStatus.STATUS_ATTEMPTED)
        self.assertEqual(row.solutions_total, 2)
        self.assertEqual(row.solutions_correct, 0)
        self.assertEqual(row.file_extension, ".mpc")
        self.assertIsNotNone(row.refreshed_at)

    def test_refresh_statuses_fatal_error_aborts(self):
        from ai.integrations.dl_api_client import DLUnauthorizedError
        from ai.models import TaskLanguageStatus
        from ai.services.task_language_status import (
            TaskStatusRefreshError,
            refresh_statuses,
        )

        with patch(
            "ai.services.task_language_status.get_solutions_from_dl",
            side_effect=DLUnauthorizedError(),
        ):
            with self.assertRaises(TaskStatusRefreshError):
                refresh_statuses(
                    session_id="DLSID-TEST", course_id=1450,
                    programming_language_id=self.lang.id,
                    node_ids=[201, 202],
                )
        self.assertFalse(
            TaskLanguageStatus.objects.filter(course_id=1450).exists()
        )

    def test_refresh_statuses_node_error_preserves_old_flag(self):
        from ai.integrations.dl_api_client import DLServerError
        from ai.models import TaskLanguageStatus
        from ai.services.task_language_status import refresh_statuses

        TaskLanguageStatus.objects.create(
            course_id=1450, node_id=201,
            programming_language_id=self.lang.id,
            status=TaskLanguageStatus.STATUS_SOLVED,
            solutions_total=1, solutions_correct=1,
        )

        def fake_get(session_id, course_id, node_id, **kwargs):
            if node_id == 201:
                raise DLServerError("boom")
            return {"solutions": []}

        with patch(
            "ai.services.task_language_status.get_solutions_from_dl",
            side_effect=fake_get,
        ):
            result = refresh_statuses(
                session_id="DLSID-TEST", course_id=1450,
                programming_language_id=self.lang.id, node_ids=[201, 202],
            )

        self.assertIn("201", result["errors"])
        self.assertEqual(result["statuses"][201], 1)
        self.assertEqual(result["statuses"][202], 0)

    def test_statuses_endpoint_returns_flags(self):
        from ai.admin.arm import admin_arm_solve_task_statuses_view
        from ai.models import TaskLanguageStatus

        TaskLanguageStatus.objects.create(
            course_id=1450, node_id=301,
            programming_language_id=self.lang.id,
            status=TaskLanguageStatus.STATUS_SOLVED,
        )
        request = self._admin_request(
            self.user, method="post", path="/ai/admin/arm/solve/task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id,
                "node_ids": [301, 302],
            }),
            content_type="application/json",
        )
        response = admin_arm_solve_task_statuses_view(request)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["statuses"], {"301": 1, "302": 0})

    def test_statuses_endpoint_rejects_empty_nodes(self):
        from ai.admin.arm import admin_arm_solve_task_statuses_view

        request = self._admin_request(
            self.user, method="post", path="/ai/admin/arm/solve/task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id, "node_ids": [],
            }),
            content_type="application/json",
        )
        response = admin_arm_solve_task_statuses_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content)["ok"])

    def test_statuses_endpoint_denies_arm_access(self):
        from ai.admin.arm import admin_arm_solve_task_statuses_view

        plain = get_user_model().objects.create_user(
            username="tl_plain", password="x",
        )
        request = self._admin_request(
            plain, method="post", path="/ai/admin/arm/solve/task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id, "node_ids": [1],
            }),
            content_type="application/json",
        )
        response = admin_arm_solve_task_statuses_view(request)
        self.assertEqual(response.status_code, 403)

    def test_refresh_endpoint_requires_dlsid(self):
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.user, method="post",
            path="/ai/admin/arm/solve/refresh-task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id, "node_ids": [1],
            }),
            content_type="application/json",
        )
        response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("DLSID", json.loads(response.content)["message"])

    def test_refresh_endpoint_updates_flags(self):
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.user, method="post",
            path="/ai/admin/arm/solve/refresh-task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id, "node_ids": [401],
            }),
            content_type="application/json",
        )
        request.session["external_session_id"] = "DLSID-TEST"
        expected = {
            "statuses": {401: 2},
            "summary": {"solved": 0, "attempted": 1, "none": 0},
            "errors": {},
            "extension": "mpc",
            "refreshed_at": timezone.now(),
        }
        with patch("ai.admin.arm.refresh_statuses", return_value=expected):
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["statuses"], {"401": 2})
        self.assertEqual(body["summary"]["attempted"], 1)

    def test_refresh_endpoint_accepts_form_encoded_payload(self):
        """Клиент ARM шлёт form-urlencoded, а node_ids — строкой через запятую.

        Покрываем именно продакшн-формат: JSON-ветка тестами уже покрыта, а
        расхождение форматов на клиенте и сервере давало 400 при исправном
        дереве.
        """
        from urllib.parse import urlencode
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.user, method="post",
            path="/ai/admin/arm/solve/refresh-task-statuses/",
            data=urlencode({
                "course_id": 1450, "language_id": self.lang.id,
                "node_ids": "401,402",
            }),
            content_type="application/x-www-form-urlencoded",
        )
        request.session["external_session_id"] = "DLSID-TEST"
        expected = {
            "statuses": {401: 1, 402: 0},
            "summary": {"solved": 1, "attempted": 0, "none": 1},
            "errors": {},
            "extension": "mpc",
            "refreshed_at": timezone.now(),
        }
        with patch(
            "ai.admin.arm.refresh_statuses", return_value=expected,
        ) as refresh_mock:
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            refresh_mock.call_args.kwargs["node_ids"], [401, 402],
        )
        self.assertEqual(json.loads(response.content)["statuses"], {"401": 1, "402": 0})

    def test_refresh_endpoint_unexpected_error_stays_json(self):
        """Незапланированный сбой — JSON 500, а не HTML-страница ошибки Django.

        HTML ломал клиентский парсер, и пользователь видел «сессия истекла».
        """
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.user, method="post",
            path="/ai/admin/arm/solve/refresh-task-statuses/",
            data=json.dumps({
                "course_id": 1450, "language_id": self.lang.id, "node_ids": [401],
            }),
            content_type="application/json",
        )
        request.session["external_session_id"] = "DLSID-TEST"
        with patch(
            "ai.admin.arm.refresh_statuses", side_effect=RuntimeError("boom"),
        ):
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "application/json")
        body = json.loads(response.content)
        self.assertFalse(body["ok"])
        self.assertIn("boom", body["message"])

class TaskRegistryTests(TestCase):
    """Auto-registration of DL tasks solved via the chat page."""

    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.other_lang = ProgrammingLanguage.objects.create(language_name="Python")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)

    def test_apply_dl_task_info_sets_truthy_fields_only(self):
        from ai.models import Task
        from ai.services import apply_dl_task_info
        t = Task.objects.create(node_id=1, name="old", statement="old stmt", task_id=11)
        apply_dl_task_info(t, {"taskId": 22, "name": "Новое название", "statement": "Новое условие"})
        self.assertEqual(t.task_id, 22)
        self.assertEqual(t.name, "Новое название")
        self.assertEqual(t.statement, "Новое условие")
        # Empty values must not clobber existing fields.
        apply_dl_task_info(t, {"taskId": None, "name": "", "statement": ""})
        self.assertEqual(t.task_id, 22)
        self.assertEqual(t.name, "Новое название")
        self.assertEqual(t.statement, "Новое условие")

    def test_ensure_task_creates_inactive_and_fills_from_dl(self):
        from ai.models import Task
        from ai.services import ensure_task
        dl_data = {"taskId": 777, "name": "Сумма", "statement": "Даны a и b, верните a+b"}
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(
                42, programming_language_id=self.lang.id, topic_id=self.topic.id, session_id="DLSID-1"
            )
        self.assertIsNotNone(task)
        self.assertEqual(task.node_id, 42)
        self.assertFalse(task.active)  # auto-registered tasks are inactive until operator readies them
        self.assertEqual(task.programming_language_id, self.lang.id)
        self.assertEqual(task.topic_id, self.topic.id)
        self.assertEqual(task.task_id, 777)
        self.assertEqual(task.name, "Сумма")
        self.assertEqual(task.statement, "Даны a и b, верните a+b")
        self.assertEqual(Task.objects.filter(node_id=42).count(), 1)

    def test_ensure_task_without_session_creates_without_dl(self):
        from ai.services import ensure_task
        with patch("ai.services.task_registry.fetch_task_info") as mocked:
            task = ensure_task(7, programming_language_id=self.lang.id, topic_id=self.topic.id, session_id=None)
        self.assertIsNotNone(task)
        self.assertFalse(task.active)
        self.assertEqual(task.name, "")
        self.assertEqual(task.statement, "")
        self.assertIsNone(task.task_id)
        mocked.assert_not_called()  # no DL fetch without a session

    def test_ensure_task_existing_updates_assignments_no_dl(self):
        from ai.models import Task, Topic
        from ai.services import ensure_task
        # Тема чужого языка не stale только если принадлежит целевому языку —
        # тогда перегадывание не нужно и DL-фэтч не требуется.
        other_topic = Topic.objects.create(topic_name_ru="Циклы", programming_language=self.other_lang)
        Task.objects.create(
            node_id=9, name="exists", statement="stmt", task_id=5,
            programming_language=self.other_lang, topic=other_topic, file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info") as mocked:
            task = ensure_task(
                9, programming_language_id=self.other_lang.id, topic_id=None, session_id="DLSID"
            )
        self.assertEqual(task.node_id, 9)
        # Local assignments refreshed to the latest solve request; active unchanged.
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertTrue(task.active)
        # No DL fetch for an already-existing task with a language-consistent topic.
        mocked.assert_not_called()

    def test_ensure_task_reguesses_stale_topic_from_new_language(self):
        """Тема per-языковая: задача, зарегистрированная прогоном на Pascal,
        хранит Pascal-тему. Прогон на Python должен перегадать тему из path
        (тема = имя папки DL) с фильтром по языку — иначе резолв привязки
        уходит как (Python, Pascal-тема) и точная привязка не находится."""
        from ai.models import Task, Topic
        from ai.services import ensure_task
        py_topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.other_lang)
        Task.objects.create(
            node_id=9, name="exists", statement="stmt", task_id=5,
            programming_language=self.lang, topic=self.topic, file_extension=".pas", active=True,
        )
        dl_data = {
            "taskId": 5, "name": "exists", "statement": "stmt",
            "path": "Программирование\\Линейные\\Задача1",
        }
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data) as mocked:
            task = ensure_task(9, programming_language_id=self.other_lang.id, session_id="DLSID")
        mocked.assert_called_once()  # stale-тема требует фэтча: path нужен для перегадывания
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, py_topic.id)
        self.assertTrue(task.active)

    def test_ensure_task_clears_stale_topic_when_missing_in_language(self):
        """В целевом языке темы с таким названием нет: чужая тема хуже
        отсутствующей — сбрасываем, резолв привязки честно уйдёт «на весь язык»."""
        from ai.models import Task
        from ai.services import ensure_task
        Task.objects.create(
            node_id=9, name="exists", statement="stmt", task_id=5,
            programming_language=self.lang, topic=self.topic, file_extension=".pas", active=True,
        )
        # «Линейные» под Python не заведена; в path нет keyword-тем.
        dl_data = {
            "taskId": 5, "name": "exists", "statement": "stmt",
            "path": "Программирование\\Линейные\\Задача1",
        }
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(9, programming_language_id=self.other_lang.id, session_id="DLSID")
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertIsNone(task.topic_id)
        self.assertTrue(task.active)

    def test_guess_topic_from_path_is_language_scoped(self):
        """Два Topic с одинаковым topic_name_ru под разными языками (курс
        «[Ассемблер i8086, C-MPA]»): с языком ищем только в нём; без языка —
        прежнее поведение. Чужой язык не подставляется никогда."""
        from ai.models import Topic
        from ai.services.task_registry import _guess_topic_from_path
        Topic.objects.create(topic_name_ru="Линейные", programming_language=self.other_lang)
        third_lang = ProgrammingLanguage.objects.create(language_name="C++")
        path = "Программирование\\Линейные\\Задача1"
        self.assertEqual(
            _guess_topic_from_path(path, programming_language_id=self.lang.id).id,
            self.topic.id,
        )
        self.assertEqual(
            _guess_topic_from_path(path, programming_language_id=self.other_lang.id).programming_language_id,
            self.other_lang.id,
        )
        # В языке C++ темы «Линейные» нет — None, а не чужая тема.
        self.assertIsNone(_guess_topic_from_path(path, programming_language_id=third_lang.id))
        # Без языка — прежнее поведение: какой-то из одноимённых Topic.
        self.assertIsNotNone(_guess_topic_from_path(path))

    def test_ensure_task_swallows_dl_errors(self):
        from ai.services import ensure_task
        from ai.integrations.dl_api_client import DLApiError
        with patch("ai.services.task_registry.fetch_task_info", side_effect=DLApiError("boom")):
            task = ensure_task(100, programming_language_id=self.lang.id, topic_id=None, session_id="DLSID")
        # Task still created; DL fields just left blank. No exception propagated.
        self.assertIsNotNone(task)
        self.assertEqual(task.node_id, 100)
        self.assertEqual(task.name, "")

    def test_ensure_task_never_raises(self):
        from ai.services import ensure_task
        with patch("ai.models.Task.objects.get_or_create", side_effect=RuntimeError("db down")):
            result = ensure_task(200, session_id="DLSID")
        self.assertIsNone(result)  # registration must never break the chat

class TaskModelTests(TestCase):
    """Task model basics (DL task reference for batch-solve ARM)."""

    def test_node_id_unique_and_str(self):
        from django.db import transaction
        from ai.models import Task
        Task.objects.create(node_id=12345, name="Сумма двух чисел")
        # Wrap the expected unique violation in a savepoint so the TestCase's
        # outer transaction is not left broken for subsequent tests.
        with transaction.atomic():
            with self.assertRaises(Exception):
                Task.objects.create(node_id=12345)
        t = Task.objects.get(node_id=12345)
        self.assertEqual(str(t), "Сумма двух чисел")
        t2 = Task.objects.create(node_id=99)
        self.assertEqual(str(t2), "DL #99")

    def test_active_default_true(self):
        from ai.models import Task
        t = Task.objects.create(node_id=555)
        self.assertTrue(t.active)

class TaskTreePathTests(TestCase):
    """Путь задачи в дереве DL (Task.tree_path) — источник честной темы."""

    def test_apply_dl_task_info_fills_tree_path(self):
        from ai.models import Task
        from ai.services.task_registry import apply_dl_task_info
        task = Task.objects.create(node_id=6301, name="Задача")
        apply_dl_task_info(task, {"path": "Курс\\Папка\\Задача", "name": "Задача"})
        self.assertEqual(task.tree_path, "Курс\\Папка\\Задача")

    def test_tree_path_map_from_cached_course_tree(self):
        """Пути строятся из закэшированного дерева курса (без запросов к DL)."""
        from django.core.cache import cache
        from ai.services.task_registry import dl_tree_path_map
        cache.set("ai:dl_tree:1450", {
            "tree": [{
                "nodeId": 1, "name": "Курс", "isFolder": True,
                "children": [
                    {"nodeId": 2, "name": "Папка", "isFolder": True,
                     "children": [{"nodeId": 3, "name": "Задача", "isFolder": False}]},
                ],
            }],
            "task_count": 1,
        })
        paths = dl_tree_path_map(1450)
        self.assertEqual(paths.get("3"), "Курс\\Папка\\Задача")
        self.assertEqual(dl_tree_path_map(999), {})

    def test_topic_guess_ignores_task_name_segment(self):
        """Имя задачи — не тема: задача «Сумма цифр числа» не должна давать
        тему «Цифры числа» (темы — это ПАПКИ дерева)."""
        from ai.models import ProgrammingLanguage, Topic
        from ai.services.task_registry import _guess_topic_from_path
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(topic_name_ru="Цифры числа", programming_language=lang)
        # Путь с папкой «Цифры числа» — тема находится.
        self.assertEqual(
            _guess_topic_from_path("Курс\\Цифры числа\\Сумма цифр числа", lang.id).id,
            topic.id,
        )
        # Путь, где «Цифры числа» — только имя задачи: темы быть не должно.
        self.assertIsNone(
            _guess_topic_from_path("Курс\\Сумма цифр числа", lang.id),
        )

class TaskSolutionListTests(_AdminViewRequestMixin, TestCase):
    """Кастомный список «Решённые задачи»: название задачи (ссылка в DL по
    клику) с припиской — путь в дереве задач DL (tree_path), имя языка
    вместо сырого id, дата МСК, промпт юзера; без фильтров (в кэш
    попадают только passed) — работает поиск."""

    def setUp(self):
        self.factory = RequestFactory()

    def _admin(self):
        from ai.admin.models import TaskSolutionAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import TaskSolution
        return TaskSolutionAdmin(TaskSolution, ai_admin_site)

    def _view(self, su, params=None):
        request = self._admin_request(su, path="/ai/admin/ai/tasksolution/", data=params or {})
        return self._admin().changelist_view(request)

    def test_changelist_rows(self):
        from ai.models import ProgrammingLanguage, Task

        su = get_user_model().objects.create_user(
            username="sol-su", password="x", is_superuser=True, is_staff=True,
        )
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        Task.objects.create(node_id=9001, task_id=9101, name="Сумма чисел", statement="x")
        TaskSolution.objects.create(
            task_node_id=9001, programming_language_id=lang.pk, course_id=1450,
            file_extension=".pas", code="begin end.",
            verdict=TaskSolution.VERDICT_PASSED,
            topic_name="Линейные", prompt_name="Реши задачу",
            external_user_id="4242",
            tree_path="Программирование\\Линейные\\Сумма чисел",
        )
        response = self._view(su)
        self.assertEqual(response.status_code, 200)
        rows = response.context_data["sol_rows"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["task_name"], "Сумма чисел")
        self.assertEqual(row["task_url"], "https://dl.gsu.by/task.jsp?nid=9001&cid=1450")
        self.assertEqual(row["tree_path"], "Программирование\\Линейные\\Сумма чисел")
        self.assertEqual(row["lang_name"], "Pascal")
        self.assertEqual(row["prompt_name"], "Реши задачу")
        self.assertRegex(row["date"], r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}")

    def test_task_without_course_links_default_tree(self):
        """Без известного курса (старые записи) cid всё равно ставится:
        DL_DEFAULT_COURSE_ID — единственное дерево задач DL (приписка
        &cid=<дерево> в конце ссылки не должна пропадать)."""
        su = get_user_model().objects.create_user(
            username="sol-su2", password="x", is_superuser=True, is_staff=True,
        )
        TaskSolution.objects.create(
            task_node_id=9002, programming_language_id=None,
            code="x", verdict=TaskSolution.VERDICT_FAILED,
        )
        response = self._view(su)
        rows = response.context_data["sol_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["task_url"], "https://dl.gsu.by/task.jsp?nid=9002&cid=1450")
        self.assertEqual(rows[0]["task_name"], "Задача #9002")

    def test_search_filters_rows(self):
        """Поиск (без list_filter — в кэш попадают только passed) работает."""
        su = get_user_model().objects.create_user(
            username="sol-su3", password="x", is_superuser=True, is_staff=True,
        )
        TaskSolution.objects.create(
            task_node_id=9003, verdict=TaskSolution.VERDICT_PASSED, code="ok",
            prompt_name="Реши задачу",
        )
        TaskSolution.objects.create(
            task_node_id=9004, verdict=TaskSolution.VERDICT_PASSED, code="no",
            prompt_name="Другой промпт",
        )
        response = self._view(su, params={"q": "Реши задачу"})
        rows = response.context_data["sol_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["obj"].task_node_id, 9003)

class TaskAdminChangelistReturnTests(TestCase):
    """Правка таска в админке: возврат в список — на ту же страницу.

    Django сохраняет только фильтры (``_changelist_filters``) и выбрасывает
    номер страницы → после правки оператора выкидывало наверх (на 1-ю
    страницу списка). Номер страницы приходит в querystring формы правки
    (``p``) — возвращаем весь исходный querystring.
    """

    def _request(self, user, path, data=None):
        from django.contrib.messages.middleware import MessageMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware

        request = RequestFactory().post(path, data=data or {})
        SessionMiddleware(lambda req: None).process_request(request)
        MessageMiddleware(lambda req: None).process_request(request)
        request.user = user
        request._dont_enforce_csrf_checks = True
        return request

    def test_response_change_keeps_page_and_filters(self):
        from ai.admin.models import TaskAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import Task

        su = get_user_model().objects.create_superuser(
            username="task_changelist_admin", password="x", email="t2@a.com",
        )
        task = Task.objects.create(
            node_id=4242, name="Задача", statement="Условие", file_extension=".pas",
        )
        task_admin = TaskAdmin(Task, ai_admin_site)
        request = self._request(
            su,
            f"/ai/admin/ai/task/{task.pk}/change/?p=3&_changelist_filters=abc",
        )
        resp = task_admin.response_change(request, task)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("p=3", resp["Location"])
        self.assertIn("_changelist_filters=abc", resp["Location"])

class TestSolutionOnDlTests(SimpleTestCase):
    """``_test_solution_on_dl``: на любой отказ send-solution (400/500/…)
    пробует taskId вместо nodeId (гипотеза пользователя: «с твоим nodeId —
    доступ запрещён») и при успехе падает в поллинг. Старая подсказка
    «язык выбран неверно» и хардкод «(400)» в финальном тексте удалены."""

    def test_400_falls_back_to_task_id_and_polls(self):
        from ai.runners import arm_runner
        from ai.integrations.dl_api_client import DLServerError

        calls = []

        def fake_send(session_id, node_id, code, file_extension, course_id=0, **kw):
            calls.append(node_id)
            if node_id == 2606747:
                raise DLServerError(
                    "send-solution(nodeId=2606747, fileExtension='.mpc', "
                    "codeLen=111, codeHead='...'): DL API вернул ошибку "
                    "(код 400): Bad Request"
                )
            # taskId принят
            return {"queueId": 42, "message": "ok"}

        def fake_poll(session_id, queue_id):
            return {"isFinished": True, "comment": "Все тесты успешно пройдены"}

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", fake_send), \
                patch("ai.integrations.dl_api_client.get_solution_result_from_dl", fake_poll):
            res = arm_runner._test_solution_on_dl(
                "SID", 2606747, "code...", ".mpc",
                max_polls=1, poll_interval=0, task_id=2001,
            )
        # Сначала nodeId, затем taskId.
        self.assertEqual(calls, [2606747, 2001])
        self.assertEqual(res["queue_id"], 42)
        self.assertEqual(res["submit_error"], "")
        self.assertEqual(res["verdict"], "solved")
        self.assertEqual(res["comment"], "Все тесты успешно пройдены")

    def test_500_falls_back_to_task_id_and_polls(self):
        from ai.runners import arm_runner
        from ai.integrations.dl_api_client import DLServerError

        calls = []

        def fake_send(session_id, node_id, code, file_extension, course_id=0, **kw):
            calls.append(node_id)
            if node_id == 2606747:
                raise DLServerError(
                    "send-solution(nodeId=2606747, fileExtension='.i86', "
                    "codeLen=111, codeHead='...'): Ошибка сервера DL (код 500)"
                )
            # taskId принят
            return {"queueId": 7, "message": "ok"}

        def fake_poll(session_id, queue_id):
            return {"isFinished": True, "comment": "Задача решена неправильно"}

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", fake_send), \
                patch("ai.integrations.dl_api_client.get_solution_result_from_dl", fake_poll):
            res = arm_runner._test_solution_on_dl(
                "SID", 2606747, "code...", ".i86",
                max_polls=1, poll_interval=0, task_id=2001,
            )
        # 500 — тоже повод попробовать taskId (раньше fallback был только на 400).
        self.assertEqual(calls, [2606747, 2001])
        self.assertEqual(res["queue_id"], 7)
        self.assertEqual(res["submit_error"], "")
        self.assertEqual(res["verdict"], "failed")

    def test_400_both_ids_rejected_reports_honest_error(self):
        from ai.runners import arm_runner
        from ai.integrations.dl_api_client import DLServerError

        def fake_send(session_id, node_id, code, file_extension, course_id=0, **kw):
            raise DLServerError(
                f"send-solution(nodeId={node_id}, fileExtension='.mpc', "
                f"codeLen=111, codeHead='...'): DL API вернул ошибку "
                f"(код 400): Bad Request"
            )

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", fake_send):
            res = arm_runner._test_solution_on_dl(
                "SID", 2606747, "code...", ".mpc", task_id=2001,
            )
        self.assertEqual(res["queue_id"], 0)
        self.assertIn("код 400", res["submit_error"])
        # Оба идентификатора видны оператору для проверки вручную.
        self.assertIn("nodeId=2606747", res["submit_error"])
        self.assertIn("taskId=2001", res["submit_error"])
        # Старая неверная подсказка о языке удалена.
        self.assertNotIn("язык выбран неверно", res["submit_error"])
        # Хардкод «(400)» в финальной фразе удалён — реальный код отказа
        # виден выше, в тексте исключения.
        self.assertNotIn("отправку решения (400)", res["submit_error"])
        self.assertIn("DL отклонил отправку решения", res["submit_error"])

    def test_400_without_task_id_skips_fallback(self):
        from ai.runners import arm_runner
        from ai.integrations.dl_api_client import DLServerError

        calls = []

        def fake_send(session_id, node_id, code, file_extension, course_id=0, **kw):
            calls.append(node_id)
            raise DLServerError(
                f"send-solution(nodeId={node_id}, ...): DL API вернул ошибку "
                f"(код 400): Bad Request"
            )

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", fake_send):
            res = arm_runner._test_solution_on_dl(
                "SID", 2606747, "code...", ".cpp", task_id=0,
            )
        # Без taskId fallback не делается — ровно один вызов (по nodeId).
        self.assertEqual(calls, [2606747])
        self.assertEqual(res["queue_id"], 0)
        self.assertIn("код 400", res["submit_error"])
