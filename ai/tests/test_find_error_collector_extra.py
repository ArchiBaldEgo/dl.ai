"""Дополнительные тесты ``ai/services/find_error_collector.py``.

Покрывают разбор/агрегацию, идемпотентность групп/кейсов, метки,
обёртки источников и безопасную обработку ошибок.
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from ai.models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    ProgrammingLanguage,
    Task,
    Topic,
)
from ai.services import find_error_collector as collector


class CollectorHelpersTests(SimpleTestCase):
    def test_slug_sanitizes_truncates_and_falls_back(self):
        self.assertEqual(collector._slug("  Hello, world!  "), "Hello_world")
        self.assertEqual(collector._slug(""), "x")
        self.assertEqual(collector._slug("___"), "x")
        self.assertEqual(collector._slug("a b c", limit=3), "a_b")
        self.assertEqual(collector._slug("Язык C-MPA"), "Язык_C-MPA")

    def test_code_hash_strips_whitespace(self):
        self.assertEqual(
            collector._code_hash("  int a; \n"),
            collector._code_hash("int a;"),
        )
        self.assertEqual(
            collector._code_hash(None),
            collector._code_hash(""),
        )

    def test_group_ref_defaults_for_missing_parts(self):
        self.assertEqual(
            collector._group_ref("find_error", None, None, ""),
            "auto/find_error/no-node/no-lang/no-topic",
        )
        lang = SimpleNamespace(language_name="C-MPA")
        self.assertEqual(
            collector._group_ref("arm_batch", 42, lang, "Массивы"),
            "auto/arm_batch/42/C-MPA/Массивы",
        )

    def test_notes_block_formats_fields_and_truncates(self):
        notes = collector._notes_block(
            source="find_error",
            model_key="key",
            model_title="",
            verdict="",
            dl_comment="  comment  ",
            dl_test_data="  data  ",
            extra="  extra  ",
        )
        lines = notes.splitlines()
        self.assertTrue(lines[0].startswith("[auto:find_error] "))
        self.assertIn("model: key", lines)
        self.assertIn("verdict: -", lines)
        self.assertIn("dl_comment: comment", lines)
        self.assertIn("dl_test_data: data", lines)
        self.assertIn("extra: extra", lines)

        empty = collector._notes_block(
            source="x", model_key="", model_title="", verdict="",
            dl_comment="", dl_test_data="", extra="",
        )
        self.assertIn("model: -", empty)
        self.assertNotIn("dl_comment:", empty)
        self.assertNotIn("dl_test_data:", empty)
        self.assertNotIn("extra:", empty)

        long_text = "z" * 2500
        truncated = collector._notes_block(
            source="x", model_key="k", model_title="t", verdict="failed",
            dl_comment=long_text, dl_test_data=long_text, extra=long_text,
        )
        comment_line = next(l for l in truncated.splitlines() if l.startswith("dl_comment:"))
        self.assertEqual(len(comment_line), len("dl_comment: ") + 2000)


class ResolveLanguageTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")

    def test_resolves_none_empty_object_id_and_name(self):
        self.assertIsNone(collector._resolve_language(None))
        self.assertIsNone(collector._resolve_language(""))
        self.assertEqual(collector._resolve_language(self.lang), self.lang)
        self.assertEqual(collector._resolve_language(self.lang.pk), self.lang)
        self.assertEqual(collector._resolve_language(str(self.lang.pk)), self.lang)
        self.assertEqual(collector._resolve_language("  pascal "), self.lang)
        self.assertIsNone(collector._resolve_language(999999))
        self.assertIsNone(collector._resolve_language("Unknown"))


class CollectFailedCaseTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Одномерный массив", programming_language=self.lang,
        )

    def test_empty_code_returns_none_and_creates_nothing(self):
        self.assertIsNone(collector.collect_failed_case(code="   ", source="x"))
        self.assertFalse(FindErrorCase.objects.exists())
        self.assertFalse(FindErrorCaseGroup.objects.exists())

    def test_creates_group_from_statement_first_line_and_case_with_labels(self):
        statement = "Первая строка условия\nВторая строка"
        case = collector.collect_failed_case(
            code="int a;",
            source=collector.SOURCE_FIND_ERROR,
            statement=statement,
            dl_node_id=101,
            dl_course_id=202,
            programming_language=self.lang,
            topic_name="Массивы",
            model_key="model/key",
            model_title="Model Title",
            verdict="failed",
            dl_comment="comment",
            dl_test_data="test",
            extra_notes="extra",
            labels=[
                (3, "custom text"),
                ("5", ""),
                ("bad", "ignored"),
                (999, "unknown code"),
            ],
        )
        self.assertIsNotNone(case)
        group = case.group
        self.assertEqual(group.source_ref, "auto/find_error/101/C-MPA/Массивы")
        self.assertEqual(group.name, "Первая строка условия")
        self.assertEqual(group.dataset, "auto")
        self.assertEqual(group.dl_node_id, 101)
        self.assertEqual(group.dl_course_id, 202)
        self.assertEqual(group.programming_language, self.lang)
        self.assertEqual(group.statement, statement)
        self.assertEqual(group.statement_source, "auto")
        self.assertIsNotNone(group.statement_updated_at)
        self.assertEqual(group.topic_name, "Массивы")

        self.assertEqual(case.name, "auto_model_key_%s" % case.source_hash[:8])
        self.assertEqual(case.status, FindErrorCase.STATUS_DRAFT)
        self.assertEqual(case.source_hash, collector._code_hash("int a;"))
        self.assertIn("[auto:find_error]", case.notes)
        self.assertIn("dl_comment: comment", case.notes)
        self.assertIn("extra: extra", case.notes)

        labels = {label.code: label.text for label in case.labels.all()}
        self.assertEqual(set(labels), {3, 5})
        self.assertEqual(labels[3], "custom text")
        self.assertEqual(labels[5], collector.ERROR_CATALOG[5])

    def test_group_name_fallback_without_statement_and_limit(self):
        case = collector.collect_failed_case(
            code="int a;", source=collector.SOURCE_ARM_BATCH, dl_node_id=7,
        )
        self.assertEqual(case.group.name, "Авто: arm_batch DL#7")
        self.assertEqual(case.group.source_ref, "auto/arm_batch/7/no-lang/no-topic")
        self.assertEqual(case.group.statement_source, "")
        self.assertIsNone(case.group.programming_language)
        self.assertIsNone(case.group.dl_course_id)

        long_case = collector.collect_failed_case(
            code="int b;", source=collector.SOURCE_DL_API, dl_node_id=8,
            statement="x" * 400,
        )
        self.assertEqual(len(long_case.group.name), 255)

        no_node = collector.collect_failed_case(
            code="int c;", source="other",
        )
        self.assertEqual(no_node.group.name, "Авто: other DL#-")
        self.assertEqual(no_node.group.source_ref, "auto/other/no-node/no-lang/no-topic")

    def test_existing_group_is_enriched_but_manual_values_not_overwritten(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="manual",
            name="Ручное имя",
            source_ref="auto/arm_batch/9/C-MPA/Старая",
            programming_language=self.lang,
        )
        case = collector.collect_failed_case(
            code="int a;",
            source=collector.SOURCE_ARM_BATCH,
            dl_node_id=9,
            dl_course_id=555,
            programming_language=self.lang,
            topic_name="Старая",
            statement="Новое условие",
        )
        group.refresh_from_db()
        self.assertEqual(group.dataset, "manual")
        self.assertEqual(group.name, "Ручное имя")
        self.assertEqual(group.dl_course_id, 555)
        self.assertEqual(group.statement, "Новое условие")
        self.assertEqual(group.statement_source, "auto")
        self.assertEqual(case.group_id, group.pk)

        # Повторный вызов ничего не затирает и не ломает.
        collector.collect_failed_case(
            code="int a;",
            source=collector.SOURCE_ARM_BATCH,
            dl_node_id=9,
            dl_course_id=999,
            programming_language=self.lang,
            topic_name="Другая",
            statement="Другое условие",
        )
        group.refresh_from_db()
        self.assertEqual(group.dl_course_id, 555)
        self.assertEqual(group.statement, "Новое условие")
        self.assertEqual(group.topic_name, "Старая")
        self.assertEqual(FindErrorCaseGroup.objects.filter(pk=group.pk).count(), 1)

    def test_existing_group_fills_topic_when_missing(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="auto", name="G", source_ref="auto/x/1/no-lang/T",
        )
        case = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1, topic_name="T",
        )
        group.refresh_from_db()
        self.assertEqual(group.topic_name, "T")
        self.assertEqual(case.group_id, group.pk)

    def test_existing_case_appends_notes_without_changing_code(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="auto", name="G", source_ref="auto/x/1/C-MPA/T",
        )
        digest = collector._code_hash("int a;")
        case = FindErrorCase.objects.create(
            group=group, name="old", source_ref=f"auto/x/1/C-MPA/T/{digest[:16]}",
            code="int a;", source_hash=digest, notes="старая заметка",
        )
        updated = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1, topic_name="T",
            programming_language="C-MPA", model_key="k", verdict="failed",
        )
        self.assertEqual(updated.pk, case.pk)
        updated.refresh_from_db()
        self.assertTrue(updated.notes.startswith("старая заметка\n\n[auto:x]"))
        self.assertEqual(updated.code, "int a;")
        self.assertEqual(FindErrorCase.objects.count(), 1)

    def test_existing_case_without_notes_gets_notes_only(self):
        group = FindErrorCaseGroup.objects.create(
            dataset="auto", name="G", source_ref="auto/x/1/no-lang/T",
        )
        digest = collector._code_hash("int a;")
        case = FindErrorCase.objects.create(
            group=group, name="old", source_ref=f"auto/x/1/no-lang/T/{digest[:16]}",
            code="int a;", source_hash=digest, notes="",
        )
        updated = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1, topic_name="T",
        )
        updated.refresh_from_db()
        self.assertTrue(updated.notes.startswith("[auto:x]"))

    def test_parsed_codes_used_only_when_labels_not_given(self):
        case = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1,
            parsed_codes=[3, 999, 17],
        )
        self.assertEqual(
            sorted(case.labels.values_list("code", flat=True)), [3, 17],
        )

        case2 = collector.collect_failed_case(
            code="int b;", source="x", dl_node_id=1,
            labels=[(5, "")], parsed_codes=[3],
        )
        self.assertEqual(
            list(case2.labels.values_list("code", flat=True)), [5],
        )

        # Явно пустая разметка — известная пустая, parsed_codes не подставляем.
        case3 = collector.collect_failed_case(
            code="int c;", source="x", dl_node_id=1,
            labels=[], parsed_codes=[3],
        )
        self.assertFalse(case3.labels.exists())

    def test_existing_labels_are_not_touched(self):
        case = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1, parsed_codes=[3],
        )
        case.labels.all().update(text="ручная правка")
        same = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1, parsed_codes=[3, 17],
        )
        self.assertEqual(same.pk, case.pk)
        labels = list(case.labels.values_list("code", "text"))
        self.assertEqual(labels, [(3, "ручная правка")])

    def test_invalid_labels_produce_no_labels(self):
        case = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1,
            labels=[("bad", "x"), (999, "y")],
        )
        self.assertFalse(case.labels.exists())
        case2 = collector.collect_failed_case(
            code="int b;", source="x", dl_node_id=1, parsed_codes=[999],
        )
        self.assertFalse(case2.labels.exists())

    def test_topic_object_supplies_topic_name_and_created_by(self):
        user = get_user_model().objects.create_user(username="collector", password="x")
        case = collector.collect_failed_case(
            code="int a;", source="x", dl_node_id=1,
            programming_language=self.topic, created_by=user,
        )
        self.assertEqual(case.group.topic_name, "Одномерный массив")
        self.assertEqual(case.created_by_id, user.pk)

        case2 = collector.collect_failed_case(
            code="int b;", source="x", dl_node_id=1,
            created_by=SimpleNamespace(pk=None),
        )
        self.assertIsNone(case2.created_by)

    def test_exception_is_swallowed_and_logged(self):
        with patch.object(
            collector, "_resolve_language", side_effect=RuntimeError("boom"),
        ):
            with self.assertLogs("ai.services.find_error_collector", level="ERROR") as logs:
                result = collector.collect_failed_case(
                    code="int a;", source="x", dl_node_id=1,
                )
        self.assertIsNone(result)
        self.assertIn("collect_failed_case failed", logs.output[0])
        self.assertFalse(FindErrorCase.objects.exists())


class CollectorWrapperTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")

    def test_collect_from_find_error_delegates_and_truncates_response(self):
        sentinel = object()
        with patch.object(collector, "collect_failed_case", return_value=sentinel) as mocked:
            result = collector.collect_from_find_error(
                code="int a;",
                statement="Условие",
                user=SimpleNamespace(pk=1),
                node_id=10,
                course_id=20,
                programming_language=self.lang,
                topic_name="Тема",
                model_key="k",
                model_title="t",
                ai_response="r" * 1500,
                parsed_codes=[3],
            )
        self.assertIs(result, sentinel)
        kwargs = mocked.call_args.kwargs
        self.assertEqual(kwargs["source"], collector.SOURCE_FIND_ERROR)
        self.assertEqual(kwargs["dl_node_id"], 10)
        self.assertEqual(kwargs["dl_course_id"], 20)
        self.assertEqual(kwargs["extra_notes"], "r" * 1000)
        self.assertEqual(kwargs["parsed_codes"], [3])
        self.assertEqual(kwargs["dl_comment"], "")

        case = collector.collect_from_find_error(
            code="int a;", statement="", node_id=11, parsed_codes=[3],
        )
        self.assertIsNotNone(case)
        self.assertEqual(case.group.source_ref, "auto/find_error/11/no-lang/no-topic")
        self.assertEqual(
            case.source_ref,
            f"{case.group.source_ref}/{case.source_hash[:16]}",
        )
        self.assertTrue(case.labels.filter(code=3).exists())

    def test_collect_from_task_solution_none_and_passed(self):
        self.assertIsNone(collector.collect_from_task_solution(None))
        self.assertIsNone(collector.collect_from_task_solution(
            SimpleNamespace(verdict="passed", code="int a;"),
        ))

    def test_collect_from_task_solution_failed_with_full_fields(self):
        solution = SimpleNamespace(
            verdict="failed",
            code="int bad;",
            queue_id=77,
            task_node_id=10,
            course_id=20,
            programming_language_id=self.lang.pk,
            topic_name="Тема",
            model_key="k",
            model_title="t",
            dl_comment="Неверный ответ",
            dl_test_data="test-data",
            created_by=SimpleNamespace(pk=None),
        )
        case = collector.collect_from_task_solution(
            solution, course_id=30, dl_test_data="test-data", extra_notes="note",
        )
        self.assertIsNotNone(case)
        self.assertEqual(case.group.source_ref, "auto/solve_dl/10/C-MPA/Тема")
        self.assertEqual(
            case.source_ref,
            f"{case.group.source_ref}/{case.source_hash[:16]}",
        )
        self.assertEqual(case.group.dl_course_id, 30)
        self.assertIn("queue_id=77; note", case.notes)
        self.assertIn("dl_test_data: test-data", case.notes)
        self.assertIn("dl_comment: Неверный ответ", case.notes)

    def test_collect_from_task_solution_minimal_fields(self):
        case = collector.collect_from_task_solution(
            SimpleNamespace(code="int x;"),
        )
        self.assertIsNotNone(case)
        self.assertEqual(case.group.source_ref, "auto/solve_dl/no-node/no-lang/no-topic")
        self.assertEqual(
            case.source_ref,
            f"{case.group.source_ref}/{case.source_hash[:16]}",
        )
        self.assertIn("queue_id=None", case.notes)

    def test_collect_from_arm_result_skips_none_solved_and_empty_code(self):
        self.assertIsNone(collector.collect_from_arm_result(None))
        self.assertIsNone(collector.collect_from_arm_result(
            SimpleNamespace(verdict="solved", code="int a;"),
        ))
        self.assertIsNone(collector.collect_from_arm_result(
            SimpleNamespace(verdict="failed", code="   "),
        ))

    def test_collect_from_arm_result_with_task_topic_and_language(self):
        topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        task = SimpleNamespace(
            statement="Условие ARM",
            node_id=55,
            topic=topic,
            programming_language=self.lang,
            programming_language_id=self.lang.pk,
        )
        result = SimpleNamespace(
            verdict="failed",
            code="int bad;",
            model_key="mk",
            model_title="mt",
            dl_comment="c",
            dl_test_data="t",
            run_id="run-1",
            run=None,
        )
        case = collector.collect_from_arm_result(result, task=task)
        self.assertIsNotNone(case)
        self.assertEqual(case.group.source_ref, "auto/arm_batch/55/C-MPA/Массивы")
        self.assertEqual(
            case.source_ref,
            f"{case.group.source_ref}/{case.source_hash[:16]}",
        )
        self.assertEqual(case.group.statement, "Условие ARM")
        self.assertIn("run=run-1", case.notes)
        self.assertIn("model: mt", case.notes)

    def test_collect_from_arm_result_falls_back_to_task_language_id_and_run(self):
        task = SimpleNamespace(
            statement="", node_id=56, topic=None,
            programming_language=None, programming_language_id=self.lang.pk,
        )
        result = SimpleNamespace(
            verdict="failed",
            code="int bad;",
            model_key="",
            model_title="",
            dl_comment="",
            dl_test_data="",
            run=SimpleNamespace(run_id="nested-run"),
        )
        case = collector.collect_from_arm_result(result, task=task, course_id=9)
        self.assertEqual(case.group.programming_language_id, self.lang.pk)
        self.assertEqual(case.group.source_ref, "auto/arm_batch/56/C-MPA/no-topic")
        self.assertEqual(case.group.dl_course_id, 9)
        self.assertIn("run=nested-run", case.notes)

    def test_collect_from_arm_result_without_task(self):
        result = SimpleNamespace(verdict="failed", code="int bad;")
        case = collector.collect_from_arm_result(result)
        self.assertIsNotNone(case)
        self.assertEqual(case.group.source_ref, "auto/arm_batch/no-node/no-lang/no-topic")
        self.assertEqual(
            case.source_ref,
            f"{case.group.source_ref}/{case.source_hash[:16]}",
        )
        self.assertIn("run=", case.notes)


class CollectFromDlApiTests(TestCase):
    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="C-MPA")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )

    def test_empty_solutions_returns_zero(self):
        with patch(
            "ai.integrations.dl_api_client.fetch_task_failed_solutions",
            return_value=[],
        ):
            saved = collector.collect_from_dl_api(session_id="SID", node_id=1)
        self.assertEqual(saved, 0)
        self.assertFalse(FindErrorCase.objects.exists())

    def test_skips_empty_solved_unfinished_and_saves_rest(self):
        Task.objects.create(
            node_id=123, task_id=55, name="T", statement="Условие DL",
            topic=self.topic, programming_language=self.lang,
        )
        user = get_user_model().objects.create_user(username="dlapi", password="x")
        solutions = [
            {"code": "  ", "comment": "bad"},
            {"code": "int solved;", "comment": "OK, все тесты пройдены"},
            {"code": "int pending;", "comment": "Ошибка", "isFinished": False},
            {"code": "int pending0;", "comment": "Ошибка", "isFinished": 0},
            {
                "code": "int bad1;", "comment": "Неправильный ответ",
                "isFinished": True, "userId": 5, "userName": "Иван",
                "queueId": 77,
            },
            {
                "code": "int bad2;", "comment": "",
                "isFinished": True, "userId": None, "userName": "",
                "queueId": 78,
            },
        ]
        with patch(
            "ai.integrations.dl_api_client.fetch_task_failed_solutions",
            return_value=solutions,
        ) as fetch:
            saved = collector.collect_from_dl_api(
                session_id="SID", node_id=123, course_id=1450, created_by=user,
            )
        fetch.assert_called_once_with("SID", 123, course_id=1450)
        self.assertEqual(saved, 2)
        cases = list(FindErrorCase.objects.order_by("id"))
        self.assertEqual(len(cases), 2)
        for case in cases:
            self.assertEqual(case.group.statement, "Условие DL")
            self.assertEqual(case.group.topic_name, "Массивы")
            self.assertEqual(case.group.programming_language_id, self.lang.pk)
            self.assertEqual(case.created_by_id, user.pk)
            self.assertEqual(case.source_ref.split("/")[1], "dl_api")

        first = next(c for c in cases if "int bad1;" in c.code)
        self.assertIn("dl_user_id=5; dl_user_name=Иван; queue_id=77", first.notes)
        self.assertIn("model: Иван", first.notes)
        self.assertIn("verdict: failed", first.notes)
        self.assertIn("dl_comment: Неправильный ответ", first.notes)

        second = next(c for c in cases if "int bad2;" in c.code)
        self.assertIn("model: dl_user_unknown", second.notes)

    def test_without_task_saves_with_empty_statement_and_topic(self):
        with patch(
            "ai.integrations.dl_api_client.fetch_task_failed_solutions",
            return_value=[{
                "code": "int bad;", "comment": "Неверный ответ",
                "isFinished": True, "userId": 9, "userName": "Пётр",
            }],
        ):
            saved = collector.collect_from_dl_api(
                session_id="SID", node_id=999, course_id=1450,
            )
        self.assertEqual(saved, 1)
        case = FindErrorCase.objects.get()
        self.assertEqual(case.group.statement, "")
        self.assertEqual(case.group.topic_name, "")
        self.assertEqual(case.group.source_ref, "auto/dl_api/999/no-lang/no-topic")

class _QueueIdAndIntegrityTests(TestCase):
    def test_task_solution_queue_id_passed_explicitly(self):
        from types import SimpleNamespace
        from ai.services.find_error_collector import collect_from_task_solution
        sol = SimpleNamespace(
            code="int main(){return 1;}",
            verdict="failed",
            task_node_id=999,
            course_id=1,
            programming_language_id=None,
            topic_name="",
            model_key="m",
            model_title="M",
            dl_comment="wrong",
            queue_id=None,
            created_by=None,
        )
        case = collect_from_task_solution(sol, queue_id=4242)
        self.assertIsNotNone(case)
        self.assertIn("queue_id=4242", case.notes)

    def test_integrity_error_falls_back_to_existing(self):
        from unittest.mock import patch
        from django.db import IntegrityError
        from ai.services.find_error_collector import collect_failed_case
        first = collect_failed_case(
            code="int main(){return 2;}",
            source="find_error",
            model_key="m2",
            parsed_codes=[3],
        )
        self.assertIsNotNone(first)
        with patch.object(
            type(first), "objects", wraps=type(first).objects
        ) as _m, patch(
            "ai.models.FindErrorCase.objects.create",
            side_effect=IntegrityError("dup"),
        ):
            again = collect_failed_case(
                code="int main(){return 2;}",
                source="find_error",
                model_key="m2",
                parsed_codes=[3],
            )
        self.assertIsNotNone(again)
        self.assertEqual(again.pk, first.pk)

    def test_notes_are_capped(self):
        from ai.services.find_error_collector import collect_failed_case, NOTES_MAX_CHARS
        code = "int main(){return 3;}"
        for i in range(50):
            collect_failed_case(
                code=code,
                source="find_error",
                model_key="m3",
                extra_notes=f"iter={i}; " + ("x" * 500),
            )
        case = FindErrorCase.objects.filter(source_hash__isnull=False).filter(
            code=code
        ).first()
        self.assertIsNotNone(case)
        self.assertLessEqual(len(case.notes or ""), NOTES_MAX_CHARS)