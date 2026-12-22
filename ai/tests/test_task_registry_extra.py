"""Дополнительные тесты ai/services/task_registry.py (_extra)."""

from __future__ import annotations

from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from ai.core.constants import AI_CACHE_KEY_PREFIX, DL_DEFAULT_COURSE_ID
from ai.integrations.dl_api_client import DLApiError
from ai.models import ProgrammingLanguage, Task, Topic


class TaskRegistryPureTests(SimpleTestCase):
    def test_guess_extension_exact_keyword_empty_unknown(self):
        from ai.services.task_registry import _guess_extension, language_extension

        self.assertEqual(_guess_extension(""), "")
        self.assertEqual(_guess_extension("  Pascal "), ".pas")
        self.assertEqual(_guess_extension("Python"), ".py")
        self.assertEqual(_guess_extension("C-MPA"), ".mpc")
        # Путь с несколькими языками — срабатывает первый по порядку keyword.
        self.assertEqual(
            _guess_extension("Программирование [Ассемблер i8086, C-MPA]"), ".i86",
        )
        self.assertEqual(_guess_extension("HLCCAD схемы"), ".mpc")
        self.assertEqual(_guess_extension("Неизвестный язык"), "")
        self.assertEqual(language_extension("pascal"), ".pas")

    def test_dl_path_folder_variants(self):
        from ai.services.task_registry import dl_path_folder

        self.assertEqual(dl_path_folder(None), "")
        self.assertEqual(dl_path_folder(""), "")
        self.assertEqual(dl_path_folder("ОднаЗадача"), "")
        self.assertEqual(
            dl_path_folder("Программирование\\Одномерные массивы\\Сумма"),
            "Одномерные массивы",
        )
        self.assertEqual(dl_path_folder("Курс/ Папка /Задача"), "Папка")
        self.assertEqual(dl_path_folder("Курс | Папка | Задача"), "Папка")

    def test_dl_task_url_variants(self):
        from ai.services.task_registry import dl_task_url

        self.assertIsNone(dl_task_url(None))
        self.assertIsNone(dl_task_url(""))
        self.assertEqual(
            dl_task_url(123, 1450),
            "https://dl.gsu.by/task.jsp?nid=123&cid=1450",
        )
        self.assertEqual(
            dl_task_url(123),
            f"https://dl.gsu.by/task.jsp?nid=123&cid={DL_DEFAULT_COURSE_ID}",
        )

    def test_apply_dl_task_info_truncates_and_keeps_existing(self):
        from ai.services.task_registry import apply_dl_task_info

        task = Task(
            node_id=1, name="old", statement="old", task_id=1, tree_path="old\\path",
        )
        apply_dl_task_info(task, {
            "name": "x" * 600,
            "path": "p" * 600,
            "taskId": None,
            "statement": "",
        })
        self.assertEqual(len(task.name), 512)
        self.assertEqual(len(task.tree_path), 512)
        self.assertEqual(task.task_id, 1)
        self.assertEqual(task.statement, "old")
        apply_dl_task_info(task, {"name": "", "path": ""})
        self.assertEqual(task.name, "x" * 512)
        self.assertEqual(task.tree_path, "p" * 512)


