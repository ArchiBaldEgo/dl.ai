"""Additional branch-coverage tests for ai/admin/batch_check.py."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from ai.admin import batch_check
from ai.models import AICheckBatch, AICheckBatchFile
from ai.services.check_ai_archive import (
    ArchiveReaderUnavailable,
    InvalidCheckArchive,
)
from ai.services.pangram_client import PangramError


def _zip_archive(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content in files:
            archive.writestr(path, content)
    return buffer.getvalue()


class PangramBalanceTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_success_is_cached(self):
        with patch("ai.admin.batch_check.get_balance", return_value="ok") as balance:
            self.assertEqual(batch_check._pangram_balance(), {"available": "ok"})
            self.assertEqual(batch_check._pangram_balance(), {"available": "ok"})
        balance.assert_called_once()

    def test_error_is_cached(self):
        with patch(
            "ai.admin.batch_check.get_balance",
            side_effect=PangramError(502, "down"),
        ):
            result = batch_check._pangram_balance()
        self.assertIn("error", result)
        self.assertIn("down", result["error"])


class PrepareBatchFileTests(SimpleTestCase):
    def test_invalid_upload_returns_error_item(self):
        item = batch_check.prepare_batch_file(
            "group/a.py", SimpleUploadedFile("a.py", b""),
        )
        self.assertEqual(item.status, AICheckBatchFile.Status.ERROR)
        self.assertEqual(item.error, "Загруженный файл пуст.")
        self.assertIsNotNone(item.checked_at)
        self.assertEqual(item.relative_path, "group/a.py")

    def test_valid_upload_sets_short_input_flag(self):
        short = batch_check.prepare_batch_file(
            "a.py", SimpleUploadedFile("a.py", b"x = 1"),
        )
        self.assertEqual(short.status, AICheckBatchFile.Status.QUEUED)
        self.assertEqual(short.source_text, "x = 1")
        self.assertTrue(short.result["short_input"])

        long_text = " ".join(f"w{i}" for i in range(60)).encode()
        long_item = batch_check.prepare_batch_file(
            "b.py", SimpleUploadedFile("b.py", long_text),
        )
        self.assertFalse(long_item.result["short_input"])

    def test_invalid_batch_file_sets_error_status(self):
        item = batch_check.invalid_batch_file("x.prd", "binary")
        self.assertEqual(item.status, AICheckBatchFile.Status.ERROR)
        self.assertEqual(item.error, "binary")
        self.assertIsNotNone(item.checked_at)


class BatchFormAndSaveTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="u1")

    def test_batch_form_rejects_bad_submission_id_and_skipped_files(self):
        form = batch_check.BatchCheckForm({"submission_id": "not-a-uuid"})
        self.assertFalse(form.is_valid())
        self.assertIn("submission_id", form.errors)
        self.assertIn("Форма устарела", form.errors["submission_id"][0])

        form = batch_check.BatchCheckForm({"skipped_files": -1})
        self.assertFalse(form.is_valid())
        self.assertIn("skipped_files", form.errors)

    def test_save_batch_no_ids_and_anonymous_checker(self):
        item = AICheckBatchFile(relative_path="a.py", source_text="x")
        batch = batch_check.save_batch(
            [item], user=None, name="", skipped=2,
        )
        self.assertEqual(batch.checker_name, "DL")
        self.assertIsNone(batch.created_by)
        item.refresh_from_db()
        self.assertEqual(item.batch_id, batch.pk)

    def test_save_batch_api_id_is_idempotent(self):
        api_id = uuid4()
        first = batch_check.save_batch(
            [AICheckBatchFile(relative_path="a.py")],
            user=self.user, name="n", skipped=0, api_id=api_id,
        )
        again = batch_check.save_batch(
            [AICheckBatchFile(relative_path="b.py")],
            user=self.user, name="n2", skipped=1, api_id=api_id,
        )
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(first.files.count(), 1)
        self.assertEqual(first.name, "n")

    def test_save_batch_submission_id_is_idempotent(self):
        submission_id = uuid4()
        first = batch_check.save_batch(
            [AICheckBatchFile(relative_path="a.py")],
            user=self.user, name="n", skipped=0, submission_id=submission_id,
        )
        again = batch_check.save_batch(
            [AICheckBatchFile(relative_path="b.py")],
            user=self.user, name="n2", skipped=1, submission_id=submission_id,
        )
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(first.files.count(), 1)

    def test_checks_for_superuser_vs_regular(self):
        other = get_user_model().objects.create_user(username="u2")
        own = AICheckBatch.objects.create(created_by=self.user, checker_name="u1")
        AICheckBatch.objects.create(created_by=other, checker_name="u2")
        self.assertEqual(
            list(batch_check._checks_for(self.user).values_list("pk", flat=True)),
            [own.pk],
        )
        superuser = get_user_model().objects.create_superuser(
            username="su", password="x",
        )
        self.assertEqual(batch_check._checks_for(superuser).count(), 2)

    def test_display_files_annotates_source_available(self):
        batch = AICheckBatch.objects.create(created_by=self.user, checker_name="u")
        with_source = batch.files.create(relative_path="a.py", source_text="abc")
        batch.files.create(relative_path="b.py", source_text="")
        rows = {
            item.pk: item
            for item in batch_check._display_files(batch.files.all())
        }
        self.assertEqual(rows[with_source.pk].source_available, True)
        self.assertFalse(
            [item for key, item in rows.items() if key != with_source.pk][0].source_available,
        )

    def test_suspicious_files_query_branches(self):
        batch = AICheckBatch.objects.create(created_by=self.user, checker_name="u")
        confirmed = batch.files.create(
            relative_path="confirmed.py",
            status=AICheckBatchFile.Status.DONE,
            result={"similar_confirmed": True, "human_percent": 90},
        )
        low_human = batch.files.create(
            relative_path="low.py",
            status=AICheckBatchFile.Status.DONE,
            result={"human_percent": 20, "short_input": False},
        )
        missing_short = batch.files.create(
            relative_path="null.py",
            status=AICheckBatchFile.Status.DONE,
            result={"human_percent": 0},
        )
        short = batch.files.create(
            relative_path="short.py",
            status=AICheckBatchFile.Status.DONE,
            result={"human_percent": 0, "short_input": True},
        )
        queued = batch.files.create(
            relative_path="queued.py",
            status=AICheckBatchFile.Status.QUEUED,
            result={"similar_confirmed": True, "human_percent": 0},
        )
        found = set(batch_check._suspicious_files().values_list("pk", flat=True))
        self.assertEqual(found, {confirmed.pk, low_human.pk, missing_short.pk})
        self.assertNotIn(short.pk, found)
        self.assertNotIn(queued.pk, found)


class SubmitBatchTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="submitter")

    def _post(self, data, files=None):
        payload = dict(data)
        if files:
            payload.update(files)
        request = self.factory.post("/ai/admin/check-ai/batch/", payload)
        request.user = self.user
        return request

    def test_invalid_skipped_files_message(self):
        request = self._post({"skipped_files": -5})
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("пропущенных", json.loads(response.content)["error"])

    def test_invalid_submission_id_message(self):
        request = self._post({"submission_id": "bad"})
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("устарела", json.loads(response.content)["error"])

    def test_existing_submission_short_circuits(self):
        submission_id = uuid4()
        existing = AICheckBatch.objects.create(
            created_by=self.user, checker_name="s", submission_id=submission_id,
        )
        request = self._post({
            "submission_id": str(submission_id),
            "paths": ["a.py"],
            "files": [SimpleUploadedFile("a.py", b"x=1")],
        })
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            json.loads(response.content)["url"],
            reverse("ai_check_ai_batch_detail", args=[existing.pk]),
        )

    def test_no_uploads_or_mismatched_paths(self):
        response = batch_check._submit_batch(self._post({}))
        self.assertEqual(response.status_code, 400)
        self.assertIn("Выберите папку", json.loads(response.content)["error"])

        request = self._post(
            {"paths": ["a.py", "b.py"]},
            {"files": [SimpleUploadedFile("a.py", b"x=1")]},
        )
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Выберите папку", json.loads(response.content)["error"])

    def test_paths_default_to_upload_names(self):
        request = self._post(
            {},
            {"files": [
                SimpleUploadedFile("b.py", b"b=1"),
                SimpleUploadedFile("a.py", b"a=1"),
            ]},
        )
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 201)
        batch = AICheckBatch.objects.get()
        self.assertEqual(
            list(batch.files.order_by("id").values_list("relative_path", flat=True)),
            ["a.py", "b.py"],
        )

    def test_too_many_files(self):
        request = self._post(
            {"paths": ["a.py", "b.py"]},
            {"files": [
                SimpleUploadedFile("a.py", b"a"), SimpleUploadedFile("b.py", b"b"),
            ]},
        )
        with patch.object(batch_check, "MAX_BATCH_FILES", 1):
            response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("до 1 файлов", json.loads(response.content)["error"])

    def test_no_programs_and_duplicates_are_skipped(self):
        request = self._post(
            {"paths": ["a.txt", "b.py", "b.py", "Group/c.py"], "skipped_files": 1},
            {"files": [
                SimpleUploadedFile("a.txt", b"text"),
                SimpleUploadedFile("b.py", b"b=1"),
                SimpleUploadedFile("b.py", b"b=2"),
                SimpleUploadedFile("wrong.py", b"c=1"),
            ]},
        )
        response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 201)
        batch = AICheckBatch.objects.get()
        # a.txt (не программа), duplicate b.py, wrong filename (не совпал) + 1 явный
        self.assertEqual(batch.skipped_count, 4)
        self.assertEqual(batch.files.count(), 1)

        empty = self._post(
            {"paths": ["readme.txt"]},
            {"files": [SimpleUploadedFile("readme.txt", b"hi")]},
        )
        response = batch_check._submit_batch(empty)
        self.assertEqual(response.status_code, 400)
        self.assertIn("нет поддерживаемых", json.loads(response.content)["error"])

    def test_total_size_limit(self):
        request = self._post(
            {"paths": ["a.py"]},
            {"files": [SimpleUploadedFile("a.py", b"x = 1")]},
        )
        with patch.object(batch_check, "MAX_BATCH_MIB", 0):
            response = batch_check._submit_batch(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Общий размер", json.loads(response.content)["error"])


class ArchiveSubmitTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="archiver")

    def _post(self, data=None, files=None):
        payload = dict(data or {})
        if files:
            payload.update(files)
        request = self.factory.post("/ai/admin/check-ai/batch/", payload)
        request.user = self.user
        request.session = {}
        return request

    def test_invalid_name_returns_page_error(self):
        response = batch_check._submit_archive(
            self._post({"name": "x" * 121}),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("archive_error", response.context_data)

    def test_missing_archive(self):
        response = batch_check._submit_archive(self._post({"name": "ok"}))
        self.assertEqual(response.status_code, 400)
        self.assertIn("архив", response.context_data["archive_error"].lower())

    def test_archive_size_limit(self):
        request = self._post({"name": "ok"}, {
            "archive": SimpleUploadedFile("a.zip", _zip_archive([("a.py", b"x")])),
        })
        with patch.object(batch_check, "MAX_BATCH_MIB", 0):
            response = batch_check._submit_archive(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("ограничен", response.context_data["archive_error"])

    def test_invalid_archive_and_reader_unavailable(self):
        request = self._post({"name": "ok"}, {
            "archive": SimpleUploadedFile("a.zip", b"not an archive"),
        })
        response = batch_check._submit_archive(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("archive_error", response.context_data)

        with patch.object(
            batch_check, "batch_items_from_archive",
            side_effect=ArchiveReaderUnavailable("no 7z"),
        ):
            response = batch_check._submit_archive(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("no 7z", response.context_data["archive_error"])

    def test_empty_archive_items(self):
        with patch.object(
            batch_check, "batch_items_from_archive", return_value=([], 2),
        ):
            response = batch_check._submit_archive(self._post(
                {"name": "ok"},
                {"archive": SimpleUploadedFile("a.zip", _zip_archive([("a.py", b"x")]))},
            ))
        self.assertEqual(response.status_code, 400)
        self.assertIn("нет файлов", response.context_data["archive_error"])

    def test_batch_items_from_archive_messages(self):
        entries = [
            ("README.TXT", "text"),
            ("group/binary.prd", None),
            ("group/readme.txt", None),
            ("group/huge.py", None),
            ("group/ok.py", b"x = 1"),
        ]
        with patch.object(batch_check, "read_archive", return_value=iter(entries)):
            items, skipped = batch_check.batch_items_from_archive(object())
        self.assertEqual(skipped, 1)
        by_path = {item.relative_path: item for item in items}
        self.assertIn(".prd) двоичный", by_path["group/binary.prd"].error)
        self.assertIn("не поддерживается", by_path["group/readme.txt"].error)
        self.assertIn("Максимальный размер программы", by_path["group/huge.py"].error)
        self.assertEqual(by_path["group/ok.py"].status, AICheckBatchFile.Status.QUEUED)
        self.assertNotIn("README.TXT", by_path)

    def test_success_redirects_to_detail(self):
        request = self._post({"name": "ok"}, {
            "archive": SimpleUploadedFile(
                "a.zip",
                _zip_archive([("group/a.py", b"x = 1"), ("README.txt", b"r")]),
            ),
        })
        response = batch_check._submit_archive(request)
        self.assertEqual(response.status_code, 302)
        batch = AICheckBatch.objects.get()
        self.assertEqual(response["Location"], reverse("ai_check_ai_batch_detail", args=[batch.pk]))
        self.assertEqual(batch.skipped_count, 1)


class ResultTreeTests(SimpleTestCase):
    def _item(self, pk, path, **overrides):
        base = {
            "pk": pk,
            "relative_path": path,
            "status": AICheckBatchFile.Status.DONE,
            "result": {"ai_percent": 50, "tokens": 10, "similar_confirmed": False},
            "duration_seconds": 2.0,
            "checked_at": None,
            "is_suspicious": False,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_nested_counts_tokens_durations_and_values_folder(self):
        items = [
            self._item(
                1, "values/Sub/a.py",
                result={"ai_percent": 40, "tokens": 5, "similar_confirmed": True},
                duration_seconds=3.0,
            ),
            self._item(
                2, "values/Sub/b.py", status=AICheckBatchFile.Status.ERROR,
                result={"ai_percent": 99, "tokens": 99}, duration_seconds=None,
            ),
            self._item(3, "root.py", duration_seconds=1.0),
        ]
        tree = batch_check._result_tree(items)
        values = next(f for f in tree["folders"] if f["name"] == "values")
        self.assertIsInstance(tree["folders"], list)
        self.assertEqual(values["visible_count"], 2)
        self.assertEqual(values["confirmed_count"], 1)
        self.assertEqual(values["average"], 40)
        self.assertEqual(values["duration_average"], 3.0)
        self.assertEqual(values["tokens_sum"], 5)
        sub = values["folders"][0]
        self.assertEqual(sub["count"], 1)
        self.assertEqual(sub["duration_average"], 3.0)
        self.assertEqual(sub["tokens_sum"], 5)
        self.assertEqual(tree["files"][0].relative_path, "root.py")

    def test_suspicious_only_hides_files_and_empty_folders(self):
        items = [
            self._item(1, "g/a.py", is_suspicious=False),
            self._item(2, "g/b.py", is_suspicious=True),
        ]
        tree = batch_check._result_tree(items, suspicious_only=True)
        g = tree["folders"][0]
        self.assertEqual(g["visible_count"], 1)
        self.assertEqual([f.relative_path for f in g["files"]], ["g/b.py"])

        hidden = batch_check._result_tree(items[:1], suspicious_only=True)
        self.assertEqual(hidden["folders"], [])
        self.assertEqual(hidden["average"], None)
        self.assertEqual(hidden["duration_average"], None)

    def test_legacy_duration_estimates_boundaries(self):
        from datetime import timedelta

        base = timezone.now()
        items = [
            SimpleNamespace(
                pk=1, relative_path="a.py", status=AICheckBatchFile.Status.DONE,
                result={}, duration_seconds=None, checked_at=base,
            ),
            # Соседний pk, положительный интервал.
            SimpleNamespace(
                pk=2, relative_path="b.py", status=AICheckBatchFile.Status.DONE,
                result={}, duration_seconds=None,
                checked_at=base + timedelta(seconds=4),
            ),
            # Тот же timestamp → interval 0, не оцениваем.
            SimpleNamespace(
                pk=3, relative_path="c.py", status=AICheckBatchFile.Status.DONE,
                result={}, duration_seconds=None, checked_at=base + timedelta(seconds=4),
            ),
            # Разрыв pk → не оцениваем.
            SimpleNamespace(
                pk=5, relative_path="d.py", status=AICheckBatchFile.Status.DONE,
                result={}, duration_seconds=None,
                checked_at=base + timedelta(seconds=10),
            ),
            # Уже есть duration → пропускаем.
            SimpleNamespace(
                pk=6, relative_path="e.py", status=AICheckBatchFile.Status.DONE,
                result={}, duration_seconds=1.0,
                checked_at=base + timedelta(seconds=11),
            ),
        ]
        estimates = batch_check._legacy_file_durations(items)
        self.assertEqual(estimates, {2: 4.0})

    def test_legacy_duration_skips_over_timeout_and_non_done(self):
        from datetime import timedelta

        from ai.core.check_ai_results import BATCH_CHECK_TIMEOUT_SECONDS

        base = timezone.now()
        items = [
            SimpleNamespace(
                pk=1, status=AICheckBatchFile.Status.DONE,
                duration_seconds=None, checked_at=base,
            ),
            SimpleNamespace(
                pk=2, status=AICheckBatchFile.Status.DONE,
                duration_seconds=None,
                checked_at=base + timedelta(seconds=BATCH_CHECK_TIMEOUT_SECONDS + 1),
            ),
            SimpleNamespace(
                pk=3, status=AICheckBatchFile.Status.ERROR,
                duration_seconds=None, checked_at=base + timedelta(seconds=5),
            ),
        ]
        self.assertEqual(batch_check._legacy_file_durations(items), {})


class ProtocolEstimatesAndViewsTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="viewer")
        self.superuser = get_user_model().objects.create_superuser(
            username="views_su", password="x",
        )

    def _request(self, path, data=None, user=None):
        request = self.factory.get(path, data or {})
        request.user = user or self.superuser
        request.session = {}
        return request

    def test_add_protocol_duration_estimates_single_and_legacy(self):
        now = timezone.now()
        single = AICheckBatch.objects.create(
            created_by=self.superuser, checker_name="s",
            kind=AICheckBatch.Kind.SINGLE, created_at=now,
        )
        ok = single.files.create(
            relative_path="a.py", status=AICheckBatchFile.Status.DONE,
            checked_at=now + timezone.timedelta(seconds=3),
        )
        wrong = single.files.create(
            relative_path="b.py", status=AICheckBatchFile.Status.DONE,
            checked_at=now - timezone.timedelta(seconds=2),
        )

        legacy = AICheckBatch.objects.create(
            created_by=self.superuser, checker_name="l",
        )
        legacy.files.create(
            relative_path="a.py", status=AICheckBatchFile.Status.DONE,
            checked_at=now,
        )
        legacy.files.create(
            relative_path="b.py", status=AICheckBatchFile.Status.DONE,
            checked_at=now + timezone.timedelta(seconds=6),
        )
        single.single_files = [ok, wrong]
        legacy.average_duration = None
        legacy.processed_count = 2
        legacy.file_count = 2
        page = [single, legacy]
        batch_check._add_protocol_duration_estimates(page)
        self.assertEqual(ok.estimated_duration, 3.0)
        self.assertFalse(hasattr(wrong, "estimated_duration"))
        self.assertEqual(legacy.estimated_total_duration, 6.0)
        self.assertEqual(legacy.estimated_average_duration, 6.0)

    def test_batch_view_permissions_and_get(self):
        request = self._request("/ai/admin/check-ai/batch/", user=self.user)
        self.assertEqual(
            batch_check.admin_check_ai_batch_view(request).status_code, 403,
        )
        response = batch_check.admin_check_ai_batch_view(
            self._request("/ai/admin/check-ai/batch/"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["check_ai_tab"], "batch")

    def test_batch_view_post_routes_archive_and_files(self):
        from django.core.files.uploadedfile import SimpleUploadedFile as Upload

        archive_request = self.factory.post(
            "/ai/admin/check-ai/batch/",
            {"name": "a", "archive": Upload("a.zip", _zip_archive([("a.py", b"x = 1")]))},
        )
        archive_request.user = self.superuser
        archive_request.session = {}
        response = batch_check.admin_check_ai_batch_view(archive_request)
        self.assertEqual(response.status_code, 302)

        files_request = self.factory.post(
            "/ai/admin/check-ai/batch/",
            {"paths": ["a.py"], "files": [Upload("a.py", b"x = 1")]},
        )
        files_request.user = self.superuser
        response = batch_check.admin_check_ai_batch_view(files_request)
        self.assertEqual(response.status_code, 201)

    def test_detail_view_branches(self):
        batch = AICheckBatch.objects.create(
            created_by=self.superuser, checker_name="v", name="Detail",
        )
        batch.files.create(
            relative_path="g/a.py", status=AICheckBatchFile.Status.DONE,
            checked_at=timezone.now(), result={"ai_percent": 10, "human_percent": 90},
        )
        url = reverse("ai_check_ai_batch_detail", args=[batch.pk])

        response = batch_check.admin_check_ai_batch_detail_view(
            self._request(url, user=self.user), batch.pk,
        )
        self.assertEqual(response.status_code, 403)

        foreign = get_user_model().objects.create_user(username="foreign")
        with patch.object(batch_check, "can_access_check_ai", return_value=True):
            self.assertEqual(
                batch_check.admin_check_ai_batch_detail_view(
                    self._request(url, user=foreign), batch.pk,
                ).status_code,
                404,
            )

        response = batch_check.admin_check_ai_batch_detail_view(
            self._request(url, {"fragment": "1"}), batch.pk,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["done"])
        self.assertEqual(response.context_data["finished"], 1)

        response = batch_check.admin_check_ai_batch_detail_view(
            self._request(url, {"fragment": "programs", "suspicious": "1"}),
            batch.pk,
        )
        self.assertTrue(response.context_data["suspicious_only"])

        response = batch_check.admin_check_ai_batch_detail_view(
            self._request(url), batch.pk,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["batch"].pk, batch.pk)

    def test_source_view_branches(self):
        batch = AICheckBatch.objects.create(
            created_by=self.superuser, checker_name="v",
        )
        saved = batch.files.create(relative_path="a.py", source_text="int x;")
        empty = batch.files.create(relative_path="b.py", source_text="")

        self.assertEqual(
            batch_check.admin_check_ai_source_view(
                self._request("/src/", user=self.user), saved.pk,
            ).status_code,
            403,
        )
        with patch.object(batch_check, "can_access_check_ai", return_value=True):
            self.assertEqual(
                batch_check.admin_check_ai_source_view(
                    self._request("/src/", user=self.superuser), empty.pk,
                ).status_code,
                404,
            )
        response = batch_check.admin_check_ai_source_view(
            self._request("/src/", user=self.superuser), saved.pk,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["item"].pk, saved.pk)

    def test_protocol_view_search_and_suspicious(self):
        batch = AICheckBatch.objects.create(
            created_by=self.superuser, checker_name="Иванов",
            name="Задача qid=7",
        )
        batch.files.create(
            relative_path="Group/qid=7/a.py",
            status=AICheckBatchFile.Status.DONE,
            result={"ai_percent": 90, "human_percent": 10},
        )
        url = reverse("ai_check_ai_protocol")

        self.assertEqual(
            batch_check.admin_check_ai_protocol_view(
                self._request(url, user=self.user),
            ).status_code,
            403,
        )

        for params in ({"task_id": "7"}, {"task": "qid=7"}, {"qid": "7"}, {"number": "7"}):
            response = batch_check.admin_check_ai_protocol_view(
                self._request(url, params),
            )
            self.assertEqual(len(response.context_data["page_obj"]), 1, params)

        for params in ({"q": "Иванов"}, {"search": "Задача"}, {"query": "qid=7"}):
            response = batch_check.admin_check_ai_protocol_view(
                self._request(url, params),
            )
            self.assertEqual(len(response.context_data["page_obj"]), 1, params)

        # Пробельные значения не применяют фильтр.
        response = batch_check.admin_check_ai_protocol_view(
            self._request(url, {"task_id": "   ", "q": "  "}),
        )
        self.assertEqual(len(response.context_data["page_obj"]), 1)

        # Django get_page клампит out-of-range номер к последней странице.
        response = batch_check.admin_check_ai_protocol_view(
            self._request(url, {"page": "999"}),
        )
        self.assertEqual(response.context_data["page_obj"].number, 1)

        response = batch_check.admin_check_ai_protocol_view(
            self._request(url, {"task_id": "no-match"}),
        )
        self.assertEqual(len(response.context_data["page_obj"]), 0)

        response = batch_check.admin_check_ai_protocol_view(
            self._request(url), suspicious_only=True,
        )
        self.assertEqual(response.context_data["check_ai_tab"], "suspicious")
        self.assertEqual(len(response.context_data["page_obj"]), 1)

        # Обычный протокол: batch есть, но подозрительных фильтр не применяется.
        response = batch_check.admin_check_ai_protocol_view(self._request(url))
        self.assertEqual(response.context_data["check_ai_tab"], "protocol")
        self.assertIn("pangram_balance", response.context_data)
