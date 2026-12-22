"""Дополнительные тесты ``ai/services/find_error_import.py``.

Покрывают разбор файлов/ZIP, валидацию распаковки, разбор форматов A/B,
идемпотентный upsert групп/кейсов, импорт ZIP и DL API, справочник эталонов.
"""

import io
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ai.integrations.dl_api_client import DLApiError
from ai.models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorCode,
    FindErrorImportBatch,
    ProgrammingLanguage,
    TaskSolution,
)
from ai.services import find_error_import as imp


def _zip_bytes(files, compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for path, content in files:
            if isinstance(content, zipfile.ZipInfo):
                archive.writestr(content, "")
            elif isinstance(content, tuple):
                info, payload = content
                archive.writestr(info, payload)
            else:
                archive.writestr(path, content)
    return buffer.getvalue()


def _upload(files, name="archive.zip", compression=zipfile.ZIP_STORED):
    return SimpleUploadedFile(
        name, _zip_bytes(files, compression=compression),
        content_type="application/zip",
    )


class ImportHelpersTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_read_text_handles_bom_cp1251_and_replacement(self):
        bom = self.base / "bom.txt"
        bom.write_bytes(b"\xef\xbb\xbfhello")
        self.assertEqual(imp.read_text(bom), "hello")

        cp = self.base / "cp.txt"
        cp.write_bytes("Привет".encode("cp1251"))
        self.assertEqual(imp.read_text(cp), "Привет")

        broken = self.base / "broken.txt"
        broken.write_bytes(b"\x98")
        self.assertIn("\ufffd", imp.read_text(broken))

    def test_source_hash_orders_labels_and_normalizes(self):
        self.assertEqual(
            imp.source_hash("  code  ", None),
            imp.source_hash("code", []),
        )
        labels = [(17, " b "), (3, "a")]
        reordered = [(3, "a"), (17, "b")]
        self.assertEqual(imp.source_hash("code", labels), imp.source_hash("code", reordered))
        self.assertNotEqual(
            imp.source_hash("code", labels),
            imp.source_hash("code", [(3, "a")]),
        )
        self.assertNotEqual(
            imp.source_hash("code", [(3, "a")]),
            imp.source_hash("other", [(3, "a")]),
        )

    def test_is_ignored_zip_entry(self):
        self.assertTrue(imp._is_ignored_zip_entry("__pycache__/x.pyc"))
        self.assertTrue(imp._is_ignored_zip_entry("a\\__MACOSX\\x.txt"))
        self.assertTrue(imp._is_ignored_zip_entry(".DS_Store"))
        self.assertTrue(imp._is_ignored_zip_entry("dir/Thumbs.db"))
        self.assertTrue(imp._is_ignored_zip_entry("dir/foo.PYO"))
        self.assertFalse(imp._is_ignored_zip_entry("task/a.mpc"))
        self.assertFalse(imp._is_ignored_zip_entry("dir/readme.txt"))

    def test_safe_extract_zip_rejects_bad_inputs(self):
        dest = self.base / "out"
        with self.assertRaisesMessage(imp.FindErrorImportError, "не является ZIP"):
            imp.safe_extract_zip(b"not zip", dest)

        with patch.object(imp, "MAX_ARCHIVE_BYTES", 5):
            with self.assertRaisesMessage(imp.FindErrorImportError, "Архив больше"):
                imp.safe_extract_zip(b"123456", dest)

        data = _zip_bytes([("a.txt", "1"), ("b.txt", "2")])
        with patch.object(imp, "MAX_ARCHIVE_FILES", 1):
            with self.assertRaisesMessage(imp.FindErrorImportError, "больше 1 файлов"):
                imp.safe_extract_zip(data, dest)

        for bad_path in ("/abs.txt", "C:/drive.txt", "a/../../evil.txt", "..\\evil.txt"):
            data = _zip_bytes([(bad_path, "x")])
            with self.assertRaisesMessage(imp.FindErrorImportError, "Небезопасный путь"):
                imp.safe_extract_zip(data, dest)

        data = _zip_bytes([("task/a.exe", "MZ")])
        with self.assertRaisesMessage(imp.FindErrorImportError, "Недопустимый файл"):
            imp.safe_extract_zip(data, dest)

        info = zipfile.ZipInfo("task/link.mpc")
        info.external_attr = 0o120777 << 16
        with self.assertRaisesMessage(imp.FindErrorImportError, "Симлинк"):
            imp.safe_extract_zip(_zip_bytes([(None, (info, "target"))]), dest)

        with patch.object(imp, "MAX_UNCOMPRESSED_BYTES", 5):
            with self.assertRaisesMessage(imp.FindErrorImportError, "слишком большой"):
                imp.safe_extract_zip(_zip_bytes([("a.txt", "123456")]), dest)

        bomb = _zip_bytes([("a.txt", "a" * 2000)], compression=zipfile.ZIP_DEFLATED)
        with patch.object(imp, "MAX_ZIP_RATIO", 2):
            with self.assertRaisesMessage(imp.FindErrorImportError, "zip-бомба"):
                imp.safe_extract_zip(bomb, dest)

    def test_safe_extract_zip_success_skips_ignored_and_writes_nested(self):
        dest = self.base / "good"
        data = _zip_bytes([
            ("task/", ""),
            ("task/info.txt", "Условие"),
            ("task/__pycache__/x.pyc", "\x00"),
            (".DS_Store", "\x00"),
            ("task\\win.txt", "windows path"),
        ])
        imp.safe_extract_zip(data, dest)
        self.assertTrue((dest / "task" / "info.txt").is_file())
        self.assertFalse((dest / "task" / "__pycache__").exists())
        self.assertFalse((dest / ".DS_Store").exists())
        self.assertEqual((dest / "task" / "win.txt").read_text(), "windows path")

    def test_file_classification_helpers(self):
        program = self.base / "1.mpc"
        program.write_text("int a;")
        reference = self.base / "correct.mpc"
        reference.write_text("int good;")
        reference_upper = self.base / "Reference.PAS"
        reference_upper.write_text("program good;")
        text = self.base / "notes.txt"
        text.write_text("x")
        self.assertTrue(imp._is_program_file(program))
        self.assertFalse(imp._is_program_file(text))
        self.assertFalse(imp._is_program_file(self.base))
        self.assertTrue(imp._is_reference_file(reference))
        self.assertTrue(imp._is_reference_file(reference_upper))
        self.assertFalse(imp._is_reference_file(program))
        self.assertFalse(imp._is_reference_file(text))

        case_dir = self.base / "case1"
        case_dir.mkdir()
        self.assertIsNone(imp._case_program(case_dir))
        self.assertIsNone(imp._case_program(program))
        (case_dir / "1.i86").write_text("mov ax, 1")
        self.assertEqual(imp._case_program(case_dir).name, "1.i86")

    def test_is_group_dir_and_find_group_dirs(self):
        flat = self.base / "flat"
        flat.mkdir()
        self.assertFalse(imp._is_group_dir(flat))
        (flat / "a.mpc").write_text("int a;")
        self.assertTrue(imp._is_group_dir(flat))
        (flat / "a.mpc").unlink()
        (flat / "correct.mpc").write_text("int good;")
        self.assertFalse(imp._is_group_dir(flat))

        root = self.base / "root"
        wrapper = root / "wrapper"
        (wrapper / "nested").mkdir(parents=True)
        (wrapper / "nested" / "1.mpc").write_text(int_code := "int a;")
        self.assertEqual(imp._find_group_dirs(root), [wrapper / "nested"])

        # Если у обёртки есть task.txt — она сама считается группой.
        (wrapper / "task.txt").write_text("Условие")
        self.assertEqual(imp._find_group_dirs(root), [wrapper])
        (wrapper / "task.txt").unlink()

        root2 = self.base / "root2"
        root2.mkdir()
        (root2 / "1.mpc").write_text(int_code)
        self.assertEqual(imp._find_group_dirs(root2), [root2])

        empty = self.base / "empty"
        empty.mkdir()
        self.assertEqual(imp._find_group_dirs(empty), [])

    def test_statement_url_reference_and_parse_group(self):
        group = self.base / "task"
        group.mkdir()
        self.assertEqual(imp._statement_for(group), ("", ""))
        self.assertEqual(imp._url_for(group), (None, None))
        (group / "task.txt").write_text("  Из task  ")
        self.assertEqual(imp._statement_for(group), ("Из task", "info_txt"))
        (group / "statement.txt").write_text("Из statement")
        self.assertEqual(imp._statement_for(group), ("Из task", "info_txt"))
        (group / "url.txt").write_text("nid=12&cid=34")
        self.assertEqual(imp._url_for(group), (12, 34))
        (group / "url.txt").write_text("nid=12")
        self.assertEqual(imp._url_for(group), (12, None))

        # Формат A: подпапки кейсов.
        (group / "2").mkdir()
        (group / "2" / "1.mpc").write_text("int b;")
        (group / "1").mkdir()
        (group / "1" / "1.mpc").write_text("int a;")
        (group / "1" / "error_3.txt").write_text("Ошибка 3")
        (group / "correct.mpc").write_text("int good;")
        parsed = imp._parse_group(group)
        self.assertEqual(parsed["name"], "task")
        self.assertEqual(parsed["statement"], "Из task")
        self.assertEqual(parsed["node_id"], 12)
        self.assertEqual(parsed["course_id"], None)
        self.assertEqual(parsed["file_extension"], ".mpc")
        self.assertEqual(parsed["reference"], "int good;")
        self.assertEqual([case["name"] for case in parsed["cases"]], ["1", "2"])
        self.assertEqual(parsed["cases"][0]["code"], "int a;")
        self.assertEqual(parsed["cases"][0]["labels"], [(3, "Ошибка 3")])
        self.assertIsNone(parsed["cases"][1]["labels"])

    def test_parse_group_flat_layout_and_empty(self):
        flat = self.base / "flat_group"
        flat.mkdir()
        (flat / "b.mpc").write_text("int b;")
        (flat / "a.mpc").write_text("int a;")
        (flat / "correct.mpc").write_text("int good;")
        (flat / "notes.txt").write_text("x")
        parsed = imp._parse_group(flat)
        self.assertEqual([c["name"] for c in parsed["cases"]], ["a", "b"])
        self.assertTrue(all(c["labels"] is None for c in parsed["cases"]))
        self.assertEqual(parsed["file_extension"], ".mpc")
        self.assertEqual(parsed["reference"], "int good;")

        empty = self.base / "only_info"
        empty.mkdir()
        (empty / "info.txt").write_text("Условие")
        (empty / "correct.mpc").write_text("int good;")
        parsed = imp._parse_group(empty)
        self.assertEqual(parsed["cases"], [])
        self.assertEqual(parsed["file_extension"], ".mpc")
        self.assertEqual(parsed["reference"], "int good;")

    def test_reference_for_extends_extension_filter_and_nested(self):
        group = self.base / "ref"
        group.mkdir()
        (group / "correct.mpc").write_text(" mpc ")
        self.assertEqual(imp._reference_for(group, ".mpc"), "mpc")
        self.assertEqual(imp._reference_for(group, ".pas"), "")
        self.assertEqual(imp._reference_for(group, ""), "mpc")
        (group / "correct.mpc").unlink()
        (group / "correct").mkdir()
        (group / "correct" / "1.mpc").write_text(" nested ")
        self.assertEqual(imp._reference_for(group, ".mpc"), "nested")
        empty = self.base / "no_ref"
        empty.mkdir()
        self.assertEqual(imp._reference_for(empty, ".mpc"), "")


class ReadErrorLabelsTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def tearDown(self):
        from django.core.cache import cache

        from ai.services.find_error_catalog import CATALOG_CACHE_KEY

        FindErrorCode.objects.filter(code__in=(98, 99)).delete()
        cache.delete(CATALOG_CACHE_KEY)

    def test_missing_directory_and_empty_directory_return_none(self):
        self.assertIsNone(imp.read_error_labels(self.base / "missing"))
        empty = self.base / "empty"
        empty.mkdir()
        self.assertIsNone(imp.read_error_labels(empty))

    def test_reads_error_files_and_ignores_others(self):
        case = self.base / "case"
        case.mkdir()
        (case / "subdir").mkdir()
        (case / "notes.txt").write_text("ignored")
        (case / "ERROR_3.TXT").write_text("  Ошибка 3  ")
        (case / "error_17.txt").write_text("")
        labels = imp.read_error_labels(case)
        self.assertEqual(labels, [(3, "Ошибка 3"), (17, "")])
        self.assertEqual(imp.read_error_labels(case), labels)

    def test_unknown_code_is_added_to_catalog(self):
        from django.core.cache import cache

        from ai.services.find_error_catalog import CATALOG_CACHE_KEY

        cache.delete(CATALOG_CACHE_KEY)
        FindErrorCode.objects.filter(code=98).delete()
        case = self.base / "case98"
        case.mkdir()
        (case / "error_98.txt").write_text("Новая ошибка")
        labels = imp.read_error_labels(case)
        self.assertEqual(labels, [(98, "Новая ошибка")])
        row = FindErrorCode.objects.get(code=98)
        self.assertEqual(row.label, "Новая ошибка")


class UpsertTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.user = get_user_model().objects.create_user(
            username="upsert", password="x",
        )
        self.batch = FindErrorImportBatch.objects.create(
            user=self.user, dataset_key="ds",
        )

    def test_upsert_group_create_and_update_rules(self):
        parsed = {
            "name": "Task 1",
            "statement": "Условие",
            "statement_source": "info_txt",
            "node_id": 10,
            "course_id": 20,
            "file_extension": ".pas",
            "reference": "program good;",
            "reference_source": "archive",
        }
        group = imp.upsert_group(
            dataset="ds", source_ref="ds/task1", parsed=parsed, user=self.user,
            batch=self.batch, source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
        )
        self.assertEqual(group.name, "Task 1")
        self.assertEqual(group.dataset, "ds")
        self.assertEqual(group.dl_node_id, 10)
        self.assertEqual(group.dl_course_id, 20)
        self.assertEqual(group.file_extension, ".pas")
        self.assertEqual(group.statement, "Условие")
        self.assertEqual(group.statement_source, "info_txt")
        self.assertIsNotNone(group.statement_updated_at)
        self.assertEqual(group.reference_code, "program good;")
        self.assertEqual(group.reference_source, "archive")
        self.assertEqual(group.reference_hash, imp.source_hash("program good;", ()))
        self.assertIsNotNone(group.reference_updated_at)
        self.assertEqual(group.import_batch_id, self.batch.pk)
        self.assertEqual(group.source_kind, FindErrorImportBatch.SOURCE_ARCHIVE)

        updated_parsed = {
            "name": "Task 1 renamed",
            "statement": "",
            "statement_source": "",
            "node_id": None,
            "course_id": None,
            "file_extension": ".i86",
            "reference": "",
        }
        updated = imp.upsert_group(
            dataset="ds", source_ref="ds/task1", parsed=updated_parsed,
            user=self.user, batch=None,
            source_kind=FindErrorImportBatch.SOURCE_DL_API,
        )
        self.assertEqual(updated.pk, group.pk)
        updated.refresh_from_db()
        self.assertEqual(updated.name, "Task 1 renamed")
        # Пустое условие и None-поля не затирают существующие значения.
        self.assertEqual(updated.statement, "Условие")
        self.assertEqual(updated.statement_source, "info_txt")
        self.assertEqual(updated.dl_node_id, 10)
        self.assertEqual(updated.dl_course_id, 20)
        self.assertEqual(updated.file_extension, ".i86")
        self.assertEqual(updated.reference_code, "program good;")
        self.assertEqual(updated.source_kind, FindErrorImportBatch.SOURCE_DL_API)
        self.assertEqual(updated.import_batch_id, self.batch.pk)

        # Пустой reference не удаляет уже сохранённый эталон.
        imp.upsert_group(
            dataset="ds", source_ref="ds/task1", parsed=updated_parsed,
            user=self.user, batch=None,
            source_kind=FindErrorImportBatch.SOURCE_DL_API,
        )
        updated.refresh_from_db()
        self.assertEqual(updated.reference_code, "program good;")

    def test_upsert_case_create_variants(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="G", source_ref="ds/g", statement="Условие",
        )
        obj, created, updated, labeled = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a", code="int a;",
            labels=None, user=self.user,
        )
        self.assertEqual((created, updated, labeled), (1, 0, 0))
        self.assertEqual(obj.labels_status, "unknown")
        self.assertEqual(obj.status, FindErrorCase.STATUS_READY)
        self.assertEqual(obj.created_by_id, self.user.pk)
        self.assertEqual(obj.source_hash, imp.source_hash("int a;", ()))

        draft_group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="D", source_ref="ds/d",
        )
        obj2, created2, updated2, labeled2 = imp.upsert_case(
            group=draft_group, case_ref="ds/d/b", name="b", code="int b;",
            labels=[(3, "текст")], user=self.user,
        )
        self.assertEqual((created2, updated2, labeled2), (1, 0, 1))
        self.assertEqual(obj2.status, FindErrorCase.STATUS_DRAFT)
        self.assertEqual(obj2.labels_status, "known")
        self.assertEqual(
            list(obj2.labels.values_list("code", "text")), [(3, "текст")],
        )

        obj3, created3, updated3, labeled3 = imp.upsert_case(
            group=draft_group, case_ref="ds/d/c", name="c", code="int c;",
            labels=[], user=self.user,
        )
        self.assertEqual((created3, updated3, labeled3), (1, 0, 1))
        self.assertEqual(obj3.labels_status, "known")
        self.assertFalse(obj3.labels.exists())

    def test_upsert_case_update_keeps_known_labels_and_updates_fields(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="G", source_ref="ds/g", statement="Условие",
        )
        case, _, _, _ = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a", code="int a;",
            labels=[(3, "old")], user=None,
        )
        refreshed, created, updated, labeled = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a renamed", code="int a;",
            labels=None, user=self.user,
        )
        self.assertEqual((created, updated, labeled), (0, 1, 0))
        self.assertEqual(refreshed.pk, case.pk)
        self.assertEqual(refreshed.name, "a renamed")
        self.assertEqual(refreshed.labels_status, "known")
        self.assertEqual(
            list(refreshed.labels.values_list("code", "text")), [(3, "old")],
        )

        # Явная разметка заменяет старые метки.
        relabeled, created, updated, labeled = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a renamed", code="int a;",
            labels=[(5, "new")], user=self.user,
        )
        self.assertEqual((created, updated, labeled), (0, 1, 1))
        self.assertEqual(
            list(relabeled.labels.values_list("code", "text")), [(5, "new")],
        )
        self.assertEqual(relabeled.labels_status, "known")

        # Явно пустая разметка очищает метки.
        cleared, _, updated, labeled = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a renamed", code="int a;",
            labels=[], user=self.user,
        )
        self.assertEqual((updated, labeled), (1, 1))
        self.assertFalse(cleared.labels.exists())
        self.assertEqual(cleared.labels_status, "known")

    def test_upsert_case_labels_only_change_keeps_baseline(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="G", source_ref="ds/g", statement="Условие",
        )
        case, _, _, _ = imp.upsert_case(
            group=group, case_ref="ds/g/lbl", name="a", code="int a;",
            labels=[(3, "old")], user=None,
        )
        case.baseline_status = "ok"
        case.baseline_reason = "reason"
        case.save(update_fields=["baseline_status", "baseline_reason"])
        relabeled, _, _, _ = imp.upsert_case(
            group=group, case_ref="ds/g/lbl", name="a", code="int a;",
            labels=[(5, "new")], user=None,
        )
        self.assertEqual(relabeled.baseline_status, "ok")
        self.assertEqual(relabeled.baseline_reason, "reason")

    def test_upsert_case_code_change_resets_baseline(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="G", source_ref="ds/g", statement="Условие",
        )
        case, _, _, _ = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a", code="int a;",
            labels=None, user=None,
        )
        case.baseline_status = "passed"
        case.baseline_reason = "ok"
        case.baseline_comment = "comment"
        case.baseline_queue_id = 5
        case.baseline_checked_at = timezone.now()
        case.is_behavioral = True
        case.save()

        same, _, updated, _ = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a", code="int a;",
            labels=None, user=None,
        )
        self.assertEqual(updated, 1)
        same.refresh_from_db()
        self.assertEqual(same.baseline_status, "passed")
        self.assertTrue(same.is_behavioral)

        changed, _, updated, _ = imp.upsert_case(
            group=group, case_ref="ds/g/a", name="a", code="int changed;",
            labels=None, user=None,
        )
        self.assertEqual(updated, 1)
        changed.refresh_from_db()
        self.assertEqual(changed.code, "int changed;")
        self.assertEqual(changed.baseline_status, "unknown")
        self.assertEqual(changed.baseline_reason, "")
        self.assertEqual(changed.baseline_comment, "")
        self.assertIsNone(changed.baseline_queue_id)
        self.assertIsNone(changed.baseline_checked_at)
        self.assertIsNone(changed.is_behavioral)

    def test_create_group_and_cases_counts_and_name_fallback(self):
        parsed = {
            "name": "G",
            "statement": "Условие",
            "cases": [
                {"code": "int first;"},
                {"name": "second", "code": "int second;", "labels": [(3, "t")]},
            ],
        }
        group, created, updated, labeled = imp._create_group_and_cases(
            dataset="ds", source_ref="ds/g", parsed=parsed, user=None,
            batch=self.batch, source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
        )
        self.assertEqual((created, updated, labeled), (2, 0, 1))
        names = set(FindErrorCase.objects.filter(group=group).values_list("name", flat=True))
        self.assertEqual(names, {"1", "second"})

        _, created, updated, labeled = imp._create_group_and_cases(
            dataset="ds", source_ref="ds/g", parsed=parsed, user=None,
            batch=self.batch, source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
        )
        self.assertEqual((created, updated, labeled), (0, 2, 1))


class ArchiveImportExtraTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_import_archive_validation_errors(self):
        with self.assertRaisesMessage(imp.FindErrorImportError, "не передан"):
            imp.import_archive(uploaded_file=None, user=None)
        with self.assertRaisesMessage(imp.FindErrorImportError, "Архив пуст"):
            imp.import_archive(
                uploaded_file=SimpleUploadedFile("empty.zip", b""), user=None,
            )

    def test_import_archive_default_dataset_and_batch_metadata(self):
        upload = _upload([
            ("task/info.txt", "Условие"),
            ("task/1/1.mpc", "int bad;"),
            ("task/1/error_3.txt", "Ошибка"),
        ], name="dataset.zip")
        batch = imp.import_archive(uploaded_file=upload, user=None)
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_READY)
        self.assertTrue(batch.dataset_key.startswith("archive_"))
        self.assertIsNotNone(batch.finished_at)
        self.assertEqual(batch.original_filename, "dataset.zip")
        self.assertGreater(batch.file_size, 0)
        self.assertTrue(batch.file_hash)
        self.assertEqual(batch.params, {"dataset_key": batch.dataset_key})
        self.assertEqual(batch.counts, {
            "groups": 1, "cases": 1, "labeled_cases": 1,
            "groups_with_reference": 0,
        })
        group = FindErrorCaseGroup.objects.get(dataset=batch.dataset_key)
        self.assertEqual(group.import_batch_id, batch.pk)
        self.assertEqual(group.source_kind, FindErrorImportBatch.SOURCE_ARCHIVE)

    def test_import_archive_failure_records_failed_batch(self):
        upload = _upload([("info.txt", "нет задач")], name="bad.zip")
        with self.assertRaisesMessage(imp.FindErrorImportError, "не найдено задач"):
            imp.import_archive(uploaded_file=upload, user=None, dataset_key="ds")
        batch = FindErrorImportBatch.objects.get(dataset_key="ds")
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_FAILED)
        self.assertIn("не найдено задач", batch.error_message)
        self.assertIsNotNone(batch.finished_at)

        upload2 = SimpleUploadedFile("broken.zip", b"not zip")
        with self.assertRaisesMessage(imp.FindErrorImportError, "не является ZIP"):
            imp.import_archive(uploaded_file=upload2, user=None, dataset_key="ds2")
        batch2 = FindErrorImportBatch.objects.get(dataset_key="ds2")
        self.assertEqual(batch2.status, FindErrorImportBatch.STATUS_FAILED)
        self.assertIn("не является ZIP", batch2.error_message)

    def test_import_archive_generic_exception_is_wrapped(self):
        upload = _upload([("task/a.mpc", "int a;")], name="boom.zip")
        with patch.object(imp, "_parse_group", side_effect=RuntimeError("boom")):
            with self.assertRaisesMessage(
                imp.FindErrorImportError, "Не удалось импортировать архив: boom",
            ):
                imp.import_archive(
                    uploaded_file=upload, user=None, dataset_key="ds-boom",
                )
        batch = FindErrorImportBatch.objects.get(dataset_key="ds-boom")
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_FAILED)
        self.assertIn("boom", batch.error_message)

    def test_import_archive_skips_group_without_cases(self):
        root = self.base / "empty_group"
        root.mkdir()
        (root / "info.txt").write_text("Условие")
        upload = _upload([("task/info.txt", "Условие")], name="nocases.zip")
        with patch.object(imp, "_find_group_dirs", return_value=[root]):
            batch = imp.import_archive(
                uploaded_file=upload, user=None, dataset_key="ds-nocases",
            )
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_READY)
        self.assertEqual(batch.counts["groups"], 0)
        self.assertEqual(batch.counts["cases"], 0)


class ApiHelpersTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="api", password="x",
        )

    def test_api_task_nodes_prefers_explicit_ids_and_filters_invalid(self):
        self.assertEqual(
            imp._api_task_nodes(
                session_id="SID", course_id=1, folder_node_id=5,
                node_ids=["7", "bad", 8],
            ),
            [7, 8],
        )
        with self.assertRaisesMessage(imp.FindErrorImportError, "Укажите папку DL"):
            imp._api_task_nodes(
                session_id="SID", course_id=1, node_ids=["bad"],
            )

    def test_api_task_nodes_from_folder_tree(self):
        tree = {"tree": [
            {"nodeId": 1, "name": "Task 1", "isFolder": False},
            {"nodeId": 2, "name": "Folder", "isFolder": True, "children": [
                {"nodeId": 3, "name": "Task 3", "isFolder": False},
            ]},
            {"nodeId": 0, "name": "Zero ignored", "isFolder": False},
        ]}
        with patch.object(imp, "fetch_node_tree", return_value=tree) as fetch:
            nodes = imp._api_task_nodes(
                session_id="SID", course_id=9, folder_node_id=44,
            )
        fetch.assert_called_once_with("SID", 44, course_id=9)
        self.assertEqual(nodes, [1, 3])

        with patch.object(imp, "fetch_node_tree", return_value={"tree": []}):
            self.assertEqual(
                imp._api_task_nodes(session_id="SID", course_id=9, folder_node_id=44),
                [],
            )

    def test_api_reference_uses_task_solution_cache(self):
        TaskSolution.objects.create(
            task_node_id=100, file_extension=".mpc", code="  int cached;  ",
            verdict=TaskSolution.VERDICT_PASSED,
        )
        TaskSolution.objects.create(
            task_node_id=100, file_extension=".mpc", code="int failed;",
            verdict=TaskSolution.VERDICT_FAILED,
        )
        self.assertEqual(
            imp._api_reference(
                session_id="SID", course_id=9, node_id=100,
                task_id=55, extension=".mpc",
            ),
            ("int cached;", "task_solution_cache"),
        )

    def test_api_reference_uses_dl_task_solution(self):
        with patch.object(
            imp, "fetch_task_solution", return_value={"solution": "  int dl;  "},
        ) as fetch_task, patch.object(imp, "get_solutions_from_dl") as solutions:
            result = imp._api_reference(
                session_id="SID", course_id=9, node_id=101,
                task_id=56, extension=".mpc",
            )
        self.assertEqual(result, ("int dl;", "dl_task"))
        fetch_task.assert_called_once_with("SID", 56, ".mpc")
        solutions.assert_not_called()

    def test_api_reference_falls_back_to_solutions_and_picks_shortest(self):
        data = {"solutions": [
            {"code": "  long code here  ", "isCorrect": True},
            {"code": "short", "isCorrect": True},
            {"code": "bad", "isCorrect": False},
            {"code": "   ", "isCorrect": True},
            {"code": "mid", "isCorrect": True},
        ]}
        with patch.object(
            imp, "fetch_task_solution", side_effect=DLApiError("no task solution"),
        ), patch.object(imp, "get_solutions_from_dl", return_value=data) as solutions:
            result = imp._api_reference(
                session_id="SID", course_id=9, node_id=102,
                task_id=57, extension=".mpc",
            )
        self.assertEqual(result, ("mid", "dl_solution"))
        solutions.assert_called_once_with(
            "SID", 9, 102, extension="mpc",
            include_correct=True, include_incorrect=False,
        )

    def test_api_reference_empty_solution_falls_back_and_handles_errors(self):
        with patch.object(
            imp, "fetch_task_solution", return_value={"solution": "   "},
        ), patch.object(
            imp, "get_solutions_from_dl", side_effect=DLApiError("network"),
        ):
            self.assertEqual(
                imp._api_reference(
                    session_id="SID", course_id=9, node_id=103,
                    task_id=58, extension=".mpc",
                ),
                ("", ""),
            )
        with patch.object(imp, "fetch_task_solution") as fetch_task, patch.object(
            imp, "get_solutions_from_dl", return_value={"solutions": []},
        ):
            self.assertEqual(
                imp._api_reference(
                    session_id="SID", course_id=9, node_id=104,
                    task_id=None, extension=".mpc",
                ),
                ("", ""),
            )
        fetch_task.assert_not_called()


class DlApiImportExtraTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="dlimport", password="x",
        )

    def test_import_from_dl_api_validation(self):
        with self.assertRaisesMessage(imp.FindErrorImportError, "сессия DL"):
            imp.import_from_dl_api(user=self.user, session_id="", course_id=1)
        with self.assertRaisesMessage(imp.FindErrorImportError, "Укажите id курса"):
            imp.import_from_dl_api(user=self.user, session_id="SID", course_id=None)

    def test_import_from_dl_api_no_nodes_fails_batch(self):
        with patch.object(imp, "fetch_node_tree", return_value={"tree": []}):
            with self.assertRaisesMessage(imp.FindErrorImportError, "не найдено задач"):
                imp.import_from_dl_api(
                    user=self.user, session_id="SID", course_id=77,
                    folder_node_id=10,
                )
        batch = FindErrorImportBatch.objects.get(dataset_key="dl_api_77")
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_FAILED)
        self.assertIn("не найдено задач", batch.error_message)
        self.assertEqual(batch.source_kind, FindErrorImportBatch.SOURCE_DL_API)
        self.assertEqual(batch.params["folder_node_id"], 10)

    def test_import_from_dl_api_success_skip_dedup_limit_reference(self):
        def fake_info(node_id, session_id, course_id=None):
            if node_id == 1:
                raise DLApiError("нет задачи")
            if node_id == 4:
                return {"name": "All correct", "statement": "S4"}
            return {
                "name": f"Task {node_id}" if node_id != 3 else "",
                "statement": "  Условие  ",
                "taskId": 55 if node_id == 2 else None,
            }

        def fake_solutions(session_id, course_id, node_id, **kwargs):
            if node_id == 2:
                raise DLApiError("нет решений")
            if node_id == 4:
                return {"solutions": [
                    {"code": "correct", "isCorrect": True},
                    {"code": "   ", "isCorrect": False},
                ]}
            return {"solutions": [
                {"code": "correct", "isCorrect": True},
                {"code": "   ", "isCorrect": False},
                {"code": "bad one", "isCorrect": False, "queueId": 5},
                {"code": "bad one", "isCorrect": False, "queueId": 6},
                {"code": "bad two", "isCorrect": False},
                {"code": "bad three", "isCorrect": False, "queueId": 7},
            ]}

        with patch.object(imp, "fetch_task_info", side_effect=fake_info), patch.object(
            imp, "get_solutions_from_dl", side_effect=fake_solutions,
        ), patch.object(
            imp, "_api_reference",
            return_value=("int good;", "dl_solution"),
        ) as api_ref:
            batch = imp.import_from_dl_api(
                user=self.user, session_id="SID", course_id=1415,
                node_ids=["1", "2", 3, "4"], extension=".mpc",
                limit_per_task=2,
            )
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_READY)
        self.assertEqual(batch.counts, {
            "groups": 1,
            "skipped_nodes": 2,
            "cases": 2,
            "labeled_cases": 0,
            "groups_with_reference": 1,
        })
        self.assertEqual(batch.source_kind, FindErrorImportBatch.SOURCE_DL_API)
        api_ref.assert_called_once_with(
            session_id="SID", course_id=1415, node_id=3,
            task_id=None, extension=".mpc",
        )
        group = FindErrorCaseGroup.objects.get(source_ref="dl_api_1415/3")
        self.assertEqual(group.name, "DL 3")
        self.assertEqual(group.statement, "Условие")
        self.assertEqual(group.reference_code, "int good;")
        self.assertEqual(group.reference_source, "dl_solution")
        self.assertIsNone(group.dl_task_id)
        cases = list(group.cases.order_by("name"))
        self.assertEqual(len(cases), 2)
        self.assertEqual(
            {case.name for case in cases},
            {"dl_5", f"dl_{imp.source_hash('bad two', ())[:8]}"},
        )
        self.assertTrue(all(case.labels_status == "unknown" for case in cases))

    def test_import_from_dl_api_updates_task_id_and_skips_empty_reference(self):
        with patch.object(
            imp, "fetch_task_info",
            return_value={"name": "T", "statement": "S", "taskId": "55"},
        ), patch.object(
            imp, "get_solutions_from_dl",
            return_value={"solutions": [
                {"code": "int bad;", "isCorrect": False, "queueId": 9},
            ]},
        ), patch.object(imp, "_api_reference", return_value=("", "")):
            batch = imp.import_from_dl_api(
                user=self.user, session_id="SID", course_id=20, node_ids=[3],
                extension="",
            )
        self.assertEqual(batch.counts["groups"], 1)
        self.assertEqual(batch.counts["cases"], 1)
        self.assertEqual(batch.counts["groups_with_reference"], 0)
        group = FindErrorCaseGroup.objects.get(source_ref="dl_api_20/3")
        self.assertEqual(group.dl_task_id, 55)
        self.assertEqual(group.file_extension, ".mpc")
        self.assertEqual(group.reference_code, "")
        self.assertEqual(group.reference_source, "")

    def test_import_from_dl_api_generic_error_wraps_and_fails_batch(self):
        with patch.object(
            imp, "_api_task_nodes", side_effect=RuntimeError("boom"),
        ):
            with self.assertRaisesMessage(
                imp.FindErrorImportError,
                "Не удалось импортировать из DL API: boom",
            ):
                imp.import_from_dl_api(
                    user=self.user, session_id="SID", course_id=88,
                    node_ids=[1], extension=".mpc",
                )
        batch = FindErrorImportBatch.objects.get(dataset_key="dl_api_88")
        self.assertEqual(batch.status, FindErrorImportBatch.STATUS_FAILED)
        self.assertIn("boom", batch.error_message)
        self.assertIsNotNone(batch.finished_at)