class TaskRegistryDbTests(TestCase):
    def setUp(self):
        cache.clear()
        self.lang = ProgrammingLanguage.objects.create(language_name="PascalRegExtra")
        self.other_lang = ProgrammingLanguage.objects.create(language_name="PythonRegExtra")
        self.topic = Topic.objects.create(
            topic_name_ru="ЛинейныеRegExtra", programming_language=self.lang,
        )

    def test_extension_to_language_ids_filters_by_extension(self):
        from ai.services.task_registry import extension_to_language_ids

        self.assertEqual(extension_to_language_ids(""), set())
        self.assertEqual(extension_to_language_ids(".unknown"), set())
        asm = ProgrammingLanguage.objects.create(language_name="Ассемблер i8086")
        unknown = ProgrammingLanguage.objects.create(language_name="Фортран")
        ids = extension_to_language_ids(".i86")
        self.assertIn(asm.pk, ids)
        self.assertNotIn(unknown.pk, ids)
        self.assertIn(self.lang.pk, extension_to_language_ids(".pas"))

    def test_solve_language_options_filters_and_sorts(self):
        from ai.services.task_registry import EXTENSION_TO_LANG, solve_language_options

        Python = ProgrammingLanguage.objects.create(language_name="AAA PythonRegExtra")
        Unknown = ProgrammingLanguage.objects.create(language_name="ZZZ UnknownRegExtra")
        options = solve_language_options()
        names = [opt["name"].lower() for opt in options]
        self.assertEqual(names, sorted(names))
        ids = {opt["id"] for opt in options}
        self.assertIn(Python.pk, ids)
        self.assertNotIn(Unknown.pk, ids)
        py_opt = next(opt for opt in options if opt["id"] == Python.pk)
        self.assertEqual(py_opt["extension"], ".py")
        self.assertTrue(all(opt["extension"] in EXTENSION_TO_LANG for opt in options))

    def test_guess_topic_exact_fuzzy_keyword_and_empty(self):
        from ai.services.task_registry import _guess_topic_from_path

        self.assertIsNone(_guess_topic_from_path("", self.lang.pk))
        self.assertIsNone(_guess_topic_from_path("\\\\", self.lang.pk))
        # Без разделителя путь считается единственным сегментом.
        self.assertEqual(
            _guess_topic_from_path("линейныеRegextra", self.lang.pk).pk,
            self.topic.pk,
        )
        # Пустой сегмент пропускается, точное совпадение регистронезависимо.
        self.assertEqual(
            _guess_topic_from_path("Курс\\\\линейныеRegextra\\Задача", self.lang.pk).pk,
            self.topic.pk,
        )

        short_topic = Topic.objects.create(
            topic_name_ru="Одномерный массив", programming_language=self.lang,
        )
        long_topic = Topic.objects.create(
            topic_name_ru="Числовые массивы", programming_language=self.lang,
        )
        guessed = _guess_topic_from_path(
            "Курс\\Одномерные числовые массивы\\Задача", self.lang.pk,
        )
        # Нечёткий проход выбирает самое длинное название.
        self.assertEqual(guessed.pk, long_topic.pk)
        self.assertNotEqual(guessed.pk, short_topic.pk)

        # Обратное вхождение: сегмент — часть названия темы.
        reverse = Topic.objects.create(
            topic_name_ru="Линейные алгоритмы", programming_language=self.lang,
        )
        self.assertEqual(
            _guess_topic_from_path("Курс\\Линейн\\Задача", self.lang.pk).pk,
            reverse.pk,
        )

        # Keyword-fallback (нечёткое совпадение не срабатывает).
        digits = Topic.objects.create(
            topic_name_ru="Цифры числа", programming_language=self.lang,
        )
        self.assertEqual(
            _guess_topic_from_path(
                "Курс\\цифры числовые\\Задача", self.lang.pk,
            ).pk,
            digits.pk,
        )

        # В чужом языке темы нет.
        self.assertIsNone(
            _guess_topic_from_path("Курс\\Цифры числа\\Задача", self.other_lang.pk),
        )

    def test_guess_topic_ignores_short_topics_for_fuzzy(self):
        from ai.services.task_registry import _fuzzy_topic_from_segments, _guess_topic_from_path

        lang = ProgrammingLanguage.objects.create(language_name="ShortTopicLang")
        Topic.objects.create(topic_name_ru="СИ", programming_language=lang)
        self.assertIsNone(
            _guess_topic_from_path("Курс\\СИстема\\Задача", lang.pk),
        )
        empty_lang = ProgrammingLanguage.objects.create(language_name="NoTopicsLang")
        self.assertIsNone(
            _fuzzy_topic_from_segments(
                Topic.objects.filter(programming_language=empty_lang), ["Папка"],
            ),
        )

    def test_dl_tree_path_map_edge_cases(self):
        from ai.services.task_registry import dl_tree_path_map

        self.assertEqual(dl_tree_path_map(None), {})
        self.assertEqual(dl_tree_path_map(0), {})
        with patch("django.core.cache.cache.get", side_effect=RuntimeError("redis down")):
            self.assertEqual(dl_tree_path_map(1450), {})
        cache.set(f"{AI_CACHE_KEY_PREFIX}:dl_tree:1451", None)
        self.assertEqual(dl_tree_path_map(1451), {})
        cache.set(f"{AI_CACHE_KEY_PREFIX}:dl_tree:1452", {
            "tree": [
                "not-a-dict",
                {"name": "Без id и не папка", "isFolder": False},
                {"name": "", "isFolder": True, "children": [
                    {"nodeId": 0, "name": "Нулевой", "isFolder": False},
                    {"nodeId": 1, "name": "", "isFolder": False},
                    {"nodeId": 2, "name": "Папка без имени", "isFolder": True,
                     "children": [
                         {"nodeId": 3, "name": "Задача", "isFolder": False},
                     ]},
                ]},
            ],
        })
        paths = dl_tree_path_map(1452)
        self.assertEqual(paths["0"], "Нулевой")
        self.assertEqual(paths["1"], "")
        self.assertEqual(paths["3"], "Папка без имени\\Задача")

    def test_ensure_task_ignores_missing_language_and_uses_fallback(self):
        from ai.services import ensure_task

        fb = Topic.objects.create(
            topic_name_ru="Прогон", programming_language=self.lang,
        )
        # ProgrammingLanguage.DoesNotExist внутри ensure_task — просто без ext.
        existing = Task.objects.create(
            node_id=1000, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        with patch(
            "ai.models.ProgrammingLanguage.objects.get",
            side_effect=ProgrammingLanguage.DoesNotExist,
        ), patch("ai.services.task_registry.fetch_task_info") as fetch:
            task = ensure_task(1000, programming_language_id=self.lang.id)
        self.assertEqual(task.pk, existing.pk)
        fetch.assert_not_called()

        # Новая задача без сессии наследует тему прогона.
        created = ensure_task(1001, programming_language_id=self.lang.id,
                              fallback_topic_id=fb.pk)
        self.assertEqual(created.topic_id, fb.pk)
        self.assertEqual(created.file_extension, ".pas")

        # Тема прогона чужого языка игнорируется.
        foreign = Topic.objects.create(
            topic_name_ru="Чужая", programming_language=self.other_lang,
        )
        created = ensure_task(1002, programming_language_id=self.lang.id,
                              fallback_topic_id=foreign.pk)
        self.assertIsNone(created.topic_id)

        # Несуществующая fallback-тема игнорируется.
        created = ensure_task(1003, programming_language_id=self.lang.id,
                              fallback_topic_id=999999)
        self.assertIsNone(created.topic_id)

        # Без языка задачи берём fallback любого языка.
        created = ensure_task(1004, fallback_topic_id=foreign.pk)
        self.assertEqual(created.topic_id, foreign.pk)

        # Безязыковая тема прогона подходит и языковой задаче.
        neutral = Topic.objects.create(topic_name_ru="Без языка")
        created = ensure_task(1005, programming_language_id=self.lang.id,
                              fallback_topic_id=neutral.pk)
        self.assertEqual(created.topic_id, neutral.pk)

    def test_ensure_task_created_from_dl_guesses_extension_and_topic(self):
        from ai.services import ensure_task

        unique_topic = Topic.objects.create(
            topic_name_ru="УникальнаяТемаRegExtra", programming_language=self.lang,
        )
        dl_data = {
            "taskId": 12,
            "name": "Сумма цифр числа",
            "statement": "Условие",
            "path": "Программирование [Python]\\УникальнаяТемаRegExtra\\Задача",
        }
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(1010, session_id="SID")
        self.assertEqual(task.file_extension, ".py")
        self.assertEqual(task.topic_id, unique_topic.pk)
        self.assertEqual(task.task_id, 12)
        self.assertTrue(task.tree_path.startswith("Программирование"))

    def test_ensure_task_created_path_without_topic_uses_fallback(self):
        from ai.services import ensure_task

        fallback = Topic.objects.create(
            topic_name_ru="FallbackRegExtra", programming_language=self.lang,
        )
        dl_data = {"taskId": 13, "name": "Задача", "path": "Курс\\Без темы\\Задача"}
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(1011, programming_language_id=self.lang.id,
                               session_id="SID", fallback_topic_id=fallback.pk)
        self.assertEqual(task.file_extension, ".pas")
        # Тема из fallback подставляется после ветки created.
        self.assertEqual(task.topic_id, fallback.pk)

    def test_ensure_task_existing_fetches_missing_fields_and_guesses_extension(self):
        from ai.services import ensure_task

        task = Task.objects.create(
            node_id=1020, name="old", programming_language=self.lang,
            topic=self.topic, file_extension="", statement="", task_id=None,
        )
        dl_data = {
            "taskId": 55, "name": "Новое", "statement": "Условие",
            "path": "Программирование [Python]\\ЛинейныеRegExtra\\Задача",
        }
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data) as fetch:
            updated = ensure_task(1020, programming_language_id=self.lang.id,
                                  session_id="SID")
        fetch.assert_called_once()
        self.assertEqual(updated.task_id, 55)
        self.assertEqual(updated.name, "Новое")
        self.assertEqual(updated.statement, "Условие")
        self.assertEqual(updated.file_extension, ".py")
        self.assertEqual(updated.topic_id, self.topic.pk)

    def test_ensure_task_existing_updates_language_and_topic_without_dl(self):
        from ai.services import ensure_task

        other_topic = Topic.objects.create(
            topic_name_ru="ДругаяRegExtra", programming_language=self.other_lang,
        )
        Task.objects.create(
            node_id=1030, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info") as fetch:
            task = ensure_task(
                1030, programming_language_id=self.other_lang.id,
                topic_id=other_topic.pk,
            )
        fetch.assert_not_called()
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, other_topic.pk)

        # Смена только topic_id (тот же язык) тоже сохраняется.
        third = Topic.objects.create(
            topic_name_ru="ТретьяRegExtra", programming_language=self.other_lang,
        )
        with patch("ai.services.task_registry.fetch_task_info") as fetch:
            task = ensure_task(
                1030, programming_language_id=self.other_lang.id,
                topic_id=third.pk,
            )
        fetch.assert_not_called()
        self.assertEqual(task.topic_id, third.pk)

    def test_ensure_task_existing_topic_none_inherits_fallback(self):
        from ai.services import ensure_task

        fallback = Topic.objects.create(
            topic_name_ru="FallbackExisting", programming_language=self.lang,
        )
        Task.objects.create(
            node_id=1040, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=None,
            file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info") as fetch:
            task = ensure_task(1040, programming_language_id=self.lang.id,
                               fallback_topic_id=fallback.pk)
        fetch.assert_not_called()
        self.assertEqual(task.topic_id, fallback.pk)

    def test_ensure_task_existing_dl_error_keeps_stale_topic(self):
        from ai.services import ensure_task

        Task.objects.create(
            node_id=1050, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info",
                   side_effect=DLApiError("boom")) as fetch:
            task = ensure_task(1050, programming_language_id=self.other_lang.id,
                               session_id="SID")
        fetch.assert_called_once()
        # Тема осталась от старого языка, т.к. DL не ответил.
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, self.topic.pk)

    def test_ensure_task_existing_stale_without_path_keeps_topic(self):
        from ai.services import ensure_task

        Task.objects.create(
            node_id=1051, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info",
                   return_value={"taskId": 1, "name": "exists", "statement": "stmt"}):
            task = ensure_task(1051, programming_language_id=self.other_lang.id,
                               session_id="SID")
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, self.topic.pk)

    def test_ensure_task_guessed_topic_same_as_existing_not_marked_dirty_by_guess(self):
        from ai.services import ensure_task

        Task.objects.create(
            node_id=1060, name="exists", statement="stmt", task_id=None,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        dl_data = {
            "taskId": 77, "name": "exists", "statement": "stmt",
            "path": "Курс\\ЛинейныеRegExtra\\Задача",
        }
        with patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(1060, programming_language_id=self.lang.id,
                               session_id="SID")
        self.assertEqual(task.task_id, 77)
        self.assertEqual(task.topic_id, self.topic.pk)

    def test_ensure_task_neutral_language_topic_is_not_stale(self):
        from ai.services import ensure_task

        neutral = Topic.objects.create(topic_name_ru="НейтральнаяRegExtra")
        Task.objects.create(
            node_id=1070, name="exists", statement="stmt", task_id=1,
            programming_language=self.lang, topic=neutral,
            file_extension=".pas", active=True,
        )
        with patch("ai.services.task_registry.fetch_task_info") as fetch:
            task = ensure_task(1070, programming_language_id=self.other_lang.id)
        fetch.assert_not_called()
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, neutral.pk)
