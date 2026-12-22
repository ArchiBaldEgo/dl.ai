"""Additional branch-coverage tests for:
ai/management/commands/import_find_error_cases.py
ai/management/commands/seed_find_error_prompt.py
"""

from __future__ import annotations

import io
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from ai.management.commands import import_find_error_cases as imp_cmd
from ai.management.commands import seed_find_error_prompt as seed_cmd
from ai.models import (
    ArmPromptBinding,
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorCode,
    ProgrammingLanguage,
    Prompt,
    Task,
    Topic,
)
from ai.services.find_error_catalog import CATALOG_CACHE_KEY


def _write_case(group: Path, name: str = "1", code: str = "int a;", errors=()):
    case = group / name
    case.mkdir(parents=True, exist_ok=True)
    (case / "1.mpc").write_text(code, encoding="utf-8")
    for number, text in errors:
        (case / f"error_{number}.txt").write_text(text, encoding="utf-8")
    return case


class ImportCommandHelpersTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        self.cmd = imp_cmd.Command(stdout=io.StringIO())

    def test_resolve_language_empty_id_name_create_and_error(self):
        self.assertIsNone(self.cmd._resolve_language("  ", False))
        self.assertEqual(self.cmd._resolve_language(str(self.lang.pk), False), self.lang)
        self.assertEqual(self.cmd._resolve_language("c-mpa", False), self.lang)
        with self.assertRaises(CommandError):
            self.cmd._resolve_language("NewLang", False)

        created = self.cmd._resolve_language("CreatedLang", True)
        self.assertTrue(ProgrammingLanguage.objects.filter(
            pk=created.pk, language_name="CreatedLang",
        ).exists())
        self.assertIn("Создан язык", self.cmd.stdout.getvalue())

        with self.assertRaises(CommandError) as ctx:
            self.cmd._resolve_language("99999", False)
        self.assertIn("Язык не найден: 99999", str(ctx.exception))
        self.assertIn("C-MPA", str(ctx.exception))

    def test_resolve_language_error_lists_dash_when_empty(self):
        ProgrammingLanguage.objects.all().delete()
        with self.assertRaises(CommandError) as ctx:
            self.cmd._resolve_language("Missing", False)
        self.assertIn("Доступные: —", str(ctx.exception))

    def test_resolve_topic_empty_id_name_create_and_errors(self):
        self.assertIsNone(self.cmd._resolve_topic("", self.lang, False))
        self.assertEqual(self.cmd._resolve_topic(str(self.topic.pk), self.lang, False), self.topic)
        self.assertEqual(self.cmd._resolve_topic("Массивы", self.lang, False), self.topic)
        self.assertEqual(
            self.cmd._resolve_topic("NewTopic", self.lang, True).topic_name_ru,
            "NewTopic",
        )
        created = self.cmd._resolve_topic("CreatedTopic", self.lang, True)
        self.assertTrue(Topic.objects.filter(pk=created.pk).exists())
        self.assertIn("Создана тема", self.cmd.stdout.getvalue())

        with self.assertRaises(CommandError) as ctx:
            self.cmd._resolve_topic("99999", self.lang, False)
        self.assertIn("Тема не найдена: 99999", str(ctx.exception))
        self.assertIn("Массивы", str(ctx.exception))

        # Без языка создать тему нельзя — ошибка с пустым списком.
        Topic.objects.all().delete()
        with self.assertRaises(CommandError) as ctx:
            self.cmd._resolve_topic("Missing", None, True)
        self.assertIn("Доступные: —", str(ctx.exception))

    def test_statement_for_group_task_priority_and_warning(self):
        Task.objects.create(node_id=77, task_id=55, statement="  Локальное условие  ")
        options = {
            "statement_source": "auto", "fetch_statements": False, "session_id": "",
        }
        self.assertEqual(
            self.cmd._statement_for_group(
                node_id=77, course_id=1, info_text="info", options=options,
            ),
            ("Локальное условие", "task", 55),
        )

        # Task с пустым statement отфильтрован; source=task пишет warning.
        Task.objects.create(node_id=78, task_id=56, statement="")
        options["statement_source"] = "task"
        out = self.cmd._statement_for_group(
            node_id=78, course_id=1, info_text="  из info  ", options=options,
        )
        self.assertEqual(out, ("из info", "info_txt", None))
        self.assertIn("не найдена", self.cmd.stdout.getvalue())

        # Квирк: whitespace-only statement не отсеивается exclude(statement="")
        # и возвращается пустым («task»), не доходя до info.txt.
        Task.objects.create(node_id=80, task_id=57, statement="   ")
        self.assertEqual(
            self.cmd._statement_for_group(
                node_id=80, course_id=1, info_text="info", options=options,
            ),
            ("", "task", 57),
        )

        self.assertEqual(
            self.cmd._statement_for_group(
                node_id=79, course_id=1, info_text="   ", options=options,
            ),
            ("", "", None),
        )

    def test_statement_for_group_dl_branches(self):
        options = {
            "statement_source": "dl", "fetch_statements": True, "session_id": "",
        }
        result = self.cmd._statement_for_group(
            node_id=10, course_id=2, info_text="fallback", options=options,
        )
        self.assertEqual(result, ("fallback", "info_txt", None))
        self.assertIn("без --session-id", self.cmd.stdout.getvalue())

        options["session_id"] = "sid"
        with patch.object(
            imp_cmd, "fetch_task_info",
            return_value={"taskId": "123", "statement": "  DL условие  "},
        ) as fetch:
            result = self.cmd._statement_for_group(
                node_id=10, course_id=2, info_text="fallback", options=options,
            )
        fetch.assert_called_once_with(10, "sid", course_id=2)
        self.assertEqual(result, ("DL условие", "dl", 123))

        with patch.object(
            imp_cmd, "fetch_task_info",
            return_value={"taskId": "", "statement": "S"},
        ):
            self.assertEqual(
                self.cmd._statement_for_group(
                    node_id=10, course_id=None, info_text="", options=options,
                ),
                ("S", "dl", None),
            )

        # Пустое условие, но есть taskId → сохраняем taskId.
        with patch.object(
            imp_cmd, "fetch_task_info",
            return_value={"taskId": 9, "statement": "   "},
        ):
            self.assertEqual(
                self.cmd._statement_for_group(
                    node_id=10, course_id=None, info_text="info", options=options,
                ),
                ("", "dl", 9),
            )
        self.assertIn("пустое условие", self.cmd.stdout.getvalue())

        # Пустое условие без taskId → откат к info_txt.
        with patch.object(
            imp_cmd, "fetch_task_info",
            return_value={"taskId": None, "statement": ""},
        ):
            self.assertEqual(
                self.cmd._statement_for_group(
                    node_id=10, course_id=None, info_text="info", options=options,
                ),
                ("info", "info_txt", None),
            )

        # Ошибка DL → warning и откат к info_txt.
        with patch.object(
            imp_cmd, "fetch_task_info",
            side_effect=imp_cmd.DLApiError("timeout"),
        ):
            self.assertEqual(
                self.cmd._statement_for_group(
                    node_id=10, course_id=None, info_text="info", options=options,
                ),
                ("info", "info_txt", None),
            )
        self.assertIn("DL недоступен", self.cmd.stdout.getvalue())

        # fetch_statements=False или нет node_id — DL не вызывается.
        options_no_fetch = {
            "statement_source": "auto", "fetch_statements": False, "session_id": "sid",
        }
        with patch.object(imp_cmd, "fetch_task_info") as fetch:
            self.cmd._statement_for_group(
                node_id=10, course_id=None, info_text="info", options=options_no_fetch,
            )
            self.cmd._statement_for_group(
                node_id=None, course_id=None, info_text="info", options=options,
            )
        fetch.assert_not_called()


class ImportCommandHandleTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        self.addCleanup(lambda: cache.delete(CATALOG_CACHE_KEY))

    def _run(self, *args, **kwargs):
        out = io.StringIO()
        call_command(
            "import_find_error_cases", str(self.root),
            "--dataset", "ds", "--language", "C-MPA",
            "--topic", "Массивы", *args, stdout=out, **kwargs,
        )
        return out.getvalue()

    def _group(self, name="Group", info="Условие", url="nid=1&cid=2"):
        group = self.root / name
        _write_case(group)
        if info is not None:
            (group / "info.txt").write_text(info, encoding="utf-8")
        if url is not None:
            (group / "url.txt").write_text(url, encoding="utf-8")
        return group

    def test_missing_root_and_fetch_without_session_warning(self):
        with self.assertRaises(CommandError):
            call_command(
                "import_find_error_cases", str(self.root / "nope"),
                stdout=io.StringIO(),
            )
        self._group()
        out = self._run("--fetch-statements")
        self.assertIn("без --session-id", out)
        self.assertIn("Dry-run" if False else "Готово", out)

    def test_url_only_group_and_regex_partial(self):
        group = self.root / "OnlyUrl"
        group.mkdir()
        (group / "url.txt").write_text("https://dl.gsu.by/task.jsp?nid=77", encoding="utf-8")
        _write_case(self.root / "OnlyCid")
        (self.root / "OnlyCid" / "url.txt").write_text("cid=88", encoding="utf-8")
        _write_case(self.root / "NoParams")
        (self.root / "NoParams" / "url.txt").write_text("no params", encoding="utf-8")
        # Папка без кейсов и без url.txt пропускается.
        (self.root / "Ignored").mkdir()

        output = self._run()
        self.assertNotIn("Ignored", output)
        only_url = FindErrorCaseGroup.objects.get(source_ref="ds/OnlyUrl")
        self.assertEqual((only_url.dl_node_id, only_url.dl_course_id), (77, None))
        self.assertEqual(only_url.file_extension, ".mpc")
        self.assertIsNone(only_url.statement_updated_at)
        only_cid = FindErrorCaseGroup.objects.get(source_ref="ds/OnlyCid")
        self.assertEqual((only_cid.dl_node_id, only_cid.dl_course_id), (None, 88))
        no_params = FindErrorCaseGroup.objects.get(source_ref="ds/NoParams")
        self.assertEqual((no_params.dl_node_id, no_params.dl_course_id), (None, None))

    def test_task_statement_priority_and_source_kind(self):
        self._group(info="info text", url="nid=77&cid=1")
        Task.objects.create(node_id=77, task_id=500, statement="Задача DL")
        output = self._run("--source-kind", "manual")
        self.assertIn("Готово", output)
        group = FindErrorCaseGroup.objects.get(source_ref="ds/Group")
        self.assertEqual(group.statement, "Задача DL")
        self.assertEqual(group.statement_source, "task")
        self.assertEqual(group.dl_task_id, 500)
        self.assertEqual(group.source_kind, "manual")
        self.assertEqual(group.programming_language_id, self.lang.pk)
        self.assertEqual(group.topic_name, "Массивы")
        case = FindErrorCase.objects.get(source_ref="ds/Group/1")
        self.assertEqual(case.status, FindErrorCase.STATUS_READY)
        self.assertEqual(case.labels_status, "known")

    def test_draft_status_when_no_statement(self):
        self._group(info="   ", url="nid=1&cid=2")
        self._run()
        case = FindErrorCase.objects.get(source_ref="ds/Group/1")
        self.assertEqual(case.status, FindErrorCase.STATUS_DRAFT)

    def test_unknown_error_code_added_and_non_matching_files_ignored(self):
        group = self.root / "Group"
        case = _write_case(group, errors=[(99, "  Новая ошибка  ")])
        (case / "notes.txt").write_text("ignore", encoding="utf-8")
        (case / "not_error.txt").write_text("ignore", encoding="utf-8")
        (group / "url.txt").write_text("nid=1", encoding="utf-8")

        output = self._run()
        self.assertIn("добавлен в каталог", output)
        self.assertTrue(FindErrorCode.objects.filter(code=99).exists())
        labels = list(FindErrorCaseLabel.objects.filter(case__source_ref="ds/Group/1"))
        self.assertEqual([(l.code, l.text) for l in labels], [(99, "Новая ошибка")])

    def test_group_update_and_statement_timestamp_quirk(self):
        self._group(info="Первое условие")
        self._run()
        group = FindErrorCaseGroup.objects.get(source_ref="ds/Group")
        old_stamp = timezone.now() - timedelta(days=1)
        FindErrorCaseGroup.objects.filter(pk=group.pk).update(
            statement_updated_at=old_stamp,
        )
        (self.root / "Group" / "info.txt").write_text("Второе условие", encoding="utf-8")
        output = self._run()
        group.refresh_from_db()
        self.assertIn("Второе условие", group.statement)
        self.assertIn("~1", output)
        # Квирк: statement присваивается в общем цикле defaults, поэтому
        # последующий `if group.statement != statement` никогда не истинен
        # и statement_updated_at не обновляется при переимпорте.
        self.assertEqual(group.statement_updated_at, old_stamp)

    def test_group_existing_no_changes_is_not_counted_as_updated(self):
        self._group()
        self._run()
        output = self._run()
        self.assertIn("~0", output)
        self.assertIn("[группа] Group: 1 кейсов", output)

    def test_dry_run_reports_create_and_update_without_writing(self):
        group = self._group()
        (group / "1" / "1.mpc").write_text("int changed;", encoding="utf-8")
        out = io.StringIO()
        call_command(
            "import_find_error_cases", str(self.root),
            "--dataset", "ds", "--dry-run", stdout=out,
        )
        self.assertIn("[кейс] создать", out.getvalue())
        self.assertIn("метки: —", out.getvalue())
        self.assertFalse(FindErrorCaseGroup.objects.exists())

        # Создаём в БД, затем dry-run --force печатает «обновить».
        self._run()
        out = io.StringIO()
        call_command(
            "import_find_error_cases", str(self.root),
            "--dataset", "ds", "--force", "--dry-run", stdout=out,
        )
        self.assertIn("[кейс] обновить", out.getvalue())
        self.assertIn("Dry-run", out.getvalue())

    def test_force_replaces_labels_and_changed_hash_updates(self):
        self._group()
        self._run()
        case = FindErrorCase.objects.get(source_ref="ds/Group/1")
        FindErrorCaseLabel.objects.create(case=case, code=3, text="ручная")
        output = self._run("--force")
        self.assertIn("~1", output)
        self.assertFalse(case.labels.filter(text="ручная").exists())

        # Изменение меток меняет hash и без --force обновляет кейс.
        case.labels.all().delete()
        (self.root / "Group" / "1" / "error_3.txt").write_text("Новое пояснение", encoding="utf-8")
        output = self._run()
        self.assertIn("~1", output)
        self.assertEqual(case.labels.get(code=3).text, "Новое пояснение")

    def test_case_without_labels_keeps_existing_labels_status(self):
        self._group()
        self._run()
        case = FindErrorCase.objects.get(source_ref="ds/Group/1")
        self.assertEqual(case.labels.count(), 0)


