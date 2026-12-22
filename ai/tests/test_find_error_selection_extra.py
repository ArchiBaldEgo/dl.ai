"""Дополнительные тесты ``ai/services/find_error_selection.py``.

Покрывают payload'ы, токены временных архивов, разбор ZIP (задачи/программы),
импорт из DL/архива, получение программ из DL и поиск по базе.
"""

import io
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Count
from django.test import SimpleTestCase, TestCase

from ai.integrations.dl_api_client import DLApiError
from ai.models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorImportBatch,
    ProgrammingLanguage,
    Topic,
)
from ai.services import find_error_selection as selection
from ai.services.find_error_import import (
    FindErrorImportError,
    source_hash,
)

UPLOAD_CACHE_PREFIX = f"{selection.UPLOAD_CACHE_KEY}:"


def _zip_upload(files, name="archive.zip"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files:
            archive.writestr(path, content)
    return SimpleUploadedFile(
        name, buffer.getvalue(), content_type="application/zip",
    )


class _UploadCleanupMixin:
    def _remember_token(self, token):
        self.addCleanup(selection._delete_upload, token)
        return token


class SelectionPayloadTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="Задача", source_ref="ds/1",
            programming_language=self.lang, statement="Условие " + "x" * 400,
            file_extension=".pas", dl_node_id=1, dl_course_id=2,
            dl_task_id=3, reference_code="program ref;", topic_name="Тема",
        )

    def test_group_payload_without_annotation_counts_cases(self):
        case = FindErrorCase.objects.create(
            group=self.group, name="1", source_ref="ds/1/1", code="bad",
        )
        payload = selection.group_payload(self.group)
        self.assertEqual(payload["cases_count"], 1)
        self.assertEqual(payload["language"], "Pascal")
        self.assertEqual(payload["language_id"], self.lang.pk)
        self.assertTrue(payload["has_statement"])
        self.assertEqual(len(payload["statement_preview"]), 300)
        self.assertTrue(payload["has_reference"])
        self.assertEqual(payload["extension"], ".pas")
        self.assertEqual(payload["dl_task_id"], 3)
        self.assertEqual(payload["topic_name"], "Тема")

        annotated = FindErrorCaseGroup.objects.annotate(
            cases_count=Count("cases"),
        ).get(pk=self.group.pk)
        self.assertEqual(selection.group_payload(annotated)["cases_count"], 1)

    def test_group_payload_uses_annotation_and_empty_language(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="Без языка", source_ref="ds/2",
        )
        payload = selection.group_payload(SimpleNamespace(
            pk=group.pk,
            name=group.name,
            dataset=group.dataset,
            source_ref=group.source_ref,
            programming_language_id=None,
            programming_language=None,
            topic_name="",
            file_extension="",
            dl_node_id=None,
            dl_course_id=None,
            dl_task_id=None,
            statement="",
            reference_code="",
            cases_count=5,
        ))
        self.assertEqual(payload["cases_count"], 5)
        self.assertEqual(payload["language"], "")
        self.assertEqual(payload["language_id"], None)
        self.assertFalse(payload["has_statement"])
        self.assertFalse(payload["has_reference"])

    def test_case_payload_sorts_labels_and_exposes_flags(self):
        case = FindErrorCase.objects.create(
            group=self.group, name="bad", source_ref="ds/1/bad", code="x",
            status=FindErrorCase.STATUS_READY, labels_status="known",
        )
        FindErrorCaseLabel.objects.create(case=case, code=17, text="b")
        FindErrorCaseLabel.objects.create(case=case, code=3, text="a")
        payload = selection.case_payload(case)
        self.assertEqual(payload["codes"], [3, 17])
        self.assertEqual(payload["group"], "Задача")
        self.assertEqual(payload["group_id"], self.group.pk)
        self.assertEqual(payload["ref"], "ds/1/bad")
        self.assertTrue(payload["has_statement"])
        self.assertTrue(payload["has_reference"])


class UploadTokenTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.user = get_user_model().objects.create_user(
            username="owner", password="x",
        )
        self.other = get_user_model().objects.create_user(
            username="other", password="x",
        )

    def test_register_load_delete_roundtrip(self):
        root = self.base / "upload1"
        root.mkdir()
        token = selection._register_upload(
            root, user=self.user, manifest={"mode": "tasks", "tasks": []},
        )
        self.assertTrue((root / "manifest.json").is_file())
        loaded_root, manifest = selection._load_upload(token, self.user)
        self.assertEqual(loaded_root, root)
        self.assertEqual(manifest["mode"], "tasks")
        # Владелец None (гостевой/системный импорт) не привязан к пользователю.
        root2 = self.base / "upload2"
        root2.mkdir()
        anon_token = selection._register_upload(
            root2, user=None, manifest={"mode": "tasks"},
        )
        self.assertEqual(selection._load_upload(anon_token, self.other)[1], {"mode": "tasks"})

        selection._delete_upload(token)
        self.assertFalse(root.exists())
        self.assertIsNone(selection.cache.get(f"{UPLOAD_CACHE_PREFIX}{token}"))

        selection._delete_upload(token)  # повторно — без ошибок
        selection._delete_upload(anon_token)

    def test_load_upload_errors(self):
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "токен потерян"):
            selection._load_upload("", self.user)
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "устарел"):
            selection._load_upload("missing-token", self.user)

        root = self.base / "upload3"
        root.mkdir()
        token = selection._register_upload(
            root, user=self.user, manifest={"mode": "tasks"},
        )
        self.addCleanup(selection._delete_upload, token)
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "другим пользователем"):
            selection._load_upload(token, self.other)

        (root / "manifest.json").unlink()
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Данные архива потеряны"):
            selection._load_upload(token, self.user)

    def test_cleanup_old_uploads_removes_only_stale_dirs(self):
        old_dir = self.base / f"{selection.UPLOAD_DIR_PREFIX}old"
        old_dir.mkdir()
        new_dir = self.base / f"{selection.UPLOAD_DIR_PREFIX}new"
        new_dir.mkdir()
        old_file = self.base / f"{selection.UPLOAD_DIR_PREFIX}file"
        old_file.write_text("x")
        old_time = 1_000_000_000
        os.utime(old_dir, (old_time, old_time))
        os.utime(new_dir, (old_time * 2, old_time * 2))
        os.utime(old_file, (old_time, old_time))
        with patch(
            "ai.services.find_error_selection.tempfile.gettempdir",
            return_value=str(self.base),
        ):
            selection._cleanup_old_uploads()
        self.assertFalse(old_dir.exists())
        self.assertTrue(new_dir.exists())
        self.assertTrue(old_file.exists())

    def test_cleanup_swallows_rmtree_oserror(self):
        old_dir = self.base / f"{selection.UPLOAD_DIR_PREFIX}locked"
        old_dir.mkdir()
        old_time = 1_000_000_000
        os.utime(old_dir, (old_time, old_time))
        with patch(
            "ai.services.find_error_selection.tempfile.gettempdir",
            return_value=str(self.base),
        ), patch(
            "ai.services.find_error_selection.shutil.rmtree",
            side_effect=OSError("locked"),
        ):
            selection._cleanup_old_uploads()
        self.assertTrue(old_dir.exists())

    def test_safe_file_rejects_escape_and_missing(self):
        root = self.base / "root"
        unpacked = root / "unpacked"
        (unpacked / "task").mkdir(parents=True)
        good = unpacked / "task" / "1.pas"
        good.write_text("program x;")
        (self.base / "secret.pas").write_text("secret")
        self.assertEqual(
            selection._safe_file(root, "task/1.pas").resolve(), good.resolve(),
        )
        with self.assertRaises(selection.FindErrorSelectionError):
            selection._safe_file(root, "../secret.pas")
        with self.assertRaises(selection.FindErrorSelectionError):
            selection._safe_file(root, "task/missing.pas")
        with self.assertRaises(selection.FindErrorSelectionError):
            selection._safe_file(root, "task")


class ParseArchiveTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_parse_url_line_variants(self):
        self.assertEqual(
            selection._parse_url_line(
                "https://dl.gsu.by/task.jsp?nid=12&cid=34",
            ),
            (12, 34, True),
        )
        self.assertEqual(
            selection._parse_url_line("NID=7"),
            (7, None, True),
        )
        self.assertEqual(
            selection._parse_url_line("http://example.org/x"),
            (None, None, True),
        )
        self.assertEqual(
            selection._parse_url_line("просто текст"),
            (None, None, False),
        )
        self.assertEqual(selection._parse_url_line(""), (None, None, False))

    def test_legacy_task_for_dir_variants(self):
        no_url = self.base / "no-url"
        no_url.mkdir()
        self.assertIsNone(selection._legacy_task_for_dir(no_url))

        empty_url = self.base / "empty-url"
        empty_url.mkdir()
        (empty_url / "url.txt").write_text("")
        self.assertIsNone(selection._legacy_task_for_dir(empty_url))

        not_url = self.base / "not-url"
        not_url.mkdir()
        (not_url / "url.txt").write_text("не ссылка")
        self.assertIsNone(selection._legacy_task_for_dir(not_url))

        task_dir = self.base / "task-dir"
        task_dir.mkdir()
        (task_dir / "url.txt").write_text("https://dl.gsu.by/task.jsp?nid=5&cid=6\n")
        (task_dir / "task.txt").write_text("  Условие из task.txt  ")
        legacy = selection._legacy_task_for_dir(task_dir)
        self.assertEqual(legacy["node_id"], 5)
        self.assertEqual(legacy["course_id"], 6)
        self.assertEqual(legacy["statement"], "Условие из task.txt")
        self.assertEqual(legacy["name"], "task-dir")

        fallback_dir = self.base / "fallback"
        fallback_dir.mkdir()
        (fallback_dir / "url.txt").write_text("nid=8\nПервая строка\nВторая строка")
        fallback = selection._legacy_task_for_dir(fallback_dir)
        self.assertEqual(fallback["node_id"], 8)
        self.assertEqual(fallback["course_id"], None)
        self.assertEqual(fallback["statement"], "Первая строка\nВторая строка")

        info_dir = self.base / "info"
        info_dir.mkdir()
        (info_dir / "url.txt").write_text("http://x\n")
        (info_dir / "info.txt").write_text("  info text  ")
        self.assertEqual(
            selection._legacy_task_for_dir(info_dir)["statement"], "info text",
        )

    def test_collect_tasks_legacy_and_new_format_skips_service_files(self):
        root = self.base / "unpacked"
        root.mkdir()
        # Корневой legacy-формат.
        (root / "url.txt").write_bytes("nid=1&cid=2\n".encode("cp1251"))
        (root / "info.txt").write_text("Корневое условие")
        legacy = root / "legacy_task"
        legacy.mkdir()
        (legacy / "url.txt").write_text("nid=3&cid=4\nУсловие legacy")
        (legacy / "statement.txt").write_text("Условие legacy")
        # Новый формат — txt с URL в первой строке.
        nested = root / "branch"
        nested.mkdir()
        (nested / "zadacha.txt").write_text("nid=5&cid=6\nУсловие новой")
        # Служебные/невалидные файлы.
        (nested / "error_3.txt").write_text("nid=99\n")
        (nested / "task.txt").write_text("nid=98\n")
        (nested / "empty.txt").write_text("")
        (nested / "plain.txt").write_text("просто текст\nnid=7")

        tasks = selection._collect_tasks(root)
        paths = {task["path"]: task for task in tasks}
        self.assertIn("", paths)
        self.assertEqual(paths[""]["node_id"], 1)
        self.assertEqual(paths["legacy_task"]["node_id"], 3)
        self.assertEqual(paths["legacy_task"]["statement"], "Условие legacy")
        self.assertIn("branch/zadacha.txt", paths)
        self.assertEqual(paths["branch/zadacha.txt"]["node_id"], 5)
        self.assertEqual(paths["branch/zadacha.txt"]["name"], "zadacha")
        self.assertNotIn("branch/error_3.txt", paths)
        self.assertNotIn("branch/plain.txt", paths)
        # Сортировка по имени (case-insensitive), затем по пути.
        names = [t["name"].lower() for t in tasks]
        self.assertEqual(names, sorted(names))

    def test_collect_tasks_raises_when_no_tasks(self):
        root = self.base / "empty"
        root.mkdir()
        (root / "info.txt").write_text("nid=1")
        with self.assertRaises(FindErrorImportError):
            selection._collect_tasks(root)

    def test_build_tree_and_tasks_tree_sorting(self):
        entries = [
            (["z"], {"name": "z.zip", "path": "z", "is_folder": False}),
            (["a", "b"], {"name": "leaf", "path": "a/b/leaf", "is_folder": False}),
            ([], {"name": "root", "path": ".", "is_folder": False}),
        ]
        tree = selection._build_tree(entries)
        by_name = {node["name"]: node for node in tree}
        self.assertEqual(set(by_name), {"a", "root", "z"})
        self.assertTrue(by_name["a"]["is_folder"])
        self.assertEqual(by_name["a"]["children"][0]["name"], "b")
        self.assertEqual(
            by_name["a"]["children"][0]["children"][0]["name"], "leaf",
        )
        self.assertNotIn("_map", by_name["a"])

        tasks = [
            {"path": ".", "name": "RootTask", "node_id": 1, "statement": "s"},
            {"path": "dir/one.txt", "name": "One", "node_id": 2, "course_id": 3},
            {"path": "dir/two", "name": "Two", "node_id": None},
        ]
        tasks_tree = selection._tasks_tree(tasks)
        by_name = {node["name"]: node for node in tasks_tree}
        self.assertEqual(set(by_name), {"dir", "RootTask"})
        dir_children = by_name["dir"]["children"]
        self.assertEqual([child["name"] for child in dir_children], ["One", "Two"])
        self.assertEqual(dir_children[0]["path"], "dir/one.txt")
        self.assertEqual(dir_children[0]["kind"], "task")
        self.assertEqual(dir_children[0]["node_id"], 2)

    def test_programs_tree_suggests_group_by_node_and_folder_name(self):
        root = self.base / "unpacked"
        task_dir = root / "folder_task"
        sub = task_dir / "sub"
        sub.mkdir(parents=True)
        (task_dir / "task.txt").write_text("nid=77&cid=1\n")
        file_by_nid = sub / "a.pas"
        file_by_nid.write_text("program a;")
        by_name_dir = root / "NamedGroup"
        by_name_dir.mkdir()
        file_by_name = by_name_dir / "b.pas"
        file_by_name.write_text("program b;")
        file_none = root / "unknown" / "c.pas"
        file_none.parent.mkdir()
        file_none.write_text("program c;")

        groups = [
            SimpleNamespace(pk=10, dl_node_id=77, name="Group By Node"),
            SimpleNamespace(pk=20, dl_node_id=None, name="namedgroup"),
        ]
        tree = selection._programs_tree(
            root, [file_by_nid, file_by_name, file_none], groups,
        )
        leaves = {}

        def collect(nodes):
            for node in nodes:
                if node.get("is_folder"):
                    collect(node["children"])
                else:
                    leaves[node["path"]] = node

        collect(tree)
        self.assertEqual(leaves["folder_task/sub/a.pas"]["suggested_group_id"], 10)
        self.assertEqual(leaves["NamedGroup/b.pas"]["suggested_group_id"], 20)
        self.assertIsNone(leaves["unknown/c.pas"]["suggested_group_id"])
        self.assertEqual(leaves["folder_task/sub/a.pas"]["extension"], ".pas")
        self.assertEqual(leaves["folder_task/sub/a.pas"]["folder_path"], "folder_task/sub")


