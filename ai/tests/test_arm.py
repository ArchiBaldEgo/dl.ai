# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import SimpleTestCase, RequestFactory, TestCase, TransactionTestCase
from pathlib import Path
import json
from datetime import timedelta
import tempfile
import threading
import time
import uuid
from django.http.response import Http404
from django.utils import timezone
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import os
from ai.models import AIRequestLog, AIPinnedBatchRun, ArmPromptBinding, ProgrammingLanguage, Prompt, Task, TaskSolution, Topic
from io import StringIO
from django.core.management import call_command

from .helpers import (
    _AdminViewRequestMixin,
    _fake_response,
    make_prompt_developer,
)


class ArmReportTests(SimpleTestCase):
    """ТЗ D: _build_summary / _build_report aggregation and ordering."""

    def _result(self, key, status, duration, tokens=0):
        return {
            "model_key": key,
            "model_title": key,
            "status": status,
            "duration": duration,
            "tokens": tokens,
        }

    def test_summary_aggregates_and_sorts_by_percent_then_duration(self):
        from ai.runners.arm_runner import _build_summary

        results = [
            self._result("A", "ok", 3.0, tokens=10),
            self._result("B", "error", 1.0, tokens=5),
            self._result("A", "ok", 5.0, tokens=20),
        ]
        summary = _build_summary(results)
        # A: 2/2 solved = 100%, avg (3+5)/2 = 4.0, tokens 30
        # B: 0/1 solved = 0%, avg 1.0, tokens 5
        self.assertEqual(summary[0]["model_key"], "A")
        self.assertEqual(summary[0]["solved"], 2)
        self.assertEqual(summary[0]["total"], 2)
        self.assertEqual(summary[0]["percent_solved"], 100.0)
        self.assertEqual(summary[0]["avg_duration"], 4.0)
        self.assertEqual(summary[0]["tokens"], 30)
        self.assertEqual(summary[1]["model_key"], "B")
        self.assertEqual(summary[1]["percent_solved"], 0.0)

    def test_summary_tiebreak_orders_by_fastest_average_duration(self):
        from ai.runners.arm_runner import _build_summary

        results = [
            self._result("Slow", "ok", 5.0),
            self._result("Fast", "ok", 2.0),
        ]
        summary = _build_summary(results)
        # Both 100% solved; faster average wins.
        self.assertEqual(summary[0]["model_key"], "Fast")
        self.assertEqual(summary[1]["model_key"], "Slow")

    def test_build_report_none_for_empty_results(self):
        from ai.runners.arm_runner import _build_report

        self.assertIsNone(_build_report([]))

    def test_build_report_includes_summary_and_counts(self):
        from ai.runners.arm_runner import _build_report

        results = [
            self._result("A", "ok", 2.0, tokens=10),
            self._result("B", "error", 4.0, tokens=7),
        ]
        report = _build_report(results)
        self.assertEqual(report["models_total"], 2)
        self.assertEqual(report["success_count"], 1)
        self.assertEqual(report["error_count"], 1)
        self.assertEqual(report["tokens_total"], 17)
        self.assertEqual(report["fastest_model"], "A")
        self.assertIn("summary", report)
        self.assertEqual(len(report["summary"]), 2)

class BatchGradingTests(SimpleTestCase):
    """Batch-solve ARM grading: normalize_solution / grade_solution."""

    def test_identical_after_whitespace_and_case_normalization(self):
        from ai.runners.arm_runner import grade_solution
        self.assertEqual(
            grade_solution("Program A;\nBegin\n  Writeln(1);\nEnd.", "program a; begin writeln(1); end."),
            "solved",
        )

    def test_pascal_brace_and_paren_comments_stripped(self):
        from ai.runners.arm_runner import grade_solution
        sample = "{ this is a comment } program a; begin writeln(1); end."
        model = "(* another *) program a; begin writeln(1); end."
        self.assertEqual(grade_solution(model, sample), "solved")

    def test_c_line_and_block_comments_stripped(self):
        from ai.runners.arm_runner import grade_solution
        sample = "#include <stdio.h>\nint main(){return 0;}"
        model = "// leading comment\nint main(){ /* x */ return 0; }"
        self.assertEqual(grade_solution(model, sample), "solved")

    def test_different_solution_is_failed(self):
        from ai.runners.arm_runner import grade_solution
        # Substantially different solutions fall below the similarity threshold.
        # (A single-token diff like return 42 vs return 0 is intentionally NOT
        #  enough to fail — grading is approximate, see CLAUDE.md.)
        self.assertEqual(
            grade_solution("print('hello world')", "int main(){return 0;}"),
            "failed",
        )

    def test_empty_sample_is_skipped(self):
        from ai.runners.arm_runner import grade_solution
        self.assertEqual(grade_solution("anything", ""), "skipped")

    def test_empty_model_is_failed(self):
        from ai.runners.arm_runner import grade_solution
        self.assertEqual(grade_solution("", "int main(){return 0;}"), "failed")

class BatchReportTests(SimpleTestCase):
    """Batch-solve ARM report: per-model / per-topic aggregation + ordering."""

    def _item(self, model, topic, verdict, duration, tokens=0, topic_id=None):
        # topic_id — ключ группировки по темам (названия тем совпадают у
        # разных языков, поэтому группируем по ID, см. _topic_bucket_key).
        return {
            "model_key": model, "model_title": model,
            "topic_id": topic_id, "topic_name": topic, "verdict": verdict,
            "duration": duration, "tokens": tokens,
        }

    def test_per_model_and_per_topic_with_skipped_excluded(self):
        from ai.runners.arm_runner import _build_batch_report

        results = [
            self._item("A", "Линейные", "solved", 2.0, 10, topic_id=1),
            self._item("A", "Циклы", "failed", 4.0, 10, topic_id=2),
            self._item("A", "Линейные", "skipped", 1.0, 2, topic_id=1),
            self._item("B", "Линейные", "solved", 5.0, 20, topic_id=1),
            self._item("B", "Циклы", "solved", 3.0, 20, topic_id=2),
        ]
        report = _build_batch_report(results)
        # Top-level counts: 3 solved, 1 failed, 1 skipped, 5 total.
        self.assertEqual(report["total_pairs"], 5)
        self.assertEqual(report["solved"], 3)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["skipped"], 1)

        # Per-model: A has 1 solved / 2 non-skipped = 50%, B 2/2 = 100%.
        per_model = {row["label"]: row for row in report["per_model"]}
        self.assertEqual(per_model["A"]["solved"], 1)
        self.assertEqual(per_model["A"]["total"], 2)
        self.assertEqual(per_model["A"]["percent_solved"], 50.0)
        self.assertEqual(per_model["B"]["percent_solved"], 100.0)
        # Sorted by % desc -> B first.
        self.assertEqual(report["per_model"][0]["label"], "B")

        # Per-topic: skipped excluded. Линейные: A solved + B solved + A skipped
        # -> 2 solved / 2 total = 100%. Циклы: A failed + B solved -> 1/2 = 50%.
        per_topic = {row["label"]: row for row in report["per_topic"]}
        self.assertEqual(per_topic["Линейные"]["percent_solved"], 100.0)
        self.assertEqual(per_topic["Циклы"]["percent_solved"], 50.0)

    def test_live_pairs_counted_only_in_interim_report(self):
        """Незавершённые пары (_live) — отдельный счётчик «в работе».

        В ИТОГОВУЮ сводку они не идут (вердикт промежуточный), а в
        промежуточной сводке живого прогона видны отдельной строкой: без этого
        «Сводка» пропадала с экрана, пока ни одна пара не завершилась.
        """
        from ai.runners.arm_runner import _build_batch_report, _empty_interim_report

        results = [
            self._item("A", "Линейные", "solved", 2.0, 10, topic_id=1),
            dict(
                self._item("A", "Циклы", "", 0.0, 0, topic_id=2),
                _live=True, status="running",
            ),
        ]
        final = _build_batch_report(results)
        self.assertEqual(final["total_pairs"], 1)
        self.assertEqual(final["running"], 0)
        self.assertEqual(final["per_model"][0]["total"], 1)
        # Живая пара не ошибка — вердикта у неё ещё нет.
        self.assertEqual(final["errors_by_topic"], [])

        interim = _build_batch_report(results, include_live=True)
        self.assertEqual(interim["running"], 1)
        self.assertEqual(interim["total_pairs"], 1)  # считаются пары с итогом
        self.assertEqual(interim["per_model"][0]["total"], 1)
        self.assertEqual(interim["per_model"][0]["running"], 1)
        self.assertEqual(interim["errors_by_topic"], [])

        # Прогон, у которого ещё нет ни одной строки: сводка не None (карточка
        # остаётся, пока не стартовала первая пара). Пары «в работе» не
        # выдумываем — считаем только реальные живые строки.
        empty = _empty_interim_report()
        self.assertEqual(empty["running"], 0)
        self.assertEqual(empty["total_pairs"], 0)
        self.assertEqual(empty["per_model"], [])

    def test_report_volume_and_errors_by_topic(self):
        """Объём прогона (модели/задачи) и ошибки, сгруппированные по темам
        (failed/skipped; позиции сокращаются до капа, остаток — hidden)."""
        from ai.runners.arm_runner import _build_batch_report

        results = [
            {"model_key": "A", "model_title": "A", "topic_name": "Циклы",
             "verdict": "failed", "duration": 1.0, "task_node_id": 1, "task_name": "Зад1"},
            {"model_key": "A", "model_title": "A", "topic_name": "Циклы",
             "verdict": "skipped", "duration": 1.0, "task_node_id": 2, "task_name": "Зад2"},
            {"model_key": "B", "model_title": "B", "topic_name": "Циклы",
             "verdict": "solved", "duration": 1.0, "task_node_id": 1, "task_name": "Зад1"},
            {"model_key": "B", "model_title": "B", "topic_name": "Строки",
             "verdict": "failed", "duration": 1.0, "task_node_id": 3, "task_name": "Зад3"},
        ]
        report = _build_batch_report(results)
        # Объём: 2 модели, 3 задачи, 4 пары.
        self.assertEqual(report["models_count"], 2)
        self.assertEqual(report["tasks_count"], 3)
        self.assertEqual(report["total_pairs"], 4)
        # Ошибки по темам: Циклы (failed+skipped) выше Строки (сортировка по count desc).
        errors = report["errors_by_topic"]
        self.assertEqual([e["topic"] for e in errors], ["Циклы", "Строки"])
        self.assertEqual(errors[0]["count"], 2)
        # Позиции — структуры: задача, модель, причина и ключ карточки
        # пары в списке «Ответы моделей» (task_node_id:model_key).
        self.assertEqual(
            [(i["task"], i["model"]) for i in errors[0]["items"]],
            [("Зад1", "A"), ("Зад2", "A")],
        )
        self.assertEqual(errors[0]["items"][0]["key"], "1:A")
        self.assertEqual(errors[0]["items"][0]["node_id"], 1)
        self.assertEqual(errors[0]["items"][0]["model_key"], "A")
        self.assertEqual(errors[0]["items"][0]["reason"], "Причина не распознана")
        self.assertEqual(errors[0]["hidden"], 0)
        self.assertEqual(errors[1]["items"][0]["task"], "Зад3")
        # Решённые пары в ошибки не попадают.
        self.assertFalse(
            any(
                i["task"] == "Зад1" and i["model"] == "B"
                for e in errors for i in e["items"]
            )
        )

    def test_errors_items_cap_and_hidden(self):
        """Кап позиций на тему (6): остальное — hidden, для компактности."""
        from ai.runners.arm_runner import _REPORT_ERRORS_ITEM_CAP, _build_batch_report

        results = [
            {"model_key": "A", "model_title": "A", "topic_name": "Циклы",
             "verdict": "failed", "duration": 1.0, "task_node_id": i, "task_name": f"Зад{i}"}
            for i in range(10)
        ]
        report = _build_batch_report(results)
        row = report["errors_by_topic"][0]
        self.assertEqual(row["count"], 10)
        self.assertEqual(len(row["items"]), _REPORT_ERRORS_ITEM_CAP)
        self.assertEqual(row["hidden"], 4)

    def test_errors_items_carry_failure_reason(self):
        """Позиция в «Ошибках по темам» несёт причину сбоя пары — клиент
        рисует мини-ссылку с причиной прямо у задачи + ключ карточки."""
        from ai.runners.arm_runner import _build_batch_report

        results = [
            {"model_key": "A", "model_title": "A", "topic_name": "Циклы",
             "verdict": "failed", "duration": 1.0, "task_node_id": 7,
             "task_name": "Зад7", "failure_reason": "compile_error"},
        ]
        report = _build_batch_report(results)
        item = report["errors_by_topic"][0]["items"][0]
        self.assertEqual(item["reason"], "Ошибка компиляции")
        self.assertEqual(item["key"], "7:A")
        self.assertEqual(item["node_id"], 7)
        self.assertEqual(item["model_key"], "A")

    def test_attach_run_meta(self):
        """Время прогона: завершён — длительность конец-старт; идёт — elapsed."""
        from ai.runners.arm_runner import _attach_run_meta

        report = {}
        _attach_run_meta(report, started_ts=1000.0, finished_ts=1900.0)
        self.assertEqual(report["run_meta"]["started_at_ts"], 1000.0)
        self.assertEqual(report["run_meta"]["finished_at_ts"], 1900.0)
        self.assertEqual(report["run_meta"]["duration_seconds"], 900.0)
        self.assertFalse(report["run_meta"]["running"])

        running = {}
        _attach_run_meta(running, started_ts=1000.0, finished_ts=None, now_ts=1600.0)
        self.assertIsNone(running["run_meta"]["finished_at_ts"])
        self.assertTrue(running["run_meta"]["running"])
        self.assertEqual(running["run_meta"]["duration_seconds"], 600.0)

        empty = {}
        _attach_run_meta(None, 1000.0)  # не падает на пустом отчёте
        _attach_run_meta(empty, None)
        self.assertIsNone(empty["run_meta"]["started_at_ts"])

class BatchSaveSolutionsTests(TestCase):
    """Чекбокс «Сохранять решённые задачи» в batch-solve: пары, прошедшие
    DL-тест (verdict solved), попадают в кэш TaskSolution по правилам
    solution_cache.record_batch_solution; уже решённые (узел+язык) не трогаются.
    Прогоняется синхронно (_run_batch_job_worker), как BatchRunnerIntegrationTests.
    """

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(username="saver", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=7001, task_id=8001, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def _run(self, save_solutions, dl_mock):
        import time as _t
        from ai.runners import arm_runner

        async def fake_handler(messages, conv_id):
            return ("program a; begin writeln(1); end.", 12)

        run_id = "save-sol-" + uuid.uuid4().hex[:8]
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": 1,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_mock):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id],
                    [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}],
                    self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    solve_file_extension=".pas", solve_prog_lang_name="Pascal",
                    programming_language_id=self.lang.id,
                    course_id=1450,
                    run_params={"save_solutions": save_solutions},
                    save_solutions=save_solutions,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        return run_id

    @staticmethod
    def _dl_ok():
        def dl_mock(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "Все тесты успешно пройдены",
                "submit_error": "", "queue_id": 11, "code_sent": code,
            }
        return dl_mock

    def test_solved_pair_saved_to_cache(self):
        from ai.models import TaskSolution
        run_id = self._run(True, self._dl_ok())

        solution = TaskSolution.objects.filter(
            task_node_id=self.t1.node_id,
            programming_language_id=self.lang.id,
        ).first()
        self.assertIsNotNone(solution)
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_PASSED)
        self.assertEqual(solution.code, "program a; begin writeln(1); end.")
        self.assertEqual(solution.model_key, "FakeModel")
        self.assertEqual(solution.model_title, "FakeModel")
        self.assertEqual(solution.file_extension, ".pas")
        self.assertEqual(solution.dl_comment, "Все тесты успешно пройдены")
        self.assertEqual(solution.topic_id, self.topic.id)
        self.assertEqual(solution.course_id, 1450)
        self.assertEqual(solution.created_by_id, self.user.id)
        # Внешнего DL-аккаунта нет — фолбэк _resolve_user: username.
        self.assertEqual(solution.external_user_id, "saver")
        # Флаг дошёл до живого result_item (для пометки в UI).
        from ai.runners import arm_runner
        # (job уже вычищен — проверяем через снапшот БД: флаг живёт только в
        # live-item'ах, поэтому проверяем run_params и наличие записи кэша.)
        from ai.models import AIModelTestRun
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertTrue(run.run_params.get("save_solutions"))
        # queue_id сброшен — вердикт финальный.
        self.assertFalse(solution.queue_id)

    def test_already_passed_is_ignored(self):
        from ai.models import TaskSolution
        TaskSolution.objects.create(
            task_node_id=self.t1.node_id,
            programming_language_id=self.lang.id,
            code="OLD CODE", verdict=TaskSolution.VERDICT_PASSED,
            model_key="OldModel",
        )
        self._run(True, self._dl_ok())
        solution = TaskSolution.objects.get(
            task_node_id=self.t1.node_id,
            programming_language_id=self.lang.id,
        )
        # Уже решённая — игнорируем: код и модель не перетёрты.
        self.assertEqual(solution.code, "OLD CODE")
        self.assertEqual(solution.model_key, "OldModel")

    def test_failed_pair_not_saved(self):
        from ai.models import TaskSolution

        def dl_fail(sid, node_id, code, ext, **kw):
            return {
                "verdict": "failed", "comment": "Программа завершилась с ошибкой",
                "submit_error": "", "queue_id": 12, "code_sent": code,
            }

        self._run(True, dl_fail)
        self.assertFalse(
            TaskSolution.objects.filter(
                task_node_id=self.t1.node_id,
                programming_language_id=self.lang.id,
            ).exists()
        )

    def test_checkbox_off_saves_nothing(self):
        from ai.models import TaskSolution
        self._run(False, self._dl_ok())
        self.assertFalse(
            TaskSolution.objects.filter(
                task_node_id=self.t1.node_id,
                programming_language_id=self.lang.id,
            ).exists()
        )

    def test_record_batch_solution_unit(self):
        """record_batch_solution: saved / skipped (passed уже есть) / пустой код."""
        from ai.services.solution_cache import record_batch_solution
        from ai.models import TaskSolution

        self.assertEqual(
            record_batch_solution(
                node_id=self.t1.node_id, programming_language_id=self.lang.id,
                code="CODE1", dl_comment="ок", model_key="M", model_title="M",
                course_id=1, created_by=self.user,
            ),
            "saved",
        )
        self.assertEqual(
            record_batch_solution(
                node_id=self.t1.node_id, programming_language_id=self.lang.id,
                code="CODE2",
            ),
            "skipped",
        )
        self.assertEqual(TaskSolution.objects.get(
            task_node_id=self.t1.node_id,
            programming_language_id=self.lang.id,
        ).code, "CODE1")
        # Пустой код — не пишем (нет решения).
        self.assertEqual(
            record_batch_solution(node_id=999999, programming_language_id=None, code=""),
            None,
        )

class BatchSolutionExamplesToggleTests(TestCase):
    """Чекбокс «учитывать решённые задачи» в пакетном решении.

    Отмечен (по умолчанию) — в промпт пары подмешивается пример из кэша
    TaskSolution; снят — модель получает только промпт и условие.
    """

    def setUp(self):
        from ai.models import Task, TaskSolution

        self.user = get_user_model().objects.create_user(
            username="examples-toggle", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Списки", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=7101, task_id=8101, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        # Пример — ДРУГАЯ задача той же темы/языка (текущая исключается).
        TaskSolution.objects.create(
            task_node_id=7199,
            programming_language_id=self.lang.id,
            topic_id=self.topic.id,
            topic_name="Списки",
            code="program example; begin end.",
            file_extension=".pas",
            verdict=TaskSolution.VERDICT_PASSED,
        )

    def _run(self, use_solution_examples):
        import time as _t
        from ai.runners import arm_runner

        seen = []

        async def handler(messages, conv_id):
            seen.append(messages)
            return ("program a; begin writeln(1); end.", 12)

        def dl_ok(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "Все тесты успешно пройдены",
                "submit_error": "", "queue_id": 11, "code_sent": code,
            }

        run_id = "examples-" + uuid.uuid4().hex[:8]
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": 1,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, [self.task.node_id],
                    [{"key": "FakeModel", "title": "FakeModel", "handler": handler}],
                    self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    solve_file_extension=".pas", solve_prog_lang_name="Pascal",
                    programming_language_id=self.lang.id,
                    course_id=1450,
                    run_params={"use_solution_examples": use_solution_examples},
                    use_solution_examples=use_solution_examples,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        self.assertTrue(seen, "модель не вызывалась")
        return seen[0]

    def test_examples_included_by_default(self):
        message = self._run(True)
        self.assertIn("Пример ранее принятого решения", message)
        self.assertIn("program example; begin end.", message)

    def test_prompt_only_when_examples_disabled(self):
        message = self._run(False)
        self.assertNotIn("Пример ранее принятого решения", message)
        self.assertNotIn("Опыт этого прогона", message)
        self.assertNotIn("program example; begin end.", message)

class ExtractCodeFromResponseTests(SimpleTestCase):
    """_extract_code_from_response: оградки, проза и think-блоки (ARM batch).

    Регрессия на баг: «Извлечённый код программы» получал цепочку рассуждений
    модели («We need answer solve task…») вместо кода.
    """

    def setUp(self):
        from ai.runners.arm_runner import _extract_code_from_response
        self.extract = _extract_code_from_response

    # Литерал think-тега в исходнике хрупок (см. decide_task.js THINK_OPEN) —
    # собираем из кусков.
    THINK = "<" + "think>"
    THINK_END = "<" + "/think>"

    def test_plain_code_without_fences_passthrough(self):
        code = "program a; begin writeln(1); end."
        self.assertEqual(self.extract(code), code)

    def test_code_fence_extracted(self):
        text = "Вот решение:\n```asm\nmov ax, 1\nadd ax, 2\n```\nУдачи!"
        self.assertEqual(self.extract(text), "mov ax, 1\nadd ax, 2")

    def test_cot_without_fences_returns_empty(self):
        cot = (
            "We need answer solve task in i8086 assembly per rules. "
            "Need provide code only. We need check the condition first, "
            "it is simple: if y >= x then we must compute the product and "
            "the quotient, so all operands can be converted to words, "
            "and the result is stored in R because idiv needs signed "
            "division here. We need use intermediate variables for that."
        )
        self.assertEqual(self.extract(cot), "")

    def test_prose_fence_skipped_real_code_chosen(self):
        prose = (
            "Need check the condition, it is simple: all operands "
            "are converted to words first, so we must use idiv and "
            "the result is stored in R. We need be careful with the "
            "signed division because it is not the same as div, and "
            "the quotient can be wrong if we forget cwd. There is no "
            "overflow in our example, so it is fine."
        )
        real = "mov al, a\ncbw\nmov a_16, ax\nidiv b_16\nmov R, ax"
        text = f"```asm\n{prose}\n```\n```asm\n{real}\n```"
        self.assertEqual(self.extract(text), real)

    def test_think_wrapped_code_extracted(self):
        think = (
            self.THINK + "Need think about the condition, we must check "
            "the variables first, it is simple enough for the signed "
            "arithmetic and the result is stored in R." + self.THINK_END
        )
        code = "mov ax, x\nsub ax, y\nimul a_16\nmov R, ax"
        text = f"{think}\n```asm\n{code}\n```"
        self.assertEqual(self.extract(text), code)

    def test_all_fences_are_prose_returns_empty(self):
        prose = (
            "Need check the condition, it is simple: all operands "
            "are converted to words first, so we must use idiv and "
            "the result is stored in R because the quotient can be "
            "negative here, and the overflow is not possible in our "
            "case at all."
        )
        text = f"```asm\n{prose}\n```"
        self.assertEqual(self.extract(text), "")

    # === «Альтернатива/Вариант 2» с кодом второго решения (срез) ===

    def test_alternative_section_cut_keeps_main_code(self):
        # Второй блок длиннее первого — без среза «победил бы» он (longest wins).
        main = "mov ax, x\nsub ax, y\nmov R, ax"
        alt = "mov bx, z\nadd bx, 3\nadd bx, 4\nadd bx, 5\nmov R, bx"
        text = f"```asm\n{main}\n```\nАльтернатива:\n```asm\n{alt}\n```"
        self.assertEqual(self.extract(text), main)

    def test_alternative_heading_in_unclosed_fence_cut(self):
        # Модель не закрыла оградку: всё после неё тянулось бы в код вместе
        # с заголовком «Альтернатива:» и вторым вариантом.
        main = "mov ax, x\nsub ax, y"
        text = f"```asm\n{main}\nАльтернатива:\nmov bx, z\nadd bx, 1"
        self.assertEqual(self.extract(text), main)

    def test_carved_section_skips_alternative_code(self):
        # Без оградок: карвинг «перепрыгивал» заголовок зазором ≤2 не-кодовых
        # строк и клеил оба решения в один фрагмент.
        main = "mov ax, x\nsub ax, y\nmov R, ax"
        alt = "mov bx, z\nadd bx, 1"
        text = f"{main}\nАльтернатива:\n{alt}"
        extracted = self.extract(text)
        self.assertIn("mov ax, x", extracted)
        self.assertNotIn("Альтернатива", extracted)
        self.assertNotIn("mov bx, z", extracted)

    def test_variant_heading_before_code_not_cut(self):
        # «Вариант 1:» открывает ЕДИНСТВЕННЫЙ код-блок — среза быть не должно.
        text = "Вариант 1:\n```asm\nmov ax, x\nsub ax, y\nmov R, ax\n```"
        self.assertEqual(self.extract(text), "mov ax, x\nsub ax, y\nmov R, ax")

    def test_english_alternative_heading_cut(self):
        main = "mov ax, x\nsub ax, y\nmov R, ax"
        text = f"```asm\n{main}\n```\nAlternative solution:\n```asm\nmov bx, z\nadd bx, 1\n```"
        self.assertEqual(self.extract(text), main)

    # === «Выкусывание» 2026-10: последний ```-блок, а не черновик CoT ===

    def test_last_fence_wins_over_longer_draft(self):
        """#2606800: длинный черновик в ограде + короткий финальный — финал.

        Раньше структурник по всему тексту/«самый длинный фенс» отдавали
        черновик (`t dw 0`, метка `neg`) — DL падал «Неверная инструкция».
        """
        draft = (
            "jmp begin\nt dw 0\nbegin:\nmov ax, a\njs neg\n"
            "neg:\nmov RES, ax\nends:\njmp ends ;$E"
        )
        final = "jmp begin\nbegin:\nmov ax, b\nends:\njmp ends ;$E"
        text = f"```asm\n{draft}\n```\nИтоговый вариант:\n```asm\n{final}\n```"
        self.assertEqual(self.extract(text, file_extension=".i86"), final)

    def test_cot_prose_inside_final_fence_cut(self):
        """#2606786: гибридная строка «код + CoT» внутри ограды вырезается."""
        code = (
            "jmp begin\na dw 0\nb db 0\ny db 0\nbegin:\n"
            "mov al, b\ncbw\n"
            "mov y, 10 — wait, can't write immediate to memory directly? No.\n"
            "mov y, al\nends:\njmp ends ;$E"
        )
        got = self.extract(f"```asm\n{code}\n```", file_extension=".i86")
        self.assertIn("mov y, al", got)
        self.assertNotIn("wait", got)
        self.assertNotIn("—", got)
        self.assertTrue(got.endswith("jmp ends ;$E"))

    def test_draft_fragment_then_final_fence_wins(self):
        """#2606762: обрывок черновика без `;$E` + финальный блок — финал."""
        draft = "jmp begin\na db 0\nb db 0\nbegin:\nmov al, a\ncbw\nmov z, ah"
        final = (
            "jmp begin\na db 0\nb db 0\ny db 0\nz db 0\nbegin:\n"
            "mov al, b\ncbw\nmov bx, ax\nmov al, a\ncbw\ncwd\nidiv bx\n"
            "mov y, al\nmov z, dl\nends:\njmp ends ;$E"
        )
        text = f"```asm\n{draft}\n```\nФинальный ответ:\n```asm\n{final}\n```"
        self.assertEqual(self.extract(text, file_extension=".i86"), final)

    def test_unclosed_final_fence_not_replaced_by_closed_draft(self):
        """Обрезанный финал в незакрытой ограде: черновик из закрытого блока
        в DL не уходит — код «не извлечён» (воркер сделает авто-ретрай)."""
        draft = "jmp begin\nbegin:\nmov ax, a\nends:\njmp ends ;$E"
        text = (
            f"```asm\n{draft}\n```\nФинал:\n```asm\n"
            "jmp begin\nbegin:\nmov al, b\nmov bl,"
        )
        self.assertEqual(self.extract(text, file_extension=".i86"), "")

    def test_ends_label_keeps_halting_jump(self):
        """`ends:` — метка останова, а не конец программы: «jmp ends» за ней
        обязан остаться в извлечённом коде.

        Карвер кончал кандидата на строке `ends:` и терял бесконечный цикл —
        программа «проваливалась» в секцию данных (живой прогон: `mov y, ax`
        → `ends:` без `jmp ends`).
        """
        code = (
            "jmp begin\n\na dw 0\nb db 0\ny dw 0\n\nbegin:\n"
            "mov ax, a\nmov bl, b\nmov bh, 0\nadd ax, bx\nmov y, ax\n\n"
            "ends:\njmp ends"
        )
        self.assertEqual(
            self.extract(f"```asm\n{code}\n```", file_extension=".i86"), code,
        )

    def test_body_jmp_ends_does_not_truncate_program(self):
        """`jmp ends` ВНУТРИ тела — обычный переход на метку выхода, а не
        конец программы: кандидат обязан дойти до `ends:` (иначе терялись
        ветка else и останавливающий цикл)."""
        code = (
            "jmp begin\na db 0\nb db 0\ny db 0\nbegin:\n"
            "mov al, a\ncmp al, b\njge else_ge\n"
            "mov al, 10\nmov y, al\njmp ends\n"
            "else_ge:\nmov al, 5\nmov y, al\nends:\njmp ends"
        )
        self.assertEqual(
            self.extract(f"```asm\n{code}\n```", file_extension=".i86"), code,
        )

    def test_fenced_block_trailing_prose_cut(self):
        """Хвостовая проза внутри оградки срезается, а код возвращается как
        есть: после перехода на «фенс — источник кода» структурник блок
        больше не дочищает."""
        block = "jmp begin\nbegin:\nmov ax, x\nmov RES, ax\nends:\njmp ends ;$E"
        text = f"```asm\n{block}\nThis program copies x into RES.\n```"
        self.assertEqual(self.extract(text, file_extension=".i86"), block)

    def test_glued_opening_fence_is_not_unclosed(self):
        """Открывающая ``` приклеена к прозе («…только код.```asm»).

        Счёт чётности строк-оградок принимал такой ответ за «финал оборван»
        и возвращал пустой код, хотя последний блок закрыт (живой прогон
        GLM 5.3 Flash, 2026-10-28).
        """
        draft = "jmp begin\nbegin:\nmov ax, 1\nends:\njmp ends ;$E"
        final = "jmp begin\nbegin:\nmov ax, a\nends:\njmp ends ;$E"
        text = (
            f"```asm\n{draft}\n```\n"
            f"Проверка: всё верно.\n"
            f"Не добавлять комментарии. Вывести только код.```asm\n{final}\n```"
        )
        self.assertEqual(self.extract(text, file_extension=".i86"), final)

    # === «Выкусывание» 2026-10, вторая причина: программа приклеена к прозе ===
    # В логах #2606786/#2606762 ответ вообще без оград, и финальный «jmp begin»
    # склеен с последней фразой CoT («…if ajmp begin», «…сходится.jmp begin»).
    # Анкер каркаса — строка целиком, поэтому финал не находился, и в DL уходил
    # ранний черновик с русской прозой.

    def test_entry_glued_to_prose_final_program_wins(self):
        """#2606786: проза склеена с `jmp begin` финальной программы."""
        draft = (
            "jmp begin\na dw 0\nb db 0\ny db 0\nbegin:\nmov al, b\ncbw\n"
            "mov bx, ax\nmov ax, a\ncmp ax, bx\njge else1\n"
            "mov y, 10 — wait, can't write immediate to memory directly?\n"
        )
        final = (
            "jmp begin\na dw 0\nb db 0\ny db 0\nbegin:\n"
            "mov al, b\ncbw\nmov bx, ax\nmov ax, a\ncmp ax, bx\njl m10\n"
            "mov al, 5\nmov y, al\njmp ends\nm10:\nmov al, 10\nmov y, al\n"
            "ends:\njmp ends ;$E"
        )
        text = f"Check: after cmp ax, bx and jl m10: if a{draft}\n" \
               f"Check: after cmp ax,bx and jl m10: if a{final}"
        got = self.extract(text, file_extension=".i86")
        self.assertEqual(got, final)
        self.assertNotIn("wait", got)
        self.assertNotIn("else1", got)

    def test_entry_glued_to_russian_prose_final_program_wins(self):
        """#2606762: «…Пример сходится.jmp begin» — финал, а не обрывок CoT."""
        fragment = (
            "jmp begin\na db 0\nb db 0\ny db 0\nz db 0\nbegin:\n"
            "mov al, a\ncbw          ; ax = a\nmov bl, b\nmov y, al\nmov z, ah"
        )
        final = (
            "jmp begin\na db 0\nb db 0\ny db 0\nz db 0\nbegin:\n"
            "mov al,b\ncbw\nmov bx,ax\nmov al,a\ncbw\ncwd\nidiv bx\n"
            "mov y,al\nmov z,dl\nends:\njmp ends ;$E"
        )
        text = f"Черновик:\n{fragment}\n\nРезультат: пример сходится.{final}"
        got = self.extract(text, file_extension=".i86")
        self.assertEqual(got, final)
        self.assertNotIn("ax = a", got)
        self.assertNotIn("сходится", got)

class ResetModelStatsCommandTests(TestCase):
    """reset_model_stats: удаляет накопленную статистику моделей."""

    def test_command_deletes_stats_rows(self):
        from ai.models import AIModelStats
        AIModelStats.objects.create(
            model_key="Ollama_X", model_title="X",
            solved_count=1, total_count=2, duration_count=1, duration_sum=10.0,
        )
        out = StringIO()
        call_command("reset_model_stats", stdout=out)
        self.assertEqual(AIModelStats.objects.count(), 0)
        self.assertIn("удалено 1", out.getvalue())

class DeleteArmRunCommandTests(TestCase):
    """delete_arm_run: точечное удаление batch-прогона из БД.

    Удаляет прогон (+CASCADE результаты), запись журнала прогона (CASCADE —
    закрепления), опционально решения кэша; вычитает вклад пар прогона из
    AIModelStats (только при run_params.record_stats) с полом на нуле.
    """

    RUN_ID = "a" * 32

    def _make_fixtures(self):
        self.superuser = get_user_model().objects.create_superuser(username='dr_admin', password='x', email='d@t.com')
        from ai.models import (
            AIModelStats, AIModelTestResult, AIModelTestRun, AIRequestLog,
            AIPinnedBatchRun, TaskSolution,
        )
        run = AIModelTestRun.objects.create(
            run_id=self.RUN_ID, run_type="batch", status="completed",
            run_name="Плохой прогон", run_params={"record_stats": True},
            started_at=timezone.now(), finished_at=timezone.now(),
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M_1", model_title="M1", status="ok",
            verdict="solved", duration_seconds=10.0,
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M_2", model_title="M2", status="error",
            verdict="failed", duration_seconds=8.0,
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M_3", model_title="M3", status="error",
            verdict="skipped", duration_seconds=None,
        )
        AIModelStats.objects.create(
            model_key="M_1", model_title="M1", solved_count=5, total_count=8,
            duration_count=4, duration_sum=40.0,
        )
        AIModelStats.objects.create(
            model_key="M_2", model_title="M2", solved_count=2, total_count=3,
            duration_count=2, duration_sum=12.0,
        )
        log = AIRequestLog.objects.create(
            user=None, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.RUN_ID}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        pin = AIPinnedBatchRun.objects.create(user=self.superuser, log=log)
        sol = TaskSolution.objects.create(
            task_node_id=1, programming_language_id=1, code="x", verdict="passed",
            test_log=log,
        )
        return run, log, pin, sol

    def test_dry_run_deletes_nothing(self):
        run, log, pin, sol = self._make_fixtures()
        out = StringIO()
        call_command("delete_arm_run", run_id=self.RUN_ID, stdout=out)
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertTrue(run.__class__.objects.filter(pk=run.pk).exists())

    def test_dry_run_keeps_stats_untouched(self):
        # DRY-RUN не только не удаляет прогон — он и статистику не вычитает.
        from ai.models import AIModelStats
        self._make_fixtures()
        call_command("delete_arm_run", run_id=self.RUN_ID, stdout=StringIO())
        m1 = AIModelStats.objects.get(model_key="M_1")
        self.assertEqual((m1.solved_count, m1.total_count), (5, 8))
        self.assertEqual((m1.duration_count, m1.duration_sum), (4, 40.0))

    def test_yes_deletes_run_log_pin_and_subtracts_stats(self):
        run, log, pin, sol = self._make_fixtures()
        from ai.models import (
            AIModelStats, AIModelTestResult, AIModelTestRun, AIPinnedBatchRun,
            AIRequestLog, TaskSolution,
        )
        out = StringIO()
        call_command("delete_arm_run", run_id=self.RUN_ID, yes=True, stdout=out)
        # Прогон, результаты, лог и закрепление ушли; решение кэша осталось.
        self.assertEqual(AIModelTestRun.objects.count(), 0)
        self.assertEqual(AIModelTestResult.objects.count(), 0)
        self.assertEqual(AIRequestLog.objects.count(), 0)
        self.assertEqual(AIPinnedBatchRun.objects.count(), 0)
        self.assertTrue(TaskSolution.objects.filter(pk=sol.pk).exists())
        # M_1 вычтено (1 solved/1 пара, 1 замер/10 сек), M_2 (0/1, 1/8).
        m1 = AIModelStats.objects.get(model_key="M_1")
        self.assertEqual((m1.solved_count, m1.total_count), (4, 7))
        self.assertEqual((m1.duration_count, m1.duration_sum), (3, 30.0))
        m2 = AIModelStats.objects.get(model_key="M_2")
        self.assertEqual((m2.solved_count, m2.total_count), (2, 2))
        self.assertEqual((m2.duration_count, m2.duration_sum), (1, 4.0))
        # M_3 был только skipped — в статистику не вносил, строк нет.
        self.assertFalse(AIModelStats.objects.filter(model_key="M_3").exists())

    def test_record_stats_off_keeps_stats(self):
        run, log, pin, sol = self._make_fixtures()
        from ai.models import AIModelStats
        run.run_params = {}
        run.save(update_fields=["run_params"])
        AIModelStats.objects.update_or_create(
            model_key="M_1",
            defaults={"solved_count": 3, "total_count": 4,
                      "duration_count": 2, "duration_sum": 20.0},
        )
        call_command("delete_arm_run", run_id=self.RUN_ID, yes=True, stdout=StringIO())
        stats = AIModelStats.objects.get(model_key="M_1")
        self.assertEqual((stats.solved_count, stats.total_count), (3, 4))

    def test_stats_floor_at_zero(self):
        run, log, pin, sol = self._make_fixtures()
        from ai.models import AIModelStats
        AIModelStats.objects.update_or_create(
            model_key="M_1",
            defaults={"solved_count": 1, "total_count": 1,
                      "duration_count": 1, "duration_sum": 1.0},
        )
        call_command("delete_arm_run", run_id=self.RUN_ID, yes=True, stdout=StringIO())
        stats = AIModelStats.objects.get(model_key="M_1")
        self.assertEqual(stats.solved_count, 0)
        self.assertEqual(stats.duration_sum, 0.0)

    def test_drop_solutions_removes_cached_solutions(self):
        run, log, pin, sol = self._make_fixtures()
        from ai.models import TaskSolution
        call_command("delete_arm_run", run_id=self.RUN_ID, yes=True,
                     drop_solutions=True, stdout=StringIO())
        self.assertEqual(TaskSolution.objects.count(), 0)

    def test_list_lists_batch_runs(self):
        self._make_fixtures()
        out = StringIO()
        call_command("delete_arm_run", **{"list": True}, stdout=out)
        self.assertIn(self.RUN_ID, out.getvalue())
        self.assertIn("Плохой прогон", out.getvalue())

class RerunUnsolvedPairsTests(TestCase):
    """Попарный перезапуск нерешённых пар со слиянием в тот же прогон.

    Регрессия на «Перезапустить прогон» со полным новым прогоном: было
    40 реш / 13 не реш → перезапуск 13 пар (задача × модель) → 10 решились →
    в отчёте 50 реш / 3 не реш. Строки обновляются update_or_create в том же
    run; финализирующий отчёт строится из всех строк прогона.
    """

    def setUp(self):
        from django.utils import timezone as tz
        from ai.models import AIModelTestResult, AIModelTestRun
        from ai.models import ProgrammingLanguage, Task, Topic

        self.user = get_user_model().objects.create_user(username="reruner", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=3001, task_id=30001, name="A", statement="Выведи 1",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=3002, task_id=30002, name="B", statement="Выведи 2",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.started = tz.now()
        self.run = AIModelTestRun.objects.create(
            run_id="rerun-target-1",
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            user=self.user,
            status=AIModelTestRun.STATUS_COMPLETED,
            started_at=self.started,
            finished_at=tz.now(),
            message="Batch solve: 2 задач × 1 моделей",
            total_models=1,
            run_params={
                "node_ids": [self.t1.node_id, self.t2.node_id],
                "model_keys": ["FakeModel"],
                "language_id": self.lang.id,
                "file_extension": ".pas",
                "dl_test": True,
                "ui_language": "Русский",
                "record_stats": False,
                "save_solutions": False,
                "run_name": "Контрольный",
            },
        )
        # Пара 1 решена, пара 2 провалилась (код не извлечён) — кандидаты на перезапуск.
        AIModelTestResult.objects.create(
            run=self.run, model_key="FakeModel", model_title="FakeModel",
            task=self.t1, status="ok", verdict="solved",
            dl_queue_id=1, dl_comment="Все тесты успешно пройдены",
            file_extension_snapshot=".pas", topic_name_snapshot="Линейные",
            prog_lang_snapshot="Pascal",
        )
        AIModelTestResult.objects.create(
            run=self.run, model_key="FakeModel", model_title="FakeModel",
            task=self.t2, status="error", verdict="failed",
            dl_queue_id=0, dl_comment="Не удалось извлечь код из ответа модели",
            file_extension_snapshot=".pas", topic_name_snapshot="Линейные",
            prog_lang_snapshot="Pascal",
        )

    def test_collect_unsolved_pairs_only_non_solved(self):
        from ai.runners.arm_runner import collect_unsolved_pairs

        node_ids, pairs_map = collect_unsolved_pairs(self.run)
        self.assertEqual(node_ids, [self.t2.node_id])
        self.assertEqual(pairs_map, {self.t2.node_id: {"FakeModel"}})

    def test_start_rerun_rejects_when_running(self):
        from django.core.cache import cache

        from ai.runners import arm_runner
        from ai.models import AIModelTestRun

        arm_runner.AIModelTestRun.objects.filter(pk=self.run.pk).update(
            status=AIModelTestRun.STATUS_RUNNING,
        )
        new_run_id, error, dropped = arm_runner.start_batch_rerun_pairs(
            self.run.run_id, self.user.id, "DLSID-1",
        )
        self.assertIsNone(new_run_id)
        self.assertIn("выполняется", error)
        self.assertEqual(dropped, [])

    def test_start_rerun_rejects_when_all_solved(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult

        AIModelTestResult.objects.filter(run=self.run, task=self.t2).update(verdict="solved")
        new_run_id, error, _dropped = arm_runner.start_batch_rerun_pairs(
            self.run.run_id, self.user.id, "DLSID-1",
        )
        self.assertIsNone(new_run_id)
        self.assertIn("Все пары решены", error)

    def test_start_rerun_rejects_unknown_run(self):
        from ai.runners import arm_runner

        new_run_id, error, _dropped = arm_runner.start_batch_rerun_pairs(
            "no-such-run", self.user.id, "DLSID-1",
        )
        self.assertIsNone(new_run_id)
        self.assertIn("не найден", error)

    def test_rerun_merges_into_same_run(self):
        """Перезапуск 1 пары: строка обновлена в том же run, отчёт из всех строк."""
        import time as _t
        from unittest.mock import patch

        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        async def fake_handler(messages, conv_id):
            return ("program r; begin writeln(2); end.", 5)

        ordered_models = [{
            "key": "FakeModel", "title": "FakeModel",
            "handler": fake_handler,
        }]
        run_id = self.run.run_id
        now_ts = _t.time()
        # Pre-seed живой job перезапуска (как в start_batch_rerun_pairs).
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "rerun": True,
            "status": "running", "error_message": "",
            "total_models": 1, "total_pairs": 1, "completed_pairs": 0,
            "completed_models": 0, "current_model_key": "FakeModel",
            "current_model_title": "FakeModel", "current_task_node_id": "",
            "current_task_name": "", "results": [], "report": None,
            "run_name": "Контрольный · перезапуск",
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        dl_ok = lambda sid, node_id, code, ext, **kw: {
            "verdict": "solved", "comment": "Все тесты успешно пройдены",
            "submit_error": "", "queue_id": 1, "code_sent": code,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t2.node_id], ordered_models, self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    rerun=True, rerun_pairs={self.t2.node_id: {"FakeModel"}},
                )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        # Строки НЕ дублируются: update_or_create в тот же run.
        rows = list(AIModelTestResult.objects.filter(run=run).order_by("task_id"))
        self.assertEqual(len(rows), 2)
        by_task = {r.task_id: r for r in rows}
        # Перезапущенная пара стала solved; решённая строка не тронута.
        self.assertEqual(by_task[self.t2.id].verdict, "solved")
        self.assertEqual(by_task[self.t2.id].dl_queue_id, 1)
        self.assertEqual(by_task[self.t1.id].verdict, "solved")
        # Отчёт финализирован из всех строк: 2 решено / 0 не решено.
        self.assertEqual(run.report["solved"], 2)
        self.assertEqual(run.report["failed"], 0)
        self.assertEqual(run.report["total_pairs"], 2)
        # Статус прогона вернулся в completed.
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertIsNotNone(run.finished_at)
        # Отсчёт времени «Прогон» — от исходного started_at.
        self.assertEqual(run.started_at, self.started)
        # Журнал: отдельная лог-строка перезапуска.
        self.assertTrue(
            AIRequestLog.objects.filter(message=f"Batch solve rerun {run_id}").exists(),
        )

    def test_rerun_snapshot_merges_results(self):
        """Живой перезапуск в снапшоте — все строки прогона, сводка обновляется."""
        import time as _t

        from ai.runners import arm_runner

        run_id = self.run.run_id
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "rerun": True,
            "status": "running", "error_message": "",
            "total_models": 1, "total_pairs": 1, "completed_pairs": 0,
            "completed_models": 0, "current_model_key": "FakeModel",
            "current_model_title": "FakeModel", "current_task_node_id": "",
            "current_task_name": "", "results": [],
            "report": None, "run_name": "Контрольный · перезапуск",
            "created_at_ts": _t.time(), "updated_at_ts": _t.time(),
        }
        try:
            snapshot = arm_runner.get_arm_run_snapshot(run_id, light_results=True)
        finally:
            arm_runner._jobs.pop(run_id, None)
        # Обе строки видны, сводка — по всем парам прогона.
        self.assertEqual(len(snapshot["results"]), 2)
        self.assertEqual(snapshot["report"]["solved"], 1)
        self.assertEqual(snapshot["report"]["failed"], 1)

class RerunLogJournalTests(TestCase):
    """Лог попарного перезапуска ("Batch solve rerun <hex>") виден журналу.

    Регрессия: воркер перезапуска пишет AIRequestLog с message
    "Batch solve rerun <run_id>" (не "run"), а весь журнал разбирал run_id
    только по "Batch solve run <hex>" — детали перезапуска отрисовывались
    как обычный текст без таблицы, кнопка «Повторить прогон» давала 400,
    resend отправлял служебное сообщение модели как обычный чат.
    """

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task, ProgrammingLanguage, Topic
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="rerun_log_admin", password="x", email="rl@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=7301, task_id=73001, name="RL", statement="s",
            topic=self.topic, programming_language=self.lang,
            file_extension=".pas",
        )
        self.run_id = "d" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
            run_name="Контрольный · перезапуск",
        )
        AIModelTestResult.objects.create(
            run=self.test_run, task=self.task,
            model_key="FakeModel", model_title="FakeModel",
            status="ok", verdict="failed",
            dl_comment="[test 1]: Ошибка компиляции",
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
        )
        self.rerun_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve rerun {self.run_id}",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )

    def test_batch_run_id_matches_run_and_rerun(self):
        from ai.admin.request_logs import _batch_run_id_from_log
        self.assertEqual(
            _batch_run_id_from_log(self.rerun_log), self.run_id,
        )
        run_log = AIRequestLog(message=f"Batch solve run {self.run_id}")
        self.assertEqual(_batch_run_id_from_log(run_log), self.run_id)
        # Служебные сообщения прогресса — не run-id.
        self.assertIsNone(
            _batch_run_id_from_log(AIRequestLog(message="Batch solve: 2 задач × 1 моделей")),
        )
        self.assertIsNone(_batch_run_id_from_log(AIRequestLog(message="")))

    def test_is_batch_solve_log_accepts_rerun(self):
        from ai.admin.request_logs import _is_batch_solve_log
        self.assertTrue(_is_batch_solve_log(self.rerun_log))

    def test_detail_of_rerun_log_shows_results_table(self):
        from ai.admin.request_logs import admin_request_log_detail_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.rerun_log.id}/")
        request.user = self.superuser
        request.session = {}
        response = admin_request_log_detail_view(request, self.rerun_log.id)
        self.assertEqual(response.status_code, 200)
        html = response.render().content.decode()
        # Таблица результатов (общий partial), как у обычного batch-лога.
        self.assertTrue(response.context_data["is_batch_log"])
        # Скрипт развёртки вынесен в static — маркер ищем в файле.
        from pathlib import Path
        js = (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "request_logs_detail" / "index.js"
        ).read_text(encoding="utf-8")
        self.assertIn("ArmBatchResults.init", js)
        self.assertIn('id="batch-results-card"', html)

    def test_recent_batch_rows_include_rerun_log(self):
        from ai.admin.request_logs import build_recent_batch_rows
        request = self.factory.get("/ai/admin/")
        request.user = self.superuser
        rows = build_recent_batch_rows(request, limit=5)
        log_ids = {r["id"] for r in rows["recent_batch_runs"]}
        self.assertIn(self.rerun_log.id, log_ids)

    def test_resend_rerun_log_delegates_to_full_rerun(self):
        """«Повторить запрос» на rerun-логе ведёт в rerun-arm (новый прогон
        по всем парам), а не в resend одной модели."""
        from ai.admin import request_logs as logs_mod
        request = self.factory.post(f"/ai/admin/ai/request_logs/{self.rerun_log.id}/resend/")
        request.user = self.superuser
        request.session = {"external_session_id": "DLSID-1"}
        with patch(
            "ai.runners.arm_runner.start_batch_solve_run",
            return_value=("f" * 32, ""),
        ) as start_mock:
            response = logs_mod.resend_request_view(request, self.rerun_log.id)
        data = json.loads(response.content)
        # Служебный текст лога ушёл не модели, а в полный перезапуск прогона.
        self.assertTrue(data["success"])
        self.assertEqual(data["run_id"], "f" * 32)
        start_mock.assert_called_once()
        self.assertEqual(start_mock.call_args.args[0], [self.task.node_id])
        self.assertEqual(start_mock.call_args.args[1], ["FakeModel"])

    def test_resend_rerun_log_without_run_gives_error(self):
        """Если прогона уже нет в БД — внятная ошибка, а не resend модели."""
        from ai.admin import request_logs as logs_mod
        self.test_run.delete()
        request = self.factory.post(f"/ai/admin/ai/request_logs/{self.rerun_log.id}/resend/")
        request.user = self.superuser
        request.session = {"external_session_id": "DLSID-1"}
        response = logs_mod.resend_request_view(request, self.rerun_log.id)
        data = json.loads(response.content)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(data["error"], "Прогон ARM не найден в БД")

class ArmSolveRerunPairViewTests(TestCase):
    """POST /ai/admin/arm/solve/rerun-pairs/ — эндпоинт кнопки
    «Перезапустить нерешённые пары» (день-2026-10-08: кнопка упиралась
    в 403 CSRF; контракт вью — JSON и понятный message при ошибках)."""

    def setUp(self):
        from ai.models import AIModelTestRun
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="rerun_view_admin", password="x", email="rv@t.com",
        )
        self.run = AIModelTestRun.objects.create(
            run_id="e" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            user=self.superuser,
            status=AIModelTestRun.STATUS_COMPLETED,
        )

    def _view(self, request):
        from ai.admin.arm import admin_arm_solve_rerun_pairs_view
        return admin_arm_solve_rerun_pairs_view(request)

    def _post(self, body):
        request = self.factory.post(
            "/ai/admin/arm/solve/rerun-pairs/",
            data=body, content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        return self._view(request)

    def test_get_not_allowed(self):
        request = self.factory.get("/ai/admin/arm/solve/rerun-pairs/")
        request.user = self.superuser
        request.session = {}
        response = self._view(request)
        self.assertEqual(response.status_code, 405)

    def test_run_id_required(self):
        response = self._post(json.dumps({}))
        self.assertEqual(response.status_code, 400)
        self.assertIn("run_id", json.loads(response.content)["message"])

    def test_unknown_run_gives_friendly_message(self):
        request = self.factory.post(
            "/ai/admin/arm/solve/rerun-pairs/",
            data=json.dumps({"run_id": "0" * 32}), content_type="application/json",
        )
        request.user = self.superuser
        request.session = {"external_session_id": "DLSID-1"}
        response = self._view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["message"], "Прогон не найден")

    def test_running_run_rejected(self):
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(pk=self.run.pk).update(
            status=AIModelTestRun.STATUS_RUNNING,
        )
        request = self.factory.post(
            "/ai/admin/arm/solve/rerun-pairs/",
            data=json.dumps({"run_id": self.run.run_id}), content_type="application/json",
        )
        request.user = self.superuser
        request.session = {"external_session_id": "DLSID-1"}
        response = self._view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("выполняется", json.loads(response.content)["message"])

    def test_success_returns_snapshot_and_message(self):
        with patch("ai.admin.arm.start_batch_rerun_pairs", return_value=(self.run.run_id, "", ["Web_Gone"])), \
             patch("ai.admin.arm.get_arm_run_snapshot", return_value={"run_id": self.run.run_id, "status": "running"}):
            response = self._post(json.dumps({"run_id": self.run.run_id}))
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["run_id"], self.run.run_id)
        self.assertIn("Web_Gone", data["message"])
        self.assertEqual(data["run"]["run_id"], self.run.run_id)

class BatchRunnerIntegrationTests(TestCase):
    """End-to-end batch solve with mocked handlers + DL sample fetch.

    Calls ``_run_batch_job_worker`` directly (synchronously, same thread) rather
    than going through the daemon thread in ``start_batch_solve_run``: the real
    thread runs on a separate DB connection which a TestCase's per-test
    transaction would hide. The worker function is the unit that owns the
    handler calls, grading, persistence and report — exercising it directly is a
    faithful, deterministic test of that logic. Одно-модельный прогон после
    распараллеливания выполняется inline в вызывающем потоке (model-loop при
    N==1 не создаёт потоков), поэтому ORM в теле пары остаётся на коннекции
    вызывающего потока и TestCase-транзакция по-прежнему видна.
    """

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(username="batcher", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=1001, task_id=2001, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=1002, task_id=2002, name="B", statement="Выведите n",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def test_batch_run_records_solved_verdicts(self):
        import time as _t
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun, Task

        async def fake_handler(messages, conv_id):
            return ("program a; begin writeln(1); end.", 12)

        ordered_models = [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}]
        node_ids = [self.t1.node_id, self.t2.node_id]
        run_id = "test-batch-run-1"

        # Pre-seed the in-memory job so the worker can record live progress and
        # build the final report from it (mirrors start_batch_solve_run).
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1,
            "total_pairs": 2, "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        # Вердикт теперь строго по DL: мокаем _test_solution_on_dl успехом.
        dl_ok = lambda sid, node_id, code, ext, **kw: {
            "verdict": "solved", "comment": "Все тесты успешно пройдены",
            "submit_error": "", "queue_id": 1, "code_sent": code,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, node_ids, ordered_models, self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertEqual(run.run_type, AIModelTestRun.RUN_TYPE_BATCH)

        results = list(AIModelTestResult.objects.filter(run=run))
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.verdict == "solved" for r in results))
        self.assertTrue(all(r.task_id in (self.t1.id, self.t2.id) for r in results))
        # Код и DL-коммент сохраняются в новых полях.
        self.assertTrue(all(r.code == "program a; begin writeln(1); end." for r in results))
        self.assertTrue(all(r.dl_comment == "Все тесты успешно пройдены" for r in results))
        self.assertTrue(all(r.dl_queue_id == 1 for r in results))
        self.assertTrue(all(r.file_extension_snapshot == ".pas" for r in results))

        # DB-fallback snapshot rebuilds the batch report from persisted rows.
        snapshot = arm_runner.get_arm_run_snapshot(run_id)
        self.assertEqual(snapshot["run_type"], "batch")
        self.assertEqual(snapshot["report"]["per_model"][0]["solved"], 2)
        self.assertEqual(snapshot["report"]["per_model"][0]["total"], 2)

        # Все пары решены → batch-лог в журнале получает Success (статус строго
        # по полному решению всех пар задача×модель).
        log = AIRequestLog.objects.get(message=f"Batch solve run {run_id}")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.error_message, "")

    def test_running_pair_visible_before_first_result(self):
        """Пакетный прогон: пара видна в результатах ещё ДО первого ответа.

        Строка-заглушка («выполняется…») публикуется на старте пары и
        заменяется итоговой по завершении — иначе таблица «Ответы моделей»
        пустовала бы все минуты первого вызова модели, а после перезагрузки
        страницы пустой список читался бы как «результаты пропали».
        """
        import time as _t
        from ai.runners import arm_runner

        seen = {}
        run_id = "test-batch-live-" + uuid.uuid4().hex[:8]

        async def fake_handler(messages, conv_id):
            job = arm_runner._jobs.get(run_id) or {}
            seen["rows"] = [dict(row) for row in (job.get("results") or [])]
            return ("program a; begin writeln(1); end.", 12)

        ordered_models = [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}]
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1,
            "total_pairs": 1, "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        dl_ok = lambda sid, node_id, code, ext, **kw: {
            "verdict": "solved", "comment": "Все тесты успешно пройдены",
            "submit_error": "", "queue_id": 1, "code_sent": code,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id], ordered_models,
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            job = arm_runner._jobs.pop(run_id, {}) or {}

        self.assertEqual(len(seen["rows"]), 1)
        self.assertTrue(seen["rows"][0]["_live"])
        self.assertEqual(seen["rows"][0]["status"], "running")
        self.assertEqual(seen["rows"][0]["task_node_id"], self.t1.node_id)
        # Итоговая строка заменила заглушку (не задвоила), completed_pairs = 1.
        self.assertEqual(len(job["results"]), 1)
        self.assertFalse(job["results"][0].get("_live"))
        self.assertEqual(job["completed_pairs"], 1)

class BatchPromptCacheTests(TestCase):
    """Кэш промпта в пакетном решении.

    Провайдер (Ollama Cloud) кэширует ПРЕФИКС запроса и дешевле биллит
    повторяющуюся часть. Здесь проверяются два условия попадания в кэш:
    промпт фиксируется на старте прогона (снимок) и задачи с одинаковым
    префиксом выполняются подряд, а не вперемешку с другими темами.
    """

    def setUp(self):
        from ai.models import Task

        self.user = get_user_model().objects.create_user(
            username="cache_user", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic_a = Topic.objects.create(
            topic_name_ru="Тема A", programming_language=self.lang,
        )
        self.topic_b = Topic.objects.create(
            topic_name_ru="Тема B", programming_language=self.lang,
        )
        self.task_a1 = Task.objects.create(
            node_id=9101, task_id=9201, name="A1", statement="Условие A1",
            topic=self.topic_a, programming_language=self.lang,
            file_extension=".pas",
        )
        self.task_b = Task.objects.create(
            node_id=9102, task_id=9202, name="B1", statement="Условие B1",
            topic=self.topic_b, programming_language=self.lang,
            file_extension=".pas",
        )
        self.task_a2 = Task.objects.create(
            node_id=9103, task_id=9203, name="A2", statement="Условие A2",
            topic=self.topic_a, programming_language=self.lang,
            file_extension=".pas",
        )
        self.prompt_a = Prompt.objects.create(
            prompt_name_ru="Промпт A", prompt_text_ru="ПРОМПТ A: {message}",
            owner=self.user, programming_language=self.lang, topic=self.topic_a,
        )
        self.prompt_b = Prompt.objects.create(
            prompt_name_ru="Промпт B", prompt_text_ru="ПРОМПТ B: {message}",
            owner=self.user, programming_language=self.lang, topic=self.topic_b,
        )

    def _bind(self, topic, prompt):
        from ai.models import ArmPromptBinding

        return ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=prompt,
        )

    def _run(self, run_id, node_ids, *, handler=None, prompt_id=None):
        import time as _t
        from ai.runners import arm_runner

        messages = []

        async def wrapped(message, client_id):
            messages.append(message)
            if handler is not None:
                return await handler(message, client_id)
            return ("program a; begin writeln(1); end.", 12)

        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1,
            "total_pairs": len(node_ids), "completed_pairs": 0,
            "completed_models": 0,
            "current_model_key": "CacheModel", "current_model_title": "CacheModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        dl_ok = lambda sid, node_id, code, ext, **kw: {
            "verdict": "solved", "comment": "Все тесты успешно пройдены",
            "submit_error": "", "queue_id": 1, "code_sent": code,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, node_ids,
                    [{"key": "CacheModel", "title": "CacheModel",
                      "handler": wrapped}],
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                    prompt_id=prompt_id, course_id=1450,
                    programming_language_id=self.lang.id,
                    programming_language_name=self.lang.language_name,
                )
        finally:
            job = arm_runner._jobs.pop(run_id, {}) or {}
        return job, messages

    def test_solve_message_is_snapshotted_at_run_start(self):
        """Сообщение собирается на старте прогона, а не на каждую пару.

        Снимок строится по одной сборке на задачу в подготовке прогона; пары
        получают готовый текст. Правка промпта в БД посреди прогона на
        следующие пары не влияет — а повторной сборки в цикле нет вовсе.
        """
        self._bind(self.topic_a, self.prompt_a)

        from ai.runners.arm_runner import _SOLVE_PREFIX_SENTINEL

        built = []

        def snapshot_build(*args, **kwargs):
            statement = args[0]
            built.append(statement)
            return f"СНИМОК: {statement}"

        with patch("ai.runners.arm_runner._build_solve_message", side_effect=snapshot_build):
            _job, messages = self._run(
                "f" * 32, [self.task_a1.node_id, self.task_a2.node_id],
            )

        # Сборки с настоящим условием — только снимок в подготовке: по одной
        # на задачу. Пары их переиспользуют (иначе было бы 4, по одной на пару).
        snapshots = [s for s in built if s != _SOLVE_PREFIX_SENTINEL]
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(len(messages), 2)
        self.assertIn("СНИМОК: Условие A1", messages[0])
        self.assertIn("СНИМОК: Условие A2", messages[1])

    def test_tasks_with_same_prefix_run_back_to_back(self):
        """Задачи одной темы идут подряд: тёплый префикс не вытесняется.

        Порядок формы A1 → B1 → A2, но выполнение — A1, A2, B1: провайдер
        получает подряд запросы с одинаковым префиксом промпта.
        """
        self._bind(self.topic_a, self.prompt_a)
        self._bind(self.topic_b, self.prompt_b)

        run_id = "e" * 32
        job, messages = self._run(
            run_id,
            [self.task_a1.node_id, self.task_b.node_id, self.task_a2.node_id],
        )

        self.assertEqual(len(messages), 3)
        self.assertTrue(messages[0].startswith("ПРОМПТ A"))
        self.assertTrue(messages[1].startswith("ПРОМПТ A"))
        self.assertTrue(messages[2].startswith("ПРОМПТ B"))
        self.assertEqual(job["completed_pairs"], 3)
        # Диагностика: группа из двух задач с общим префиксом.
        log_text = " ".join(line["text"] for line in job.get("log_lines") or [])
        self.assertIn("Кэш промпта «Промпт A»", log_text)
        self.assertIn("2 задач", log_text)

    def test_cache_prefix_diagnostic_for_small_shared_part(self):
        """{message} в начале шаблона — предупреждение в журнале прогона."""
        self.prompt_a.prompt_text_ru = "{message}\n\nПРОМПТ-ХВОСТ " + "х" * 400
        self.prompt_a.save(update_fields=["prompt_text_ru"])
        self._bind(self.topic_a, self.prompt_a)

        job, _messages = self._run(
            "d" * 32, [self.task_a1.node_id, self.task_a2.node_id],
        )

        log_text = " ".join(line["text"] for line in job.get("log_lines") or [])
        self.assertIn("Кэш промпта «Промпт A»", log_text)
        self.assertIn("перенесите", log_text)

class BatchParallelWorkerTests(TransactionTestCase):
    """Параллельное решение batch-solve: каждая модель — независимый цикл.

    Model-потоки работают с БД на собственных соединениях, TestData TestCase
    транзакции им не видна — поэтому TransactionTestCase (данные реально
    закоммичены). Воркер вызывается синхронно в тестовом потоке (как в
    BatchRunnerIntegrationTests), но сам он поднимает model-потоки (при
    единственной модели её цикл выполняется inline). DL-фаза сериализована
    run-level локом: перекрывается генерация кода, а send-solution + полл
    идут по очереди (одна DLSID-сессия на прогон).
    """

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(username="parallel", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Параллельные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=9101, task_id=9201, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=9102, task_id=9202, name="B", statement="Выведите n",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def _seed_job(self, run_id, total_pairs, rerun=False):
        import time as _t
        from ai.runners import arm_runner

        now_ts = _t.time()
        job = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 2, "total_pairs": total_pairs,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "", "current_model_title": "",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        if rerun:
            job["rerun"] = True
        arm_runner._jobs[run_id] = job
        return job

    @staticmethod
    def _dl_ok():
        def dl_mock(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "Все тесты успешно пройдены",
                "submit_error": "", "queue_id": 21, "code_sent": code,
            }
        return dl_mock

    @staticmethod
    def _make_handler(key, calls):
        """Хендлер, записывающий (модель, нода, поток, интервал) вызова."""
        import asyncio
        import threading

        async def handler(messages, conv_id):
            started = time.monotonic()
            node_id = int(conv_id.rsplit("-", 1)[1])
            await asyncio.sleep(0.3)
            calls.append({
                "model_key": key, "node_id": node_id,
                "thread": threading.get_ident(),
                "start": started, "end": time.monotonic(),
            })
            return ("program p; begin writeln(1); end.", 7)

        return handler

    def _calls_for(self, calls, key):
        return [c for c in calls if c["model_key"] == key]

    def test_truncated_pair_auto_retry_solves(self):
        """Обрез по потолку генерации (is_output_truncated): без кода — один
        авто-ретрай с припиской «сразу код»; ретрай принёс код — пара решена,
        флаг снят (сохранённый ответ цел)."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def cut_then_code_handler(messages, conv_id):
            calls.append(messages)
            if len(calls) == 1:
                # Обрезанный ответ: content пуст (рассуждения сожрали бюджет;
                # до кода модель не дошла), tokens упёрся в потолок —
                # обрез по факту.
                return ("", 8192, False)
            return ("program p; begin writeln(1); end.", 128, False)

        models = [{
            "key": "Ollama_Test_Cut", "title": "Ollama Test Cut",
            "handler": cut_then_code_handler,
        }]
        run_id = "cut-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "8192"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        # Ровно один авто-ретрай: второй вызов с припиской про лимит длины.
        self.assertEqual(len(calls), 2)
        self.assertIn("cut off by the length limit", calls[1])
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Ollama_Test_Cut")
        self.assertEqual(row.verdict, "solved")
        self.assertFalse(row.truncated)      # ретрай дал полный ответ
        self.assertEqual(row.tokens, 128)
        self.assertEqual(run.report["truncated_pairs"], 0)

    def test_cut_flag_from_handler_fourth_element(self):
        """Обрез без потолка по токенам: провайдер сам сказал «длина» 4-м
        элементом (done_reason != "stop" в Ollama — скрытый потолок шлюза на
        ~2000 токенах, лог пары 16246/task 495). Флаг ставится, ретрай
        разогорается, честная причина в dl_comment."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def cut_flag_handler(messages, conv_id):
            calls.append(messages)
            if len(calls) == 1:
                return ("We need to think slowly and carefully about all the letters before writing anything.", 1998, False, True)
            return ("program p; begin writeln(1); end.", 128, False, False)

        models = [{
            "key": "Web_Test_Cut", "title": "Web Test Cut",
            "handler": cut_flag_handler,   # ключ без префикса — потолка нет, работает только 4-й элемент
        }]
        run_id = "cut4-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        self.assertEqual(len(calls), 2)
        self.assertIn("cut off by the length limit", calls[1])
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Web_Test_Cut")
        self.assertEqual(row.verdict, "solved")
        self.assertFalse(row.truncated)      # ретрай дал полный ответ
        run.refresh_from_db()
        self.assertEqual(run.report["truncated_pairs"], 0)

    def test_cut_flag_still_cut_reports_reason(self):
        """И ретрай по 4-му флагу обрезан: пара failed с truncated=True и
        честной подписью «ответ оборван» вместо «не удалось извлечь»."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def always_flag_cut(messages, conv_id):
            calls.append(messages)
            return ("We need to keep reasoning silently while the model keeps adding more words without any conclusion yet.", 1800, False, True)

        models = [{
            "key": "Web_Test_Cut2", "title": "Web Test Cut2",
            "handler": always_flag_cut,
        }]
        run_id = "cut5-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        self.assertEqual(len(calls), 2)
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Web_Test_Cut2")
        self.assertEqual(row.verdict, "failed")
        self.assertTrue(row.truncated)
        self.assertIn("ответ оборван", row.dl_comment)

    def test_truncated_still_cut_keeps_flag_and_failed(self):
        """Ретрай обрезан тоже: пара failed с truncated=True, сохранены токены
        ретрая, в отчёте счётчик truncated_pairs."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def always_cut_handler(messages, conv_id):
            calls.append(messages)
            return ("", 8192, False)

        models = [{
            "key": "Ollama_Test_Cut2", "title": "Ollama Test Cut2",
            "handler": always_cut_handler,
        }]
        run_id = "cut2-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "8192"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        self.assertEqual(len(calls), 2)
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Ollama_Test_Cut2")
        self.assertEqual(row.verdict, "failed")
        self.assertTrue(row.truncated)
        self.assertEqual(row.tokens, 8192)
        # Обрезанная пара получает честную причину вместо общего «не удалось извлечь».
        self.assertIn("Модель не успела вывести код — ответ оборван", row.dl_comment)
        self.assertEqual(run.report["truncated_pairs"], 1)

    def test_no_code_retry_resends_same_task_to_same_model(self):
        """Код не извлёкся ПО ПРИЧИНЕ, НЕ связанной с обрезом (протекшее
        рассуждение залило ответ): пара не срывается сразу — один повтор
        ТОЙ ЖЕ задаче к ТОЙ ЖЕ модели тем же текстом (без приписки про
        лимит — его причина другая). Ретрай дал код — пара решена."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def prose_then_code_handler(messages, conv_id):
            calls.append(messages)
            if len(calls) == 1:
                # Проза без маркеров кода, токены далеки от потолка:
                # «код не извлечён» БЕЗ обреза.
                return (
                    "Сначала я долго размышляю над условием задачи от самого начала "
                    "и перечитываю его снова и снова, не переходя к программе.",
                    50, False,
                )
            return ("program p; begin writeln(1); end.", 60, False)

        models = [{
            "key": "Prose_Test", "title": "Prose Test",
            "handler": prose_then_code_handler,  # фейковый модуль → nothink-пути нет
        }]
        run_id = "nc-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        # Один повтор: та же задача, тот же текст — без «лимитом длины».
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0])
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Prose_Test")
        self.assertEqual(row.verdict, "solved")
        self.assertFalse(row.truncated)
        run.refresh_from_db()
        self.assertEqual(run.report["truncated_pairs"], 0)

    def test_no_code_retry_failed_keeps_honest_comment(self):
        """И повтор не помог (проза снова): пара failed с честной «Не удалось
        извлечь код» (НЕ «обрезан» — обрезы тут ни при чём, флаг не врёт)."""
        import os
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def always_prose(messages, conv_id):
            calls.append(messages)
            return (
                "Я снова подробно рассказываю про свои сомнения вместо программы "
                "и обсуждения деталей условия, никаких блоков кода тут не будет.",
                55, False,
            )

        models = [{"key": "Prose_Test2", "title": "Prose Test2", "handler": always_prose}]
        run_id = "nc2-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        self.assertEqual(len(calls), 2)
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Prose_Test2")
        self.assertEqual(row.verdict, "failed")
        self.assertFalse(row.truncated)
        self.assertIn("Не удалось извлечь код", row.dl_comment)

    def test_batch_solve_uses_nothink_handler_from_first_attempt(self):
        """Ollama-модель: think выключен с ПЕРВОГО вызова пакета.

        Reasoning стримится отдельным полем и съедает общий num_predict —
        ответ обрывается лимитом генерации до кода. По докам Ollama
        (docs.ollama.com/capabilities/thinking) это гасится ``think: false``
        (ai.model_clients.get_no_think_handler). Провайдер определяется по
        __module__ — фейк держит ollama-модуль.
        """
        import os
        from ai.runners import arm_runner
        from ai.model_clients import get_no_think_handler
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []

        async def real_handler(messages, conv_id):
            calls.append(("plain", messages))
            return ("program p; begin writeln(1); end.", 60, False)

        real_handler.__module__ = "ai.model_clients.ollama"
        real_handler.__name__ = "ask_Ollama_NotInRegistry_async"  # нет в _NOTHINK_HANDLERS

        async def nothink_proxy(messages, conv_id):
            calls.append(("nothink", messages))
            # Первый ответ — мусор (провоцирует авто-ретрай), второй — код.
            if sum(1 for kind, _ in calls if kind == "nothink") == 1:
                return ("мусор без кода", 50, False)
            return ("program p; begin writeln(1); end.", 60, False)

        models = [{"key": "Ollama_NotInRegistry", "title": "Ollama NotInRegistry",
                   "handler": real_handler}]
        run_id = "nc3-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=1)
        try:
            with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
                with patch.object(arm_runner, "get_no_think_handler",
                                  side_effect=lambda h: get_no_think_handler(h) or nothink_proxy):
                    with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                        arm_runner._run_batch_job_worker(
                            run_id, [self.t1.node_id], models, self.user.id, "DLSID-1",
                            ui_language="Русский", dl_test=True,
                        )
        finally:
            arm_runner._jobs.pop(run_id, None)

        # Оба вызова — через no-think хендлер; обычный не тронут вовсе.
        self.assertEqual([kind for kind, _ in calls], ["nothink", "nothink"])
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="Ollama_NotInRegistry")
        self.assertEqual(row.verdict, "solved")

    def test_parallel_models_solve_independently(self):
        """2 модели × 2 задачи: каждая пара решена ровно один раз, циклы моделей
        перекрываются по времени (модель не ждёт другую), прогресс per-model полный."""
        import threading
        import time as _t
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []
        models = [
            {"key": "ModelA", "title": "Model A", "handler": self._make_handler("ModelA", calls)},
            {"key": "ModelB", "title": "Model B", "handler": self._make_handler("ModelB", calls)},
        ]
        node_ids = [self.t1.node_id, self.t2.node_id]
        run_id = "par-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=4)
        # Циклы моделей выполняются в РАЗНЫХ потоках. Идентичность потока
        # снимаем spy-обёрткой вокруг _process_batch_pair: внутри самого
        # хендлера get_ident() не равен потоку цикла — корутину исполняет
        # event-loop asgiref'а, а не поток model-loop'а.
        pair_threads = {}
        orig_pair = arm_runner._process_batch_pair

        def spy_pair(ctx, task_ctx, model, dl_lock, context_block=""):
            pair_threads.setdefault(
                model["key"], set()
            ).add((threading.get_ident(), task_ctx["node_id"]))
            return orig_pair(
                ctx, task_ctx, model, dl_lock, context_block=context_block,
            )

        try:
            # Процессор пары выбирается из реестра _PAIR_PROCESSORS (полиморфизм
            # вместо ветвления по run_type) — подменяем запись реестра, а не
            # глобальное имя.
            with patch.dict(arm_runner._PAIR_PROCESSORS, {"batch": spy_pair}):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, node_ids, models, self.user.id, "DLSID-1",
                        ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        # Каждая пара (модель × задача) записана ровно один раз.
        rows = list(AIModelTestResult.objects.filter(run=run))
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            {(r.model_key, r.task.node_id) for r in rows},
            {(m["key"], t.node_id) for m in models for t in (self.t1, self.t2)},
        )
        a, b = self._calls_for(calls, "ModelA"), self._calls_for(calls, "ModelB")
        self.assertEqual(len(a), 2)
        self.assertEqual(len(b), 2)
        # Обе пары модели — в одном потоке; потоки моделей различаются.
        self.assertEqual(len({tid for tid, _ in pair_threads["ModelA"]}), 1)
        self.assertEqual(len({tid for tid, _ in pair_threads["ModelB"]}), 1)
        self.assertNotEqual(
            next(iter(pair_threads["ModelA"])), next(iter(pair_threads["ModelB"]))
        )
        overlap = any(
            max(c1["start"], c2["start"]) < min(c1["end"], c2["end"])
            for c1 in a for c2 in b
        )
        self.assertTrue(overlap, "model loops should run concurrently")
        # Вердикты по DL-моку: все решены; per-model прогресс полный.
        self.assertTrue(all(r.verdict == "solved" for r in rows))
        self.assertEqual(job["completed_pairs"], 4)
        self.assertEqual(
            sorted((e["model_key"], e["done"], e["total"], e["status"])
                   for e in job["model_progress"]),
            [("ModelA", 2, 2, "done"), ("ModelB", 2, 2, "done")],
        )

    def test_one_model_failure_does_not_stop_others(self):
        """Хендлер одной модели всегда падает: её пары — failed с дружелюбной
        ошибкой, вторая модель решает свои пары, прогон всё равно completed."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        async def broken_handler(messages, conv_id):
            raise RuntimeError("handler exploded")

        async def ok_handler(messages, conv_id):
            return ("program p; begin writeln(1); end.", 7)

        models = [
            {"key": "ModelA", "title": "Model A", "handler": broken_handler},
            {"key": "ModelB", "title": "Model B", "handler": ok_handler},
        ]
        run_id = "parfail-" + uuid.uuid4().hex[:8]
        self._seed_job(run_id, total_pairs=4)
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id, self.t2.node_id], models,
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        rows = list(AIModelTestResult.objects.filter(run=run))
        self.assertEqual(len(rows), 4)
        a_rows = [r for r in rows if r.model_key == "ModelA"]
        b_rows = [r for r in rows if r.model_key == "ModelB"]
        # Модель A: каждая пара честно записана как ошибка модели.
        self.assertEqual(len(a_rows), 2)
        self.assertTrue(all(r.verdict == "failed" for r in a_rows))
        self.assertTrue(all("handler exploded" in (r.dl_error or "") for r in a_rows))
        # Модель B: обе пары решены — падение соседа её не задело.
        self.assertTrue(all(r.verdict == "solved" for r in b_rows))

    def test_pair_write_crash_is_contained_and_run_not_success(self):
        """Сбой БД-записи пары не обрывает цикл модели: оставшиеся пары модели
        дорешиваются, прогон completed, но НЕ успешный — в ошибке журнала
        примечание о парах без результата."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        async def ok_handler(messages, conv_id):
            return ("program p; begin writeln(1); end.", 7)

        real_update = AIModelTestResult.objects.update_or_create
        solver_calls = {"a": 0}

        def flaky_update_or_create(**kwargs):
            if kwargs.get("model_key") == "ModelA":
                solver_calls["a"] += 1
                raise RuntimeError("db write exploded")
            return real_update(**kwargs)

        models = [
            {"key": "ModelA", "title": "Model A", "handler": ok_handler},
            {"key": "ModelB", "title": "Model B", "handler": ok_handler},
        ]
        run_id = "parcrash-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=4)
        try:
            with patch.object(AIModelTestResult.objects, "update_or_create", flaky_update_or_create):
                with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id, self.t2.node_id], models,
                        self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                    )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        # Падение записи пары НЕ валит ни прогон, ни цикл модели.
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        # ModelB решила все свои пары; у ModelA записи падали — строк нет.
        rows = [r.model_key for r in AIModelTestResult.objects.filter(run=run)]
        self.assertEqual(rows, ["ModelB", "ModelB"])
        progress = {e["model_key"]: e for e in job["model_progress"]}
        # Цикл ModelA дошёл до конца (все пары обработаны), сбои учтены.
        self.assertEqual(progress["ModelA"]["status"], "done")
        self.assertEqual(progress["ModelA"]["pair_errors"], 2)
        self.assertEqual(progress["ModelB"]["status"], "done")
        # Журнал — Error с примечанием о парах без результата.
        log = AIRequestLog.objects.get(message=f"Batch solve run {run_id}")
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertIn("Пары со сбоем обработки (нет результата): 2", log.error_message)
        self.assertIn("«Model A»", log.error_message)

    def test_cancel_mid_run_stops_models_and_keeps_partial(self):
        """Отмена на середине прогона: обе модели обрывают текущую пару, БД —
        STATUS_CANCELLED, записаны только завершённые пары."""
        import time as _t
        import threading
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun

        gate = threading.Event()

        def make_blocked_handler(key):
            async def handler(messages, conv_id):
                node_id = int(conv_id.rsplit("-", 1)[1])
                if node_id == self.t2.node_id:
                    # Вторая пара блокируется до отмены.
                    gate.wait(timeout=15)
                return ("program p; begin writeln(1); end.", 7)
            return handler

        models = [
            {"key": "ModelA", "title": "Model A", "handler": make_blocked_handler("ModelA")},
            {"key": "ModelB", "title": "Model B", "handler": make_blocked_handler("ModelB")},
        ]
        run_id = "parcancel-" + uuid.uuid4().hex[:8]
        job = self._seed_job(run_id, total_pairs=4)
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                worker = threading.Thread(
                    target=lambda: arm_runner._run_batch_job_worker(
                        run_id, [self.t1.node_id, self.t2.node_id], models,
                        self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                    ),
                    daemon=True,
                )
                worker.start()
                # Ждём, пока обе модели решат первую пару (по одной на модель).
                deadline = _t.time() + 15
                while _t.time() < deadline and job["completed_pairs"] < 2:
                    _t.sleep(0.05)
                self.assertEqual(job["completed_pairs"], 2)
                self.assertEqual(
                    {(e["done"], e["total"]) for e in job["model_progress"]},
                    {(1, 2)},
                )
                arm_runner.cancel_arm_run(run_id)
                gate.set()
                worker.join(timeout=30)
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_CANCELLED)
        # Мгновенный flip cancel_arm_run уже выставил job-статус; финализация
        # его не перетёрла и частичные результаты сохранились.
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(len(job["results"]), 2)
        # Блокированные вторые пары не записаны: каждая модель по одной паре.
        self.assertTrue(
            all(e["done"] == 1 and e["total"] == 2 for e in job["model_progress"]),
        )

    def test_rerun_parallel_merges_into_same_run_and_skips_other_models(self):
        """Попарный перезапуск на двух моделях: каждая модель перезапускает
        ТОЛЬКО свои нерешённые пары, строки вливаются в тот же прогон без
        дублирования, отчёт — из всех строк, started_at сохранён."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        started_at = timezone.now()
        run_id = "parrerun-" + uuid.uuid4().hex[:8]
        test_run = AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            user=self.user, status=AIModelTestRun.STATUS_COMPLETED,
            started_at=started_at, finished_at=timezone.now(),
            total_models=2,
            message=f"Batch solve: 2 задач × 2 моделей",
        )
        async def solved_handler(messages, conv_id):
            return ("program p; begin writeln(1); end.", 7)

        models = [
            {"key": "ModelA", "title": "Model A", "handler": solved_handler},
            {"key": "ModelB", "title": "Model B", "handler": solved_handler},
        ]
        # 4 строки: перезапускать нечего... перезапускаем ровно 2 нерешённые
        # пары (t1×ModelA, t2×ModelB); строки соседних моделей не трогаем.
        for model in models:
            for task in (self.t1, self.t2):
                solved = (task is self.t2 and model["key"] == "ModelA") or \
                         (task is self.t1 and model["key"] == "ModelB")
                AIModelTestResult.objects.create(
                    run=test_run, model_key=model["key"], task=task,
                    model_title=model["title"],
                    status="ok" if solved else "error",
                    verdict="solved" if solved else "failed",
                    duration_seconds=1.0,
                )
        rerun_pairs = {self.t1.node_id: {"ModelA"}, self.t2.node_id: {"ModelB"}}
        job = self._seed_job(run_id, total_pairs=2, rerun=True)
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id, self.t2.node_id], models,
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                    rerun=True, rerun_pairs=rerun_pairs,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)

        run = AIModelTestRun.objects.get(run_id=run_id)
        rows = list(AIModelTestResult.objects.filter(run=run).order_by("model_key", "task_id"))
        # Строки НЕ дублируются (update_or_create в тот же run).
        self.assertEqual(len(rows), 4)
        by_pair = {(r.model_key, r.task_id): r for r in rows}
        # Перезапущенные пары решены; соседние строки (чужие модели) не тронуты
        # ни вердиктом, ни DL-комментарием (переперезапуск не задел «не мою» пару).
        self.assertEqual(by_pair[("ModelA", self.t1.id)].verdict, "solved")
        self.assertEqual(by_pair[("ModelB", self.t2.id)].verdict, "solved")
        for untouched in (("ModelA", self.t2.id), ("ModelB", self.t1.id)):
            row = by_pair[untouched]
            self.assertEqual(row.verdict, "solved")          # решена была — не перезапускали
            self.assertEqual(row.dl_comment, "")             # DL-мок перезапуска её не касался
            self.assertEqual(row.duration_seconds, 1.0)      # исходные значения сохранены
        # Отчёт финализирован из ВСЕХ строк прогона: 4 решено / 0 провалено.
        self.assertEqual(run.report["total_pairs"], 4)
        self.assertEqual(run.report["solved"], 4)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        # Отсчёт «Прогон» — от исходного started_at.
        self.assertEqual(run.started_at, started_at)
        self.assertTrue(
            AIRequestLog.objects.filter(message=f"Batch solve rerun {run_id}").exists(),
        )

class ArmModelProgressSnapshotTests(TestCase):
    """job["model_progress"] доезжает до снапшотов: light-пасsthrough живого
    job и _snapshot_from_test_run (БД-путь с живым job)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="snapshots", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.task = Task.objects.create(
            node_id=9501, task_id=9601, name="A", statement="do",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    @staticmethod
    def _progress():
        return [
            {"model_key": "ModelA", "model_title": "Model A", "done": 1, "total": 2,
             "current_task_node_id": 9501, "current_task_name": "A", "status": "running"},
            {"model_key": "ModelB", "model_title": "Model B", "done": 2, "total": 2,
             "current_task_node_id": "", "current_task_name": "", "status": "done"},
        ]

    def _seed(self, run_id, rerun=False):
        import time as _t
        from ai.runners import arm_runner

        now_ts = _t.time()
        job = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 2, "total_pairs": 4,
            "completed_pairs": 3, "completed_models": 1,
            "current_model_key": "ModelA", "current_model_title": "Model A",
            "current_task_node_id": 9501, "current_task_name": "A",
            "model_progress": self._progress(), "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        if rerun:
            job["rerun"] = True
        arm_runner._jobs[run_id] = job
        return job

    def test_light_snapshot_carries_model_progress(self):
        from ai.runners import arm_runner

        run_id = "mp-snap-" + uuid.uuid4().hex[:8]
        job = self._seed(run_id)
        try:
            snapshot = arm_runner.get_arm_run_snapshot(run_id, light_results=True)
        finally:
            arm_runner._jobs.pop(run_id, None)
        self.assertEqual(snapshot["model_progress"], self._progress())
        self.assertEqual(snapshot["current_task_name"], "A")
        self.assertEqual(snapshot["current_model_title"], "Model A")

    def test_db_snapshot_reads_model_progress_from_live_job(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun

        run_id = "mp-db-" + uuid.uuid4().hex[:8]
        test_run = AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            user=self.user, status=AIModelTestRun.STATUS_RUNNING,
            started_at=timezone.now(), total_models=2,
        )
        job = self._seed(run_id)
        try:
            snapshot = arm_runner._snapshot_from_test_run(test_run, light_results=True)
        finally:
            arm_runner._jobs.pop(run_id, None)
        self.assertEqual(len(snapshot["results"]), 0)
        self.assertEqual(snapshot["model_progress"], self._progress())
        self.assertEqual(snapshot["current_model_key"], "ModelA")

class ArmSolveModelOptionsTests(TestCase):
    """get_arm_solve_model_options: весь каталог Web_/Ollama_/OR_ + пометки доступности.

    Список чекбоксов на /arm/solve/ больше не режется по is_available: модель
    без строки AIModelAvailability за текущее окно (только что добавленная,
    до первой проверки в 04:00) всё равно должна попасть в список — иначе
    она невидима до следующего дня. Проверки: полный состав, пометки
    («» / «неактивна» / «не проверена»), доступные первыми, чужие префиксы вне.
    """

    def _row(self, key, is_available):
        from ai.models import AIModelAvailability
        from ai.services.model_health import get_health_window_date
        return AIModelAvailability.objects.create(
            model_key=key,
            model_title=key,
            is_available=is_available,
            window_date=get_health_window_date(),
        )

    def _options(self):
        from ai.services.model_health import get_arm_solve_model_options
        return get_arm_solve_model_options()

    def _arm_keys(self):
        from ai.services.model_health import MODEL_CATALOG_KEYS, is_arm_solve_model, is_hidden_from_selectors
        return [
            k for k in MODEL_CATALOG_KEYS
            if is_arm_solve_model(k) and not is_hidden_from_selectors(k)
        ]

    def test_all_catalog_arm_models_returned_without_rows(self):
        # Ни одной строки доступности за окно — все Web_/Ollama_-модели каталога
        # всё равно в списке (раньше новые модели появлялись только на след. день).
        options = self._options()
        by_key = {opt["key"]: opt for opt in options}
        self.assertEqual(set(by_key), set(self._arm_keys()))
        for opt in options:
            self.assertFalse(opt["is_available"])
            self.assertEqual(opt["availability_note"], "не проверена")

    def test_checked_models_get_notes_and_flags(self):
        keys = self._arm_keys()
        self.assertGreaterEqual(len(keys), 3)
        available_key, failed_key, missing_key = keys[0], keys[1], keys[2]
        self._row(available_key, True)
        self._row(failed_key, False)

        by_key = {opt["key"]: opt for opt in self._options()}
        self.assertTrue(by_key[available_key]["is_available"])
        self.assertEqual(by_key[available_key]["availability_note"], "")
        self.assertFalse(by_key[failed_key]["is_available"])
        self.assertEqual(by_key[failed_key]["availability_note"], "неактивна")
        self.assertFalse(by_key[missing_key]["is_available"])
        self.assertEqual(by_key[missing_key]["availability_note"], "не проверена")

    def test_available_models_sort_first_then_alphabetical(self):
        keys = self._arm_keys()
        self._row(keys[-1], True)  # единственная доступная — она и первая
        options = self._options()
        self.assertEqual(options[0]["key"], keys[-1])
        titles = [opt["title"] for opt in options[1:]]
        self.assertEqual(titles, sorted(titles, key=str.lower))

    def test_titles_and_capabilities_come_from_registry(self):
        from ai.model_clients import registry
        for opt in self._options():
            self.assertEqual(opt["title"], registry.title(opt["key"]))
            self.assertEqual(opt["capabilities"], registry.capabilities(opt["key"]))

    def test_only_web_ollama_openrouter_keys_present(self):
        from ai.services.model_health import ARM_SOLVE_MODEL_PREFIXES
        self.assertEqual(ARM_SOLVE_MODEL_PREFIXES, ("Web_", "Ollama_", "OR_"))
        for opt in self._options():
            self.assertTrue(opt["key"].startswith(ARM_SOLVE_MODEL_PREFIXES))
        keys = [opt["key"] for opt in self._options()]
        # OpenRouter допущен (ради статистики), Groq — нет.
        self.assertTrue(any(k.startswith("OR_") for k in keys))
        self.assertFalse(any(k.startswith("Groq_") for k in keys))

class ArmBatchResultsPartialTests(SimpleTestCase):
    """Частичный шаблон _ai_batch_results.html не должен утекать комментариями:
    Django вырезает {# #} только в одну строку — многострочный комментарий
    попадал на страницу /arm/solve/ как видимый текст внизу. Комментарий
    частичного шаблона обязан быть {% comment %}…{% endcomment %}."""

    def test_partial_comment_not_leaked(self):
        from django.template.loader import render_to_string
        html = render_to_string("admin/ai/_ai_batch_results.html")
        self.assertNotIn("{#", html)
        self.assertNotIn("Общий CSS", html)
        # Комментарий partial'а не должен попасть на страницу как видимый текст.
        self.assertNotIn("Общий partial", html)

    def test_batch_results_css_moved_to_static_file(self):
        """CSS карточки вынесен в static/admin/ai/batch_results/index.css."""
        from pathlib import Path
        path = (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "batch_results" / "index.css"
        )
        src = path.read_text(encoding="utf-8")
        self.assertIn(".arm-card", src)

class BatchSolveModeAndCancelModelTests(SimpleTestCase):
    """Модельные константы/поля для режима «Пакетное решение» (F4) и
    мгновенного прерывания (F2): режим лога, статус прогона, поле course_id."""

    def test_ai_request_log_has_batch_solve_mode(self):
        from ai.models import AIRequestLog
        self.assertEqual(AIRequestLog.MODE_BATCH_SOLVE, "batch_solve")
        choices = dict(AIRequestLog.MODE_CHOICES)
        self.assertIn("batch_solve", choices)
        self.assertEqual(choices["batch_solve"], "Пакетное решение")

    def test_ai_model_test_run_has_cancelled_status(self):
        from ai.models import AIModelTestRun
        self.assertEqual(AIModelTestRun.STATUS_CANCELLED, "cancelled")
        choices = dict(AIModelTestRun.STATUS_CHOICES)
        self.assertIn("cancelled", choices)

    def test_ai_model_test_run_has_course_id_field(self):
        from ai.models import AIModelTestRun
        field = AIModelTestRun._meta.get_field("course_id")
        self.assertTrue(field.null)
        self.assertTrue(field.blank)

class BatchLogSnapshotTests(TestCase):
    """Детал batch-лога в Журнале запросов (F4): ``_is_batch_solve_log``
    распознаёт batch-прогоны (новый mode=batch_solve и старый mode=solve+
    sentinel), ``_build_batch_log_snapshot`` собирает снапшот мини-таблицы
    (run_id, course_id, file_extension, node_ids, results, report) из БД."""

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.user = get_user_model().objects.create_user(username="snap", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=5001, task_id=6001, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=5002, task_id=6002, name="B", statement="y",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "a" * 32  # 32-hex sentinel-совместимый
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        for task, verdict in ((self.t1, "solved"), (self.t2, "failed")):
            AIModelTestResult.objects.create(
                run=self.test_run, task=task,
                model_key="FakeModel", model_title="FakeModel",
                status="ok", verdict=verdict,
                duration_seconds=1.0, tokens=10,
                short_response="r", raw_response="raw", code="code",
                dl_comment="c", dl_queue_id=1,
                file_extension_snapshot=".pas",
                topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
            )

    def _make_log(self, mode, message):
        return AIRequestLog.objects.create(
            user=self.user, source="arm", mode=mode, message=message,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_is_batch_solve_log_recognizes_new_and_legacy(self):
        from ai.admin.request_logs import _is_batch_solve_log
        new_log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        legacy_log = self._make_log("solve", f"Batch solve run {self.run_id}")
        plain_log = self._make_log("chat", "hello")
        self.assertTrue(_is_batch_solve_log(new_log))
        self.assertTrue(_is_batch_solve_log(legacy_log))
        self.assertFalse(_is_batch_solve_log(plain_log))

    def test_build_batch_log_snapshot_fields(self):
        from ai.admin.request_logs import _build_batch_log_snapshot
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        snap = _build_batch_log_snapshot(log)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["run_id"], self.run_id)
        self.assertEqual(snap["course_id"], 1450)
        self.assertEqual(snap["file_extension"], ".pas")
        self.assertEqual(sorted(snap["node_ids"]), [5001, 5002])
        self.assertEqual(len(snap["results"]), 2)
        # report считается из результатов: 1 решено, 1 не решено.
        self.assertEqual(snap["report"]["solved"], 1)
        self.assertEqual(snap["report"]["failed"], 1)

    def test_snapshot_none_when_run_missing(self):
        from ai.admin.request_logs import _build_batch_log_snapshot
        log = self._make_log("batch_solve", f"Batch solve run {'b' * 32}")
        self.assertIsNone(_build_batch_log_snapshot(log))

class ArmCancelImmediateDbFlipTests(TestCase):
    """F2: ``cancel_arm_run`` сразу переводит AIModelTestRun в STATUS_CANCELLED с
    finished_at, не дожидаясь in-flight вызова — UI может перестать поллить."""

    def test_cancel_flips_db_status_immediately(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun

        run_id = "cancel-flip-1"
        run = AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
        )
        # Эмулируем живой in-memory job (как делает start_batch_solve_run).
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "status": "running", "cancel_requested": False,
            "cancelled": False, "results": [], "report": None,
        }
        try:
            arm_runner.cancel_arm_run(run_id)
        finally:
            arm_runner._jobs.pop(run_id, None)

        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(run.error_message, "Прервано пользователем")

    def test_cancel_orphan_run_marks_cancelled(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun

        run_id = "cancel-orphan-1"
        AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
        )
        # В памяти job нет — orphan-ветка.
        self.assertNotIn(run_id, arm_runner._jobs)
        arm_runner.cancel_arm_run(run_id)
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertIsNotNone(run.finished_at)

class BatchLogStatusSemanticsTests(TestCase):
    """Статус batch-лога в журнале: Success строго если ВСЕ пары задача×модель
    решены; иначе Error с краткой причиной «Решено N из M пар». ``run_params``
    (снимок формы запуска) сохраняется в AIModelTestRun как есть."""

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(username="batchstat", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=3101, task_id=3201, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=3102, task_id=3202, name="B", statement="y",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def _run_batch(self, dl_mock, run_id, run_params=None):
        """Прогон batch-воркера синхронно (как BatchRunnerIntegrationTests)."""
        import time as _t
        from ai.runners import arm_runner

        async def fake_handler(messages, conv_id):
            return ("program a; begin writeln(1); end.", 12)

        ordered_models = [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}]
        node_ids = [self.t1.node_id, self.t2.node_id]
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1,
            "total_pairs": 2, "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_mock):
                arm_runner._run_batch_job_worker(
                    run_id, node_ids, ordered_models, self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True, run_params=run_params,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        return AIRequestLog.objects.get(message=f"Batch solve run {run_id}")

    @staticmethod
    def _dl(verdict):
        def dl_mock(sid, node_id, code, ext, **kw):
            return {
                "verdict": verdict if node_id == 3101 else "failed",
                "comment": "c", "submit_error": "", "queue_id": 1,
                "code_sent": code,
            }
        return dl_mock

    def test_mixed_run_logs_error(self):
        """1 решена из 2 пар → Error + «Решено 1 из 2 пар»."""
        log = self._run_batch(self._dl("solved"), "batch-status-mixed-1")
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertIn("Решено 1 из 2 пар", log.error_message)

    def test_all_failed_logs_error(self):
        """Ни одна пара не решена → Error + «Все пары провалены»."""
        log = self._run_batch(self._dl("failed"), "batch-status-fail-1")
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertIn("Все пары провалены", log.error_message)

    def test_all_solved_logs_success(self):
        """Все пары решены → Success, без сообщения об ошибке."""
        def dl_ok(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "ok", "submit_error": "",
                "queue_id": 1, "code_sent": code,
            }
        log = self._run_batch(dl_ok, "batch-status-ok-1")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.error_message, "")

    def test_run_params_persisted(self):
        """Снимок формы запуска пишется в AIModelTestRun.run_params как есть."""
        from ai.models import AIModelTestRun
        rp = {
            "node_ids": [3101, 3102], "model_keys": ["FakeModel"],
            "file_extension": ".pas", "prompt_id": "",
            "dl_test": True, "ui_language": "Русский", "course_id": 1450,
        }
        self._run_batch(self._dl("solved"), "batch-params-1", run_params=rp)
        run = AIModelTestRun.objects.get(run_id="batch-params-1")
        self.assertEqual(run.run_params, rp)

class BatchLogRowContextsTests(TestCase):
    """Bulk-контекст batch-строк списка журнала (_batch_log_row_contexts):
    course_id/задачи/расширение одним запросом, без N+1 по 50 строкам.
    Решённые задачи (есть solved-пара хотя бы у одной модели) в списке
    журнала не показываются — только нерешённые."""

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.user = get_user_model().objects.create_user(username="rowctx", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=5001, task_id=6001, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=5002, task_id=6002, name="B", statement="y",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "c" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        for task, verdict in ((self.t1, "solved"), (self.t2, "failed")):
            AIModelTestResult.objects.create(
                run=self.test_run, task=task,
                model_key="FakeModel", model_title="FakeModel",
                status="ok", verdict=verdict,
                duration_seconds=1.0, tokens=10,
                short_response="r", raw_response="raw", code="code",
                dl_comment="c", dl_queue_id=1,
                file_extension_snapshot=".pas",
                topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
            )

    def _make_log(self, mode, message):
        return AIRequestLog.objects.create(
            user=self.user, source="arm", mode=mode, message=message,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_context_fields(self):
        """t1 решена (solved), t2 нет → в списке журнала только t2."""
        from ai.admin.request_logs import _batch_log_row_contexts
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        ctx = _batch_log_row_contexts([log])
        self.assertIn(log.pk, ctx)
        c = ctx[log.pk]
        self.assertEqual(c["run_id"], self.run_id)
        self.assertEqual(c["course_id"], 1450)
        self.assertEqual(c["file_extension"], ".pas")
        self.assertEqual([t["node_id"] for t in c["tasks"]], [5002])
        self.assertEqual(c["tasks"][0]["name"], "B")
        self.assertEqual(c["tasks_preview"], "B (5002)")
        self.assertIn("B (5002)", c["tasks_title"])
        self.assertNotIn("A (5001)", c["tasks_title"])

    def test_all_solved_tasks_hidden(self):
        """Все задачи прогона решены → список задач в журнале пуст."""
        from ai.models import AIModelTestResult
        from ai.admin.request_logs import _batch_log_row_contexts
        AIModelTestResult.objects.create(
            run=self.test_run, task=self.t2,
            model_key="FakeModel2", model_title="FakeModel2",
            status="ok", verdict="solved",
            duration_seconds=1.0, tokens=10,
            short_response="r", raw_response="raw", code="code",
            dl_comment="c", dl_queue_id=1,
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
        )
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        self.assertEqual(c["tasks"], [])
        self.assertEqual(c["tasks_preview"], "—")
        self.assertEqual(c["tasks_title"], "")

    def test_legacy_log_included(self):
        """Старый batch-лог (mode=solve + sentinel) тоже получает контекст."""
        from ai.admin.request_logs import _batch_log_row_contexts
        log = self._make_log("solve", f"Batch solve run {self.run_id}")
        self.assertIn(log.pk, _batch_log_row_contexts([log]))

    def test_plain_log_ignored(self):
        from ai.admin.request_logs import _batch_log_row_contexts
        plain = self._make_log("chat", "hello")
        self.assertEqual(_batch_log_row_contexts([plain]), {})

    def test_missing_run_skipped(self):
        """run_id из сообщения отсутствует в БД → контекста нет."""
        from ai.admin.request_logs import _batch_log_row_contexts
        log = self._make_log("batch_solve", f"Batch solve run {'d' * 32}")
        self.assertEqual(_batch_log_row_contexts([log]), {})

    def test_finish_meta_completed_run(self):
        """Завершённый прогон → run_finished_at (МСК) и run_duration_display."""
        from datetime import timedelta

        from ai.admin.request_logs import _batch_log_row_contexts
        from ai.core.constants import MOSCOW_TZ
        from ai.models import AIModelTestRun
        finished = timezone.localtime(timezone.now(), MOSCOW_TZ).replace(microsecond=0)
        AIModelTestRun.objects.filter(pk=self.test_run.pk).update(
            started_at=finished - timedelta(seconds=45), finished_at=finished,
        )
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        self.assertEqual(c["run_finished_at"], finished.strftime("%d.%m.%Y %H:%M:%S"))
        self.assertEqual(c["run_duration_display"], "45 с")

    def test_finish_meta_running_run_absent(self):
        """Незавершённый (running) прогон → пустые строки (шаблон — «—»)."""
        from ai.admin.request_logs import _batch_log_row_contexts
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(pk=self.test_run.pk).update(finished_at=None)
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        self.assertEqual(c["run_finished_at"], "")
        self.assertEqual(c["run_duration_display"], "")

    def test_tasks_all_with_marks(self):
        """Полный список задач (2026-10): решённые + нерешённые с пометками
        по моделям и dl_url; счётчики solved/unsolved."""
        from ai.models import AIModelTestResult
        from ai.admin.request_logs import _batch_log_row_contexts
        AIModelTestResult.objects.create(
            run=self.test_run, task=self.t2,
            model_key="FakeModel2", model_title="FakeModel2",
            status="ok", verdict="failed",
            duration_seconds=1.0, tokens=10,
            short_response="r", raw_response="raw", code="code",
            dl_comment="c", dl_queue_id=1,
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
        )
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        tasks_all = c["tasks_all"]
        self.assertEqual([t["node_id"] for t in tasks_all], [5001, 5002])
        by_node = {t["node_id"]: t for t in tasks_all}
        self.assertTrue(by_node[5001]["solved"])
        self.assertEqual(by_node[5001]["solved_models"], ["FakeModel"])
        self.assertEqual(by_node[5001]["total_models"], ["FakeModel"])
        # Вторая модель на t2 пыталась (failed) — в total_models есть.
        self.assertFalse(by_node[5002]["solved"])
        self.assertEqual(by_node[5002]["total_models"], ["FakeModel", "FakeModel2"])
        self.assertEqual(by_node[5002]["solved_models"], [])
        self.assertEqual(c["tasks_total"], 2)
        self.assertEqual(c["tasks_solved_count"], 1)
        self.assertEqual(c["tasks_unsolved_count"], 1)
        self.assertIn("task.jsp?nid=5001", by_node[5001]["dl_url"])
        self.assertIn("cid=1450", by_node[5001]["dl_url"])

    def test_tasks_all_empty_run_prompts_absent(self):
        """Без промптов у пар → пустой список prompts (шаблон покажет «—»)."""
        from ai.admin.request_logs import _batch_log_row_contexts
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        self.assertEqual(c["tasks_total"], 2)
        self.assertEqual(c["tasks_solved_count"], 1)
        self.assertEqual(c["prompts"], [])

    def test_prompts_distinct_ordered(self):
        """Фактически использованные промпты: distinct по prompt_id,
        insertion-порядок; дубли (две пары с одним промптом) не задваиваются."""
        from ai.models import AIModelTestResult
        from ai.admin.request_logs import _batch_log_row_contexts
        p1 = Prompt.objects.create(prompt_name_ru="Учитель", prompt_text_ru="t")
        p2 = Prompt.objects.create(prompt_name_ru="Наставник", prompt_text_ru="t")
        AIModelTestResult.objects.filter(run=self.test_run, task=self.t1).update(
            prompt_id=p1.id, prompt_name="Учитель",
        )
        AIModelTestResult.objects.filter(run=self.test_run, task=self.t2).update(
            prompt_id=p2.id, prompt_name="Наставник",
        )
        # Дубль: та же пара перезапущена — update_or_create перезаписал бы
        # снимок; эмулируем второй строкой с тем же prompt (легаси-NULL не
        # проходит фильтр).
        AIModelTestResult.objects.create(
            run=self.test_run, task=self.t2,
            model_key="FakeModel3", model_title="FakeModel3",
            status="ok", verdict="failed",
            duration_seconds=1.0, tokens=10,
            short_response="r", raw_response="raw", code="code",
            dl_comment="c", dl_queue_id=1,
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
            prompt_id=p2.id, prompt_name="Наставник",
        )
        log = self._make_log("batch_solve", f"Batch solve run {self.run_id}")
        c = _batch_log_row_contexts([log])[log.pk]
        prompts = c["prompts"]
        self.assertEqual(
            sorted((p["id"], p["name"]) for p in prompts),
            [(p1.id, "Учитель"), (p2.id, "Наставник")],
        )

class BatchLogDetailTemplateTests(TestCase):
    """Детальная страница batch-solve записи журнала показывает ТОЛЬКУ
    таблицу результатов — ту же, что на /arm/solve/ после прогона (общий
    partial _ai_batch_results.html): без метаданных и блоков «текст
    запроса/ответа». Обычные записи сохраняют прежний расширенный
    layout."""

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="bd_admin", password="x", email="bd@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        task = Task.objects.create(
            node_id=7101, task_id=7201, name="BD", statement="s",
            topic=self.topic, programming_language=self.lang,
            file_extension=".pas",
        )
        self.run_id = "c" * 32
        test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        AIModelTestResult.objects.create(
            run=test_run, task=task,
            model_key="FakeModel", model_title="FakeModel",
            status="ok", verdict="solved",
            duration_seconds=2.0, tokens=7,
            short_response="ok", raw_response="raw", code="code",
            dl_comment="c", dl_queue_id=1,
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
        )
        self.batch_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.plain_log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="обычный запрос", response_text="обычный ответ",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def _detail(self, log):
        from ai.admin.request_logs import admin_request_log_detail_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{log.id}/")
        request.user = self.superuser
        request.session = {}
        response = admin_request_log_detail_view(request, log.id)
        self.assertEqual(response.status_code, 200)
        return response.render().content.decode()

    def _batch_detail_js(self):
        """JS детальной страницы журнала — вынесен в static."""
        from pathlib import Path
        return (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "request_logs_detail" / "index.js"
        ).read_text(encoding="utf-8")

    def test_batch_detail_shows_only_results_table(self):
        html = self._detail(self.batch_log)
        # Скрипт развёртки вынесен в static (шаблон — только контейнер),
        # поэтому маркер ищем в файле, а не в отрендеренном HTML.
        self.assertIn("ArmBatchResults.init", self._batch_detail_js())
        self.assertIn("результаты прогона", html)
        # Метаданные и тексты запроса/ответа НЕ показываем.
        self.assertNotIn("Кто отправлял", html)
        self.assertNotIn("Текст, который отправил пользователь", html)
        self.assertNotIn("Текст, который ответила модель", html)

    def test_batch_detail_rerun_left_of_xlsx_same_style(self):
        """«Повторить прогон» вставляется скриптом карточки слева от кнопки
        «Скачать результаты (XLSX)» (тот же стиль .arm-button), «Назад к
        логам» — отдельной строкой ссылок, не в стиле .default."""
        html = self._detail(self.batch_log)
        js = self._batch_detail_js()
        self.assertIn('id="resend-btn" class="arm-button"', html)
        self.assertIn("group.className = 'arm-head-actions'", js)
        self.assertIn("group.appendChild(built.downloadBtn)", js)
        # Обе кнопки группы нормализованы до одного размера (button vs a) —
        # правило живёт в вынесенном CSS карточки.
        from pathlib import Path
        css = (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "batch_results" / "index.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".arm-head-actions .arm-button {", css)
        self.assertNotIn('id="resend-btn" class="default"', html)
        self.assertIn("← Назад к логам", html)

    def test_plain_detail_keeps_full_layout(self):
        html = self._detail(self.plain_log)
        self.assertIn("Текст, который отправил пользователь", html)
        self.assertIn("Текст, который ответила модель", html)
        self.assertIn("Кто отправлял", html)
        self.assertNotIn("ArmBatchResults.init", html)

class ArmLightSnapshotTests(TestCase):
    """Лёгкие снапшоты batch-прогона (lazy_body): страница /arm/solve/ и поллинг
    не таскают raw_response/code/short_response/dl_comment/dl_error (большой
    прогон — десятки МБ текста); тело подтягивается через
    /arm/solve/result/<id>/body/. Полный снапшот (XLSX) не тронут."""

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="light_admin", password="x", email="a@t.com",
        )
        self.normal_user = get_user_model().objects.create_user(username="light_user", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=6101, task_id=7101, name="Задача А", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "f" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        self.result = AIModelTestResult.objects.create(
            run=self.test_run, task=self.t1,
            model_key="M1", model_title="Model One",
            status="ok", verdict="solved",
            duration_seconds=1.5, tokens=42,
            short_response="краткий", raw_response="полный ответ",
            code="begin end.", dl_comment="Все тесты успешно пройдены",
            dl_error="", dl_queue_id=7,
            file_extension_snapshot="", topic_name_snapshot="Линейные",
            prog_lang_snapshot="Pascal",
        )

    def test_db_light_results_exclude_heavy_body(self):
        """light=True: без тяжёлого тела, с флагом lazy_body и метаданными;
        расширение fallback-ится из задачи при пустом снимке."""
        from ai.runners.arm_runner import _batch_results_from_db
        self.result.file_extension_snapshot = ""
        self.result.save(update_fields=["file_extension_snapshot"])

        light = _batch_results_from_db(self.test_run, light=True)
        self.assertEqual(len(light), 1)
        item = light[0]
        self.assertTrue(item["lazy_body"])
        for key in ("raw_response", "code", "short_response", "dl_comment", "dl_error"):
            self.assertNotIn(key, item)
        self.assertFalse(item["truncated"])
        self.assertEqual(item["result_id"], self.result.id)
        self.assertEqual(item["task_node_id"], 6101)
        self.assertEqual(item["task_name"], "Задача А")
        self.assertEqual(item["verdict"], "solved")
        self.assertEqual(item["file_extension"], ".pas")  # fallback из Task
        self.assertEqual(item["dl_queue_id"], 7)

        # Полный вариант по-прежнему тянет тело (XLSX-экспорт).
        full = _batch_results_from_db(self.test_run)
        self.assertEqual(full[0]["raw_response"], "полный ответ")
        self.assertEqual(full[0]["code"], "begin end.")
        self.assertNotIn("lazy_body", full[0])

    def test_snapshot_from_db_light_vs_full(self):
        """get_arm_run_snapshot(light_results=True) из БД: результаты лёгкие,
        отчёт построен; полный вариант содержит raw_response."""
        from ai.runners.arm_runner import get_arm_run_snapshot

        light = get_arm_run_snapshot(self.run_id, light_results=True)
        self.assertEqual(light["run_type"], "batch")
        self.assertEqual(light["results"][0]["lazy_body"], True)
        self.assertNotIn("raw_response", light["results"][0])
        self.assertEqual(light["report"]["total_pairs"], 1)
        self.assertEqual(light["report"]["solved"], 1)

        full = get_arm_run_snapshot(self.run_id)
        self.assertEqual(full["results"][0]["raw_response"], "полный ответ")
        self.assertNotIn("lazy_body", full["results"][0])

    def test_live_job_light_snapshot_no_deepcopy_and_no_mutation(self):
        """Живой job: light-снапшот не содержит тело и НЕ мутирует сам job;
        полный снапшот (deepcopy) по-прежнему с телом."""
        from ai.runners import arm_runner
        job = {
            "run_id": self.run_id, "run_type": "batch", "status": "running",
            "user_id": self.superuser.id, "error_message": "",
            "total_pairs": 1, "completed_pairs": 1,
            "results": [{
                "result_id": self.result.id, "task_node_id": 6101,
                "task_name": "Задача А", "model_key": "M1",
                "model_title": "Model One", "duration": 1.0, "tokens": 5,
                "short_response": "краткий", "status": "ok",
                "verdict": "solved", "raw_response": "полный ответ",
                "code": "begin end.", "dl_comment": "ок", "dl_error": "",
                "dl_queue_id": 3, "file_extension": ".pas",
                "topic_name": "Линейные", "prog_lang_name": "Pascal",
            }],
            "report": None, "run_params": {"node_ids": [6101]},
            "created_at_ts": 1.0, "updated_at_ts": 1.0,
        }
        arm_runner._jobs[self.run_id] = job
        try:
            light = arm_runner.get_arm_run_snapshot(self.run_id, light_results=True)
            self.assertNotIn("raw_response", light["results"][0])
            self.assertTrue(light["results"][0]["lazy_body"])
            self.assertEqual(light["run_params"], {"node_ids": [6101]})
            # job не пострадал: тело на месте, флаг не добавлен.
            self.assertEqual(job["results"][0]["raw_response"], "полный ответ")
            self.assertNotIn("lazy_body", job["results"][0])

            full = arm_runner.get_arm_run_snapshot(self.run_id)
            self.assertEqual(full["results"][0]["raw_response"], "полный ответ")
        finally:
            arm_runner._jobs.pop(self.run_id, None)

    def test_result_body_endpoint(self):
        """body-эндпоинт: raw_response/code/dl_comment записи; 404 неизвестного
        id; нет доступа — 403; POST не разрешён."""
        from ai.admin.arm import admin_arm_solve_result_body_view

        request = self.factory.get(f"/ai/admin/arm/solve/result/{self.result.id}/body/")
        request.user = self.superuser
        response = admin_arm_solve_result_body_view(request, self.result.id)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["result"]["raw_response"], "полный ответ")
        self.assertEqual(data["result"]["code"], "begin end.")
        self.assertEqual(data["result"]["dl_comment"], "Все тесты успешно пройдены")
        self.assertEqual(data["result"]["short_response"], "краткий")

        request = self.factory.get(f"/ai/admin/arm/solve/result/{self.result.id}/body/")
        request.user = self.normal_user
        response = admin_arm_solve_result_body_view(request, self.result.id)
        self.assertEqual(response.status_code, 403)

        request = self.factory.post(f"/ai/admin/arm/solve/result/{self.result.id}/body/")
        request.user = self.superuser
        response = admin_arm_solve_result_body_view(request, self.result.id)
        self.assertEqual(response.status_code, 405)

        request = self.factory.get("/ai/admin/arm/solve/result/999999/body/")
        request.user = self.superuser
        with self.assertRaises(Http404):
            admin_arm_solve_result_body_view(request, 999999)

    def test_result_body_endpoint_fetches_missing_test_data(self):
        """В строке нет данных проваленного теста (прогон сделан до фичи) —
        body-эндпоинт забирает их из DL и КЕШИРУЕТ в строке."""
        from ai.admin.arm import admin_arm_solve_result_body_view

        self.result.verdict = "failed"
        self.result.failure_reason = "wrong_answer"
        self.result.dl_comment = "не пройден 2-й тест (неверный ответ)"
        self.result.dl_queue_id = 77
        self.result.dl_test_data = None
        self.result.save(update_fields=[
            "verdict", "failure_reason", "dl_comment", "dl_queue_id", "dl_test_data",
        ])

        fetched = [{
            "test_number": 2, "input": "1 2\n", "expected_output": "3\n",
            "input_truncated": False, "expected_truncated": False,
        }]
        request = self.factory.get(f"/ai/admin/arm/solve/result/{self.result.id}/body/")
        request.user = self.superuser
        request.session = {}
        request.COOKIES = {}
        with patch("ai.admin.arm._resolve_session_id", return_value="DLSID"), \
                patch("ai.admin.arm.fetch_failed_test_data", return_value=fetched) as fetch:
            response = admin_arm_solve_result_body_view(request, self.result.id)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)["result"]
        self.assertEqual(data["dl_test_data"][0]["input"], "1 2\n")
        self.assertEqual(data["dl_test_number"], 2)
        fetch.assert_called_once()
        # Данные закэшированы в строке — второй раз в DL не ходим.
        self.result.refresh_from_db()
        self.assertEqual(json.loads(self.result.dl_test_data)[0]["test_number"], 2)

    def test_result_body_endpoint_chunked(self):
        """Чанковая загрузка raw_response: окно offset/length, метаданные
        raw_total/raw_offset/raw_has_more/raw_next, флаг truncated.
        Без length — полный ответ (обратная совместимость)."""
        from ai.admin.arm import admin_arm_solve_result_body_view, _BODY_RAW_CHUNK_MAX

        self.result.raw_response = "полный ответ"  # 11 символов
        self.result.truncated = True
        self.result.save(update_fields=["raw_response", "truncated"])

        request = self.factory.get(
            f"/ai/admin/arm/solve/result/{self.result.id}/body/?offset=0&length=6"
        )
        request.user = self.superuser
        data = json.loads(admin_arm_solve_result_body_view(request, self.result.id).content)["result"]
        self.assertEqual(data["raw_response"], "полный")
        self.assertEqual(data["raw_offset"], 0)
        self.assertEqual(data["raw_next"], 6)
        self.assertTrue(data["raw_has_more"])
        self.assertEqual(data["raw_total"], 12)
        self.assertTrue(data["truncated"])

        request = self.factory.get(
            f"/ai/admin/arm/solve/result/{self.result.id}/body/?offset=6&length=6"
        )
        request.user = self.superuser
        data = json.loads(admin_arm_solve_result_body_view(request, self.result.id).content)["result"]
        self.assertEqual(data["raw_response"], " ответ")
        self.assertEqual(data["raw_offset"], 6)
        self.assertFalse(data["raw_has_more"])
        self.assertIsNone(data["raw_next"])

        # Остаток за пределами длины — пустое окно, ответ не падает.
        request = self.factory.get(
            f"/ai/admin/arm/solve/result/{self.result.id}/body/?offset=100&length=6"
        )
        request.user = self.superuser
        data = json.loads(admin_arm_solve_result_body_view(request, self.result.id).content)["result"]
        self.assertEqual(data["raw_response"], "")
        self.assertFalse(data["raw_has_more"])

        # Жёсткий потолок окна: length выше _BODY_RAW_CHUNK_MAX срезается.
        self.result.raw_response = "x" * (_BODY_RAW_CHUNK_MAX + 1)
        self.result.save(update_fields=["raw_response"])
        request = self.factory.get(
            f"/ai/admin/arm/solve/result/{self.result.id}/body/?offset=0&length={_BODY_RAW_CHUNK_MAX * 10}"
        )
        request.user = self.superuser
        data = json.loads(admin_arm_solve_result_body_view(request, self.result.id).content)["result"]
        self.assertEqual(len(data["raw_response"]), _BODY_RAW_CHUNK_MAX)
        self.assertTrue(data["raw_has_more"])
        # Мусорные параметры — целый режим без окна.
        request = self.factory.get(
            f"/ai/admin/arm/solve/result/{self.result.id}/body/?offset=abc&length=-5"
        )
        request.user = self.superuser
        data = json.loads(admin_arm_solve_result_body_view(request, self.result.id).content)["result"]
        self.assertEqual(len(data["raw_response"]), _BODY_RAW_CHUNK_MAX + 1)
        self.assertFalse(data["raw_has_more"])

    def test_status_view_returns_light_results(self):
        """Поллинг статуса /arm/solve/status/ отдаёт лёгкие результаты."""
        from ai.admin.arm import admin_arm_solve_status_view
        request = self.factory.get(f"/ai/admin/arm/solve/status/?run_id={self.run_id}")
        request.user = self.superuser
        response = admin_arm_solve_status_view(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        item = data["run"]["results"][0]
        self.assertTrue(item["lazy_body"])
        self.assertNotIn("raw_response", item)

    def test_batch_log_detail_snapshot_is_light(self):
        """Деталь журнала (_build_batch_log_snapshot): результаты лёгкие,
        node_ids/file_extension по-прежнему вычисляются."""
        from ai.models import AIRequestLog
        from ai.admin.request_logs import _build_batch_log_snapshot
        log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        snapshot = _build_batch_log_snapshot(log)
        self.assertIsNotNone(snapshot)
        self.assertTrue(snapshot["results"][0]["lazy_body"])
        self.assertNotIn("raw_response", snapshot["results"][0])
        self.assertEqual(snapshot["node_ids"], [6101])
        self.assertEqual(snapshot["file_extension"], ".pas")
        self.assertEqual(snapshot["report"]["solved"], 1)

    def test_batch_log_detail_snapshot_running_run(self):
        """Деталь журнала для ЕЩЁ ИДУЩЕГО прогона: snapshot строится
        (раньше здесь падал NameError: time не импортирован в logs.py)."""
        from ai.models import AIModelTestRun, AIRequestLog
        from ai.admin.request_logs import _build_batch_log_snapshot
        self.test_run.status = AIModelTestRun.STATUS_RUNNING
        self.test_run.save(update_fields=["status"])
        log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        snapshot = _build_batch_log_snapshot(log)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["run_status"], "running")
        self.assertIn("run_meta", snapshot["report"])

class BatchResultsFreshFirstTests(TestCase):
    """Свежие пары — сверху (ТЗ: «в логах пакетного решения свежие задачи
    добавлять наверх, а не вниз»).

    Свежесть пары — время последнего обновления её строки
    (``AIModelTestResult.updated_at``): повтор пары перезаписывает строку,
    и перезапущенная пара поднимается наверх.
    """

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.task = Task.objects.create(node_id=6201, name="Задача", statement="x")
        self.run = AIModelTestRun.objects.create(
            run_id="e" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
        )
        self.old = AIModelTestResult.objects.create(
            run=self.run, task=self.task, model_key="M1", model_title="M1",
            status="ok", verdict="solved", updated_at=timezone.now() - timezone.timedelta(hours=2),
        )
        self.fresh = AIModelTestResult.objects.create(
            run=self.run, task=self.task, model_key="M2", model_title="M2",
            status="ok", verdict="solved", updated_at=timezone.now() - timezone.timedelta(minutes=1),
        )

    def test_db_results_are_fresh_first(self):
        """Выборка из БД: свежая пара выше старой (order_by -updated_at)."""
        from ai.runners.arm_runner import _batch_results_from_db
        rows = _batch_results_from_db(self.run, light=True)
        self.assertEqual([r["result_id"] for r in rows], [self.fresh.id, self.old.id])
        # Свежесть отдаётся и в снапшоте (epoch-секунды).
        self.assertGreater(rows[0]["updated_ts"], rows[1]["updated_ts"])

    def test_helper_orders_by_freshness_then_id(self):
        """_sort_results_fresh_first: по времени, при равенстве — по id."""
        from ai.runners.arm_runner import _sort_results_fresh_first
        items = [
            {"result_id": 1, "updated_ts": 100.0},
            {"result_id": 3, "updated_ts": 200.0},
            {"result_id": 2, "updated_ts": 200.0},
            {"result_id": 4},
        ]
        ordered = [i["result_id"] for i in _sort_results_fresh_first(items)]
        self.assertEqual(ordered, [3, 2, 1, 4])

    def test_snapshot_from_db_is_fresh_first(self):
        from ai.runners.arm_runner import get_arm_run_snapshot
        snapshot = get_arm_run_snapshot(self.run.run_id, light_results=True)
        self.assertEqual(
            [r["result_id"] for r in snapshot["results"]],
            [self.fresh.id, self.old.id],
        )

class BatchTopicLabelTests(TestCase):
    """Темы в отчёте пакетного решения — настоящие (ТЗ: «неправильно взяты
    темы»): локальная тема по ID, иначе ПАПКА DL из пути задачи, а не имя
    задачи."""

    def test_label_prefers_topic_then_folder(self):
        from ai.runners.arm_runner import _topic_bucket_label
        self.assertEqual(
            _topic_bucket_label({"topic_name": "Циклы", "topic_id": 3}),
            "Циклы",
        )
        # Темы нет — подписью служит папка DL (путь: «Курс\\Папка\\Задача»).
        self.assertEqual(
            _topic_bucket_label({
                "topic_name": "", "topic_id": None,
                "tree_path": "Программирование [Ассемблер i8086, C-MPA]\\Одномерные массивы\\Сумма цифр числа",
                "task_name": "Сумма цифр числа",
            }),
            "Одномерные массивы",
        )
        # Ни темы, ни пути — честная подпись по задаче.
        self.assertEqual(
            _topic_bucket_label({"topic_name": "", "topic_id": None, "task_name": "Задача 1"}),
            "Задача 1",
        )

    def test_errors_grouped_by_topic_id_then_folder(self):
        """Ошибки по темам: одинаковые названия у разных языков не сливаются;
        пары без темы группируются по папке DL."""
        from ai.runners.arm_runner import _build_batch_report
        results = [
            {"model_key": "A", "model_title": "A", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "failed", "task_node_id": 1, "task_name": "Зад1"},
            {"model_key": "B", "model_title": "B", "topic_id": 2, "topic_name": "Циклы",
             "verdict": "failed", "task_node_id": 2, "task_name": "Зад2"},
            {"model_key": "A", "model_title": "A", "topic_id": None, "topic_name": "",
             "tree_path": "Курс\\Одномерные массивы\\Зад3",
             "verdict": "failed", "task_node_id": 3, "task_name": "Зад3"},
            {"model_key": "A", "model_title": "A", "topic_id": None, "topic_name": "",
             "tree_path": "Курс\\Одномерные массивы\\Зад4",
             "verdict": "failed", "task_node_id": 4, "task_name": "Зад4"},
        ]
        report = _build_batch_report(results)
        errors = report["errors_by_topic"]
        # Три строки: две темы с одинаковым названием (разные ID) + папка DL.
        self.assertEqual(len(errors), 3)
        labels = sorted(e["topic"] for e in errors)
        self.assertEqual(labels, ["Одномерные массивы", "Циклы", "Циклы"])
        folder_row = [e for e in errors if e["topic"] == "Одномерные массивы"][0]
        self.assertEqual(folder_row["count"], 2)

    def test_report_carries_run_topic(self):
        """Тема прогона (запасная для задач без своей) — в отчёте."""
        from ai.runners.arm_runner import _build_batch_report
        report = _build_batch_report(
            [{"model_key": "A", "model_title": "A", "topic_id": 7, "topic_name": "Циклы",
              "verdict": "solved", "task_node_id": 1, "task_name": "Зад1"}],
            run_topic_id=7, run_topic_name="Циклы",
        )
        self.assertEqual(report["run_topic"]["id"], 7)
        self.assertEqual(report["run_topic"]["name"], "Циклы")

    def test_errors_by_topic_carry_failure_reasons(self):
        """Внутри темы видно, ЧЕМ не решено (компиляция / ответ / нет кода)."""
        from ai.runners.arm_runner import _build_batch_report
        results = [
            {"model_key": "A", "model_title": "A", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "failed", "failure_reason": "compile_error",
             "task_node_id": 1, "task_name": "Зад1"},
            {"model_key": "A", "model_title": "A", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "failed", "failure_reason": "compile_error",
             "task_node_id": 2, "task_name": "Зад2"},
            {"model_key": "B", "model_title": "B", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "failed", "failure_reason": "wrong_answer",
             "task_node_id": 3, "task_name": "Зад3"},
            {"model_key": "A", "model_title": "A", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "failed", "failure_reason": "",
             "task_node_id": 4, "task_name": "Зад4"},
            {"model_key": "A", "model_title": "A", "topic_id": 1, "topic_name": "Циклы",
             "verdict": "solved", "task_node_id": 5, "task_name": "Зад5"},
        ]
        report = _build_batch_report(results)
        row = [e for e in report["errors_by_topic"] if e["topic"] == "Циклы"][0]
        self.assertEqual(row["count"], 4)
        reasons = {r["key"]: r["count"] for r in row["reasons"]}
        self.assertEqual(reasons["compile_error"], 2)
        self.assertEqual(reasons["wrong_answer"], 1)
        # Пара без причины — честная «причина не распознана».
        self.assertEqual(reasons["undefined"], 1)
        labels = {r["key"]: r["label"] for r in row["reasons"]}
        self.assertEqual(labels["compile_error"], "Ошибка компиляции")

class ActiveRunsEndpointTests(TestCase):
    """/ai/admin/active-runs/: личное меню «мои процессы» в шапке админки.
    Каждый админ видит только СВОИ прогоны (даже суперпользователь); завершённые
    видны 10 минут (окно уведомления); обновление моделей — глобальная запись,
    видимая каждому админу (sweep общий и без владельца)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="badge_admin", password="x", email="a@t.com",
        )
        self.normal_user = get_user_model().objects.create_user(username="badge_user", password="x")
        self.pd_user = get_user_model().objects.create_user(username="badge_pd", password="x")
        make_prompt_developer(self.pd_user)

    def _make_request(self, user):
        request = self.factory.get("/ai/admin/active-runs/")
        request.user = user
        return request

    def test_user_sees_only_own_runs(self):
        """Свои прогоны всех 4 типов видны, чужие — нет (включая superuser)."""
        from ai.runners import arm_runner
        from ai.services import model_health
        from ai.runners import console_runner as test_console_runner
        from ai.admin.active_runs import admin_active_runs_view
        now_ts = time.time()
        mine = {
            "badge-batch": (arm_runner._jobs, {
                "run_id": "badge-batch", "user_id": self.superuser.id,
                "run_type": "batch", "status": "running",
                "completed_pairs": 1, "total_pairs": 3, "current_task_name": "A",
                "created_at_ts": now_ts, "updated_at_ts": now_ts,
            }),
            "badge-single": (arm_runner._jobs, {
                "run_id": "badge-single", "user_id": self.superuser.id,
                "run_type": "single", "status": "running",
                "completed_models": 0, "total_models": 2,
                "current_model_title": "FakeModel",
                "created_at_ts": now_ts, "updated_at_ts": now_ts,
            }),
            "badge-console": (test_console_runner._jobs, {
                "run_id": "badge-console", "user_id": self.superuser.id,
                "status": "running",
                "completed": 1, "total": 2, "current": "ai.tests",
                "created_at_ts": now_ts, "updated_at_ts": now_ts,
            }),
        }
        foreign = {
            "badge-foreign": (arm_runner._jobs, {
                "run_id": "badge-foreign", "user_id": self.normal_user.id,
                "run_type": "batch", "status": "running",
                "completed_pairs": 0, "total_pairs": 5, "current_task_name": "X",
                "created_at_ts": now_ts, "updated_at_ts": now_ts,
            }),
        }
        injected = {**mine, **foreign}
        try:
            for run_id, (jobs_dict, job) in injected.items():
                jobs_dict[run_id] = job
            # Глобальная запись обновления моделей не должна мешать подсчёту
            # «ровно по одному своих типов» — изолируем её состояние.
            with patch.dict(model_health._refresh_progress, {}, clear=True):
                response = admin_active_runs_view(self._make_request(self.superuser))
            data = json.loads(response.content)
            self.assertTrue(data["ok"])
            by_type = {r["run_type"]: r for r in data["runs"]}
            self.assertEqual(
                set(by_type),
                {"batch", "single", "test_console"},
            )
            self.assertEqual(by_type["batch"]["page_url"], "/ai/admin/arm/solve/")
            # У single-прогонов нет своей страницы (старый ARM-скрипт
            # «В чём ошибка» удалён) — ссылка пустая.
            self.assertEqual(by_type["single"]["page_url"], "")
            self.assertEqual(by_type["test_console"]["page_url"], "/ai/admin/test-console/")
            self.assertEqual(by_type["batch"]["completed"], 1)
            self.assertEqual(by_type["batch"]["total"], 3)
            self.assertEqual(by_type["batch"]["current"], "A")
            self.assertEqual(by_type["batch"]["status"], "running")
            # Чужой batch-прогон не «перекрывает» свой: ровно один каждого типа.
            self.assertEqual(len(data["runs"]), 3)
            self.assertTrue(all(r["status"] == "running" for r in data["runs"]))
        finally:
            for run_id, (jobs_dict, _job) in injected.items():
                jobs_dict.pop(run_id, None)

    def test_recently_finished_included_old_excluded(self):
        """Свежий завершённый прогон виден (окно уведомления), старый — нет;
        running виден всегда."""
        from ai.runners import arm_runner
        from ai.admin.active_runs import admin_active_runs_view
        now_ts = time.time()
        injected = {
            "badge-done-fresh": {
                "run_id": "badge-done-fresh", "user_id": self.superuser.id,
                "run_type": "batch", "status": "completed",
                "completed_pairs": 2, "total_pairs": 2, "current_task_name": "",
                "created_at_ts": now_ts, "updated_at_ts": now_ts,
            },
            "badge-done-stale": {
                "run_id": "badge-done-stale", "user_id": self.superuser.id,
                "run_type": "batch", "status": "failed",
                "completed_pairs": 1, "total_pairs": 2, "current_task_name": "",
                "created_at_ts": now_ts - 4000, "updated_at_ts": now_ts - 4000,
            },
            "badge-done-stale-running": {
                "run_id": "badge-done-stale-running", "user_id": self.superuser.id,
                "run_type": "single", "status": "running",
                "completed_models": 0, "total_models": 2, "current_model_title": "M",
                "created_at_ts": now_ts - 4000, "updated_at_ts": now_ts - 4000,
            },
        }
        try:
            for run_id, job in injected.items():
                arm_runner._jobs[run_id] = job
            response = admin_active_runs_view(self._make_request(self.superuser))
            data = json.loads(response.content)
            run_ids = {r["run_id"] for r in data["runs"]}
            self.assertIn("badge-done-fresh", run_ids)
            self.assertNotIn("badge-done-stale", run_ids)
            # Running виден всегда, независимо от свежести.
            self.assertIn("badge-done-stale-running", run_ids)
            statuses = {r["run_id"]: r["status"] for r in data["runs"]}
            self.assertEqual(statuses["badge-done-fresh"], "completed")
        finally:
            for run_id in injected:
                arm_runner._jobs.pop(run_id, None)

    def test_model_refresh_entry_global(self):
        """Обновление моделей — глобальная безличная запись: видна каждому
        админу (включая prompt_developer), с прогрессом N/M; завершённый sweep
        старше окна уведомления не виден; пустое состояние — записи нет."""
        import uuid

        from ai.services import model_health
        from ai.admin.active_runs import admin_active_runs_view
        now_ts = time.time()
        running = {
            "run_id": uuid.uuid4().hex, "status": "running",
            "total": 12, "completed": 3, "current": "Web_DeepSeek",
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        stale_done = dict(running, status="completed", updated_at_ts=now_ts - 4000)
        try:
            # Running sweep виден любому админу, с прогрессом и ссылкой на страницу.
            with patch.dict(model_health._refresh_progress, running, clear=True):
                for user in (self.superuser, self.pd_user):
                    response = admin_active_runs_view(self._make_request(user))
                    data = json.loads(response.content)
                    entries = [r for r in data["runs"] if r["run_type"] == "model_refresh"]
                    self.assertEqual(len(entries), 1, user.username)
                    entry = entries[0]
                    self.assertEqual(entry["run_id"], running["run_id"])
                    self.assertEqual(entry["page_url"], "/ai/admin/arm/models/")
                    self.assertEqual(entry["status"], "running")
                    self.assertEqual(entry["completed"], 3)
                    self.assertEqual(entry["total"], 12)
                    self.assertEqual(entry["current"], "Web_DeepSeek")
            # Завершённый старше 10 минут — не виден.
            with patch.dict(model_health._refresh_progress, stale_done, clear=True):
                response = admin_active_runs_view(self._make_request(self.superuser))
                data = json.loads(response.content)
                self.assertEqual(
                    [r for r in data["runs"] if r["run_type"] == "model_refresh"], []
                )
            # Sweep ещё не было с старта процесса — записи нет.
            with patch.dict(model_health._refresh_progress, {}, clear=True):
                response = admin_active_runs_view(self._make_request(self.superuser))
                data = json.loads(response.content)
                self.assertEqual(
                    [r for r in data["runs"] if r["run_type"] == "model_refresh"], []
                )
        finally:
            model_health._refresh_progress.clear()

    def test_non_admin_forbidden(self):
        from ai.admin.active_runs import admin_active_runs_view
        response = admin_active_runs_view(self._make_request(self.normal_user))
        self.assertEqual(response.status_code, 403)

    def test_prompt_developer_allowed_own_list(self):
        """prompt_developer — полноценный участник: 200 и свой (пустой) список."""
        from ai.admin.active_runs import admin_active_runs_view
        response = admin_active_runs_view(self._make_request(self.pd_user))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["runs"], [])

    def test_batch_entry_carries_run_name(self):
        """Название прогона (2026-10) — в entry «моих процессов»; у прочих
        раннеров поля нет (пусто)"""
        from ai.runners import arm_runner
        from ai.admin.active_runs import admin_active_runs_view
        now_ts = time.time()
        arm_runner._jobs["badge-named"] = {
            "run_id": "badge-named", "user_id": self.superuser.id,
            "run_type": "batch", "status": "running",
            "completed_pairs": 0, "total_pairs": 3, "current_task_name": "A",
            "run_name": "Лаба 3 (2 модели)",
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            response = admin_active_runs_view(self._make_request(self.superuser))
            data = json.loads(response.content)
            entry = next(r for r in data["runs"] if r["run_id"] == "badge-named")
            self.assertEqual(entry["name"], "Лаба 3 (2 модели)")
        finally:
            arm_runner._jobs.pop("badge-named", None)

        # Прогон без run_name → пустая строка (фронт строку не рисует).
        arm_runner._jobs["badge-unnamed"] = {
            "run_id": "badge-unnamed", "user_id": self.superuser.id,
            "run_type": "batch", "status": "running",
            "completed_pairs": 0, "total_pairs": 1, "current_task_name": "A",
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            response = admin_active_runs_view(self._make_request(self.superuser))
            data = json.loads(response.content)
            entry = next(r for r in data["runs"] if r["run_id"] == "badge-unnamed")
            self.assertEqual(entry["name"], "")
        finally:
            arm_runner._jobs.pop("badge-unnamed", None)

class TestConsoleRunnerTests(TestCase):
    """Тестовая консоль: «последний прогон» пользователя (10 минут),
    привязка прогона к user_id, дисковые логи (последние 10, полный
    raw-вывод, path-traversal барьер) и их admin-endpoint'ы."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="tc_admin", password="x", email="a@t.com",
        )
        self.other_superuser = get_user_model().objects.create_superuser(
            username="tc_other", password="x", email="b@t.com",
        )

    def _make_job(self, run_id, user_id, status="running", age_seconds=0.0):
        now_ts = time.time() - age_seconds
        return {
            "run_id": run_id, "user_id": user_id, "status": status,
            "error_message": "",
            "total": 3,
            "completed": 3 if status != "running" else 0,
            "current": "" if status != "running" else "Тесты · test_x",
            "results": [],
            "summary": None if status == "running" else {
                "ran": 3, "seconds": 1.0, "ok": True,
                "failures": 0, "errors": 0, "skipped": 0,
            },
            "log": [],
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }

    def test_get_latest_run_snapshot_own_fresh_and_running(self):
        """Свой свежий завершённый и свой running возвращаются (deepcopy);
        устаревший и чужой — нет."""
        from ai.runners import console_runner as test_console_runner
        injected = {
            "tc-fresh": self._make_job("tc-fresh", self.superuser.id, status="completed"),
            "tc-stale": self._make_job(
                "tc-stale", self.superuser.id, status="completed",
                age_seconds=test_console_runner._LAST_RUN_TTL_SECONDS + 300,
            ),
            "tc-foreign": self._make_job("tc-foreign", self.other_superuser.id, status="completed"),
            "tc-running": self._make_job(
                "tc-running", self.superuser.id, status="running",
                age_seconds=test_console_runner._LAST_RUN_TTL_SECONDS + 300,
            ),
        }
        try:
            for run_id, job in injected.items():
                test_console_runner._jobs[run_id] = job
            fresh = test_console_runner.get_latest_run_snapshot(self.superuser.id)
            # Свежий завершённый — новее running по created_at? running старее:
            # берется fresh; deepcopy, не живой дикт.
            self.assertIn(fresh["run_id"], {"tc-fresh", "tc-running"})
            self.assertIsInstance(fresh["log"], list)
            # Устаревший завершённый не возвращается сам по себе: убираем fresh
            # и running — остаётся только stale/чужой → None.
            test_console_runner._jobs.pop("tc-fresh")
            test_console_runner._jobs.pop("tc-running")
            self.assertIsNone(test_console_runner.get_latest_run_snapshot(self.superuser.id))
            # Running возвращается всегда, независимо от возраста.
            test_console_runner._jobs["tc-running"] = injected["tc-running"]
            latest = test_console_runner.get_latest_run_snapshot(self.superuser.id)
            self.assertEqual(latest["run_id"], "tc-running")
        finally:
            for run_id in list(injected) + ["tc-fresh", "tc-running"]:
                test_console_runner._jobs.pop(run_id, None)

    def test_start_test_run_stores_user_id(self):
        """start_test_run(user_id) записывает user_id в job и list_user_runs."""
        import threading

        from ai.runners import console_runner as test_console_runner
        with patch.object(threading.Thread, "start", lambda self: None):
            run_id, err = test_console_runner.start_test_run(self.superuser.id)
        self.assertEqual(err, "")
        self.assertTrue(run_id)
        try:
            self.assertEqual(
                test_console_runner._jobs[run_id]["user_id"], self.superuser.id,
            )
            runs = test_console_runner.list_user_runs(self.superuser.id)
            self.assertEqual([r["run_id"] for r in runs], [run_id])
            self.assertEqual(runs[0]["run_type"], "test_console")
            self.assertEqual(runs[0]["page_url"], "/ai/admin/test-console/")
            self.assertEqual(runs[0]["status"], "running")
            self.assertEqual(
                test_console_runner.list_user_runs(self.other_superuser.id), [],
            )
        finally:
            test_console_runner._jobs.pop(run_id, None)

    def test_count_test_cases_returns_positive(self):
        """Реальный discovery: total известен до прогона (для % и бара)."""
        from ai.runners.console_runner import _count_test_cases
        self.assertGreater(_count_test_cases(), 0)

    def test_count_test_cases_falls_back_to_zero(self):
        """Ошибка discovery → 0 (фронт рисует indeterminate-бар, не падает)."""
        from ai.runners import console_runner as test_console_runner
        with patch("django.test.runner.DiscoverRunner", side_effect=RuntimeError("boom")):
            self.assertEqual(test_console_runner._count_test_cases(), 0)

    def test_run_worker_pre_counts_total(self):
        """Worker считает total до запуска сабпроцесса и кладёт его в job —
        отсюда фронт берёт % для бара (меню + сама страница консоли)."""
        import io
        import threading as threading_mod

        from ai.runners import console_runner as test_console_runner

        class _FakeProc:
            stdout = io.StringIO("")
            returncode = 0

            def wait(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(threading_mod.Thread, "start", lambda self: self.run()), \
                    patch("ai.runners.console_runner.subprocess.Popen", return_value=_FakeProc()) as mock_popen, \
                    patch.object(test_console_runner, "_count_test_cases", return_value=17), \
                    patch.object(test_console_runner, "_log_dir", return_value=Path(tmp)):
                run_id, err = test_console_runner.start_test_run(self.superuser.id)
        self.assertEqual(err, "")
        self.assertTrue(run_id)
        self.assertTrue(mock_popen.called)
        try:
            self.assertEqual(test_console_runner._jobs[run_id]["total"], 17)
            entry = test_console_runner.list_user_runs(self.superuser.id)[0]
            self.assertEqual(entry["total"], 17)
        finally:
            test_console_runner._jobs.pop(run_id, None)

    def test_log_filename_regex_blocks_traversal(self):
        """_LOG_FILENAME_RE — барьер path-traversal: только канонические имена."""
        from ai.runners.console_runner import _LOG_FILENAME_RE
        self.assertTrue(_LOG_FILENAME_RE.match("test_console_20260901_120000_ab12cd34.log"))
        self.assertFalse(_LOG_FILENAME_RE.match("../settings.py.log"))
        self.assertFalse(_LOG_FILENAME_RE.match("sub/dir.log"))
        self.assertFalse(_LOG_FILENAME_RE.match("test_console_20260901_120000_ZZZZZZZZ.log"))
        self.assertFalse(_LOG_FILENAME_RE.match(""))
        self.assertFalse(_LOG_FILENAME_RE.match("test_console_20260901_120000_ab12cd34.txt"))

    def test_rotate_logs_keeps_last_10(self):
        """Ротация держит только последние _MAX_LOG_FILES логов (новейшие)."""
        from ai.runners import console_runner as runner
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(12):
                name = f"test_console_20260901_{i:06d}_ab12cd34.log"
                (Path(tmp) / name).write_text("x", encoding="utf-8")
            (Path(tmp) / "unrelated.log").write_text("x", encoding="utf-8")
            runner._rotate_logs(Path(tmp))
            remaining = sorted(p.name for p in Path(tmp).iterdir())
            # Посторонние файлы ротация не трогает.
            self.assertIn("unrelated.log", remaining)
            log_names = [n for n in remaining if n != "unrelated.log"]
            self.assertEqual(len(log_names), runner._MAX_LOG_FILES)
            # Удалены самые старые (минимальные timestamp-ы).
            self.assertNotIn("test_console_20260901_000000_ab12cd34.log", log_names)
            self.assertNotIn("test_console_20260901_000001_ab12cd34.log", log_names)
            self.assertIn("test_console_20260901_000011_ab12cd34.log", log_names)

    def test_list_disk_logs_metadata(self):
        """Заголовок/футер парсятся: статус+summary; без футера — interrupted."""
        from ai.runners import console_runner as runner
        run_id = "ab12cd34" + "ef" * 12
        with tempfile.TemporaryDirectory() as tmp:
            stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime(time.time()))
            full = Path(tmp) / f"test_console_{stamp}_{run_id[:8]}.log"
            full.write_text(
                runner._format_log_header(run_id, time.time(), 7) + "\n"
                "test_x (ai.tests.X) ... ok\n"
                + runner._format_log_footer("completed", {
                    "ran": 1, "seconds": 2.5, "ok": True,
                    "failures": 0, "errors": 0, "skipped": 0,
                }) + "\n",
                encoding="utf-8",
            )
            interrupted = Path(tmp) / "test_console_20260901_100000_0000ff00.log"
            interrupted.write_text(
                runner._format_log_header("0000ff00" + "aa" * 12, time.time(), 7) + "\n"
                "test_y (ai.tests.Y) ... ",
                encoding="utf-8",
            )
            # Дубликат с run_id running-джобы → статус running.
            (Path(tmp) / "test_console_20260901_110000_11aa22bb.log").write_text(
                runner._format_log_header("11aa22bb" + "cc" * 12, time.time(), 7) + "\n",
                encoding="utf-8",
            )
            try:
                runner._jobs["running-11aa22bb"] = {
                    "run_id": "11aa22bb" + "cc" * 12,
                    "user_id": self.superuser.id,
                    "status": "running",
                }
                entries = runner.list_disk_logs(Path(tmp))
                by_status = {e["status"] for e in entries}
                self.assertIn("completed", by_status)
                self.assertIn("interrupted", by_status)
                self.assertIn("running", by_status)
                done = next(e for e in entries if e["status"] == "completed")
                self.assertEqual(done["run_id"], run_id)
                self.assertTrue(done["summary"]["ok"])
                self.assertEqual(done["summary"]["ran"], 1)
                self.assertEqual(done["summary"]["seconds"], 2.5)
                self.assertTrue(done["filename"].endswith(".log"))
                # Новые первыми: файл с текущим timestamp позже 100000.
                names = [e["filename"] for e in entries]
                self.assertEqual(names, sorted(names, reverse=True))
                # Чтение по имени работает, traversal отклоняется.
                text = runner.read_disk_log(done["filename"], Path(tmp))
                self.assertIn("=== RUN", text)
                self.assertIsNone(runner.read_disk_log("../settings.py", Path(tmp)))
                self.assertIsNone(runner.read_disk_log("nope.log", Path(tmp)))
            finally:
                runner._jobs.pop("running-11aa22bb", None)

    def test_admin_test_console_view_preloads_last_run(self):
        """Без ?run_id= страница подгружает последний свой свежий прогон;
        устаревший/чужой — пусто."""
        from ai.runners import console_runner as test_console_runner
        from ai.admin.test_console import admin_test_console_view
        injected = {
            "tc-view-fresh": self._make_job(
                "tc-view-fresh", self.superuser.id, status="completed",
            ),
        }
        try:
            for run_id, job in injected.items():
                test_console_runner._jobs[run_id] = job
            request = self.factory.get("/ai/admin/test-console/")
            request.user = self.superuser
            request.session = {}
            response = admin_test_console_view(request)
            self.assertEqual(response.context_data["active_run_snapshot"]["run_id"], "tc-view-fresh")
            self.assertEqual(response.context_data["active_run_id"], "tc-view-fresh")
            # Другой пользователь не видит чужой последний прогон.
            request2 = self.factory.get("/ai/admin/test-console/")
            request2.user = self.other_superuser
            request2.session = {}
            response2 = admin_test_console_view(request2)
            self.assertEqual(response2.context_data["active_run_snapshot"], {})
        finally:
            for run_id in injected:
                test_console_runner._jobs.pop(run_id, None)

    def test_console_log_endpoints(self):
        """logs/: список для superuser, 403 для остальных; logs/view/:
        JSON-контент, ?download=1 → text/plain attachment, traversal → 404."""
        from ai.runners import console_runner as runner
        from ai.admin.test_console import (
            admin_test_console_log_view,
            admin_test_console_logs_view,
        )
        filename = "test_console_20260901_120000_ab12cd34.log"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / filename).write_text(
                "=== RUN ... ===\nok\n", encoding="utf-8",
            )
            with patch("ai.runners.console_runner._log_dir", return_value=Path(tmp)):
                super_request = self.factory.get("/ai/admin/test-console/logs/")
                super_request.user = self.superuser
                response = admin_test_console_logs_view(super_request)
                self.assertEqual(response.status_code, 200)
                data = json.loads(response.content)
                self.assertTrue(data["ok"])
                self.assertEqual(data["logs"][0]["filename"], filename)

                # other_superuser — тоже superuser (консоль только для них):
                # запрет проверяем обычным пользователем.
                normal_request = self.factory.get("/ai/admin/test-console/logs/")
                normal_user = get_user_model().objects.create_user(
                    username="tc_plain", password="x",
                )
                normal_request.user = normal_user
                self.assertEqual(admin_test_console_logs_view(normal_request).status_code, 403)

                view_request = self.factory.get(
                    "/ai/admin/test-console/logs/view/", {"filename": filename},
                )
                view_request.user = self.superuser
                view_response = admin_test_console_log_view(view_request)
                self.assertEqual(view_response.status_code, 200)
                view_data = json.loads(view_response.content)
                self.assertTrue(view_data["ok"])
                self.assertIn("=== RUN", view_data["content"])

                download_request = self.factory.get(
                    "/ai/admin/test-console/logs/view/",
                    {"filename": filename, "download": "1"},
                )
                download_request.user = self.superuser
                download_response = admin_test_console_log_view(download_request)
                self.assertEqual(download_response.status_code, 200)
                self.assertEqual(
                    download_response["Content-Type"], "text/plain; charset=utf-8",
                )
                self.assertIn(
                    f'attachment; filename="{filename}"',
                    download_response["Content-Disposition"],
                )

                traversal_request = self.factory.get(
                    "/ai/admin/test-console/logs/view/",
                    {"filename": "../settings.py"},
                )
                traversal_request.user = self.superuser
                traversal_response = admin_test_console_log_view(traversal_request)
                self.assertEqual(traversal_response.status_code, 404)

class ArmPromptBindingTests(TestCase):
    """Инструмент «Промпты по умолчанию» (ArmPromptBinding): unique
    (язык, тема, вид ARM), суперюзер-гейт страницы, save/delete через AJAX,
    привязки обоих режимов отдаются в контекст /arm/solve/ для
    JS авто-подстановки (новый ARM-скрипт «В чём ошибка» переиспользует)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="pd_admin", password="x", email="a@t.com",
        )
        self.staff = get_user_model().objects.create_user(
            username="pd_staff", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.other_lang = ProgrammingLanguage.objects.create(language_name="Python")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        self.other_topic = Topic.objects.create(
            topic_name_ru="Файлы", programming_language=self.other_lang,
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Массивы базовый", prompt_text_ru="Текст",
            topic=self.topic, owner=self.superuser,
        )

    def _binding(self, mode=ArmPromptBinding.MODE_SOLVE, **overrides):
        defaults = {
            "programming_language": self.lang,
            "topic": self.topic,
            "mode": mode,
            "prompt": self.prompt,
        }
        defaults.update(overrides)
        return ArmPromptBinding.objects.create(**defaults)

    def test_unique_language_topic_mode(self):
        # atomic-обёртка обязательна: IntegrityError ломает транзакцию TestCase
        # (validate_no_broken_transaction), savepoint-откат её восстанавливает.
        from django.db import IntegrityError, transaction
        self._binding()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ArmPromptBinding.objects.create(
                    programming_language=self.lang, topic=self.topic,
                    mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
                )
        # Тот же вид — другая тема, та же тройка с другим видом — ок.
        self._binding(topic=self.other_topic)
        self._binding(mode=ArmPromptBinding.MODE_FIND_ERROR)

    def test_unique_language_level_binding(self):
        """«На весь язык» (topic=NULL) — одна на (язык, вид): частичный
        UNIQUE-констрейнт ловит дубликаты NULL-темы (обычный UNIQUE в
        Postgres NULLs не сравнивает)."""
        from django.db import IntegrityError, transaction
        self._binding(topic=None)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ArmPromptBinding.objects.create(
                    programming_language=self.lang, topic=None,
                    mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
                )
        # Другой язык или другой вид с NULL-темой — ок.
        self._binding(topic=None, programming_language=self.other_lang)
        self._binding(topic=None, mode=ArmPromptBinding.MODE_FIND_ERROR)

    def test_resolve_falls_back_to_language_level(self):
        """ArmPromptBinding.resolve: точная (язык+тема) → «на весь язык» → None.
        Сервер и JS (findBoundPrompt/findBoundPromptName) обязаны резолвить
        одинаково — точная привязка сильнее языковой."""
        resolve = ArmPromptBinding.resolve
        mode = ArmPromptBinding.MODE_SOLVE
        # Ничего нет — None.
        self.assertIsNone(resolve(
            programming_language_id=self.lang.id, topic_id=self.topic.id, mode=mode,
        ))
        # Привязка «на весь язык»: и с темой, и без.
        lang_level = self._binding(topic=None)
        self.assertEqual(resolve(
            programming_language_id=self.lang.id, topic_id=self.topic.id, mode=mode,
        ), lang_level)
        self.assertEqual(resolve(
            programming_language_id=self.lang.id, topic_id=None, mode=mode,
        ), lang_level)
        # Точная привязка темы сильнее языковой.
        exact = self._binding()
        self.assertEqual(resolve(
            programming_language_id=self.lang.id, topic_id=self.topic.id, mode=mode,
        ), exact)
        # Другая тема — снова языковая.
        self.assertEqual(resolve(
            programming_language_id=self.lang.id, topic_id=self.other_topic.id, mode=mode,
        ), lang_level)
        # Другой вид — ничего.
        self.assertIsNone(resolve(
            programming_language_id=self.lang.id, topic_id=self.topic.id,
            mode=ArmPromptBinding.MODE_FIND_ERROR,
        ))

    def test_save_language_level_binding(self):
        """save без topic_id создаёт привязку «на весь язык»: до двух строк
        (solve + find_error), upsert, промпт может быть любой темы (не только
        безтематической), но обязан совпадать режимом привязки — языку без
        тем (Python, C++) нужно дефолтное правило, а тем у него нет."""
        from ai.admin.prompt_defaults import admin_prompt_defaults_view

        def post(topic_id):
            payload = {
                "action": "save", "mode": "solve",
                "language_id": str(self.other_lang.id),
                "prompt_id": str(self.prompt.id),  # промпт чужой темы — ок для языка
            }
            if topic_id is not None:
                payload["topic_id"] = topic_id
            request = self.factory.post("/ai/admin/prompt-defaults/", payload)
            request.user = self.superuser
            request.session = {}
            response = admin_prompt_defaults_view(request)
            return response.status_code, json.loads(response.content)

        status, data = post(None)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"], data)
        binding = ArmPromptBinding.objects.get()
        self.assertIsNone(binding.topic_id)
        self.assertEqual(binding.programming_language, self.other_lang)

        # Тот же вид снова — upsert, второй строки нет.
        status, data = post("")
        self.assertTrue(data["ok"], data)
        self.assertEqual(ArmPromptBinding.objects.count(), 1)

        # Другой вид с той же пустой темой — вторая строка. Промпт обязан
        # относиться к режиму привязки (find_error) — берём find_error-промпт.
        find_error_prompt = Prompt.objects.create(
            prompt_name_ru="Python find bug", prompt_text_ru="Текст",
            owner=self.superuser, mode=Prompt.MODE_FIND_ERROR,
        )
        payload = {
            "action": "save", "mode": "find_error",
            "language_id": str(self.other_lang.id),
            "prompt_id": str(find_error_prompt.id),
        }
        request = self.factory.post("/ai/admin/prompt-defaults/", payload)
        request.user = self.superuser
        request.session = {}
        self.assertTrue(json.loads(admin_prompt_defaults_view(request).content)["ok"])
        self.assertEqual(ArmPromptBinding.objects.count(), 2)

        # Несуществующий язык без темы — 404.
        payload["language_id"] = "99999"
        request = self.factory.post("/ai/admin/prompt-defaults/", payload)
        request.user = self.superuser
        request.session = {}
        self.assertEqual(admin_prompt_defaults_view(request).status_code, 404)
        self.assertEqual(ArmPromptBinding.objects.count(), 2)

    def test_page_requires_superuser(self):
        """page.prompt_defaults — baseline (ТЗ 2026-10-19): staff с допуском
        в админку теперь тоже видит «Промпты по умолчанию»; остаётся 403
        у юзера без допуска вовсе (не staff, без page.admin)."""
        from ai.admin.prompt_defaults import admin_prompt_defaults_view
        request = self.factory.get("/ai/admin/prompt-defaults/")
        request.user = self.staff
        request.session = {}
        response = admin_prompt_defaults_view(request)
        self.assertEqual(response.status_code, 200)

        request = self.factory.get("/ai/admin/prompt-defaults/")
        request.user = self.superuser
        request.session = {}
        response = admin_prompt_defaults_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn("bindings", response.context_data)

    def test_save_binding_creates_and_updates(self):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view
        request = self.factory.post("/ai/admin/prompt-defaults/", {
            "action": "save",
            "language_id": str(self.lang.id),
            "topic_id": str(self.topic.id),
            "mode": "solve",
            "prompt_id": str(self.prompt.id),
        })
        request.user = self.superuser
        request.session = {}
        response = admin_prompt_defaults_view(request)
        data = json.loads(response.content)
        self.assertTrue(data["ok"], data)
        binding = ArmPromptBinding.objects.get()
        self.assertEqual(binding.prompt, self.prompt)
        self.assertEqual(binding.mode, "solve")

        # Повторный save той же тройки — upsert, не ошибка.
        request = self.factory.post("/ai/admin/prompt-defaults/", {
            "action": "save",
            "language_id": str(self.lang.id),
            "topic_id": str(self.topic.id),
            "mode": "solve",
            "prompt_id": str(self.prompt.id),
        })
        request.user = self.superuser
        request.session = {}
        data = json.loads(admin_prompt_defaults_view(request).content)
        self.assertTrue(data["ok"], data)
        self.assertEqual(ArmPromptBinding.objects.count(), 1)

    def test_save_validates_language_and_prompt_topic(self):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view

        def post(**fields):
            payload = {"action": "save", "mode": "solve"}
            payload.update(fields)
            request = self.factory.post("/ai/admin/prompt-defaults/", payload)
            request.user = self.superuser
            request.session = {}
            response = admin_prompt_defaults_view(request)
            return response.status_code, json.loads(response.content)

        # Тема не принадлежит выбранному языку.
        status, data = post(
            language_id=str(self.other_lang.id), topic_id=str(self.topic.id),
            prompt_id=str(self.prompt.id),
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

        # Промпт привязан к другой теме.
        status, data = post(
            language_id=str(self.other_lang.id), topic_id=str(self.other_topic.id),
            prompt_id=str(self.prompt.id),
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertFalse(ArmPromptBinding.objects.exists())

    def test_delete_binding(self):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view
        binding = self._binding()
        request = self.factory.post("/ai/admin/prompt-defaults/", {
            "action": "delete", "binding_id": str(binding.id),
        })
        request.user = self.superuser
        request.session = {}
        response = admin_prompt_defaults_view(request)
        data = json.loads(response.content)
        self.assertTrue(data["ok"], data)
        self.assertFalse(ArmPromptBinding.objects.exists())

        # Повторное удаление — 404 в JSON, не краш.
        request = self.factory.post("/ai/admin/prompt-defaults/", {
            "action": "delete", "binding_id": str(binding.id),
        })
        request.user = self.superuser
        request.session = {}
        response = admin_prompt_defaults_view(request)
        self.assertEqual(response.status_code, 404)

    def test_resolve_batch_prompt_prefers_run_language(self):
        """arm_runner._resolve_batch_prompt: язык формы прогона приоритетнее
        языка, сохранённого в Task (авто-определение может остаться от
        предыдущего прогона на другом языке). Регрессия бага: та же тема,
        привязки на два языка, Task хранит C-MPA — выбран Ассемблер,
        но резолвилась привязка C-MPA и модель писала код под C-MPA.
        """
        from types import SimpleNamespace

        from ai.runners.arm_runner import _resolve_batch_prompt

        asm_prompt = Prompt.objects.create(
            prompt_name_ru="Массивы на ассемблере", prompt_text_ru="Текст",
            topic=self.topic, owner=self.superuser,
        )
        # Привязки на оба языка, одна и та же тема — как в курсе
        # «[Ассемблер i8086, C-MPA]».
        self._binding(prompt=self.prompt)  # (Pascal, тема)
        asm_binding = self._binding(
            programming_language=self.other_lang, prompt=asm_prompt,
        )
        # Task хранит stale язык Pascal (auto-определение из прошлого прогона).
        task = SimpleNamespace(
            programming_language_id=self.lang.id, topic_id=self.topic.id,
        )
        cache: dict = {}
        # Язык формы — другой (Assembler): привязка должна резолвиться по нему.
        self.assertEqual(
            _resolve_batch_prompt(task, self.other_lang.id, cache), asm_prompt.id,
        )
        # Кэш прогона тоже ключуется по языку формы.
        self.assertEqual(cache, {(self.other_lang.id, self.topic.id): asm_prompt.id})
        self.assertEqual(
            ArmPromptBinding.objects.get(pk=asm_binding.id).prompt_id, asm_prompt.id,
        )

    def test_resolve_batch_prompt_falls_back_to_task_language(self):
        """Без языка на форме — прежнее поведение: привязка по языку Task."""
        from types import SimpleNamespace

        from ai.runners.arm_runner import _resolve_batch_prompt

        binding = self._binding()
        task = SimpleNamespace(
            programming_language_id=self.lang.id, topic_id=self.topic.id,
        )
        self.assertEqual(
            _resolve_batch_prompt(task, None, {}), binding.prompt_id,
        )
        # И когда у Task язык не проставлен вовсе.
        task_no_lang = SimpleNamespace(
            programming_language_id=None, topic_id=self.topic.id,
        )
        self.assertEqual(
            _resolve_batch_prompt(task_no_lang, self.lang.id, {}), binding.prompt_id,
        )

    def test_stale_topic_reguess_makes_binding_resolve(self):
        """Сквозная регрессия бага «сменил язык — промпт не подтянулся»:
        ensure_task с языком прогона перегадывает stale-тему из path (тема =
        имя папки DL, per-языковая), после чего _resolve_batch_prompt находит
        точную привязку нового языка. До фикса тема оставалась от языка A →
        resolve(B, тема_A) не находил точную привязку → задача без промпта.
        """
        from unittest.mock import patch as _patch

        from ai.runners.arm_runner import _resolve_batch_prompt
        from ai.models import Task
        from ai.services.task_registry import ensure_task

        # Одноимённые темы и привязки на оба языка — как в курсе
        # «[Ассемблер i8086, C-MPA]».
        py_topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.other_lang,
        )
        py_prompt = Prompt.objects.create(
            prompt_name_ru="Массивы Python", prompt_text_ru="Текст",
            topic=py_topic, owner=self.superuser,
        )
        self._binding(prompt=self.prompt)  # привязка Pascal не участвует
        self._binding(programming_language=self.other_lang, topic=py_topic, prompt=py_prompt)
        # Task от прошлого прогона на Pascal: stale язык и stale тема.
        Task.objects.create(
            node_id=555, name="Задача", statement="stmt", task_id=5,
            programming_language=self.lang, topic=self.topic,
            file_extension=".pas", active=True,
        )
        dl_data = {
            "taskId": 5, "name": "Задача", "statement": "stmt",
            "path": "Программирование\\Массивы\\Задача1",
        }
        with _patch("ai.services.task_registry.fetch_task_info", return_value=dl_data):
            task = ensure_task(
                555, session_id="DLSID", programming_language_id=self.other_lang.id,
            )
        self.assertEqual(task.programming_language_id, self.other_lang.id)
        self.assertEqual(task.topic_id, py_topic.id)
        self.assertEqual(_resolve_batch_prompt(task, self.other_lang.id, {}), py_prompt.id)

    def test_arm_solve_context_includes_bindings(self):
        from ai.admin.arm import admin_arm_solve_view
        binding = self._binding()
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_view(request)
        serialized = response.context_data["arm_prompt_bindings"]
        self.assertEqual(len(serialized), 1)
        self.assertEqual(serialized[0]["prompt_id"], self.prompt.id)
        self.assertEqual(serialized[0]["topic_id"], self.topic.id)
        self.assertEqual(serialized[0]["mode"], binding.mode)

    def test_arm_solve_context_includes_find_error_bindings(self):
        """Старый ARM-скрипт «В чём ошибка» удалён, но привязки обоих режимов
        по-прежнему отдаются в контекст /arm/solve/ (новый скрипт их переиспользует)."""
        from ai.admin.arm import admin_arm_solve_view
        self._binding(mode=ArmPromptBinding.MODE_FIND_ERROR)
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_view(request)
        serialized = response.context_data["arm_prompt_bindings"]
        self.assertEqual(len(serialized), 1)
        self.assertEqual(serialized[0]["mode"], "find_error")

    def test_arm_solve_context_language_options_and_topics(self):
        """Ручной выбор промпта убран: /arm/solve/ отдаёт селектор языков
        (solve_language_options: {id, name, extension}) и все темы с языком
        (фильтр на клиенте), привязки — по-прежнему в arm_prompt_bindings."""
        from ai.admin.arm import admin_arm_solve_view
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_view(request)
        language_options = response.context_data["language_options"]
        self.assertIn(
            {"id": self.lang.id, "name": "Pascal", "extension": ".pas"},
            language_options,
        )
        topic_ids = [t["id"] for t in response.context_data["topics"]]
        self.assertIn(self.topic.id, topic_ids)
        self.assertIn(self.other_topic.id, topic_ids)

    def test_arm_prompt_binding_serializer_includes_prompt_name(self):
        """Подпись «Промпт по умолчанию: …» строится на клиенте без
        загрузки списка промптов — serializer отдаёт prompt_name."""
        from ai.serializers import arm_prompt_binding
        data = arm_prompt_binding(self._binding())
        self.assertEqual(data["prompt_name"], "Массивы базовый")
        self.assertEqual(data["mode"], "solve")

class ArmSolveStartViewTests(TestCase):
    """admin_arm_solve_start_view: клиентский prompt_id — ручное перекрытие
    привязки (существует → промпт из списка; нет/пусто → привязка для
    вида solve); run_name прокидывается в запуск; расширение выводится из
    языка; record_stats принимается только от суперюзера."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="ss_admin", password="x", email="s@t.com",
        )
        # Не-суперпользователь с доступом к ARM (staff, но не superuser).
        self.staff = get_user_model().objects.create_user(
            username="ss_staff", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=self.lang)
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Массивы базовый", prompt_text_ru="Текст",
            topic=self.topic, owner=self.superuser,
        )
        self.binding = ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
        )

    def _post(self, user, payload):
        from ai.admin.arm import admin_arm_solve_start_view
        request = self.factory.post(
            "/ai/admin/arm/solve/start/", data=json.dumps(payload),
            content_type="application/json",
        )
        request.user = user
        request.session = {}
        with (
            patch("ai.admin.arm._resolve_session_id", return_value="sess-1"),
            patch("ai.admin.arm._resolve_active_course_id", return_value=(1450, "")),
            patch("ai.admin.arm.start_batch_solve_run", return_value=("run-x", None)) as start_mock,
        ):
            response = admin_arm_solve_start_view(request)
        return response, start_mock

    def test_start_without_binding_ok_and_language_resolves_extension(self):
        self.binding.delete()  # нет привязки → прогон без промпта
        payload = {
            "node_ids": [101, "102"], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
            "dl_test": True,
        }
        response, start_mock = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 200)
        kwargs = start_mock.call_args.kwargs
        self.assertEqual(kwargs["solve_file_extension"], ".pas")
        self.assertEqual(kwargs["programming_language_id"], self.lang.id)
        self.assertIsNone(kwargs["prompt_id"])  # привязки нет → без промпта

    def test_start_nonexistent_prompt_id_leaves_choice_to_worker(self):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
            # Несуществующий prompt_id → «по привязке»: worker сам подбирает
            # промпт на каждую задачу (по теме из ветки DL).
            "prompt_id": 99999,
        }
        response, start_mock = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 200)
        kwargs = start_mock.call_args.kwargs
        self.assertIsNone(kwargs["prompt_id"])
        self.assertEqual(kwargs["prompt_name"], "")

    def test_start_manual_prompt_id_overrides_binding(self):
        """Существующий prompt_id (выбор из списка) перекрывает привязку."""
        other = Prompt.objects.create(
            prompt_name_ru="Общий промпт", prompt_text_ru="Текст 2",
            topic=self.topic, owner=self.superuser,
        )
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
            "prompt_id": other.id,
        }
        response, start_mock = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 200)
        kwargs = start_mock.call_args.kwargs
        self.assertEqual(kwargs["prompt_id"], other.id)
        self.assertEqual(kwargs["prompt_name"], "Общий промпт")

    def test_start_empty_prompt_id_leaves_choice_to_worker(self):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
            "prompt_id": "",
        }
        response, start_mock = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 200)
        kwargs = start_mock.call_args.kwargs
        # «По привязке»: prompt_id не резолвится на старте — worker подбирает
        # привязку на каждую задачу по её теме (см. arm_runner._resolve_batch_prompt).
        self.assertIsNone(kwargs["prompt_id"])
        self.assertEqual(kwargs["prompt_name"], "")

    def test_start_passes_run_name(self):
        """Ручное название прогона тримится и передаётся в запуск."""
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
            "run_name": "  Неделя 3  ",
        }
        response, start_mock = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(start_mock.call_args.kwargs["run_name"], "Неделя 3")

    def test_non_superuser_record_stats_ignored(self):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "record_stats": "1",
        }
        _, start_mock = self._post(self.staff, payload)
        self.assertFalse(start_mock.call_args.kwargs["record_stats"])

    def test_superuser_record_stats_accepted(self):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "record_stats": "1",
        }
        _, start_mock = self._post(self.superuser, payload)
        self.assertTrue(start_mock.call_args.kwargs["record_stats"])

    def test_run_params_snapshot_contains_language_and_topic(self):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
        }
        _, start_mock = self._post(self.superuser, payload)
        kwargs = start_mock.call_args.kwargs
        self.assertEqual(kwargs["programming_language_id"], self.lang.id)
        self.assertEqual(kwargs["topic_id"], self.topic.id)

    def test_no_language_and_no_extension_rejected(self):
        payload = {"node_ids": [101], "models": ["FakeModel"]}
        response, _ = self._post(self.superuser, payload)
        self.assertEqual(response.status_code, 400)

class ArmSolvePreviousRunTests(TestCase):
    """/arm/solve/ без ?run_id= показывает последний batch-прогон
    пользователя (get_latest_batch_run_snapshot → is_previous_run)."""

    def setUp(self):
        from ai.models import AIModelTestRun
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="prev_admin", password="x", email="p@t.com",
        )
        # Не-суперпользователь с доступом к ARM (staff, но не superuser).
        self.other = get_user_model().objects.create_user(
            username="prev_other", password="x", is_staff=True,
        )
        self.run_id = "p" * 32
        AIModelTestRun.objects.create(
            run_id=self.run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, user=self.superuser,
        )

    def test_view_without_run_id_shows_latest_run(self):
        from ai.admin.arm import admin_arm_solve_view
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_view(request)
        self.assertTrue(response.context_data["is_previous_run"])
        self.assertEqual(response.context_data["active_run_snapshot"]["run_id"], self.run_id)

    def test_other_users_run_not_shown(self):
        from ai.admin.arm import admin_arm_solve_view
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.other
        request.session = {}
        response = admin_arm_solve_view(request)
        self.assertFalse(response.context_data["is_previous_run"])
        self.assertEqual(response.context_data["active_run_snapshot"], {})

    def test_get_latest_batch_run_snapshot_scopes_by_user(self):
        from ai.runners.arm_runner import get_latest_batch_run_snapshot
        self.assertIsNotNone(get_latest_batch_run_snapshot(self.superuser.id))
        self.assertIsNone(get_latest_batch_run_snapshot(self.other.id))
        self.assertIsNone(get_latest_batch_run_snapshot(None))

class ArmSolveTopicsKeyTests(TestCase):
    """Темы в контексте /arm/solve/ обязаны нести ключ сериализатора
    serialize_topic (``programming_language``): JS arm_solve.html фильтрует
    темы по ``String(t.programming_language)`` (единственный выбранный язык) —
    чтение другого ключа оставляет селектор тем пустым и ломает привязки
    «Промпты по умолчанию» (регрессия из удалённой страницы arm_find_error.html)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="fe_admin", password="x", email="fe@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )

    def test_view_topics_carry_programming_language_key(self):
        from ai.admin.arm import admin_arm_solve_view
        request = self.factory.get("/ai/admin/arm/solve/")
        request.user = self.superuser
        request.session = {}
        response = admin_arm_solve_view(request)
        self.assertEqual(response.status_code, 200)
        topics = response.context_data["topics"]
        self.assertTrue(topics)
        self.assertEqual(topics[0]["programming_language"], self.lang.id)
        self.assertNotIn("programming_language_id", topics[0])

    def test_js_filltopics_matches_serializer_key(self):
        from pathlib import Path
        # JS страницы вынесен в static (шаблон — только разметка).
        src = (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "arm_solve" / "index.js"
        ).read_text(encoding="utf-8")
        # Темы фильтруются по ключу сериализатора (единственный язык страницы).
        self.assertIn(
            "String(t.programming_language) === String(lang.id)", src,
        )
        self.assertNotIn("t.programming_language_id", src)

class ArmSolveTemplateMarkersTests(SimpleTestCase):
    """Точечные регрессии шаблонов /arm/solve/ по коммитам 2026-10-08.

    - POST «Перезапустить нерешённые пары» обязан слать X-CSRFToken
      (иначе admin_view отвечает 403 «CSRF token missing» — коммит
      bcb1099 «исправлениее истекшей сессии»);
    - AJAX-парсеры обязаны отличать редирект на страницу логина
      (HTML при протухшей сессии) от JSON-ответа — внятное сообщение
      «Сессия истекла…» вместо «Unexpected token '<'»;
    - кнопка «Повторить прогон» восстанавливает свою подпись и rerun-лог
      («Batch solve rerun …») ведёт в rerun-arm, а не в resend.
    """

    def _source(self, name):
        from django.template.loader import get_template
        return get_template(name).template.source

    @staticmethod
    def _static_source(*parts):
        """Источник вынесенного статического файла (CSS/JS админки)."""
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent.parent.joinpath("static", *parts)
        return path.read_text(encoding="utf-8")

    def test_prompt_debug_form_state_is_remembered(self):
        """Форма «Отладки промтов» запоминается между визитами: страница
        зарегистрирована в общем механизме ai_admin_state.js (свой pathname —
        без записи форма сбрасывалась), а у селектора языка есть id — без
        name/id у него нет ключа сохранения, и выбор языка терялся."""
        src = self._static_source("admin", "js", "ai_admin_state.js")
        self.assertIn('"/ai/admin/arm/prompt-debug/": "#armSolveForm"', src)
        tpl = self._source("admin/ai/arm_solve.html")
        self.assertIn('id="armLanguageSelect"', tpl)
        self.assertIn('name="prompt_attempts"', tpl)

    def test_rerun_pairs_post_sends_csrf_token(self):
        src = self._static_source("admin", "ai", "arm_solve", "index.js")
        i = src.find("await fetch(rerunPairsUrl")
        self.assertNotEqual(i, -1, "блок POST rerun-pairs не найден")
        self.assertIn("'X-CSRFToken': getCsrfToken()", src[i:i + 400])

    def test_arm_solve_has_friendly_expired_session_parser(self):
        src = self._static_source("admin", "ai", "arm_solve", "index.js")
        self.assertIn("function parseJsonResponse", src)
        self.assertIn("Сессия истекла", src)
        # Не-JSON НЕ 403 — показываем статус и начало тела: 504 от прокси
        # раньше маскировался под «сессию истекла» (внешний nginx на dl.gsu.by
        # держит дефолтный proxy_read_timeout 60 с).
        self.assertIn("HTTP ' + response.status", src)

    def test_read_json_script_ids_exist_in_template(self):
        """Каждый `readJsonScript('id')` обязан иметь `json_script:"id"` в шаблоне.

        Рассинхрон id даёт пустую строку вместо URL, `fetch('')` уходит POST-ом
        на саму страницу, она отдаёт HTML 200 — кнопка «Обновить статусы из DL»
        показывала «Сессия истекла» при живой сессии (id расходился на слово
        «task»).
        """
        import re as _re

        src = self._static_source("admin", "ai", "arm_solve", "index.js")
        tpl = self._source("admin/ai/arm_solve.html")
        ids = set(_re.findall(r"readJsonScript\('([^']+)'", src))
        self.assertTrue(ids)
        for script_id in ids:
            self.assertIn(
                'json_script:"%s"' % script_id, tpl,
                "в шаблоне нет json_script с id %r, который читает index.js" % script_id,
            )

    def test_task_status_refresh_chunk_fits_proxy_timeout(self):
        """Пачка refresh-запроса обязана укладываться в 60 с внешнего nginx.

        Пачка 50 узлов при 5 потоках и таймауте узла 10 с могла длиться до
        150 с → HTML 504 → «сессия истекла». Держим пачку ≤ 10.
        """
        src = self._static_source("admin", "ai", "arm_solve", "index.js")
        self.assertIn("const TASK_REFRESH_CHUNK = 10;", src)
        from ai.services.task_language_status import REFRESH_TIMEOUT
        self.assertLessEqual(REFRESH_TIMEOUT, 10)

    def test_batch_results_body_fetch_has_expired_session_parser(self):
        """Ленивое тело результата (partial используется на /arm/solve/ и в
        деталях журнала): не-JSON ответ (страница логина) → внятная ошибка.
        Чанковая загрузка raw_response и агрегатор состояния — на месте."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("function parseJsonResponse", src)
        self.assertIn("Сессия истекла", src)
        i = src.find("function fetchResultChunk")
        self.assertNotEqual(i, -1)
        self.assertIn(".then(parseJsonResponse)", src[i:i + 800])
        self.assertIn("function loadResultBodyState", src)

    def test_batch_results_errors_table_has_reason_per_line_and_links(self):
        """«Ошибки по темам»: каждая причина — с новой строки, позиции —
        мини-ссылки на карточку пары (скролл + возврат «наверх»)."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("arm-error-reason", src)
        self.assertIn("arm-error-link", src)
        self.assertIn("data-arm-result-key", src)
        self.assertIn("function jumpToResult", src)
        self.assertIn("arm-backtop", src)
        # Причины — отдельными строками, а не одной строкой через запятую.
        i = src.find("function renderErrorsByTopic")
        self.assertNotEqual(i, -1)
        block = src[i:i + 3000]
        self.assertIn("'<div class=\"arm-error-reason\">'", block)
        self.assertNotIn(".join(', ')", block)

    def test_batch_results_tables_have_fixed_width(self):
        """Сводные таблицы и журнал — фиксированной ширины: раскрытие сводки
        не растягивает журнал, таблицу нельзя «ездить» вправо-влево."""
        css = self._static_source("admin", "ai", "batch_results", "index.css")
        self.assertIn("table-layout: fixed", css)
        self.assertIn(".arm-summary-table--errors", css)
        # Правило журнальной таблицы — В ГЛОБАЛЬНОМ CSS (batch_results),
        # page-CSS журнала НЕ дублирует его (один владелец).
        self.assertIn(".ai-logs-table--mixed { table-layout: fixed", css)
        logs_css = self._static_source("admin", "ai", "request_logs", "index.css")
        self.assertNotIn(".ai-logs-table--mixed", logs_css)

    def test_batch_results_list_updated_incrementally(self):
        """Новая пара (+1 задача) ДОБАВЛЯЕТСЯ в таблицу, а не пересобирает
        её целиком (иначе страница «прыгает» на каждом тике поллинга)."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("function createResultCard", src)
        self.assertIn("_armUpdate", src)
        self.assertIn("resultsState", src)
        # Полной очистки списка при обновлении быть не должно.
        self.assertNotIn("resultsEl.innerHTML = ''", src)

    def test_summary_tables_stacked_full_width(self):
        """Сводные таблицы — одна за другой, каждая полноразмерная (одна
        колонка), без рваных слов и без «плавающих» ячеек
        (vertical-align: top); колонки с ОДНИМ числом — узкие."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("arm-summary-grid", src)
        css = self._static_source("admin", "ai", "batch_results", "index.css")
        self.assertIn(".arm-summary-grid", css)
        # Сетка — ОДНА колонка: таблицы идут одна за другой, во всю ширину.
        self.assertIn("grid-template-columns: minmax(0, 1fr)", css)
        self.assertNotIn("repeat(2, minmax(0, 1fr))", css)
        self.assertIn("vertical-align: top", css)
        # Слова не рвём посередине (было anywhere — текст «плавал»).
        self.assertNotIn("overflow-wrap: anywhere", css)
        # Узкие колонки с одним числом — фиксированные ширины по типу таблицы.
        self.assertIn("arm-col-num", css)
        self.assertIn(".arm-summary-table--bucket th:first-child", css)
        self.assertIn(".arm-summary-table--errors th:nth-child(2)", css)
        # Страница ARM — те же таблицы в том же блоке.
        tpl = self._source("admin/ai/arm_solve.html")
        self.assertIn("arm-summary-grid", tpl)

    def test_card_shows_failed_test_number(self):
        """Номер проваленного теста виден в карточке пары и в отчёте."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("dl_test_number", src)
        self.assertIn("тест №", src)
        self.assertIn("test_number", src)

    def test_prompt_debug_attempts_show_input_and_expected_output(self):
        """«Отладка промптов»: у КАЖДОЙ неудачной попытки (и у проверки)
        показываются входные и эталонные данные проваленного теста — тем же
        рендером, что в карточке результата."""
        src = self._static_source("admin", "ai", "batch_results", "index.js")
        self.assertIn("function testDataEntriesHtml", src)
        self.assertIn("function normalizeNewlines", src)
        # Попытка: вход/эталон рендерятся из a.test_data, проверка — из ver.test_data.
        i = src.find("attempts.forEach(function (a)")
        self.assertNotEqual(i, -1)
        block = src[i:i + 2000]
        self.assertIn("testDataEntriesHtml(a.test_data", block)
        self.assertIn("arm-pd-testdata", block)
        j = src.find("if (ver.verdict)")
        self.assertNotEqual(j, -1)
        self.assertIn("testDataEntriesHtml(ver.test_data", src[j:j + 1500])
        self.assertIn("Входные данные", src)
        self.assertIn("Выходные данные (эталон)", src)
        css = self._static_source("admin", "ai", "batch_results", "index.css")
        self.assertIn(".arm-pd-testdata pre", css)

    def test_log_detail_resend_session_label_and_rerun_route(self):
        src = self._static_source("admin", "ai", "request_logs_detail", "index.js")
        # Протухшая сессия — внятное сообщение вместо JSON.parse-мусора.
        self.assertIn("Сессия истекла", src)
        # Подпись кнопки восстанавливается из отрендеренной, а не литералом.
        self.assertIn("originalLabel", src)
        self.assertIn("btn.textContent = originalLabel", src)
        # rerun-лог ведёт в rerun-arm (не в resend одной модели).
        self.assertIn("logMessage.indexOf('Batch solve rerun')", src)

class ArmCodeExtractionTests(SimpleTestCase):
    """Извлечение чистого кода из ответа модели (_extract_code_from_response):
    ПОСЛЕДНИЙ валидный ```-блок побеждает (финальный ответ, а не черновик
    CoT); текст без фенсов — рассуждения, а не код (пусто); think-блоки
    вырезаются целиком (в т.ч. незакрытые и код внутри них)."""

    def _extract(self, text):
        from ai.runners.arm_runner import _extract_code_from_response
        return _extract_code_from_response(text)

    def test_last_fence_wins(self):
        # Последний блок — финальный ответ, даже если он короче черновика выше.
        text = (
            "```pascal\nprogram a; begin writeln(1); end; end.\n```\n"
            "мусор\n```asm\nmov ax, 1\n```"
        )
        self.assertEqual(self._extract(text), "mov ax, 1")

    def test_no_fences_returns_empty(self):
        self.assertEqual(self._extract("We need answer code only, no explanations."), "")
        self.assertEqual(self._extract(""), "")

    def test_no_fences_code_like_text_is_accepted(self):
        """Код без фенсов (фейковые/короткие ответы моделей) не теряется."""
        self.assertEqual(
            self._extract("program a; begin writeln(1); end."),
            "program a; begin writeln(1); end.",
        )

    def test_prose_with_stray_punctuation_is_rejected(self):
        """Рассуждения со случайными ';'/скобками — не код (реальный кейс из чата)."""
        prose = (
            "We need answer code only, no explanations.\n"
            "Need solve assembler i86.\n"
            "Need infer syntax? Likely x86 16-bit? maybe MASM/TASM.\n"
            "Need determine variables sizes: a,b,RES word (2 bytes signed?); c,d byte (signed).\n"
            "Need compute based on condition b>0 or c>0 -> first; if b<0 and c<=0 -> second.\n"
            "Need produce assembly code.\n"
            "Need include data segment? Need compute expression.\n"
            "Let's parse expressions carefully.."
        )
        self.assertEqual(self._extract(prose), "")

    def test_strip_think_blocks_full_and_unclosed(self):
        from ai.runners.arm_runner import _strip_think_blocks
        # Литеральные теги собираются, чтобы не мешать парсингу этого файла.
        open_tag = chr(60) + "think>"
        close_tag = chr(60) + "/think>"
        # Закрытый блок — удалён вместе с содержимым, текст после блока остаётся.
        self.assertEqual(
            _strip_think_blocks(f"{open_tag}рассуждения{close_tag}ответ"),
            "ответ",
        )
        # Незакрытый блок — до конца текста.
        self.assertEqual(_strip_think_blocks(f"{open_tag}only reasoning"), "")

    def test_code_inside_think_is_ignored(self):
        from ai.runners.arm_runner import _strip_think_blocks
        open_tag = chr(60) + "think>"
        close_tag = chr(60) + "/think>"
        text = _strip_think_blocks(
            f"{open_tag}```asm\nmov ax, 1\n```{close_tag}Финальный ответ:\n```pascal\nbegin end.\n```"
        )
        self.assertEqual(self._extract(text), "begin end.")

    def test_think_stripped_before_extraction_pipeline(self):
        """Ответ, целиком состоящий из рассуждений → нет ни кода, ни текста."""
        from ai.runners.arm_runner import _strip_think_blocks
        text = _strip_think_blocks(
            chr(60) + "think>Need solve assembler i86. Need infer syntax."
        )
        self.assertEqual(self._extract(text), "")

    def test_unclosed_fence_taken_to_end(self):
        """Незакрытая оградка (модель забывает ```) — код до конца текста."""
        text = "Вот решение:\n```asm\nmov ax, 1\nadd ax, 2"
        self.assertEqual(self._extract(text), "mov ax, 1\nadd ax, 2")

    def test_unclosed_fence_trims_trailing_prose(self):
        """Незакрытая оградка + прощание после кода — прощание срезано."""
        text = "```pascal\nprogram a;\nbegin\nwriteln(1);\nend.\nУдачи!\nВот и всё."
        self.assertEqual(self._extract(text), "program a;\nbegin\nwriteln(1);\nend.")

    def test_fence_language_with_symbols_not_leaked(self):
        """Язык-тег с символами («c-mpa», «c++») не попадает внутрь кода."""
        text = "```c-mpa\nint main(void) {\nreturn 0;\n}\n```"
        self.assertEqual(self._extract(text), "int main(void) {\nreturn 0;\n}")
        self.assertEqual(
            self._extract("```c++\nint main(void) {\n}\n```"),
            "int main(void) {\n}",
        )

    def test_unfenced_code_after_prose_intro_carved(self):
        """Код без оградок после прозаического вступления — карвинг кода."""
        text = (
            "Решение задачи: считаем сумму и выводим ответ.\n"
            "program a;\n"
            "var a, b: integer;\n"
            "begin\n"
            "writeln(a+b);\n"
            "end."
        )
        self.assertEqual(
            self._extract(text),
            "program a;\nvar a, b: integer;\nbegin\nwriteln(a+b);\nend.",
        )

    def test_cot_plus_unfenced_code_carved(self):
        """Смесь «рассуждения + код без оградок» — код выделен, проза срезана."""
        text = (
            "We need solve this task in assembler i86 here.\n"
            "Считаем по формуле: сначала считаем сумму элементов массива.\n"
            "mov ax, a\n"
            "cbw\n"
            "idiv b\n"
            "mov R, ax"
        )
        self.assertEqual(self._extract(text), "mov ax, a\ncbw\nidiv b\nmov R, ax")

class StructuralCarverTests(SimpleTestCase):
    """Структурные экстракторы С-МПА (services/code_carver.py):

    Регрессии реальных прогонов: res#3987 (цитата-болванка каркаса в CoT
    притягивала экстрактор — прозя и болванка склеивались с программой),
    res#4160 (программа дана дважды — грязный первый заход с хвост-прозой
    затирал чистый финал), res#3980 (рассуждение-вставка посреди кода).
    """

    def _c(self, text, ext=""):
        from ai.runners.arm_runner import _extract_code_from_response
        return _extract_code_from_response(text, file_extension=ext).strip()

    # --- asm .i86 ---

    def test_asm_outline_in_cot_rejected_real_wins(self):
        """res#3987: болванка в мини-фенсе внутри CoT + настоящая программа.

        Болванке не хватает концевика → её кандидат тянется до концевика
        настоящей программы и бракуется по повторному «jmp begin»;
        анкер настоящей программы даёт чистый кандидат.
        """
        outline = "```asm\njmp begin\nn dw 5\nb dw 3,5,4-1,2\na dw 0,0\ntemp1 dw 0\n```"
        cot = ("We need solve the task in assembler i86 now here.\n"
               "Need sort array b into array a. Wait, allowed commands? jge fine.\n")
        real = ("jmp begin\nb dw 3,5,4\na dw 0,0,0\nn dw 5\n"
                "begin:\nmov si, 0\nouter_loop:\nmov ax, si\n"
                "cmp ax, bx\njge sort_done\nmov min_off, si\n"
                "Ends:\njmp Ends ;$E")
        text = cot + "\n" + outline + "\n" + cot + "\n" + real
        got = self._c(text, ext=".i86")
        self.assertIn("jmp begin", got)
        self.assertIn(";$E", got)
        self.assertNotIn("We need solve", got)

    def test_asm_loop_label_is_not_entry_anchor(self):
        """Регрессия пары #2606750 (queueId 15245957): цикл-метка `main_loop`
        матчилась шаблоном входа `main\\w*`, и последний «кандидат» начинался
        с `jmp main_loop` — терялись секция данных и начало программы, DL
        ругался «Неопределён символ main_loop (строка 1)». Якорь — только
        ПРЯМОЙ переход (`jmp begin`), обратный переход на цикл — не якорь."""
        text = (
            "jmp begin\n"
            "in_str db 100 dup(0)\n"
            "out_str db 100 dup(0)\n"
            "counter db 0\n"
            "temp dw 0\n"
            "begin:\n"
            "lea si,in_str\n"
            "lea di,out_str\n"
            "mov byte ptr [counter],0\n"
            "main_loop:\n"
            "mov al,[si]\n"
            "cmp al,'#'\n"
            "je finish\n"
            "cmp al,'a'\n"
            "jne copy_char\n"
            "inc byte ptr [counter]\n"
            "mov al,[counter]\n"
            "mov ah,0\n"
            "mov bl,10\n"
            "div bl\n"
            "mov bl,al\n"
            "mov bh,ah\n"
            "cmp bl,0\n"
            "je skip_tens\n"
            "mov al,bl\n"
            "add al,'0'\n"
            "mov [di],al\n"
            "inc di\n"
            "skip_tens:\n"
            "mov al,bh\n"
            "add al,'0'\n"
            "mov [di],al\n"
            "inc di\n"
            "mov al,[si]\n"
            "copy_char:\n"
            "mov [di],al\n"
            "inc di\n"
            "inc si\n"
            "jmp main_loop\n"
            "finish:\n"
            "mov al,'#'\n"
            "mov [di],al\n"
            "inc di\n"
            "mov al,0\n"
            "mov [di],al\n"
            "ends:\n"
            "jmp ends ;$E"
        )
        got = self._c(text, ext=".i86")
        self.assertTrue(got.startswith("jmp begin"), got[:80])
        self.assertIn("in_str db 100 dup(0)", got)
        self.assertIn("begin:", got)
        self.assertIn("main_loop:", got)
        self.assertIn("jmp main_loop", got)
        self.assertTrue(got.rstrip().endswith(";$E"))

    def test_asm_glued_duplicate_collapses_to_single_program(self):
        """Веб-пул склеил черновик и финал без разделителя («;$Ejmp begin»):
        и «Полный ответ модели», и извлечённый код — ОДНА программа."""
        from ai.runners.arm_runner import _clean_model_text
        from ai.services.code_carver import collapse_duplicated_asm_answer

        program = ("jmp begin\na db 0\nb db 0\ny db 0\nbegin:\nmov al,a\n"
                   "sub al,b\nmov y,al\nends:\njmp ends ;$E")
        # Граница блоков потеряна конвертером пула: второй «jmp begin» приклеен
        # прямо к ;$E первого экземпляра.
        text = "Simple task: a and b are bytes, y = a - b as byte.\n\nProgram:\n" \
            + program + program

        collapsed = collapse_duplicated_asm_answer(text)
        self.assertEqual(collapsed.count("jmp begin"), 1)
        self.assertEqual(collapsed.count("jmp ends"), 1)
        self.assertTrue(collapsed.endswith(";$E"))

        got = self._c(text, ext=".i86")
        self.assertEqual(got.count("jmp begin"), 1)
        self.assertTrue(got.endswith(";$E"))

        # Отчёт («Полный ответ модели») — тот же единственный экземпляр.
        cleaned = _clean_model_text(text, ".i86")
        self.assertEqual(cleaned.count("jmp begin"), 1)

    def test_asm_prose_heading_between_skeleton_parts_cut(self):
        """Тот же класс, что #2606757, для i86: «And main function:» внутри
        скелета — проза, а не код; в файл уходит ОДНА программа."""
        text = ("Simple task.\nProgram:\njmp begin\na db 0\nb db 0\n\n"
                "And main function:\ny db 0\nbegin:\nmov al,a\nsub al,b\n"
                "mov y,al\nends:\njmp ends ;$E")
        got = self._c(text, ext=".i86")
        self.assertNotIn("And main function", got)
        self.assertEqual(got.count("jmp begin"), 1)
        self.assertEqual(got.count(";$E"), 1)
        self.assertIn("mov y,al", got)

    def test_asm_segment_dialect_full_program_kept(self):
        """Segment-MASM GLM 5.3 Flash («assume … data segment … end start»):
        структурник узнаёт диалект, «assume» и секция данных не теряются."""
        text = (
            "Решение:\n```asm\nassume cs:code, ds:data\n\ndata segment\n"
            "    a db 25\n    b db 4\n    y db ?\n    z db ?\ndata ends\n\n"
            "code segment\nstart:\n    mov ax, data\n    mov ds, ax\n"
            "    mov al, a\n    cbw\n    div b\n    mov y, al\n    mov z, ah\n"
            "    mov ax, 4C00h\n    int 21h\ncode ends\n\nend start\n```"
        )
        got = self._c(text, ext=".i86")
        self.assertTrue(got.startswith("assume cs:code, ds:data"), got[:80])
        self.assertIn("data segment", got)
        self.assertIn("div b", got)
        self.assertTrue(got.rstrip().endswith("end start"))

    def test_asm_nasm_section_before_org_keeps_data(self):
        """NASM-секции Gemma 4 («section .data» до «org 100h»): анкер —
        section, а не org, иначе секция данных выкусывалась."""
        text = (
            "```assembly\nsection .data\n    n db 5\n    f dw 0\n\n"
            "section .text\n    org 100h\n    mov al, [n]\n    mov cx, ax\n"
            "    mov ax, 1\ncmp cx, 0\n    je end_calc\nloop_fact:\n"
            "    mul cx\n    loop loop_fact\nend_calc:\n    mov [f], ax\n```"
        )
        got = self._c(text, ext=".i86")
        self.assertTrue(got.startswith("section .data"), got[:80])
        self.assertIn("n db 5", got)
        self.assertIn("f dw 0", got)
        self.assertIn("mov [f], ax", got)

    def test_asm_memory_operand_with_si_not_prose(self):
        """`mov [arr + si], [arr + si - 1]` — не проза.

        «si» есть в стоп-словах (исп./фр. «если»), и строка набирала 40%
        стоп-слов → вырезалась из кода (Gemma 4, сортировка вставками).
        """
        text = (
            "```asm\njmp begin\narr dw 8 dup(0)\nbegin:\n    mov si, 14\n"
            "    mov al, [arr + si]\n    mov [arr + si], [arr + si - 1]\n"
            "    dec si\n    jmp begin\nEnds:\njmp Ends ;$E\n```"
        )
        got = self._c(text, ext=".i86")
        self.assertIn("mov [arr + si], [arr + si - 1]", got)
        self.assertIn("mov al, [arr + si]", got)

    def test_asm_org_prelude_before_jmp_anchor_kept(self):
        """DOS-стиль GPT-OSS 120B: `org 100h` + данные ДО `jmp start`.

        Анкер по jmp начинал кандидата с перехода — прелюдия отрезалась.
        Заодно проверяем, что `inc byte ptr cnt` не считается прозой
        (мнемоники inc/dec/add/sub/div/test/… раньше отсутствовали в
        кодовых маркерах, и такие строки вырезались как рассуждение).
        """
        text = (
            "```asm\norg 100h\njmp start\nstr db 'example$',0\ncount db 0\n"
            "start:\n    mov si, offset str\nnext:\n    lodsb\n    cmp al, '$'\n"
            "    je done\n    inc byte ptr count\n    dec si\n    jmp next\n"
            "done:\n    mov ah, 4Ch\n    int 21h\n```"
        )
        got = self._c(text, ext=".i86")
        self.assertTrue(got.startswith("org 100h"), got[:80])
        self.assertIn("str db 'example$',0", got)
        self.assertIn("inc byte ptr count", got)
        self.assertIn("dec si", got)

    def test_alternative_heading_mid_reasoning_keeps_final_program(self):
        """GLM 5.3 Flash: «Альтернатива:» посреди CoT с фрагментом, финальная
        программа ниже. Срез по заголовку терял финал — извлекался черновик
        (`a db 250` вместо `a db 1`); срезаем только хвостовую альтернативу."""
        text = (
            "Проверю: adc допустим.\n\n"
            "Альтернатива: использовать XOR AH,AH:\n\n"
            "```\n    xor ax, ax\n    mov al, a\n    add ax, bx\n```\n\n"
            "Но вариант с adc проще. Ещё проще:\n\n"
            "```\n    mov al, a\n    xor ah, ah\n    mov dl, b\n```\n\n"
            "Итоговая программа:\n\n"
            "```asm\n.model small\n.data\n    a db 1\n    y db ?\n.code\n"
            "start:\n    mov ax, @data\n    mov ds, ax\n    mov al, a\n"
            "    mov y, al\n    mov ax, 4C00h\n    int 21h\nend start\n```"
        )
        got = self._c(text, ext=".i86")
        self.assertIn("a db 1", got)
        self.assertTrue(got.rstrip().endswith("end start"), got[-80:])
        self.assertNotIn("xor ax, ax", got)

    def test_asm_two_programs_with_heading_only_final_carved(self):
        """Две РАЗНЫЕ программы и заголовок между ними: выкусывается только
        финальная (один jmp begin / один ;$E), заголовок не попадает."""
        first = "jmp begin\na db 0\nb db 0\nbegin:\nmov al,a\nEnds:\njmp Ends ;$E"
        final = "jmp begin\nx dw 2\nbegin:\nmov ax,x\nEnds:\njmp Ends ;$E"
        got = self._c(
            "First version:\n" + first + "\n\nFinal version:\n" + final,
            ext=".i86",
        )
        self.assertEqual(got.count("jmp begin"), 1)
        self.assertEqual(got.count(";$E"), 1)
        self.assertIn("x dw 2", got)
        self.assertNotIn("a db 0", got)
        self.assertNotIn("First version", got)

    def test_asm_program_repeated_clean_last_wins(self):
        """res#4160: модель дала программу дважды; первый заход с CoT-хвостом,
        второй чистый с «jmp Ends ;$E» — берётся ПОСЛЕДНИЙ валидный."""
        tail_quote = ("```\nEnds:\njmp Ends ;$E\n```\n"
                      "So okay.\n\nNeed structure: start jmp begin, then variables, then"
                      " begin label. End with Ends: jmp Ends ;$E. They want `Ends:` and"
                      " `jmp Ends ;$E`. In example they have `Ends:` then `jmp Ends ; done`.")
        attempt1 = ("jmp begin\n\nn dw 12345\nz dw 0\nten dw 10\n\nbegin:\n"
                    "mov z, 0\nloop_start:\nmov ax, n\n")
        attempt2 = ("jmp begin\n\nn dw 12345\nz dw 0\nten dw 10\nplace dw 1\n\n"
                    "begin:\nmov z, 0\nmov place, 1\nloop_start:\nmov ax, n\n"
                    "cmp ax, 0\nje done\n\ndone:\njmp Ends ;$E")
        text = attempt1 + "\n" + tail_quote + "\n" + attempt2
        got = self._c(text, ext=".i86")
        self.assertIn("place dw 1", got)
        self.assertIn("je done", got)
        self.assertTrue(got.rstrip().endswith("jmp Ends ;$E"))
        self.assertNotIn("So okay", got)
        self.assertNotIn("Need structure", got)

    def test_asm_mid_prose_cut_keeps_program(self):
        """res#3980: рассуждение-вставка посреди кода срезается, код жив."""
        code = ("jmp begin\n\nn dw 5\nb dw 3,5,4\na dw 0,0,0\n\n"
                "begin:\nmov cx, n\nmov si, 0\ncopy_loop:\n"
                "Need implement with byte offsets carefully. Let n be small.\n"
                "copy_done:\nmov di, a\n"
                "Ends:\njmp Ends ;$E")
        got = self._c(code, ext=".i86")
        self.assertIn("copy_done:", got)
        self.assertNotIn("Need implement", got)

    def test_asm_short_cot_noise_line_cut(self):
        """CoT-фразы без точки («Need maybe `step`? Not») — тоже мусор."""
        code = ("jmp begin\nn dw 5\nb dw 3\n\nbegin:\nmov ax, n\n"
                "Need maybe `step`? Not\nmov R, ax\nEnds:\njmp Ends ;$E")
        got = self._c(code, ext=".i86")
        self.assertNotIn("Need maybe", got)
        self.assertIn("mov R, ax", got)

    def test_asm_marker_in_cot_quote_not_end(self):
        """;$E внутри CoT-цитаты (простыня со словом jmp) — не конец программы;
        настоящий концевик ниже перехватывает span."""
        long_cot = ("Need structure: start jmp begin, then variables, then begin label."
                    " End with Ends: jmp Ends ;$E The user theory says ok then done")
        real2 = "jmp begin\nb dw 2\nbegin:\nmov ax, b\nmov R, ax\nEnds:\njmp Ends ;$E"
        text = "jmp begin\nb dw 1\nbegin:\nmov ax, b\n" + long_cot + "\n" + real2
        got = self._c(text, ext=".i86")
        self.assertIn("mov R, ax", got)
        self.assertTrue(got.endswith("jmp Ends ;$E"))

    def test_asm_data_section_not_cut(self):
        """Дата-секция (dw/db/dup) и русский коммент не считаются прозя."""
        code = ("jmp begin\n\n; Входные данные\nx dw 2\ny dw -1\na db 1\nc db 3\n"
                "RES dw 0\n\nbegin:\nmov al, a\ncbw\nmov a_16, ax\n"
                "Ends:\njmp Ends ;$E")
        got = self._c(code, ext=".i86")
        self.assertIn("x dw 2", got)
        self.assertIn("Входные данные", got)

    def test_asm_data_section_inline_comment_with_period_not_cut(self):
        """Выкусывание: реальная строка кода с хвостовым комментарием,
        кончающимся точкой («x dw 2 ; число икс.»), не срезается как
        прозя-предложение (судим по кодовой части строки)."""
        code = ("jmp begin\n\nx dw 2 ; число икс.\ny dw -1\n"
                "RES dw 0\n\nbegin:\nmov al, x\ncbw\nmov a_16, ax\n"
                "Ends:\njmp Ends ;$E")
        got = self._c(code, ext=".i86")
        self.assertIn("x dw 2 ; число икс.", got)
        self.assertIn("mov a_16, ax", got)

    def test_mpc_inline_comment_with_period_not_cut(self):
        """То же для С-МПА: «y = a + b; // сумма двух операндов.» — код."""
        code = ("int __in __bits(8) a;\nint __out __bits(8) y;\nvoid main()\n{\n"
                "y = a + b; // сумма двух операндов тут.\n}")
        got = self._c(code, ext=".mpc")
        self.assertIn("y = a + b; // сумма двух операндов тут.", got)
        self.assertIn("int __in __bits(8) a;", got)

    def test_asm_masm_skeleton_extracted(self):
        """MASM-скелет без «jmp begin» (.model/.stack/.data/.code/…/end start)
        тоже извлекается целиком — включая дату-секцию (прежде: анкер один —
        «jmp begin», программа проваливалась в карвинг и без оградки теряла
        данные; директивный анкер теперь даёт кандидата от первой директивы)."""
        masm = (".model small\n.stack 100h\n.data\nx dw 2\ny dw -1\n"
                ".code\nstart:\nmov ax, x\nadd ax, y\nend start")
        got = self._c("Решение на MASM:\n" + masm + "\nУдачи!", ext=".i86")
        self.assertIn(".model small", got)
        self.assertIn("x dw 2", got)
        self.assertIn("mov ax, x", got)
        self.assertIn("end start", got)
        self.assertNotIn("Удачи", got)

    def test_asm_skewed_skeleton_label_extracted(self):
        """Скошенный каркас «jmp start / start: …» (модели иного диалекта):
        генерализованные якоря не теряют дату-секцию, лейблы циклов
        (jmp loop_start) анкерами НЕ становятся."""
        code = ("jmp start\nx dw 2\ny dw -1\nRES dw 0\n\n"
                "start:\nmov ax, x\ncbw\nadd ax, y\nmov RES, ax\nend start")
        got = self._c("Сначала объясню: решение простое.\n" + code, ext=".i86")
        self.assertIn("jmp start", got)
        self.assertIn("x dw 2", got)
        self.assertIn("end start", got)
        self.assertNotIn("решение простое", got)

    def test_alt_cut_requires_code_right_after_heading(self):
        """Ранний заголовок «Альтернатива:» в CoT НЕ должен срезать
        ФИНАЛЬНУЮ программу, записанную ниже: между заголовком и кодом
        прозя-строка — среза нет (res: «Финальная программа:» терялась)."""
        early = ("Сначала покажу как не надо:\n"
                 "jmp begin\nn dw 5\n\nbegin:\nmov ax, n\n"
                 "Альтернатива: нужно иначе.\nФинальная программа:\n"
                 "jmp begin\nn dw 4\nplace dw 1\n\nbegin:\nmov z, 0\n"
                 "loop_start:\nmov ax, n\ncmp ax, 0\n\nje done\n\ndone:\njmp Ends ;$E")
        got = self._c(early, ext=".i86")
        self.assertIn("place dw 1", got)
        self.assertIn("je done", got)

    def test_mpc_glued_decl_window_salvaged(self):
        """Склейка «декларации + прозя + повтор main» в окне от
        якоря-декларации больше не бракуется целиком: декларации спасаются
        (иначе DL падал «Undefined variable»), кодовая вставка между
        main-ами выкусывается."""
        text = (
            "int __in __bits(8) a;\nint __out __bits(8) y;\n"
            "void main() {\ny = a +\n"
            "Now I reconsider. The correct one:\n"
            "void main() {\ny = a + 1;\ny = a + 2;\n}\n"
        )
        got = self._c(text, ext=".mpc")
        self.assertIn("int __in __bits(8) a;", got)
        self.assertIn("y = a + 2;", got)
        self.assertNotIn("Now I reconsider", got)

    def test_language_code_incomplete(self):
        """Гейт обрыва: код без концевика каркаса (.i86) / без main или
        несбалансированные скобки (.mpc) — неполный."""
        from ai.services.code_carver import language_code_incomplete
        self.assertTrue(language_code_incomplete(
            "jmp begin\nbegin:\nmov ax, 1", ".i86"))
        self.assertFalse(language_code_incomplete(
            "jmp begin\nbegin:\nmov ax, 1\nEnds:\njmp Ends ;$E", ".i86"))
        self.assertFalse(language_code_incomplete(
            ".model small\n.code\nmov ax, 1\nend start", ".i86"))
        self.assertTrue(language_code_incomplete(
            "int __in __bits(8) a;\nvoid main() {\ny = a;", ".mpc"))
        self.assertTrue(language_code_incomplete(
            "int __in __bits(8) a;", ".mpc"))
        self.assertFalse(language_code_incomplete(
            "int __in __bits(8) a;\nvoid main() {\ny = a; }", ".mpc"))
        self.assertFalse(language_code_incomplete("whatever", ""))

    # --- С-МПА .mpc ---

    def test_mpc_decls_plus_prose_plus_main(self):
        """Прозя между декларациями и main срезается; полный кандидат жив."""
        text = ("Разбор задачи: считаем сумму двух байтов.\n"
                "int __in __bits(8) a;\nint __in __bits(8) b;\nint __out __bits(8) y;\n\n"
                "Также нужно помнить правило про промежуточные переменные.\n"
                "void main()\n{\ny = a + b;\n}\n\nУдачи!")
        got = self._c(text, ext=".mpc")
        self.assertIn("int __in __bits(8) a;", got)
        self.assertIn("void main()", got)
        self.assertIn("y = a + b;", got)
        self.assertNotIn("Также нужно помнить", got)
        self.assertNotIn("Удачи!", got)

    def test_mpc_prose_heading_between_decls_and_main_cut(self):
        """Кейс #2606757: «And main function:» между декларациями и main —
        заголовок рассуждения, а не код (слово «main» делало строку «кодовой»
        для _line_is_code, и она оставалась в файле → DL «Ошибка синтаксиса
        (строка 5): And main function:»)."""
        from ai.services.code_carver import _is_prose_sentence

        text = (
            "Following the format:\n"
            "```c\nint __in __bits(8) a;\nint __in __bits(8) b;\n"
            "int __out __bits(16) y;\n```\n\n"
            "And main function:\n"
            "```c\nvoid main() {\n    y = a * b;\n}\n```\n"
        )
        got = self._c(text, ext=".mpc")
        self.assertIn("int __in __bits(8) a;", got)
        self.assertIn("y = a * b;", got)
        self.assertNotIn("And main function", got)

        # Метки и ветвления — код, а не прозя-заголовок.
        self.assertFalse(_is_prose_sentence("loop_start:"))
        self.assertFalse(_is_prose_sentence("case 1:"))
        self.assertFalse(_is_prose_sentence("default:"))

    def test_mpc_outline_glue_rejected_final_main_wins(self):
        """res#1225-класс: болванки-фенсы в CoT; склейка «болванка + финал»
        бракуется по двум main; финальный main-блок — единственный валидный."""
        globals_quote = "```c\nint __in __bits(16) X;\nint __in __bits(16) Y;\n```"
        main_quote = "```c\nvoid main() {\nRES = X + Y;\n}\n```"
        final = "void main() {\nif (X * Y >= 0) {\nRES = ((X - Y) * 2 + 1) / Y;\n} else {\nRES = X;\n}\n}"
        cot = ("*   Wait, check Rule 5 (Conditional expressions): Составные условия"
               " раскрывай явно. Need think about this problem now.")
        text = "Thinking Process:\n" + globals_quote + "\n" + main_quote + "\n" + cot + "\n" + final
        got = self._c(text, ext=".mpc")
        self.assertIn("void main()", got)
        self.assertIn("RES = X", got)
        self.assertNotIn("__bits(16) X", got)  # болванка-декларации НЕ склеены

    def test_mpc_hydration_junk_empty(self):
        """HYDRATION-мусор веб-пула — не код (гейт до DL)."""
        from ai.services.code_carver import has_language_marker as _hlm
        junk = 'window.HYDRATION_INIT_STATE={"mutations":[],"queries":[{"dehydratedAt":1788301366911}]}'
        self.assertEqual(self._c(junk, ext=".mpc"), "")
        self.assertEqual(self._c("[ВСТАВЬТЕ ВАШ КОД]", ext=".mpc"), "")
        self.assertFalse(_hlm(junk, ".mpc"))

    def test_mpc_comments_and_braces_legit(self):
        """//-комменты и фигурные скобки — часть кода, не мусор."""
        code = ("// Объявление глобальных переменных\n"
                "int __in __bits(8) a;\nint __out __bits(8) y;\n\n"
                "// Главная функция программы\nvoid main()\n{\n\n// Вычисление суммы\ny = a + b;\n\nreturn 0;\n}")
        got = self._c(code, ext=".mpc")
        self.assertIn(int_text := "int __in __bits(8) a;", got)
        self.assertIn("// Главная функция", got)
        self.assertTrue(got.rstrip().endswith("}"))

    # --- Гейт языковых маркеров ---

    def test_gate_markers(self):
        from ai.services.code_carver import has_language_marker
        self.assertTrue(has_language_marker("jmp begin\na dw 2\n", ".i86"))
        self.assertTrue(has_language_marker(".model tiny\n.code\norg 100h\nmov ax, 1\n", ".i86"))
        self.assertTrue(has_language_marker("int __in __bits(8) a;\n", ".mpc"))
        self.assertTrue(has_language_marker("void main(){}\n", ".mpc"))
        self.assertFalse(has_language_marker("window.HYDRATION...{},", ".i86"))
        self.assertFalse(has_language_marker("Need answer only in Russian.", ".mpc"))
        # Не-курсовые расширения гейт не отвергает
        self.assertTrue(has_language_marker("anything at all", ""))
        self.assertTrue(has_language_marker("anything at all", ".pas"))

    def test_worker_gate_rejects_junk_before_dl(self):
        """Батч-воркер: мусору без маркеров не ходит в DL (проверка константы)."""
        from ai.runners.arm_runner import has_language_marker
        self.assertFalse(has_language_marker('[ВСТАВЬТЕ ВАШ КОД]', '.mpc'))

class ProseHeadingPredicateTests(SimpleTestCase):
    """Предикат подписи модели: однословные/markdown-заголовки («Код:»,
    «**Код**:», «Функция main():») срезаются, а метки/ветвления/комментарии —
    нет (иначе DL падает «Ошибка синтаксиса» на строке-подписи)."""

    def test_recognizes_heading_variants(self):
        from ai.services.code_carver import _is_prose_heading_line
        headings = (
            "Код:", "Решение:", "Программа:", "Ответ:", "Итог:", "Вывод:",
            "**Код**:", "*Решение*:", "`Код`:", "**Код:**",
            "- Code:", "* Решение:", "1. Code:",
            "Code:", "Solution:", "Answer:", "Listing:",
            "And main function:", "The final program:",
            "Функция main():", "Финальный код:",
        )
        for line in headings:
            with self.subTest(line=line):
                self.assertTrue(_is_prose_heading_line(line))

    def test_keeps_labels_control_and_comments(self):
        from ai.services.code_carver import _is_prose_heading_line
        code_lines = (
            "loop_start:", "L1:", "start:", "begin:", "ends:", "main:",
            "case 1:", "default:", "public:", "private:", "protected:",
            "// Code:", "; Решение:", "# Code:",
            "if (x):", "1:", "@label:",
            '"Код":', '"Code":', "mov ax, x", "y = a + b;",
            "x dw 2 ; число икс.",
        )
        for line in code_lines:
            with self.subTest(line=line):
                self.assertFalse(_is_prose_heading_line(line))

    def test_jump_target_whitelisted_word_preserved(self):
        from ai.services.code_carver import (
            _candidate_protected_labels, _is_prose_heading_line,
        )
        referenced = _candidate_protected_labels(["je Code", "Code:", "mov ax, 1"])
        self.assertFalse(_is_prose_heading_line("Code:", referenced))
        goto_ref = _candidate_protected_labels(["goto Code;", "Code:"])
        self.assertFalse(_is_prose_heading_line("Code:", goto_ref))
        pascal_ref = _candidate_protected_labels(["label Code;", "Code:"])
        self.assertFalse(_is_prose_heading_line("Code:", pascal_ref))
        unreferenced = _candidate_protected_labels(["Code:", "mov ax, 1"])
        self.assertTrue(_is_prose_heading_line("Code:", unreferenced))

class ProseHeadingCleanupTests(SimpleTestCase):
    """Сквозная зачистка подписей модели из извлечённого кода (strict и
    relaxed, С-МПА и i8086, фенсы прочих языков)."""

    def _c(self, text, ext=".mpc"):
        from ai.runners.arm_runner import _extract_code_from_response
        return _extract_code_from_response(text, file_extension=ext)

    def test_mpc_single_word_heading_between_decls_and_main_removed(self):
        text = (
            "int N1 __in __bits(8);\nint RES __out __bits(8);\n\n"
            "Код:\n\nvoid main() {\n    RES = N1 + 1;\n}\n"
        )
        got = self._c(text, ".mpc")
        self.assertNotIn("Код", got)
        self.assertIn("int N1 __in __bits(8);", got)
        self.assertIn("void main", got)
        self.assertIn("RES = N1 + 1;", got)

    def test_mpc_bold_and_bullet_headings_removed(self):
        for heading in ("**Код**:", "- Решение:", "`Code`:"):
            with self.subTest(heading=heading):
                text = (
                    "int N1 __in __bits(8);\nint RES __out __bits(8);\n\n"
                    f"{heading}\n\nvoid main() {{\n    RES = N1 + 1;\n}}\n"
                )
                got = self._c(text, ".mpc")
                self.assertNotIn("Код", got)
                self.assertNotIn("Code", got)
                self.assertNotIn("Решение", got)
                self.assertIn("RES = N1 + 1;", got)

    def test_mpc_heading_with_parentheses_removed(self):
        text = (
            "int N1 __in __bits(8);\nint RES __out __bits(8);\n\n"
            "Функция main():\n\nvoid main() {\n    RES = N1 + 1;\n}\n"
        )
        got = self._c(text, ".mpc")
        self.assertNotIn("Функция", got)
        self.assertIn("RES = N1 + 1;", got)

    def test_asm_single_word_heading_removed(self):
        text = (
            "jmp begin\nx dw 1\nbegin:\nmov ax, x\nКод:\njmp ends\nends:\n;$E\n"
        )
        got = self._c(text, ".i86")
        self.assertNotIn("Код", got)
        self.assertIn("mov ax, x", got)
        self.assertTrue(got.rstrip().endswith(";$E"))

    def test_asm_markdown_and_bullet_heading_removed(self):
        for heading in ("**Код**:", "- Solution:"):
            with self.subTest(heading=heading):
                text = (
                    "jmp begin\nx dw 1\nbegin:\nmov ax, x\n"
                    f"{heading}\njmp ends\nends:\n;$E\n"
                )
                got = self._c(text, ".i86")
                self.assertNotIn("Код", got)
                self.assertNotIn("Solution", got)
                self.assertIn("mov ax, x", got)

    def test_asm_conditional_jump_target_named_like_heading_kept(self):
        text = (
            "jmp begin\nx dw 1\nbegin:\nmov ax, x\nje Code\nCode:\n"
            "mov bx, 2\njmp ends\nends:\n;$E\n"
        )
        got = self._c(text, ".i86")
        self.assertIn("je Code", got)
        self.assertIn("Code:", got)

    def test_relaxed_removes_heading_but_keeps_prose_sentence(self):
        from ai.services.code_carver import extract_mpa_c
        text = (
            "int N1 __in __bits(8);\nКод:\n"
            "Here the model reasons at length in plain English.\n"
            "void main() {\nN1 = 1;\n}\n"
        )
        strict = extract_mpa_c(text)
        relaxed = extract_mpa_c(text, relaxed=True)
        self.assertNotIn("Код", strict)
        self.assertNotIn("Код", relaxed)
        self.assertIn("N1 = 1;", relaxed)
        # relaxed по-прежнему НЕ выбрасывает обычную прозу внутри окна.
        self.assertIn("Here the model reasons", relaxed)

    def test_asm_relaxed_removes_heading(self):
        from ai.services.code_carver import extract_asm_i86
        text = "jmp begin\nx dw 1\nbegin:\nmov ax, x\nCode:\njmp ends\nends:\n;$E\n"
        got = extract_asm_i86(text, relaxed=True)
        self.assertNotIn("Code:", got)
        self.assertIn("mov ax, x", got)

    def test_trailing_heading_removed(self):
        from ai.services.code_carver import (
            _is_trailing_prose, strip_prose_heading_lines,
        )
        self.assertTrue(_is_trailing_prose("Код:"))
        self.assertFalse(_is_trailing_prose("loop_start:"))
        self.assertEqual(
            strip_prose_heading_lines("mov ax, x\nCode:\nmov bx, y"),
            "mov ax, x\nmov bx, y",
        )

    def test_heading_in_generic_fence_removed(self):
        text = "```pascal\nКод:\nprogram a;\nbegin\nwriteln(1);\nend.\n```\n"
        self.assertEqual(
            self._c(text, ".pas"),
            "program a;\nbegin\nwriteln(1);\nend.",
        )

    def test_all_heading_candidate_returns_empty(self):
        from ai.services.code_carver import strip_prose_heading_lines
        self.assertEqual(strip_prose_heading_lines("Код:\nРешение:"), "")
        self.assertEqual(self._c("Код:\nРешение:", ".mpc"), "")

class CommentSpanScannerTests(SimpleTestCase):
    """Сканер комментариев/строк: кавычки важнее открывателей комментария."""

    def test_c_comment_opener_inside_string_is_not_comment(self):
        from ai.services.code_carver import _scan_comment_spans
        scan = _scan_comment_spans(['printf("/*");', "int x = 1; // {", "/* { } */"], ".c")
        self.assertIn("printf(", scan.blanked[0])
        self.assertNotIn("/*", scan.blanked[0])
        self.assertIn("int x = 1;", scan.blanked[1])
        self.assertNotIn("{", scan.blanked[1])
        self.assertEqual(scan.span_lines, frozenset({2}))

    def test_pascal_doubled_quote_and_brace_in_string(self):
        from ai.services.code_carver import _scan_comment_spans
        scan = _scan_comment_spans(["writeln('it''s { ok }');"], ".pas")
        self.assertEqual(scan.span_lines, frozenset())
        self.assertNotIn("{", scan.blanked[0])

    def test_verilog_apostrophe_is_based_literal_not_string(self):
        from ai.services.code_carver import _scan_comment_spans
        scan = _scan_comment_spans(["assign y = 4'b1010; // note"], ".v")
        self.assertIn("4'b1010", scan.blanked[0])
        self.assertNotIn("note", scan.blanked[0])

    def test_python_hash_inside_string_is_not_comment(self):
        from ai.services.code_carver import _scan_comment_spans
        scan = _scan_comment_spans(['s = "# not comment"', "x = 1  # real"], ".py")
        self.assertNotIn("#", scan.blanked[0])
        self.assertIn("x = 1", scan.blanked[1])
        self.assertNotIn("real", scan.blanked[1])

    def test_unclosed_block_extends_to_eof(self):
        from ai.services.code_carver import _scan_comment_spans
        scan = _scan_comment_spans(["/* start", "still comment", "end */"], ".c")
        self.assertEqual(scan.span_lines, frozenset({0, 1, 2}))

class AllLanguageExtractionTests(SimpleTestCase):
    """Выкусывание кода для ВСЕХ расширений решения (SOLVE_EXTENSION_CHOICES).

    Регрессии: многострочные комментарии/докстринги считались прозой и
    теряли код; ключевые слова Verilog/Java/Python/Pascal не были маркерами,
    из-за чего выбрасывались `endmodule`, порт-листы и заголовки функций.
    """

    # ext -> (метка фенса, ровно код)
    SAMPLES = {
        ".py": ("python", "def add(a, b):\n    return a + b"),
        ".c": ("c", "#include <stdio.h>\nint main(void) {\n    return 0;\n}"),
        ".cpp": ("cpp", "#include <iostream>\nint main() {\n    return 0;\n}"),
        ".java": (
            "java",
            "public class Main {\n    public static void main(String[] args) {\n"
            "        System.out.println(1);\n    }\n}",
        ),
        ".pas": ("pascal", "program Sum;\nvar a: integer;\nbegin\n  writeln(a);\nend."),
        ".v": ("verilog", "module m(input a, output b);\n    assign b = a;\nendmodule"),
        ".mpc": (
            "c",
            "int N1 __in __bits(8);\nint RES __out __bits(8);\n"
            "void main() {\n    RES = N1 + 1;\n}",
        ),
        ".i86": (
            "asm",
            "jmp begin\nx dw 1\nbegin:\nmov ax, x\nadd ax, 2\njmp ends\n"
            "ends:\njmp ends ;$E",
        ),
        ".asm": (
            "asm",
            "jmp begin\nx dw 1\nbegin:\nmov ax, x\nadd ax, 2\njmp ends\n"
            "ends:\njmp ends ;$E",
        ),
    }

    def _c(self, text, ext):
        from ai.runners.arm_runner import _extract_code_from_response
        return _extract_code_from_response(text, file_extension=ext).strip()

    def _assert_exact(self, got, expected, ext):
        self.assertEqual(
            [line.rstrip() for line in got.splitlines()],
            [line.rstrip() for line in expected.splitlines()],
            msg=f"ext={ext}",
        )

    def test_fenced_heading_all_languages(self):
        for ext, (lang, code) in self.SAMPLES.items():
            with self.subTest(ext=ext):
                text = f"Вот решение:\n```{lang}\nКод:\n{code}\n```\nГотово!"
                self._assert_exact(self._c(text, ext), code, ext)

    def test_unfenced_prose_all_languages(self):
        for ext, (_lang, code) in self.SAMPLES.items():
            with self.subTest(ext=ext):
                text = f"Вот решение:\n{code}\nГотово!"
                self._assert_exact(self._c(text, ext), code, ext)

    def test_mid_fence_heading_all_languages(self):
        for ext, (lang, code) in self.SAMPLES.items():
            with self.subTest(ext=ext):
                lines = code.splitlines()
                mid = max(1, len(lines) // 2)
                broken = "\n".join(lines[:mid] + ["Код:"] + lines[mid:])
                text = f"```{lang}\n{broken}\n```"
                self._assert_exact(self._c(text, ext), code, ext)

    def test_verilog_port_list_and_endmodule_preserved(self):
        code = (
            "module top(\n"
            "    input wire clk,\n"
            "    input wire rst,\n"
            "    input wire [7:0] a,\n"
            "    output reg [7:0] y\n"
            ");\n"
            "always @(posedge clk) begin\n"
            "    if (rst) y <= 8'b0;\n"
            "    else y <= a;\n"
            "end\n"
            "endmodule"
        )
        self._assert_exact(self._c(code, ".v"), code, ".v")

    def test_c_family_block_comment_preserved(self):
        for ext in (".c", ".cpp", ".java"):
            with self.subTest(ext=ext):
                code = (
                    "/* Считает сумму.\n"
                    "   Вторая строка. */\n"
                    "#include <stdio.h>\n"
                    "int main(void) {\n"
                    "    return 0;\n"
                    "}"
                )
                self._assert_exact(self._c(code, ext), code, ext)
        code_v = (
            "/* Модуль сумматора.\n"
            "   Вторая строка. */\n"
            "module adder(input a, output b);\n"
            "    assign b = a;\n"
            "endmodule"
        )
        self._assert_exact(self._c(code_v, ".v"), code_v, ".v")

    def test_python_docstring_preserved(self):
        code = (
            '"""\n'
            "Вычисляет сумму.\n"
            "Вторая строка.\n"
            '"""\n'
            "def add(a, b):\n"
            "    return a + b"
        )
        self._assert_exact(self._c(code, ".py"), code, ".py")

    def test_pascal_brace_and_paren_comments_preserved(self):
        code_brace = (
            "{ Сумма двух чисел. }\n"
            "program Sum;\n"
            "begin\n"
            "  writeln(1);\n"
            "end."
        )
        self._assert_exact(self._c(code_brace, ".pas"), code_brace, ".pas")
        code_paren = (
            "(* Сумма двух чисел. *)\n"
            "program Sum;\n"
            "begin\n"
            "  writeln(1);\n"
            "end."
        )
        self._assert_exact(self._c(code_paren, ".pas"), code_paren, ".pas")

    def test_cmpa_block_comment_preserved(self):
        from ai.services.code_carver import extract_mpa_c
        code = (
            "int N1 __in __bits(8);\n"
            "int RES __out __bits(8);\n"
            "/* Комментарий\n"
            "   про алгоритм. */\n"
            "void main() {\n"
            "    RES = N1 + 1;\n"
            "}"
        )
        self._assert_exact(self._c(code, ".mpc"), code, ".mpc")
        self._assert_exact(extract_mpa_c(code), code, ".mpc")
        # `}` внутри комментария не закрывает окно программы.
        with_brace = code.replace("про алгоритм.", "про алгоритм }.")
        self._assert_exact(self._c(with_brace, ".mpc"), with_brace, ".mpc")

    def test_async_python_preserved(self):
        from ai.services.code_carver import _is_prose_heading_line
        for line in (
            "async def fetch(url):",
            "async for item in gen():",
            "async with lock:",
        ):
            with self.subTest(line=line):
                self.assertFalse(_is_prose_heading_line(line))
        self.assertTrue(_is_prose_heading_line("Async operations:"))
        code = (
            "import asyncio\n"
            "async def fetch(url):\n"
            "    return url\n"
            "async def main():\n"
            "    async with asyncio.TaskGroup() as tg:\n"
            '        tg.create_task(fetch("x"))\n'
            "    async for item in gen():\n"
            "        print(item)"
        )
        self._assert_exact(self._c(code, ".py"), code, ".py")

    def test_commented_code_not_prose(self):
        from ai.services.code_carver import _looks_like_prose
        pas = (
            "program Demo;\n"
            "var i: integer;\n"
            "begin\n"
            "  { for i := 1 to 10 do }\n"
            "  writeln(i);\n"
            "end."
        )
        self.assertFalse(_looks_like_prose(pas, ".pas"))
        self._assert_exact(self._c(pas, ".pas"), pas, ".pas")
        py = "def main():\n    # for value in items:\n    return 1"
        self.assertFalse(_looks_like_prose(py, ".py"))
        self._assert_exact(self._c(py, ".py"), py, ".py")

    def test_heading_like_line_inside_comment_preserved(self):
        from ai.services.code_carver import strip_prose_heading_lines
        code = "/*\n * Input signals:\n * Код:\n */\nint main(void) {\n    return 0;\n}"
        self.assertEqual(strip_prose_heading_lines(code, ".c"), code)

    def test_snake_case_identifiers_not_prose(self):
        from ai.services.code_carver import _looks_like_prose
        code = (
            "def is_valid(has_flag):\n"
            "    if is_valid(has_flag):\n"
            "        return has_flag\n"
            "    return can_run()"
        )
        self.assertFalse(_looks_like_prose(code))

    def test_french_prose_rejected(self):
        from ai.services.code_carver import _looks_like_prose
        prose = "Le programme doit calculer la somme des éléments du tableau. " * 3
        self.assertTrue(_looks_like_prose(prose))

class ArmVerdictFixCommandTests(TestCase):
    """fix_arm_verdicts: пересчёт вердиктов по dl_comment (dry-run/commit)."""

    @staticmethod
    def _make_row(run, **kw):
        from ai.models import AIModelTestResult
        return AIModelTestResult.objects.create(
            run=run, model_key=kw.get("model_key", "M"), model_title=kw.get("model_key", "M"),
            verdict=kw.get("verdict", "solved"),
            dl_comment=kw.get("dl_comment", ""),
            code=kw.get("code", "jmp begin\nEnds:\njmp Ends ;$E"),
            status=kw.get("status", "ok"),
        )

    def setUp(self):
        from django.contrib.auth import get_user_model
        from ai.models import AIModelTestRun
        self.run = AIModelTestRun.objects.create(
            run_id="verdict-fix-1", run_type=AIModelTestRun.RUN_TYPE_BATCH)

    def test_dry_run_touches_nothing(self):
        from django.core.management import call_command
        self._make_row(self.run, verdict="solved", dl_comment="[test1]: Ошибка компиляции: Ошибка синтаксиса (строка 1): junk.", model_key="M1")
        call_command("fix_arm_verdicts")
        row = self.run.results.first()
        self.assertEqual(row.verdict, "solved")
        self.assertEqual(row.status, "ok")

    def test_commit_fixes_compile_error_solved(self):
        from django.core.management import call_command
        self._make_row(self.run, verdict="solved", dl_comment="[test1]: Ошибка компиляции: junk.", model_key="M2")
        good = self._make_row(self.run, verdict="solved", dl_comment="[test1]: Все тесты пройдены.", model_key="M3")
        call_command("fix_arm_verdicts", commit=True)
        bad = self.run.results.get(model_key="M2")
        self.assertEqual(bad.verdict, "failed")
        self.assertEqual(bad.status, "error")
        good.refresh_from_db()
        self.assertEqual(good.verdict, "solved")

    def test_empty_comment_untouched(self):
        from django.core.management import call_command
        self._make_row(self.run, verdict="solved", dl_comment="")
        call_command("fix_arm_verdicts", commit=True)
        row = self.run.results.first()
        self.assertEqual(row.verdict, "solved")  # пустую не трогаем

class ReextractArmCodesCommandTests(TestCase):
    """reextract_arm_codes: восстановление кода по сырому ответу;
    solved не трогает; мусор без маркеров языка в code не пишет."""

    def setUp(self):
        from ai.models import AIModelTestRun
        self.run = AIModelTestRun.objects.create(
            run_id="reextract-1", run_type=AIModelTestRun.RUN_TYPE_BATCH)

    @staticmethod
    def _raw_real():
        return ("Вот решение:\n```asm\njmp begin\nn dw 5\nb dw 3\na dw 0\n\n"
                "begin:\nmov ax, b\nadd ax, n\nmov a, ax\nEnds:\njmp Ends ;$E\n```\nУдачи!")

    def _make(self, model_key, verdict, raw, code="", ext=".i86"):
        from ai.models import AIModelTestResult
        return AIModelTestResult.objects.create(
            run=self.run, model_key=model_key, model_title=model_key,
            verdict=verdict, raw_response=raw, code=code,
            dl_comment="Не удалось извлечь код из ответа модели",
            file_extension_snapshot=ext,
        )

    def test_commit_fills_missing_code_skips_solved_and_junk(self):
        from django.core.management import call_command
        from ai.models import AIModelTestResult
        missing = self._make("A1", "failed", self._raw_real())
        solved = self._make("A2", "solved", self._raw_real(), code="")
        junk = self._make("A3", "failed", "window.HYDRATION_INIT_STATE={}\n", code="", ext=".mpc")
        call_command("reextract_arm_codes", run_ids=[self.run.pk], commit=True)
        missing.refresh_from_db()
        solved.refresh_from_db()
        junk.refresh_from_db()
        self.assertIn("jmp Ends ;$E", missing.code)
        self.assertEqual(solved.code, "")   # solved не трогаем
        self.assertEqual(junk.code, "")     # мусор в code не пишется

    def test_dry_run_writes_nothing(self):
        from django.core.management import call_command
        missing = self._make("B1", "failed", self._raw_real())
        call_command("reextract_arm_codes", run_ids=[self.run.pk])
        missing.refresh_from_db()
        self.assertEqual(missing.code, "")

class BatchRunNameTests(_AdminViewRequestMixin, TestCase):
    """Названия прогонов: воркер пишет run_name прямо в AIModelTestRun,
    журналы и таблица «Последние пакетные решения» читают его с прогона
    (run_name_for); для старых прогонов — фолбэк на run_params."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="runname", password="x")

    def _run_batch_with_name(self, run_id, run_name):
        """Прогон batch-воркера синхронно с run_name (как в IntegrationTests)."""
        import time as _t
        from ai.runners import arm_runner
        from ai.models import Task

        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=lang)
        t1 = Task.objects.create(
            node_id=7001, task_id=7101, name="A", statement="x",
            topic=topic, programming_language=lang, file_extension=".pas",
        )

        async def fake_handler(messages, conv_id):
            return ("program a; begin writeln(1); end.", 12)

        ordered_models = [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}]
        dl_ok = lambda sid, node_id, code, ext, **kw: {
            "verdict": "solved", "comment": "ok", "submit_error": "",
            "queue_id": 1, "code_sent": code,
        }
        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1,
            "total_pairs": 1, "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "FakeModel", "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", dl_ok):
                arm_runner._run_batch_job_worker(
                    run_id, [t1.node_id], ordered_models, self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True, run_name=run_name,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        return AIRequestLog.objects.get(message=f"Batch solve run {run_id}")

    def test_worker_writes_run_name_and_journals_read_it(self):
        """Воркер пишет run_name в AIModelTestRun; журналы и таблица
        «Последние пакетные решения» читают название с прогона."""
        from ai.admin.request_logs import (
            _build_batch_log_snapshot,
            build_recent_batch_rows,
            build_recent_log_rows,
            run_name_for,
        )
        from ai.models import AIModelTestRun

        run_id = "b" * 32
        log = self._run_batch_with_name(run_id, "Неделя 3")

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.run_name, "Неделя 3")
        self.assertEqual(run_name_for(run), "Неделя 3")

        request = RequestFactory().get("/ai/admin/")
        request.user = get_user_model().objects.create_user(
            username="runname-su", password="x", is_superuser=True, is_staff=True,
        )
        batch_rows = build_recent_batch_rows(request)["recent_batch_runs"]
        self.assertEqual(batch_rows[0]["run_name"], "Неделя 3")
        self.assertEqual(batch_rows[0]["run_status_display"], "Выполнен")
        # Пакетная строка журнала — в ОБЩЕМ списке (одна таблица журнала).
        log_data = build_recent_log_rows(request)
        log_rows = log_data["recent_logs"]
        self.assertEqual(len(log_rows), 1)
        self.assertTrue(log_rows[0]["is_batch"])
        self.assertEqual(log_rows[0]["run_name"], "Неделя 3")
        self.assertEqual(log_rows[0]["run_status_display"], "Выполнен")

        snapshot = _build_batch_log_snapshot(log)
        self.assertEqual(snapshot["run_name"], "Неделя 3")
        self.assertEqual(snapshot["run_status"], "completed")

    def test_worker_without_run_name_writes_nothing(self):
        from ai.admin.request_logs import run_name_for
        from ai.models import AIModelTestRun

        run_id = "c" * 32
        self._run_batch_with_name(run_id, "")
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.run_name, "")
        self.assertEqual(run_name_for(run), "—")
        self.assertEqual(run_name_for(None), "—")

    def test_batch_row_shows_full_name(self):
        """«Кто отправлял» в таблице «Последние пакетные решения» — ФИО
        (user_full_name), а не технический логин; при пустом ФИО — логин."""
        from ai.admin.request_logs import build_recent_batch_rows

        run_id = "d" * 32
        log = self._run_batch_with_name(run_id, "Неделя 4")
        AIRequestLog.objects.filter(pk=log.pk).update(
            username="ivanov_ii", user_full_name="Иванов Иван Иванович",
        )
        request = RequestFactory().get("/ai/admin/")
        request.user = get_user_model().objects.create_user(
            username="fname-su", password="x", is_superuser=True, is_staff=True,
        )
        rows = build_recent_batch_rows(request)["recent_batch_runs"]
        row = next(r for r in rows if r["id"] == log.id)
        self.assertEqual(row["sender_display"], "Иванов Иван Иванович")

        AIRequestLog.objects.filter(pk=log.pk).update(user_full_name="")
        rows = build_recent_batch_rows(request)["recent_batch_runs"]
        row = next(r for r in rows if r["id"] == log.id)
        self.assertEqual(row["sender_display"], "ivanov_ii")

    def test_recent_batch_rows_are_lazy(self):
        """Строки «Последних пакетных решений» лёгкие: полные снапшоты
        (тексты решений) в HTML страницы больше не встраиваются — только
        шапка + count-агрегат + snapshot_url для ленивой загрузки AJAX-ом.
        Иначе большой прогон раздувал страницу настроек до ~6 МБ."""
        from ai.admin.request_logs import build_recent_batch_rows

        run_id = "e" * 32
        log = self._run_batch_with_name(run_id, "Неделя 5")
        request = RequestFactory().get("/ai/admin/")
        request.user = get_user_model().objects.create_user(
            username="lazy-su", password="x", is_superuser=True, is_staff=True,
        )
        rows = build_recent_batch_rows(request)["recent_batch_runs"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotIn("snapshot", row)
        self.assertNotIn("json_id", row)
        self.assertEqual(row["snapshot_url"], f"/ai/admin/ai/request_logs/{log.id}/batch-snapshot/")
        self.assertEqual(row["run_name"], "Неделя 5")
        # Count-агрегат по результатам прогона (1 задача × 1 модель, solved).
        self.assertEqual(row["total_pairs"], 1)
        self.assertEqual(row["solved"], 1)
        self.assertEqual(row["failed"], 0)
        self.assertEqual(row["file_extension"], ".pas")

    def test_batch_snapshot_endpoint(self):
        """AJAX-снапшот прогона: суперюзеру — 200 с JSON снапшота;
        не-батч запись журнала — 404; без доступа к журналу — 403.
        Вьюха зовётся напрямую (site-level has_permission в ai_admin_site
        требует внешний DLSID — это проверяется уровнем выше, см.
        _AdminViewRequestMixin)."""
        from ai.admin.request_logs import admin_batch_snapshot_view
        from ai.models import AIRequestLog

        run_id = "f" * 32
        log = self._run_batch_with_name(run_id, "Неделя 6")
        su = get_user_model().objects.create_user(
            username="snap-su", password="x", is_superuser=True, is_staff=True,
        )
        url = f"/ai/admin/ai/request_logs/{log.id}/batch-snapshot/"

        request = self._admin_request(su, path=url)
        response = admin_batch_snapshot_view(request, log_id=log.id)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["run_name"], "Неделя 6")
        self.assertEqual(data["run_status"], "completed")
        self.assertEqual(data["run_id"], run_id)
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["report"]["solved"], 1)

        # Не-батч запись журнала (обычный чат) — снапшота нет → 404.
        plain = AIRequestLog.objects.create(
            source=AIRequestLog.SOURCE_HTTP, mode=AIRequestLog.MODE_CHAT,
            sent_at=timezone.now(), message="привет",
        )
        request = self._admin_request(su, path=f"/ai/admin/ai/request_logs/{plain.id}/batch-snapshot/")
        response = admin_batch_snapshot_view(request, log_id=plain.id)
        self.assertEqual(response.status_code, 404)

        # Без доступа к журналу (аноним) — 403 от самой вьюхи.
        from django.contrib.auth.models import AnonymousUser
        request = self._admin_request(AnonymousUser(), path=url)
        response = admin_batch_snapshot_view(request, log_id=log.id)
        self.assertEqual(response.status_code, 403)

    def test_snapshot_from_test_run_carries_run_name(self):
        """Снапшот страницы прогона берёт run_name с прогона (фолбэк —
        run_params для прогонов, созданных до колонки)."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        run = AIModelTestRun.objects.create(
            run_id="a" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
            run_name="Неделя 3",
        )
        snapshot = arm_runner._snapshot_from_test_run(run)
        self.assertEqual(snapshot["run_name"], "Неделя 3")

        legacy = AIModelTestRun.objects.create(
            run_id="d" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
            run_params={"run_name": "Старый прогон"},
        )
        self.assertEqual(arm_runner._snapshot_from_test_run(legacy)["run_name"], "Старый прогон")

class BatchRunStatusDisplayTests(SimpleTestCase):
    """Маппинг статуса batch-прогона в журналах: только «Выполнен»/«Прерван»
    (+ переходное «Выполняется…»); неизвестный статус — пусто (шаблоны
    падают на статус записи журнала). AIRequestLog.status в БД не меняется."""

    def test_status_mapping(self):
        from ai.admin.request_logs import batch_run_status_display
        self.assertEqual(batch_run_status_display("completed"), "Выполнен")
        self.assertEqual(batch_run_status_display("cancelled"), "Прерван")
        self.assertEqual(batch_run_status_display("failed"), "Прерван")
        self.assertEqual(batch_run_status_display("running"), "Выполняется…")
        self.assertEqual(batch_run_status_display(""), "")
        self.assertEqual(batch_run_status_display("weird"), "")

class BatchRunStatusPausedDisplayTests(SimpleTestCase):
    """Пауза batch-прогона — «Пауза» в журнале и «Настройке ИИ» (2026-10)."""

    def test_status_mapping(self):
        from ai.admin.request_logs import batch_run_status_display
        from ai.models import AIModelTestRun
        self.assertEqual(batch_run_status_display(AIModelTestRun.STATUS_PAUSED), "Пауза")

class PinnedBatchRunsTests(TestCase):
    """«Закреплённые пакетные решения»: ★ из журнала/настроек, страница
    /ai/admin/pinned-runs/, права как у журнала, только завершённые прогоны."""

    def setUp(self):
        from ai.models import AIModelTestRun
        from ai.admin.pinned import (
            PINNED_RUNS_URL,
            admin_pinned_run_toggle_view,
            admin_pinned_runs_view,
        )
        self.pin_url_prefix = PINNED_RUNS_URL
        self.toggle_view = admin_pinned_run_toggle_view
        self.page_view = admin_pinned_runs_view
        self.run_id = "a" * 32
        self.operator = get_user_model().objects.create_superuser(
            username="pin_admin", password="x", email="p@t.com",
        )
        self.other = get_user_model().objects.create_superuser(
            username="pin_other", password="x", email="o@t.com",
        )
        self.log = AIRequestLog.objects.create(
            user=self.operator, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.plain_log = AIRequestLog.objects.create(
            user=self.operator, source="websocket", mode="chat",
            message="hello", status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1450,
        )
        AIModelTestRun  # noqa: keep import visible

    def _post(self, url, user):
        request = RequestFactory().post(url)
        request.user = user
        # each_context → guest_mode читает request.session.
        SessionMiddleware(lambda req: None).process_request(request)
        return request

    def test_toggle_pin_and_unpin(self):
        resp = self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)["pinned"])
        self.assertEqual(AIPinnedBatchRun.objects.filter(user=self.operator, log=self.log).count(), 1)

        resp = self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.assertFalse(json.loads(resp.content)["pinned"])
        self.assertFalse(AIPinnedBatchRun.objects.filter(user=self.operator, log=self.log).exists())

    def test_toggle_rejects_non_batch_log(self):
        resp = self.toggle_view(self._post(f"/x/{self.plain_log.id}/pin/", self.operator), self.plain_log.id)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(AIPinnedBatchRun.objects.exists())

    def test_toggle_rejects_running_run(self):
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(run_id=self.run_id).update(status=AIModelTestRun.STATUS_RUNNING)
        resp = self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(AIPinnedBatchRun.objects.exists())

    def test_toggle_rejects_missing_run(self):
        ghost = AIRequestLog.objects.create(
            user=self.operator, source="arm", mode="batch_solve",
            message=f"Batch solve run {'b' * 32}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        resp = self.toggle_view(self._post(f"/x/{ghost.id}/pin/", self.operator), ghost.id)
        self.assertEqual(resp.status_code, 400)

    def test_page_shows_pins_in_pin_order(self):
        from ai.models import AIModelTestRun
        run2 = "c" * 32
        log2 = AIRequestLog.objects.create(
            user=self.other, source="arm", mode="batch_solve",
            message=f"Batch solve run {run2}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        AIModelTestRun.objects.create(
            run_id=run2, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1451,
        )
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.toggle_view(self._post(f"/x/{log2.id}/pin/", self.operator), log2.id)

        request = RequestFactory().get(self.pin_url_prefix)
        request.user = self.operator
        SessionMiddleware(lambda req: None).process_request(request)
        resp = self.page_view(request)
        self.assertEqual(resp.status_code, 200)
        rows = resp.context_data["rows"]
        self.assertEqual([r["id"] for r in rows], [log2.id, self.log.id])
        self.assertTrue(all(r["pinned"] for r in rows))

    def test_page_lists_other_users_pins_with_authors(self):
        """Общий вид: закрепления чужих пользователю видны, автор показан,
        is_own различает своё/чужое; открепить можно только своё."""
        run2 = "d" * 32
        log2 = AIRequestLog.objects.create(
            user=self.operator, source="arm", mode="batch_solve",
            message=f"Batch solve run {run2}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.create(
            run_id=run2, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1452,
        )
        # Чужое закрепление (other закрепляет лог, который ведёт оператор)…
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.other), self.log.id)
        # …и своё.
        self.toggle_view(self._post(f"/x/{log2.id}/pin/", self.operator), log2.id)

        request = RequestFactory().get(self.pin_url_prefix)
        request.user = self.operator
        SessionMiddleware(lambda req: None).process_request(request)
        resp = self.page_view(request)
        rows_by_id = {r["id"]: r for r in resp.context_data["rows"]}
        self.assertIn(self.log.id, rows_by_id)
        self.assertIn(log2.id, rows_by_id)
        foreign = rows_by_id[self.log.id]
        own = rows_by_id[log2.id]
        self.assertFalse(foreign["is_own"])
        self.assertTrue(own["is_own"])
        self.assertIn("pin_other", foreign["pin_authors"])
        # Суперюзер: скупа «только свои» нет — чужой прогон раскрывается.
        self.assertTrue(foreign["snapshot_url"])

    def test_page_for_prompt_developer_keeps_foreign_snapshot(self):
        """Общий список виден и разработчику промтов, и смотреть результаты
        ЧУЖИХ закреплённых прогонов он может (ТЗ 2026-10-19: закреплённые
        решения — общая витрина): snapshot_url остаётся; открепить чужое
        он всё равно не может (is_own=false; toggle — только свои записи)."""
        pd_user = get_user_model().objects.create_user(
            username="pin_pd", password="x",
        )
        make_prompt_developer(pd_user)
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)

        request = RequestFactory().get(self.pin_url_prefix)
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = self.page_view(request)
        self.assertEqual(resp.status_code, 200)
        rows = resp.context_data["rows"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["is_own"])
        self.assertIn("pin_admin", rows[0]["pin_authors"])
        self.assertEqual(
            rows[0]["snapshot_url"],
            f"/ai/admin/ai/request_logs/{self.log.id}/batch-snapshot/",
        )

    def test_snapshot_serves_foreign_pinned_log_to_prompt_dev(self):
        """Снапшот-эндпоинт: чужой ЗАКРЕПЛЁННЫЙ прогон промпт-разработчику
        отдаётся (200 + results), незакреплённый чужой — 404 (скуп «только
        свои» журнала на него больше не распространяется только при закреплении)."""
        from ai.admin.request_logs import admin_batch_snapshot_view
        from ai.models import AIModelTestResult, AIModelTestRun

        run2 = "b" * 32
        log2 = AIRequestLog.objects.create(
            user=self.operator, source="arm", mode="batch_solve",
            message=f"Batch solve run {run2}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        AIModelTestRun.objects.create(
            run_id=run2, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1451,
        )
        AIModelTestResult.objects.create(
            run=AIModelTestRun.objects.get(run_id=run2),
            model_key="FakeModel", model_title="FakeModel",
            status=AIModelTestResult.STATUS_OK, verdict="solved",
            raw_response="jmp begin", code="jmp begin",
        )

        pd_user = get_user_model().objects.create_user(
            username="snap_pd", password="x",
        )
        make_prompt_developer(pd_user)

        # Не закреплённый чужой прогон — скуп прячет → 404.
        request = RequestFactory().get(f"/ai/admin/ai/request_logs/{log2.id}/batch-snapshot/")
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = admin_batch_snapshot_view(request, log_id=log2.id)
        self.assertEqual(resp.status_code, 404)

        # Закрепили (оператор) — теперь витрина: 200 с полным снапшотом.
        self.toggle_view(self._post(f"/x/{log2.id}/pin/", self.operator), log2.id)
        request = RequestFactory().get(f"/ai/admin/ai/request_logs/{log2.id}/batch-snapshot/")
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = admin_batch_snapshot_view(request, log_id=log2.id)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["run_id"], run2)
        self.assertEqual(len(data["results"]), 1)

    def test_snapshot_404_for_pinned_non_batch_log(self):
        """Закрепление гарантирует только видимость снапшота чужому промпт-
        разработчику; не-батч запись журнала (чат) — 404 даже закреплённой."""
        from ai.admin.request_logs import admin_batch_snapshot_view

        AIPinnedBatchRun.objects.create(user=self.operator, log=self.plain_log)
        pd_user = get_user_model().objects.create_user(
            username="snap_pd2", password="x",
        )
        make_prompt_developer(pd_user)
        request = RequestFactory().get(f"/ai/admin/ai/request_logs/{self.plain_log.id}/batch-snapshot/")
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = admin_batch_snapshot_view(request, log_id=self.plain_log.id)
        self.assertEqual(resp.status_code, 404)

    def test_page_requires_logs_access(self):
        outsider = get_user_model().objects.create_user(username="pin_nobody", password="x")
        request = RequestFactory().get(self.pin_url_prefix)
        request.user = outsider
        SessionMiddleware(lambda req: None).process_request(request)
        resp = self.page_view(request)
        self.assertEqual(resp.status_code, 403)

    def test_journal_row_contexts_carry_pinned_flag(self):
        from ai.admin.request_logs import _batch_log_row_contexts
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        contexts = _batch_log_row_contexts([self.log], user=self.operator)
        self.assertTrue(contexts[self.log.pk]["pinned"])
        contexts = _batch_log_row_contexts([self.log], user=self.other)
        self.assertFalse(contexts[self.log.pk]["pinned"])

    def test_pinned_foreign_log_detail_and_xlsx_open_to_prompt_dev(self):
        """Закреплённый чужой лог — общая витрина не только снапшотом:
        «Детали →» (детальная страница) и XLSX по log_id отдаются
        промпт-разработчику, а не 403 «Доступны только собственные запросы»
        (ТЗ 2026-10-19). Незакреплённый чужой лог по-прежнему 403."""
        from ai.admin.request_logs import (
            admin_request_log_detail_view,
            admin_request_log_xlsx_view,
        )

        pd_user = get_user_model().objects.create_user(username="det_pd", password="x")
        make_prompt_developer(pd_user)

        def _get(view, log_id):
            request = RequestFactory().get(f"/x/{log_id}/")
            request.user = pd_user
            SessionMiddleware(lambda req: None).process_request(request)
            return view(request, log_id=log_id)

        # Чужой незакреплённый лог — по-прежнему 403.
        self.assertEqual(_get(admin_request_log_detail_view, self.log.id).status_code, 403)

        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.assertEqual(_get(admin_request_log_detail_view, self.log.id).status_code, 200)
        # XLSX: у setUp-прогона нет пар — 404 «В прогоне нет результатов»;
        # важно, что это НЕ 403 «Доступны только собственные запросы».
        resp = _get(admin_request_log_xlsx_view, self.log.id)
        self.assertNotEqual(resp.status_code, 403)
        self.assertNotIn("только собственные", resp.content.decode(errors="ignore"))

    def test_pinned_foreign_log_not_resendable_by_prompt_dev(self):
        """Закрепление открывает только ЧТЕНИЕ чужого прогона: resend
        (мутация, перезапуск модели) на чужой закреплённый лог — 403,
        как и раньше (allow_pinned=False в resend/rerun)."""
        from ai.admin.request_logs import resend_request_view, rerun_arm_batch_view

        pd_user = get_user_model().objects.create_user(username="pd_mute", password="x")
        make_prompt_developer(pd_user)
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)

        request = RequestFactory().post(f"/x/{self.log.id}/resend/")
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = resend_request_view(request, log_id=self.log.id)
        self.assertEqual(resp.status_code, 403)

        request = RequestFactory().post(f"/x/{self.log.id}/rerun-arm/")
        request.user = pd_user
        SessionMiddleware(lambda req: None).process_request(request)
        resp = rerun_arm_batch_view(request, log_id=self.log.id)
        self.assertEqual(resp.status_code, 403)

    def test_tabs_split_batch_pins_by_language(self):
        """4 вкладки: batch-пин с CMPA → «Реши задачу» С-МПА, с i86 → АСМ."""
        from ai.models import AIModelTestRun

        self.log.programming_language_name = "CMPA"
        self.log.save(update_fields=["programming_language_name"])
        asm_run = "e" * 32
        asm_log = AIRequestLog.objects.create(
            user=self.operator, source="arm", mode="batch_solve",
            message=f"Batch solve run {asm_run}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            programming_language_name="Ассемблер i86",
        )
        AIModelTestRun.objects.create(
            run_id=asm_run, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            programming_language_name="Ассемблер i86",
        )
        self.toggle_view(self._post(f"/x/{self.log.id}/pin/", self.operator), self.log.id)
        self.toggle_view(self._post(f"/x/{asm_log.id}/pin/", self.operator), asm_log.id)

        def page(tab=None):
            params = {"tab": tab} if tab else {}
            request = RequestFactory().get(self.pin_url_prefix, params)
            request.user = self.operator
            SessionMiddleware(lambda req: None).process_request(request)
            resp = self.page_view(request)
            self.assertEqual(resp.status_code, 200)
            return resp

        cmpa = page("solve_cmpa")
        self.assertEqual([r["id"] for r in cmpa.context_data["rows"]], [self.log.id])
        asm = page("solve_asm")
        self.assertEqual([r["id"] for r in asm.context_data["rows"]], [asm_log.id])
        counts = {t["key"]: t["count"] for t in cmpa.context_data["pinned_tabs"]}
        self.assertEqual(
            counts,
            {"solve_asm": 1, "solve_cmpa": 1, "find_asm": 0, "find_cmpa": 0},
        )
        # Без ?tab — первая непустая вкладка (solve_asm идёт первой).
        default = page()
        self.assertEqual(default.context_data["selected_tab"], "solve_asm")
        self.assertEqual([r["id"] for r in default.context_data["rows"]], [asm_log.id])

    def test_pinned_tab_classifier_for_lab_languages(self):
        from ai.admin.pinned import _pinned_tab

        self.assertEqual(
            _pinned_tab({
                "is_lab": True,
                "row": {"programming_language_name": "Ассемблер i8086"},
            }),
            "find_asm",
        )
        self.assertEqual(
            _pinned_tab({
                "is_lab": True,
                "row": {"programming_language_name": "C-MPA (С-МПА)"},
            }),
            "find_cmpa",
        )
        # Старый lab-прогон без языка: основной язык поиска ошибок — C-MPA.
        self.assertEqual(
            _pinned_tab({"is_lab": True, "row": {"programming_language_name": "—"}}),
            "find_cmpa",
        )
        self.assertEqual(
            _pinned_tab({
                "is_lab": False,
                "row": {"programming_language_name": "CMPA"},
            }),
            "solve_cmpa",
        )

    def test_superuser_can_unpin_foreign_pin(self):
        from ai.models import AIPinnedBatchRun

        pin = AIPinnedBatchRun.objects.create(user=self.other, log=self.log)
        request = RequestFactory().post(
            f"/x/{self.log.id}/pin/", data={"pin_id": pin.pk},
        )
        request.user = self.operator
        SessionMiddleware(lambda req: None).process_request(request)
        response = self.toggle_view(request, self.log.id)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertFalse(data["pinned"])
        self.assertEqual(data["removed_pin_id"], pin.pk)
        self.assertEqual(data["removed_user_id"], self.other.pk)
        self.assertFalse(AIPinnedBatchRun.objects.filter(pk=pin.pk).exists())

    def test_non_superuser_cannot_unpin_foreign_pin(self):
        from ai.models import AIModelTestRun, AIPinnedBatchRun

        staff = get_user_model().objects.create_user(
            username="pin_staff", password="x", is_staff=True,
        )
        log = AIRequestLog.objects.create(
            user=staff, source="arm", mode="batch_solve",
            message=f"Batch solve run {'f' * 32}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        AIModelTestRun.objects.create(
            run_id="f" * 32, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
        )
        pin = AIPinnedBatchRun.objects.create(user=self.other, log=log)
        request = RequestFactory().post(
            f"/x/{log.id}/pin/", data={"pin_id": pin.pk},
        )
        request.user = staff
        SessionMiddleware(lambda req: None).process_request(request)
        response = self.toggle_view(request, log.id)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(AIPinnedBatchRun.objects.filter(pk=pin.pk).exists())

class ArmCourseTreeDbCacheTests(TestCase):
    """Дерево курса выживает отказ DL: бессрочная Redis-копия + БД
    (AICourseTreeCache). 403 DL у пользователей без активного курса больше не
    ломает /arm/solve/ — после одной успешной загрузки дерево доступно всем."""

    def setUp(self):
        from ai.admin.arm import admin_arm_solve_load_tree_view
        self.view = admin_arm_solve_load_tree_view
        self.admin = get_user_model().objects.create_superuser(
            username="tree_admin", password="***", email="t@t.com",
        )
        # Redis переживает тесты — чистим ключи дерева курса (изоляция).
        from django.core.cache import cache
        from ai.core.constants import AI_CACHE_KEY_PREFIX
        cache.delete(f"{AI_CACHE_KEY_PREFIX}:dl_tree:1450")
        cache.delete(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:1450")

    def _post(self):
        from django.contrib.sessions.middleware import SessionMiddleware
        request = RequestFactory().post("/ai/admin/arm/solve/load-tree/", {"course_id": "1450"})
        request.user = self.admin
        SessionMiddleware(lambda req: None).process_request(request)
        # DLSID нужен вью только на промахе кэша (дальше DL мокается).
        request.session["external_session_id"] = "{TEST-DLSID-GUID}"
        return request

    def test_success_persists_tree_to_db(self):
        from django.core.cache import cache
        from ai.core.constants import AI_CACHE_KEY_PREFIX
        from ai.models import AICourseTreeCache
        tree = [{"nodeId": 1, "name": "Папка", "isFolder": True,
                 "children": [{"nodeId": 2, "name": "Задача", "isFolder": False}]}]
        with patch("ai.integrations.dl_api_client.fetch_course_nodes",
                   return_value={"tasksRootId": 100}), patch(
            "ai.integrations.dl_api_client.fetch_node_tree",
            return_value={"tree": tree},
        ):
            resp = self.view(self._post())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["task_count"], 1)
        row = AICourseTreeCache.objects.get(course_id=1450)
        self.assertEqual(row.tree, data["tree"])
        # Redis-копии тоже на месте
        self.assertIsNotNone(cache.get(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:1450"))

    def test_dl_failure_falls_back_to_db_tree(self):
        from django.core.cache import cache
        from ai.core.constants import AI_CACHE_KEY_PREFIX
        from ai.integrations.dl_api_client import DLForbiddenError
        from ai.models import AICourseTreeCache
        # Redis пуст (очистка), БД хранит последнее удачное дерево.
        AICourseTreeCache.objects.create(
            course_id=1450,
            tree=[{"nodeId": 9, "name": "Задача", "isFolder": False}],
            task_count=1,
        )
        with patch("ai.integrations.dl_api_client.fetch_course_nodes",
                   side_effect=DLForbiddenError()), patch(
            "ai.integrations.dl_api_client.fetch_node_tree", side_effect=DLForbiddenError(),
        ):
            resp = self.view(self._post())
        data = json.loads(resp.content)
        self.assertTrue(data["ok"])
        self.assertTrue(data["stale"])
        self.assertEqual(data["tree"], [{"nodeId": 9, "name": "Задача", "isFolder": False}])
        # Redis-копия реанимирована
        self.assertIsNotNone(cache.get(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:1450"))

    def test_dl_failure_without_any_cache_gives_hint(self):
        from ai.integrations.dl_api_client import DLForbiddenError
        with patch("ai.integrations.dl_api_client.fetch_course_nodes",
                   side_effect=DLForbiddenError()), patch(
            "ai.integrations.dl_api_client.fetch_node_tree", side_effect=DLForbiddenError(),
        ):
            resp = self.view(self._post())
        self.assertEqual(resp.status_code, 400)
        data = json.loads(resp.content)
        self.assertFalse(data["ok"])
        self.assertIn("dl.gsu.by", data["message"])

class ArmPromptResultPersistenceTests(TestCase):
    """Снимок промпта пары (AIModelTestResult.prompt_id/prompt_name):
    явный prompt_id → записан в пару; «по привязке»/без промпта → NULL/"" ;
    снимок доезжает до снапшотов (light-строки и журнал)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ppsnap", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=7101, task_id=8101, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Учитель Паскаля",
            prompt_text_ru="Ты учитель Паскаля.",
        )

    @staticmethod
    def _dl_ok():
        def dl_mock(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "Все тесты успешно пройдены",
                "submit_error": "", "queue_id": 11, "code_sent": code,
            }
        return dl_mock

    def _run(self, prompt_id):
        from ai.runners import arm_runner

        async def fake_handler(messages, conv_id):
            return ("program a; begin writeln(1); end.", 12)

        run_id = uuid.uuid4().hex
        now_ts = time.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "user_id": self.user.id, "run_type": "batch",
            "status": "running", "error_message": "",
            "cancel_requested": False, "cancelled": False,
            "pause_requested": False, "paused": False,
            "total_models": 1, "total_pairs": 1, "completed_pairs": 0,
            "completed_models": 0, "current_model_key": "FakeModel",
            "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id],
                    [{"key": "FakeModel", "title": "FakeModel", "handler": fake_handler}],
                    self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    solve_file_extension=".pas", solve_prog_lang_name="Pascal",
                    programming_language_id=self.lang.id,
                    course_id=1450, prompt_id=prompt_id,
                    run_params={"record_stats": False},
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        return run_id

    def _row(self, run_id):
        from ai.models import AIModelTestResult, AIModelTestRun
        run = AIModelTestRun.objects.get(run_id=run_id)
        return AIModelTestResult.objects.get(run=run)

    def test_explicit_prompt_saved(self):
        row = self._row(self._run(self.prompt.id))
        self.assertEqual(row.prompt_id, self.prompt.id)
        self.assertEqual(row.prompt_name, "Учитель Паскаля")

    def test_no_prompt_is_null(self):
        """prompt_id не задан и привязки нет → NULL/"" (в UI «—»)."""
        row = self._row(self._run(None))
        self.assertIsNone(row.prompt_id)
        self.assertEqual(row.prompt_name, "")

    def test_snapshot_covers_light_and_full(self):
        """Снимок пары доезжает до light-строк и до снапшота журнала."""
        from ai.runners import arm_runner
        from ai.admin.request_logs import _build_batch_log_snapshot
        from ai.models import AIModelTestRun
        run_id = self._run(self.prompt.id)
        run_obj = AIModelTestRun.objects.get(run_id=run_id)
        light = arm_runner._batch_results_from_db(run_obj, light=True)[0]
        self.assertEqual(light["prompt_name"], "Учитель Паскаля")
        sn = _build_batch_log_snapshot(
            AIRequestLog.objects.create(
                user=self.user, source="arm", mode="batch_solve",
                message=f"Batch solve run {run_id}",
                status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            )
        )
        self.assertEqual(
            sn["prompts"], [{"id": self.prompt.id, "name": "Учитель Паскаля"}]
        )

    def test_light_row_without_prompt_is_empty(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        run_id = self._run(None)
        run_obj = AIModelTestRun.objects.get(run_id=run_id)
        light = arm_runner._batch_results_from_db(run_obj, light=True)[0]
        self.assertEqual(light["prompt_id"], None)
        self.assertEqual(light["prompt_name"], "")

class ArmPauseTests(TestCase):
    """Приостановка batch-прогона (2026-10): flip job+БД, снятие, отмена из
    паузы, отказ rerun-гварда, снапшот и orphan-самоисцеление по paused."""

    def setUp(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        self.run_id = "d" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
        )
        now = time.time()
        self.job = {
            "run_id": self.run_id, "user_id": 1, "run_type": "batch",
            "status": "running", "error_message": "",
            "cancel_requested": False, "cancelled": False,
            "pause_requested": False, "paused": False,
            "total_models": 1, "total_pairs": 2, "completed_pairs": 1,
            "completed_models": 0, "current_model_key": "FakeModel",
            "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": now, "updated_at_ts": now,
        }
        arm_runner._jobs[self.run_id] = self.job

    def tearDown(self):
        from ai.runners import arm_runner
        arm_runner._jobs.pop(self.run_id, None)

    def test_pause_and_resume_flip_job_and_db(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        self.assertTrue(arm_runner.pause_arm_run(self.run_id))
        self.assertEqual(self.job["status"], "paused")
        self.assertTrue(self.job["pause_requested"])
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_PAUSED)

        self.assertTrue(arm_runner.resume_arm_run(self.run_id))
        self.assertEqual(self.job["status"], "running")
        self.assertFalse(self.job["paused"])
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_RUNNING)

    def test_pause_without_live_job_returns_false(self):
        """БД-прогон без живого job НЕ ставится на паузу (орфан добьёт
        orphan-детектор) — вью вернёт отказ «Процесс не найден…»."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        arm_runner._jobs.pop(self.run_id, None)
        self.assertFalse(arm_runner.pause_arm_run(self.run_id))
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_RUNNING)

    def test_cancel_from_pause(self):
        """Отмена работает из паузы: job и БД сразу CANCELLED."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        arm_runner.pause_arm_run(self.run_id)
        self.assertTrue(arm_runner.cancel_arm_run(self.run_id))
        self.assertEqual(self.job["status"], "cancelled")
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertEqual(self.test_run.error_message, "Прервано пользователем")

    def test_wait_resume_breaks_on_cancel(self):
        from ai.runners import arm_runner
        with patch("ai.runners.arm_runner.time.sleep"):
            arm_runner.pause_arm_run(self.run_id)
            arm_runner.cancel_arm_run(self.run_id)
            self.assertFalse(arm_runner._wait_resume(self.run_id))

    def test_rerun_guard_refuses_paused(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(pk=self.test_run.pk).update(
            status=AIModelTestRun.STATUS_PAUSED,
        )
        run_id, message, dropped = arm_runner.start_batch_rerun_pairs(
            self.run_id, 1, "DLSID-1"
        )
        self.assertIsNone(run_id)
        self.assertIn("паузе", message)
        self.assertEqual(dropped, [])

    def test_batch_snapshot_reports_paused(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(pk=self.test_run.pk).update(
            status=AIModelTestRun.STATUS_PAUSED,
        )
        arm_runner._jobs.pop(self.run_id, None)  # чистый DB-снапшот
        snapshot = arm_runner.get_arm_run_snapshot(self.run_id, light_results=True)
        self.assertEqual(snapshot["status"], "paused")

    def test_orphan_detector_heals_paused_run(self):
        """Осиротевший (после рестарта) PAUSED-прогон → FAILED
        («Процесс потерян»), а не вечная «пауза» для фронтенда."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        AIModelTestRun.objects.filter(pk=self.test_run.pk).update(
            status=AIModelTestRun.STATUS_PAUSED,
        )
        arm_runner._jobs.pop(self.run_id, None)
        run_obj = AIModelTestRun.objects.get(pk=self.test_run.pk)
        arm_runner._mark_orphaned_run_failed(run_obj)
        run_obj.refresh_from_db()
        self.assertEqual(run_obj.status, AIModelTestRun.STATUS_FAILED)
        self.assertEqual(run_obj.error_message, "Процесс потерян (перезапуск сервера)")

class ArmPauseIntegrationTests(TransactionTestCase):
    """Интеграционная проверка паузы в цикле модели: in-flight пара доживает,
    следующая не стартует; отмена из паузы обрывает цикл."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="pauser", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Паузные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=9301, task_id=9401, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.t2 = Task.objects.create(
            node_id=9302, task_id=9402, name="B", statement="y",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    @staticmethod
    def _dl_ok():
        def dl_mock(sid, node_id, code, ext, **kw):
            return {
                "verdict": "solved", "comment": "Все тесты успешно пройдены",
                "submit_error": "", "queue_id": 21, "code_sent": code,
            }
        return dl_mock

    def _seed_job(self, run_id):
        from ai.runners import arm_runner
        now_ts = time.time()
        job = {
            "run_id": run_id, "user_id": self.user.id, "run_type": "batch",
            "status": "running", "error_message": "",
            "cancel_requested": False, "cancelled": False,
            "pause_requested": False, "paused": False,
            "total_models": 1, "total_pairs": 2, "completed_pairs": 0,
            "completed_models": 0, "current_model_key": "ModelA",
            "current_model_title": "Model A",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }
        arm_runner._jobs[run_id] = job
        return job

    @staticmethod
    def _handler(calls):
        import asyncio

        async def handler(messages, conv_id):
            node_id = int(conv_id.rsplit("-", 1)[1])
            calls.append(node_id)
            # Генерация подольше пары — watcher успевает поставить паузу
            # ПОКА идёт пара 1 (in-flight доживает, проверка паузы — на
            # границе пар).
            await asyncio.sleep(0.4)
            return ("program p; begin writeln(1); end.", 7)

        return handler

    def _watcher(self, run_id, action, calls):
        """Отдельный поток: видит первый вызов модели → ставит паузу (sync-ORM
        возможен только вне async-контекста — из вьюхи это работает, из
        async-хендлера теста нет); видит paused → resume/cancel."""
        import threading
        from ai.runners import arm_runner

        def tick():
            for _ in range(200):
                if len(calls) >= 1:
                    arm_runner.pause_arm_run(run_id)
                    break
                time.sleep(0.02)
            for _ in range(200):
                job = arm_runner._jobs.get(run_id)
                if job and job.get("paused"):
                    if action == "resume":
                        arm_runner.resume_arm_run(run_id)
                    else:
                        arm_runner.cancel_arm_run(run_id)
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=tick, daemon=True)
        thread.start()
        return thread

    def test_pause_holds_next_pair_until_resume(self):
        """Пара на паузе завершена, вторая не стартует до resume; после снятия
        прогон доводится до completed со ВСЕМИ парами."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []
        run_id = "parpause-" + uuid.uuid4().hex[:8]
        self._seed_job(run_id)
        watcher = self._watcher(run_id, "resume", calls)
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id, self.t2.node_id],
                    [{"key": "ModelA", "title": "Model A",
                      "handler": self._handler(calls)}],
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        watcher.join(timeout=2)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertEqual(
            sorted(r.task.node_id for r in AIModelTestResult.objects.filter(run=run)),
            [self.t1.node_id, self.t2.node_id],
        )
        # Пауза была запрошена внутри пары 1 и снята ДО пары 2.
        self.assertEqual(calls, [self.t1.node_id, self.t2.node_id])

    def test_cancel_from_pause_interrupts_loop(self):
        """Отмена из паузы: цикл модели прерывается, завершённая пара записана,
        прогон остаётся CANCELLED (finalize не перетирает)."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        calls = []
        run_id = "parcancel-" + uuid.uuid4().hex[:8]
        self._seed_job(run_id)
        watcher = self._watcher(run_id, "cancel", calls)
        try:
            with patch("ai.runners.arm_runner._test_solution_on_dl", self._dl_ok()):
                arm_runner._run_batch_job_worker(
                    run_id, [self.t1.node_id, self.t2.node_id],
                    [{"key": "ModelA", "title": "Model A",
                      "handler": self._handler(calls)}],
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        watcher.join(timeout=2)

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_CANCELLED)
        # Вторая пара не решалась.
        self.assertEqual(calls, [self.t1.node_id])
        # In-flight пара отменилась по контракту отмены (после LLM-вызова
        # пара отбрасывается) — решённых пар 0, строк максимум одна
        # (failed, гонка с моментом отмены).
        self.assertEqual(
            AIModelTestResult.objects.filter(run=run, verdict="solved").count(), 0
        )
        self.assertLessEqual(
            AIModelTestResult.objects.filter(run=run).count(), 1
        )

class ArmPauseViewTests(TestCase):
    """POST pause/resume на /arm/solve/ — JSON-контракт как у rerun-pairs."""

    def setUp(self):
        from ai.models import AIModelTestRun
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="pause_view_admin", password="x", email="pv@t.com",
        )
        self.run_id = "f" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
        )
        self.job = {
            "run_id": self.run_id, "user_id": self.superuser.id,
            "run_type": "batch", "status": "running", "error_message": "",
            "cancel_requested": False, "cancelled": False,
            "pause_requested": False, "paused": False,
            "total_models": 1, "total_pairs": 1, "completed_pairs": 0,
            "completed_models": 0, "current_model_key": "FakeModel",
            "current_model_title": "FakeModel",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": time.time(), "updated_at_ts": time.time(),
        }

    def _inject(self):
        from ai.runners import arm_runner
        self.addCleanup(arm_runner._jobs.pop, self.run_id, None)
        arm_runner._jobs[self.run_id] = self.job

    def _post(self, url, body=None):
        from ai.admin import arm as arm_admin
        path = "/ai/admin" + url
        request = self.factory.post(path, data=body or {},
                                    content_type="application/json")
        request.user = self.superuser
        request.session = {}
        if url.startswith("/arm/solve/pause"):
            return arm_admin.admin_arm_solve_pause_view(request)
        return arm_admin.admin_arm_solve_resume_view(request)

    def test_get_not_allowed(self):
        from ai.admin import arm as arm_admin
        request = self.factory.get("/ai/admin/arm/solve/pause/")
        request.user = self.superuser
        request.session = {}
        self.assertEqual(arm_admin.admin_arm_solve_pause_view(request).status_code, 405)
        self.assertEqual(arm_admin.admin_arm_solve_resume_view(request).status_code, 405)

    def test_run_id_required(self):
        response = self._post("/arm/solve/pause/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("run_id", json.loads(response.content)["message"])

    def test_unknown_run_404(self):
        request = self.factory.post(
            "/ai/admin/arm/solve/pause/",
            data=json.dumps({"run_id": "0" * 32}), content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        from ai.admin.arm import admin_arm_solve_pause_view
        response = admin_arm_solve_pause_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content)["message"], "Процесс не найден или уже завершен"
        )

    def test_pause_returns_paused_snapshot(self):
        from ai.models import AIModelTestRun
        self._inject()
        response = self._post("/arm/solve/pause/", {"run_id": self.run_id})
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertIn("приостановлен", data["message"])
        self.assertEqual(data["run"]["status"], "paused")
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_PAUSED)

    def test_resume_returns_running_snapshot(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestRun
        self._inject()
        arm_runner.pause_arm_run(self.run_id)
        response = self._post("/arm/solve/resume/", {"run_id": self.run_id})
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["run"]["status"], "running")
        self.test_run.refresh_from_db()
        self.assertEqual(self.test_run.status, AIModelTestRun.STATUS_RUNNING)

class ArmDlUrlAndInterimReportTests(TestCase):
    """dl_url на result-item'ах (сервер: dl_task_url из task_registry) и
    живой промежуточный отчёт выполняющегося прогона (report.interim)."""

    def setUp(self):
        from ai.models import AIModelTestResult, AIModelTestRun, ProgrammingLanguage, Task, Topic

        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=6101, task_id=7101, name="Задача А", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "a" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        self.result = AIModelTestResult.objects.create(
            run=self.test_run, task=self.t1,
            model_key="M1", model_title="Model One",
            status="ok", verdict="solved",
            duration_seconds=2.0, tokens=11,
            raw_response="полный ответ",
        )

    def _make_job(self, status="running", run_type="batch"):
        return {
            "run_id": self.run_id, "run_type": run_type, "status": status,
            "total_pairs": 2, "completed_pairs": 1,
            "results": [{
                "result_id": self.result.id, "task_id": self.t1.id,
                "task_node_id": 6101, "task_name": "Задача А",
                "dl_url": "https://dl.gsu.by/task.jsp?nid=6101&cid=1450",
                "model_key": "M1", "model_title": "Model One",
                "duration": 2.0, "tokens": 11,
                "short_response": "краткий", "status": "ok",
                "verdict": "solved", "raw_response": "полный ответ",
                "code": "begin end.", "dl_comment": "ок", "dl_error": "",
                "dl_queue_id": 0, "file_extension": ".pas",
                "topic_name": "Линейные", "prog_lang_name": "Pascal",
            }],
            "report": None,
            "run_params": {"node_ids": [6101]},
            "created_at_ts": 1000.0, "updated_at_ts": 1010.0,
        }

    def test_db_result_items_carry_dl_url(self):
        """И light-, и full-ветка _batch_results_from_db отдают dl_task_url
        с course_id прогона (nid первым, cid вторым)."""
        from ai.runners.arm_runner import _batch_results_from_db

        for light in (True, False):
            item = _batch_results_from_db(self.test_run, light=light)[0]
            self.assertEqual(
                item["dl_url"],
                "https://dl.gsu.by/task.jsp?nid=6101&cid=1450",
            )

    def test_db_result_without_task_has_no_dl_url(self):
        """Легаси-результаты без задачи: dl_url None, падения нет."""
        from ai.runners.arm_runner import _batch_results_from_db

        self.result.task = None
        self.result.save(update_fields=["task"])
        try:
            item = _batch_results_from_db(self.test_run, light=True)[0]
            self.assertIsNone(item["dl_url"])
            full = _batch_results_from_db(self.test_run)[0]
            self.assertIsNone(full["dl_url"])
        finally:
            self.result.task = self.t1
            self.result.save(update_fields=["task"])

    def test_running_live_snapshot_builds_interim_report(self):
        """Выполняющийся прогона: снапшот отдаёт отчёт по уже завершённым
        парам c флагом interim и run_meta.running=True; job не мутируется."""
        from ai.runners import arm_runner

        job = self._make_job(status="running")
        arm_runner._jobs[self.run_id] = job
        try:
            for snapshot in (
                arm_runner.get_arm_run_snapshot(self.run_id, light_results=True),
                arm_runner.get_arm_run_snapshot(self.run_id),
            ):
                self.assertIsNotNone(snapshot["report"])
                self.assertTrue(snapshot["report"]["interim"])
                self.assertEqual(snapshot["report"]["total_pairs"], 1)
                self.assertEqual(snapshot["report"]["solved"], 1)
                self.assertTrue(snapshot["report"]["run_meta"]["running"])
            # job сам не тронут: финальный отчёт по-прежнему не построен.
            self.assertIsNone(job["report"])
        finally:
            arm_runner._jobs.pop(self.run_id, None)

    def test_completed_job_gets_no_interim_flag(self):
        """Завершённый живой job: отчёт пришёл из финала (interim нет);
        interim-путь не подмешивается."""
        from ai.runners import arm_runner

        job = self._make_job(status="completed")
        job["report"] = {"total_pairs": 2, "solved": 1, "failed": 1}
        arm_runner._jobs[self.run_id] = job
        try:
            snapshot = arm_runner.get_arm_run_snapshot(self.run_id, light_results=True)
            self.assertIs(snapshot["report"], job["report"])
            self.assertNotIn("interim", snapshot["report"])
        finally:
            arm_runner._jobs.pop(self.run_id, None)

    def test_interim_report_skipped_for_single_runs_kept_for_empty_batch(self):
        """_interim_live_report: у single-прогонов сводки нет; пустой batch —
        отчёт нулей (карточка «Сводка» не исчезает с экрана)."""
        from ai.runners import arm_runner

        self.assertIsNone(arm_runner._interim_live_report(self._make_job(run_type="single")))
        job = self._make_job()
        job["results"] = []
        report = arm_runner._interim_live_report(job)
        self.assertIsNotNone(report)
        self.assertTrue(report["interim"])
        self.assertEqual(report["running"], 0)
        self.assertEqual(report["total_pairs"], 0)
        self.assertEqual(report["per_model"], [])

    def test_xlsx_running_note_lands_in_first_row(self):
        """build_arm_results_xlsx(note=…) пишет пометку в шапку листа
        «Сводка»; без note первая строка — заголовок матрицы (как раньше)."""
        from io import BytesIO

        from openpyxl import load_workbook

        from ai.admin.export import build_arm_results_xlsx

        results = [{
            "task_node_id": 6101, "task_name": "Задача А",
            "model_key": "M1", "model_title": "Model One",
            "verdict": "solved", "duration": 2.0, "tokens": 11, "status": "ok",
        }]
        note = "ВНИМАНИЕ: работа ещё выполняется — в файле завершённые пары (1 из 2)."
        ws = load_workbook(BytesIO(build_arm_results_xlsx(results, note=note)))["Сводка"]
        self.assertEqual(ws.cell(row=1, column=1).value, note)
        # Без note — ровно прежний файл: заголовок матрицы в первой строке.
        ws_plain = load_workbook(BytesIO(build_arm_results_xlsx(results)))["Сводка"]
        self.assertEqual(ws_plain.cell(row=1, column=1).value, "Node ID")

    def test_journal_snapshot_running_marks_interim(self):
        """Детали журнала выполняющегося прогона: отчёт по текущим строкам БД
        помечен interim (та же плашка, что у живого снапшота)."""
        import json as _json

        from ai.admin.request_logs import _build_batch_log_snapshot
        from ai.models import AIRequestLog

        self.test_run.status = "running"
        self.test_run.started_at = timezone.now() - timedelta(seconds=30)
        self.test_run.finished_at = None
        self.test_run.save(update_fields=["status", "started_at", "finished_at"])
        batch_log = AIRequestLog.objects.create(
            user=None, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            sent_at=timezone.now(),
        )
        try:
            snapshot = _build_batch_log_snapshot(batch_log)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["run_status"], "running")
            self.assertEqual(snapshot["run_completed_pairs"], 1)
            self.assertTrue(snapshot["report"]["interim"])
            self.assertEqual(snapshot["report"]["total_pairs"], 1)
            self.assertTrue(snapshot["report"]["run_meta"]["running"])
        finally:
            self.test_run.status = "completed"
            self.test_run.started_at = timezone.now() - timedelta(seconds=90)
            self.test_run.finished_at = timezone.now()
            self.test_run.save(update_fields=["status", "started_at", "finished_at"])
            batch_log.delete()

class FailureReasonClassifierTests(SimpleTestCase):
    """Классификатор причин сбоя по тексту DL-комментария.

    Канонический владелец — ai/integrations/dl_api_client.py::dl_failure_reason_from_comment
    (рядом с dl_verdict_from_comment). Причина ОРТОГОНАЛЬНА вердикту:
    «прошёл ли DL» и «почему нет» — разные вопросы.
    """

    def _reason(self, comment):
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        return dl_failure_reason_from_comment(comment)

    def test_compile_error_markers(self):
        for comment in (
            "Ошибка компиляции в строке 5: expected ';'",
            "compile error",
            "syntax error",
            "Не компилируется",
            "Ошибка синтаксиса",
        ):
            self.assertEqual(self._reason(comment), "compile_error", comment)

    def test_runtime_error_markers(self):
        # Программа собралась, но упала во время исполнения — отдельная
        # причина, а не «неправильный ответ» и не «не распознано».
        for comment in (
            "Ошибка исполнения программы: Integer overflow.",
            "Ошибка исполнения программы: деление на ноль",
            "Runtime error on test 3",
            "Integer overflow",
            "Segmentation fault",
        ):
            self.assertEqual(self._reason(comment), "runtime_error", comment)

    def test_runtime_error_label(self):
        from ai.models import AIModelTestResult
        self.assertEqual(
            AIModelTestResult.FAILURE_REASON_LABELS["runtime_error"],
            "Ошибка исполнения программы",
        )

    def test_wrong_answer_markers(self):
        for comment in (
            "Неправильный ответ на тесте 2",
            "Неверный вывод программы",
            "Вывод не совпадает с ожидаемым",
            "Не все тесты пройдены",
            "wrong answer on test 3",
            "Solution rejected",
        ):
            self.assertEqual(self._reason(comment), "wrong_answer", comment)

    def test_unrecognized_failure_is_undefined_not_success(self):
        # Провал НИКОГДА не переименовывается в успех: нераспознанный провал
        # = undefined, а не пустая строка.
        self.assertEqual(self._reason("Какая-то ошибка 500"), "undefined")
        self.assertEqual(self._reason(""), "undefined")
        self.assertEqual(self._reason(None), "undefined")

    def test_success_has_no_reason(self):
        self.assertEqual(self._reason("Все тесты пройдены успешно"), "")
        self.assertEqual(self._reason("ОК"), "")

    def test_compile_markers_win_over_generic_failure(self):
        # «ошибк» — общий провальный маркер, но про компиляцию: причина
        # компиляции, а не «не распознано».
        self.assertEqual(
            self._reason("Ошибка компиляции в строке 5"),
            "compile_error",
        )

class FailureReasonBatchReportTests(SimpleTestCase):
    """Раздел «Сбои по причинам» в отчёте прогона (arm_runner)."""

    def _reasons(self, results):
        from ai.runners.arm_runner import _build_failure_reasons
        return {row["key"]: row for row in _build_failure_reasons(results)}

    def test_solved_pairs_are_not_counted(self):
        results = [
            {"verdict": "solved", "failure_reason": ""},
            {"verdict": "failed", "failure_reason": "compile_error"},
        ]
        reasons = self._reasons(results)
        self.assertNotIn("solved", reasons)
        self.assertEqual(reasons["compile_error"]["count"], 1)

    def test_counts_and_percent(self):
        results = [
            {"verdict": "failed", "failure_reason": "compile_error"},
            {"verdict": "failed", "failure_reason": "compile_error"},
            {"verdict": "failed", "failure_reason": "wrong_answer"},
            {"verdict": "solved", "failure_reason": ""},
        ]
        reasons = self._reasons(results)
        self.assertEqual(reasons["compile_error"]["count"], 2)
        self.assertEqual(reasons["wrong_answer"]["count"], 1)
        # Процент — от всех пар прогона (4), а не от проваленных.
        self.assertEqual(reasons["compile_error"]["percent"], 50)

    def test_labels_are_human_readable(self):
        results = [{"verdict": "failed", "failure_reason": "no_code"}]
        reasons = self._reasons(results)
        self.assertEqual(reasons["no_code"]["label"], "Не выкушен код")

class FailureReasonBackfillTests(TestCase):
    """Бэкфилл причин сбоя для старых прогонов (management-команда)."""

    def _make_result(self, **kwargs):
        from ai.models import AIModelTestResult, AIModelTestRun
        run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
        )
        defaults = {
            "run": run,
            "model_key": "M1",
            "model_title": "Model 1",
            "status": AIModelTestResult.STATUS_OK,
            "verdict": AIModelTestResult.VERDICT_FAILED,
        }
        defaults.update(kwargs)
        return AIModelTestResult.objects.create(**defaults)

    def test_dry_run_writes_nothing(self):
        from io import StringIO
        from django.core.management import call_command
        row = self._make_result(dl_comment="Ошибка компиляции в строке 5")
        out = StringIO()
        call_command("backfill_arm_failure_reasons", stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.failure_reason, "")

    def test_commit_sets_reason(self):
        from io import StringIO
        from django.core.management import call_command
        row = self._make_result(dl_comment="Неправильный ответ на тесте 1")
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.failure_reason, "wrong_answer")

    def test_solved_rows_are_skipped(self):
        from io import StringIO
        from django.core.management import call_command
        from ai.models import AIModelTestResult
        row = self._make_result(
            dl_comment="Ошибка компиляции",
            verdict=AIModelTestResult.VERDICT_SOLVED,
        )
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.failure_reason, "")

    def test_rerun_is_idempotent(self):
        from io import StringIO
        from django.core.management import call_command
        self._make_result(dl_comment="Неверный вывод программы")
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        out2 = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out2)
        self.assertIn("Проверено строк без причины: 0", out2.getvalue())

class FailureReasonEdgeCaseTests(SimpleTestCase):
    """Граничные случаи классификатора причин сбоя (регрессия)."""

    def test_successful_compile_is_not_compile_error(self):
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        # Регрессия: «Компиляция успешна, все тесты пройдены» — это УСПЕХ,
        # а не «ошибка компиляции» (маркер «компиляц» срабатывал и на успехе).
        self.assertEqual(
            dl_failure_reason_from_comment("Компиляция успешна, все тесты пройдены"),
            "",
        )

    def test_successful_build_with_wrong_answer(self):
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        # Сборка прошла, ответ неверный — это «неправильный ответ», а не
        # «ошибка компиляции».
        self.assertEqual(
            dl_failure_reason_from_comment("Сборка прошла успешно, но ответ неверный"),
            "wrong_answer",
        )
        self.assertEqual(
            dl_failure_reason_from_comment(
                "Компиляция прошла, ответ не совпадает с ожидаемым"
            ),
            "wrong_answer",
        )

    def test_real_compile_error_still_detected(self):
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        self.assertEqual(
            dl_failure_reason_from_comment("Ошибка компиляции в строке 5"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("syntax error at line 3"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("Программа не компилируется"),
            "compile_error",
        )

    def test_wrong_variable_is_compile_error(self):
        """«Не правильная переменная» — это ОШИБКА КОМПИЛЯЦИИ.

        Регрессия: маркер «неправильн» из DL_WRONG_ANSWER_MARKERS матчился
        в «Неправильная переменная» → пара уезжала в «неправильный ответ».
        """
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        self.assertEqual(
            dl_failure_reason_from_comment("Неправильная переменная 'x' не объявлена"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("Не правильная переменная"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("Переменная x не объявлена"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("Ошибка: неизвестный идентификатор foo"),
            "compile_error",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("undeclared identifier 'y'"),
            "compile_error",
        )

    def test_wrong_answer_with_variable_word_stays_wrong_answer(self):
        """«Неправильный ответ: значение переменной …» — это НЕ компиляция.

        Регрессия к over-fix: слово «переменная» в комментарии про ответ
        не должно переводить причину в compile_error.
        """
        from ai.integrations.dl_api_client import dl_failure_reason_from_comment
        self.assertEqual(
            dl_failure_reason_from_comment(
                "Неправильный ответ: значение переменной не равно ожидаемому"
            ),
            "wrong_answer",
        )
        self.assertEqual(
            dl_failure_reason_from_comment("Неверный ответ на тесте 2"),
            "wrong_answer",
        )

class FailureReasonBackfillNoCodeTests(TestCase):
    """Бэкфилл причин: «не выкушен код» должен восстанавливаться."""

    def setUp(self):
        from ai.models import AIModelTestRun
        self.run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            started_at=timezone.now(),
        )
        self.single_run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_SINGLE,
            started_at=timezone.now(),
        )

    def _result(self, **kwargs):
        from ai.models import AIModelTestResult
        defaults = {
            "run": self.run,
            "model_key": "M1",
            "model_title": "Model 1",
            "status": AIModelTestResult.STATUS_ERROR,
            "verdict": AIModelTestResult.VERDICT_FAILED,
        }
        defaults.update(kwargs)
        return AIModelTestResult.objects.create(**defaults)

    def test_no_code_service_comment_restored(self):
        from io import StringIO
        from django.core.management import call_command
        row = self._result(
            dl_comment="Модель не успела вывести код — ответ оборван лимитом генерации",
            code="",
        )
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        row.refresh_from_db()
        # Регрессия: по служебному комментарию раннера общий классификатор
        # давал «причина не распознана» — целая категория терялась.
        self.assertEqual(row.failure_reason, "no_code")

    def test_junk_code_comment_restored(self):
        from io import StringIO
        from django.core.management import call_command
        row = self._result(
            dl_comment=(
                "Извлечённый текст не похож на программу языка курса "
                "(нет структурных маркеров) — DL не тестировал"
            ),
            code="",
        )
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.failure_reason, "no_code")

    def test_single_run_is_not_touched(self):
        from io import StringIO
        from django.core.management import call_command
        from ai.models import AIModelTestResult
        row = AIModelTestResult.objects.create(
            run=self.single_run,
            model_key="M1",
            model_title="Model 1",
            status=AIModelTestResult.STATUS_ERROR,
            verdict=None,
            code="",
            dl_comment="",
        )
        out = StringIO()
        call_command("backfill_arm_failure_reasons", "--commit", stdout=out)
        row.refresh_from_db()
        # У одиночных прогонов вердикта нет by design — пара не тестировалась
        # на DL, «сбой ответа модели» был бы неверным основанием.
        self.assertEqual(row.failure_reason, "")

class ArmSolveFailureReasonsRenderTests(TestCase):
    """Секция «Сбои по причинам» должна рендериться на /arm/solve/.

    Регрессия: на странице пакетного решения не было контейнера
    reasonsWrap, и renderFailureReasons молча ничего не рисовала —
    таксономия сбоев была видна только в журнале и настройках.
    """

    def test_arm_solve_template_has_reasons_container(self):
        from pathlib import Path
        template = Path("ai/templates/admin/ai/arm_solve.html").read_text(encoding="utf-8")
        self.assertIn("armSolveReasonsWrap", template)

    def test_arm_solve_js_passes_reasons_element(self):
        from pathlib import Path
        js = Path("static/admin/ai/arm_solve/index.js").read_text(encoding="utf-8")
        self.assertIn("armSolveReasonsWrap", js)
        self.assertIn("reasons: reasonsWrap", js)

    def test_batch_results_js_has_failure_reasons_render(self):
        from pathlib import Path
        js = Path("static/admin/ai/batch_results/index.js").read_text(encoding="utf-8")
        self.assertIn("renderFailureReasons", js)
        self.assertIn("failure_reasons", js)

    def test_reason_badge_has_css_class(self):
        from pathlib import Path
        css = Path("static/admin/ai/batch_results/index.css").read_text(encoding="utf-8")
        self.assertIn(".arm-reason", css)

class ArmBatchFailureReasonRetryTests(TransactionTestCase):
    """Ветка «ретрай упал с ошибкой модели» → причина «сбой ответа модели».

    Регрессия: пара, упавшая с 500/429 на ретрае, классифицировалась как
    «не выкушен код» — таксономия врала (код не получен из-за СБОЯ модели).
    """

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(username="retry-reason", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Ретраи", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=9301, task_id=9401, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

    def _seed_job(self, run_id, total_pairs):
        from ai.runners import arm_runner
        now_ts = time.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": total_pairs,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "", "current_model_title": "",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }

    def _run(self, handler):
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun
        run_id = "rr-" + uuid.uuid4().hex[:8]
        self._seed_job(run_id, 1)
        models = [{"key": "M1", "title": "Model 1", "handler": handler}]
        try:
            arm_runner._run_batch_job_worker(
                run_id, [self.task.node_id], models, self.user.id, "DLSID-1",
                ui_language="Русский", dl_test=True,
            )
        finally:
            arm_runner._jobs.pop(run_id, None)
        run = AIModelTestRun.objects.get(run_id=run_id)
        return AIModelTestResult.objects.get(run=run, model_key="M1")

    def test_retry_model_error_gives_model_error(self):
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            if calls["n"] == 1:
                # Первый ответ — пустой/обрезанный: кода не извлечётся → ретрай.
                return ("", 0, False, True, 0)
            # Ретрай — ошибка провайдера (429/500).
            return ("Ошибка 429: превышен лимит запросов", 0, True, False, 0)

        row = self._run(handler)
        self.assertEqual(row.failure_reason, "model_error")

    def test_retry_without_code_gives_no_code(self):
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return ("частичный ответ без кода", 5000, False, True, 100)
            # Ретрай — модель ответила, но кода всё равно нет.
            return ("всё равно без кода", 10, False, False, 10)

        row = self._run(handler)
        self.assertEqual(row.failure_reason, "no_code")

class BatchDeltaColumnsTests(TestCase):
    """Машина проверки (Дельта) в паре прогона: deltaId/deltaName из
    get-solution-result сохраняются в БД и отдаются в UI."""

    def _run_and_result(self):
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun, Task

        run = AIModelTestRun.objects.create(run_id="delta-run", course_id=1)
        task = Task.objects.create(node_id=555, name="Задача", file_extension=".cpp")
        row = AIModelTestResult.objects.create(
            run=run, model_key="M1", model_title="Модель 1", task=task,
            status="done", verdict="solved", delta_id=5,
            delta_name="DelTA4 at NIT1 Win10 x64",
        )
        return run, row

    def test_delta_fields_are_persisted(self):
        from ai.models import AIModelTestResult

        _run, row = self._run_and_result()
        row.refresh_from_db()
        self.assertEqual(row.delta_id, 5)
        self.assertEqual(row.delta_name, "DelTA4 at NIT1 Win10 x64")

    def test_batch_results_from_db_exposes_delta(self):
        from ai.runners import arm_runner

        run, _row = self._run_and_result()
        for light in (True, False):
            items = arm_runner._batch_results_from_db(run, light=light)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["delta_id"], 5)
            self.assertEqual(items[0]["delta_name"], "DelTA4 at NIT1 Win10 x64")

    def test_result_body_endpoint_exposes_delta(self):
        from ai.admin.arm import admin_arm_solve_result_body_view
        from ai.models import AIModelTestResult

        _run, row = self._run_and_result()
        factory = RequestFactory()
        request = factory.get(f"/ai/admin/arm/solve/result/{row.pk}/body/")
        request.user = get_user_model().objects.create_user(
            username="delta-admin", password="***", is_staff=True, is_superuser=True)
        response = admin_arm_solve_result_body_view(request, row.pk)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content.decode())["result"]
        self.assertEqual(body["delta_id"], 5)
        self.assertEqual(body["delta_name"], "DelTA4 at NIT1 Win10 x64")

    def test_poll_reads_delta_from_dl_answer(self):
        """Поллинг get-solution-result отдаёт deltaId/deltaName — они
        попадают в результат пары."""
        from ai.runners import arm_runner

        def fake_send(session_id, node_id, code, file_extension, course_id=0, **kw):
            return {"queueId": 42, "message": "ok"}

        def fake_poll(session_id, queue_id):
            return {
                "isFinished": True,
                "comment": "Все тесты успешно пройдены",
                "deltaId": 5,
                "deltaName": "DelTA4 at NIT1 Win10 x64",
            }

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", fake_send), \
                patch("ai.integrations.dl_api_client.get_solution_result_from_dl", fake_poll):
            res = arm_runner._test_solution_on_dl(
                "SID", 2606747, "code...", ".mpc", max_polls=1, poll_interval=0,
            )
        self.assertEqual(res["delta_id"], 5)
        self.assertEqual(res["delta_name"], "DelTA4 at NIT1 Win10 x64")

class BatchPairFileNameAndTestDataTests(TransactionTestCase):
    """Подпись файла решения и данные проваленного теста.

    - файл, отправляемый в DL, подписан: ``<модель>_<task_id>.<ext>``
      («Gemma4_12445.mcp»), где task_id — ID задачи DL из get-task-info
      (fallback на node_id, если taskId ещё не подтянут);
    - для НЕ решённых пар забираются входные данные и эталонные ответы
      проваленных тестов (DL: get-failed-tests → get-test-data) — компактно,
      по записи на каждый подтверждённый провал.
    """

    def setUp(self):
        from ai.models import Task
        self.user = get_user_model().objects.create_user(
            username="filenm-user", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Тема имени", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=12345, task_id=12445, name="Задача", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".mcp",
        )

    def test_pair_file_name_is_signed(self):
        from ai.runners.arm_runner import _pair_file_name

        # Второй аргумент — task_id (ID задачи DL), а не node_id узла.
        self.assertEqual(
            _pair_file_name({"title": "Gemma4"}, 12445, ".mcp"), "Gemma4_12445.mcp",
        )
        # Кириллица/пробелы в названии модели — по контракту DL (латиница).
        name = _pair_file_name({"title": "Веб Ким"}, 7, ".mcp")
        self.assertRegex(name, r"^[A-Za-z0-9_-]+\.[A-Za-z0-9]+$")
        self.assertTrue(name.endswith(".mcp"))

    def test_operator_file_name_wins(self):
        from ai.runners.arm_runner import _pair_file_name

        self.assertEqual(
            _pair_file_name({"title": "Gemma4"}, 12345, ".mcp", "my_sol.mpc"),
            "my_sol.mpc",
        )

    def test_parse_dl_test_data_normalizes_legacy_dict(self):
        """Старые строки БД хранили ОДИН dict — parse отдаёт список, чтобы
        UI/тесты не знали про легаси-формат; битый JSON — пустой список."""
        from ai.services.dl_test_data import parse_dl_test_data

        legacy = {"test_number": 2, "input": "1 2\n", "expected_output": "3\n"}
        self.assertEqual(parse_dl_test_data(json.dumps(legacy)), [legacy])
        self.assertEqual(parse_dl_test_data(legacy), [legacy])
        self.assertEqual(parse_dl_test_data([legacy, "мусор"]), [legacy])
        self.assertEqual(parse_dl_test_data("not json"), [])
        self.assertEqual(parse_dl_test_data(""), [])
        self.assertEqual(parse_dl_test_data(None), [])

    def test_failed_test_data_is_compact(self):
        from ai.services.dl_test_data import TEST_DATA_CHARS_MAX, fetch_failed_test_data

        long_text = "x" * 20000
        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl",
                   return_value=[{"testNumber": 3, "canGetData": True}]), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl",
                      return_value={"input": long_text, "expected_output": "42"}):
            data = fetch_failed_test_data("DLSID", 77)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["test_number"], 3)
        self.assertEqual(data[0]["expected_output"], "42")
        self.assertTrue(data[0]["input_truncated"])
        self.assertLessEqual(len(data[0]["input"]), TEST_DATA_CHARS_MAX)

    def test_failed_test_data_collects_every_confirmed_failure(self):
        """DL может подтвердить провал на нескольких этапах — забираем данные
        КАЖДОГО теста (не только первого), дубли номеров схлопываем, а отказ
        DL по одному тесту не мешает остальным."""
        from ai.services.dl_test_data import fetch_failed_test_data

        responses = {
            1: {"input": "1\n", "expected_output": "2\n"},
            4: {},  # DL не выдал файлы конкретно по этому тесту (404)
            5: {"input": "5\n", "expected_output": "10\n"},
        }

        def fake_get_data(session_id, queue_id, test_number):
            return responses.get(test_number, {})

        failed = [
            {"testNumber": 1, "canGetData": True},
            {"testNumber": 1, "canGetData": True},   # дубль этапа
            {"testNumber": 2, "canGetData": False},  # выдача запрещена
            {"testNumber": 4, "canGetData": True},
            {"testNumber": 5, "canGetData": True},
        ]
        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl", return_value=failed), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl",
                      side_effect=fake_get_data) as data_call:
            data = fetch_failed_test_data("DLSID", 77)
        self.assertEqual([e["test_number"] for e in data], [1, 5])
        self.assertEqual(data[1]["expected_output"], "10\n")
        # Номер с canGetData=False в DL не ходим.
        asked = [call[0][2] for call in data_call.call_args_list]
        self.assertEqual(asked, [1, 4, 5])

    def test_failed_test_data_absent_without_permission(self):
        from ai.services.dl_test_data import fetch_failed_test_data

        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl",
                   return_value=[{"testNumber": 1, "canGetData": False}]), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl") as data_call:
            data = fetch_failed_test_data("DLSID", 77)
        self.assertEqual(data, [])
        data_call.assert_not_called()

    def test_failed_test_number_parsed_from_verdict(self):
        """Номер проваленного теста берём из вердикта DL — когда
        get-failed-tests ничего не отдал (или отдал без canGetData)."""
        from ai.integrations.dl_api_client import dl_failed_test_number_from_comment
        from ai.services.dl_test_data import fetch_failed_test_data

        self.assertEqual(
            dl_failed_test_number_from_comment("не пройден 2-й тест (неверный ответ)"),
            2,
        )
        self.assertEqual(dl_failed_test_number_from_comment("[test5]: Ошибка"), 5)
        self.assertEqual(dl_failed_test_number_from_comment("Wrong answer on test 3"), 3)
        self.assertEqual(dl_failed_test_number_from_comment("Ошибка компиляции"), 0)

        with patch("ai.integrations.dl_api_client.get_failed_tests_from_dl", return_value=[]), \
                patch("ai.integrations.dl_api_client.get_test_data_from_dl",
                      return_value={"input": "1 2\n", "expected_output": "3\n"}) as data_call:
            data = fetch_failed_test_data(
                "DLSID", 77, "не пройден 2-й тест (неверный ответ)",
            )
        self.assertEqual(data[0]["test_number"], 2)
        self.assertEqual(data_call.call_args[0][2], 2)

    def test_report_error_item_carries_test_number(self):
        """В «Ошибках по темам» позиция несёт номер проваленного теста."""
        from ai.runners.arm_runner import _build_batch_report

        report = _build_batch_report([
            {"model_key": "A", "model_title": "A", "topic_name": "Циклы",
             "verdict": "failed", "duration": 1.0, "task_node_id": 7,
             "task_name": "Зад7", "failure_reason": "wrong_answer",
             "dl_test_number": 2},
        ])
        item = report["errors_by_topic"][0]["items"][0]
        self.assertEqual(item["test_number"], 2)

    def test_dl_client_failed_tests_and_test_data(self):
        from ai.integrations import dl_api_client

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {
                "isFinished": True,
                "tests": [{"stepId": 1, "testNumber": 2, "result": "WA",
                            "message": "неверный ответ", "canGetData": True}],
            })
            tests = dl_api_client.get_failed_tests_from_dl("SID", 55)
        self.assertEqual(request.call_args.kwargs["json"],
                         {"sessionId": "SID", "queueId": 55})
        self.assertEqual(tests[0]["testNumber"], 2)

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(200, {
                "input": "1 2\n", "expectedOutput": "3\n",
            })
            data = dl_api_client.get_test_data_from_dl("SID", 55, 2)
        self.assertEqual(request.call_args.kwargs["json"],
                         {"sessionId": "SID", "queueId": 55, "testNumber": 2})
        self.assertEqual(data, {"input": "1 2\n", "expected_output": "3\n"})

    def test_dl_client_errors_give_empty_result(self):
        from ai.integrations import dl_api_client

        with patch("ai.integrations.dl_api_client._dl_request") as request:
            request.return_value = _fake_response(403, {"error": "no"})
            self.assertEqual(dl_api_client.get_failed_tests_from_dl("SID", 55), [])
            self.assertEqual(dl_api_client.get_test_data_from_dl("SID", 55, 1), {})

    def test_pair_row_stores_signed_file_name_and_test_data(self):
        """Прогон пары: в строке БД — подписанное имя файла и (для
        нерешённой пары) входные/выходные данные проваленного теста."""
        from ai.runners import arm_runner
        from ai.models import AIModelTestResult, AIModelTestRun

        async def handler(messages, conv_id):
            return ("program p; begin writeln(1); end.", 7, False, False, 0)

        captured = {}

        def fake_dl_test(session_id, node_id, code, ext, **kw):
            captured["file_name"] = kw.get("file_name")
            return {
                "verdict": "failed", "comment": "не пройден 1-й тест (неверный ответ)",
                "submit_error": "", "queue_id": 91, "delta_id": 0, "delta_name": "",
                "code_sent": code, "cancelled": False, "unauthorized": False,
            }

        run_id = "filenm-" + uuid.uuid4().hex[:8]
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
            with patch.object(arm_runner, "_test_solution_on_dl", side_effect=fake_dl_test), \
                    patch("ai.integrations.dl_api_client.get_failed_tests_from_dl",
                          return_value=[{"testNumber": 1, "canGetData": True}]), \
                    patch("ai.integrations.dl_api_client.get_test_data_from_dl",
                          return_value={"input": "2 3\n", "expected_output": "5\n"}):
                arm_runner._run_batch_job_worker(
                    run_id, [self.task.node_id],
                    [{"key": "M1", "title": "Gemma4", "handler": handler}],
                    self.user.id, "DLSID-1", ui_language="Русский", dl_test=True,
                )
        finally:
            arm_runner._jobs.pop(run_id, None)
        # Имя файла — подписанное: task_id задачи (12445), не node_id (12345).
        self.assertEqual(captured.get("file_name"), "Gemma4_12445.mcp")
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="M1")
        self.assertEqual(row.dl_file_name, "Gemma4_12445.mcp")
        # Данные проваленного теста — в строке прогона (список записей).
        data = json.loads(row.dl_test_data)
        self.assertEqual(data[0]["input"], "2 3\n")
        self.assertEqual(data[0]["expected_output"], "5\n")

class ArmDeltaSelectionTests(TestCase):
    """Выбор тестирующей машины (Дельты) в форме запуска ARM.

    Контракт DL v1.4.2: машина передаётся как ID ("5") или ТОЧНОЕ название
    ("DelTA4 at NIT1 Win10 x64"); пусто — машину назначает DL.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="delta_admin", password="x", email="d@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")

    def _post(self, payload, deltas=None):
        from ai.admin.arm import admin_arm_solve_start_view

        request = self.factory.post(
            "/ai/admin/arm/solve/start/", data=json.dumps(payload),
            content_type="application/json",
        )
        request.user = self.superuser
        request.session = {}
        options = deltas if deltas is not None else [
            {"id": 48, "name": "DelTA4_NIT0_W10_x64",
             "display_name": "DelTA4 at NIT0 Win10 x64", "is_working": True},
        ]
        with (
            patch("ai.admin.arm._resolve_session_id", return_value="sess-1"),
            patch("ai.admin.arm._resolve_active_course_id", return_value=(1450, "")),
            patch("ai.admin.arm._fetch_delta_options", return_value=options),
            patch("ai.admin.arm.start_batch_solve_run", return_value=("run-x", None)) as start_mock,
        ):
            response = admin_arm_solve_start_view(request)
        return response, start_mock

    def _payload(self, **extra):
        payload = {
            "node_ids": [101], "models": ["FakeModel"],
            "language_id": self.lang.id, "dl_test": True,
        }
        payload.update(extra)
        return payload

    def test_delta_id_passed_to_run(self):
        response, start_mock = self._post(self._payload(delta="48"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(start_mock.call_args.kwargs["delta"], "48")

    def test_delta_display_name_accepted(self):
        response, start_mock = self._post(
            self._payload(delta="DelTA4 at NIT0 Win10 x64"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            start_mock.call_args.kwargs["delta"], "DelTA4 at NIT0 Win10 x64")

    def test_unknown_delta_rejected(self):
        response, start_mock = self._post(self._payload(delta="999"))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(start_mock.called)

    def test_empty_delta_allows_automatic_assignment(self):
        response, start_mock = self._post(self._payload(delta=""))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(start_mock.call_args.kwargs["delta"], "")

    def test_delta_stored_in_run_params(self):
        """Машина сохраняется в снимке формы запуска (run_params)."""
        from ai.runners.arm_runner import start_batch_solve_run

        with (
            patch("ai.runners.arm_runner.get_runtime_model_handlers",
                  return_value={"Web_DeepSeek": {"title": "Web DS", "handler": None}}),
            patch("ai.runners.arm_runner.is_arm_solve_model", return_value=True),
            patch("ai.runners.arm_runner.threading.Thread") as thread_mock,
        ):
            run_id, error = start_batch_solve_run(
                [101], ["Web_DeepSeek"], 1, "sess-1",
                delta="48", file_name="my_run",
            )
        self.assertEqual(error, "")
        self.assertTrue(run_id)
        job = thread_mock.call_args.kwargs.get("kwargs", {})
        self.assertEqual(job.get("delta"), "48")
        self.assertEqual(job.get("file_name"), "my_run")

class ArmDeltaFormTests(_AdminViewRequestMixin, TestCase):
    """Селект тестирующей машины на странице ARM."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="delta_page", password="x", is_staff=True,
        )

    def test_page_has_delta_select(self):
        from ai.admin.arm import admin_arm_solve_view

        request = self._admin_request(self.user, path="/ai/admin/arm/solve/")
        options = [
            {"id": 48, "name": "DelTA4_NIT0_W10_x64",
             "display_name": "DelTA4 at NIT0 Win10 x64", "is_working": True},
        ]
        with (
            patch("ai.admin.arm._resolve_active_course_id", return_value=(1450, "")),
            patch("ai.admin.arm._fetch_delta_options", return_value=options),
            patch("ai.admin.arm.get_arm_solve_model_options", return_value=[]),
        ):
            response = admin_arm_solve_view(request)
        html = response.render().content.decode()
        self.assertIn('id="armDeltaSelect"', html)
        self.assertIn('name="delta"', html)
        self.assertIn("DelTA4 at NIT0 Win10 x64", html)

    def test_page_without_delta_list_still_renders(self):
        """Список машин недоступен — форма работает (машина назначается DL)."""
        from ai.admin.arm import admin_arm_solve_view

        request = self._admin_request(self.user, path="/ai/admin/arm/solve/")
        with (
            patch("ai.admin.arm._resolve_active_course_id", return_value=(1450, "")),
            patch("ai.admin.arm._fetch_delta_options", return_value=[]),
            patch("ai.admin.arm.get_arm_solve_model_options", return_value=[]),
        ):
            response = admin_arm_solve_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="armDeltaSelect"', response.render().content.decode())

class ArmWorkerQueueTests(TransactionTestCase):
    def setUp(self):
        from ai.models import AIModelTestRun

        self.AIModelTestRun = AIModelTestRun
        self.user = get_user_model().objects.create_user(
            username="armworker", password="x", is_staff=True,
        )
        self.handlers = {
            "Ollama_test": {"title": "Test", "handler": AsyncMock()},
        }

    def test_start_enqueues_without_local_job(self):
        from ai.runners import arm_runner

        with patch("ai.runners.arm_runner.get_runtime_model_handlers",
                   return_value=self.handlers), \
             patch("ai.runners.arm_runner.is_arm_solve_model", return_value=True), \
             patch("ai.services.job_queue.enqueue", return_value=True) as enq, \
             patch("ai.services.job_queue.worker_alive", return_value=True):
            run_id, error = arm_runner.start_batch_solve_run(
                [101], ["Ollama_test"], self.user.pk, "SID",
                executor="worker",
            )
        self.assertEqual(error, "")
        self.assertNotIn(run_id, arm_runner._jobs)
        run = self.AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.executor, self.AIModelTestRun.EXECUTOR_WORKER)
        enq.assert_called_once()
        # worker без run_id в payload падает KeyError'ом и прогон висит
        # «running» навсегда — контракт очереди обязан его передавать.
        payload = enq.call_args[0][0]
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["node_ids"], [101])

        # Регрессия: worker обязан поднять задание из payload. Раньше run_id
        # в задании не было, и `_execute` падал KeyError'ом — прогон навсегда
        # оставался «running».
        from ai.management.commands.run_arm_worker import Command

        with patch("ai.services.model_health.get_runtime_model_handlers",
                   return_value=self.handlers), \
             patch("ai.services.model_health.is_arm_solve_model", return_value=True), \
             patch("ai.runners.arm_runner._run_batch_job_worker") as worker_mock:
            Command()._execute(payload)
        worker_mock.assert_called_once()
        self.assertEqual(worker_mock.call_args[0][0], run_id)

    def test_update_job_writes_progress_to_db(self):
        from ai.runners import arm_runner

        run = self.AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex, status=self.AIModelTestRun.STATUS_RUNNING,
            executor=self.AIModelTestRun.EXECUTOR_WORKER,
        )
        arm_runner._jobs[run.run_id] = {
            "run_id": run.run_id, "completed_pairs": 3, "total_pairs": 10,
            "current_task_name": "Задача", "current_model_key": "m1",
        }
        try:
            arm_runner._update_job(run.run_id, completed_pairs=3)
        finally:
            arm_runner._jobs.pop(run.run_id, None)
        run.refresh_from_db()
        self.assertEqual(run.progress_done, 3)
        self.assertEqual(run.progress_total, 10)
        self.assertEqual(run.current_task_name, "Задача")
        self.assertIsNotNone(run.heartbeat_at)

    def test_pause_worker_without_local_job(self):
        from ai.runners import arm_runner

        run = self.AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex, status=self.AIModelTestRun.STATUS_RUNNING,
            executor=self.AIModelTestRun.EXECUTOR_WORKER,
        )
        self.assertTrue(arm_runner.pause_arm_run(run.run_id))
        run.refresh_from_db()
        self.assertEqual(run.status, self.AIModelTestRun.STATUS_PAUSED)
        self.assertTrue(arm_runner.resume_arm_run(run.run_id))
        run.refresh_from_db()
        self.assertEqual(run.status, self.AIModelTestRun.STATUS_RUNNING)

class ArmWorkerCommandTests(TestCase):
    def test_once_with_empty_queue_exits(self):
        from django.core.management import call_command
        from io import StringIO

        out = StringIO()
        with patch(
            "ai.management.commands.run_arm_worker.requeue_processing",
            return_value=0,
        ), patch(
            "ai.management.commands.run_arm_worker.reserve",
            return_value=None,
        ), patch(
            "ai.management.commands.run_arm_worker.mark_worker_alive",
        ):
            call_command("run_arm_worker", once=True, stdout=out)
        self.assertIn("ARM worker запущен", out.getvalue())

class DeleteArmRunStatsTests(TestCase):
    """delete_arm_run вычитает вклад пары из ОБЕИХ скоуп-строк (тема + язык),
    язык прогона — из run_params.language_id; тема — из topic_id_snapshot
    (снимок task.topic_id на момент записи). Легаси-прогоны без языка
    уменьшают только (NULL, NULL)-строку."""

    def setUp(self):
        from ai.management.commands.delete_arm_run import Command
        self.cmd = Command()
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang)

    @staticmethod
    def _res(key, verdict, duration, topic_id):
        return SimpleNamespace(
            model_key=key, verdict=verdict, duration_seconds=duration,
            topic_id_snapshot=topic_id,
        )

    def test_per_scope_deltas_buckets(self):
        # Тема-бакет видит только пары с этой темой; языковой — все три
        # (зеркально record_batch_solve_stats: solved/failed считаются,
        # skipped не считается И не даёт длительности).
        results = [
            self._res("K1", "solved", 2.0, self.topic.pk),
            self._res("K1", "failed", 4.0, self.topic.pk),
            self._res("K1", "skipped", 99.0, None),
        ]
        deltas = self.cmd._per_scope_deltas(results, self.lang.pk)
        topic_bucket = deltas[("K1", self.lang.pk, self.topic.pk)]
        self.assertEqual((topic_bucket["solved"], topic_bucket["total"]), (1, 2))
        self.assertEqual((topic_bucket["dur_n"], topic_bucket["dur_sum"]), (2, 6.0))
        lang_bucket = deltas[("K1", self.lang.pk, None)]
        self.assertEqual((lang_bucket["solved"], lang_bucket["total"]), (1, 2))
        self.assertEqual((lang_bucket["dur_n"], lang_bucket["dur_sum"]), (2, 6.0))

    def test_legacy_run_without_language(self):
        deltas = self.cmd._per_scope_deltas([self._res("K1", "solved", 2.0, self.topic.pk)], None)
        self.assertEqual(list(deltas.keys()), [("K1", None, None)])

    def test_subtract_stats_floors_at_zero(self):
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([{
            "model_key": "K1", "model_title": "M", "verdict": "solved",
            "duration": 2.0,
            "programming_language_id": self.lang.pk, "topic_id": self.topic.pk,
        }])
        # Вычитаем БОЛЬШЕ, чем есть в теме-строке: пол на нуле (Greatest),
        # не минус. Языковую строку дельта не трогает.
        deltas = {("K1", self.lang.pk, self.topic.pk): {"solved": 5, "total": 5, "dur_n": 5, "dur_sum": 50.0}}
        self.cmd._subtract_stats(deltas, apply=True)
        row = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk, topic_id=self.topic.pk)
        self.assertEqual((row.solved_count, row.total_count), (0, 0))
        self.assertEqual((row.duration_count, row.duration_sum), (0, 0.0))
        legacy = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk, topic__isnull=True)
        self.assertEqual((legacy.solved_count, legacy.total_count), (1, 1))

    def test_subtract_from_both_scoped_rows(self):
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([{
            "model_key": "K1", "model_title": "M", "verdict": "solved",
            "duration": 2.0,
            "programming_language_id": self.lang.pk, "topic_id": self.topic.pk,
        }])
        results = [self._res("K1", "solved", 2.0, self.topic.pk)]
        self.cmd._subtract_stats(self.cmd._per_scope_deltas(results, self.lang.pk), apply=True)
        for row in AIModelStats.objects.filter(model_key="K1"):
            self.assertEqual(row.total_count, 0)
        self.assertEqual(AIModelStats.objects.filter(total_count=0).count(), 2)