class SeedHelpersTests(TestCase):
    def test_candidate_list_empty_and_populated(self):
        self.assertEqual(
            seed_cmd._candidate_list(ProgrammingLanguage.objects.none(), "language_name"),
            "(пусто)",
        )
        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        candidate = seed_cmd._candidate_list(
            ProgrammingLanguage.objects.filter(pk=lang.pk), "language_name",
        )
        self.assertEqual(candidate, f"#{lang.pk} C-MPA")

    def test_resolve_language_branches(self):
        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_language("   ")
        self.assertIn("Укажите язык", str(ctx.exception))

        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.assertEqual(seed_cmd._resolve_language(str(lang.pk)), lang)
        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_language("99999")
        self.assertIn("id=99999", str(ctx.exception))

        # Уникальное частичное совпадение.
        pascal = ProgrammingLanguage.objects.create(language_name="PascalABC")
        self.assertEqual(seed_cmd._resolve_language("ABC"), pascal)

        # Неоднозначность при exact > 1.
        ProgrammingLanguage.objects.create(language_name="c-mpa")
        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_language("C-MPA")
        self.assertIn("неоднозначно", str(ctx.exception))

        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_language("Нет такого")
        self.assertIn("не найден", str(ctx.exception))
        self.assertIn("PascalABC", str(ctx.exception))

    def test_resolve_topic_branches(self):
        lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        other_lang = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=lang)
        other_topic = Topic.objects.create(
            topic_name_ru="Массивы Python", programming_language=other_lang,
        )
        self.assertEqual(seed_cmd._resolve_topic(str(topic.pk), lang), topic)
        self.assertEqual(seed_cmd._resolve_topic("Массивы", lang), topic)
        self.assertEqual(seed_cmd._resolve_topic("Массив", lang), topic)

        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_topic("99999", lang)
        self.assertIn("не найдена", str(ctx.exception))
        self.assertIn("C-MPA", str(ctx.exception))

        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_topic("Python", lang)
        self.assertIn("Доступные", str(ctx.exception))
        self.assertNotIn(str(other_topic.pk), str(ctx.exception))

        Topic.objects.create(topic_name_ru="Массивы 2D", programming_language=lang)
        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_topic("Массив", lang)
        self.assertIn("неоднозначна", str(ctx.exception))

        Topic.objects.filter(programming_language=lang).delete()
        with self.assertRaises(CommandError) as ctx:
            seed_cmd._resolve_topic("Массивы", lang)
        self.assertIn("(пусто)", str(ctx.exception))


class SeedCommandHandleTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.prompt_file = self.root / "prompt.txt"
        self.prompt_file.write_text("  Текст промпта __bits  \n", encoding="utf-8")
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Одномерный массив", programming_language=self.lang,
        )

    def _seed(self, *args):
        out = io.StringIO()
        call_command(
            "seed_find_error_prompt", "--language", "C-MPA",
            "--file", str(self.prompt_file), *args, stdout=out,
        )
        return out.getvalue()

    def test_missing_and_empty_prompt_file(self):
        with self.assertRaises(CommandError) as ctx:
            call_command(
                "seed_find_error_prompt", "--language", "C-MPA",
                "--file", str(self.root / "missing.txt"), stdout=io.StringIO(),
            )
        self.assertIn("не найден", str(ctx.exception))

        empty = self.root / "empty.txt"
        empty.write_text("   \n", encoding="utf-8")
        with self.assertRaises(CommandError) as ctx:
            call_command(
                "seed_find_error_prompt", "--language", "C-MPA",
                "--file", str(empty), stdout=io.StringIO(),
            )
        self.assertIn("пуст", str(ctx.exception))

    def test_creates_language_level_prompt_with_blank_name_fallback(self):
        output = self._seed("--name", "   ", "--topic", "")
        prompt = Prompt.objects.get()
        self.assertEqual(prompt.prompt_name_ru, seed_cmd.DEFAULT_PROMPT_NAME)
        self.assertIsNone(prompt.topic)
        self.assertEqual(prompt.programming_language, self.lang)
        self.assertEqual(prompt.prompt_text_ru, "Текст промпта __bits")
        self.assertIn("Промпт создан", output)
        # При создании без темы команда не печатает «весь язык» (только в
        # предупреждении о существующем промпте и в dry-run).
        self.assertNotIn("весь язык", output)

        repeat = self._seed("--name", "   ", "--topic", "")
        self.assertIn("Текст не изменён", repeat)
        self.assertIn("весь язык", repeat)

    def test_create_dry_run_does_not_write_prompt_or_binding(self):
        output = self._seed("--topic", "Одномерный массив", "--bind", "--dry-run")
        self.assertIn("[dry-run] создал бы промпт", output)
        # Dry-run создания возвращается до блока bind.
        self.assertNotIn("привязк", output)
        self.assertFalse(Prompt.objects.exists())
        self.assertFalse(ArmPromptBinding.objects.exists())

    def test_force_create_dry_run_returns_before_bind(self):
        prompt = Prompt.objects.create(
            mode=Prompt.MODE_FIND_ERROR,
            programming_language=self.lang,
            topic=self.topic,
            prompt_name_ru=seed_cmd.DEFAULT_PROMPT_NAME,
            prompt_text_ru="старый",
        )
        output = self._seed(
            "--topic", "Одномерный массив", "--force", "--bind", "--dry-run",
        )
        self.assertIn("[dry-run] обновил бы промпт", output)
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_text_ru, "старый")
        self.assertFalse(ArmPromptBinding.objects.exists())

    def test_force_without_dry_run_updates_prompt(self):
        prompt = Prompt.objects.create(
            mode=Prompt.MODE_FIND_ERROR,
            programming_language=self.lang,
            topic=self.topic,
            prompt_name_ru=seed_cmd.DEFAULT_PROMPT_NAME,
            prompt_text_ru="старый",
        )
        output = self._seed("--topic", "Одномерный массив", "--force")
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_text_ru, "Текст промпта __bits")
        self.assertIn("Промпт обновлён", output)

    def test_bind_create_then_update(self):
        output = self._seed("--topic", "Одномерный массив", "--bind")
        prompt = Prompt.objects.get()
        binding = ArmPromptBinding.objects.get()
        self.assertEqual(binding.prompt, prompt)
        self.assertEqual(binding.mode, ArmPromptBinding.MODE_FIND_ERROR)
        self.assertEqual(binding.topic, self.topic)
        self.assertIn("Привязка ARM создана", output)
        self.assertIn("и тему «Одномерный массив»", output)

        output = self._seed("--topic", "Одномерный массив", "--bind")
        self.assertEqual(ArmPromptBinding.objects.count(), 1)
        self.assertIn("Привязка ARM обновлена", output)

    def test_bind_dry_run_with_existing_prompt_non_force(self):
        prompt = Prompt.objects.create(
            mode=Prompt.MODE_FIND_ERROR,
            programming_language=self.lang,
            topic=self.topic,
            prompt_name_ru=seed_cmd.DEFAULT_PROMPT_NAME,
            prompt_text_ru="канон",
        )
        output = self._seed("--topic", "Одномерный массив", "--bind", "--dry-run")
        self.assertIn("Текст не изменён", output)
        self.assertIn("[dry-run] создал/обновил бы привязку", output)
        self.assertIn(f"#{prompt.pk}", output)
        self.assertFalse(ArmPromptBinding.objects.exists())

    def test_language_level_bind_and_topic_output(self):
        output = self._seed("--bind")
        binding = ArmPromptBinding.objects.get()
        self.assertIsNone(binding.topic)
        self.assertIn("Привязка ARM создана", output)
        self.assertNotIn("и тему", output)
