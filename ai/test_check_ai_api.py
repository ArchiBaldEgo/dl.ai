import json
from io import BytesIO
from struct import pack
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile
from zlib import crc32

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .admin.batch_check import _is_program
from .models import AICheckBatch, AICheckBatchFile
from .services.check_ai_queue import process_next_file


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

    @patch("ai.admin.check_ai.check_text")
    def test_single_archive_is_unpacked_and_checked_as_one_solution(self, check):
        check.return_value = {"ai_percent": 42, "ai_assisted_percent": 0, "human_percent": 58}
        archive = _zip([
            ("src/main.py", b"print(1)\n"),
            ("src/util.py", b"print(2)\n"),
            ("notes.txt", b"skip me"),
        ])
        response = self.client.post(reverse("dl_check_ai_single"), {
            "solution_id": "900", "file": archive,
        }, **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        text = check.call_args.args[0]
        self.assertIn("print(1)", text)
        self.assertIn("print(2)", text)
        self.assertNotIn("skip me", text)
        payload = response.json()
        self.assertEqual(payload["solution_id"], "900")
        self.assertEqual(payload["ai_percent"], 42)
        self.assertEqual(payload["archive"]["format"], "zip")
        self.assertEqual(payload["archive"]["checked"], 2)
        self.assertEqual(payload["archive"]["files"], 3)

    def test_single_archive_without_program_sources_is_rejected(self):
        response = self.client.post(reverse("dl_check_ai_single"), {
            "solution_id": "901", "file": _zip([("notes.txt", b"hello")]),
        }, **self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertIn("нет исходников", response.json()["errors"]["__all__"][0]["message"])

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
            {"id": "alice", "status": "done", "percent_ai": 20},
            {"id": "bob", "status": "insufficient_data", "percent_ai": 90},
            {"id": "notes.txt", "status": "error", "percent_ai": None},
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
            {"id": "uid=123,qid=456", "status": "error", "percent_ai": None},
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