class InspectArchiveTests(_UploadCleanupMixin, SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.user = SimpleNamespace(pk=501)

    def test_inspect_validation_errors(self):
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не передан"):
            selection.inspect_archive(uploaded_file=None, user=self.user, mode="tasks")
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Неизвестный режим"):
            selection.inspect_archive(
                uploaded_file=_zip_upload([("a.txt", "nid=1")]),
                user=self.user, mode="bad",
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Архив пуст"):
            selection.inspect_archive(
                uploaded_file=SimpleNamespace(read=lambda: b""),
                user=self.user, mode="tasks",
            )

    def test_inspect_tasks_success_and_default_dataset(self):
        upload = _zip_upload([
            ("tasks/task1.txt", "https://dl.gsu.by/task.jsp?nid=123&cid=1450\nУсловие"),
            ("tasks/bad.txt", "просто текст"),
        ], name="my_dataset.zip")
        payload = selection.inspect_archive(
            uploaded_file=upload, user=self.user, mode="tasks",
        )
        token = self._remember_token(payload["token"])
        self.assertEqual(payload["dataset"], "archive_my_dataset")
        self.assertEqual(payload["counts"], {"tasks": 1})
        self.assertTrue(payload["tree"])
        root, manifest = selection._load_upload(token, self.user)
        self.assertEqual(manifest["mode"], "tasks")
        self.assertEqual(manifest["tasks"][0]["node_id"], 123)
        self.assertTrue((root / "unpacked" / "tasks" / "task1.txt").is_file())

    def test_inspect_tasks_no_tasks_cleans_temp_dir(self):
        bad_root = self.base / "bad-root"
        upload = _zip_upload([("info.txt", "нет ссылки")], name="x.zip")
        with patch(
            "ai.services.find_error_selection.tempfile.mkdtemp",
            return_value=str(bad_root),
        ):
            with self.assertRaises(FindErrorImportError):
                selection.inspect_archive(
                    uploaded_file=upload, user=self.user, mode="tasks",
                    dataset_key="ds",
                )
        self.assertFalse(bad_root.exists())

    def test_inspect_programs_requires_extension_and_cleans_up(self):
        bad_root = self.base / "bad-root-prog"
        upload = _zip_upload([("a.pas", "program a;")])
        with patch(
            "ai.services.find_error_selection.tempfile.mkdtemp",
            return_value=str(bad_root),
        ):
            with self.assertRaisesMessage(
                selection.FindErrorSelectionError, "Выберите язык",
            ):
                selection.inspect_archive(
                    uploaded_file=upload, user=self.user, mode="programs",
                )
        self.assertFalse(bad_root.exists())

    def test_inspect_programs_success_suggests_group_and_ignores_other_files(self):
        group = SimpleNamespace(pk=33, dl_node_id=123, name="task1")
        upload = _zip_upload([
            ("programs/task1/url.txt", "nid=123&cid=1450\n"),
            ("programs/task1/bad.pas", "program bad;"),
            ("programs/task1/notes.txt", "ignored"),
            ("programs/task1/bad.mpc", "int ignored;"),
        ])
        payload = selection.inspect_archive(
            uploaded_file=upload, user=self.user, mode="programs",
            extension=".PAS", groups=[group],
        )
        token = self._remember_token(payload["token"])
        self.assertEqual(payload["dataset"], "archive_archive")
        self.assertEqual(payload["counts"], {"files": 1})
        root, manifest = selection._load_upload(token, self.user)
        self.assertEqual(manifest["extension"], ".pas")
        self.assertEqual(manifest["files"], ["programs/task1/bad.pas"])

        leaves = []
        def walk(nodes):
            for node in nodes:
                if node["is_folder"]:
                    walk(node["children"])
                else:
                    leaves.append(node)
        walk(payload["tree"])
        self.assertEqual(len(leaves), 1)
        self.assertEqual(leaves[0]["suggested_group_id"], 33)

    def test_inspect_bad_zip_cleans_temp_dir(self):
        bad_root = self.base / "bad-zip-root"
        upload = SimpleUploadedFile(
            "broken.zip", b"not a zip", content_type="application/zip",
        )
        with patch(
            "ai.services.find_error_selection.tempfile.mkdtemp",
            return_value=str(bad_root),
        ):
            with self.assertRaises(FindErrorImportError):
                selection.inspect_archive(
                    uploaded_file=upload, user=self.user, mode="tasks",
                )
        self.assertFalse(bad_root.exists())


class SelectionImportDlTests(_UploadCleanupMixin, TestCase):
    def setUp(self):
        self.lang_pascal = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.lang_cmpa = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.lang_unknown = ProgrammingLanguage.objects.create(language_name="Мутный")
        self.topic = Topic.objects.create(
            topic_name_ru="Тема", programming_language=self.lang_pascal,
        )
        self.user = get_user_model().objects.create_user(
            username="importer", password="x",
        )

    def test_language_extension_errors_and_success(self):
        language, extension = selection._language_extension(self.lang_pascal.pk)
        self.assertEqual(language, self.lang_pascal)
        self.assertEqual(extension, ".pas")
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Выберите язык"):
            selection._language_extension(999999)
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не определено расширение"):
            selection._language_extension(self.lang_unknown.pk)

    def test_group_for_language_updates_same_or_empty_and_creates_scoped(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="G", source_ref="ds/g",
            programming_language=self.lang_pascal, file_extension=".pas",
            reference_code="program ref;", reference_source="archive",
            reference_hash="h",
        )
        same = selection._group_for_language(group, self.lang_pascal, ".pas")
        self.assertEqual(same.pk, group.pk)
        self.assertEqual(same.file_extension, ".pas")

        empty_group = FindErrorCaseGroup.objects.create(
            dataset="ds", name="E", source_ref="ds/e",
        )
        updated = selection._group_for_language(empty_group, self.lang_cmpa, ".mpc")
        self.assertEqual(updated.pk, empty_group.pk)
        self.assertEqual(updated.programming_language_id, self.lang_cmpa.pk)
        self.assertEqual(updated.file_extension, ".mpc")

        # Группа с кейсами другого языка и тем же расширением — копия с эталоном.
        scoped_ref = f"ds/g__{self.lang_cmpa.pk}"
        FindErrorCase.objects.create(
            group=group, name="1", source_ref="ds/g/1", code="program a;",
        )
        scoped = selection._group_for_language(group, self.lang_cmpa, ".pas")
        self.assertNotEqual(scoped.pk, group.pk)
        self.assertEqual(scoped.source_ref, scoped_ref)
        self.assertEqual(scoped.programming_language_id, self.lang_cmpa.pk)
        self.assertEqual(scoped.file_extension, ".pas")
        self.assertEqual(scoped.reference_code, "program ref;")
        self.assertEqual(scoped.reference_hash, "h")
        self.assertEqual(scoped.statement, group.statement)

        # Повторный вызов находит уже созданную scoped-группу.
        again = selection._group_for_language(group, self.lang_cmpa, ".pas")
        self.assertEqual(again.pk, scoped.pk)
        self.assertEqual(FindErrorCaseGroup.objects.filter(source_ref=scoped_ref).count(), 1)

    def test_archive_reference_variants(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        (base / "correct.mpc").write_text(" mpc ref ")
        (base / "solution.i86").write_text(" asm ref ")
        (base / "correct").mkdir()
        (base / "correct" / "1.i86").write_text(" nested asm ")
        self.assertEqual(selection._archive_reference(base, ".mpc"), "mpc ref")
        self.assertEqual(selection._archive_reference(base, ".i86"), "asm ref")
        (base / "solution.i86").unlink()
        self.assertEqual(selection._archive_reference(base, ".i86"), "nested asm")
        self.assertEqual(
            selection._archive_reference(base, ""),
            "mpc ref",
        )
        empty = base / "empty"
        empty.mkdir()
        self.assertEqual(selection._archive_reference(empty, ".pas"), "")

    def test_import_selected_dl_tasks_validates_and_collects_errors(self):
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "сессия DL"):
            selection.import_selected_dl_tasks(
                user=self.user, session_id="", course_id=1, node_ids=[1],
                language_id=self.lang_pascal.pk,
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Не выбрано"):
            selection.import_selected_dl_tasks(
                user=self.user, session_id="SID", course_id=1, node_ids=["bad"],
                language_id=self.lang_pascal.pk,
            )

        with patch(
            "ai.services.find_error_selection.dl_api_client.fetch_task_info",
            side_effect=DLApiError("DL недоступен"),
        ):
            with self.assertRaisesMessage(selection.FindErrorSelectionError, "DL недоступен"):
                selection.import_selected_dl_tasks(
                    user=self.user, session_id="SID", course_id=1,
                    node_ids=[10], language_id=self.lang_pascal.pk,
                )

    def test_import_selected_dl_tasks_success_and_errors(self):
        def fake_fetch(node_id, session_id, course_id=None):
            if node_id == 102:
                raise DLApiError("Нет доступа")
            return {
                "name": "",
                "statement": "  Условие  ",
                "path": "Тема/Задача",
                "taskId": "55",
            }

        with patch(
            "ai.services.find_error_selection.dl_api_client.fetch_task_info",
            side_effect=fake_fetch,
        ) as fetch:
            result = selection.import_selected_dl_tasks(
                user=self.user, session_id="SID", course_id=1450,
                node_ids=["bad", 101, 102],
                language_id=self.lang_pascal.pk,
            )
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(result["errors"], [{"node_id": 102, "error": "Нет доступа"}])
        payload = result["groups"][0]
        self.assertEqual(payload["name"], "DL 101")
        self.assertEqual(payload["dl_node_id"], 101)
        self.assertEqual(payload["dl_course_id"], 1450)
        self.assertEqual(payload["dl_task_id"], 55)
        self.assertEqual(payload["topic_name"], "Тема")
        self.assertEqual(payload["language_id"], self.lang_pascal.pk)
        group = FindErrorCaseGroup.objects.get(pk=payload["id"])
        self.assertEqual(group.statement, "Условие")
        self.assertEqual(group.source_ref, "dl_api_1450/101")
        self.assertEqual(group.source_kind, FindErrorImportBatch.SOURCE_DL_API)

    def test_import_selected_dl_programs_empty_and_invalid_selections(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="dl", name="G", source_ref="dl/g",
            programming_language=self.lang_pascal,
        )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Не выбрано"):
            selection.import_selected_dl_programs(
                user=self.user, session_id="SID", selected=[],
                language_id=self.lang_pascal.pk,
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Не выбрано"):
            selection.import_selected_dl_programs(
                user=self.user, session_id="SID",
                selected=[
                    {"group_id": "bad", "code": "x"},
                    {"group_id": 999999, "code": "x"},
                    {"group_id": group.pk, "code": "   "},
                ],
                language_id=self.lang_pascal.pk,
            )
        self.assertFalse(FindErrorCase.objects.exists())

    def test_import_selected_dl_programs_success_and_reference_once(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="dl", name="G", source_ref="dl/g",
            programming_language=self.lang_pascal, dl_node_id=11,
            dl_course_id=22, dl_task_id=33,
        )
        selected = [
            {"group_id": str(group.pk), "code": "program bad1;", "queue_id": 77,
             "name": "MyCase"},
            {"group_id": group.pk, "code": "program bad2;", "code_hash": "deadbeef"},
            {"group_id": 999999, "code": "unknown group"},
            {"group_id": "bad", "code": "ignored"},
            {"group_id": group.pk, "code": "  "},
        ]
        with patch(
            "ai.services.find_error_selection._api_reference",
            return_value=("program good;", "dl_task"),
        ) as api_ref:
            result = selection.import_selected_dl_programs(
                user=self.user, session_id="SID", selected=selected,
                language_id=self.lang_pascal.pk,
            )
        api_ref.assert_called_once_with(
            session_id="SID", course_id=22, node_id=11, task_id=33,
            extension=".pas",
        )
        self.assertEqual(len(result["cases"]), 2)
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "program good;")
        self.assertEqual(group.reference_source, "dl_task")
        self.assertEqual(group.reference_hash, source_hash("program good;", ()))
        refs = set(FindErrorCase.objects.values_list("source_ref", flat=True))
        self.assertIn("dl/g/dl_77", refs)
        self.assertIn("dl/g/dl_deadbeef", refs)
        names = set(FindErrorCase.objects.values_list("name", flat=True))
        self.assertEqual(names, {"MyCase", "dl_deadbeef"})

    def test_import_selected_dl_programs_keeps_existing_reference(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="dl", name="G", source_ref="dl/g2",
            programming_language=self.lang_pascal,
            reference_code="existing ref",
        )
        with patch(
            "ai.services.find_error_selection._api_reference",
        ) as api_ref:
            selection.import_selected_dl_programs(
                user=self.user, session_id="SID",
                selected=[{"group_id": group.pk, "code": "program bad;"}],
                language_id=self.lang_pascal.pk,
            )
        api_ref.assert_not_called()
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "existing ref")

    def test_fetch_dl_programs_validation(self):
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "сессия DL"):
            selection.fetch_dl_programs(
                session_id="", group_ids=[], extension=".pas",
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Выберите язык"):
            selection.fetch_dl_programs(
                session_id="SID", group_ids=[], extension="  ",
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Некорректный список"):
            selection.fetch_dl_programs(
                session_id="SID", group_ids=["bad"], extension=".pas",
            )

    def test_fetch_dl_programs_errors_skip_and_dedup_limit(self):
        no_ids = FindErrorCaseGroup.objects.create(
            dataset="dl", name="A_no_ids", source_ref="dl/a",
        )
        api_error = FindErrorCaseGroup.objects.create(
            dataset="dl", name="B_api_error", source_ref="dl/b",
            dl_node_id=10, dl_course_id=20,
        )
        ok = FindErrorCaseGroup.objects.create(
            dataset="dl", name="C_ok", source_ref="dl/c",
            dl_node_id=30, dl_course_id=40,
            programming_language=self.lang_pascal,
        )

        def fake_solutions(session_id, course_id, node_id, **kwargs):
            if node_id == 10:
                raise DLApiError("ошибка DL")
            return {"solutions": [
                {"code": "correct", "isCorrect": True},
                {"code": "   ", "isCorrect": False},
                {"code": "bad one", "isCorrect": False, "queueId": 1},
                {"code": "bad one", "isCorrect": False, "queueId": 2},
                {"code": "bad two", "isCorrect": False},
                {"code": "bad three", "isCorrect": False, "queueId": 3},
            ]}

        with patch(
            "ai.services.find_error_selection.dl_api_client.get_solutions_from_dl",
            side_effect=fake_solutions,
        ) as fetch:
            result = selection.fetch_dl_programs(
                session_id="SID", group_ids=[no_ids.pk, api_error.pk, ok.pk],
                extension=" .PAS ", limit_per_task=2,
            )
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args.kwargs["extension"], "pas")
        errors = {err["group_id"]: err["error"] for err in result["errors"]}
        self.assertIn(no_ids.pk, errors)
        self.assertIn("nid/cid", errors[no_ids.pk])
        self.assertEqual(errors[api_error.pk], "ошибка DL")
        self.assertEqual(len(result["programs"]), 2)
        first, second = result["programs"]
        self.assertEqual(first["queue_id"], 1)
        self.assertEqual(first["name"], "dl_1")
        self.assertEqual(first["code"], "bad one")
        self.assertEqual(first["group_name"], "C_ok")
        self.assertEqual(first["code_hash"], source_hash("bad one", ()))
        self.assertEqual(second["queue_id"], 0)
        self.assertEqual(second["name"], f"dl_{source_hash('bad two', ())[:8]}")

        # Глобальный лимит MAX_DL_PROGRAMS_PER_TASK срабатывает без limit_per_task.
        with patch.object(selection, "MAX_DL_PROGRAMS_PER_TASK", 2), patch(
            "ai.services.find_error_selection.dl_api_client.get_solutions_from_dl",
            return_value={"solutions": [
                {"code": "a", "isCorrect": False, "queueId": 1},
                {"code": "b", "isCorrect": False, "queueId": 2},
                {"code": "c", "isCorrect": False, "queueId": 3},
            ]},
        ):
            capped = selection.fetch_dl_programs(
                session_id="SID", group_ids=[ok.pk], extension=".pas",
            )
        self.assertEqual(len(capped["programs"]), 2)


class SelectionArchiveImportTests(_UploadCleanupMixin, TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.other_lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.user = get_user_model().objects.create_user(
            username="arch", password="x",
        )
        self.topic = Topic.objects.create(
            topic_name_ru="Тема", programming_language=self.lang,
        )

    def _inspect_tasks(self, files, dataset="ds"):
        return selection.inspect_archive(
            uploaded_file=_zip_upload(files, name="tasks.zip"),
            user=self.user, mode="tasks", dataset_key=dataset,
        )

    def _inspect_programs(self, files, extension=".pas", groups=None):
        return selection.inspect_archive(
            uploaded_file=_zip_upload(files, name="progs.zip"),
            user=self.user, mode="programs", extension=extension,
            dataset_key="progs", groups=groups or [],
        )

    def test_import_selected_archive_tasks_validation_errors(self):
        progs = self._inspect_programs([("a.pas", "program a;")])
        token = self._remember_token(progs["token"])
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не для выбора задач"):
            selection.import_selected_archive_tasks(
                token=token, user=self.user, paths=["a.pas"],
                language_id=self.lang.pk,
            )

        tasks = self._inspect_tasks([
            ("Тема/task1.txt", "nid=123&cid=1450\nУсловие"),
        ])
        token = self._remember_token(tasks["token"])
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не найдена в архиве"):
            selection.import_selected_archive_tasks(
                token=token, user=self.user, paths=["missing.txt"],
                language_id=self.lang.pk,
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Не выбрано"):
            selection.import_selected_archive_tasks(
                token=token, user=self.user, paths=[],
                language_id=self.lang.pk,
            )

    def test_import_selected_archive_tasks_success_file_task_and_topic(self):
        tasks = self._inspect_tasks([
            ("Тема/task1.txt", "nid=123&cid=1450\nУсловие задачи"),
            ("Тема/correct.pas", "program good;"),
        ], dataset="arch")
        token = self._remember_token(tasks["token"])
        result = selection.import_selected_archive_tasks(
            token=token, user=self.user, paths=["Тема/task1.txt"],
            language_id=self.lang.pk,
        )
        self.assertEqual(len(result["groups"]), 1)
        payload = result["groups"][0]
        group = FindErrorCaseGroup.objects.get(pk=payload["id"])
        self.assertEqual(group.source_ref, "arch/Тема/task1.txt")
        self.assertEqual(group.dataset, "arch")
        self.assertEqual(group.dl_node_id, 123)
        self.assertEqual(group.dl_course_id, 1450)
        self.assertEqual(group.programming_language_id, self.lang.pk)
        self.assertEqual(group.file_extension, ".pas")
        self.assertEqual(group.statement_source, "info_txt")
        self.assertEqual(group.topic_name, "Тема")
        self.assertEqual(group.reference_code, "program good;")
        self.assertEqual(group.reference_source, "archive")
        self.assertEqual(payload["extension"], ".pas")
        # После импорта токен и временная папка удалены.
        self.assertIsNone(selection.cache.get(f"{UPLOAD_CACHE_PREFIX}{token}"))

    def test_import_selected_archive_tasks_legacy_root_path(self):
        tasks = self._inspect_tasks([
            ("url.txt", "nid=7&cid=8\n"),
            ("info.txt", "Корневое условие"),
            ("correct.mpc", "int good;"),
        ], dataset="legacy")
        token = self._remember_token(tasks["token"])
        result = selection.import_selected_archive_tasks(
            token=token, user=self.user, paths=[""],
            language_id=self.other_lang.pk,
        )
        group = FindErrorCaseGroup.objects.get(pk=result["groups"][0]["id"])
        self.assertEqual(group.source_ref, "legacy/")
        self.assertEqual(group.statement, "Корневое условие")
        self.assertEqual(group.reference_code, "int good;")
        self.assertEqual(group.file_extension, ".mpc")

    def test_import_selected_archive_programs_validation_errors(self):
        tasks = self._inspect_tasks([("task1.txt", "nid=1\nУсловие")])
        task_token = self._remember_token(tasks["token"])
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не для выбора программ"):
            selection.import_selected_archive_programs(
                token=task_token, user=self.user, selections=[],
                language_id=self.lang.pk,
            )

        progs = self._inspect_programs([("task/1.pas", "program a;")], extension=".mpc")
        token = self._remember_token(progs["token"])
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не совпадает"):
            selection.import_selected_archive_programs(
                token=token, user=self.user,
                selections=[{"path": "task/1.pas"}],
                language_id=self.lang.pk,
            )
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "не найден в архиве"):
            selection.import_selected_archive_programs(
                token=token, user=self.user,
                selections=[{"path": "missing.pas"}],
                language_id=self.other_lang.pk,
            )

    def test_import_selected_archive_programs_success_labels_and_reference(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="progs", name="task", source_ref="progs/task",
            programming_language=self.lang,
        )
        progs = self._inspect_programs([
            ("task/1/1.pas", "program bad;"),
            ("task/1/error_3.txt", "Не инициализирована"),
            ("task/1/correct.pas", "program good;"),
        ], groups=[group])
        token = self._remember_token(progs["token"])
        result = selection.import_selected_archive_programs(
            token=token, user=self.user,
            selections=[{"path": "task/1/1.pas", "group_id": group.pk}],
            language_id=self.lang.pk,
        )
        self.assertEqual(len(result["cases"]), 1)
        case = FindErrorCase.objects.get(pk=result["cases"][0]["id"])
        self.assertEqual(case.source_ref, f"{group.source_ref}/archive/task/1/1.pas")
        self.assertEqual(case.name, "1")
        self.assertEqual(case.labels_status, "known")
        self.assertEqual(list(case.labels.values_list("code", flat=True)), [3])
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "program good;")
        self.assertEqual(group.reference_source, "archive")
        self.assertEqual(group.reference_hash, source_hash("program good;", ()))
        self.assertIsNone(selection.cache.get(f"{UPLOAD_CACHE_PREFIX}{token}"))

    def test_import_selected_archive_programs_skips_invalid_and_keeps_reference(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="progs", name="task", source_ref="progs/task2",
            programming_language=self.lang, reference_code="existing",
        )
        progs = self._inspect_programs([
            ("task/1.pas", "program bad;"),
            ("task/correct.pas", "program good;"),
        ], groups=[group])
        token = self._remember_token(progs["token"])

        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Не выбрано"):
            selection.import_selected_archive_programs(
                token=token, user=self.user,
                selections=[
                    {"path": "task/1.pas", "group_id": "bad"},
                    {"path": "task/1.pas", "group_id": 999999},
                ],
                language_id=self.lang.pk,
            )

        result = selection.import_selected_archive_programs(
            token=token, user=self.user,
            selections=[{"path": "task/1.pas", "group_id": group.pk}],
            language_id=self.lang.pk,
        )
        self.assertEqual(len(result["cases"]), 1)
        group.refresh_from_db()
        self.assertEqual(group.reference_code, "existing")


class SelectionSearchTests(TestCase):
    def setUp(self):
        self.lang1 = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.lang2 = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.g1 = FindErrorCaseGroup.objects.create(
            dataset="ds1", name="Alpha", source_ref="ds1/alpha",
            programming_language=self.lang1, statement="Условие про массив",
            topic_name="Массивы", reference_code="program good;",
        )
        self.g2 = FindErrorCaseGroup.objects.create(
            dataset="ds2", name="Beta", source_ref="ds2/beta",
            programming_language=self.lang2,
        )
        self.c1 = FindErrorCase.objects.create(
            group=self.g1, name="bad_one", source_ref="ds1/alpha/bad_one",
            code="program bad_one;", status=FindErrorCase.STATUS_READY,
            labels_status="known", baseline_status="failed",
        )
        FindErrorCaseLabel.objects.create(case=self.c1, code=3, text="a")
        self.c2 = FindErrorCase.objects.create(
            group=self.g1, name="bad_two", source_ref="ds1/alpha/bad_two",
            code="program bad_two;", status=FindErrorCase.STATUS_DRAFT,
            labels_status="unknown", baseline_status="unknown",
        )
        FindErrorCaseLabel.objects.create(case=self.c2, code=17, text="b")
        self.c3 = FindErrorCase.objects.create(
            group=self.g2, name="wrong", source_ref="ds2/beta/wrong",
            code="int wrong;", status=FindErrorCase.STATUS_READY,
        )

    def test_search_tasks_filters_query_and_pagination(self):
        result = selection.search_tasks()
        self.assertEqual(result["total"], 2)
        self.assertFalse(result["truncated"])
        self.assertEqual([g["name"] for g in result["groups"]], ["Alpha", "Beta"])

        result = selection.search_tasks(language_id=self.lang2.pk)
        self.assertEqual([g["name"] for g in result["groups"]], ["Beta"])
        result = selection.search_tasks(dataset="ds1")
        self.assertEqual([g["name"] for g in result["groups"]], ["Alpha"])
        result = selection.search_tasks(has_statement=True)
        self.assertEqual([g["name"] for g in result["groups"]], ["Alpha"])
        result = selection.search_tasks(has_reference=True)
        self.assertEqual([g["name"] for g in result["groups"]], ["Alpha"])

        for query in ("alpha", "массив", "Массивы", "ds1/alpha"):
            result = selection.search_tasks(query=query)
            self.assertEqual(
                [g["name"] for g in result["groups"]], ["Alpha"], query,
            )

        limited = selection.search_tasks(limit=1)
        self.assertEqual(len(limited["groups"]), 1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["total"], 2)
        zero_limit = selection.search_tasks(limit=0)
        self.assertEqual(len(zero_limit["groups"]), 1)

    def test_search_programs_invalid_and_empty_group_ids(self):
        with self.assertRaisesMessage(selection.FindErrorSelectionError, "Некорректный список"):
            selection.search_programs(group_ids=["bad"])
        result = selection.search_programs(group_ids=[])
        self.assertEqual(result, {"cases": [], "total": 0, "truncated": False})

    def test_search_programs_filters(self):
        ids = [self.g1.pk, self.g2.pk]
        result = selection.search_programs(group_ids=ids)
        self.assertEqual(result["total"], 3)
        self.assertFalse(result["truncated"])

        result = selection.search_programs(
            group_ids=ids, language_id=self.lang2.pk,
        )
        self.assertEqual([c["name"] for c in result["cases"]], ["wrong"])

        result = selection.search_programs(
            group_ids=ids, status=FindErrorCase.STATUS_DRAFT,
        )
        self.assertEqual([c["name"] for c in result["cases"]], ["bad_two"])

        result = selection.search_programs(group_ids=ids, labels_status="unknown")
        self.assertEqual([c["name"] for c in result["cases"]], ["bad_two"])

        result = selection.search_programs(group_ids=ids, baseline_status="failed")
        self.assertEqual([c["name"] for c in result["cases"]], ["bad_one"])

        result = selection.search_programs(group_ids=ids, code=17)
        self.assertEqual([c["name"] for c in result["cases"]], ["bad_two"])

        for query in ("bad_one", "alpha/bad_one", "program bad_one"):
            result = selection.search_programs(group_ids=ids, query=query)
            self.assertEqual(
                [c["name"] for c in result["cases"]], ["bad_one"], query,
            )
        for query in ("Alpha", "массив"):
            result = selection.search_programs(group_ids=ids, query=query)
            self.assertEqual(
                [c["name"] for c in result["cases"]],
                ["bad_one", "bad_two"], query,
            )

        limited = selection.search_programs(group_ids=ids, limit=1)
        self.assertEqual(len(limited["cases"]), 1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["total"], 3)
        zero_limit = selection.search_programs(group_ids=ids, limit=0)
        self.assertEqual(len(zero_limit["cases"]), 1)
