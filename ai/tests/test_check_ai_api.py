import json
from datetime import timedelta
from io import BytesIO
from struct import pack
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile
from zlib import crc32

from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ai.admin.batch_check import _is_program, _result_tree, _suspicious_files
from ai.models import AICheckBatch, AICheckBatchFile, AIRequestLog
from ai.services.check_ai_queue import process_next_file
from ai.services.similar_check import Match
from ai.services.solution_cache import CACHE_SERVE_LOG_MESSAGE


def _rar(files):
    """Небольшой RAR4 с записями без сжатия для проверки реального чтения."""
    def header(kind, flags=0, payload=b""):
        data = pack("<BHH", kind, flags, len(payload) + 7) + payload
        return pack("<H", crc32(data) & 0xffff) + data

    archive = bytearray(b"Rar!\x1a\x07\x00" + header(0x73, payload=bytes(6)))
    for path, content in files:
        name = path.encode("ascii")
        info = pack("<IIBIIBBHI", len(content), len(content), 3, crc32(content), 0, 20, 0x30,
                    len(name), 0o100644)
        archive.extend(header(0x74, 0x8000, info + name))
        archive.extend(content)
    archive.extend(header(0x7b))
    return SimpleUploadedFile("solutions.rar", bytes(archive))


def _zip(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content in files:
            archive.writestr(path, content)
    return SimpleUploadedFile("solutions.zip", buffer.getvalue())


@override_settings(DL_CHECK_AI_TOKEN="test-dl-check-ai")
class CheckAiApiTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer test-dl-check-ai"}

    @override_settings(DL_CHECK_AI_TOKEN="")
    def test_api_index_lists_commands_without_credentials(self):
        url = reverse("dl_check_ai_index")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["commands"][0]["path"], reverse("dl_check_ai_single"))
        self.assertRedirects(self.client.get(url.rstrip("/")), url, status_code=301)

    @patch("ai.admin.check_ai.check_text")
    def test_single_accepts_solution_id_and_returns_score_without_browser_session(self, check):
        url = reverse("dl_check_ai_single")
        data = {"solution_id": 765, "text": "print(123)"}
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 401)
        check.assert_not_called()
        check.return_value = {"ai_percent": 20, "ai_assisted_percent": 5, "human_percent": 75}
        response = self.client.post(url, data, content_type="application/json", **self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["solution_id"], "765")
        self.assertEqual(response.json()["ai_percent"], 20)
        self.assertTrue(response.json()["short_input"])
        self.assertEqual(AICheckBatch.objects.get(pk=response.json()["check_id"]).checker_name, "DL")
        response = self.client.post(url, {
            "solution_id": "766", "file": SimpleUploadedFile("main.cpp", b"int main() {}"),
        }, **self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["solution_id"], "766")
        check.assert_called_with("int main() {}")

    @patch("ai.admin.check_ai.check_text")
    def test_single_accepts_five_mib_in_json_and_uploaded_files(self, check):
        check.return_value = {"ai_percent": 20, "ai_assisted_percent": 5, "human_percent": 75}
        url = reverse("dl_check_ai_single")
        limit = 5 * 1024 * 1024
        source = ("int x;\n" * (limit // 7 + 1))[:limit]

        for content_type in ("application/json", "multipart/form-data"):
            with self.subTest(content_type=content_type):
                check.reset_mock()

                def submit(text):
                    if content_type == "application/json":
                        return self.client.post(url, {"solution_id": "767", "text": text},
                                                content_type=content_type, **self.auth)
                    return self.client.post(url, {
                        "solution_id": "767", "file": SimpleUploadedFile("main.cpp", text.encode("utf-8")),
                    }, **self.auth)

                self.assertEqual(submit(source).status_code, 200)
                self.assertEqual(len(check.call_args.args[0]), limit)
                response = submit(source + "x")
                self.assertEqual(response.status_code, 413)
                self.assertIn("5 МиБ", response.json()["error"])
                self.assertEqual(check.call_count, 1)

    def test_single_rejects_archive_and_points_to_batch_check(self):
        response = self.client.post(reverse("dl_check_ai_single"), {
            "solution_id": "900", "file": _zip([
                ("src/main.py", b"print(1)\n"),
                ("src/util.py", b"print(2)\n"),
            ]),
        }, **self.auth)
        self.assertEqual(response.status_code, 400)
        message = response.json()["errors"]["__all__"][0]["message"]
        self.assertIn("один файл", message)
        self.assertIn("пакетной проверкой", message)

    def test_archive_with_unsafe_path_is_rejected(self):
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([("../evil.py", b"print(1)")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 400)

    @patch("ai.services.check_ai_queue.check_text")
    def test_batch_accepts_zip_archive(self, check):
        check.return_value = {"ai_percent": 10, "ai_assisted_percent": 0, "human_percent": 90}
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([("alice/main.cpp", b"int main() {}"), ("readme.txt", b"names")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["total"], 1)
        batch = AICheckBatch.objects.get(api_id=response.json()["batch_id"])
        self.assertEqual(batch.skipped_count, 1)
        self.assertEqual(batch.files.get().relative_path, "alice/main.cpp")
        self.assertTrue(process_next_file())
        self.assertEqual(check.call_args.args[0], "int main() {}")

    @patch("ai.services.check_ai_queue.check_text")
    def test_batch_confirmed_match_skips_pangram(self, check):
        source = "int main() { int a = 1; return a; }"
        AIRequestLog.objects.create(
            sent_at=timezone.now() - timedelta(minutes=5),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            external_user_id="123",
            username="ivanov",
            user_full_name="Иванов Иван",
            task_node_id=42,
            model_names=["Web_DeepSeek"],
            response_text="```c\n" + source + "\n```",
        )
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([("group/student(uid=123,qid=456).g131", source.encode())]),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertTrue(process_next_file())
        check.assert_not_called()
        item = AICheckBatchFile.objects.get()
        self.assertEqual(item.status, AICheckBatchFile.Status.DONE)
        self.assertTrue(item.result["similar_confirmed"])
        self.assertTrue(item.result["pangram_skipped"])
        self.assertEqual(item.result["similar_percent"], 100.0)
        self.assertNotIn("ai_percent", item.result)
        self.assertTrue(item.is_suspicious)
        self.assertTrue(AICheckBatchFile.objects.filter(result__similar_confirmed=True).exists())
        self.assertIn(item.pk, list(_suspicious_files().values_list("pk", flat=True)))
        tree = _result_tree(list(AICheckBatchFile.objects.all()))
        self.assertEqual(tree["folders"][0]["confirmed_count"], 1)
        self.assertEqual(
            self.client.get(response.json()["results_url"], {"format": "json"}, **self.auth).json(),
            [{"id": "uid=123,qid=456", "status": "done", "percent_ai": None,
              "similar_confirmed": True}],
        )
        html = render_to_string("admin/ai/_check_ai_scores.html", {"result": item.result, "compact": True})
        self.assertIn("Совпало с ответом DL.AI", html)

    @patch("ai.services.check_ai_queue.check_text")
    def test_batch_details_keep_file_identity_and_the_time_of_the_matching_answer(self, check):
        source = "int main() { int a = 1; return a; }"
        # This submission predates the fallback search over the last 30 days.
        submitted_at = timezone.now() - timedelta(days=40)
        answer_at = submitted_at - timedelta(minutes=9)
        AIRequestLog.objects.create(
            sent_at=answer_at, status=AIRequestLog.STATUS_SUCCESS, mode=AIRequestLog.MODE_SOLVE,
            external_user_id="123", user_full_name="Иванов Иван", task_node_id=42,
            response_text="\x60\x60\x60c\n" + source + "\n\x60\x60\x60",
        )
        matched_path = "789/solution (uid=123,qid=456).gc4"
        other_path = "790/solution (uid=123,qid=456).gc4"
        check.return_value = {"ai_percent": 0.0}
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([(matched_path, source.encode()), (other_path, b"int x;")]),
            "file_context": json.dumps({path: {
                "user_id": 123, "task_node_id": 42, "submitted_at": submitted_at.isoformat(),
            } for path in (matched_path, other_path)}),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        results_url = response.json()["results_url"]
        self.assertEqual(self.client.get(results_url, {"format": "details"}, **self.auth).status_code, 409)
        self.assertTrue(process_next_file())
        self.assertTrue(process_next_file())
        check.assert_called_once()
        details = self.client.get(results_url, {"format": "details"}, **self.auth).json()
        outcomes = {item["path"]: item["result"] for item in details["files"]}
        self.assertEqual(set(outcomes), {matched_path, other_path})
        match = outcomes[matched_path]
        self.assertTrue(match["similar_confirmed"])
        self.assertEqual(match["similar_author"], "Иванов Иван")
        self.assertEqual(match["similar_sent_at"], answer_at.isoformat())
        self.assertEqual(match["similar_delta_seconds"], -540)
        self.assertNotIn("ai_percent", match)
        self.assertEqual(outcomes[other_path]["ai_percent"], 0.0)

    def test_batch_rejects_context_for_the_wrong_archive_path(self):
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([("one/main.cpp", b"int main() {}")]),
            "file_context": json.dumps({"two/main.cpp": {"user_id": 123}}),
        }, **self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AICheckBatch.objects.exists())

    @patch("ai.services.check_ai_queue.check_text")
    def test_batch_without_uid_still_uses_pangram(self, check):
        check.return_value = {"ai_percent": 12.0, "ai_assisted_percent": 0.0, "human_percent": 88.0}
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _zip([("main.g131", b"int main() { return 0; }")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertTrue(process_next_file())
        check.assert_called_once()
        self.assertEqual(AICheckBatchFile.objects.get().result["ai_percent"], 12.0)

    @patch("ai.services.check_ai_queue.check_text")
    def test_rar_is_queued_once_and_zip_matches_paths_including_repeated_filenames(self, check):
        first_source = " ".join(["first"] * 50)
        files = [("alice/main.cpp", first_source.encode()), ("bob/main.cpp", b"second"), ("notes.txt", b"skip")]
        url = reverse("dl_check_ai_batch")
        request_id = str(uuid4())
        response = self.client.post(url, {"archive": _rar(files), "request_id": request_id}, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        batch = response.json()
        self.assertEqual(batch["batch_id"], request_id)
        self.assertEqual(batch["total"], 3)
        self.assertEqual(self.client.get(batch["results_url"], **self.auth).status_code, 409)
        self.assertEqual(self.client.get(batch["results_url"], {"format": "json"}, **self.auth).status_code, 409)
        repeated = self.client.post(url, {"archive": _rar(files), "request_id": request_id}, **self.auth)
        self.assertEqual(repeated.json()["batch_id"], request_id)
        self.assertEqual(AICheckBatch.objects.count(), 1)

        check.side_effect = [
            {"ai_percent": 20, "ai_assisted_percent": 0, "human_percent": 80},
            {"ai_percent": 90, "ai_assisted_percent": 0, "human_percent": 10},
        ]
        self.assertTrue(process_next_file())
        self.assertTrue(process_next_file())
        self.assertFalse(process_next_file())
        self.assertEqual([call.args[0] for call in check.call_args_list], [first_source, "second"])

        status = self.client.get(batch["status_url"], **self.auth).json()
        self.assertEqual((status["status"], status["finished"], status["failed"]), ("done", 3, 1))
        response = self.client.get(batch["results_url"], **self.auth)
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(b"".join(response.streaming_content))) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            results = {item["path"]: json.loads(archive.read(item["result_file"])) for item in manifest["files"]}
        self.assertEqual(results["alice/main.cpp"]["result"]["ai_percent"], 20)
        self.assertEqual(results["bob/main.cpp"]["result"]["ai_percent"], 90)
        self.assertEqual(results["notes.txt"]["status"], "error")
        self.assertEqual(results["alice/main.cpp"]["path"], "alice/main.cpp")
        response = self.client.get(batch["results_url"], {"format": "json"}, **self.auth)
        self.assertEqual(response.json(), [
            {"id": "alice", "status": "done", "percent_ai": 20, "similar_confirmed": False},
            {"id": "bob", "status": "insufficient_data", "percent_ai": 90, "similar_confirmed": False},
            {"id": "notes.txt", "status": "error", "percent_ai": None, "similar_confirmed": False},
        ])

    def test_json_uses_full_paths_if_multiple_files_share_a_folder(self):
        batch = AICheckBatch.objects.create(api_id=uuid4())
        for path in ("old/subfolder/a.py", "old/subfolder/b.py"):
            batch.files.create(relative_path=path, checked_at=timezone.now(), status=AICheckBatchFile.Status.ERROR)

        url = reverse("dl_check_ai_batch_results", args=[batch.api_id])
        response = self.client.get(url, {"format": "json"}, **self.auth)
        self.assertEqual([item["id"] for item in response.json()], ["old/subfolder/a.py", "old/subfolder/b.py"])

    @patch("ai.services.check_ai_queue.check_text")
    def test_binary_prd_keeps_uid_qid_without_a_fake_score(self, check):
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _rar([("student(uid=123,qid=456).prd", b"HLCCAD Project file\x00"),
                             ("readme.txt", b"list")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["total"], 1)
        results_url = response.json()["results_url"]
        self.assertEqual(self.client.get(results_url, {"format": "json"}, **self.auth).json(), [
            {"id": "uid=123,qid=456", "status": "error", "percent_ai": None,
             "similar_confirmed": False},
        ])
        check.assert_not_called()

    def test_dl_text_extensions_are_queued_and_keep_uid_qid(self):
        for extension in ("g131", "g131x64", "g142", "ppw26"):
            self.assertTrue(_is_program(f"student(uid=123,qid=456).{extension}"))
        response = self.client.post(reverse("dl_check_ai_batch"), {
            "archive": _rar([("student(uid=123,qid=456).g131", b"int main() { return 0; }"),
                             ("student(uid=123,qid=457).ppw26", b"begin writeln(1); end."),
                             ("readme.txt", b"names")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["total"], 2)
        batch = AICheckBatch.objects.get(api_id=response.json()["batch_id"])
        self.assertEqual(batch.skipped_count, 1)
        self.assertEqual(set(batch.files.values_list("source_text", flat=True)),
                         {"int main() { return 0; }", "begin writeln(1); end."})
        batch.files.update(status=AICheckBatchFile.Status.ERROR, checked_at=timezone.now())
        response = self.client.get(response.json()["results_url"], {"format": "json"}, **self.auth)
        self.assertEqual({item["id"] for item in response.json()},
                         {"uid=123,qid=456", "uid=123,qid=457"})

    def test_invalid_archive_is_rejected_and_admin_batches_are_not_exposed(self):
        url = reverse("dl_check_ai_batch")
        archive = _rar([("dir/main.cpp", b"a"), ("dir/main.cpp", b"b")])
        self.assertEqual(self.client.post(url, {"archive": archive}, **self.auth).status_code, 400)
        self.assertEqual(AICheckBatch.objects.count(), 0)
        local_batch = AICheckBatch.objects.create(submission_id=uuid4())
        status_url = reverse("dl_check_ai_batch_status", args=[local_batch.submission_id])
        self.assertEqual(self.client.get(status_url, **self.auth).status_code, 404)


@override_settings(DL_CHECK_AI_TOKEN="test-dl-check-ai")
class CheckAiSimilarApiTests(TestCase):
    SOURCE = "int main() { int a = 1; return a; }"

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer test-dl-check-ai"}
        self.now = timezone.now()

    def _log(self, **overrides):
        data = {
            "sent_at": self.now - timedelta(minutes=10),
            "status": AIRequestLog.STATUS_SUCCESS,
            "mode": AIRequestLog.MODE_SOLVE,
            "external_user_id": "123",
            "username": "ivanov",
            "user_full_name": "Иванов Иван",
            "task_node_id": 42,
            "model_names": ["Web_DeepSeek"],
            "response_text": "```c\n" + self.SOURCE + "\n```",
        }
        data.update(overrides)
        return AIRequestLog.objects.create(**data)

    def test_confirmed_match_skips_pangram(self):
        self._log()
        with patch("ai.api.check_ai.run_single_check") as run:
            response = self.client.post(reverse("dl_check_ai_single"), {
                "solution_id": "777", "text": self.SOURCE, "task_node_id": 42,
                "user_id": "123", "submitted_at": int(self.now.timestamp()),
            }, content_type="application/json", **self.auth)
            run.assert_not_called()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["similar_confirmed"])
        self.assertTrue(body["pangram_skipped"])
        self.assertNotIn("ai_percent", body)
        self.assertNotIn("check_id", body)
        self.assertEqual(body["similar_percent"], 100.0)
        self.assertFalse(AICheckBatch.objects.exists())

    def test_weak_match_still_runs_pangram(self):
        match = Match(
            log_id=1, percent=55.0, kind="copy", sent_at=self.now, delta_seconds=-60,
            author="Петров Пётр", username="petrov", model="Web_DeepSeek", mode="solve",
            task_node_id=42, same_task=True, same_user=True)
        with patch("ai.api.check_ai.find_matches", return_value=[match]), \
                patch("ai.api.check_ai.run_single_check",
                      return_value=(Mock(pk=5), {"ai_percent": 10.0, "human_percent": 90.0}, None, 200)) as run:
            response = self.client.post(reverse("dl_check_ai_single"), {
                "solution_id": "777", "text": self.SOURCE, "task_node_id": 42,
                "user_id": "123", "submitted_at": int(self.now.timestamp()),
            }, content_type="application/json", **self.auth)
        run.assert_called_once()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertFalse(body["similar_confirmed"])
        self.assertEqual(body["similar_percent"], 55.0)
        self.assertEqual(body["ai_percent"], 10.0)

    def _post(self, **overrides):
        data = {
            "solution_id": "777",
            "text": self.SOURCE,
            "task_node_id": 42,
            "user_id": "123",
            "submitted_at": int(self.now.timestamp()),
        }
        data.update(overrides)
        return self.client.post(reverse("dl_check_ai_similar"), data,
                                content_type="application/json", **self.auth)

    def test_exact_copy_of_recent_answer_is_found(self):
        log = self._log()
        response = self._post()
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["solution_id"], "777")
        match = payload["matches"][0]
        self.assertEqual(match["log_id"], log.pk)
        self.assertEqual(match["percent"], 100.0)
        self.assertEqual(match["kind"], "exact")
        self.assertTrue(match["same_task"])
        self.assertTrue(match["same_user"])
        self.assertLess(match["delta_seconds"], 0)
        self.assertEqual(match["author"], "Иванов Иван")
        self.assertEqual(match["model"], "Web_DeepSeek")

    def test_renamed_variables_are_recognized_by_structure(self):
        answer = "int main() { int x = 11; int y = 22; return x + y; }"
        submitted = "int main() { int first = 11; int second = 22; return first + second; }"
        self._log(response_text=answer)
        response = self._post(text=submitted)
        self.assertEqual(response.status_code, 200, response.content)
        match = response.json()["matches"][0]
        self.assertEqual(match["kind"], "structure")
        self.assertEqual(match["percent"], 100.0)

    def test_time_window_finds_answer_of_another_account(self):
        log = self._log(external_user_id="999", username="petrov",
                        user_full_name="Петров Пётр", task_node_id=99)
        response = self._post()
        self.assertEqual(response.status_code, 200, response.content)
        match = response.json()["matches"][0]
        self.assertEqual(match["log_id"], log.pk)
        self.assertFalse(match["same_task"])
        self.assertFalse(match["same_user"])

    def test_answer_outside_time_window_is_ignored(self):
        self._log(sent_at=self.now - timedelta(hours=3), task_node_id=99, external_user_id="999")
        response = self._post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["matches"], [])

    def test_cache_served_solutions_are_not_matches(self):
        self._log(message=CACHE_SERVE_LOG_MESSAGE)
        response = self._post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["matches"], [])

    def test_accepts_multipart_file_with_context(self):
        log = self._log()
        response = self.client.post(reverse("dl_check_ai_similar"), {
            "solution_id": "778",
            "file": SimpleUploadedFile("main.cpp", self.SOURCE.encode("utf-8")),
            "task_node_id": "42",
            "user_id": "123",
            "submitted_at": str(int(self.now.timestamp())),
        }, **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["matches"][0]["log_id"], log.pk)

    def test_check_id_reuses_stored_text_without_a_second_upload(self):
        log = self._log()
        with patch("ai.admin.check_ai.check_text") as check:
            check.return_value = {"ai_percent": 20, "ai_assisted_percent": 5, "human_percent": 75}
            single = self.client.post(reverse("dl_check_ai_single"), {
                "solution_id": "777", "text": self.SOURCE,
            }, content_type="application/json", **self.auth)
        self.assertEqual(single.status_code, 200, single.content)
        response = self.client.post(reverse("dl_check_ai_similar"), {
            "solution_id": "777",
            "check_id": single.json()["check_id"],
            "task_node_id": 42,
            "user_id": "123",
            "submitted_at": int(self.now.timestamp()),
        }, content_type="application/json", **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["matches"][0]["log_id"], log.pk)

    def test_check_id_must_point_to_a_stored_single_check(self):
        response = self.client.post(reverse("dl_check_ai_similar"), {
            "solution_id": "777", "check_id": 999999,
            "task_node_id": 42, "user_id": "123",
        }, content_type="application/json", **self.auth)
        self.assertEqual(response.status_code, 404)
        response = self.client.post(reverse("dl_check_ai_similar"), {
            "solution_id": "777", "check_id": "abc",
            "task_node_id": 42, "user_id": "123",
        }, content_type="application/json", **self.auth)
        self.assertEqual(response.status_code, 400)

    def test_requires_dl_token(self):
        response = self.client.post(reverse("dl_check_ai_similar"), {
            "solution_id": "1", "text": self.SOURCE,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_requires_at_least_one_context_key(self):
        response = self._post(task_node_id=None, user_id="", submitted_at=None)
        self.assertEqual(response.status_code, 400)
        self.assertIn("task_node_id", response.json()["error"])

    def test_invalid_submitted_at_is_rejected(self):
        response = self._post(submitted_at="not-a-date")
        self.assertEqual(response.status_code, 400)
        self.assertIn("submitted_at", response.json()["error"])
