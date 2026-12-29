"""Дополнительные unit-тесты сервисов: очередь check_ai, перевод дока,
кэш решений и резолвинг промптов (_extra)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.models import (
    AICheckBatch,
    AICheckBatchFile,
    AIRequestLog,
    ExternalDLAccount,
    ProgrammingLanguage,
    Prompt,
    SharedPrompt,
    TaskSolution,
    Topic,
)
from ai.services.similar_check import SIMILAR_CONFIRM_PERCENT, Match


def _match(percent, sent_at, log_id=1):
    return Match(
        log_id=log_id,
        percent=percent,
        kind="exact",
        sent_at=sent_at,
        delta_seconds=-5,
        author="Иванов",
        username="ivanov",
        model="Web_DeepSeek",
        mode="solve",
        task_node_id=1,
        same_task=True,
        same_user=True,
    )


# ---------------------------------------------------------------------------
# ai/services/check_ai_queue.py
# ---------------------------------------------------------------------------


class CheckAiQueueSimilarResultTests(SimpleTestCase):
    def _item(self, source="int a;", relative_path="group/student(uid=123).c"):
        return SimpleNamespace(
            pk=1,
            source_text=source,
            relative_path=relative_path,
        )

    def test_context_none_without_uid_returns_empty(self):
        from ai.services.check_ai_queue import _similar_result

        with patch("ai.services.check_ai_queue.find_matches") as find:
            result = _similar_result(self._item(relative_path="group/a.c"), None)
        self.assertEqual(result, {})
        find.assert_not_called()

    def test_context_none_uses_uid_from_filename(self):
        from ai.services.check_ai_queue import _similar_result

        sent_at = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        match = _match(90.0, sent_at)
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]) as find:
            result = _similar_result(self._item(), None)
        find.assert_called_once_with(text="int a;", user_id="123")
        self.assertTrue(result["similar_confirmed"])
        self.assertTrue(result["pangram_skipped"])
        self.assertEqual(result["similar_sent_at"], sent_at.isoformat())
        self.assertEqual(result["similar_count"], 1)

    def test_context_copy_parses_submitted_at(self):
        from ai.services.check_ai_queue import _similar_result

        sent_at = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        match = _match(90.0, sent_at)
        context = {
            "user_id": "123",
            "submitted_at": "2026-01-01T00:00:00+00:00",
            "task_node_id": 5,
        }
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]) as find:
            result = _similar_result(self._item(), context)
        self.assertEqual(
            find.call_args.kwargs["submitted_at"],
            datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
        )
        self.assertTrue(result["similar_confirmed"])
        # Контекст не мутируется.
        self.assertEqual(context["submitted_at"], "2026-01-01T00:00:00+00:00")

    def test_context_copy_keeps_none_submitted_at(self):
        from ai.services.check_ai_queue import _similar_result

        with patch("ai.services.check_ai_queue.find_matches", return_value=[]) as find:
            result = _similar_result(self._item(), {"user_id": "123", "submitted_at": None})
        self.assertEqual(result, {})
        self.assertIsNone(find.call_args.kwargs["submitted_at"])

    def test_exception_is_swallowed_only_without_context(self):
        from ai.services.check_ai_queue import _similar_result

        with patch("ai.services.check_ai_queue.find_matches", side_effect=RuntimeError("boom")):
            self.assertEqual(_similar_result(self._item(), None), {})
        with patch("ai.services.check_ai_queue.find_matches", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                _similar_result(self._item(), {"user_id": "123", "submitted_at": None})

    def test_weak_match_ignored_without_context_but_kept_with_context(self):
        from ai.services.check_ai_queue import _similar_result

        sent_at = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        match = _match(SIMILAR_CONFIRM_PERCENT - 1, sent_at)
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]):
            self.assertEqual(_similar_result(self._item(), None), {})
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]):
            result = _similar_result(self._item(), {"user_id": "123", "submitted_at": None})
        self.assertFalse(result["similar_confirmed"])
        self.assertFalse(result["pangram_skipped"])
        self.assertEqual(result["similar_sent_at"], sent_at.isoformat())


class CheckAiQueueProcessTests(TestCase):
    def setUp(self):
        self.batch = AICheckBatch.objects.create(checker_name="checker")

    def _file(self, **kwargs):
        return self.batch.files.create(**kwargs)

    @patch("ai.services.check_ai_queue.check_text")
    def test_confirmed_similar_keeps_short_input_and_skips_pangram(self, check):
        from ai.services.check_ai_queue import process_next_file

        item = self._file(
            relative_path="a.c", source_text="int a;",
            result={
                "short_input": True,
                "_dl_context": {"user_id": "1", "submitted_at": None},
            },
        )
        match = _match(95.0, timezone.now())
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]):
            self.assertTrue(process_next_file())
        check.assert_not_called()
        item.refresh_from_db()
        self.assertEqual(item.status, AICheckBatchFile.Status.DONE)
        self.assertTrue(item.result["short_input"])
        self.assertTrue(item.result["similar_confirmed"])
        self.assertNotIn("_dl_context", item.result)
        self.assertIsNotNone(item.checked_at)
        self.assertGreaterEqual(item.duration_seconds, 0)

    @patch("ai.services.check_ai_queue.check_text")
    def test_weak_similar_merges_pangram_and_similar_result(self, check):
        from ai.services.check_ai_queue import process_next_file

        item = self._file(
            relative_path="a.c", source_text="int a;",
            result={"_dl_context": {"user_id": "1", "submitted_at": None}},
        )
        check.return_value = {"ai_percent": 12.0}
        match = _match(50.0, timezone.now())
        with patch("ai.services.check_ai_queue.find_matches", return_value=[match]):
            self.assertTrue(process_next_file())
        item.refresh_from_db()
        self.assertEqual(item.result["ai_percent"], 12.0)
        self.assertFalse(item.result["similar_confirmed"])
        self.assertEqual(item.result["similar_count"], 1)

    @patch("ai.services.check_ai_queue.check_text", side_effect=RuntimeError("boom"))
    def test_generic_exception_sets_error_status(self, _check):
        from ai.services.check_ai_queue import process_next_file

        item = self._file(relative_path="a.c", source_text="int a;")
        with patch("ai.services.check_ai_queue.find_matches", return_value=[]):
            self.assertTrue(process_next_file())
        item.refresh_from_db()
        self.assertEqual(item.status, AICheckBatchFile.Status.ERROR)
        self.assertEqual(item.error, "Не удалось проверить файл.")

    def test_no_pending_files_returns_false(self):
        from ai.services.check_ai_queue import process_next_file

        self._file(status=AICheckBatchFile.Status.DONE, relative_path="done.c")
        self.assertFalse(process_next_file())

    @patch("ai.services.check_ai_queue._process_file", return_value=True)
    def test_postgres_advisory_lock_acquired_and_released(self, process):
        from ai.services.check_ai_queue import process_next_file

        self._file(relative_path="a.c", source_text="x")
        fake_cursor = MagicMock()
        fake_cursor.fetchone.return_value = (True,)
        fake_cursor.__enter__.return_value = fake_cursor
        fake_connection = MagicMock(vendor="postgresql")
        fake_connection.cursor.return_value = fake_cursor
        with patch("ai.services.check_ai_queue.connection", fake_connection):
            self.assertTrue(process_next_file())
        process.assert_called_once()
        executed = [call.args[0] for call in fake_cursor.execute.call_args_list]
        self.assertEqual(executed[0], "SELECT pg_try_advisory_lock(%s)")
        self.assertEqual(executed[-1], "SELECT pg_advisory_unlock(%s)")

    @patch("ai.services.check_ai_queue._process_file", return_value=True)
    def test_postgres_lock_busy_returns_false(self, process):
        from ai.services.check_ai_queue import process_next_file

        self._file(relative_path="a.c", source_text="x")
        fake_cursor = MagicMock()
        fake_cursor.fetchone.return_value = (False,)
        fake_cursor.__enter__.return_value = fake_cursor
        fake_connection = MagicMock(vendor="postgresql")
        fake_connection.cursor.return_value = fake_cursor
        with patch("ai.services.check_ai_queue.connection", fake_connection):
            self.assertFalse(process_next_file())
        process.assert_not_called()
        # Блокировка не бралась — unlock не зовём.
        self.assertEqual(fake_cursor.execute.call_count, 1)

    def test_worker_loop_uses_sleep_and_swallows_errors(self):
        from ai.services import check_ai_queue

        sleeps = []

        class Stop(BaseException):
            pass

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise Stop

        with patch.object(check_ai_queue, "sleep", side_effect=fake_sleep), \
                patch.object(check_ai_queue, "close_old_connections",
                             side_effect=RuntimeError("db down")), \
                patch.object(check_ai_queue, "process_next_file") as process, \
                patch.object(check_ai_queue.connection, "close") as close:
            with self.assertRaises(Stop):
                check_ai_queue._run_worker()
        self.assertEqual(sleeps, [2, 15])
        process.assert_not_called()
        close.assert_called_once()

    def test_worker_loop_processes_and_sleeps_when_queue_empty(self):
        from ai.services import check_ai_queue

        class Stop(BaseException):
            pass

        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise Stop

        with patch.object(check_ai_queue, "sleep", side_effect=fake_sleep), \
                patch.object(check_ai_queue, "close_old_connections") as close, \
                patch.object(check_ai_queue, "process_next_file", return_value=False):
            with self.assertRaises(Stop):
                check_ai_queue._run_worker()
        self.assertEqual(sleeps, [2, 2])
        close.assert_called_once()

    def test_start_worker_spawns_daemon_thread(self):
        from ai.services import check_ai_queue

        with patch.object(check_ai_queue.threading, "Thread") as thread_cls:
            check_ai_queue.start_check_ai_worker()
        thread_cls.assert_called_once_with(
            target=check_ai_queue._run_worker,
            name="ai-check-queue",
            daemon=True,
        )
        thread_cls.return_value.start.assert_called_once()


# ---------------------------------------------------------------------------
# ai/services/doc_translation.py
# ---------------------------------------------------------------------------


class DocTranslationExtraTests(SimpleTestCase):
    def test_split_markdown_blocks_handles_fences_tables_and_single_pipe(self):
        from ai.services.doc_translation import split_markdown_blocks

        text = (
            "Вступление\n"
            "| одиночная строка |\n"
            "~~~js\nlet x = 1;\n~~~\n"
            "| A | B |\n| 1 | 2 |\n"
            "Финал"
        )
        blocks = split_markdown_blocks(text)
        self.assertEqual(
            [kind for kind, _ in blocks],
            ["text", "text", "code", "table", "text"],
        )
        self.assertEqual("\n".join(block for _, block in blocks), text)
        self.assertEqual(blocks[1][1], "| одиночная строка |")
        self.assertEqual(blocks[2][1], "~~~js\nlet x = 1;\n~~~")
        self.assertEqual(blocks[3][1], "| A | B |\n| 1 | 2 |")

    def test_split_markdown_blocks_unclosed_fence_runs_to_eof(self):
        from ai.services.doc_translation import split_markdown_blocks

        blocks = split_markdown_blocks("Текст\n```python\nprint(1)")
        self.assertEqual(blocks, [
            ("text", "Текст"),
            ("code", "```python\nprint(1)"),
        ])

    def test_split_markdown_blocks_empty_text(self):
        from ai.services.doc_translation import split_markdown_blocks

        # split("\n") даёт один пустой элемент — блоки покрывают текст ровно.
        self.assertEqual(split_markdown_blocks(""), [("text", "")])

    def test_protect_markdown_protects_inline_code_link_heading_and_placeholder(self):
        from ai.services.doc_translation import _protect_markdown

        protected, placeholders = _protect_markdown(
            "## Заголовок {тема}\nКод `x = 1` и [ссылка](https://e.com)"
        )
        self.assertNotIn("## ", protected)
        self.assertNotIn("`x = 1`", protected)
        self.assertNotIn("[ссылка]", protected)
        self.assertNotIn("{тема}", protected)
        self.assertIn("@@PH", protected)
        self.assertEqual(
            placeholders,
            ["{тема}", "`x = 1`", "[ссылка](https://e.com)", "## "],
        )

    def test_chunk_ok_rejects_error_patterns_case_insensitively(self):
        from ai.services.doc_translation import _chunk_ok

        self.assertTrue(_chunk_ok("Перевод готов"))
        self.assertFalse(_chunk_ok("RATE LIMIT exceeded"))
        self.assertFalse(_chunk_ok("ошибка api 500"))

    def test_split_text_block_reconstructs_paragraphs_and_lines(self):
        from ai.services.doc_translation import _split_text_block

        # Малый лимит: параграф из двух строк не влезает целиком.
        text = "aaa\nbbb\n\nccc"
        parts = _split_text_block(text, max_len=5)
        self.assertEqual("".join(joiner + chunk for joiner, chunk in parts), text)
        self.assertEqual(parts, [("", "aaa"), ("\n", "bbb"), ("\n\n", "ccc")])

    def test_split_text_block_hard_splits_overlong_line(self):
        from ai.services.doc_translation import _split_text_block

        parts = _split_text_block("abcdefghij", max_len=4)
        self.assertEqual(parts, [("", "abcd"), ("", "efgh"), ("", "ij")])

    def test_translate_chunk_safe_retries_after_exception_and_error_pattern(self):
        from ai.services.doc_translation import _translate_chunk_safe

        with patch(
            "ai.services.doc_translation._translate_chunk",
            side_effect=[RuntimeError("down"), "хороший перевод"],
        ) as translate, patch("ai.services.doc_translation.time.sleep") as sleep:
            self.assertEqual(_translate_chunk_safe("привет", "en"), "хороший перевод")
        self.assertEqual(translate.call_count, 2)
        sleep.assert_called_once()

        with patch(
            "ai.services.doc_translation._translate_chunk",
            side_effect=["rate limit", "второй перевод"],
        ) as translate, patch("ai.services.doc_translation.time.sleep") as sleep:
            self.assertEqual(_translate_chunk_safe("привет", "en"), "второй перевод")
        self.assertEqual(translate.call_count, 2)
        sleep.assert_called_once()

    def test_translate_chunk_safe_returns_empty_after_second_failure(self):
        from ai.services.doc_translation import _translate_chunk_safe

        with patch(
            "ai.services.doc_translation._translate_chunk",
            side_effect=RuntimeError("down"),
        ), patch("ai.services.doc_translation.time.sleep"):
            self.assertEqual(_translate_chunk_safe("привет", "en"), "")
        with patch(
            "ai.services.doc_translation._translate_chunk",
            side_effect=["timeout connecting", "timeout connecting"],
        ), patch("ai.services.doc_translation.time.sleep"):
            self.assertEqual(_translate_chunk_safe("привет", "en"), "")

    def test_translate_chunk_safe_first_success_does_not_sleep(self):
        from ai.services.doc_translation import _translate_chunk_safe

        with patch("ai.services.doc_translation._translate_chunk", return_value="ok") as translate, \
                patch("ai.services.doc_translation.time.sleep") as sleep:
            self.assertEqual(_translate_chunk_safe("привет", "en"), "ok")
        translate.assert_called_once()
        sleep.assert_not_called()

    def test_translate_text_block_passes_whitespace_chunks_without_calling_google(self):
        from ai.services.doc_translation import _translate_text_block

        with patch("ai.services.doc_translation._translate_chunk") as translate:
            result = _translate_text_block("   \n  ", "en")
        self.assertEqual(result, "   \n  ")
        translate.assert_not_called()

    def test_translate_text_block_returns_none_when_chunk_failed(self):
        from ai.services.doc_translation import _translate_text_block

        with patch("ai.services.doc_translation._translate_chunk_safe", return_value=""), \
                patch("ai.services.doc_translation.logger") as logger:
            self.assertIsNone(_translate_text_block("Привет", "en"))
        logger.error.assert_called()

    def test_translate_text_block_swallows_unexpected_exception(self):
        from ai.services.doc_translation import _translate_text_block

        with patch("ai.services.doc_translation._split_text_block",
                   side_effect=RuntimeError("boom")), \
                patch("ai.services.doc_translation.logger") as logger:
            self.assertIsNone(_translate_text_block("Привет", "en"))
        logger.error.assert_called()

    def test_translate_markdown_edge_cases(self):
        from ai.services.doc_translation import translate_markdown

        with patch("ai.services.doc_translation._translate_chunk") as translate:
            self.assertEqual(translate_markdown("", "en"), ("", 0))
            self.assertEqual(translate_markdown("   ", "en"), ("   ", 0))
            self.assertEqual(translate_markdown("Привет", "de"), ("Привет", 0))
            # Без кириллицы текстовый блок не переводится.
            self.assertEqual(translate_markdown("Hello world", "en"), ("Hello world", 0))
        translate.assert_not_called()

    def test_translate_markdown_counts_failed_blocks_and_keeps_originals(self):
        from ai.services.doc_translation import translate_markdown

        text = "Первый абзац\n```\nx\n```\nВторой абзац"
        with patch(
            "ai.services.doc_translation._translate_text_block",
            side_effect=["First", None],
        ):
            out, failed = translate_markdown(text, "en")
        self.assertEqual(failed, 1)
        self.assertEqual(out, "First\n```\nx\n```\nВторой абзац")


# ---------------------------------------------------------------------------
# ai/services/solution_cache.py
# ---------------------------------------------------------------------------


class SolutionCacheExtraTests(TestCase):
    def setUp(self):
        self.user, _ = get_user_model().objects.get_or_create(username="sol-extra")
        self.lang = ProgrammingLanguage.objects.create(language_name="PascalExtra")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы extra", programming_language=self.lang,
        )

    def test_record_batch_solution_validates_inputs_and_skips_existing(self):
        from ai.services.solution_cache import record_batch_solution

        self.assertIsNone(record_batch_solution(node_id=None, code="x"))
        self.assertIsNone(record_batch_solution(node_id=1, code=""))
        self.assertEqual(
            record_batch_solution(
                node_id=1, programming_language_id=self.lang.pk, code="code1",
            ),
            "saved",
        )
        self.assertEqual(
            record_batch_solution(
                node_id=1, programming_language_id=self.lang.pk, code="code2",
            ),
            "skipped",
        )
        solution = TaskSolution.objects.get(task_node_id=1)
        self.assertEqual(solution.code, "code1")

    def test_record_batch_solution_with_tree_path_and_same_path_branch(self):
        from ai.services.solution_cache import record_batch_solution

        result = record_batch_solution(
            node_id=10, programming_language_id=self.lang.pk, code="code",
            tree_path="Курс\\Тема\\Задача",
        )
        self.assertEqual(result, "saved")
        self.assertEqual(TaskSolution.objects.get(task_node_id=10).tree_path, "Курс\\Тема\\Задача")

        # Не-passed запись с тем же путём обновляется без лишнего update.
        TaskSolution.objects.filter(task_node_id=10).update(
            verdict=TaskSolution.VERDICT_FAILED,
        )
        with patch("ai.services.solution_cache._update_tree_path") as update_path:
            self.assertEqual(
                record_batch_solution(
                    node_id=10, programming_language_id=self.lang.pk, code="new",
                    tree_path="Курс\\Тема\\Задача",
                ),
                "saved",
            )
        update_path.assert_not_called()
        self.assertEqual(
            TaskSolution.objects.get(task_node_id=10).verdict,
            TaskSolution.VERDICT_PASSED,
        )

        # Не-passed запись без переданного пути и с уже заполненным tree_path
        # не дёргает DL за путём.
        TaskSolution.objects.filter(task_node_id=10).update(
            verdict=TaskSolution.VERDICT_FAILED,
        )
        with patch("ai.integrations.dl_api_client.fetch_task_info") as fetch:
            self.assertEqual(
                record_batch_solution(
                    node_id=10, programming_language_id=self.lang.pk, code="newer",
                    session_id="SID", course_id=1450,
                ),
                "saved",
            )
        fetch.assert_not_called()

    def test_record_batch_solution_updates_empty_tree_path_from_dl(self):
        from ai.services.solution_cache import record_batch_solution

        with patch(
            "ai.integrations.dl_api_client.fetch_task_info",
            return_value={"path": "Курс\\Тема\\Задача"},
        ) as fetch:
            self.assertEqual(
                record_batch_solution(
                    node_id=11, programming_language_id=self.lang.pk, code="code",
                    course_id=1450, session_id="SID",
                ),
                "saved",
            )
        fetch.assert_called_once()
        self.assertEqual(TaskSolution.objects.get(task_node_id=11).tree_path, "Курс\\Тема\\Задача")

    def test_record_batch_solution_swallows_exceptions(self):
        from ai.services.solution_cache import record_batch_solution

        with patch(
            "ai.models.TaskSolution.objects.update_or_create",
            side_effect=RuntimeError("db down"),
        ):
            self.assertIsNone(
                record_batch_solution(node_id=12, programming_language_id=None, code="x"),
            )

    def test_find_passed_solution_requires_node_and_passed_verdict(self):
        from ai.services.solution_cache import find_passed_solution

        self.assertIsNone(find_passed_solution(None, self.lang.pk))
        TaskSolution.objects.create(
            task_node_id=20, programming_language_id=self.lang.pk, code="p",
            verdict=TaskSolution.VERDICT_PENDING,
        )
        self.assertIsNone(find_passed_solution(20, self.lang.pk))
        TaskSolution.objects.filter(task_node_id=20).update(verdict=TaskSolution.VERDICT_PASSED)
        self.assertIsNotNone(find_passed_solution(20, self.lang.pk))
        # Пустой язык эквивалентен None.
        TaskSolution.objects.create(
            task_node_id=21, programming_language_id=None, code="p",
            verdict=TaskSolution.VERDICT_PASSED,
        )
        self.assertIsNotNone(find_passed_solution(21, ""))

    def test_find_topic_example_validation_and_exclusions(self):
        from ai.services.solution_cache import find_topic_example

        self.assertIsNone(find_topic_example(None, topic_id=self.topic.pk))
        self.assertIsNone(find_topic_example(self.lang.pk, topic_id=None, topic_name="  "))
        TaskSolution.objects.create(
            task_node_id=30, programming_language_id=self.lang.pk, code="",
            verdict=TaskSolution.VERDICT_PASSED, topic_id=self.topic.pk,
        )
        TaskSolution.objects.create(
            task_node_id=31, programming_language_id=self.lang.pk, code="good",
            verdict=TaskSolution.VERDICT_PENDING, topic_id=self.topic.pk,
        )
        self.assertIsNone(find_topic_example(self.lang.pk, topic_id=self.topic.pk))
        wanted = TaskSolution.objects.create(
            task_node_id=32, programming_language_id=self.lang.pk, code="good",
            verdict=TaskSolution.VERDICT_PASSED, topic_id=self.topic.pk,
        )
        self.assertEqual(
            find_topic_example(self.lang.pk, topic_id=self.topic.pk).pk, wanted.pk,
        )
        self.assertIsNone(
            find_topic_example(
                self.lang.pk, topic_id=self.topic.pk, exclude_node_id=32,
            ),
        )
        other = TaskSolution.objects.create(
            task_node_id=33, programming_language_id=self.lang.pk, code="other",
            verdict=TaskSolution.VERDICT_PASSED, topic_name="другая тема",
        )
        self.assertEqual(
            find_topic_example(
                self.lang.pk, topic_id=self.topic.pk.bit_length(), exclude_node_id=32,
            ),
            None,
        )
        self.assertEqual(
            find_topic_example(self.lang.pk, topic_name="ДРУГАЯ ТЕМА").pk, other.pk,
        )

    def test_find_topic_example_name_falls_back_to_python_casefold(self):
        from ai.services.solution_cache import find_topic_example

        TaskSolution.objects.create(
            task_node_id=40, programming_language_id=self.lang.pk, code="good",
            verdict=TaskSolution.VERDICT_PASSED, topic_name="Массивы",
        )
        # На SQLite iexact не сравнивает кириллицу регистронезависимо —
        # срабатывает Python-страховка (на Postgres — SQL-ветка).
        found = find_topic_example(self.lang.pk, topic_name="массивы")
        self.assertIsNotNone(found)
        self.assertEqual(found.topic_name, "Массивы")

    def test_record_submission_without_log_uses_empty_context(self):
        from ai.services.solution_cache import record_submission

        solution = record_submission(
            50, "begin end.", programming_language_id=self.lang.pk,
            identity=None, course_id=None,
        )
        self.assertIsNotNone(solution)
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_PENDING)
        self.assertEqual(solution.model_key, "")
        self.assertEqual(solution.model_title, "")
        self.assertEqual(solution.external_user_id, "")

    def test_record_submission_copies_topic_and_prompt_from_last_log(self):
        from ai.services.solution_cache import record_submission

        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=51,
            model_names=["Ollama_Gemma_4_Cloud"],
            topic_id=self.topic.pk,
            topic_name="Массивы extra",
            prompt_id=7,
            prompt_name="Мой промпт",
        )
        solution = record_submission(
            51, "begin end.", programming_language_id=self.lang.pk,
            identity={"external_user_id": "42", "user": self.user},
            queue_id=99,
        )
        self.assertEqual(solution.topic_id, self.topic.pk)
        self.assertEqual(solution.prompt_id, 7)
        self.assertEqual(solution.model_key, "Ollama_Gemma_4_Cloud")
        self.assertEqual(solution.external_user_id, "42")
        self.assertEqual(solution.created_by_id, self.user.pk)

    def test_record_submission_log_with_empty_context_keeps_existing_values(self):
        from ai.services.solution_cache import record_submission

        TaskSolution.objects.create(
            task_node_id=52, programming_language_id=self.lang.pk, code="old",
            verdict=TaskSolution.VERDICT_FAILED, topic_id=self.topic.pk,
            topic_name="Старая тема", prompt_id=3, prompt_name="Старый промпт",
        )
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=52,
            model_names=[],
            topic_id=None, topic_name="",
            prompt_id=None, prompt_name="",
        )
        solution = record_submission(52, "new", programming_language_id=self.lang.pk)
        self.assertEqual(solution.topic_id, self.topic.pk)
        self.assertEqual(solution.topic_name, "Старая тема")
        self.assertEqual(solution.prompt_id, 3)
        self.assertEqual(solution.prompt_name, "Старый промпт")

    def test_record_submission_swallows_exceptions(self):
        from ai.services.solution_cache import record_submission

        with patch("ai.services.solution_cache.last_solve_model",
                   side_effect=RuntimeError("boom")):
            self.assertIsNone(record_submission(53, "code"))

    def test_update_tree_path_skips_and_updates(self):
        from ai.services.solution_cache import _update_tree_path

        solution = TaskSolution.objects.create(
            task_node_id=60, programming_language_id=self.lang.pk, code="x",
        )
        with patch("ai.integrations.dl_api_client.fetch_task_info") as fetch:
            _update_tree_path(solution, session_id=None, course_id=1450)
            _update_tree_path(solution, session_id="SID", course_id=None)
        fetch.assert_not_called()

        with patch("ai.integrations.dl_api_client.fetch_task_info",
                   side_effect=RuntimeError("DL down")):
            _update_tree_path(solution, session_id="SID", course_id=1450)

        with patch("ai.integrations.dl_api_client.fetch_task_info",
                   return_value={"path": ""}):
            _update_tree_path(solution, session_id="SID", course_id=1450)
        solution.refresh_from_db()
        self.assertEqual(solution.tree_path, "")

        with patch("ai.integrations.dl_api_client.fetch_task_info",
                   return_value={"path": "Курс\\Задача"}):
            _update_tree_path(solution, session_id="SID", course_id=1450)
        solution.refresh_from_db()
        self.assertEqual(solution.tree_path, "Курс\\Задача")

    def test_record_result_validates_queue_and_finished(self):
        from ai.services.solution_cache import record_result

        self.assertEqual(record_result(None, "ok"), (None, None, False))
        self.assertEqual(record_result(1, "ok", finished=False), (None, None, False))
        self.assertEqual(record_result(9999, "ok"), (None, None, False))

    def test_record_result_failed_verdict_updates_log_and_stats(self):
        from ai.models import AIModelStats
        from ai.services.solution_cache import record_result

        sent_at = timezone.now() - timedelta(seconds=5)
        log = AIRequestLog.objects.create(
            sent_at=sent_at,
            status=AIRequestLog.STATUS_ERROR,
            mode=AIRequestLog.MODE_TESTING,
            response_text="Ответ модели",
        )
        solution = TaskSolution.objects.create(
            task_node_id=70, programming_language_id=self.lang.pk, code="bad",
            queue_id=777, verdict=TaskSolution.VERDICT_PENDING, test_log=log,
            model_key="K1", model_title="M1", topic_id=self.topic.pk,
        )
        solution, verdict, solved = record_result(777, "Неверный ответ")
        self.assertFalse(solved)
        self.assertEqual(verdict, "failed")
        solution.refresh_from_db()
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_FAILED)
        self.assertEqual(solution.dl_comment, "Неверный ответ")
        self.assertIsNone(solution.queue_id)
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.response_text, "Ответ модели\nDL: Неверный ответ")
        self.assertGreaterEqual(log.duration_seconds, 0)
        self.assertIsNotNone(log.received_at)
        row = AIModelStats.objects.get(model_key="K1", topic_id=self.topic.pk)
        self.assertEqual((row.solved_count, row.total_count), (0, 1))

    def test_record_result_truncates_long_log_response(self):
        from ai.services.solution_cache import record_result

        log = AIRequestLog.objects.create(
            sent_at=timezone.now(),
            status=AIRequestLog.STATUS_ERROR,
            mode=AIRequestLog.MODE_TESTING,
            response_text="x" * 20050,
        )
        TaskSolution.objects.create(
            task_node_id=72, programming_language_id=self.lang.pk, code="bad",
            queue_id=779, verdict=TaskSolution.VERDICT_PENDING, test_log=log,
        )
        solution, verdict, _solved = record_result(779, "Неверный ответ")
        log.refresh_from_db()
        self.assertEqual(solution.verdict, TaskSolution.VERDICT_FAILED)
        self.assertEqual(len(log.response_text), 20000)
        self.assertTrue(log.response_text.startswith("x" * 19990))
        self.assertEqual(verdict, "failed")

    def test_record_result_without_log_uses_submitted_at_and_none_duration(self):
        from ai.services.solution_cache import record_result

        TaskSolution.objects.create(
            task_node_id=71, programming_language_id=None, code="bad",
            queue_id=778, verdict=TaskSolution.VERDICT_PENDING,
            submitted_at=timezone.now() - timedelta(seconds=3),
            model_key="", model_title="",
        )
        solution, verdict, solved = record_result(778, "")
        self.assertFalse(solved)
        self.assertEqual(verdict, "failed")
        self.assertEqual(solution.dl_comment, "")

    def test_mark_cache_used_increments_and_swallows_errors(self):
        from ai.services.solution_cache import mark_cache_used

        solution = TaskSolution.objects.create(
            task_node_id=80, programming_language_id=self.lang.pk, code="x",
        )
        mark_cache_used(solution)
        solution.refresh_from_db()
        self.assertEqual(solution.times_used, 1)
        with patch("ai.models.TaskSolution.objects.filter",
                   side_effect=RuntimeError("db down")):
            mark_cache_used(solution)

    def test_last_solve_log_filters_mode_status_and_cache_serve(self):
        from ai.services.solution_cache import CACHE_SERVE_LOG_MESSAGE, last_solve_log

        now = timezone.now()
        AIRequestLog.objects.create(
            sent_at=now - timedelta(minutes=2),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=90,
            message="real",
        )
        AIRequestLog.objects.create(
            sent_at=now - timedelta(minutes=1),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=90,
            message=CACHE_SERVE_LOG_MESSAGE,
        )
        AIRequestLog.objects.create(
            sent_at=now,
            status=AIRequestLog.STATUS_ERROR,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=90,
            message="error",
        )
        self.assertEqual(last_solve_log(90).message, "real")
        self.assertIsNone(last_solve_log(999))

    def test_last_solve_model_resolution_variants(self):
        from ai.services.solution_cache import last_solve_model

        self.assertEqual(last_solve_model(100), ("", ""))
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=100,
            model_names=[],
        )
        self.assertEqual(last_solve_model(100), ("", ""))
        AIRequestLog.objects.create(
            sent_at=timezone.now() + timedelta(seconds=1),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=100,
            model_names=["Ollama_Gemma_4_Cloud"],
        )
        key, title = last_solve_model(100)
        self.assertEqual(key, "Ollama_Gemma_4_Cloud")
        self.assertEqual(title, "Ollama Gemma 4")

        AIRequestLog.objects.create(
            sent_at=timezone.now() + timedelta(seconds=2),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=101,
            model_names=["Unknown_Key"],
        )
        self.assertEqual(last_solve_model(101), ("Unknown_Key", ""))

        AIRequestLog.objects.create(
            sent_at=timezone.now() + timedelta(seconds=3),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_SOLVE,
            task_node_id=102,
            model_names=["NoTitle"],
        )
        with patch("ai.services.solution_cache.registry.get",
                   return_value={"title": ""}):
            self.assertEqual(last_solve_model(102), ("NoTitle", "NoTitle"))


# ---------------------------------------------------------------------------
# ai/services/prompt_resolver.py
# ---------------------------------------------------------------------------


class PromptResolverExtraTests(TestCase):
    def setUp(self):
        cache.clear()
        # В тестовой БД из миграции уже есть seeded-общий промпт с mode=solve;
        # уникальность mode не даёт создать свой поверх него.
        SharedPrompt.objects.all().delete()
        self.lang = ProgrammingLanguage.objects.create(language_name="PascalResolver")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы",
            topic_name_en="Arrays",
            programming_language=self.lang,
        )
        self.shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий RU",
            prompt_name_en="Shared EN",
            prompt_text_ru="RU {language} {topic} {message} {code}",
            prompt_text_en="EN {language} {topic} {message} {code}",
            mode="solve",
        )
        self.prompt = Prompt.objects.create(
            mode="solve",
            programming_language=self.lang,
            topic=self.topic,
            prompt_name_ru="Промпт RU",
            prompt_name_en="Prompt EN",
            prompt_text_ru="Текст RU {language}",
            prompt_text_en="Text EN {language}",
        )

    def test_parse_shared_prompt_id_variants(self):
        from ai.services.prompt_resolver import parse_shared_prompt_id

        self.assertEqual(parse_shared_prompt_id("shared_42"), 42)
        self.assertIsNone(parse_shared_prompt_id(42))
        self.assertIsNone(parse_shared_prompt_id(None))
        self.assertIsNone(parse_shared_prompt_id("shared_"))
        self.assertIsNone(parse_shared_prompt_id("shared_abc"))
        self.assertIsNone(parse_shared_prompt_id("42"))

    def test_resolve_text_regular_prompt_and_allowed_mode(self):
        from ai.services.prompt_resolver import PromptResolver

        resolver = PromptResolver()
        text = async_to_sync(resolver.resolve_text)(
            str(self.prompt.pk), ui_language="English",
            programming_language_name="Pascal",
        )
        self.assertEqual(text, "Text EN Pascal")
        # Модель всегда получает английский текст независимо от UI-языка.
        self.assertEqual(
            async_to_sync(resolver.resolve_text)(
                str(self.prompt.pk), ui_language="Русский",
                programming_language_name="Pascal", allowed_mode="solve",
            ),
            "Text EN Pascal",
        )
        # Чужой режим не применяется (защита от протухшего ai_state).
        self.assertIsNone(
            async_to_sync(resolver.resolve_text)(
                str(self.prompt.pk), allowed_mode="find_error",
            ),
        )

    def test_resolve_text_prompt_with_empty_mode_is_not_filtered(self):
        from ai.services.prompt_resolver import PromptResolver

        prompt = Prompt.objects.create(mode="", prompt_text_ru="Без режима")
        result = async_to_sync(PromptResolver().resolve_text)(
            str(prompt.pk), allowed_mode="find_error",
        )
        self.assertEqual(result, "Без режима")

    def test_resolve_text_shared_prompt_ignores_allowed_mode(self):
        from ai.services.prompt_resolver import PromptResolver

        result = async_to_sync(PromptResolver().resolve_text)(
            f"shared_{self.shared.pk}",
            ui_language="English",
            programming_language_name="Pascal",
            topic_name="Arrays",
            message="hi",
            code="x",
            allowed_mode="find_error",
        )
        self.assertEqual(result, "EN Pascal Arrays hi x")

    def test_resolve_text_missing_and_invalid_ids(self):
        from ai.services.prompt_resolver import PromptResolver

        resolver = PromptResolver()
        for prompt_id in (None, "", 0, "not-int", "999999", "shared_999999", "shared_abc"):
            with self.subTest(prompt_id=prompt_id):
                self.assertIsNone(
                    async_to_sync(resolver.resolve_text)(prompt_id),
                )

    def test_resolve_context_names_regular_shared_and_missing(self):
        from ai.services.prompt_resolver import PromptResolver

        resolver = PromptResolver()
        names = async_to_sync(resolver.resolve_context_names)(
            self.lang.pk, self.topic.pk, str(self.prompt.pk), "English",
        )
        self.assertEqual(names, ("PascalResolver", "Arrays", "Prompt EN"))

        names = async_to_sync(resolver.resolve_context_names)(
            None, None, f"shared_{self.shared.pk}", "English",
        )
        self.assertEqual(names, ("", "", "Shared EN"))

        # Несуществующие/битые id деградируют в пустые строки.
        names = async_to_sync(resolver.resolve_context_names)(
            999999, 999999, "bad", "English",
        )
        self.assertEqual(names, ("", "", ""))
        names = async_to_sync(resolver.resolve_context_names)(
            self.lang.pk, self.topic.pk, "999999", "English",
        )
        self.assertEqual(names, ("PascalResolver", "Arrays", ""))

    @override_settings(AI_PERF_CACHE_TTL=120)
    def test_get_default_shared_prompt_caches_and_returns_copy(self):
        from ai.services.cache_epochs import bump_epoch
        from ai.services.prompt_resolver import get_default_shared_prompt

        cache.clear()
        with self.assertNumQueries(1):
            prompt = async_to_sync(get_default_shared_prompt)("solve")
        self.assertEqual(prompt.pk, self.shared.pk)
        prompt.prompt_text_ru = "изменено в копии"
        with self.assertNumQueries(0):
            second = async_to_sync(get_default_shared_prompt)("solve")
        self.assertIsNot(second, prompt)
        self.assertEqual(second.prompt_text_ru, "RU {language} {topic} {message} {code}")

        # Эпоха prompt_meta инвалидирует кэш после правки промпта.
        SharedPrompt.objects.filter(pk=self.shared.pk).update(prompt_text_ru="Новый текст")
        bump_epoch("prompt_meta")
        with self.assertNumQueries(1):
            updated = async_to_sync(get_default_shared_prompt)("solve")
        self.assertEqual(updated.prompt_text_ru, "Новый текст")

    @override_settings(AI_PERF_CACHE_TTL=120)
    def test_get_default_shared_prompt_missing_mode_returns_none(self):
        from ai.services.prompt_resolver import get_default_shared_prompt

        cache.clear()
        self.assertIsNone(async_to_sync(get_default_shared_prompt)("chat"))
